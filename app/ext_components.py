# -*- coding: utf-8 -*-
"""可选扩展组件：ffmpeg / 语音识别依赖 / 识别模型。

主程序保持单文件小体积（PyInstaller 明确排除 ASR 依赖，ffmpeg 也不打包），
这些组件按需装到 data/ext/，同样支持离线手动导入。本模块统一负责：

* 检测：组件是否就绪、版本、磁盘占用、装在哪
* 安装：流式下载（可取消、断点续传）→ 安全解压 → 校验 → 登记 manifest
* 导入：用户自己下好的 zip / 已解压目录，校验后登记
* 卸载：删目录、清 manifest（不动用户显式配置的路径）

设计约束：
* 同一时间只允许一个安装任务（下载 + 解压是磁盘重活）
* 安装只写 data/ext，不碰 ffmpeg_path / asr.libs_dir 等用户配置；
  解析优先级永远是「用户显式配置 > 组件目录 > 系统 PATH」
* 容器（AVM_CONTAINER=1）里 ffmpeg 由镜像预装，检测后如实标注来源
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from .config import DATA_DIR, IN_CONTAINER, load_config
from .threadpool import submit_task

log_prefix = "[ext]"

# ------------------------------------------------------------------ 下载源
# ffmpeg 官方静态构建（按平台给候选，按顺序尝试，前面失败自动换下一个）
FFMPEG_SOURCES: Dict[str, List[str]] = {
    "nt": [
        "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
        "https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/ffmpeg-master-latest-win64-gpl.zip",
    ],
    "posix": [
        "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz",
    ],
}

# ---------------------------------------------------------------- 下载源
# 组件资产统一放在 **固定 tag 的 Release**（ext-bundle）里，与应用版本解耦：
# 上传一次长期有效，组件更新时在该 Release 里替换资产即可，不需要随应用发版重传。
# 不能用 releases/latest：它会随应用发版漂移，一旦最新 Release 没带组件资产
# 就会 404。
_ASSET_BASE = "https://github.com/dengji85/avm/releases/download/ext-bundle"
_GH_MIRRORS = ("https://ghfast.top/", "https://gh-proxy.com/", "")


def _asset_urls(name: str) -> List[str]:
    """镜像前缀优先（国内直连 GitHub 常 <100KB/s 甚至失败），直连兜底。"""
    base = "%s/%s" % (_ASSET_BASE, name)
    return [m + base for m in _GH_MIRRORS]


# 语音识别依赖的预打包 zip（pip install --target 产物，tools/build_asr_zip.py 打包）。
ASR_LIBS_URLS = _asset_urls("asr-libs-cp311-win64.zip")
ASR_LIBS_VERSION = "faster-whisper 1.2.1"

# opencv 运行库的预打包 zip（tools/build_opencv_zip.py 打包）。打包版 exe 里没有
# pip，「人脸定位」组件靠下载这个 zip 安装，机制与 asr-libs 相同。
FACEDET_LIBS_URLS = _asset_urls("opencv-libs-cp311-win64.zip")

# 整合离线包的**指针文件**（几 KB）：内容是当前整合包的文件名 / SHA256 / 大小，
# 以及各组件的最新版本与独立包（file/size/sha256）。
# 组件更新时只需向 ext-bundle Release 传新包并替换这个 json，应用端无需改代码：
#   - 新用户「一键装齐」按它下载整合包（校验 SHA256）后导入；
#   - 老用户升级按 components 逐项比对，只下载有变化的组件独立包。
BUNDLE_INFO_URLS = _asset_urls("bundle-latest.json")
_REMOTE_TTL = 600
_REMOTE_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}

# 模型走 ModelScope 镜像（国内直连 HuggingFace 常超时；与 tools/fetch_asr_model.py 同源）
MODEL_REPOS = {
    "small": "pengzhendong/faster-whisper-small",
}
MODEL_FILES = ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")

PYPI_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"

_LOCK = threading.Lock()
_TASK: Dict[str, Any] = {"running": False}


class _Cancelled(Exception):
    pass


# ------------------------------------------------------------------ 目录与登记
def ext_root(refresh: bool = False) -> str:
    """组件根目录：环境变量 > ext.dir 配置 > data/ext。"""
    env = os.environ.get("AVM_EXT_DIR", "").strip()
    if env:
        return env
    cfg = load_config(refresh=refresh)
    d = str((cfg.get("ext") or {}).get("dir") or "").strip()
    if d:
        return d
    return str(DATA_DIR / "ext")


def component_dir(cid: str) -> str:
    if cid == "ffmpeg":
        return os.path.join(ext_root(), "ffmpeg", "bin")
    if cid == "asr-libs":
        return os.path.join(ext_root(), "asr-libs")
    if cid == "metatube":
        return os.path.join(ext_root(), "metatube")
    if cid == "facedet":
        # opencv（pip --target）与 YuNet 模型都放这里；faces.py 会把它插进 sys.path
        return os.path.join(ext_root(), "facedet")
    if cid.startswith("asr-model-"):
        size = cid.rsplit("-", 1)[-1]
        return os.path.join(str(DATA_DIR), "models", "faster-whisper-%s" % size)
    raise ValueError("未知组件：%s" % cid)


def _manifest_path() -> str:
    return os.path.join(ext_root(), "manifest.json")


def _load_manifest() -> Dict[str, Any]:
    try:
        with open(_manifest_path(), encoding="utf-8") as f:
            data = json.loads(f.read() or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_manifest(m: Dict[str, Any]) -> None:
    try:
        os.makedirs(ext_root(), exist_ok=True)
        tmp = _manifest_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(m, ensure_ascii=False, indent=2))
        os.replace(tmp, _manifest_path())
    except Exception:
        pass


def _record(cid: str, **fields: Any) -> None:
    m = _load_manifest()
    info = m.setdefault("components", {}).setdefault(cid, {})
    info.update(fields)
    info["installed_at"] = int(time.time())
    _save_manifest(m)


def _forget(cid: str) -> None:
    m = _load_manifest()
    (m.get("components") or {}).pop(cid, None)
    _save_manifest(m)


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_disk_space(path: str, need: int, what: str) -> None:
    """安装前预检磁盘空间：写一半才失败会留下难查的半成品。"""
    if need <= 0:
        return
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        return
    if free < need:
        raise RuntimeError("磁盘剩余空间不足：%s 需要约 %d MB，可用 %d MB" % (
            what, need // 1048576, free // 1048576))


def _pkg_version_from_file(d: str, rel: str, pattern: str) -> str:
    """从已安装目录里的版本文件读版本号（不 import，避免当前进程缓存旧版本）。"""
    try:
        with open(os.path.join(d, rel), encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except OSError:
        return ""
    m = re.search(pattern, txt)
    return m.group(1) if m else ""


def _cv2_version_from_dir(d: str) -> str:
    """opencv 版本号（cv2/version.py 里是 opencv_version = "x.y.z"）。"""
    return _pkg_version_from_file(
        d, os.path.join("cv2", "version.py"),
        r'opencv_version\s*=\s*["\']([^"\']+)["\']')


def _asr_libs_version(d: str) -> str:
    """faster-whisper 版本号，口径与 ASR_LIBS_VERSION 一致。"""
    v = _pkg_version_from_file(
        d, os.path.join("faster_whisper", "version.py"),
        r'__version__\s*=\s*["\']([^"\']+)["\']')
    return ("faster-whisper %s" % v) if v else ASR_LIBS_VERSION


# ------------------------------------------------------------------ 远端组件清单
def fetch_remote_manifest(force: bool = False) -> Dict[str, Any]:
    """读取 ext-bundle Release 的 bundle-latest.json（镜像优先，10 分钟缓存）。

    返回统一结构：成功 ``{"ok": True, "file", "sha256", "size", "date",
    "platform", "components": {...}}``；失败 ``{"ok": False, "error": ...}``。
    网络不可达不抛异常——调用方按「没有远端信息」降级，不阻塞本地操作。
    """
    with _LOCK:
        cached = _REMOTE_CACHE.get("data")
        fresh = cached is not None and (time.time() - float(_REMOTE_CACHE.get("at") or 0)) < _REMOTE_TTL
    if fresh and not force:
        return dict(cached)

    from .proxy import proxies_for

    last = ""
    data: Optional[Dict[str, Any]] = None
    for url in BUNDLE_INFO_URLS:
        try:
            with requests.get(url, timeout=(5, 10), proxies=proxies_for(url)) as r:
                r.raise_for_status()
                obj = r.json()
            if isinstance(obj, dict) and obj.get("file"):
                data = obj
                break
            last = "清单格式异常"
        except Exception as e:                           # noqa: BLE001 换下一个源
            last = str(e)[:140]
    if data is not None:
        comps = data.get("components")
        out: Dict[str, Any] = {
            "ok": True,
            "schema": int(data.get("schema") or 1),
            "file": str(data.get("file") or ""),
            "sha256": str(data.get("sha256") or "").lower(),
            "size": int(data.get("size") or 0),
            "date": str(data.get("date") or ""),
            "platform": str(data.get("platform") or ""),
            "components": comps if isinstance(comps, dict) else {},
        }
    else:
        out = {"ok": False, "error": last or "所有下载源都不可达"}
    with _LOCK:
        _REMOTE_CACHE.update({"at": time.time(), "data": out})
    return dict(out)


def _remote_components(remote: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """把远端清单里的组件信息整理成「目标版本 + 独立下载包」的统一结构。"""
    comps = remote.get("components") if isinstance(remote.get("components"), dict) else {}
    out: Dict[str, Dict[str, Any]] = {}
    for cid in ("ffmpeg", "asr-libs", "facedet"):
        meta = comps.get(cid)
        if not isinstance(meta, dict):
            continue
        out[cid] = {
            "version": str(meta.get("version") or ""),
            "file": str(meta.get("file") or ""),
            "sha256": str(meta.get("sha256") or "").lower(),
            "size": int(meta.get("size") or 0),
        }
    # MetaTube 走自己的 Release，最新版本由应用内置的 metatube.VERSION 决定
    # （应用升级 bump 版本后，即使清单还没重建也能识别出需要更新）。
    try:
        from . import metatube
        mt = comps.get("metatube") if isinstance(comps.get("metatube"), dict) else {}
        out["metatube"] = {
            "version": str(metatube.VERSION or ""),
            "file": "",
            "sha256": "",
            "size": int(mt.get("size") or 0),
        }
    except Exception:
        pass
    return out


def _date_end_epoch(date: str) -> int:
    """把 YYYY-MM-DD 转成当天结束时间戳；解析失败返回 0。"""
    try:
        d = datetime.datetime.strptime(date, "%Y-%m-%d")
        nxt = d + datetime.timedelta(days=1)
        return int(time.mktime(nxt.timetuple()))
    except Exception:
        return 0


def updates(force: bool = False) -> Dict[str, Any]:
    """检查各受管组件是否有新版本（只比对版本，不下载任何组件包）。

    判定规则：组件已就绪、是扩展组件安装的（或 facedet 有安装登记）、已登记版本
    与远端清单版本不同，且本地安装时间早于清单日期（晚于清单日期说明用户后来
    自己装过更新版本，如 ffmpeg 走 gyan.dev 最新，不提示降级）。
    """
    remote = fetch_remote_manifest(force=force)
    if not remote.get("ok"):
        return {"ok": False, "error": remote.get("error") or "无法获取远端清单",
                "date": "", "platform": "", "bundle": {}, "components": {}, "updatable": []}
    st = status()
    installed = {c["id"]: c for c in st.get("components") or []}
    records = (_load_manifest().get("components") or {})
    targets = _remote_components(remote)
    date = str(remote.get("date") or "")
    date_end = _date_end_epoch(date)
    comps: Dict[str, Any] = {}
    updatable: List[str] = []
    for cid, t in targets.items():
        cur = installed.get(cid) or {}
        rec = records.get(cid) or {}
        local_ver = str(rec.get("version") or "")
        installed_at = int(rec.get("installed_at") or 0)
        ready = cur.get("state") == "ready"
        managed = (cur.get("source") == "ext") or (
            cid == "facedet" and bool(local_ver) and not dest_cv2_missing(component_dir("facedet")))
        outdated = False
        if ready and managed and t["version"] and local_ver and local_ver != t["version"]:
            if not date_end or installed_at < date_end:
                outdated = True
        if outdated:
            updatable.append(cid)
        comps[cid] = {
            "version": t["version"],
            "size": t["size"],
            "file": t["file"],
            "outdated": outdated,
            "installed_version": local_ver,
        }
    return {
        "ok": True,
        "date": date,
        "platform": str(remote.get("platform") or ""),
        "bundle": {
            "file": str(remote.get("file") or ""),
            "size": int(remote.get("size") or 0),
            "sha256": str(remote.get("sha256") or ""),
        },
        "components": comps,
        "updatable": updatable,
    }


# ------------------------------------------------------------------ 检测
def ffmpeg_ext_paths() -> List[Path]:
    """组件页安装的 ffmpeg 候选路径（remux 等模块复用）。"""
    root = Path(ext_root()) / "ffmpeg" / "bin"
    names = ("ffmpeg.exe", "ffmpeg") if os.name == "nt" else ("ffmpeg",)
    return [root / n for n in names]


def ffmpeg_exe(cfg: Optional[Dict[str, Any]] = None) -> str:
    """功能侧统一 ffmpeg 路径解析：用户配置 > 组件目录 > PATH > 便携包自带。

    不做版本探测（无子进程），抽帧 / 预览 / 转封装等热路径可安全调用。
    组件页在线安装只写 data/ext、不碰 ffmpeg_path 配置——所有功能必须走这里，
    否则会出现「面板显示已就绪、功能却报 ffmpeg 不可用」的分裂。
    找不到时返回用户配置原值或 "ffmpeg"，交由调用方按旧逻辑报错。"""
    c = cfg if cfg is not None else load_config()
    cand = str(c.get("ffmpeg_path") or "").strip()
    if cand and os.path.isfile(cand):
        return cand
    for p in ffmpeg_ext_paths():
        if p.exists():
            return str(p)
    w = shutil.which("ffmpeg")
    if w:
        return w
    base = Path(__file__).resolve().parent.parent
    names = ("ffmpeg.exe", "ffmpeg") if os.name == "nt" else ("ffmpeg",)
    for n in names:
        cc = base / "tools" / "ffmpeg" / "bin" / n
        if cc.exists():
            return str(cc)
    return cand or "ffmpeg"


def ffprobe_exe(cfg: Optional[Dict[str, Any]] = None) -> str:
    """与 ffmpeg 同目录的 ffprobe；配置只有裸名时回退 PATH。"""
    ff = ffmpeg_exe(cfg)
    d = os.path.dirname(ff)
    if not d:
        return shutil.which("ffprobe") or "ffprobe"
    name = "ffprobe.exe" if ff.lower().endswith(".exe") else "ffprobe"
    p = os.path.join(d, name)
    return p if os.path.isfile(p) else ff


def _ffmpeg_version(exe: str) -> str:
    try:
        r = subprocess.run([exe, "-version"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=15)
        first = (r.stdout or b"").decode("utf-8", "replace").splitlines()
        if first:
            m = re.search(r"version\s+(\S+)", first[0])
            if m:
                return m.group(1)
    except Exception:
        pass
    return ""


def _detect_ffmpeg() -> Dict[str, Any]:
    """解析优先级：用户配置 > 组件目录 > PATH > 便携包自带 tools/ffmpeg。"""
    cfg = load_config(refresh=True)
    exe, src = "", ""
    cand = str(cfg.get("ffmpeg_path") or "").strip()
    custom = cand                        # 用户显式配置值（即使文件不存在也要回显给前端）
    if cand and os.path.isfile(cand):
        exe, src = cand, "config"
    if not exe:
        for p in ffmpeg_ext_paths():
            if p.exists():
                exe, src = str(p), "ext"
                break
    if not exe:
        w = shutil.which("ffmpeg")
        if w:
            exe, src = w, "path"
    if not exe:
        base = Path(__file__).resolve().parent.parent
        names = ("ffmpeg.exe", "ffmpeg") if os.name == "nt" else ("ffmpeg",)
        for n in names:
            c = base / "tools" / "ffmpeg" / "bin" / n
            if c.exists():
                exe, src = str(c), "bundled"
                break
    ver = _ffmpeg_version(exe) if exe else ""
    m = (_load_manifest().get("components") or {}).get("ffmpeg") or {}
    size = m.get("size") or 0
    if exe and src == "ext" and not size:
        size = _dir_size(os.path.dirname(exe))
    return {
        "id": "ffmpeg", "group": "basic", "state": "ready" if exe else "missing",
        "version": ver, "path": exe, "source": src, "size": size,
        "custom": custom,   # 用户显式配置的路径（可能不存在，前端编辑框回显用）
    }


def asr_libs_dir() -> str:
    """组件页安装的依赖目录（存在才返回，供 asr.libs_dir 兜底）。"""
    d = component_dir("asr-libs")
    return d if os.path.isdir(d) else ""


def _has_pkg(d: str, pkg: str) -> bool:
    files = os.listdir(d) if os.path.isdir(d) else []
    return pkg in files or any(x.startswith(pkg + "-") for x in files)


def _detect_asr_libs() -> Dict[str, Any]:
    from . import asr
    ok = asr.lib_available()
    path = asr.libs_dir()
    src = ""
    if ok:
        ext_d = component_dir("asr-libs")
        if path and os.path.normpath(path) == os.path.normpath(ext_d):
            src = "ext"
        elif os.environ.get("AVM_ASR_LIBS", "").strip():
            src = "env"
        elif str((load_config().get("asr") or {}).get("libs_dir") or "").strip():
            src = "config"
        else:
            src = "system"
    m = (_load_manifest().get("components") or {}).get("asr-libs") or {}
    size = m.get("size") or 0
    if src == "ext" and not size:
        size = _dir_size(ext_d)
    return {
        "id": "asr-libs", "group": "speech", "state": "ready" if ok else "missing",
        "version": m.get("version") or "", "path": path if ok else "",
        "source": src, "size": size,
    }


def _detect_model(size: str) -> Dict[str, Any]:
    from . import asr
    root = asr.model_root(size)
    ok = os.path.isfile(os.path.join(root, "model.bin"))
    return {
        "id": "asr-model-%s" % size, "group": "speech", "state": "ready" if ok else "missing",
        "version": "CTranslate2", "path": root, "source": "dir",
        "size": _dir_size(root) if ok else 0,
        # 没有已验证在线源的档位只支持手动导入（前端隐藏「一键安装」，避免点了必失败）
        "manual_only": size not in MODEL_REPOS,
    }


def selftest(cid: str) -> Dict[str, Any]:
    """组件自检：真实验证「能不能用」（ffmpeg 跑 -version、依赖真实 import、
    模型文件逐个核对），把「面板显示就绪但功能不能用」这类问题一步定位。"""
    if cid == "ffmpeg":
        return _selftest_ffmpeg()
    if cid == "asr-libs":
        return _selftest_asr_libs()
    if cid == "metatube":
        return _selftest_metatube()
    if cid == "facedet":
        return _selftest_facedet()
    if cid.startswith("asr-model-"):
        return _selftest_model(cid.rsplit("-", 1)[-1])
    raise ValueError("未知组件: %s" % cid)


def _selftest_ffmpeg() -> Dict[str, Any]:
    cfg = load_config(refresh=True)
    checks: List[Dict[str, Any]] = []
    exe = ffmpeg_exe(cfg)
    ok = True
    if os.path.isfile(exe):
        checks.append({"name": "ffmpeg 路径", "ok": True, "detail": exe})
    else:
        ok = False
        checks.append({"name": "ffmpeg 路径", "ok": False,
                       "detail": "未找到（配置 / 组件目录 / PATH / 便携包都没命中）"})
    if os.path.isfile(exe):
        try:
            r = subprocess.run([exe, "-version"], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=15)
            first = (r.stdout or b"").decode("utf-8", "replace").splitlines()[:1]
            if r.returncode == 0:
                checks.append({"name": "ffmpeg 可运行", "ok": True,
                               "detail": (first[0][:120] if first else "返回码 0")})
            else:
                ok = False
                checks.append({"name": "ffmpeg 可运行", "ok": False,
                               "detail": "退出码 %d：%s" % (r.returncode, (first[0][:100] if first else "无输出"))})
        except Exception as e:
            ok = False
            checks.append({"name": "ffmpeg 可运行", "ok": False, "detail": str(e)[:160]})
    probe = ffprobe_exe(cfg)
    pok = probe != exe and os.path.isfile(probe)
    if not pok:
        pok = bool(shutil.which(probe)) if os.path.dirname(probe) else bool(shutil.which("ffprobe"))
    checks.append({"name": "ffprobe（探测时长/封装用）", "ok": pok,
                   "detail": probe if pok else "未找到——预览图 / 智能封面 / 对白提取需要它"})
    if not pok:
        ok = False
    d = _detect_ffmpeg()
    return {"ok": ok, "version": d.get("version") or "", "source": d.get("source") or "",
            "path": exe, "checks": checks}


def _selftest_asr_libs() -> Dict[str, Any]:
    import importlib
    from . import asr
    d = asr.libs_dir()
    checks: List[Dict[str, Any]] = [{
        "name": "依赖目录", "ok": bool(d) and os.path.isdir(d),
        "detail": d or "未配置（空 = 只认 PATH 里的全局安装）",
    }]
    asr._ensure_libs()
    ok = True
    for mod in ("faster_whisper", "ctranslate2"):
        try:
            spec = importlib.util.find_spec(mod)
            if spec and getattr(spec, "origin", None):
                checks.append({"name": "import %s" % mod, "ok": True, "detail": spec.origin})
            else:
                ok = False
                checks.append({"name": "import %s" % mod, "ok": False, "detail": "找不到——依赖没装或路径不对"})
        except Exception as e:
            ok = False
            checks.append({"name": "import %s" % mod, "ok": False, "detail": str(e)[:140]})
    return {"ok": ok, "checks": checks}


def _selftest_metatube() -> Dict[str, Any]:
    """MetaTube 自检：二进制能跑 + 服务可达 + 已启用为数据源。"""
    from . import metatube
    checks: List[Dict[str, Any]] = []
    ok = True
    exe = metatube.binary_path()
    if os.path.isfile(exe):
        checks.append({"name": "二进制", "ok": True, "detail": exe})
    else:
        ok = False
        checks.append({"name": "二进制", "ok": False,
                       "detail": "未安装：点击上方「安装」下载官方包"})
    if os.path.isfile(exe):
        ver = metatube.probe_version(exe)
        if ver:
            checks.append({"name": "可运行", "ok": True, "detail": ver})
        else:
            ok = False
            checks.append({"name": "可运行", "ok": False,
                           "detail": "--version 执行失败（可能被杀软拦截）"})
    try:
        pv = metatube.providers() or {}
        movies = pv.get("movie_providers") or {}
        checks.append({"name": "数据源", "ok": True,
                       "detail": "影片源 %d 个 / 演员源 %d 个" % (
                           len(movies), len(pv.get("actor_providers") or {}))})
    except Exception as e:
        ok = False
        checks.append({"name": "服务", "ok": False, "detail": str(e)[:160]})
    mt_cfg = load_config().get("metatube") or {}
    enabled = bool(mt_cfg.get("enabled"))
    checks.append({"name": "启用为数据源", "ok": True,
                   "detail": "已启用" if enabled else "未启用（设置 → 刮削数据源 里开启）"})
    return {"ok": ok, "checks": checks}


def _selftest_facedet() -> Dict[str, Any]:
    """人脸定位自检：opencv 可 import、有 FaceDetectorYN、模型在位、检测不抛异常。"""
    from . import faces

    st = faces.status()
    checks: List[Dict[str, Any]] = []
    ok = True
    cv_ok = bool(st.get("opencv"))
    checks.append({"name": "opencv（含 FaceDetectorYN）", "ok": cv_ok,
                   "detail": st.get("version") or "未安装——点上方「安装」自动 pip 装到组件目录"})
    ok &= cv_ok
    has_model = bool(st.get("model"))
    mp = st.get("model_path") or ""
    detail = mp
    if has_model:
        try:
            detail += "（%.0f KB）" % (os.path.getsize(mp) / 1024.0)
        except OSError:
            pass
    else:
        detail = "缺失——点上方「安装」自动下载（227KB），或用手动导入"
    checks.append({"name": "YuNet 模型", "ok": has_model, "detail": detail})
    ok &= has_model
    if cv_ok and has_model:
        try:
            from PIL import Image

            im = Image.new("RGB", (640, 480), (120, 90, 80))
            faces.subject_center(im)
            checks.append({"name": "检测可运行", "ok": True,
                           "detail": "纯色测试图检不出人脸属正常——真实封面上才有人脸"})
        except Exception as e:
            ok = False
            checks.append({"name": "检测可运行", "ok": False, "detail": str(e)[:160]})
    if not ok:
        checks.append({"name": "影响范围", "ok": True,
                       "detail": "未就绪时「智能裁切」自动退回右侧裁，不影响其它功能"})
    return {"ok": ok, "version": st.get("version") or "", "checks": checks}


def _selftest_model(size: str) -> Dict[str, Any]:
    from . import asr
    root = asr.model_root(size)
    checks: List[Dict[str, Any]] = [{
        "name": "模型目录", "ok": os.path.isdir(root), "detail": root,
    }]
    ok = os.path.isdir(root)
    for f in ("model.bin", "config.json", "tokenizer.json"):
        p = os.path.join(root, f)
        present = os.path.isfile(p)
        detail = p if present else "缺失"
        if present:
            detail += "（%.1f MB）" % (os.path.getsize(p) / 1048576.0)
        else:
            ok = False
        checks.append({"name": f, "ok": present, "detail": detail})
    return {"ok": ok, "checks": checks}


def _detect_facedet() -> Dict[str, Any]:
    """人脸定位（竖版海报智能裁切）：opencv + YuNet 模型，缺哪个都不算就绪。"""
    from . import faces

    st = faces.status()
    m = (_load_manifest().get("components") or {}).get("facedet") or {}
    model_path = str(st.get("model_path") or "")
    size = int(m.get("size") or 0)
    if not size and st.get("model"):
        try:
            size = os.path.getsize(model_path)
        except OSError:
            size = 0
    return {
        "id": "facedet", "group": "basic",
        "state": "ready" if st.get("ready") else "missing",
        "version": st.get("version") or "",
        "path": model_path if st.get("model") else "",
        # bundled = 模型随安装包内置（model_from=assets）；ext = 组件目录；
        # system = 历史下载（旧位置）
        "source": ({"ext": "ext", "bundled": "bundled"}.get(st.get("model_from") or "",
                                                             "system")
                   if st.get("model") else ""),
        "size": size,
        # 前端区分「缺哪个」：opencv 缺 → 去组件页装；模型缺 → 首次使用会自动下载
        "opencv": bool(st.get("opencv")),
        "model": bool(st.get("model")),
        "hint": st.get("hint") or "",
    }


def _detect_metatube() -> Dict[str, Any]:
    """MetaTube 刮削引擎：安装状态 + 运行状态一起给前端。"""
    from . import metatube
    st = metatube.status()
    m = (_load_manifest().get("components") or {}).get("metatube") or {}
    installed = bool(st.get("installed"))
    if installed and not st.get("reachable"):
        state = "ready"
    elif installed:
        state = "ready"
    else:
        state = "missing"
    return {
        "id": "metatube", "group": "scraper",
        "state": state,
        "installed": installed,
        "version": st.get("installed_version") or "",
        "path": metatube.binary_path() if installed else "",
        "source": "ext" if installed else "",
        "size": m.get("size") or (_dir_size(metatube.component_dir()) if installed else 0),
        # 服务态（扩展组件页的专属操作按钮要用）
        "running": bool(st.get("running")),
        "reachable": bool(st.get("reachable")),
        "enabled": bool(st.get("enabled")),
        "mode": st.get("mode"),
        "token_set": bool(st.get("token_set")),
        "base_url": st.get("base_url"),
        "server_version": st.get("server_version") or "",
        "error": st.get("error") or "",
    }


def status() -> Dict[str, Any]:
    """全部组件状态 + 当前安装任务（前端扩展组件页就靠这一个接口）。"""
    comps = [_detect_ffmpeg(), _detect_asr_libs()]
    from . import asr
    size = str((load_config(refresh=True).get("asr") or {}).get("model") or "small")
    for s in ("small", "medium"):
        c = _detect_model(s)
        c["active"] = (s == size)
        comps.append(c)
    comps.append(_detect_metatube())
    comps.append(_detect_facedet())
    with _LOCK:
        task = dict(_TASK)
    return {
        "components": comps,
        "task": task,
        "ext_dir": ext_root(),
        "container": bool(IN_CONTAINER),
        "pip_available": _pip_cmd() is not None,
    }


# ------------------------------------------------------------------ 任务状态
def task_state() -> Dict[str, Any]:
    with _LOCK:
        return dict(_TASK)


def _set(**fields: Any) -> None:
    with _LOCK:
        _TASK.update(fields)


def _log(msg: str) -> None:
    with _LOCK:
        lines = _TASK.setdefault("log", [])
        lines.append("%s %s" % (time.strftime("%H:%M:%S"), msg))
        del lines[:-6]


def cancel() -> Dict[str, Any]:
    with _LOCK:
        if _TASK.get("running"):
            _TASK["cancel"] = True
            _TASK["message"] = "正在取消…"
    return {"ok": True}


# ------------------------------------------------------------------ 下载 / 解压
def _check_cancel() -> None:
    with _LOCK:
        if _TASK.get("cancel"):
            raise _Cancelled()


def _download(url: str, dest: str) -> str:
    """流式下载（支持 .part 断点续传），把进度写进任务状态。"""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    headers = {}
    done = 0
    if os.path.isfile(tmp):
        done = os.path.getsize(tmp)
        if done > 0:
            headers["Range"] = "bytes=%d-" % done
    t0 = time.time()
    from .proxy import proxies_for
    with requests.get(url, stream=True, timeout=60, headers=headers,
                      proxies=proxies_for(url)) as r:
        if r.status_code == 200 and done > 0:
            done = 0          # 服务器不支持 Range：从头下
        r.raise_for_status()
        total = int(r.headers.get("content-length") or 0) + done
        _set(total=total, downloaded=done)
        mode = "ab" if done else "wb"
        with open(tmp, mode) as f:
            for chunk in r.iter_content(1024 * 1024):
                _check_cancel()
                if not chunk:
                    continue
                f.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - t0 >= 0.5:
                    speed = done / max(0.1, now - t0)
                    _set(downloaded=done, total=total or done,
                         percent=int(done * 100.0 / total) if total else 0,
                         speed=int(speed),
                         message="下载中 %.1f MB/s" % (speed / 1048576.0))
                    t0 = now
    os.replace(tmp, dest)
    return dest


def _safe_members_zip(zf: zipfile.ZipFile, dest: str) -> None:
    base = os.path.realpath(dest)
    for info in zf.infolist():
        target = os.path.realpath(os.path.join(dest, info.filename))
        if not target.startswith(base + os.sep) and target != base:
            raise ValueError("压缩包内路径不安全：%s" % info.filename)


def _extract(archive: str, dest: str) -> None:
    """解压 zip / tar.*，带路径校验（防 zip-slip）。"""
    os.makedirs(dest, exist_ok=True)
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zf:
            _safe_members_zip(zf, dest)
            zf.extractall(dest)
        return
    with tarfile.open(archive, "r:*") as tf:
        base = os.path.realpath(dest)
        for m in tf.getmembers():
            target = os.path.realpath(os.path.join(dest, m.name))
            if not target.startswith(base + os.sep) and target != base:
                raise ValueError("压缩包内路径不安全：%s" % m.name)
        tf.extractall(dest)


def _find_file(root: str, name: str) -> str:
    low = name.lower()
    for dirpath, _dirs, files in os.walk(root):
        if name in files:
            return os.path.join(dirpath, name)
        if low in {f.lower() for f in files}:
            return os.path.join(dirpath, name)
    return ""


def _find_dir(root: str, name: str) -> str:
    low = name.lower()
    for dirpath, dirs, _files in os.walk(root):
        if name in dirs:
            return os.path.join(dirpath, name)
        if low in {d.lower() for d in dirs}:
            return os.path.join(dirpath, name)
    return ""


def _fetch_archive(urls: List[str], dest: str, what: str) -> str:
    """按顺序尝试多个下载源，全部失败抛 RuntimeError。返回落盘路径。"""
    last = ""
    for i, url in enumerate(urls):
        try:
            _log("下载 " + url)
            _download(url, dest if i == 0 else "%s.%d" % (dest, i))
            return dest if i == 0 else "%s.%d" % (dest, i)
        except _Cancelled:
            raise
        except Exception as e:                           # noqa: BLE001 换下一个源
            last = str(e)
            _log("源失败：%s" % last[:140])
    raise RuntimeError("%s 所有下载源都失败了：%s" % (what, last[:200]))


# ------------------------------------------------------------------ 清单独立包下载
def _manifest_asset(cid: str) -> Dict[str, Any]:
    """从远端清单取某组件的独立安装包信息；取不到返回 {}（调用方走旧下载源）。"""
    remote = fetch_remote_manifest(force=False)
    if not remote.get("ok"):
        return {}
    meta = (remote.get("components") or {}).get(cid)
    if not isinstance(meta, dict):
        return {}
    return {
        "version": str(meta.get("version") or ""),
        "file": str(meta.get("file") or ""),
        "sha256": str(meta.get("sha256") or "").lower(),
        "size": int(meta.get("size") or 0),
    }


def _download_component_asset(cid: str, meta: Dict[str, Any]) -> str:
    """下载清单里的单组件独立包（镜像优先），校验大小与 SHA256。返回落盘路径。"""
    fname = str(meta.get("file") or "")
    if not fname:
        raise RuntimeError("清单里没有 %s 的独立安装包" % cid)
    arch = os.path.join(ext_root(), "_tmp")
    os.makedirs(arch, exist_ok=True)
    size = int(meta.get("size") or 0)
    sha = str(meta.get("sha256") or "").lower()
    _check_disk_space(arch, max(size * 3, 128 * 1024 * 1024), fname)
    dest = os.path.join(arch, fname)
    _set(state="downloading", percent=0, message="准备下载…", downloaded=0, total=size)
    last = ""
    for i, url in enumerate(_asset_urls(fname)):
        target = dest if i == 0 else "%s.%d" % (dest, i)
        try:
            _log("下载 " + url)
            if i > 0:
                # 换源时不沿用上一个源的半成品
                for p in (target, target + ".part"):
                    try: os.remove(p)
                    except OSError: pass
            _download(url, target)
            if size and os.path.getsize(target) != size:
                raise RuntimeError("文件大小不符（期望 %d，实际 %d）" % (size, os.path.getsize(target)))
            if sha:
                _set(state="verifying", percent=100, message="校验文件完整性…")
                if _sha256_file(target).lower() != sha:
                    raise RuntimeError("SHA256 校验失败（文件可能损坏或被篡改）")
            return target
        except _Cancelled:
            raise
        except Exception as e:                           # noqa: BLE001 换下一个源
            last = str(e)[:160]
            _log("源失败：%s" % last)
            for p in (target, target + ".part"):
                try: os.remove(p)
                except OSError: pass
    raise RuntimeError("%s 下载失败：%s" % (fname, last or "所有下载源都不可达"))


# ------------------------------------------------------------------ 安装：ffmpeg
def _ffmpeg_source_urls() -> List[str]:
    """GitHub 源套国内镜像前缀（优先），gyan.dev 直连兜底。"""
    out: List[str] = []
    for u in FFMPEG_SOURCES.get("nt" if os.name == "nt" else "posix", []):
        if "github.com" in u:
            out.append("https://ghfast.top/" + u)
            out.append("https://gh-proxy.com/" + u)
        out.append(u)
    return out


def _install_ffmpeg_archive(pkg: str) -> Dict[str, Any]:
    """解压 ffmpeg 压缩包（官方包 / 清单独立包通用）并安装到组件目录。"""
    arch = os.path.join(ext_root(), "_tmp")
    _set(state="extracting", percent=0, message="解压中…", speed=0)
    tmp = os.path.join(arch, "ffmpeg-unpack")
    shutil.rmtree(tmp, ignore_errors=True)
    _extract(pkg, tmp)

    name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    exe = _find_file(tmp, name)
    if not exe:
        raise RuntimeError("压缩包里没找到 ffmpeg 可执行文件")
    ffprobe = _find_file(tmp, "ffprobe.exe" if os.name == "nt" else "ffprobe")

    final_bin = component_dir("ffmpeg")
    parent = os.path.dirname(exe)
    shutil.rmtree(os.path.dirname(final_bin), ignore_errors=True)
    os.makedirs(final_bin, exist_ok=True)
    if os.path.normpath(parent) != os.path.normpath(tmp):
        for f in os.listdir(parent):
            shutil.move(os.path.join(parent, f), os.path.join(final_bin, f))
    else:
        # 静态构建 / 清单独立包：二进制就在解压根目录，只搬需要的文件
        for f in (exe, ffprobe):
            if f and os.path.isfile(f):
                shutil.move(f, os.path.join(final_bin, os.path.basename(f)))
    shutil.rmtree(tmp, ignore_errors=True)

    ver = _ffmpeg_version(os.path.join(final_bin, name))
    if not ver:
        raise RuntimeError("安装后 ffmpeg 无法运行（缺系统依赖？）")
    size = _dir_size(final_bin)
    _record("ffmpeg", version=ver, size=size, source="download")
    return {"version": ver, "size": size}


def _install_ffmpeg_from_asset(meta: Dict[str, Any]) -> Dict[str, Any]:
    pkg = _download_component_asset("ffmpeg", meta)
    try:
        return _install_ffmpeg_archive(pkg)
    finally:
        for p in (pkg, pkg + ".part"):
            try: os.remove(p)
            except OSError: pass


def _install_ffmpeg(source: str) -> Dict[str, Any]:
    _set(state="downloading", percent=0, message="准备下载…", downloaded=0, total=0)
    arch = os.path.join(ext_root(), "_tmp")
    os.makedirs(arch, exist_ok=True)
    pkg = _fetch_archive(_ffmpeg_source_urls(),
                         os.path.join(arch, "ffmpeg.pkg"), "ffmpeg")
    try:
        return _install_ffmpeg_archive(pkg)
    finally:
        for p in (pkg, pkg + ".part"):
            try: os.remove(p)
            except OSError: pass


# ------------------------------------------------------------------ 安装：asr-libs
def _pip_cmd() -> Optional[List[str]]:
    """可用的 pip 命令；PyInstaller 单文件里没有 pip，返回 None。"""
    if getattr(sys, "frozen", False):
        return None
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "--version"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        if r.returncode == 0:
            return [sys.executable, "-m", "pip"]
    except Exception:
        pass
    return None


def _install_asr_libs(source: str) -> Dict[str, Any]:
    dest = component_dir("asr-libs")
    pip = _pip_cmd()
    if pip:
        # 开发 / 容器环境：直接 pip --target，与 requirements-asr.txt 同版本
        _set(state="installing", percent=0, speed=0,
             message="pip 安装中（约 170MB，需几分钟）…")
        cmd = pip + ["install", "--no-cache-dir", "--disable-pip-version-check",
                     "--upgrade", "--target", dest,
                     "faster-whisper==1.2.1", "ctranslate2==4.5.0"]
        if source == "mirror":
            cmd += ["-i", PYPI_MIRROR]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        assert proc.stdout is not None
        for raw in proc.stdout:
            _check_cancel()
            line = raw.decode("utf-8", "replace").strip()
            up = line.upper()
            if line and ("Collecting" in line or "Downloading" in line
                         or "Installing" in line or "Successfully" in line or "ERROR" in up):
                _log(line[:160])
        rc = proc.wait()
        _check_cancel()
        if rc != 0:
            raise RuntimeError("pip 安装失败（退出码 %d），详见日志；离线环境请用手动导入" % rc)
    else:
        # 打包版没有 pip：优先下载清单里的独立包（校验 SHA256），否则走旧下载源
        cfg = load_config(refresh=True)
        custom = str((cfg.get("ext") or {}).get("asr_libs_url") or "").strip()
        meta = {} if custom else _manifest_asset("asr-libs")
        pkg = ""
        if meta.get("file"):
            try:
                pkg = _download_component_asset("asr-libs", meta)
            except _Cancelled:
                raise
            except Exception as e:                       # noqa: BLE001 清单包失败换备用源
                _log("清单独立包下载失败，改用备用源：%s" % str(e)[:120])
        if not pkg:
            _set(state="downloading", percent=0, message="准备下载…", downloaded=0, total=0)
            urls = ([custom] if custom else []) + ASR_LIBS_URLS
            arch = os.path.join(ext_root(), "_tmp", "asr-libs.zip")
            pkg = _fetch_archive([u for u in urls if u], arch,
                                 "语音识别依赖（预打包 zip 未发布时可手动导入）")
        try:
            _set(state="extracting", percent=0, message="解压中…", speed=0)
            shutil.rmtree(dest, ignore_errors=True)
            _extract(pkg, dest)
        finally:
            for p in (pkg, pkg + ".part"):
                try: os.remove(p)
                except OSError: pass

    if not _has_pkg(dest, "faster_whisper"):
        raise RuntimeError("安装完成但没找到 faster_whisper 包，目录内容异常")
    ver = _asr_libs_version(dest)
    _record("asr-libs", version=ver, size=_dir_size(dest), source="pip" if pip else "zip")
    return {"version": ver, "size": _dir_size(dest)}


# ------------------------------------------------------------------ 安装：模型
def _install_model(size: str) -> Dict[str, Any]:
    repo = MODEL_REPOS.get(size)
    if not repo:
        raise RuntimeError("%s 暂无已验证的镜像源，请手动下载后用「手动导入」" % size)
    dest = component_dir("asr-model-%s" % size)
    os.makedirs(dest, exist_ok=True)
    for i, name in enumerate(MODEL_FILES):
        _check_cancel()
        target = os.path.join(dest, name)
        if os.path.isfile(target) and os.path.getsize(target) > 0:
            _log("%s 已存在，跳过" % name)
            continue
        url = "https://modelscope.cn/models/%s/resolve/master/%s" % (repo, name)
        _set(state="downloading", percent=0, downloaded=0, total=0,
             message="下载 %s（%d/%d）" % (name, i + 1, len(MODEL_FILES)))
        _log("下载 " + url)
        _download(url, target)
    if not os.path.isfile(os.path.join(dest, "model.bin")):
        raise RuntimeError("模型下载不完整：缺少 model.bin")
    _record("asr-model-%s" % size, version=size, size=_dir_size(dest), source="modelscope")
    return {"version": size, "size": _dir_size(dest)}


# ------------------------------------------------------------------ 任务入口
_FACEDET_MODEL_NAME = "face_detection_yunet_2023mar.onnx"


def _replace_facedet_libs(src: str, dest: str) -> None:
    """用新的 opencv 运行库替换 dest 内容，但保留 YuNet 模型（可能由用户导入）。"""
    os.makedirs(dest, exist_ok=True)
    for name in os.listdir(dest):
        if name == _FACEDET_MODEL_NAME:
            continue
        p = os.path.join(dest, name)
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
        else:
            try: os.remove(p)
            except OSError: pass
    for name in os.listdir(src):
        s, t = os.path.join(src, name), os.path.join(dest, name)
        if os.path.isdir(s):
            shutil.copytree(s, t, dirs_exist_ok=True)
        else:
            shutil.copy2(s, t)


def _install_facedet(source: str) -> Dict[str, Any]:
    """两步安装：① opencv 运行库（系统有就跳过；源码环境 pip --target；打包版
    单文件 exe 里没有 pip，下载预打包 zip——与语音识别依赖同一套发布机制）；
    ② YuNet 模型（安装包已内置，只有真缺失时才补下载）。最后自检。
    """
    dest = component_dir("facedet")
    os.makedirs(dest, exist_ok=True)

    cv_src = "system"
    try:
        import cv2  # noqa: F401

        _log("系统已装 opencv，跳过安装")
    except ImportError:
        if getattr(sys, "frozen", False):
            cfg = load_config(refresh=True)
            custom = str((cfg.get("ext") or {}).get("facedet_libs_url") or "").strip()
            meta = {} if custom else _manifest_asset("facedet")
            pkg = ""
            if meta.get("file"):
                try:
                    pkg = _download_component_asset("facedet", meta)
                except _Cancelled:
                    raise
                except Exception as e:                   # noqa: BLE001 清单包失败换备用源
                    _log("清单独立包下载失败，改用备用源：%s" % str(e)[:120])
            if not pkg:
                _set(state="downloading", percent=0, message="准备下载…",
                     downloaded=0, total=0)
                urls = ([custom] if custom else []) + FACEDET_LIBS_URLS
                arch = os.path.join(ext_root(), "_tmp", "opencv-libs.zip")
                pkg = _fetch_archive([u for u in urls if u], arch,
                                     "opencv 运行库（zip 未发布时可先手动导入）")
            work = os.path.join(ext_root(), "_tmp", "opencv-libs-x")
            try:
                _set(state="extracting", percent=0, message="解压中…", speed=0)
                shutil.rmtree(work, ignore_errors=True)
                _extract(pkg, work)
                _replace_facedet_libs(work, dest)
            finally:
                shutil.rmtree(work, ignore_errors=True)
                for p in (pkg, pkg + ".part"):
                    try: os.remove(p)
                    except OSError: pass
            cv_src = "zip"
        else:
            pip = _pip_cmd()
            if not pip:
                raise RuntimeError("环境里没有 pip，无法自动安装 opencv；"
                                   "请手动安装 opencv-python-headless 后点「重新检测」")
            _set(state="installing", percent=0, speed=0,
                 message="pip 安装 opencv-python-headless（约 60MB）…")
            cmd = pip + ["install", "--no-cache-dir", "--disable-pip-version-check",
                         "--upgrade", "--target", dest, "opencv-python-headless>=4.5.4"]
            if source == "mirror":
                cmd += ["-i", PYPI_MIRROR]
            try:
                # 运行环境已有 numpy 就只装 opencv（避免把它降级覆盖）；
                # 打包版没有 numpy，这里 except 后不加 --no-deps，让它随 opencv 一起装
                import numpy  # noqa: F401

                cmd.append("--no-deps")
            except Exception:
                pass
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            assert proc.stdout is not None
            for raw in proc.stdout:
                _check_cancel()
                line = raw.decode("utf-8", "replace").strip()
                if line and ("Collecting" in line or "Downloading" in line
                             or "Installing" in line or "Successfully" in line
                             or "ERROR" in line.upper()):
                    _log(line[:160])
            rc = proc.wait()
            _check_cancel()
            if rc != 0:
                raise RuntimeError("pip 安装失败（退出码 %d），详见日志" % rc)
            cv_src = "pip"
        if dest not in sys.path:
            sys.path.insert(0, dest)   # 让当前进程立刻能 import 新装的 cv2

    # 模型：安装包已内置（_MEIPASS/assets 或 app/assets），只在真缺失时才补
    from . import faces as _faces

    model = _faces.model_path()
    if model.exists() and model.stat().st_size >= 100_000:
        _log("模型已就位（%s），跳过下载" % model.parent.name)
    else:
        target = os.path.join(dest, "face_detection_yunet_2023mar.onnx")
        _set(state="downloading", percent=0, downloaded=0, total=0,
             message="下载 YuNet 模型（227KB）…")
        last = ""
        got = False
        for url in MODEL_URLS:
            try:
                _log("下载 " + url)
                _download(url, target)
                if os.path.getsize(target) >= 100_000:
                    got = True
                    break
                _log("源返回内容异常（%d 字节），换下一个源" % os.path.getsize(target))
            except _Cancelled:
                raise
            except Exception as e:                       # noqa: BLE001 换下一个源
                last = str(e)
                _log("源失败：%s" % last[:140])
        if not got:
            raise RuntimeError("YuNet 模型下载失败：%s" % (last[:180] or "所有源都不可达"))

    from . import faces

    if not faces.available():
        raise RuntimeError("安装完成但人脸检测不可用（import cv2 或模型校验失败），请用「自检」定位")
    st = faces.status()
    size = _dir_size(dest)
    ver = _cv2_version_from_dir(dest) or st.get("version") or ""
    _record("facedet", version=ver, size=size, source=cv_src)
    return {"version": ver or "opencv", "size": size}


def _install_metatube(source: str) -> Dict[str, Any]:
    """下载官方 Release（镜像优先），解压出单文件服务端并登记。"""
    from . import metatube
    if metatube.running():
        metatube.stop()
    dest = metatube.component_dir()
    os.makedirs(dest, exist_ok=True)
    tmp = os.path.join(ext_root(), "_tmp", "metatube.zip")
    _fetch_archive(metatube.asset_urls(), tmp, "MetaTube %s" % metatube.VERSION)
    work = os.path.join(ext_root(), "_tmp", "metatube-x")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    _extract(tmp, work)
    # 压缩包里的名字带平台后缀（metatube-server-windows-amd64.exe），按前缀找
    exe = ""
    for root, _dirs, files in os.walk(work):
        for f in files:
            lf = f.lower()
            if lf.startswith("metatube-server") and (lf.endswith(".exe") or "." not in lf):
                exe = os.path.join(root, f)
                break
        if exe:
            break
    if not exe:
        raise ValueError("压缩包里没有 MetaTube 可执行文件")
    final = metatube.binary_path()
    shutil.copy2(exe, final)
    if os.name != "nt":
        os.chmod(final, 0o755)
    ver = metatube.probe_version(final)
    if not ver:
        raise ValueError("MetaTube 无法运行（可能被杀软拦截，请加白名单后重试）")
    _record("metatube", version=ver, size=_dir_size(dest), source="ext")
    shutil.rmtree(work, ignore_errors=True)
    try:
        os.remove(tmp)
    except OSError:
        pass
    # 已启用 + 托管模式：装完顺手拉起，省一次点击
    try:
        cfgm = load_config().get("metatube") or {}
        if cfgm.get("enabled") and str(cfgm.get("mode")) == "managed":
            metatube.start()
    except Exception:
        pass
    return {"version": ver}


_COMPONENT_LABELS = {
    "ffmpeg": "FFmpeg", "asr-libs": "语音识别依赖", "facedet": "人脸定位运行库",
    "metatube": "MetaTube", "asr-model-small": "语音模型 small",
    "asr-model-medium": "语音模型 medium", "bundle": "整合离线包", "update": "组件更新",
}


def _start_task(cid: str, fn: Any, *args: Any) -> Dict[str, Any]:
    """占用唯一任务通道并提交后台任务（同一时间只允许一个组件任务）。"""
    with _LOCK:
        if _TASK.get("running"):
            raise ValueError("已有组件任务在进行中：%s" % _TASK.get("cid"))
        _TASK.clear()
        _TASK.update({
            "running": True, "cid": cid, "state": "prepare", "percent": 0,
            "message": "准备中…", "downloaded": 0, "total": 0, "speed": 0,
            "cancel": False, "log": [], "started": int(time.time()),
        })
    submit_task(fn, *args)
    return {"ok": True}


def install(cid: str, source: str = "auto", target: str = "") -> Dict[str, Any]:
    if cid not in ("ffmpeg", "asr-libs", "asr-model-small", "asr-model-medium",
                   "metatube", "facedet"):
        raise ValueError("未知组件：%s" % cid)
    return _start_task(cid, _run_install, cid, str(source or "auto"))


def _do_install_one(cid: str, source: str) -> Dict[str, Any]:
    """执行单个组件的安装（下载 / 解压 / 登记），供单组件安装与批量更新复用。"""
    if cid == "ffmpeg":
        meta = _manifest_asset("ffmpeg")
        if meta.get("file"):
            try:
                return _install_ffmpeg_from_asset(meta)
            except _Cancelled:
                raise
            except Exception as e:                       # noqa: BLE001 清单包失败换官方源
                _log("清单独立包安装失败，改用官方源：%s" % str(e)[:120])
        return _install_ffmpeg(source)
    if cid == "asr-libs":
        return _install_asr_libs(source)
    if cid == "metatube":
        return _install_metatube(source)
    if cid == "facedet":
        return _install_facedet(source)
    return _install_model(cid.rsplit("-", 1)[-1])


def _run_install(cid: str, source: str) -> None:
    try:
        info = _do_install_one(cid, source)
        _set(running=False, state="done", percent=100,
             message="安装完成：%s" % (info.get("version") or ""), ended=int(time.time()))
        _log("安装完成")
    except _Cancelled:
        _set(running=False, state="cancelled", message="已取消", ended=int(time.time()))
    except Exception as e:                               # noqa: BLE001 任务层兜底
        _set(running=False, state="failed", message=str(e)[:300], ended=int(time.time()))
        _log("失败：" + str(e)[:160])


# ------------------------------------------------------------------ 一键装齐 / 增量更新
def install_all() -> Dict[str, Any]:
    """新用户一键装齐：下载整合包（校验 SHA256）→ 按 manifest 导入全部组件。

    已就绪且版本与包内一致的组件会跳过（不重复搬运），老用户也能用它整体升级。
    """
    return _start_task("bundle", _run_bundle_download_install)


def _run_bundle_download_install() -> None:
    try:
        result = _do_download_bundle_install()
        _set(running=False, state="done", percent=100,
             message="安装完成：%s" % result["summary"], ended=int(time.time()))
        _log("安装完成 " + result["summary"])
    except _Cancelled:
        _set(running=False, state="cancelled", message="已取消", ended=int(time.time()))
    except Exception as e:                               # noqa: BLE001 任务层兜底
        _set(running=False, state="failed", message=str(e)[:300], ended=int(time.time()))
        _log("失败：" + str(e)[:160])


def _do_download_bundle_install() -> Dict[str, Any]:
    """按远端清单下载整合包 → 校验大小与 SHA256 → 导入（已最新的组件跳过）。"""
    _set(state="prepare", percent=0, message="获取最新组件清单…", downloaded=0, total=0)
    remote = fetch_remote_manifest(force=True)
    if not remote.get("ok"):
        raise RuntimeError("获取组件清单失败：%s" % (remote.get("error") or "网络不可用"))
    fname = os.path.basename(str(remote.get("file") or ""))
    if not fname:
        raise RuntimeError("组件清单缺少整合包文件名")
    size = int(remote.get("size") or 0)
    sha = str(remote.get("sha256") or "").lower()
    arch = os.path.join(ext_root(), "_tmp")
    os.makedirs(arch, exist_ok=True)
    _check_disk_space(arch, max(size * 3, 512 * 1024 * 1024), "整合包安装")
    dest = os.path.join(arch, fname)
    _set(state="downloading", percent=0, message="准备下载整合包…", downloaded=0, total=size)
    got = ""
    last = ""
    for i, url in enumerate(_asset_urls(fname)):
        target = dest if i == 0 else "%s.%d" % (dest, i)
        try:
            _log("下载 " + url)
            if i > 0:
                # 换源时不沿用上一个源的半成品
                for p in (target, target + ".part"):
                    try: os.remove(p)
                    except OSError: pass
            _download(url, target)
            if size and os.path.getsize(target) != size:
                raise RuntimeError("文件大小不符（期望 %d，实际 %d）" % (size, os.path.getsize(target)))
            if sha:
                _set(state="verifying", percent=100, message="校验文件完整性…")
                if _sha256_file(target).lower() != sha:
                    raise RuntimeError("SHA256 校验失败（文件可能损坏或被篡改）")
            got = target
            break
        except _Cancelled:
            raise
        except Exception as e:                           # noqa: BLE001 换下一个源
            last = str(e)[:200]
            _log("源失败：%s" % last)
            for p in (target, target + ".part"):
                try: os.remove(p)
                except OSError: pass
    if not got:
        raise RuntimeError("整合包下载失败：%s" % (last or "所有下载源都不可达"))
    try:
        return _do_import_bundle(got)
    finally:
        for p in (got, got + ".part"):
            try: os.remove(p)
            except OSError: pass


def update_all() -> Dict[str, Any]:
    """只更新有变化的组件：逐一下载各自的独立包（不重新下载整个整合包）。"""
    up = updates(force=True)
    if not up.get("ok"):
        raise ValueError("获取组件清单失败：%s" % (up.get("error") or "网络不可用"))
    ids = list(up.get("updatable") or [])
    if not ids:
        raise ValueError("所有组件均已是最新，无需更新")
    return _start_task("update", _run_update_all, ids)


def _run_update_all(ids: List[str]) -> None:
    done: List[str] = []
    failed: Dict[str, str] = {}
    total = len(ids)
    try:
        for i, cid in enumerate(ids, 1):
            _check_cancel()
            label = _COMPONENT_LABELS.get(cid, cid)
            _set(state="downloading", percent=0, downloaded=0, total=0,
                 message="更新 %s（%d/%d）…" % (label, i, total))
            try:
                info = _do_install_one(cid, "auto")
                done.append(cid)
                _log("%s 更新完成 %s" % (label, info.get("version") or ""))
            except _Cancelled:
                raise
            except Exception as e:                       # noqa: BLE001 单组件失败继续下一个
                failed[cid] = str(e)[:160]
                _log("%s 更新失败：%s" % (label, str(e)[:140]))
        summary = "更新 %d 个组件%s" % (len(done), ("，失败 %d" % len(failed)) if failed else "")
        _set(running=False, state="done", percent=100, message=summary, ended=int(time.time()))
        _log("更新完成 " + summary)
    except _Cancelled:
        _set(running=False, state="cancelled", message="已取消", ended=int(time.time()))
    except Exception as e:                               # noqa: BLE001 任务层兜底
        _set(running=False, state="failed", message=str(e)[:300], ended=int(time.time()))
        _log("失败：" + str(e)[:160])


# ------------------------------------------------------------------ 导入 / 卸载
# ------------------------------------------------------------------ 整合离线包

def import_bundle(src: str) -> Dict[str, Any]:
    """导入整合离线包（tools/build_ext_bundle.py 的产物）：一次导入全部组件。

    与单组件导入共用任务通道（cid='bundle'），前端进度条可见「导入 xx（2/4）…」。
    已就绪且版本与包内一致的组件会跳过。
    """
    src = str(src or "").strip().strip('"')
    if not src or not os.path.exists(src):
        raise ValueError("路径不存在：%s" % src)
    # 空间预检：解压到临时目录 + 安装副本 ≈ 2~3 倍包体（上传路径另有 3 倍预检）
    try:
        is_file = os.path.isfile(src)
        size = os.path.getsize(src) if is_file else _dir_size(src)
        _check_disk_space(ext_root(), max(size * (3 if is_file else 2), 256 * 1024 * 1024),
                          "导入整合包")
    except RuntimeError as e:
        raise ValueError(str(e))
    except OSError:
        pass
    return _start_task("bundle", _run_bundle_import, src)


def _maybe_remove_uploaded_bundle(src: str) -> None:
    """后台整合包任务结束后删除上传的临时包，释放 NAS / 小数据卷空间。

    只删 ``ext_root()/_tmp/uploads/`` 里的文件：用户填的服务器路径（可能是
    NAS 共享目录里的原包）绝不能碰。
    """
    try:
        updir = os.path.abspath(os.path.join(ext_root(), "_tmp", "uploads"))
        p = os.path.abspath(src)
        if os.path.commonpath([p, updir]) == updir and os.path.isfile(p):
            os.remove(p)
    except (OSError, ValueError):
        pass


def _run_bundle_import(src: str) -> None:
    try:
        result = _do_import_bundle(src)
        _set(running=False, state="done", percent=100,
             message="导入完成：%s" % result["summary"], ended=int(time.time()))
        _log("导入完成 " + result["summary"])
    except _Cancelled:
        _set(running=False, state="cancelled", message="已取消", ended=int(time.time()))
    except Exception as e:                               # noqa: BLE001 任务层兜底
        _set(running=False, state="failed", message=str(e)[:300], ended=int(time.time()))
        _log("失败：" + str(e)[:160])
    finally:
        _maybe_remove_uploaded_bundle(src)


def _do_import_bundle(src: str) -> Dict[str, Any]:
    src = str(src or "").strip().strip('"')
    if not src or not os.path.exists(src):
        raise ValueError("路径不存在：%s" % src)
    _set(state="extracting", message="读取整合包…")
    work = os.path.join(ext_root(), "_tmp", "bundle")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    if zipfile.is_zipfile(src):
        _extract(src, work)
    else:
        shutil.copytree(src, work)

    mf = os.path.join(work, "manifest.json")
    if not os.path.isfile(mf):
        raise ValueError("这不是整合离线包（缺 manifest.json）——单个组件请用各自的「手动导入」")
    try:
        with open(mf, encoding="utf-8") as f:
            manifest = json.loads(f.read() or "{}")
    except Exception:
        raise ValueError("manifest.json 解析失败")
    comps = manifest.get("components") or {}
    if not comps:
        raise ValueError("manifest.json 里没有组件清单")

    labels = _COMPONENT_LABELS
    current = {c["id"]: c for c in status().get("components") or []}
    records = (_load_manifest().get("components") or {})
    installed: Dict[str, Any] = {}
    skipped: List[str] = []
    failed: Dict[str, str] = {}
    total = len(comps)
    for idx, (cid, meta) in enumerate(comps.items(), 1):
        _check_cancel()
        label = labels.get(cid, cid)
        want_ver = str((meta or {}).get("version") or "")
        have_ver = str((records.get(cid) or {}).get("version") or "")
        cur_ready = (current.get(cid) or {}).get("state") == "ready"
        if cur_ready and want_ver and have_ver == want_ver:
            skipped.append(cid)
            _log("%s 已是最新（%s），跳过" % (label, want_ver))
            continue
        sub = os.path.join(work, str((meta or {}).get("dir") or cid))
        _set(message="导入 %s（%d/%d）…" % (label, idx, total))
        try:
            installed[cid] = _import_bundle_component(cid, sub, meta or {})
            _log("%s 导入完成" % label)
        except Exception as e:                           # noqa: BLE001 单组件失败不中断
            failed[cid] = str(e)[:160]
            _log("%s 导入失败：%s" % (label, str(e)[:140]))

    try:
        fd = component_dir("facedet")
        if os.path.isdir(fd) and fd not in sys.path:
            sys.path.insert(0, fd)
    except Exception:
        pass
    shutil.rmtree(work, ignore_errors=True)
    parts = []
    if installed:
        parts.append("%d 个组件" % len(installed))
    if skipped:
        parts.append("跳过 %d 个已最新" % len(skipped))
    if failed:
        parts.append("失败 %d" % len(failed))
    summary = "，".join(parts) or "无变化"
    return {"installed": installed, "skipped": skipped, "failed": failed, "summary": summary}


def _import_bundle_component(cid: str, sub: str, meta: Optional[Dict[str, Any]] = None) -> int:
    """把整合包里某组件的目录安装到位，返回搬动的文件数。"""
    meta = meta or {}
    if not os.path.isdir(sub):
        raise ValueError("包内缺少目录 %s" % os.path.basename(sub))
    if cid == "ffmpeg":
        d = component_dir("ffmpeg")
        os.makedirs(d, exist_ok=True)
        n = 0
        for f in os.listdir(sub):
            s = os.path.join(sub, f)
            if os.path.isfile(s):
                shutil.copy2(s, os.path.join(d, f))
                n += 1
        exe = os.path.join(d, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if not os.path.isfile(exe):
            raise ValueError("目录里没有 ffmpeg 可执行文件")
        ver = _ffmpeg_version(exe)
        if not ver:
            raise ValueError("ffmpeg 无法运行（缺系统依赖？）")
        _record("ffmpeg", version=ver, size=_dir_size(d), source="bundle")
        return n
    if cid == "metatube":
        from . import metatube

        exe = ""
        for root, _dirs, files in os.walk(sub):
            for f in files:
                lf = f.lower()
                if lf.startswith("metatube-server") and (lf.endswith(".exe") or "." not in lf):
                    exe = os.path.join(root, f)
                    break
            if exe:
                break
        if not exe:
            raise ValueError("目录里没有 MetaTube 可执行文件")
        d = metatube.component_dir()
        os.makedirs(d, exist_ok=True)
        shutil.copy2(exe, metatube.binary_path())
        if os.name != "nt":
            os.chmod(metatube.binary_path(), 0o755)
        ver = metatube.probe_version(metatube.binary_path()) or str(meta.get("version") or "unknown")
        _record("metatube", version=ver, size=_dir_size(d), source="bundle")
        return 1
    if cid == "asr-libs":
        if not _has_pkg(sub, "faster_whisper"):
            raise ValueError("目录里没有 faster_whisper 包")
        d = component_dir("asr-libs")
        shutil.rmtree(d, ignore_errors=True)
        shutil.copytree(sub, d)
        _record("asr-libs", version=_asr_libs_version(d), size=_dir_size(d), source="bundle")
        return sum(len(fs) for _r, _ds, fs in os.walk(d))
    if cid == "facedet":
        if dest_cv2_missing(sub):
            raise ValueError("目录里没有 cv2 包")
        d = component_dir("facedet")
        _replace_facedet_libs(sub, d)                    # 保留已导入的 YuNet 模型
        ver = _cv2_version_from_dir(d) or str(meta.get("version") or "opencv-libs")
        _record("facedet", version=ver, size=_dir_size(d), source="bundle")
        return sum(len(fs) for _r, _ds, fs in os.walk(d))
    if cid.startswith("asr-model-"):
        size = cid.rsplit("-", 1)[-1]
        if not os.path.isfile(os.path.join(sub, "model.bin")):
            raise ValueError("目录里没有 model.bin")
        d = os.path.join(str(DATA_DIR), "models", "faster-whisper-%s" % size)
        shutil.rmtree(d, ignore_errors=True)
        shutil.copytree(sub, d)
        _record(cid, version=size, size=_dir_size(d), source="bundle")
        return 1
    raise ValueError("整合包里有未知组件：%s" % cid)


def dest_cv2_missing(d: str) -> bool:
    return not os.path.isdir(os.path.join(d, "cv2"))


def import_component(cid: str, src: str) -> Dict[str, Any]:
    """手动导入：zip 包或已解压 / 已存在的目录。"""
    src = str(src or "").strip().strip('"')
    if not src or not os.path.exists(src):
        raise ValueError("路径不存在：%s" % src)
    if cid == "ffmpeg":
        name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
        if zipfile.is_zipfile(src) or tarfile.is_tarfile(src):
            tmp = os.path.join(ext_root(), "_tmp", "ffmpeg-import")
            shutil.rmtree(tmp, ignore_errors=True)
            _extract(src, tmp)
            src = tmp
        exe = _find_file(src, name)
        probe = _find_file(src, "ffprobe.exe" if os.name == "nt" else "ffprobe")
        if not exe:
            raise ValueError("目录里没找到 ffmpeg 可执行文件")
        final_bin = component_dir("ffmpeg")
        shutil.rmtree(os.path.dirname(final_bin), ignore_errors=True)
        os.makedirs(final_bin, exist_ok=True)
        for f in (exe, probe):
            if f and os.path.isfile(f):
                shutil.copy2(f, os.path.join(final_bin, os.path.basename(f)))
        ver = _ffmpeg_version(os.path.join(final_bin, name))
        if not ver:
            raise ValueError("ffmpeg 无法运行（缺系统依赖？）")
        _record("ffmpeg", version=ver, size=_dir_size(final_bin), source="import")
        return {"version": ver}
    if cid == "metatube":
        from . import metatube
        if zipfile.is_zipfile(src) or tarfile.is_tarfile(src):
            tmp = os.path.join(ext_root(), "_tmp", "metatube-import")
            shutil.rmtree(tmp, ignore_errors=True)
            os.makedirs(tmp, exist_ok=True)
            _extract(src, tmp)
            src = tmp
        exe = ""
        for root, _dirs, files in os.walk(src):
            for f in files:
                lf = f.lower()
                if lf.startswith("metatube-server") and (lf.endswith(".exe") or "." not in lf):
                    exe = os.path.join(root, f)
                    break
            if exe:
                break
        if not exe:
            raise ValueError("目录里没有 MetaTube 可执行文件")
        dest = metatube.component_dir()
        os.makedirs(dest, exist_ok=True)
        shutil.copy2(exe, metatube.binary_path())
        if os.name != "nt":
            os.chmod(metatube.binary_path(), 0o755)
        ver = metatube.probe_version(metatube.binary_path())
        if not ver:
            raise ValueError("MetaTube 无法运行（可能被杀软拦截）")
        _record("metatube", version=ver, size=_dir_size(dest), source="import")
        return {"version": ver}

    if cid == "asr-libs":
        if zipfile.is_zipfile(src):
            tmp = os.path.join(ext_root(), "_tmp", "asr-import")
            shutil.rmtree(tmp, ignore_errors=True)
            _extract(src, tmp)
            src = tmp
        # 允许给外层目录（一层以内找得到 faster_whisper 即可）
        root = src
        if not _has_pkg(root, "faster_whisper"):
            found = False
            for d in os.listdir(src) if os.path.isdir(src) else []:
                sub = os.path.join(src, d)
                if os.path.isdir(sub) and _has_pkg(sub, "faster_whisper"):
                    root, found = sub, True
                    break
            if not found:
                raise ValueError("目录里没找到 faster_whisper 包")
        dest = component_dir("asr-libs")
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(root, dest)
        ver = _asr_libs_version(dest)
        _record("asr-libs", version=ver, size=_dir_size(dest), source="import")
        return {"version": ver}
    if cid.startswith("asr-model-"):
        size = cid.rsplit("-", 1)[-1]
        if os.path.isfile(src) and os.path.basename(src) == "model.bin":
            src = os.path.dirname(src)
        if not os.path.isfile(os.path.join(src, "model.bin")):
            raise ValueError("目录里没有 model.bin")
        dest = component_dir(cid)
        os.makedirs(dest, exist_ok=True)
        if os.path.normpath(src) != os.path.normpath(dest):
            for f in os.listdir(src):
                s, t = os.path.join(src, f), os.path.join(dest, f)
                if os.path.isfile(t) or not os.path.isfile(s):
                    continue
                # 大文件移动代替复制（同盘瞬时完成，跨盘也省一次写）
                if os.path.getsize(s) > 64 * 1048576:
                    shutil.move(s, t)
                else:
                    shutil.copy2(s, t)
        _record(cid, version=size, size=_dir_size(dest), source="import")
        return {"version": size}
    if cid == "facedet":
        # 两类内容都能导入：① opencv 运行库 zip（内含 cv2/，打包版离线安装用）；
        # ② YuNet 模型 onnx（或包含它的 zip / 目录）。按内容自动判断。
        dest = component_dir("facedet")
        os.makedirs(dest, exist_ok=True)
        name = "face_detection_yunet_2023mar.onnx"
        work = src
        if zipfile.is_zipfile(src) or os.path.isdir(src):
            tmp = os.path.join(ext_root(), "_tmp", "facedet-import")
            shutil.rmtree(tmp, ignore_errors=True)
            os.makedirs(tmp, exist_ok=True)
            if zipfile.is_zipfile(src):
                _extract(src, tmp)
            else:
                shutil.copytree(src, tmp)
            work = tmp

        # ① 运行库：解压根目录（或其一）有 cv2/ 就按运行库处理
        cv2dir = _find_dir(work, "cv2")
        if cv2dir:
            root = os.path.dirname(cv2dir)
            _replace_facedet_libs(root, dest)            # 保留已导入的 YuNet 模型
            if dest not in sys.path:
                sys.path.insert(0, dest)
            ver = _cv2_version_from_dir(dest) or "opencv-libs"
            _record("facedet", version=ver, size=_dir_size(dest), source="import")
            return {"version": ver}

        # ② 模型 onnx
        srcf = _find_file(work, name) if work != src else src
        if not srcf and os.path.isfile(src):
            srcf = src
        if not (srcf and os.path.isfile(srcf) and srcf.lower().endswith(".onnx")
                and os.path.getsize(srcf) >= 100_000):
            raise ValueError("没有找到 opencv 运行库（cv2/），也不是有效的 %s" % name)
        shutil.copy2(srcf, os.path.join(dest, name))
        ver = _cv2_version_from_dir(dest) or "yunet-2023mar"
        _record("facedet", version=ver, size=_dir_size(dest), source="import")
        return {"version": ver}
    raise ValueError("未知组件：%s" % cid)


def uninstall(cid: str) -> Dict[str, Any]:
    if cid == "ffmpeg":
        shutil.rmtree(os.path.dirname(component_dir(cid)), ignore_errors=True)
    elif cid == "asr-libs":
        shutil.rmtree(component_dir(cid), ignore_errors=True)
    elif cid == "metatube":
        from . import metatube
        metatube.stop()
        shutil.rmtree(component_dir(cid), ignore_errors=True)
    elif cid == "facedet":
        # 只删组件目录里的东西：全局 pip 装的 opencv 不属于组件系统管
        shutil.rmtree(component_dir(cid), ignore_errors=True)
    elif cid.startswith("asr-model-"):
        # 只删默认位置的模型；用户自定义 model_dir 里的东西不属于组件系统管
        dest = component_dir(cid)
        default_root = os.path.join(str(DATA_DIR), "models")
        if os.path.normpath(dest).startswith(os.path.normpath(default_root)):
            shutil.rmtree(dest, ignore_errors=True)
        else:
            raise ValueError("该模型在自定义目录（asr.model_dir），请自行删除")
    else:
        raise ValueError("未知组件：%s" % cid)
    _forget(cid)
    return {"ok": True}
