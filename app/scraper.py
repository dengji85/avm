# -*- coding: utf-8 -*-
"""元数据抓取编排：调用数据源 -> 写入数据库 -> 落地封面。"""
from __future__ import annotations

import os
import secrets
import tempfile
import threading
from itertools import islice
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from requests.exceptions import (
        Timeout, ConnectionError as ReqConnectionError, ConnectTimeout,
        ChunkedEncodingError, HTTPError,
    )
    _HAS_REQ = True
except Exception:  # requests 不可用（极少见）时退化为宽松判断
    _HAS_REQ = False

from . import images, nfo_writer, store
from .config import load_config, avatar_dir, nfo_export_cfg
from .db import connect, query_all
from .jobs import SCRAPE
from .providers import build_providers
from .providers.base import NetBlocked, NetError

# 抓取结果里可以直接写回影片表的文本字段
_TEXT_FIELDS = ("title", "original_title", "plot", "release_date", "director")

# 这些字符串是浏览器错误页/网络失败页面的标题，绝不应当作影片元数据写入
_BAD_TEXT_VALUES = (
    "无法访问此网站", "无法访问此网站。", "ERR_CONNECTION_REFUSED",
    "ERR_NAME_NOT_RESOLVED", "ERR_INTERNET_DISCONNECTED", "This site can’t be reached",
    "This site can't be reached", "This page isn’t working", "Hmm, we can’t reach this page",
)


def _is_bad_text(value: Any) -> bool:
    """刮削回填时，浏览器错误页标题等噪声应当丢弃。"""
    return isinstance(value, str) and value.strip() in _BAD_TEXT_VALUES


def _is_empty(value: Any) -> bool:
    return value in (None, "", 0, 0.0)


def _classify_error(exc: BaseException) -> str:
    """把一个数据源异常归类为细类，决定它是否写进跳过名单，以及面板如何呈现。

    - 'blocked' : 反爬/人机验证页拦截（NetBlocked）。临时性访问受阻，
                  下次可能放行，不应跳过；面板提示填 Cookie / 开 CDP。
    - 'neterr'  : 临时网络/服务端错误（超时、连接失败、5xx）。不应跳过，可重试。
    - 'miss'    : 明确无此片（HTTP 4xx）。数据源稳定没有，跳过可省时间。
    - 'parse_err': 其它异常（解析崩溃、字段错误等）。通常稳定失败，计入跳过更省心。
    """
    if isinstance(exc, NetError):
        # 数据源临时故障：源站抽风、本地刮削服务没启动、鉴权失败等。
        # 明确不是「这部片不存在」，不能写进跳过名单。
        return "neterr"
    if not _HAS_REQ:
        return "parse_err"
    if isinstance(exc, NetBlocked):
        # 反爬/人机验证页拦截：临时性访问受阻，下次可能放行，不应跳过。
        return "blocked"
    if isinstance(exc, (Timeout, ReqConnectionError, ConnectTimeout, ChunkedEncodingError)):
        return "neterr"
    if isinstance(exc, HTTPError):
        code = getattr(getattr(exc, "response", None), "status_code", None)
        if isinstance(code, int) and 500 <= code < 600:
            return "neterr"
        return "miss"  # 4xx：源确实没有这部
    return "parse_err"


def apply_metadata(conn, movie_id: int, meta: Dict[str, Any], cfg: Dict[str, Any],
                   overwrite: bool = False, mark_scraped: bool = True,
                   force_cover: bool = False) -> Dict[str, Any]:
    """把抓到的元数据写入影片，返回实际改动的字段。

    mark_scraped=False 时不写 scraped_at：用于「扫描后自动导入本地 NFO」——
    只把本地整理的信息带进来，仍保留它被在线刮削补齐缺失字段的机会。
    """
    current = store.movie_detail(conn, movie_id)
    if not current:
        return {"changed": []}

    # 字段锁：用户在预览里确认过「这个字段是对的」，后续任何刮削（含强制）都不覆盖。
    # 放在写入层而不是 UI 层，批量刮削 / 定时刮削 / 换源重试同样受保护。
    locks = current.get("field_locks") or {}

    def _locked(field: str) -> bool:
        return bool(locks.get(field))

    payload: Dict[str, Any] = {}
    for field in _TEXT_FIELDS:
        if (field in meta and not _locked(field) and not _is_bad_text(meta[field])
                and (overwrite or _is_empty(current.get(field)))):
            payload[field] = meta[field]
    # 扫描阶段的标题只是从文件名猜的，遇到真标题应当替换：
    # - 标题为空或等于番号（只有番号可用）时，任何源的真标题都可替换；
    # - 本地 NFO/JSON 是用户整理的权威数据，若该片还没正式刮削过
    #   （scraped_at 为空），允许它覆盖扫描阶段从文件名猜出的标题。
    if meta.get("title") and not _is_bad_text(meta.get("title")) and not _locked("title"):
        is_local = str(meta.get("source") or "").startswith("local_nfo")
        if (current.get("title") in (current.get("code"), "", None)
                or (is_local and not current.get("scraped_at"))):
            payload["title"] = meta["title"]
    # 本地 NFO / JSON 里的番号：仅当影片当前还没有番号时回写。
    # 文件名解析不出番号、但同目录 NFO 里写着番号的影片，可借此自愈
    # （store.update_movie 会同步把 has_code 置 1，后续在线刮削才能带上番号补齐）。
    src_code = str(meta.get("code") or "").strip()
    if src_code and not _is_bad_text(src_code) and not current.get("has_code"):
        payload["code"] = src_code

    if "runtime" in meta and not _locked("runtime") and (overwrite or _is_empty(current.get("runtime"))):
        payload["runtime"] = meta["runtime"]
    if "rating" in meta and not _locked("rating") and (overwrite or _is_empty(current.get("rating"))):
        # 刮削源多为 0–10 分（javbus 等），界面是 5 星制 → 折半统一口径
        try:
            raw = float(meta["rating"] or 0)
        except (TypeError, ValueError):
            raw = 0.0
        payload["rating"] = round(raw / 2.0, 1) if raw > 5 else round(raw, 1)

    for field in ("studio", "publisher", "series"):
        if meta.get(field) and not _locked(field) and (overwrite or _is_empty(current.get(field))):
            payload[field] = meta[field]

    for field in ("actresses", "genres", "tags"):
        if meta.get(field) and not _locked(field) and (overwrite or not current.get(field)):
            payload[field] = meta[field]

    if payload:
        # 刮削新建的标签打 source='scraper'，与人工 / AI 来源区分，便于后期批量清理
        store.update_movie(conn, movie_id, payload, tag_source="scraper")

    cover_changed = False
    if cfg.get("cover", {}).get("download", True) and meta.get("cover") and not _locked("cover"):
        # 覆盖策略交给 save_cover：force（重刮覆盖）/ 抽帧占位 / 新图明显更好，三者之一才换
        before_cover = str(current.get("cover") or "")
        before_sig = images.cover_signature(before_cover)
        saved = save_cover(conn, current, str(meta["cover"]), cfg,
                           source=meta.get("source", "scrape"),
                           force=bool(overwrite) or bool(force_cover),
                           replace_placeholder=(current.get("cover_source") == "video"))
        # 封面文件名由 safe_key(key) 决定，替换后往往同名覆盖，光比文件名会把
        # 成功的替换记成「封面 0」；用文件签名（大小 + mtime）判断才准。
        cover_changed = bool(saved) and (
            saved != before_cover or images.cover_signature(saved) != before_sig)

    fanart_changed = False
    if cfg.get("media", {}).get("fanart_download", True) and meta.get("fanart") and not _locked("fanart"):
        if overwrite or not current.get("fanart"):
            fanart_changed = bool(save_fanart(conn, current, str(meta["fanart"]), cfg,
                                              source=meta.get("source", "scrape")))

    # 女优头像：刮削阶段抓到的头像 URL 直接落盘（不依赖 media.avatar_download 开关，
    # 因为源站已给出确切头像，且用户需要女优头像真正显示）。仅补不覆盖已有本地头像。
    avatar_changed = 0
    av_map = meta.get("actress_avatars") or {}
    if av_map:
        avatar_changed = _save_actress_avatars(conn, av_map, cfg)

    # 女优资料（身高/三围/生日/头像）：素人刮削时 av-wiki 顺带抓到的，更新女优表（补空不覆盖）
    prof_map = meta.get("actress_profiles") or {}
    if prof_map:
        _save_actress_profiles(conn, prof_map, cfg)

    if mark_scraped:
        conn.execute(
            "UPDATE movies SET scraped_at = datetime('now','localtime'), scrape_source = ? WHERE id = ?",
            (str(meta.get("source", ""))[:120], movie_id),
        )
    changed = sorted(payload.keys()) + (["cover"] if cover_changed else []) + (["fanart"] if fanart_changed else [])

    # 刮削结果落盘到影片目录（给 Emby / Jellyfin / Kodi 用）。默认关闭，开启后
    # 单部刮削、批量刮削、扫描后导入本地 NFO 三条路径都会自动写回。
    # 写盘失败只记录、不外抛：落盘是附加能力，不能反过来拖垮刮削。
    if changed and nfo_export_cfg(cfg).get("enabled"):
        try:
            nfo_writer.export_movie(conn, movie_id, cfg=cfg)
        except Exception:
            pass

    return {"changed": changed, "source": meta.get("source", "")}


