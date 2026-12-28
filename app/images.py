# -*- coding: utf-8 -*-
"""封面管理：本地嗅探、URL 下载、占位图生成。"""
from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .config import COVER_DIR, avatar_dir, fanart_dir, ensure_dirs, outbound_ssl_context

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")

# 同目录下按优先级嗅探的封面候选名（{stem} 为视频文件主名）。
# 注意：fanart / backdrop / landscape / thumb 属于**背景图**，见 _FANART_PATTERNS，
# 不再混进封面候选——否则一个只有 fanart.jpg 的目录会被当成海报。
_SIBLING_PATTERNS = [
    "{stem}-poster", "{stem}-cover", "{stem}",
    "poster", "cover", "folder", "movie", "default",
]
# 背景图候选（Emby / Kodi 风格）；顺序即优先级：带视频主名的优先，通用名其次。
_FANART_PATTERNS = [
    "{stem}-fanart", "{stem}-backdrop", "{stem}-landscape", "{stem}-thumb",
    "fanart", "backdrop", "landscape", "thumb",
]

_MAGIC = [
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF8", ".gif"),
    (b"BM", ".bmp"),
]


def safe_key(key: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(key))[:80]
    digest = hashlib.sha1(str(key).encode("utf-8", "ignore")).hexdigest()[:8]
    return f"{cleaned}_{digest}"


def cover_path(filename: str) -> Optional[Path]:
    if not filename:
        return None
    p = COVER_DIR / filename
    return p if p.exists() else None


# ---------------------------------------------------------------- 竖版海报（poster）
#
# 三级来源，质量从高到低：
#   1. **DMM 官方竖版原图** `{番号}ps.jpg`（1000–1540px 宽，真·海报）——最清晰；
#   2. 横版封面按策略裁出 2:3（默认取右侧）——离线可用，兜底；
#   3. 原生竖版封面（FC2 等）直接归一化到 2:3。
# 原图（横版完整封面）始终不动：详情页 / fanart 导出用完整图。
# 文件名由 cover 推导 + 同目录 `.poster.json` 记策略来源，策略变更自动失效重生成。

POSTER_SUFFIX = "_poster.jpg"
POSTER_META_SUFFIX = "_poster.json"
# face = 智能定位主体（人脸 → 肤色重心，定位不到退回右侧）；
# right = 取右侧（人物主视觉常见位置）；center = 居中；fit = 完整缩放+模糊背景补边
POSTER_STRATEGIES = ("face", "right", "center", "fit")
_POSTER_MAX_H = 1400          # 上限：DMM 官方竖版通常 1032–1534 宽，控制在一倍屏够用且体积可控


def poster_name(cover_file: str) -> str:
    """由封面文件名推导竖版海报文件名。"""
    return Path(str(cover_file)).stem + POSTER_SUFFIX


def poster_path(cover_file: str) -> Optional[Path]:
    """返回已生成的竖版海报路径（不存在返回 None）。"""
    if not cover_file:
        return None
    p = COVER_DIR / poster_name(cover_file)
    return p if p.exists() else None


# ---- 列表缩略图：按卡片实际宽度取图，只缩不放 ----
THUMB_DIR = COVER_DIR / ".thumbs"
THUMB_WIDTHS = (120, 160, 240, 360, 400, 480, 720, 960)
_THUMB_LOCK = threading.Lock()

# 封面派生图（竖版海报 / 缩略图）后台单线程队列：
# 首页一屏会触发几十张图的派生，ARM / NAS 上若在请求线程里现算或一次性占满
# 短任务池，会把 CPU 与请求队列堵死，表现就是封面迟迟不出来、首屏一直转。
# 请求线程只返回现有图（原图可立即用），派生任务各自串行在后台慢慢补。
_POSTER_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="avm-poster")
_THUMB_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="avm-thumb")
_THUMB_BUSY: set[str] = set()
_THUMB_FAILED: set[str] = set()
_THUMB_BUSY_LOCK = threading.Lock()


def _thumb_width(width: int) -> int:
    try:
        want = int(width or 0)
    except (TypeError, ValueError):
        return 0
    if want <= 0:
        return 0
    return max((w for w in THUMB_WIDTHS if w <= want), default=THUMB_WIDTHS[0])


