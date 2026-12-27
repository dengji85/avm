# -*- coding: utf-8 -*-
"""全量备份包 / 一键恢复 / 异地备份（后台长任务 + 进度轮询 + 可取消）。

设计要点：
  * 备份包是一个 zip，内含 SQLite 在线一致性快照（sqlite3.Connection.backup，
    不是直接拷 library.db，避免 WAL 中间态）、配置、令牌与不可再生的媒体资产
    （封面 / 海报 / 头像 / 字幕 / 广告证据），以及带 SHA256 的 manifest.json；
  * 可重建的大块缓存（logs / remux / asr / chrome_profile / stream_cache /
    ext / models）默认不进包，避免备份动辄几 GB；
  * 恢复前先做「恢复前快照」，再校验包内每个文件的 SHA256 与源库完整性，
    最后用在线 backup() 写回当前库；任何一步失败都不会破坏现有数据；
  * 异地目标支持本地 / 网络挂载目录与 WebDAV（requests，零新依赖）；
    凭据不进日志、不随 GET /config 明文下发。

状态契约与前端轮询对齐：running / total / done / percent / message / cancel。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests

from . import notify
from .config import (DATA_DIR, DB_PATH, load_config, outbound_verify_tls)
from .db import db
from .proxy import proxies_for
from .threadpool import submit_long, submit_task

FORMAT = "avm-backup"
MANIFEST_VERSION = 1
BACKUP_DIR = DATA_DIR / "backups"
SCHEDULE_FILE = DATA_DIR / "backup_schedule.json"
NAME_RE = re.compile(r"^avm-backup-(\d{8}-\d{6})-([a-z]+)\.zip$")

# 备份包内的文件清单（相对 DATA_DIR）。这些都是数据资产或运行凭据，丢了要重来。
CORE_FILES = ("library.db", "config.json", "access_token.txt",
              "api_keys.json", "site_cookies.json", "subscription_schedule.json")
# 凭据类文件：默认不随备份包打包（避免推送到 WebDAV / 转发备份包时泄露）；
# 需要整机迁移时可在备份参数里显式 include_secrets。
SECRET_FILES = ("access_token.txt", "api_keys.json", "site_cookies.json")
CONFIG_FILES = ("config.json", "access_token.txt", "api_keys.json",
                "site_cookies.json", "subscription_schedule.json")
_SECRET_SENTINEL = "***"
CORE_DIRS = ("covers", "avatars", "fanarts", "subs", "sub_covers", "adcheck")
# 可选：预览缩略图（可重建但耗时）——默认随封面一起进包，covers/preview 已在 covers 内

_JOB: Dict[str, Any] = {
    "running": False,
    "phase": "",
    "total": 0,
    "done": 0,
    "percent": 0,
    "message": "",
    "cancel": False,
    "current": "",
    "started_at": 0,
    "finished_at": 0,
    "last_file": "",
    "error": "",
    "remote_errors": [],
}

_LOCK = threading.Lock()
_OP_LOCK = threading.Lock()          # 备份 / 恢复互斥，防止并发改写同一份库


class _Cancelled(Exception):
    """用户主动取消（与失败区分：取消不标 error，也不发失败通知）。"""


def _set(**fields: Any) -> None:
    with _LOCK:
        _JOB.update(fields)


def state() -> Dict[str, Any]:
    with _LOCK:
        return dict(_JOB)


def cancel() -> Dict[str, Any]:
    _set(cancel=True, message="正在取消…")
    return state()


def _cancelled() -> bool:
    with _LOCK:
        return bool(_JOB.get("cancel"))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _display_time(stamp: str) -> str:
    try:
        return datetime.strptime(stamp, "%Y%m%d-%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return stamp


def _snapshot_db(dest: Path) -> None:
    """用 SQLite 在线备份 API 生成一致性快照，避免拷贝 WAL 中间态。"""
    src = sqlite3.connect("file:%s?mode=ro" % DB_PATH.as_posix(), uri=True)
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _db_stats(db_file: Path) -> Dict[str, Any]:
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_file.as_posix(), uri=True)
        try:
            check = conn.execute("PRAGMA integrity_check").fetchone()
            tables = {}
            for (name,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
                try:
                    tables[name] = conn.execute('SELECT COUNT(*) FROM "%s"' % name).fetchone()[0]
                except sqlite3.Error:
                    tables[name] = -1
            return {"integrity": str(check[0]) if check else "unknown", "tables": tables}
        finally:
            conn.close()
    except sqlite3.Error as e:
        return {"integrity": "error: %s" % e, "tables": {}}


def _collect_entries(snapshot: Path, include_secrets: bool = False,
                     config_path: Optional[Path] = None) -> List[Tuple[str, Path]]:
    """列出要打包的 (zip 内相对路径, 磁盘路径)，按固定顺序去重。

    默认不打包 SECRET_FILES；config.json 传 config_path 时用脱敏副本代替。
    """
    out: List[Tuple[str, Path]] = []
    seen = set()

    def add(arc: str, path: Path) -> None:
        if arc in seen or not path.is_file():
            return
        seen.add(arc)
        out.append((arc, path))

    add("library.db", snapshot)
    add("config.json", config_path or (DATA_DIR / "config.json"))
    for name in CORE_FILES:
        if name in ("library.db", "config.json"):
            continue
        if not include_secrets and name in SECRET_FILES:
            continue
        add(name, DATA_DIR / name)
    for dname in CORE_DIRS:
        base = DATA_DIR / dname
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*"), key=lambda x: x.as_posix()):
            if p.is_file():
                add(p.relative_to(DATA_DIR).as_posix(), p)
    return out


# ------------------------------------------------------------------ 凭据脱敏

def _mask_secrets(obj: Any, key: str = "") -> Any:
    """备份用配置脱敏：密钥字段与通知渠道 URL 替换成占位符 ``***``。

    恢复时遇到 ``***`` 会保留本机当前值，所以不会把占位符写进真实配置。
    """
    from .logs import _is_secret_key
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            secret = _is_secret_key(k) or (
                key == "channels" and kl in ("url", "webhook", "endpoint"))
            if secret:
                if isinstance(v, (dict, list)):
                    out[k] = _SECRET_SENTINEL
                elif v in (None, "", False, 0):
                    out[k] = v
                else:
                    out[k] = _SECRET_SENTINEL
            else:
                out[k] = _mask_secrets(v, kl)
        return out
    if isinstance(obj, list):
        return [_mask_secrets(x, key) for x in obj]
    return obj


def _merge_masked(current: Any, incoming: Any) -> Any:
    """恢复脱敏配置：incoming 里的 ``***`` 保留 current 的本机值。"""
    if incoming == _SECRET_SENTINEL:
        if isinstance(current, (dict, list)):
            return current
        return current if current not in (None, "") else ""
    if isinstance(incoming, dict):
        cur = current if isinstance(current, dict) else {}
        out: Dict[str, Any] = dict(cur)
        for k, v in incoming.items():
            if v == _SECRET_SENTINEL:
                out[k] = cur.get(k, "")
            elif isinstance(v, (dict, list)):
                out[k] = _merge_masked(cur.get(k), v)
            else:
                out[k] = v
        return out
    if isinstance(incoming, list):
        cur_list = current if isinstance(current, list) else []
        if incoming and all(isinstance(x, dict) for x in incoming):
            def ident(x: Dict[str, Any]):
                for k in ("id", "name", "type"):
                    if x.get(k) not in (None, ""):
                        return k, str(x.get(k))
                return None
            cur_map = {}
            for x in cur_list:
                if isinstance(x, dict) and ident(x):
                    cur_map[ident(x)] = x
            return [_merge_masked(cur_map.get(ident(x)) if ident(x) else None, x)
                    for x in incoming]
        return incoming
    return incoming


def _sanitized_config_file(dest: Path) -> None:
    cfg = load_config(refresh=True)
    dest.write_text(json.dumps(_mask_secrets(cfg), ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _list_local() -> List[Dict[str, Any]]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    out: List[Dict[str, Any]] = []
    for p in BACKUP_DIR.glob("avm-backup-*.zip"):
        m = NAME_RE.match(p.name)
        try:
            st = p.stat()
        except OSError:
            continue
        out.append({
            "name": p.name,
            "created_at": _display_time(m.group(1)) if m else "",
            "trigger": m.group(2) if m else "manual",
            "size": st.st_size,
            "mtime": st.st_mtime,
        })
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def list_backups() -> Dict[str, Any]:
    """本地备份列表 + 定时状态。"""
    items = _list_local()
    return {"ok": True, "items": items, "dir": str(BACKUP_DIR), "schedule": schedule_state()}


def schedule_state() -> Dict[str, Any]:
    """定时备份状态：上次执行时间、表达式、下次触发预览所需信息。"""
    cfg = (load_config().get("backup") or {})
    auto = cfg.get("auto") or {}
    last = ""
    try:
        data = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8")) if SCHEDULE_FILE.exists() else {}
        last = str(data.get("last_run") or "")
    except Exception:  # noqa: BLE001
        pass
    return {
        "enabled": bool(auto.get("enabled", False)),
        "cron": str(auto.get("cron") or "0 3 * * *"),
        "keep": int(auto.get("keep") or 7),
        "last_run": last,
        "running": bool(_JOB.get("running")),
    }


def mark_ran() -> None:
    try:
        SCHEDULE_FILE.write_text(
            json.dumps({"last_run": datetime.now().strftime("%Y-%m-%d %H:%M")}, ensure_ascii=False),
            encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ 异地目标

def _dest_headers(dest: Dict[str, Any]) -> Dict[str, str]:
    h: Dict[str, str] = {}
    user = str(dest.get("username") or "").strip()
    pwd = str(dest.get("password") or "")
    if user or pwd:
        import base64
        token = base64.b64encode(("%s:%s" % (user, pwd)).encode("utf-8")).decode("ascii")
        h["Authorization"] = "Basic " + token
    return h


def _dest_request(method: str, dest: Dict[str, Any], url: str,
                  **kwargs: Any) -> requests.Response:
    kwargs.setdefault("timeout", (10, 60))
    kwargs.setdefault("headers", _dest_headers(dest))
    kwargs["verify"] = outbound_verify_tls()
    kwargs["proxies"] = proxies_for(url)
    return requests.request(method, url, **kwargs)


def test_destination(dest: Dict[str, Any]) -> Dict[str, Any]:
    """测试目标是否可写（local 试写小文件，webdav 试 MKCOL + PUT + DELETE）。"""
    dtype = str(dest.get("type") or "")
    name = str(dest.get("name") or dtype)
    try:
        if dtype == "local":
            base = Path(str(dest.get("path") or "")).expanduser()
            if not str(dest.get("path") or "").strip():
                return {"ok": False, "name": name, "error": "未填写目录路径"}
            base.mkdir(parents=True, exist_ok=True)
            probe = base / (".avm-test-%d" % int(time.time() * 1000))
            probe.write_bytes(b"avm backup test\n")
            probe.unlink()
            return {"ok": True, "name": name, "message": "目录可写"}
        if dtype == "webdav":
            url = str(dest.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                return {"ok": False, "name": name, "error": "WebDAV 地址需以 http:// 或 https:// 开头"}
            # 目录末尾补 /，MKCOL 失败（已存在或不支持）不视为错误
            folder = url.rstrip("/") + "/"
            try:
                r = _dest_request("MKCOL", dest, folder)
                if r.status_code not in (200, 201, 204, 301, 405, 409):
                    return {"ok": False, "name": name,
                            "error": "创建目录失败（HTTP %d）" % r.status_code}
            except requests.RequestException:
                pass
            probe = folder + ".avm-test-%d.txt" % int(time.time() * 1000)
            r = _dest_request("PUT", dest, probe, data=b"avm backup test\n")
            if r.status_code not in (200, 201, 204):
                return {"ok": False, "name": name,
                        "error": "写入失败（HTTP %d）" % r.status_code}
            try:
                _dest_request("DELETE", dest, probe)
            except requests.RequestException:
                pass
            return {"ok": True, "name": name, "message": "WebDAV 可写"}
        return {"ok": False, "name": name, "error": "不支持的目标类型：%s" % dtype}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "name": name, "error": str(e)[:200]}


def _push_one(dest: Dict[str, Any], zip_path: Path) -> None:
    dtype = str(dest.get("type") or "")
    if dtype == "local":
        base = Path(str(dest.get("path") or "")).expanduser()
        base.mkdir(parents=True, exist_ok=True)
        target = base / zip_path.name
        tmp = base / (zip_path.name + ".part")
        shutil.copy2(zip_path, tmp)
        tmp.replace(target)
        return
    if dtype == "webdav":
        folder = str(dest.get("url") or "").strip().rstrip("/") + "/"
        try:
            r = _dest_request("MKCOL", dest, folder)
            if r.status_code not in (200, 201, 204, 301, 405, 409):
                raise RuntimeError("创建目录失败（HTTP %d）" % r.status_code)
        except requests.RequestException:
            pass
        with zip_path.open("rb") as f:
            r = _dest_request("PUT", dest, folder + zip_path.name, data=f)
        if r.status_code not in (200, 201, 204):
            raise RuntimeError("上传失败（HTTP %d）" % r.status_code)
        return
    raise RuntimeError("不支持的目标类型：%s" % dtype)


def _selected_destinations(cfg: Dict[str, Any], ids: Optional[Iterable[str]]) -> List[Dict[str, Any]]:
    all_dests = (cfg.get("backup") or {}).get("destinations") or []
    if ids is None:
        return [d for d in all_dests if isinstance(d, dict) and d.get("enabled", True)]
    want = set(str(x) for x in ids)
    return [d for d in all_dests
            if isinstance(d, dict) and str(d.get("id") or "") in want]


def _cleanup_old(keep: int) -> int:
    items = _list_local()
    # 保留最近 1 份 prerestore（恢复前快照），避免刚恢复完就没有回退点
    protected = next((x["name"] for x in items if x["trigger"] == "prerestore"), None)
    candidates = [x for x in items if x["name"] != protected]
    removed = 0
    for item in candidates[max(1, keep):]:
        try:
            (BACKUP_DIR / item["name"]).unlink()
            removed += 1
        except OSError:
            pass
    return removed


# ------------------------------------------------------------------ 创建备份

def start(trigger: str = "manual", destination_ids: Optional[List[str]] = None,
          include_secrets: Optional[bool] = None) -> Dict[str, Any]:
    """启动备份任务；已在跑时返回当前进度（幂等）。

    include_secrets=None 时按配置 backup.include_secrets（默认关闭）决定是否把
    访问令牌 / API Key / 站点 Cookie 打进备份包。
    """
    with _LOCK:
        if _JOB.get("running"):
            return dict(_JOB)
    if not _OP_LOCK.acquire(blocking=False):
        _set(message="恢复或备份进行中，请稍候…")
        return state()
    with _LOCK:
        _JOB.update({
            "running": True, "phase": "prepare", "total": 0, "done": 0, "percent": 0,
            "message": "准备备份…", "cancel": False, "current": "",
            "started_at": int(time.time()), "finished_at": 0, "error": "",
            "remote_errors": [],
        })
    submit_long(_run_create, trigger, destination_ids, include_secrets)
    return state()


def _run_create(trigger: str, destination_ids: Optional[List[str]],
                include_secrets: Optional[bool] = None) -> None:
    try:
        _create_locked(trigger=trigger, destination_ids=destination_ids, notify_done=True,
                       include_secrets=include_secrets)
    except Exception as e:  # noqa: BLE001
        _set(running=False, phase="error", message="备份失败：" + str(e)[:200],
             error=str(e)[:500], finished_at=int(time.time()))
        notify.event("backup_done", "片匣：备份失败", str(e)[:200])
    finally:
        try:
            _OP_LOCK.release()
        except RuntimeError:
            pass


def _create_locked(trigger: str = "manual",
                   destination_ids: Optional[List[str]] = None,
                   notify_done: bool = True,
                   include_secrets: Optional[bool] = None) -> Dict[str, Any]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if not DB_PATH.exists():
        raise RuntimeError("数据库不存在：%s" % DB_PATH)

    cfg = load_config()
    if include_secrets is None:
        include_secrets = bool((cfg.get("backup") or {}).get("include_secrets"))
    include_secrets = bool(include_secrets)
    # 触发类型统一成小写字母：文件名、manifest 与清理保护使用同一个值（如 pre-restore → prerestore）
    trigger = re.sub(r"[^a-z]", "", str(trigger or "")) or "manual"
    stamp = _now_stamp()
    name = "avm-backup-%s-%s.zip" % (stamp, trigger)
    zip_path = BACKUP_DIR / name
    snapshot = BACKUP_DIR / (".snapshot-%s.db" % stamp)
    sanitized_cfg = BACKUP_DIR / (".snapshot-%s-config.json" % stamp)

    _set(phase="snapshot", message="正在生成数据库一致性快照…")
    try:
        _snapshot_db(snapshot)
        if not include_secrets:
            _sanitized_config_file(sanitized_cfg)
        entries = _collect_entries(
            snapshot, include_secrets=include_secrets,
            config_path=None if include_secrets else sanitized_cfg)
        total = max(1, len(entries))
        _set(total=total, done=0, phase="hash", message="正在校验 %d 个文件…" % len(entries))

        # 阶段 1：清单 + SHA256
        files_meta: List[Dict[str, Any]] = []
        for i, (arc, path) in enumerate(entries):
            if _cancelled():
                raise _Cancelled()
            try:
                digest = _sha256(path)
                size = path.stat().st_size
            except OSError as e:
                raise RuntimeError("读取文件失败 %s：%s" % (arc, e))
            files_meta.append({"path": arc, "sha256": digest, "bytes": size})
            _set(done=i + 1, percent=int(40 * (i + 1) / total), current=arc)

        db_meta = next((f for f in files_meta if f["path"] == "library.db"), None)
        manifest = {
            "format": FORMAT,
            "version": MANIFEST_VERSION,
            "app_version": __import__("app").__version__,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger,
            "secrets_included": include_secrets,
            "secrets_masked": not include_secrets,
            "db": db_meta,
            "db_stats": _db_stats(snapshot),
            "files": files_meta,
        }

        # 阶段 2：写 zip
        _set(phase="zip", message="正在打包…")
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6, allowZip64=True) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for i, (arc, path) in enumerate(entries):
                if _cancelled():
                    raise _Cancelled()
                zf.write(path, arcname=arc)
                _set(done=i + 1, percent=40 + int(50 * (i + 1) / total), current=arc)
    except _Cancelled:
        try:
            zip_path.unlink()
        except OSError:
            pass
        _set(running=False, phase="cancelled", percent=0, message="备份已取消", current="",
             finished_at=int(time.time()))
        return {"ok": False, "cancelled": True}
    finally:
        # 快照连接可能留下 -shm / -wal / -journal 旁文件，一并清掉避免 backups 目录堆积
        for suffix in ("", "-shm", "-wal", "-journal"):
            try:
                Path(str(snapshot) + suffix).unlink()
            except OSError:
                pass
        try:
            sanitized_cfg.unlink()
        except OSError:
            pass

    if _cancelled():
        try:
            zip_path.unlink()
        except OSError:
            pass
        _set(running=False, phase="cancelled", percent=0, message="备份已取消", current="",
             finished_at=int(time.time()))
        return {"ok": False, "cancelled": True}

    # 阶段 3：异地推送（失败只记录，不影响本地备份成功）
    remote_errors: List[str] = []
    dests = _selected_destinations(cfg, destination_ids)
    if dests:
        _set(phase="remote", percent=92, message="正在推送到 %d 个异地目标…" % len(dests))
        for d in dests:
            if _cancelled():
                break
            dname = str(d.get("name") or d.get("type") or "未命名")
            try:
                submit_task(_push_one, d, zip_path).result()
            except Exception as e:  # noqa: BLE001
                remote_errors.append("%s：%s" % (dname, str(e)[:160]))
                _set(remote_errors=list(remote_errors))

    keep = int((cfg.get("backup") or {}).get("auto", {}).get("keep") or 7)
    _cleanup_old(keep)
    size = zip_path.stat().st_size
    msg = "备份完成：%s（%.1f MB）" % (name, size / 1048576.0)
    if remote_errors:
        msg += "；%d 个异地目标失败" % len(remote_errors)
    _set(running=False, phase="done", percent=100, done=total, message=msg,
         current="", last_file=name, finished_at=int(time.time()), remote_errors=remote_errors)
    if notify_done:
        body = msg + ("\n" + "\n".join(remote_errors) if remote_errors else "")
        notify.event("backup_done", "片匣：备份完成", body, key=name)
    return {"ok": True, "name": name, "size": size, "remote_errors": remote_errors}


# ------------------------------------------------------------------ 预检与恢复

def _resolve_backup(name: str) -> Path:
    """只允许访问 BACKUP_DIR 内我们自己的备份 zip，防路径穿越。"""
    if not name or "/" in name or "\\" in name or ".." in name:
        raise ValueError("备份文件名不合法")
    p = (BACKUP_DIR / name).resolve()
    if p.parent != BACKUP_DIR.resolve() or not p.is_file():
        raise ValueError("备份不存在")
    return p


def _live_counts() -> Dict[str, int]:
    """当前库的关键表行数（预检差异预览用；只读，不触碰缺失库）。"""
    out: Dict[str, int] = {}
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % DB_PATH.as_posix(), uri=True)
        try:
            for t in ("movies", "movie_files", "tags", "watch_sessions"):
                try:
                    out[t] = int(conn.execute('SELECT COUNT(*) FROM "%s"' % t).fetchone()[0])
                except sqlite3.Error:
                    out[t] = 0
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return out


def _arc_scope(arc: str) -> str:
    """备份包内路径所属的恢复范围：db / config / assets。"""
    if arc == "library.db":
        return "db"
    if arc in CONFIG_FILES:
        return "config"
    return "assets"


def inspect(name: str) -> Dict[str, Any]:
    """只读预检：解析 manifest、校验 zip 完整性、给出恢复摘要、差异与确认令牌。"""
    path = _resolve_backup(name)
    try:
        with zipfile.ZipFile(path, "r") as zf:
            bad = zf.testzip()
            if bad:
                raise ValueError("备份包已损坏：%s" % bad)
            names = set(zf.namelist())
            if "manifest.json" not in names:
                raise ValueError("这不是片匣备份包（缺少 manifest.json）")
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            raw_cfg = zf.read("config.json") if "config.json" in names else None
    except zipfile.BadZipFile:
        raise ValueError("备份包不是有效的 zip 文件")
    if manifest.get("format") != FORMAT:
        raise ValueError("备份包格式不匹配")
    if int(manifest.get("version") or 0) > MANIFEST_VERSION:
        raise ValueError("备份包来自更新版本的片匣（v%s），无法恢复" % manifest.get("app_version"))
    entries = manifest.get("files") or []
    missing = [f["path"] for f in entries if f.get("path") not in names]
    if missing or "library.db" not in names:
        raise ValueError("备份包缺少必要文件：%s" % ", ".join(missing[:5] or ["library.db"]))
    db_meta = manifest.get("db") or {}
    stats = manifest.get("db_stats") or {}
    tables = stats.get("tables") or {}
    # 凭据是否随包 / 是否脱敏：旧包没有 manifest 标记时，按包里是否有凭据文件判断
    secret_in_zip = [s for s in SECRET_FILES if s in names]
    secrets_included = bool(manifest.get("secrets_included")) or bool(secret_in_zip)
    secrets_masked = bool(manifest.get("secrets_masked")) or not secret_in_zip
    # 与当前库 / 配置的差异预览（配置比较用脱敏后的副本，避免把密钥差异当成内容差异）
    config_diff: List[str] = []
    if raw_cfg is not None:
        try:
            incoming_cfg = _mask_secrets(json.loads(raw_cfg.decode("utf-8")))
            cur_cfg = _mask_secrets(load_config(refresh=True))
            keys = set(incoming_cfg or {}) | set(cur_cfg or {})
            config_diff = sorted(k for k in keys
                                 if (incoming_cfg or {}).get(k) != (cur_cfg or {}).get(k))
        except (ValueError, UnicodeDecodeError):
            config_diff = []
    cur = _live_counts()
    token = hashlib.sha256(("%s|%s|%s" % (
        name, db_meta.get("sha256") or "", manifest.get("created_at") or "")).encode("utf-8")).hexdigest()
    return {
        "ok": True,
        "name": name,
        "size": path.stat().st_size,
        "app_version": manifest.get("app_version") or "",
        "created_at": manifest.get("created_at") or "",
        "trigger": manifest.get("trigger") or "",
        "file_count": len(entries),
        "total_bytes": sum(int(f.get("bytes") or 0) for f in entries),
        "db_integrity": stats.get("integrity") or "",
        "db_tables": tables,
        "manifest_sha256": db_meta.get("sha256") or "",
        "confirm_token": token,
        "secrets_included": secrets_included,
        "secrets_masked": secrets_masked,
        "scopes": ["all", "db", "config", "assets"],
        "compare": {
            "movies": {"backup": int(tables.get("movies") or 0),
                       "current": int(cur.get("movies") or 0)},
            "files": {"backup": int(tables.get("movie_files") or 0),
                      "current": int(cur.get("movie_files") or 0)},
            "config_changed": config_diff,
        },
    }


def restore(name: str, confirm_token: str = "", scope: str = "all") -> Dict[str, Any]:
    """一键恢复（可限定范围）：先留恢复前快照 → 校验文件 → 写回数据库 / 配置 / 资产。

    scope：all（全部）/ db（仅数据库）/ config（仅配置与凭据文件）/ assets（仅封面等资产）。
    """
    scope = str(scope or "all").strip() or "all"
    if scope not in ("all", "db", "config", "assets"):
        raise ValueError("不支持的恢复范围：%s（可用：all / db / config / assets）" % scope)
    want = {"db", "config", "assets"} if scope == "all" else {scope}
    if not _OP_LOCK.acquire(blocking=False):
        raise RuntimeError("已有备份或恢复在进行中，请稍候")
    try:
        info = inspect(name)
        if confirm_token != info["confirm_token"]:
            raise ValueError("确认信息无效，请重新预检后再恢复")
        path = _resolve_backup(name)

        with _LOCK:
            _JOB.update({
                "running": True, "phase": "pre-snapshot", "total": 0, "done": 0, "percent": 0,
                "message": "正在留存恢复前快照…", "cancel": False, "current": "",
                "started_at": int(time.time()), "finished_at": 0, "error": "",
                "remote_errors": [],
            })

        # 0) 恢复前自动留一份当前库的本地快照（不推异地，避免把好备份覆盖掉）
        _create_locked(trigger="pre-restore", destination_ids=[], notify_done=False)

        with _LOCK:
            _JOB.update({"phase": "extract", "message": "正在校验备份文件…", "percent": 5})

        with zipfile.ZipFile(path, "r") as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            entries = manifest.get("files") or []
            total = max(1, len(entries))

            def checked_read(arc: str, expect_sha: str) -> bytes:
                data = zf.read(arc)
                if expect_sha and hashlib.sha256(data).hexdigest() != expect_sha:
                    raise ValueError("文件校验失败：%s" % arc)
                return data

            # 1) 校验并写出数据库快照（仅 scope 含 db 时）
            db_meta = next((f for f in entries if f.get("path") == "library.db"), None)
            tmp_dir = BACKUP_DIR / (".restore-%d" % int(time.time() * 1000))
            tmp_dir.mkdir(parents=True, exist_ok=True)
            try:
                db_tmp = None
                if "db" in want:
                    if not db_meta:
                        raise ValueError("备份包缺少 library.db")
                    db_tmp = tmp_dir / "library.db"
                    db_tmp.write_bytes(checked_read("library.db", db_meta.get("sha256") or ""))
                    st = _db_stats(db_tmp)
                    if not str(st.get("integrity") or "").startswith("ok"):
                        raise ValueError("备份数据库未通过完整性检查：%s" % st.get("integrity"))

                # 2) 逐项校验所选范围的文件 SHA256（先全校验通过再动磁盘，避免写到一半失败）
                payloads: List[Tuple[str, bytes]] = []
                for i, f in enumerate(entries):
                    if _cancelled():
                        raise _Cancelled()
                    arc = f.get("path") or ""
                    if not arc or arc.startswith("/") or ".." in Path(arc).parts:
                        raise ValueError("备份包包含非法路径：%s" % arc)
                    if arc == "library.db":
                        continue       # 已在上面单独校验并写出
                    if _arc_scope(arc) not in want:
                        continue
                    if arc not in zf.namelist():
                        raise ValueError("备份包缺少文件：%s" % arc)
                    payloads.append((arc, checked_read(arc, f.get("sha256") or "")))
                    _set(done=i + 1, total=total, percent=5 + int(30 * (i + 1) / total), current=arc)

                # 3) 写回数据库（在线 backup，事务安全）；写库前再确认一次取消
                if db_tmp is not None:
                    if _cancelled():
                        raise _Cancelled()
                    with _LOCK:
                        _JOB.update({"phase": "db", "message": "正在恢复数据库…", "percent": 45})
                    src = sqlite3.connect("file:%s?mode=ro" % db_tmp.as_posix(), uri=True)
                    try:
                        with db() as conn:
                            src.backup(conn)
                    finally:
                        src.close()

                # 4) 覆盖资产与配置文件（原子替换，防止半截）
                with _LOCK:
                    _JOB.update({"phase": "files", "message": "正在恢复封面与配置…", "percent": 70})
                for i, (arc, data) in enumerate(payloads):
                    if _cancelled():
                        raise _Cancelled()
                    if arc == "config.json":
                        # 脱敏备份里的 *** 占位符：合并时保留本机现有密钥；旧版未脱敏备份原样写回
                        try:
                            incoming_cfg = json.loads(data.decode("utf-8"))
                            cur_cfg: Dict[str, Any] = {}
                            cur_cfg_path = DATA_DIR / "config.json"
                            if cur_cfg_path.is_file():
                                cur_cfg = json.loads(cur_cfg_path.read_text(encoding="utf-8"))
                            data = json.dumps(_merge_masked(cur_cfg, incoming_cfg),
                                              ensure_ascii=False, indent=2).encode("utf-8")
                        except (ValueError, UnicodeDecodeError):
                            pass
                    target = (DATA_DIR / arc).resolve()
                    if target != DATA_DIR.resolve() and DATA_DIR.resolve() not in target.parents:
                        raise ValueError("非法恢复路径：%s" % arc)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp = target.with_name(target.name + ".avm-restore-tmp")
                    tmp.write_bytes(data)
                    tmp.replace(target)
                    if arc == "access_token.txt":
                        try:
                            os.chmod(target, 0o600)
                        except OSError:
                            pass
                    _set(done=i + 1, percent=70 + int(25 * (i + 1) / max(1, len(payloads))), current=arc)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    except _Cancelled:
        _set(running=False, phase="cancelled", message="恢复已取消", current="",
             finished_at=int(time.time()))
        raise ValueError("恢复已取消")
    except Exception as e:  # noqa: BLE001
        _set(running=False, phase="error", message="恢复失败：" + str(e)[:200],
             error=str(e)[:500], finished_at=int(time.time()))
        notify.event("backup_done", "片匣：恢复失败", str(e)[:200])
        raise
    else:
        # 让配置缓存失效、重新读回恢复后的设置（会话/任务状态需前端刷新）
        load_config(refresh=True)
        labels = {"all": "全部", "db": "仅数据库", "config": "仅配置", "assets": "仅封面等资产"}
        secrets_kept = bool("config" in want and not info.get("secrets_included"))
        note = ""
        if secrets_kept:
            note = (" 凭据（访问令牌 / API Key / 站点 Cookie）未随此备份覆盖，已保留本机现有；"
                    "换机恢复后请重新配置。")
        msg = "恢复完成（%s）：%s。建议刷新页面（或重启服务）以应用全部设置。%s" % (
            labels.get(scope, scope), name, note)
        _set(running=False, phase="done", percent=100, message=msg,
             current="", finished_at=int(time.time()))
        notify.event("backup_done", "片匣：恢复完成", msg, key=name)
        return {"ok": True, "message": msg, "restored": name, "refresh": True,
                "scope": scope, "secrets_kept": secrets_kept}
    finally:
        try:
            _OP_LOCK.release()
        except RuntimeError:
            pass


def schedule_should_run() -> bool:
    """定时触发判断：按 cron 表达式与上次执行分钟比对（关机错过则启动补跑一次）。"""
    try:
        from .cron import parse
        auto = (load_config().get("backup") or {}).get("auto") or {}
        if not auto.get("enabled", False):
            return False
        expr = str(auto.get("cron") or "0 3 * * *")
        spec = parse(expr)
        now = datetime.now()
        if now.minute not in spec.minutes or now.hour not in spec.hours:
            return False
        if not (now.month in spec.months and
                (spec.dom_any or now.day in spec.days) and
                (spec.dow_any or now.isoweekday() % 7 in spec.weekdays)):
            return False
        minute_key = now.strftime("%Y-%m-%d %H:%M")
        try:
            data = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8")) if SCHEDULE_FILE.exists() else {}
        except Exception:  # noqa: BLE001
            data = {}
        return str(data.get("last_run") or "") != minute_key
    except Exception:  # noqa: BLE001
        return False