def save_cover(conn, movie: Dict[str, Any], location: str, cfg: Dict[str, Any],
               source: str = "manual", force: bool = False,
               replace_placeholder: bool = False) -> Optional[str]:
    """保存封面（URL 或本地文件），并按「更清晰才替换」决定是否覆盖旧图。

    规则（解决「重刮也换不掉历史低清图」）：
      * force=True（用户手工设置封面）→ 无条件替换；
      * 没有旧封面 / 旧封面是抽帧占位（replace_placeholder）→ 直接写；
      * 新图明显更好（面积 ≥ 1.6 倍，或旧图宽度 < 600 且新图更宽）→ 升级替换；
      * 否则保留旧图，但仍然确保竖版海报存在。
    写完横版封面后：先本地生成 2:3 竖版海报，再（可配置）向 DMM 抓官方竖版覆盖。
    """
    key = movie["key"]
    # 先把候选图拿到内存，避免未通过质量判定却已在磁盘留下垃圾
    data: Optional[bytes] = None
    if str(location).lower().startswith(("http://", "https://")):
        data = images.download(location, cfg)
    else:
        p = Path(location)
        if p.exists() and p.is_file() and p.stat().st_size > 512:
            try:
                data = p.read_bytes()
            except OSError:
                data = None
    if not data:
        return None

    new_size = images.bytes_size(data)
    cur_name = str(movie.get("cover") or "")
    cur_size = images.cover_size(cur_name) if cur_name else None
    take_it = (force or replace_placeholder or not cur_name
               or images.better_cover(new_size, cur_size))

    name = cur_name
    if take_it:
        saved = images.save_bytes(key, data, location)
        if saved:
            name = saved
            conn.execute(
                "UPDATE movies SET cover = ?, cover_source = ? WHERE id = ?",
                (name, source[:60], movie["id"]),
            )
        elif not cur_name:
            return None

    if not name:
        return None

    code = str(movie.get("code") or "").strip()
    # 1) 先尝试把横版封面升级成 DMM 大图（2184×1468），质量不足则不换。
    # 原来只认 scrape / matched / local 三种 source，多源合并后 source 会变成
    # "local_nfo+javdb" 这类复合名，反而被跳过，站点给的小图（800×538）就没升级。
    # 改为「只要不是用户手动上传的图」都允许尝试。
    if code and source not in ("manual", "upload", "user"):
        up = images.upgrade_from_dmm(str(key), code, cfg, cover_file=name)
        if up.get("cover") and up["cover"] != name:
            name = up["cover"]
            conn.execute("UPDATE movies SET cover = ? WHERE id = ?", (name, movie["id"]))
    # 2) 再生成竖版海报：官方 ps 优先（开关控制），否则从最终封面裁切
    images.ensure_poster(name, cfg, code=code,
                         allow_network=images.poster_dmm_enabled(cfg))
    return name


def save_fanart(conn, movie: Dict[str, Any], location: str, cfg: Dict[str, Any],
                source: str = "manual") -> Optional[str]:
    """保存影片背景大图（fanart）。location 可以是 URL 或本地图片路径。"""
    key = movie["key"]
    name: Optional[str] = None
    if str(location).lower().startswith(("http://", "https://")):
        data = images.download(location, cfg)
        if data:
            name = images.save_fanart(key, location, cfg)
    else:
        p = Path(location)
        if p.exists() and p.is_file():
            name = images.save_fanart(key, str(p), cfg)
    if name:
        conn.execute(
            "UPDATE movies SET fanart = ?, fanart_source = ? WHERE id = ?",
            (name, source[:60], movie["id"]),
        )
    return name


def _save_actress_avatars(conn, av_map: Dict[str, str], cfg: Dict[str, Any]) -> int:
    """把刮削得到的女优头像 URL 落盘为本地文件，并写回 actresses.avatar。

    仅补不覆盖：已有本地文件名（非远程 URL）的女优不会动；远程 URL 会被下载替换
    为本地文件。返回实际落盘数量。
    """
    if not av_map:
        return 0
    rows = query_all(conn, "SELECT id, name, avatar FROM actresses")
    by_name = {r["name"]: r for r in rows}
    changed = 0
    for name, url in av_map.items():
        r = by_name.get(name)
        if not r or not url:
            continue
        # 已有本地文件则跳过（不覆盖）
        if r["avatar"] and not images.is_remote(r["avatar"]):
            continue
        name_on_disk = images.save_avatar(name, url, cfg)
        if name_on_disk:
            conn.execute(
                "UPDATE actresses SET avatar = ? WHERE id = ?",
                (name_on_disk, r["id"]),
            )
            changed += 1
    return changed


def _save_actress_profiles(conn, prof_map: Dict[str, Dict[str, Any]],
                           cfg: Dict[str, Any]) -> int:
    """把素人刮削顺带抓到的女优资料（身高/三围/生日/头像）写入女优表。

    仅补空不覆盖已有字段；头像仅在本地无头像时下载落盘。返回更新的女优数。
    """
    if not prof_map:
        return 0
    rows = query_all(conn, "SELECT id, name, avatar FROM actresses")
    by_name = {r["name"]: r for r in rows}
    changed = 0
    for name, prof in prof_map.items():
        r = by_name.get(name)
        if not r or not isinstance(prof, dict):
            continue
        sets: Dict[str, Any] = {}
        # 先查当前值（补空不覆盖）
        _cur_rows = query_all(conn, "SELECT height,bust,waist,hip,cup,birthday,birthplace,hobby,profile "
                                    "FROM actresses WHERE id=?", (r["id"],))
        cur = _cur_rows[0] if _cur_rows else None
        for fld in ("height", "bust", "waist", "hip", "cup", "birthday",
                    "birthplace", "hobby", "profile"):
            val = prof.get(fld)
            if val in (None, ""):
                continue
            existing = cur.get(fld) if cur else None
            if existing not in (None, ""):
                continue
            sets[fld] = val
        # 头像：仅当本地无头像时下载
        avatar_url = prof.get("avatar_url")
        if avatar_url and (not r["avatar"] or images.is_remote(r["avatar"])):
            disk = images.save_avatar(name, avatar_url, cfg)
            if disk:
                sets["avatar"] = disk
        if sets:
            cols = ", ".join(f"{k}=?" for k in sets)
            conn.execute(f"UPDATE actresses SET {cols} WHERE id=?", list(sets.values()) + [r["id"]])
            changed += 1
    return changed