def thumb_path(cover_file: str, width: int, poster: bool = False,
               build: bool = True) -> Optional[Path]:
    """返回指定宽度的封面缩略图（不存在则生成）；源图本身不宽就原样返回。

    ``/api/cover?w=`` 用它把「按卡片宽度取图」做成真实行为：之前 w 只是
    URL 里的装饰，列表拿到的始终是全尺寸图，既费带宽也没解决清晰度问题。
    档位就近取整，避免任意宽度生成无穷多文件。

    ``build=False`` 时只在缩略图已存在（或源图无需缩小）时返回路径，
    缺失返回 None —— 由调用方转后台生成并先用原图顶替，避免请求线程阻塞。
    """
    width = _thumb_width(width)
    if width <= 0:
        return None
    base = (poster_path(cover_file) if poster else None) or cover_path(cover_file)
    if base is None:
        return None
    try:
        from PIL import Image
        with Image.open(base) as im:
            if im.width <= width:
                return base          # 不放大：放大只会更糊
    except Exception:
        return base
    dst = THUMB_DIR / ("%s-w%d.jpg" % (base.stem, width))
    try:
        if dst.exists() and dst.stat().st_mtime >= base.stat().st_mtime:
            return dst
    except OSError:
        pass
    if not build:
        return None
    with _THUMB_LOCK:
        try:
            if dst.exists() and dst.stat().st_mtime >= base.stat().st_mtime:
                return dst
            im = _open_image(base)
            if im is None:
                return base
            h = max(1, round(im.height * width / im.width))
            out = im.resize((width, h), Image.LANCZOS)
            THUMB_DIR.mkdir(parents=True, exist_ok=True)
            out.save(dst, "JPEG", quality=84, optimize=True, progressive=True)
            return dst
        except Exception:
            return base


def schedule_thumb(cover_file: str, width: int, poster: bool = False) -> bool:
    """把缩略图生成丢到后台单线程队列（调用前应已确认当前缩略图缺失）。"""
    key = "%s|%d|%d" % (str(cover_file or "").strip(), _thumb_width(width), 1 if poster else 0)
    if key.startswith("|"):
        return False
    with _THUMB_BUSY_LOCK:
        if key in _THUMB_BUSY or key in _THUMB_FAILED:
            return False
        _THUMB_BUSY.add(key)

    def _run() -> None:
        ok = False
        try:
            p = thumb_path(cover_file, width, poster=poster, build=True)
            try:
                ok = bool(p and p.parent == THUMB_DIR and p.exists())
            except OSError:
                ok = False
        except Exception:
            ok = False
        finally:
            with _THUMB_BUSY_LOCK:
                _THUMB_BUSY.discard(key)
                if not ok and len(_THUMB_FAILED) < 2000:
                    _THUMB_FAILED.add(key)

    try:
        _THUMB_POOL.submit(_run)
        return True
    except Exception:
        with _THUMB_BUSY_LOCK:
            _THUMB_BUSY.discard(key)
        return False


def _poster_meta_path(cover_file: str) -> Path:
    return COVER_DIR / (Path(str(cover_file)).stem + POSTER_META_SUFFIX)


def _read_meta(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_meta(path: Path, data: Dict[str, Any]) -> None:
    try:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


# ---- DMM 官图：番号 -> awsimgsrc 路径（ps = 竖版海报，pl = 横版封面） ----

def _dmm_code(code: str) -> str:
    """番号归一化成 DMM 路径名：JUL-185 -> jul00185（数字补足 5 位）。

    FC2 / 素人 / 无码等库里没有统一 awsimgsrc 编号的，直接放弃（返回空）。
    """
    s = str(code or "").strip().lower()
    if not s or s.startswith("fc2"):
        return ""
    m = re.match(r"^((?:\d+)?[a-z]+)[-_ ]?0*(\d{1,6})(?:[-_ ]?\d+)?$", s)
    if not m:
        return ""
    return "%s%05d" % (m.group(1), int(m.group(2)))


def dmm_urls(code: str) -> Optional[Dict[str, str]]:
    c = _dmm_code(code)
    if not c:
        return None
    base = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/%s/%s" % (c, c)
    return {"poster": base + "ps.jpg", "cover": base + "pl.jpg"}


def _open_image(src: Path) -> Optional[Any]:
    try:
        from PIL import Image, ImageOps
        im = Image.open(src)
        return ImageOps.exif_transpose(im).convert("RGB")
    except Exception:
        return None


def _fit_canvas(im: Any) -> Any:
    """整图缩进 2:3 画布居中，空白用模糊放大的原图填充（不丢信息）。"""
    from PIL import Image, ImageFilter
    w, h = im.size
    canvas_h = min(_POSTER_MAX_H * 2, max(h, 1400))
    canvas_w = round(canvas_h * 2 / 3)
    bg = im.resize((canvas_w, canvas_h), Image.LANCZOS).filter(ImageFilter.GaussianBlur(24))
    bg = Image.eval(bg, lambda v: int(v * 0.68))
    scale = min(canvas_w / w, canvas_h / h)
    fg = im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    bg.paste(fg, ((canvas_w - fg.width) // 2, (canvas_h - fg.height) // 2))
    return bg


# 裁切后窄于这个宽度就认为「裁出来会糊」：800×540 的横版裁 2:3 只有 360 宽，
# 放到卡片上等于把 360px 放大到 2x 屏 —— 不如保留 800 宽、两侧模糊补边
POSTER_CROP_MIN_W = 600
# 温和放大上限：800×538 裁 2:3 得 358 宽，放大到 600 是 1.68 倍；
# 再往上只是把低清信息摊大，不会变清晰
POSTER_CROP_MAX_SCALE = 1.8
# 官方竖版小于这个宽度就当作「小图」不采用（DMM 部分番号只给 147×200 的缩略图，
# 拿它当海报等于把 2x 屏卡片放大 3 倍）。宁可回退到横版裁切。
POSTER_MIN_SRC_W = 600


def _render_poster(im: Any, strategy: str, focus_x: Optional[float] = None) -> Any:
    """把任意比例的图渲染成精确 2:3 竖版（不裁主体、不放大）。

    ``focus_x`` 是主体水平中心（0–1，由 ``faces.subject_center`` 给出）：
    ``face`` 策略下用它把窗口对准人物，没给就退回右侧裁。
    """
    w, h = im.size
    if h >= w * 1.15:
        # 原生竖版：只裁掉两侧多余的 1–2 像素级边，绝不裁内容区
        tw = min(w, round(h * 2 / 3))
        x0 = (w - tw) // 2
        return im.crop((x0, 0, x0 + tw, h))
    if strategy == "fit" or (0.85 <= h / w < 1.15):
        # 方形 / 接近方形的封面裁 2:3 会切掉 1/3 宽，主体必断——直接补边
        return _fit_canvas(im)
    crop_w = min(w, max(1, round(h * 2 / 3)))
    if strategy == "face" and focus_x is not None:
        # 窗口以主体为中心，左右贴身不越界；人物太靠边时仍保证窗口完整
        x0 = int(round(focus_x * w - crop_w / 2.0))
        x0 = max(0, min(w - crop_w, x0))
    elif strategy == "center":
        x0 = (w - crop_w) // 2
    else:
        x0 = w - crop_w
    return im.crop((x0, 0, x0 + crop_w, h))


def _save_poster(im: Any, dst: Path) -> bool:
    """保存为 2:3 JPEG；只缩小不放大（源小就保持原尺寸，糊图放大只会更糊）。"""
    try:
        from PIL import Image
        out = im
        if out.height > _POSTER_MAX_H:
            target_w = max(1, round(out.width * _POSTER_MAX_H / out.height))
            out = out.resize((target_w, _POSTER_MAX_H), Image.LANCZOS)
        elif out.width < POSTER_CROP_MIN_W:
            # 低清裁切偏窄（800×540 裁出 360 宽）：温和放大填满卡片，
            # 有上限——再多只是把糊图摊大
            scale = min(POSTER_CROP_MAX_SCALE, POSTER_CROP_MIN_W / max(1, out.width))
            if scale > 1.05:
                out = out.resize((round(out.width * scale), round(out.height * scale)), Image.LANCZOS)
        dst.parent.mkdir(parents=True, exist_ok=True)
        out.save(dst, "JPEG", quality=88, optimize=True, progressive=True)
        return True
    except Exception:
        return False


def _effective_strategy(im: Any, strategy: str) -> str:
    """实际会采用的策略（低清横版自动 fit、方形自动 fit）。用于写元信息。"""
    w, h = im.size
    if h >= w * 1.15:
        return "portrait"
    if strategy == "fit" or (0.85 <= h / w < 1.15):
        return "fit"
    return strategy


def make_poster(src: Path, dst: Path, strategy: str = "right",
                meta: Dict[str, Any] | None = None) -> bool:
    """从图片文件生成 2:3 竖版海报（离线兜底路径）。"""
    im = _open_image(src)
    if im is None or im.width < 40 or im.height < 40:
        return False

    focus_x: Optional[float] = None
    focus_src = ""
    if strategy == "face":
        # 智能定位：人脸 → 肤色重心。返回 None 表示这张图判断不了主体，
        # 下面会退化成「右侧裁」，和旧行为一致，不会更差。
        from . import faces

        focus_x, focus_src = faces.subject_center(im)

    effective = _effective_strategy(im, strategy)
    if effective == "face" and focus_x is None:
        # 记下降级原因，便于排查「为什么这张还是右边裁的」
        effective = "face:right"

    out = _render_poster(im, strategy, focus_x=focus_x)
    if not _save_poster(out, dst):
        return False
    info = {"from": "cover", "strategy": effective, "focus": focus_src,
            "src_w": im.width, "src_h": im.height,
            "src_mtime": src.stat().st_mtime}
    if meta:
        info.update(meta)
    _write_meta(COVER_DIR / (Path(str(src.name)).stem + POSTER_META_SUFFIX), info)
    return True


def save_poster_from_bytes(data: bytes, cover_file: str,
                           cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """DMM 官方竖版图落盘为海报（归一化到 2:3，不放大）。"""
    try:
        from io import BytesIO
        from PIL import Image, ImageOps
        im = Image.open(BytesIO(data))
        im = ImageOps.exif_transpose(im).convert("RGB")
    except Exception:
        return None
    if im.width < POSTER_MIN_SRC_W:
        # DMM 部分番号只给 147×200 的缩略版竖图：不采用（当海报会被卡片放大 3 倍），
        # 交给调用方回退「横版裁切」，宁可稍软也别整张糊
        return None
    dst = COVER_DIR / poster_name(cover_file)
    out = _render_poster(im, "right")
    if not _save_poster(out, dst):
        return None
    src = cover_path(cover_file)
    _write_meta(COVER_DIR / (Path(str(cover_file)).stem + POSTER_META_SUFFIX),
                {"from": "dmm", "src_w": im.width, "src_h": im.height,
                 "src_mtime": src.stat().st_mtime if src else 0})
    return dst.name



# ---- DMM 无图缓存：素人/无码番号在 DMM 没有条目，反复探测只会白等超时 ----
# 注意 key 带资源类型后缀（横版 cover / 竖版 poster）：两者是不同文件，一个下载失败
# 不代表另一个没有 —— 曾经共用 key，结果竖版海报取图时网络抖一下就把番号锁死 7 天，
# 横版大图（2184×1468）明明存在也拿不到，封面只能停在站点给的 800×538 小图。
_DMM_MISS_FILE = ".dmm_missing.json"
_DMM_MISS_TTL = 24 * 3600


def _dmm_miss_load() -> Dict[str, float]:
    try:
        data = json.loads((COVER_DIR / _DMM_MISS_FILE).read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in (data or {}).items() if isinstance(v, (int, float))}
    except Exception:
        return {}


def _dmm_miss_key(code: str, kind: str = "cover") -> str:
    cid = _dmm_code(code)
    if not cid:
        return ""
    # cover 用裸番号（兼容历史数据），poster 加后缀区分
    return cid + ("" if kind == "cover" else ":" + str(kind))


def _dmm_miss_get(code: str, kind: str = "cover") -> bool:
    key = _dmm_miss_key(code, kind)
    if not key:
        return True
    ts = _dmm_miss_load().get(key) or 0
    return (time.time() - ts) < _DMM_MISS_TTL


def _dmm_miss_add(code: str, kind: str = "cover") -> None:
    key = _dmm_miss_key(code, kind)
    if not key:
        return
    data = _dmm_miss_load()
    data[key] = time.time()
    try:
        (COVER_DIR / _DMM_MISS_FILE).write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def dmm_available(code: str, kind: str = "cover") -> bool:
    """该番号的指定图（cover=横版大图 / poster=竖版海报）近期是否值得再探测。"""
    return bool(_dmm_code(code)) and not _dmm_miss_get(code, kind)



# 低于这个宽度视为「低清封面」：允许被明显更好的图替换（重刮时不被历史低清图锁死）
COVER_CLEAR_MIN_W = 600
# 新图面积要达到旧图的这个倍数才算「更好的封面」
COVER_UPGRADE_RATIO = 1.6


def bytes_size(data: bytes) -> Optional[Tuple[int, int]]:
    """从字节流读图片尺寸（解不出返回 None）。"""
    try:
        from io import BytesIO

        from PIL import Image
        with Image.open(BytesIO(data)) as im:
            return (im.width, im.height)
    except Exception:
        return None


def file_size(path: Optional[Path]) -> Optional[Tuple[int, int]]:
    if path is None or not Path(path).exists():
        return None
    try:
        from PIL import Image
        with Image.open(path) as im:
            return (im.width, im.height)
    except Exception:
        return None


def cover_size(cover_file: str) -> Optional[Tuple[int, int]]:
    """当前封面（data/covers 下）的像素尺寸。"""
    return file_size(cover_path(cover_file))


def cover_signature(cover_file: str) -> Optional[Tuple[int, int]]:
    """封面的 (字节数, 修改时间) 签名。

    封面文件名由 safe_key(key) 决定，同一部影片永远是同一个名字（抽帧占位、
    刮削图、手动换图都是覆盖写），所以「文件名变没变」判断不出封面有没有换过，
    统计里就会把成功的替换记成 0。用大小 + mtime 比对才准确。
    """
    p = cover_path(cover_file)
    if not p:
        return None
    try:
        st = p.stat()
        return (int(st.st_size), int(st.st_mtime))
    except OSError:
        return None


def better_cover(new: Optional[Tuple[int, int]], old: Optional[Tuple[int, int]]) -> bool:
    """新封面是否值得替换旧封面：按像素面积判断，低清老图优先让位。

    * 没有旧图 → 用新的；
    * 新图面积 ≥ 旧图 1.6 倍 → 升级；
    * 旧图宽度 < COVER_CLEAR_MIN_W（低清）且新图更宽 → 升级。
    这样既不会被 360×540 的本地图锁死，也不会把 2184×1468 的官方大图换成站点小图。
    """
    if new is None:
        return False
    if old is None:
        return True
    nw, nh = new
    ow, oh = old
    if nw * nh >= ow * oh * COVER_UPGRADE_RATIO:
        return True
    if ow < COVER_CLEAR_MIN_W and nw > ow:
        return True
    return False


def poster_dmm_enabled(cfg: Optional[Dict[str, Any]] = None) -> bool:
    """是否允许向 DMM 抓官方竖版（设置 → 媒体库 → 竖版海报）。"""
    try:
        from .config import load_config
        media = ((cfg or load_config()).get("media") or {})
        return bool(media.get("poster_dmm", True))
    except Exception:
        return True


def _poster_strategy(cfg: Optional[Dict[str, Any]]) -> str:
    try:
        from .config import load_config
        val = str(((cfg or load_config()).get("media") or {}).get("poster_strategy") or "right")
    except Exception:
        val = "right"
    return val if val in POSTER_STRATEGIES else "right"


def _strategy_changed(saved: Any, want: str) -> bool:
    """策略是否变了。元信息里可能带降级后缀（``face:right`` = 没定位到主体退回右侧），
    按前缀比较——否则这类图每次都被判成过期，白白反复重生成。"""
    s = str(saved or "")
    return s != want and s.split(":")[0] != want


# 正在后台补海报的封面（去重：同一张图被列表请求多次也只排一个任务）
_POSTER_BUSY: set[str] = set()
# 生成失败的不再反复排队：坏图 / 权限问题每次列表都重试只会白烧 CPU。
# 换封面 = 新文件名，会重新尝试；上限防止长期运行无限增长。
_POSTER_FAILED: set[str] = set()
_POSTER_BUSY_LOCK = threading.Lock()


def schedule_poster(cover_file: str, cfg: Optional[Dict[str, Any]] = None) -> bool:
    """把「生成竖版海报」丢到后台，返回是否真的排了任务。

    为什么不在请求里现裁：首页一屏就是 20+ 张卡片，历史库没跑过批量海报时每张都会
    触发裁切（还可能带人脸定位）。x86 上不明显，ARM / NAS 上这 20 次裁切要几十秒，
    浏览器那头就是「封面一直不出来，刷新一下才全出来」—— 刷新时海报已生成完。
    所以请求线程只返回现有图，海报在后台慢慢补，下次访问自然用上。
    """
    key = str(cover_file or "").strip()
    if not key:
        return False
    with _POSTER_BUSY_LOCK:
        if key in _POSTER_BUSY or key in _POSTER_FAILED:
            return False
        _POSTER_BUSY.add(key)

    def _run() -> None:
        ok = False
        try:
            ok = bool(ensure_poster(key, cfg, allow_network=False))
        except Exception:
            ok = False
        finally:
            with _POSTER_BUSY_LOCK:
                _POSTER_BUSY.discard(key)
                if not ok and len(_POSTER_FAILED) < 500:
                    _POSTER_FAILED.add(key)

    try:
        _POSTER_POOL.submit(_run)
        return True
    except Exception:
        with _POSTER_BUSY_LOCK:
            _POSTER_BUSY.discard(key)
        return False


def ensure_poster(cover_file: str, cfg: Optional[Dict[str, Any]] = None,
                  code: str = "", allow_network: bool = False) -> Optional[str]:
    """确保竖版海报存在（必要时重生成）。返回海报文件名，失败返回 None。

    失效条件：海报缺失 / 源图更新 / 策略变更（官方竖版不受策略影响）/
    允许联网但当前还不是官方竖版。
    """
    if not cover_file:
        return None
    src = cover_path(cover_file)
    if src is None:
        return None
    dst = COVER_DIR / poster_name(cover_file)
    meta = _read_meta(COVER_DIR / (Path(str(cover_file)).stem + POSTER_META_SUFFIX))
    strategy = _poster_strategy(cfg)
    from_dmm = meta.get("from") == "dmm"
    stale = (
        not dst.exists()
        or float(meta.get("src_mtime") or 0) < src.stat().st_mtime
        or (not from_dmm and _strategy_changed(meta.get("strategy"), strategy))
        # 历史遗留：早期把 DMM 147×200 的缩略竖图存成了海报，必须重建
        or (from_dmm and int(meta.get("src_w") or 0) < POSTER_MIN_SRC_W)
        or (allow_network and bool(code) and not from_dmm)
    )
    if not stale:
        return dst.name

    # 1) 优先 DMM 官方竖版（真海报，比裁横图清晰一个档次）
    if allow_network and code and dmm_available(code, "poster"):
        urls = dmm_urls(code)
        if urls:
            data = download(urls["poster"], cfg or {}, referer="https://www.dmm.co.jp/")
            if data:
                name = save_poster_from_bytes(data, cover_file)
                if name:
                    return name
            else:
                _dmm_miss_add(code, "poster")

    # 2) 兜底：从封面裁 / 归一化
    ok = make_poster(src, dst, strategy)
    return dst.name if ok else None


def upgrade_from_dmm(key: str, code: str, cfg: Dict[str, Any],
                     cover_file: str = "") -> Dict[str, str]:
    """用 DMM 高清横版（pl）替换当前封面，**仅当确实更清晰时**。

    竖版海报不在这里处理：``ensure_poster(allow_network=True)`` 会优先取官方 ps，
    没有官方竖版才从（此时已经升级过的）横版裁切——顺序上必须先升级封面再生成海报。
    只在刮削路径调用，手工上传 / 抽帧不覆盖用户选择。
    """
    urls = dmm_urls(code)
    if not urls or not dmm_available(code, "cover"):
        return {}
    out: Dict[str, str] = {}
    data = download(urls["cover"], cfg, referer="https://www.dmm.co.jp/")
    if data:
        new_size = bytes_size(data)
        cur_size = cover_size(cover_file) if cover_file else None
        if better_cover(new_size, cur_size):
            name = save_bytes(key, data, urls["cover"])
            if name:
                out["cover"] = name
        else:
            # 已有更大的图：记住「DMM 查过」避免每次重复请求
            pass
    if not out.get("cover"):
        _dmm_miss_add(code, "cover")
    return out


def _guess_ext(data: bytes, url: str = "") -> str:
    for magic, ext in _MAGIC:
        if data.startswith(magic):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    m = re.search(r"\.(jpe?g|png|webp|gif|bmp)(?:\?|$)", url, re.I)
    return f".{m.group(1).lower()}" if m else ".jpg"


# 已知占位图 / 无效封面黑名单：DMM 无封面占位图 jppl.jpg 等。
# 这些图文件头合法（能过魔数校验），但内容固定、不表示真实封面，必须拦截。
_PLACEHOLDER_HASHES = {
    # DMM 无封面占位图 jppl.jpg（约 19KB，纯色+logo，文件头合法但无真实内容）
    "8c6455760bf9c0c487142280fcef1877",
}
_PLACEHOLDER_URL_HINTS = ("jppl.jpg", "noimage", "no_image", "placeholder", "blank", "dummy", "default_cover")


def _is_placeholder(data: bytes, url: str = "") -> bool:
    """识别固定占位图（DMM jppl.jpg 等），避免把无封面占位图当真实封面落盘。"""
    if not data:
        return True
    u = (url or "").lower()
    if any(h in u for h in _PLACEHOLDER_URL_HINTS):
        return True
    # 过大/过小都可能是占位；用内容哈希精确命中已知占位图
    h = hashlib.md5(data).hexdigest()
    return h in _PLACEHOLDER_HASHES


def save_bytes(key: str, data: bytes, url: str = "") -> Optional[str]:
    if not data or len(data) < 512:
        return None
    if _is_placeholder(data, url):
        return None
    ensure_dirs()
    ext = _guess_ext(data, url)
    name = f"{safe_key(key)}{ext}"
    (COVER_DIR / name).write_bytes(data)
    _drop_other_exts(key, keep=name)
    return name


def save_local_file(key: str, src: Path) -> Optional[str]:
    try:
        if not src.exists() or src.stat().st_size < 512:
            return None
        ensure_dirs()
        name = f"{safe_key(key)}{src.suffix.lower()}"
        shutil.copyfile(src, COVER_DIR / name)
        _drop_other_exts(key, keep=name)
        return name
    except Exception:
        return None


def _drop_other_exts(key: str, keep: str) -> None:
    prefix = safe_key(key)
    for f in COVER_DIR.glob(f"{prefix}.*"):
        if f.name != keep:
            try:
                f.unlink()
            except Exception:
                pass


def _find_sibling(video_path: str | Path, patterns: list[str],
                  code: str = "", code_patterns: tuple = ()) -> Optional[Path]:
    """按 ``patterns`` 顺序在视频同目录找图：带主名的优先，通用名其次，番号名最后。"""
    try:
        p = Path(video_path)
        folder = p.parent
        if not folder.is_dir():
            return None
        stem = p.stem
        candidates = [pat.format(stem=stem) for pat in patterns]
        if code:
            candidates.extend(pat.format(code=code) for pat in code_patterns)
        existing = {f.name.lower(): f for f in folder.iterdir() if f.is_file()}
        for base in candidates:
            for ext in IMAGE_EXTS:
                hit = existing.get(f"{base}{ext}".lower())
                if hit and hit.stat().st_size > 512:
                    return hit
        return None
    except Exception:
        return None


def find_local_cover(video_path: str | Path, code: str = "") -> Optional[Path]:
    """在视频同目录中查找可用作封面的图片（不含 fanart 类背景图）。"""
    return _find_sibling(video_path, _SIBLING_PATTERNS, code,
                         (code, "{code}-poster", "{code}pl", "{code}ps"))


def find_local_fanart(video_path: str | Path, code: str = "") -> Optional[Path]:
    """在视频同目录中查找背景图（Emby 风格：fanart / backdrop / landscape / thumb）。"""
    return _find_sibling(video_path, _FANART_PATTERNS, code,
                         ("{code}-fanart", "{code}-backdrop", "{code}-landscape"))


def download(url: str, cfg: Dict[str, Any], referer: str = "") -> Optional[bytes]:
    if not url or not url.lower().startswith(("http://", "https://")):
        return None
    scraper = cfg.get("scraper", {})
    timeout = cfg.get("cover", {}).get("timeout", 20)
    ref = referer or url
    low_url = url.lower()
    # javbus 搜索结果图床（cloudfront）需带 javbus referer 防盗链
    if "cloudfront.net" in low_url and not referer:
        ref = "https://www.javbus.com/"
    headers = {
        "User-Agent": scraper.get("user_agent", "Mozilla/5.0"),
        "Referer": ref,
        # 不请求 image/avif：本项目不解码 AVIF（打包也不带编解码插件），
        # 要了也只会被 _looks_like_image 丢弃；服务器会回退 webp/jpeg
        "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
        "Accept-Encoding": "gzip, deflate",
    }

    data = _download_urllib(url, headers, timeout)
    if data is None:
        data = _download_requests(url, headers, timeout)
    if data is None:
        return None
    if not _looks_like_image(data):
        # 下载到的不是真实图片（可能是错误页 / 占位 GIF / 挑战页），丢弃避免错封面
        return None
    return data


def _download_requests(url: str, headers: Dict[str, str], timeout: int) -> Optional[bytes]:
    """requests 方式下载（回退用）。"""
    try:
        import requests
    except ImportError:
        return None
    from .proxy import proxies_for
    proxies = proxies_for(url)
    try:
        resp = requests.get(url, timeout=timeout, headers=headers, proxies=proxies)
        resp.raise_for_status()
        return resp.content
    except Exception:
        return None


def _download_urllib(url: str, headers: Dict[str, str], timeout: int) -> Optional[bytes]:
    """urllib（标准库）方式下载。

    优先使用 urllib 是因为部分本地代理会对 requests/urllib3 的 TLS 指纹返回 403，
    而 urllib 的标准 TLS 指纹可通过（与女优资料维基插件同理）。
    """
    import gzip
    import io
    import urllib.parse
    import urllib.request
    try:
        # 中文等非 ASCII 路径需百分号编码，否则 urllib 构造请求时报 UnicodeEncodeError。
        # header（如 Referer）里的 URL 也须同步编码，否则 urllib 用 latin-1 编码 header 会崩。
        if any(ord(c) > 127 for c in url):
            enc_url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%")
            for k, v in list(headers.items()):
                if v == url:
                    headers[k] = enc_url
            url = enc_url
        from .proxy import proxies_for
        proxy_handler = urllib.request.ProxyHandler(proxies_for(url) or {})
        # 证书校验默认开启（出站中间人防护）；只有用户显式设置
        # server.insecure_skip_verify = true 时才降级为不校验。
        ctx = outbound_ssl_context()
        opener = urllib.request.build_opener(
            proxy_handler, urllib.request.HTTPSHandler(context=ctx))
        req = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        return raw
    except Exception:
        return None


def _looks_like_image(data: bytes) -> bool:
    """用文件头魔数校验是否为真实图片，过滤掉 HTML 错误页 / 1x1 占位图等。"""
    if not data or len(data) < 512:
        return False
    head = data[:12]
    if head[:3] == b"\xff\xd8\xff":  # JPEG
        return True
    if head[:8] == b"\x89PNG\r\n\x1a\n":  # PNG
        return True
    if head[:6] in (b"GIF87a", b"GIF89a"):  # GIF
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":  # WEBP
        return True
    return False


_PALETTE = [
    ("#1f2a44", "#4c6ef5"), ("#2b1f44", "#9775fa"), ("#44201f", "#ff6b6b"),
    ("#1f4436", "#20c997"), ("#443b1f", "#fcc419"), ("#1f3944", "#22b8cf"),
    ("#3d1f44", "#e64980"), ("#2f2f2f", "#adb5bd"),
]


def placeholder_svg(code: str, title: str = "") -> str:
    """无封面时生成一张带番号的纯色占位图（SVG 文本）。"""
    label = (code or title or "NO IMAGE").strip()
    idx = int(hashlib.md5(label.encode("utf-8", "ignore")).hexdigest(), 16) % len(_PALETTE)
    bg, accent = _PALETTE[idx]
    main = html.escape(label[:16])
    sub = html.escape((title or "")[:22])
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="380" height="540" viewBox="0 0 380 540">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="{bg}"/>
      <stop offset="100%" stop-color="#11131a"/>
    </linearGradient>
  </defs>
  <rect width="380" height="540" fill="url(#g)"/>
  <rect x="18" y="18" width="344" height="504" fill="none" stroke="{accent}" stroke-opacity="0.16" stroke-width="1.5" rx="10"/>
  <circle cx="190" cy="214" r="58" fill="none" stroke="{accent}" stroke-opacity="0.18" stroke-width="2.5"/>
  <path d="M172 192 L214 214 L172 236 Z" fill="{accent}" fill-opacity="0.35"/>
  <text x="190" y="330" font-family="Segoe UI, Microsoft YaHei, sans-serif" font-size="28"
        font-weight="600" fill="#f1f3f5" text-anchor="middle" fill-opacity="0.92">{main}</text>
  <text x="190" y="364" font-family="Segoe UI, Microsoft YaHei, sans-serif" font-size="14"
        fill="#adb5bd" text-anchor="middle" fill-opacity="0.7">{sub}</text>
  <text x="190" y="492" font-family="Segoe UI, Microsoft YaHei, sans-serif" font-size="11"
        fill="{accent}" fill-opacity="0.45" text-anchor="middle" letter-spacing="4">NO COVER</text>
</svg>"""


# ------------------------------------------------------------------ 女优头像 / 背景大图（fanart）落盘
#
# 这类资源默认只存远程 URL（节省空间、规避墙内代理下载不便），可在设置中开启
# "下载落盘"。落盘目录支持自定义（config.media.avatar_dir / fanart_dir），可为
# 绝对路径，便于把媒体资源放到独立磁盘或整体迁移。db 中仅存相对文件名，路径变更
# 不影响数据，只需改配置即可重新指向。


def is_remote(value: str) -> bool:
    """判断头像/背景字段是远程 URL 还是本地相对文件名。"""
    return bool(value) and str(value).lower().startswith(("http://", "https://"))


def _resolve_location(location: str, cfg: Dict[str, Any]) -> Optional[bytes]:
    """location 可以是远程 URL（需下载）或本地图片路径（直接读）。返回图片字节或 None。"""
    if not location:
        return None
    if is_remote(location):
        return download(location, cfg)
    p = Path(location)
    if p.exists() and p.is_file() and p.stat().st_size > 512:
        try:
            return p.read_bytes()
        except Exception:
            return None
    return None


def save_avatar(name: str, location: str, cfg: Dict[str, Any]) -> Optional[str]:
    """保存女优头像。name 通常为女优名（作为稳定 key）。返回相对文件名。"""
    data = _resolve_location(location, cfg)
    if not data:
        return None
    d = avatar_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    ext = _guess_ext(data, location if is_remote(location) else "")
    fname = f"{safe_key(name)}{ext}"
    (d / fname).write_bytes(data)
    return fname


def save_fanart(key: str, location: str, cfg: Dict[str, Any]) -> Optional[str]:
    """保存影片背景大图（fanart）。key 通常为番号。返回相对文件名。"""
    data = _resolve_location(location, cfg)
    if not data:
        return None
    d = fanart_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    ext = _guess_ext(data, location if is_remote(location) else "")
    fname = f"{safe_key(key)}{ext}"
    (d / fname).write_bytes(data)
    return fname


def avatar_path(filename: str) -> Optional[Path]:
    if not filename or is_remote(filename):
        return None
    p = avatar_dir() / filename
    return p if p.exists() else None


def fanart_path(filename: str) -> Optional[Path]:
    if not filename or is_remote(filename):
        return None
    p = fanart_dir() / filename
    return p if p.exists() else None