def cache_remote_avatars(conn, cfg: Dict[str, Any] | None = None) -> Dict[str, int]:
    """把 actresses 表中仍是远程 URL 的头像，下载并落盘到配置的 avatar_dir。

    用于「把远程头像下载下来作为本地数据一部分」的按需迁移；仅在开启
    media.avatar_download 时执行实际下载，否则只统计可下载数量。
    """
    cfg = cfg or load_config()
    if not cfg.get("media", {}).get("avatar_download", False):
        return {"skipped": 1, "downloaded": 0, "failed": 0}
    rows = query_all(conn, "SELECT id, name, avatar FROM actresses WHERE avatar <> ''")
    downloaded = failed = 0
    for r in rows:
        url = r["avatar"]
        if not images.is_remote(url):
            continue  # 已是本地文件
        name = images.save_avatar(r["name"], url, cfg)
        if name:
            conn.execute("UPDATE actresses SET avatar = ? WHERE id = ?", (name, r["id"]))
            downloaded += 1
        else:
            failed += 1
    return {"skipped": 0, "downloaded": downloaded, "failed": failed}



def _prefetch_images(meta: Optional[Dict[str, Any]], cfg: Dict[str, Any]):
    """把 meta 中的远程图片 URL 预下载为本地临时文件。

    返回 (meta副本, tmp_files)。批量并行时由 worker 调用，主线程据此把临时
    文件路径交给 apply_metadata（走 save_local_file，不再联网）。临时文件在
    主线程写库完成后续删。
    """
    if not meta:
        return meta, []
    m = dict(meta)
    tmp: List[str] = []

    def _dl(field: str) -> None:
        url = m.get(field)
        if isinstance(url, str) and url.lower().startswith(("http://", "https://")):
            data = images.download(url, cfg)
            if data:
                base, ext = os.path.splitext(url.split("?")[0])
                suf = ext.lower() if ext.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif") else ".jpg"
                fd, path = tempfile.mkstemp(suffix=suf)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                tmp.append(path)
                m[field] = path

    _dl("cover")
    _dl("background")
    _dl("fanart")
    for av in (m.get("actresses") or []):
        if isinstance(av, dict) and isinstance(av.get("image"), str) \
                and av["image"].lower().startswith(("http://", "https://")):
            url = av["image"]
            data = images.download(url, cfg)
            if data:
                base, ext = os.path.splitext(url.split("?")[0])
                suf = ext.lower() if ext.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif") else ".jpg"
                fd, path = tempfile.mkstemp(suffix=suf)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                tmp.append(path)
                av["image"] = path
    return m, tmp


def _cover_rank(provider_name: str) -> int:
    """封面来源排序：0 = 在线源（优先），1 = 本地 NFO（通常是用户已有的小图）。"""
    return 1 if str(provider_name or "") == "local_nfo" else 0

def scrape_one(conn, movie_id: int, providers: List[Any], cfg: Dict[str, Any],
               overwrite: bool = False, force_cover: bool = False) -> Dict[str, Any]:
    """单部刮削（供 API 单部补头像 / 单部抓取）。在主线程同步抓 + 写库。"""
    movie = store.movie_detail(conn, movie_id)
    if not movie:
        return {"ok": False, "reason": "影片不存在"}
    if not providers:
        return {"ok": False, "reason": "没有启用任何元数据源"}
    if SCRAPE.cancelled:
        return {"ok": False, "reason": "cancelled"}

    # 无番号影片：在线源按番号查不到，只让本地 NFO 源参与（命中后会把番号回写）。
    run_providers = providers
    if not str(movie.get("code") or "").strip():
        run_providers = [p for p in providers if p.name == "local_nfo"]

    primary_meta = None
    primary_name = None
    best_cover = None       # (rank, url, provider)
    covers_all: List[tuple] = []   # 所有封面候选，重刮时按实际像素挑最大
    provider_errors: List[str] = []  # 逐源失败原因（单源异常不再中断整部刮削）
    for provider in run_providers:
        try:
            meta = provider.fetch(movie)
        except Exception as exc:
            # 以前这里直接 return，等于「第一个源网络抖一下，后面的源全不跑」。
            # 与批量版保持一致：单源失败隔离，继续下一个源。
            provider_errors.append(f"{provider.name}: {getattr(provider, 'last_error', '') or exc}")
            continue
        if not meta:
            continue
        if primary_meta is None:
            # 第一个命中的源作为主源，写入全部元数据
            primary_meta = meta
            primary_name = provider.name
        else:
            # 后续源：补齐主源缺失的文本字段（不覆盖已有值）
            merged = dict(primary_meta)
            for key, val in meta.items():
                if key in ("source", "cover") or val in (None, "", [], 0):
                    continue
                if merged.get(key) in (None, "", [], 0):
                    merged[key] = val
            primary_meta = merged
        # 封面单独竞标：在线源优先，本地 NFO 靠后（最终仍过质量门）
        url = str(meta.get("cover") or "").strip()
        if url:
            rank = _cover_rank(provider.name)
            covers_all.append((rank, url, provider.name))
            if best_cover is None or rank < best_cover[0]:
                best_cover = (rank, url, provider.name)

    if primary_meta is None:
        if provider_errors:
            return {"ok": False,
                    "reason": "所有数据源均未命中（" + "；".join(provider_errors)[:300] + "）"}
        return {"ok": False, "reason": "所有数据源均未命中"}
    # 重刮（overwrite）：多个候选时实际下载比像素面积，取最大的一张
    if overwrite and len(covers_all) > 1:
        best_area = -1
        for rank, url, pname in covers_all:
            data = images.download(url, cfg)
            sz = images.bytes_size(data) if data else None
            if not sz:
                continue
            area = sz[0] * sz[1]
            if area > best_area:
                best_area = area
                best_cover = (rank, url, pname)
    if best_cover and str(primary_meta.get("cover") or "") != best_cover[1]:
        primary_meta = dict(primary_meta)
        primary_meta["cover"] = best_cover[1]
        primary_meta["source"] = f"{primary_name}+{best_cover[2]}"
    try:
        result = apply_metadata(conn, movie_id, primary_meta, cfg, overwrite,
                               force_cover=force_cover)
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    return {"ok": True, "provider": primary_name, **result}


# ---------------------------------------------------------------- 刮削预览
#
# 预览 = 真实抓取一遍但不写库，把「每个字段将变成什么、来自哪个源、是否已锁定」
# 交给用户逐项确认。确认结果按预览 token 暂存在内存里，应用时直接用同一份抓取
# 结果写库，避免用户点「应用」又重新联网抓一次（既慢又可能抓到不同数据）。

_PREVIEW_TTL = 900
_PREVIEW_MAX = 20
_PREVIEW_CACHE: Dict[str, Dict[str, Any]] = {}
_PREVIEW_LOCK = threading.Lock()

#: 预览展示顺序：文本 → 数值 → 分类 → 图片
_PREVIEW_TEXT = ("title", "original_title", "plot", "release_date", "director")
_PREVIEW_LIST = ("actresses", "genres", "tags")
_PREVIEW_TAXONOMY = ("studio", "publisher", "series")


def _preview_names(value: Any) -> List[str]:
    """把元数据 / 影片字段统一成名称列表（列表、逗号串、dict 混排都能吃）。"""
    if not value:
        return []
    if isinstance(value, str):
        items: List[Any] = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [value]
    out: List[str] = []
    for item in items:
        if isinstance(item, dict):
            item = item.get("name") or item.get("title") or ""
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _preview_numbers(value: Any) -> float:
    try:
        return float(str(value or 0).strip())
    except (TypeError, ValueError):
        return 0.0


def _fetch_for_preview(movie: Dict[str, Any], providers: List[Any]):
    """只抓不写：返回合并后的元数据、主源、逐字段来源、逐源状态。"""
    primary_meta: Optional[Dict[str, Any]] = None
    primary_name = ""
    field_sources: Dict[str, str] = {}
    best_cover = None
    per_provider: List[Dict[str, Any]] = []

    run_providers = providers
    if not str(movie.get("code") or "").strip():
        run_providers = [p for p in providers if p.name == "local_nfo"]

    for provider in run_providers:
        t0 = time.monotonic()
        try:
            if not provider.can_handle(movie):
                per_provider.append({
                    "provider": provider.name, "status": "skip",
                    "reason": "番号类型不在本源收录范围",
                    "elapsed_ms": 0,
                })
                continue
        except Exception:
            pass
        try:
            meta = provider.fetch(movie)
        except Exception as exc:
            cls = _classify_error(exc)
            per_provider.append({
                "provider": provider.name, "status": cls,
                "reason": (getattr(provider, "last_error", "") or f"{type(exc).__name__}: {exc}")[:400],
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            })
            continue
        if not meta:
            raw = getattr(provider, "last_error", "") or ""
            per_provider.append({
                "provider": provider.name,
                "status": "blocked" if raw and _looks_blocked_reason(raw) else "miss",
                "reason": raw or "无匹配结果",
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            })
            continue
        per_provider.append({
            "provider": provider.name, "status": "ok", "reason": "命中",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        })
        if primary_meta is None:
            primary_meta = meta
            primary_name = provider.name
            field_sources = {
                k: provider.name for k, v in meta.items()
                if k != "source" and v not in (None, "", [], 0)
            }
        else:
            merged = dict(primary_meta)
            for key, val in meta.items():
                if key in ("source", "cover") or val in (None, "", [], 0):
                    continue
                cur = merged.get(key)
                if cur in (None, "", [], 0):
                    merged[key] = val
                    field_sources[key] = provider.name
                elif isinstance(cur, list) and isinstance(val, list):
                    extra = [x for x in val if x and x not in cur]
                    if extra:
                        merged[key] = cur + extra
                        field_sources[key] = (
                            f"{field_sources.get(key) or primary_name}+{provider.name}")
            primary_meta = merged
        url = str(meta.get("cover") or "").strip()
        if url:
            rank = _cover_rank(provider.name)
            if best_cover is None or rank < best_cover[0]:
                best_cover = (rank, url, provider.name)

    if primary_meta and best_cover and str(primary_meta.get("cover") or "") != best_cover[1]:
        primary_meta = dict(primary_meta)
        primary_meta["cover"] = best_cover[1]
        field_sources["cover"] = best_cover[2]
    return primary_meta, primary_name, field_sources, per_provider


def _build_preview_fields(movie: Dict[str, Any], meta: Dict[str, Any],
                          field_sources: Dict[str, str], primary_name: str) -> List[Dict[str, Any]]:
    locks = movie.get("field_locks") or {}
    out: List[Dict[str, Any]] = []

    def add(field: str, kind: str, current: Any, proposed: Any, changed: bool,
            source: str = "") -> None:
        out.append({
            "field": field, "kind": kind,
            "current": current, "proposed": proposed,
            "changed": bool(changed), "locked": bool(locks.get(field)),
            "source": source or field_sources.get(field) or primary_name,
        })

    for field in _PREVIEW_TEXT:
        proposed = str(meta.get(field) or "").strip()
        if _is_bad_text(proposed):
            continue
        current = str(movie.get(field) or "").strip()
        if not proposed and not locks.get(field):
            continue
        add(field, "text", current, proposed, proposed != current)

    if meta.get("runtime") or locks.get("runtime"):
        current = int(movie.get("runtime") or 0)
        proposed = int(meta.get("runtime") or 0)
        add("runtime", "number", current, proposed, proposed != current)

    if meta.get("rating") or locks.get("rating"):
        current = round(_preview_numbers(movie.get("rating")), 1)
        raw = _preview_numbers(meta.get("rating"))
        proposed = round(raw / 2.0, 1) if raw > 5 else round(raw, 1)
        add("rating", "number", current, proposed, proposed != current)

    for field in _PREVIEW_TAXONOMY:
        proposed = str(meta.get(field) or "").strip()
        current = str(movie.get(field) or "").strip()
        if not proposed and not locks.get(field):
            continue
        add(field, "text", current, proposed, proposed != current)

    for field in _PREVIEW_LIST:
        proposed = _preview_names(meta.get(field))
        current = _preview_names(movie.get(field))
        if not proposed and not locks.get(field):
            continue
        add(field, "list", current, proposed, proposed != current)

    cover = str(meta.get("cover") or "").strip()
    if cover or locks.get("cover"):
        add("cover", "image", 1 if movie.get("cover") else 0, cover, bool(cover))
    fanart = str(meta.get("fanart") or "").strip()
    if fanart or locks.get("fanart"):
        add("fanart", "image", 1 if movie.get("fanart") else 0, fanart, bool(fanart))

    return out


def preview_scrape(conn, movie_id: int, providers: List[Any], cfg: Dict[str, Any],
                   only: str = "") -> Dict[str, Any]:
    """刮削预览：真实抓取但不写库，返回逐字段差异与来源。"""
    movie = store.movie_detail(conn, movie_id)
    if not movie:
        return {"ok": False, "reason": "影片不存在"}
    plist = providers
    if only:
        plist = [p for p in providers if p.name == only]
        if not plist:
            return {"ok": False, "reason": f"未启用数据源：{only}"}
    if not plist:
        return {"ok": False, "reason": "没有启用任何元数据源"}

    meta, primary_name, field_sources, per_provider = _fetch_for_preview(movie, plist)
    if not meta:
        return {
            "ok": False,
            "reason": "所有数据源均未命中",
            "movie_id": movie_id,
            "code": movie.get("code") or "",
            "providers": per_provider,
        }

    now = time.time()
    token = secrets.token_urlsafe(16)
    with _PREVIEW_LOCK:
        for key in [k for k, v in _PREVIEW_CACHE.items() if v.get("expires", 0) < now]:
            _PREVIEW_CACHE.pop(key, None)
        while len(_PREVIEW_CACHE) >= _PREVIEW_MAX:
            _PREVIEW_CACHE.pop(next(iter(_PREVIEW_CACHE)))
        _PREVIEW_CACHE[token] = {
            "movie_id": int(movie_id), "meta": meta,
            "provider": primary_name, "expires": now + _PREVIEW_TTL,
        }

    return {
        "ok": True,
        "movie_id": movie_id,
        "code": movie.get("code") or "",
        "provider": primary_name,
        "source": meta.get("source") or primary_name,
        "token": token,
        "providers": per_provider,
        "fields": _build_preview_fields(movie, meta, field_sources, primary_name),
        "locks": dict(movie.get("field_locks") or {}),
    }


def apply_scrape_preview(conn, movie_id: int, token: str, decisions: Dict[str, Any],
                         lock_patch: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """应用预览中用户勾选的字段，并保存字段锁调整。"""
    with _PREVIEW_LOCK:
        item = _PREVIEW_CACHE.get(token)
        if item and item.get("expires", 0) < time.time():
            _PREVIEW_CACHE.pop(token, None)
            item = None
        if not item or int(item.get("movie_id") or 0) != int(movie_id):
            return {"ok": False, "reason": "预览已过期，请重新预览"}

    meta = item.get("meta") or {}
    chosen = {
        str(k) for k, v in (decisions or {}).items()
        if v in (True, 1, "1", "apply")
    }
    subset: Dict[str, Any] = {}
    for field in chosen:
        value = meta.get(field)
        if value in (None, "", [], 0):
            continue
        subset[field] = value
    if meta.get("source"):
        subset["source"] = meta["source"]
    # 女优头像 / 资料跟着 actresses 一起走，否则勾选女优后头像仍会丢
    if "actresses" in subset:
        for key in ("actress_avatars", "actress_profiles"):
            if meta.get(key):
                subset[key] = meta[key]

    result: Dict[str, Any] = {"changed": []}
    if subset:
        try:
            result = apply_metadata(conn, movie_id, subset, cfg, overwrite=True,
                                    force_cover="cover" in subset)
        except Exception:
            conn.rollback()
            raise
    if lock_patch:
        store.set_field_locks(conn, movie_id, lock_patch)
    conn.commit()
    with _PREVIEW_LOCK:
        _PREVIEW_CACHE.pop(token, None)
    return {
        "ok": True,
        "changed": result.get("changed") or [],
        "movie": store.movie_detail(conn, movie_id),
    }


def scrape_one_parallel(movie: Dict[str, Any], providers: List[Any], cfg: Dict[str, Any],
                        overwrite: bool = False) -> Dict[str, Any]:
    """批量并行版：worker 线程内执行，不碰数据库。

    职责：抓取元数据 + 预下载图片到本地临时文件。返回结构化结果，由主线程
    （唯一写者）写库。单源失败不影响整体，交后续源 / 回退处理。

    结果多了一个 neterr 标记：当所有源都因临时网络/服务端错误失败时置位，
    主线程据此**不**把该影片写进跳过名单（下次重跑仍可能成功）。
    """
    if SCRAPE.cancelled:
        return {"cancelled": True, "movie_id": movie.get("id"), "code": movie.get("code")}
    # 无番号影片：在线源按番号查不到，只让本地 NFO 源参与（命中后会把番号回写）。
    run_providers = providers
    if not str(movie.get("code") or "").strip():
        run_providers = [p for p in providers if p.name == "local_nfo"]
    primary_meta = None
    primary_name = None
    best_cover = None   # (rank, url, provider)：封面单独竞标，在线源优先
    net_err = False  # 是否存在「临时网络/服务端错误」或「反爬拦截」源（不进跳过名单）
    per_provider: List[Dict[str, Any]] = []  # 逐源明细，供失败面板诊断
    try:
        for provider in run_providers:
            # 智能跳过：按收录范围预判，本源不可能收录的番号直接跳过（不发请求）
            try:
                if not provider.can_handle(movie):
                    per_provider.append({
                        "provider": provider.name,
                        "status": "skip",
                        "reason": "番号类型不在本源收录范围",
                        "elapsed_ms": 0,
                    })
                    continue
            except Exception:
                pass  # 预判失败不影响主流程，照常抓取
            t0 = time.monotonic()
            try:
                meta = provider.fetch(movie)
                status = "ok" if meta else "miss"
                raw = provider.last_error or ""
                # fetch 静默返回 None 但 last_error 暗示被拦：归为 blocked
                if status == "miss" and raw and _looks_blocked_reason(raw):
                    status = "blocked"
                per_provider.append({
                    "provider": provider.name,
                    "status": status,
                    "reason": raw or ("命中" if meta else "无匹配结果"),
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                })
            except Exception as exc:
                # 单源异常：分类后继续后续源（异常隔离）
                cls = _classify_error(exc)
                if cls in ("neterr", "blocked"):
                    net_err = True
                per_provider.append({
                    "provider": provider.name,
                    "status": cls,
                    "reason": (getattr(provider, "last_error", "") or f"{type(exc).__name__}: {exc}")[:400],
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                })
                continue
            if not meta:
                continue
            # 封面候选：独立于主源
            _url = str(meta.get("cover") or "").strip()
            if _url:
                _rank = _cover_rank(provider.name)
                if best_cover is None or _rank < best_cover[0]:
                    best_cover = (_rank, _url, provider.name)
            if primary_meta is None:
                primary_meta = meta
                primary_name = provider.name
                continue
            # 后续源补齐主源缺失的字段（早期只补封面，导致本地 nfo / 补充源的
            # 标题、女优、类型、简介等被整体丢弃）。列表型字段取并集，
            # 避免只拿到某一源的少量标签。
            merged = dict(primary_meta)
            changed = False
            for key, val in meta.items():
                if key in ("source", "cover") or val in (None, "", [], 0):
                    continue
                cur = merged.get(key)
                if cur in (None, "", [], 0):
                    merged[key] = val
                    changed = True
                elif isinstance(cur, list) and isinstance(val, list):
                    extra = [x for x in val if x and x not in cur]
                    if extra:
                        merged[key] = cur + extra
                        changed = True
            if changed:
                merged["source"] = f"{primary_name}+{provider.name}"
                primary_meta = merged

        if best_cover and primary_meta is not None:
            if str(primary_meta.get("cover") or "") != best_cover[1]:
                primary_meta = dict(primary_meta)
                primary_meta["cover"] = best_cover[1]
                primary_meta["source"] = f"{primary_name}+{best_cover[2]}"

        if primary_meta is None:
            # 没有命中：若是网络/服务端临时错误或被拦导致，标记 neterr（不进跳过名单）
            return {"miss": True, "neterr": net_err, "detail": per_provider,
                    "movie_id": movie.get("id"), "code": movie.get("code")}
        m, tmp = _prefetch_images(primary_meta, cfg)
        return {"movie_id": movie.get("id"), "code": movie.get("code"),
                "meta": m, "tmp": tmp, "provider": primary_name, "detail": per_provider}
    except Exception as exc:  # 整体兜底，绝不抛出到 future 外
        return {"error": str(exc)[:300], "movie_id": movie.get("id"), "code": movie.get("code")}


def _looks_blocked_reason(raw: str) -> bool:
    """从 provider.last_error 文本反推是否被反爬拦截（兜底 used when fetch returns None）。"""
    key = ("cloudflare", "人机验证", "driver-verify", "age verification",
           "loader", "正在验证", "cf_clearance", "challenge-platform", "verify")
    low = (raw or "").lower()
    return any(k in low for k in key)


def sniff_local_cover(conn, movie_id: int, cfg: Dict[str, Any]) -> Optional[str]:
    movie = store.movie_detail(conn, movie_id)
    if not movie:
        return None
    for f in movie.get("files") or []:
        hit = images.find_local_cover(f["path"], movie.get("code") or "")
        if hit:
            return save_cover(conn, movie, str(hit), cfg, source="local")
    return None


def sniff_local_fanart(conn, movie_id: int, cfg: Dict[str, Any]) -> Optional[str]:
    """把同目录的 Emby 风格背景图（fanart / backdrop / landscape / thumb）登记为 fanart。

    只补空：已有 fanart（NFO 声明、远端刮削或本地补过）时不覆盖，所以用 NFO
    显式指定背景图的目录仍以 NFO 为准。只登记，不参与竖版海报生成，也不改原文件名。
    """
    movie = store.movie_detail(conn, movie_id)
    if not movie or str(movie.get("fanart") or ""):
        return None
    for f in movie.get("files") or []:
        path = str(f.get("path") or "")
        if not path or path.startswith("__avm_online__"):
            continue
        hit = images.find_local_fanart(path, movie.get("code") or "")
        if hit:
            return save_fanart(conn, movie, str(hit), cfg, source="local")
    return None


def import_local_nfo_one(conn, movie_id: int, cfg: Dict[str, Any]) -> bool:
    """读取影片同目录的本地 NFO/JSON 并写库（供「扫描后自动导入」调用）。

    与在线刮削的区别：
    - 只跑 local_nfo 一个源，纯离线、零网络；
    - 不标记 scraped_at（mark_scraped=False），这样随后点「刮削缺失」时仍会
      带上在线源来补齐本地 NFO 缺失的字段；
    - 仅补空字段（overwrite=False），不会覆盖已刮到或人工编辑过的内容；
    - 扫描阶段不下载远程封面（本地 NFO 里的相对图片路径会被 local_nfo 还原为
      本地绝对路径直接拷贝；写成 http(s) 的封面留给后续刮削去下载）。
    命中本地元数据返回 True。
    """
    movie = store.movie_detail(conn, movie_id)
    if not movie:
        return False
    from .providers.local_nfo import LocalNfoProvider
    meta = LocalNfoProvider(cfg).fetch(movie)
    if not meta:
        return False
    meta = dict(meta)
    for k in ("cover", "fanart"):
        if str(meta.get(k) or "").lower().startswith(("http://", "https://")):
            meta[k] = ""
    apply_metadata(conn, movie_id, meta, cfg, overwrite=False, mark_scraped=False)
    return True


# ----------------------------------------------------------------- 批量任务


def _nfo_holder_ids(conn, skip_ids: Optional[set] = None,
                    only_unscraped: bool = True) -> List[int]:
    """返回「文件名解析不出番号、但同目录存在本地 NFO/JSON」的影片 id。

    这些影片 has_code=0，会被常规的 has_code=1 过滤整体漏掉，本地 NFO 也就
    永远读不到。单独捞出来交给 local_nfo 处理（命中后会把 NFO 里的番号回写）。
    需要探测文件系统，故仅对候选影片逐个查同目录，不做全库遍历。
    """
    from . import nfo as nfo_mod
    where = "m.has_code = 0"
    if only_unscraped:
        where += " AND m.scraped_at = ''"
    rows = query_all(
        conn,
        f"SELECT m.id AS id, m.code AS code FROM movies m WHERE {where} "
        "AND EXISTS (SELECT 1 FROM movie_files f WHERE f.movie_id = m.id AND f.missing = 0)",
    )
    out: List[int] = []
    for r in rows:
        mid = int(r["id"])
        if skip_ids and mid in skip_ids:
            continue
        files = query_all(
            conn,
            "SELECT path FROM movie_files WHERE movie_id = ? AND missing = 0",
            (mid,),
        )
        for f in files:
            if nfo_mod.find_sidecar(f["path"], r["code"] or ""):
                out.append(mid)
                break
    return out


def _target_ids(conn, ids: Optional[List[int]], scope: str,
                skip_ids: Optional[set] = None) -> List[int]:
    """返回本次要刮削的影片 id 列表。

    skip_ids：来自 scrape_skip 的「已知稳定失败」影片集合。命中其中的项默认
    被排除（scope='all' 也排除），除非调用方显式传入 force（此时 skip_ids 应为
    None）。排除用 LEFT JOIN，避免大 IN 列表，也更直观。
    """
    if ids:
        return [int(i) for i in ids]
    skip_join = ""
    skip_where = ""
    params: List[Any] = []
    if skip_ids:
        skip_join = "LEFT JOIN scrape_skip ss ON ss.movie_id = movies.id"
        skip_where = " AND ss.movie_id IS NULL"
    if scope == "all":
        sql = f"SELECT movies.id AS mid FROM movies {skip_join} WHERE has_code = 1{skip_where} ORDER BY mid"
    elif scope == "nocover":
        sql = f"SELECT movies.id AS mid FROM movies {skip_join} WHERE has_code = 1 AND cover = ''{skip_where} ORDER BY mid"
    elif scope == "retry":
        # 只重跑被跳过名单里的项（用于「强制重跑失败项」）
        sql = "SELECT movie_id AS mid FROM scrape_skip ORDER BY mid"
        return [r["mid"] for r in query_all(conn, sql)]
    else:  # missing：只处理还没抓过的（且不在跳过名单）
        sql = (f"SELECT movies.id AS mid FROM movies {skip_join} "
               f"WHERE has_code = 1 AND scraped_at = ''{skip_where} ORDER BY mid")
    base = [r["mid"] for r in query_all(conn, sql, params)]
    # 无番号影片走不到上面的 has_code=1 过滤，会被整体漏掉；但它们的同目录里
    # 往往有整理好的 NFO/JSON，local_nfo 命中后还能把番号回写，因此补进队列。
    # all 范围连已刮过的也补，其余范围只补还没刮过的，避免每次全库探测文件系统。
    extra = _nfo_holder_ids(conn, skip_ids, only_unscraped=(scope != "all"))
    if extra:
        return sorted(set(base) | set(extra))
    return base


def preview_scrape_targets(conn, scope: str = "missing", limit: int = 8) -> Dict[str, Any]:
    """批量刮削 / 补封面的影响面预览；只读，不启动任务。

    scope 与 /scrape 一致：missing（还没抓过）、nocover（没封面）、retry（重试失败项）。
    影响面与真正运行时使用同一套 _target_ids，避免「预览 10 部、实际跑 100 部」。
    """
    scope = str(scope or "missing").strip()
    if scope not in ("missing", "nocover", "retry"):
        raise ValueError("scope 只能是 missing / nocover / retry")
    skip_ids = None
    if scope != "retry":
        try:
            skip_ids = {r["movie_id"] for r in
                        query_all(conn, "SELECT movie_id FROM scrape_skip")}
        except Exception:
            skip_ids = None
    targets = _target_ids(conn, None, scope, skip_ids)
    sample: List[Dict[str, Any]] = []
    if targets:
        take = targets[:max(1, min(20, int(limit or 8)))]
        marks = ",".join("?" for _ in take)
        rows = query_all(
            conn,
            "SELECT id, code, title, cover, scraped_at FROM movies "
            "WHERE id IN (%s) ORDER BY id" % marks,
            tuple(take),
        )
        sample = [{
            "id": r["id"],
            "code": r["code"] or "",
            "title": r["title"] or "",
            "has_cover": bool(r["cover"]),
            "scraped": bool(r["scraped_at"]),
        } for r in rows]
    return {"scope": scope, "total": len(targets), "sample": sample}


def _extract_remaining_covers(conn, cfg: Dict[str, Any], total: int) -> int:
    """刮削收尾：对仍无封面的影片，从视频抽帧兜底（临时占位封面）。
    返回成功抽取的数量。受 cover.auto_extract 开关控制。"""
    from .ext_components import ffmpeg_exe
    ffmpeg = ffmpeg_exe(cfg)
    ids = [r["id"] for r in query_all(
        conn, "SELECT id FROM movies WHERE cover = '' AND has_code = 1")]
    if not ids:
        return 0
    SCRAPE.message = f"正在为 {len(ids)} 部无封面影片从视频抽取封面…"
    ok = 0
    for i, mid in enumerate(ids):
        if SCRAPE.cancelled:
            break
        try:
            if store.extract_cover_from_video(conn, mid, ffmpeg):
                ok += 1
        except Exception:
            pass
        # 周期性刷新进度
        if (i + 1) % 20 == 0 or i == len(ids) - 1:
            SCRAPE.tick(f"封面抽取 {i + 1}/{len(ids)}")
    return ok


def run_scrape(ids: Optional[List[int]] = None, scope: str = "missing",
               overwrite: Optional[bool] = None, task_id: str = "",
               force: bool = False, force_cover: bool = False) -> Dict[str, Any]:
    cfg = load_config(refresh=True)
    if overwrite is None:
        overwrite = bool(cfg["scraper"].get("overwrite", False))
    providers = build_providers(cfg)
    delay = max(0, int(cfg["scraper"].get("delay_ms", 0))) / 1000.0
    auto_local = bool(cfg["cover"].get("auto_local", True))

    # 数据库里已有核心资料的女优：刮削前一次性查出并注入数据源，
    # 刮到这些女优时直接跳过档案页抓取（无需用户配置，已有资料不再重复抓）。
    # 判定「已有核心资料」= (身高或三围B 已有) 且 (生日或头像 已有)。
    try:
        _c = connect()
        try:
            ready_rows = query_all(
                _c,
                "SELECT name FROM actresses WHERE "
                "(COALESCE(height,'')<>'' OR COALESCE(bust,'')<>'') AND "
                "(COALESCE(birthday,'')<>'' OR COALESCE(avatar,'')<>'')",
            )
        finally:
            _c.close()
        ready_names = {r["name"] for r in ready_rows if r.get("name")}
        for p in providers:
            setter = getattr(p, "set_skip_actresses", None)
            if callable(setter):
                setter(ready_names)
    except Exception:
        pass  # 查库失败不影响主流程，退化为每次抓取

    def _touch_skip(conn, mid: int, code: str, reason: str, kind: str) -> None:
        """稳定失败时把影片加进跳过名单（累计失败次数）；已存在则 +1。"""
        try:
            conn.execute(
                """INSERT INTO scrape_skip (movie_id, code, reason, kind, count, auto, updated_at)
                       VALUES (?,?,?,?,1,1,datetime('now','localtime'))
                   ON CONFLICT(movie_id) DO UPDATE SET
                       reason=excluded.reason, kind=excluded.kind, count=count+1,
                       updated_at=datetime('now','localtime')""",
                (mid, code or "", reason[:300], kind),
            )
        except Exception as exc:
            SCRAPE.error(f"更新跳过名单失败：{exc}")

    def _clear_skip(conn, mid: int) -> None:
        """刮削成功后从跳过名单移除（自愈）。"""
        try:
            conn.execute("DELETE FROM scrape_skip WHERE movie_id = ?", (mid,))
        except Exception:
            pass

    def _log_row(conn, mid, label, code, provider, status, reason, elapsed_ms, ok, detail=None):
        """把单部结果写入持久化刮削日志（主线程唯一写者负责）。"""
        try:
            import json as _json
            fpath = ""
            frows = query_all(conn, "SELECT path FROM movie_files WHERE movie_id = ? LIMIT 1", (mid,))
            if frows:
                fpath = frows[0]["path"]
            detail_str = ""
            if detail:
                try:
                    detail_str = _json.dumps(detail, ensure_ascii=False)
                except Exception:
                    detail_str = ""
            conn.execute(
                """INSERT INTO scrape_logs
                       (task_id, file_path, code, provider, status, reason, elapsed_ms, movie_id, detail)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                (task_id, fpath, code or "", provider, status, reason[:500], int(elapsed_ms),
                 mid if ok else None, detail_str),
            )
        except Exception as log_exc:
            SCRAPE.error(f"写入刮削日志失败：{log_exc}")

    conn = connect()
    try:
        # 跳过名单：除非 force（强制全量重跑）或显式指定 ids，否则默认排除已知稳定失败项。
        skip_ids = None
        if not force and not ids and scope != "retry":
            try:
                skip_ids = {r["movie_id"] for r in
                            query_all(conn, "SELECT movie_id FROM scrape_skip")}
            except Exception:
                skip_ids = None
        targets = _target_ids(conn, ids, scope, skip_ids)
        SCRAPE.total = len(targets)
        SCRAPE.phase = "scraping"
        if not providers:
            SCRAPE.message = "没有启用任何元数据源，请先到「设置」中配置"
            return {"ok": False, "reason": "no_provider"}
        if not targets:
            SCRAPE.message = "没有需要刮削的影片"
            return {"ok": True, "success": 0, "miss": 0, "cancelled": False}
        SCRAPE.message = f"待处理 {len(targets)} 部，数据源：{', '.join(p.name for p in providers)}"

        workers = max(1, int(cfg["scraper"].get("workers", 4)))
        per_worker_delay = delay / workers if delay else 0.0

        def _process(mid: int, res: Dict[str, Any], t0: float) -> None:
            """在主线程（唯一写者）消费一个 worker 的结果：写库 + 记日志。"""
            row = conn.execute("SELECT code, title, key FROM movies WHERE id = ?", (mid,)).fetchone()
            label = (row["code"] or row["title"]) if row else str(mid)
            code = row["code"] if row else ""
            elapsed_ms = (time.monotonic() - t0) * 1000
            provider = res.get("source") or res.get("provider") or ""

            try:
                if res.get("cancelled"):
                    status, reason, ok = "miss", "已取消", False
                elif res.get("error"):
                    status, reason, ok = "error", res["error"], False
                elif res.get("miss"):
                    # 网络/服务端临时错误导致的整体未命中：不进跳过名单，下次仍可重试
                    if res.get("neterr"):
                        status, reason, ok = "miss", "数据源临时网络/服务端错误", False
                    else:
                        status, reason, ok = "miss", "所有数据源均未命中", False
                elif "meta" in res:
                    # 命中：主线程写库（单写者，封面已是本地临时文件，走 save_local_file 不联网）
                    meta = res["meta"]
                    ok = False
                    try:
                        ares = apply_metadata(conn, mid, meta, cfg, overwrite,
                                              force_cover=force_cover)
                        ok = True
                        reason = "成功"
                        status = "ok"
                        if "cover" in (ares.get("changed") or []):
                            SCRAPE.bump("cover")
                        # 数据源没给封面时，主线程兜底找一次本地图
                        if auto_local and not meta.get("cover"):
                            if sniff_local_cover(conn, mid, cfg):
                                SCRAPE.bump("cover_local")
                                ares.setdefault("cover_local", True)
                    except Exception as exc:
                        ok = False
                        status, reason = "error", f"写库异常: {exc}"
                        conn.rollback()
                    finally:
                        # 无论成败都清理 worker 落盘的临时图片文件
                        for tp in (res.get("tmp") or []):
                            try:
                                os.remove(tp)
                            except Exception:
                                pass
                else:
                    status, reason, ok = "miss", res.get("reason") or "未命中", False

                # 维护跳过名单：命中=自愈移除；稳定失败=沉淀进名单（临时网络错误例外）。
                if ok:
                    _clear_skip(conn, mid)
                elif status == "ok":
                    pass
                elif res.get("neterr") and res.get("miss"):
                    pass  # 临时错误不进名单
                elif status in ("miss", "error"):
                    if "取消" in reason:
                        pass  # 取消导致的未命中不沉淀
                    else:
                        kind = "error" if status == "error" else "miss"
                        _touch_skip(conn, mid, code, reason, kind)

                if ok:
                    SCRAPE.bump("success")
                else:
                    SCRAPE.counters.setdefault("reasons", {})
                    SCRAPE.counters["reasons"][reason] = SCRAPE.counters["reasons"].get(reason, 0) + 1
                    if status == "error":
                        SCRAPE.bump("fail")
                        SCRAPE.error(f"{label}：{reason}")
                    else:
                        SCRAPE.bump("miss")
                        SCRAPE.log(f"{label}：{reason}", "warn", code=code)
                _log_row(conn, mid, label, code, provider, status, reason, elapsed_ms, ok,
                         detail=res.get("detail"))
                conn.commit()
            finally:
                SCRAPE.tick(label)

        done = 0
        cancelled = False
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scrape") as pool:
            # 分批提交，每批前检查取消；取消后不再提交剩余、且果断停止收集在途结果。
            it = iter(targets)
            batch = list(islice(it, workers))
            pending = {}
            while batch and not cancelled:
                for mid in batch:
                    if SCRAPE.cancelled:
                        cancelled = True
                        break
                    t0 = time.monotonic()
                    fut = pool.submit(scrape_one_parallel, store.movie_detail(conn, mid), providers, cfg, overwrite)
                    pending[fut] = (mid, t0)
                    if per_worker_delay:
                        time.sleep(per_worker_delay)
                # 收集本批结果：用 wait(timeout) 周期轮询，保证取消信号在 ~0.5s 内响应，
                # 不被卡在网络阻塞的 worker 长时间挂起（线程无法强制中断，只能等其超时返回）。
                while pending:
                    if SCRAPE.cancelled:
                        cancelled = True
                        break
                    done_set = wait(pending.keys(), timeout=0.5,
                                    return_when=FIRST_COMPLETED).done
                    if not done_set:
                        continue  # 0.5s 内无完成，继续轮询取消
                    for fut in done_set:
                        if fut not in pending:
                            continue
                        mid, t0 = pending.pop(fut)
                        done += 1
                        try:
                            res = fut.result()
                        except Exception as exc:
                            res = {"error": str(exc)[:300]}
                        if SCRAPE.cancelled and not res.get("cancelled"):
                            res = {"cancelled": True}
                        _process(mid, res, t0)
                        if SCRAPE.cancelled:
                            cancelled = True
                            break
                if cancelled:
                    break
                batch = list(islice(it, workers))

            if cancelled:
                # 丢弃未开始/在途的任务，停止线程池（不等待网络阻塞的 worker）
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    pool.shutdown(wait=False)
                SCRAPE.message = f"已取消：完成 {done}/{SCRAPE.total}"
        conn.commit()
        # —— 刮削收尾：为仍无封面的影片自动抽视频帧占位（受 cover.auto_extract 开关控制）——
        if not SCRAPE.cancelled and bool(cfg.get("cover", {}).get("auto_extract", True)):
            SCRAPE.phase = "cover_extract"
            extracted = _extract_remaining_covers(conn, cfg, len(targets))
            if extracted:
                SCRAPE.counters["cover_extract"] = SCRAPE.counters.get("cover_extract", 0) + extracted
            conn.commit()
    finally:
        conn.close()

    return {"ok": True, **SCRAPE.counters, "cancelled": SCRAPE.cancelled}


# 单部影片排队刮削：已有任务在跑时先挂起，当前任务结束后自动补跑。
# 插件连续加入多部影片时，若不排队，第二部之后会被 SCRAPE 的单任务锁静默丢掉。
_SCRAPE_PENDING: List[int] = []
_SCRAPE_PENDING_LOCK = threading.Lock()


def queue_movie_scrape(movie_id: int) -> str:
    """入队单部影片刮削，返回 queued / busy（busy 表示已挂到待补队列）。"""
    mid = int(movie_id or 0)
    if mid <= 0:
        return "skipped"
    if start_scrape_async(ids=[mid], scope="ids"):
        return "queued"
    with _SCRAPE_PENDING_LOCK:
        if mid not in _SCRAPE_PENDING:
            _SCRAPE_PENDING.append(mid)
    return "busy"


def _drain_pending_scrapes() -> None:
    """当前刮削任务结束后补跑排队中的影片（每部只跑一次）。"""
    with _SCRAPE_PENDING_LOCK:
        pending = _SCRAPE_PENDING[:]
        _SCRAPE_PENDING.clear()
    if pending:
        start_scrape_async(ids=pending, scope="ids")


def start_scrape_async(ids: Optional[List[int]] = None, scope: str = "missing",
                       overwrite: Optional[bool] = None, force: bool = False,
                       force_cover: bool = False) -> bool:
    if not SCRAPE.start():
        return False
    task_id = SCRAPE.task_id

    def worker() -> None:
        try:
            res = run_scrape(ids, scope, overwrite, task_id=task_id, force=force,
                             force_cover=force_cover)
            if not res.get("ok"):
                SCRAPE.finish(SCRAPE.message or "抓取未执行")
            else:
                extr = res.get('cover_extract', 0)
                SCRAPE.finish(
                    "抓取已取消" if res.get("cancelled") else
                    f"完成：成功 {res.get('success', 0)}，未命中 {res.get('miss', 0)}，"
                    f"封面 {res.get('cover', 0) + res.get('cover_local', 0)}"
                    + (f"，视频抽帧 {extr}" if extr else "")
                )
        except Exception as exc:
            SCRAPE.error(str(exc))
            SCRAPE.finish(f"抓取失败：{exc}")
        finally:
            _drain_pending_scrapes()

    threading.Thread(target=worker, name="scrape-worker", daemon=True).start()
    return True


def batch_local_covers() -> Dict[str, int]:
    """本地封面嗅探；嗅探不到时自动从视频抽帧兜底。不联网。

    顺带把同目录的 fanart / backdrop / landscape / thumb 登记为背景图（只补空）。
    """
    cfg = load_config()
    from .ext_components import ffmpeg_exe
    ffmpeg = ffmpeg_exe(cfg)
    conn = connect()
    found = 0
    extracted = 0
    fanarts = 0
    ids: List[int] = []
    try:
        ids = [r["id"] for r in query_all(conn, "SELECT id FROM movies WHERE cover = ''")]
        for mid in ids:
            if sniff_local_cover(conn, mid, cfg):
                found += 1
            elif store.extract_cover_from_video(conn, mid, ffmpeg):
                extracted += 1
        fan_ids = [r["id"] for r in query_all(
            conn, "SELECT id FROM movies WHERE fanart = '' OR fanart IS NULL")]
        for mid in fan_ids:
            if sniff_local_fanart(conn, mid, cfg):
                fanarts += 1
        conn.commit()
    finally:
        conn.close()
    return {"checked": len(ids), "found": found,
            "extracted": extracted, "fanarts": fanarts}
