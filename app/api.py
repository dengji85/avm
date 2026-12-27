# -*- coding: utf-8 -*-
"""HTTP 接口层。"""
from __future__ import annotations

import csv
import copy
import io
import logging
import os
import socket
import platform
import string
import subprocess
import threading
import time
import json
import re
import sys
import hashlib
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from fastapi import APIRouter, Body, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import (FileResponse, PlainTextResponse, RedirectResponse, Response,
                               StreamingResponse)

from . import ai as ai_mod
from . import (ai_core, ai_extra, ai_job_scope, ai_jobs, asr, dedupe, dlna,
               emby as emby_mod, images, meta_translate, monthly_report, nfo_writer,
               phash, plugins, providers,
               scanner, scraper, scrape_diag, store, subprobe, subqc, subtext,
               subtitles, translate, vtt)
from .config import (COVER_DIR, DATA_DIR, IN_CONTAINER, avatar_dir, _deep_merge,
                     current_access_token, emby_cfg, load_config, public_base_url,
                     public_config, roots_to_scan, update_config)
from .db import connect, db, query_all, query_one
from .jobs import SCAN, SCRAPE, ACTRESS_FETCH, NFO_EXPORT

router = APIRouter(prefix="/api")
log = logging.getLogger("avm.stream")


# 按领域拆出的子路由（阶段 2）：路径与行为不变，只是文件分开。
from .routers import adcheck as _adcheck_api        # noqa: E402
from .routers import ai_actions as _ai_actions_api  # noqa: E402
from .routers import backup as _backup_api          # noqa: E402
from .routers import blacklist as _blacklist_api    # noqa: E402
from .routers import capacity as _capacity_api      # noqa: E402
from .routers import cold as _cold_api              # noqa: E402
from .routers import data_exchange as _data_exchange_api  # noqa: E402
from .routers import hashcheck as _hashcheck_api    # noqa: E402
from .routers import covers as _covers_api          # noqa: E402
from .routers import ext as _ext_api                # noqa: E402
from .routers import ingest as _ingest_api          # noqa: E402
from .routers import logs as _logs_api              # noqa: E402
from .routers import markers as _markers_api        # noqa: E402
from .routers import metatube as _metatube_api      # noqa: E402
from .routers import meta_translate as _meta_translate_api  # noqa: E402
from .routers import movie_merge as _movie_merge_api  # noqa: E402
from .routers import notify as _notify_api          # noqa: E402
from .routers import organize as _organize_api      # noqa: E402
from .routers import subscriptions as _subscriptions_api  # noqa: E402
from .routers import subtitles as _subtitles_api    # noqa: E402
from .routers import tags as _tags_api              # noqa: E402
from .routers import trash as _trash_api            # noqa: E402

router.include_router(_adcheck_api.router)
router.include_router(_ai_actions_api.router)
router.include_router(_backup_api.router)
router.include_router(_blacklist_api.router)
router.include_router(_capacity_api.router)
router.include_router(_cold_api.router)
router.include_router(_data_exchange_api.router)
router.include_router(_hashcheck_api.router)
router.include_router(_covers_api.router)
router.include_router(_ext_api.router)
router.include_router(_ingest_api.router)
router.include_router(_logs_api.router)
router.include_router(_markers_api.router)
router.include_router(_metatube_api.router)
router.include_router(_meta_translate_api.router)
router.include_router(_movie_merge_api.router)
router.include_router(_notify_api.router)
router.include_router(_organize_api.router)
router.include_router(_subscriptions_api.router)
router.include_router(_subtitles_api.router)
router.include_router(_tags_api.router)
router.include_router(_trash_api.router)

#: 在线字幕来源的展示名（登记时存的是 provider id，打分与配置都按 id 走）
_ONLINE_SUB_LABELS = {
    "thunder": "迅雷", "subtitlecat": "SubtitleCat",
    "opensubtitles": "OpenSubtitles", "assrt": "伪射手 ASSRT",
    "custom": "自定义字幕源",
}

# 当前程序版本（单一真源见 app/__init__.__version__，与发布版本保持一致）。
from . import __version__ as APP_VERSION
# 编译/构建日期，格式 YYYY-MM-DD。由 build.py 在打包时重写为实际构建日期；
# 源码运行（python run.py）默认显示源码最近修改时间对应的日期。
BUILD_DATE = "2026-08-16"


# ------------------------------------------------------------------ 影片列表


@router.get("/movies")
def list_movies(
    q: str = "", actress: str = "", genre: str = "", tag: str = "", studio: str = "",
    series: str = "", prefix: str = "", year: Optional[int] = None, flags: str = "",
    source_state: str = "", site: str = "", has_strm: Optional[int] = None,
    no_strm: Optional[int] = None, min_rating: Optional[float] = None,
    max_rating: Optional[float] = None,
    sort: str = "added_desc", op: str = "AND", page: int = 1, page_size: int = 60,
    tl: str = "",
) -> Dict[str, Any]:
    params = {
        "q": q, "actress": actress, "genre": genre, "tag": tag, "studio": studio,
        "series": series, "prefix": prefix, "year": year, "flags": flags,
        # 来源维度（派生状态 / 站点 / 是否持有 .strm 指针）
        "source_state": source_state, "site": site,
        "has_strm": has_strm, "no_strm": no_strm,
        "min_rating": min_rating, "max_rating": max_rating,
        "sort": sort, "op": op, "page": page, "page_size": page_size,
        # 卡片标题译文的目标语言（空 = 不附译文）
        "tl": tl,
    }
    with db() as conn:
        return store.search_movies(conn, params)


# 注意：必须定义在 /movies/{movie_id} 之前，否则会被 int 路径参数抢先匹配（422）
@router.get("/movies/recommend")
def recommend_movies(limit: int = 30, seed: int = 0, exclude_watched: bool = True,
                     explore: float = 1.0) -> Dict[str, Any]:
    """口味加权推荐（猜你喜欢）：基于观看历史打分后加权随机，附带推荐理由。

    - exclude_watched：默认排除已看过的影片
    - explore：越大越偏向高分（越"准"），越小越随机（越"探索"），默认 1.0
    - seed：固定种子可复现同一批结果；0 表示每次随机
    """
    with db() as conn:
        return store.recommend_movies(conn, limit, seed or None, exclude_watched, explore)


@router.get("/movies/{movie_id}")
def get_movie(movie_id: int) -> Dict[str, Any]:
    with db() as conn:
        movie = store.movie_detail(conn, movie_id)
        if not movie:
            raise HTTPException(404, "影片不存在")
        return movie


@router.put("/movies/{movie_id}")
def edit_movie(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(404, "影片不存在")
        store.update_movie(conn, movie_id, payload)
        return store.movie_detail(conn, movie_id)


def _send_to_trash(path: str) -> bool:
    """把文件移入系统回收站（跨平台）。失败返回 False，由调用方决定回退策略。"""
    try:
        from send2trash import send2trash
        send2trash(path)
        return True
    except Exception:
        return False


@router.delete("/movies/{movie_id}")
def remove_movie(movie_id: int, delete_file: bool = False, trash_file: bool = False) -> Dict[str, Any]:
    """移除影片（三种语义）。

    - delete_file=true：永久删除磁盘文件，不可恢复；
    - trash_file=true ：移入系统回收站，可恢复；回收站不可用时**不删文件**（宁可不删）；
    - 两者都 false    ：仅从库中移除记录，磁盘文件原样保留。
    """
    with db() as conn:
        movie = store.movie_detail(conn, movie_id)
        if not movie:
            raise HTTPException(404, "影片不存在")
        deleted: List[str] = []
        trashed: List[str] = []
        failed: List[str] = []
        if delete_file:
            for f in movie["files"]:
                if str(f.get("kind") or "local") == "online":
                    continue      # 虚拟在线记录没有磁盘文件，不能删
                try:
                    os.remove(f["path"])
                    deleted.append(f["path"])
                    try:
                        from . import trash as trash_mod
                        trash_mod.record_permanent(
                            conn, f["path"], file_id=int(f.get("id") or 0),
                            movie_id=movie_id, size=int(f.get("size") or 0), note="remove_movie")
                    except Exception:  # noqa: BLE001 记录失败不影响删除
                        pass
                except OSError:
                    failed.append(f["path"])
        elif trash_file:
            for f in movie["files"]:
                if str(f.get("kind") or "local") == "online":
                    continue
                if _send_to_trash(f["path"]):
                    trashed.append(f["path"])
                    try:
                        from . import trash as trash_mod
                        trash_mod.record_system_trash(
                            conn, f["path"], file_id=int(f.get("id") or 0),
                            movie_id=movie_id, size=int(f.get("size") or 0), note="remove_movie")
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    failed.append(f["path"])
        # 删库行的同时清掉它独占的软件数据（封面/预览/字幕/证据图/转封装缓存）
        assets = store.delete_movie(conn, movie_id)
        return {"ok": True, "deleted_files": deleted,
                "trashed_files": trashed, "failed_files": failed, "assets": assets}


@router.post("/movies/{movie_id}/toggle")
def toggle_flag(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    field = str(payload.get("field", "favorite"))
    if field not in {"favorite", "watched", "watchlist"}:
        raise HTTPException(400, "字段不支持切换")
    with db() as conn:
        row = query_one(conn, f"SELECT {field} AS v FROM movies WHERE id = ?", (movie_id,))
        if row is None:
            raise HTTPException(404, "影片不存在")
        value = 0 if row["v"] else 1
        conn.execute(f"UPDATE movies SET {field} = ? WHERE id = ?", (value, movie_id))
        return {"ok": True, "field": field, "value": value}


# ------------------------------------------------------------------ 播放/定位


def _open_path(path: str, reveal: bool = False) -> Optional[int]:
    """调用系统关联程序打开文件 / 目录。返回子进程 PID（Windows 经 os.startfile 无法获取，返回 None）。"""
    system = platform.system()
    if reveal:
        if system == "Windows":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        elif system == "Darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", str(Path(path).parent)])
        return None
    if system == "Windows":
        os.startfile(path)  # type: ignore[attr-defined]
        return None
    elif system == "Darwin":
        return subprocess.Popen(["open", path]).pid
    else:
        return subprocess.Popen(["xdg-open", path]).pid


def _open_url(url: str) -> Optional[int]:
    """用系统默认程序打开网络地址（.strm 的「系统播放器」入口）。"""
    system = platform.system()
    if system == "Windows":
        os.startfile(url)  # type: ignore[attr-defined]
        return None
    elif system == "Darwin":
        return subprocess.Popen(["open", url]).pid
    else:
        return subprocess.Popen(["xdg-open", url]).pid


@router.post("/movies/{movie_id}/play")
def play_movie(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    reveal = bool(payload.get("reveal"))
    file_id = payload.get("file_id")
    with db() as conn:
        movie = store.movie_detail(conn, movie_id)
        if not movie or not movie["files"]:
            raise HTTPException(404, "找不到可播放的文件")
        # 优先选仍然存在的文件：移动/改名后旧记录会被标记 missing，
        # 直接取第一条可能拿到已失效的旧路径，表现为「文件已不存在」而无法播放。
        usable = [f for f in movie["files"] if not f.get("missing")] or movie["files"]
        # 有本地实体文件时优先播本地；虚拟在线记录只在没有本地文件时兜底
        local_usable = [f for f in usable if str(f.get("kind") or "local") != "online"]
        usable = local_usable or usable
        target = usable[0]
        if file_id:
            target = next((f for f in usable if f["id"] == int(file_id)), target)
        # 纯在线影片只有虚拟记录，没有磁盘文件；有播放地址就直接放行到下面的 strm 分支
        if not (target.get("strm_url") or "").strip() and not os.path.exists(target["path"]):
            raise HTTPException(404, f"文件已不存在：{target['path']}")

        # .strm：本地只有一个文本文件，用系统播放器打开它没有意义，直接打开网络地址
        strm_url = (target.get("strm_url") or "").strip()
        if strm_url:
            try:
                _open_url(strm_url)
            except Exception as exc:
                raise HTTPException(500, f"打开串流失败：{exc}")
            if not reveal:
                session_id = store.start_session(conn, movie_id, 0.0, "external")
                conn.execute(
                    "UPDATE movies SET play_count = play_count + 1, watched = 1, "
                    "last_played = datetime('now','localtime') WHERE id = ?",
                    (movie_id,),
                )
                return {"ok": True, "path": strm_url, "stream": True, "session_id": session_id}
            return {"ok": True, "path": strm_url, "stream": True}

        try:
            pid = _open_path(target["path"], reveal)
        except Exception as exc:
            raise HTTPException(500, f"调用系统播放器失败：{exc}")
        if not reveal:
            # 建立观看场次，并启动后台监控线程记录「看了多久 / 哪几段」
            session_id = store.start_session(conn, movie_id, 0.0, "external")
            runtime = (movie.get("runtime") or 0) * 60
            from . import monitor
            monitor.start_external_monitor(
                movie_id, target["path"], session_id, runtime_sec=runtime, pid=pid)
            conn.execute(
                "UPDATE movies SET play_count = play_count + 1, watched = 1, "
                "last_played = datetime('now','localtime') WHERE id = ?",
                (movie_id,),
            )
            return {"ok": True, "path": target["path"], "session_id": session_id}
        return {"ok": True, "path": target["path"]}


@router.post("/movies/{movie_id}/played")
def mark_played(movie_id: int) -> Dict[str, Any]:
    with db() as conn:
        movie = store.movie_detail(conn, movie_id)
        if not movie:
            raise HTTPException(404, "找不到影片")
        store.mark_played(conn, movie_id)
    return {"ok": True}


# ------------------------------------------------------------------ 封面




# ------------------------------------------------------------------ 女优头像 / 背景大图






@router.post("/media/cache-avatars")
def cache_avatars() -> Dict[str, Any]:
    """把仍是远程 URL 的女优头像批量下载落盘到自定义 avatar_dir（需在设置开启头像下载）。"""
    cfg = load_config()
    with db() as conn:
        result = scraper.cache_remote_avatars(conn, cfg)
    return {"ok": True, **result}


@router.post("/actresses/cache-avatars")
def fill_actress_avatars_api() -> Dict[str, Any]:
    """（异步）重新刮削已刮削影片补全女优头像，进度见任务中心。

    走 scrape_one(overwrite=False)，仅填补仍为空的女优头像，不覆盖已有本地头像、
    不改动影片标题/封面等其它字段。需联网并建议配置代理。
    """
    return _start_actress_fetch("cache")


@router.get("/plugins")
def list_plugins_api() -> Dict[str, Any]:
    """列出全部女优资料插件及其启用状态。"""
    cfg = load_config()
    enabled_map = (cfg.get("plugins", {}) or {}).get("enabled") or {}
    plugs = []
    for p in plugins.list_plugins():
        plugs.append({
            **p.describe(),
            "enabled": enabled_map.get(p.id, not p.needs_network),
        })
    return {"plugins": plugs}


@router.post("/plugins/{plugin_id}/toggle")
def toggle_plugin(plugin_id: str) -> Dict[str, Any]:
    """切换某个插件的启用状态。"""
    p = plugins.get_plugin(plugin_id)
    if not p:
        raise HTTPException(404, "插件不存在")
    cfg = load_config()
    enabled_map = dict((cfg.get("plugins", {}) or {}).get("enabled") or {})
    cur = enabled_map.get(plugin_id, not p.needs_network)
    enabled_map[plugin_id] = not cur
    update_config({"plugins": {"enabled": enabled_map}})
    return {"ok": True, "plugin_id": plugin_id, "enabled": enabled_map[plugin_id]}


@router.post("/actresses/{actress_id}/plugin-fetch")
def actress_plugin_fetch(actress_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """调用女优资料插件为指定女优补充资料（头像等）。

    payload: { plugin_id: str }。插件需在配置中启用。
    """
    plugin_id = (payload.get("plugin_id") or "").strip()
    p = plugins.get_plugin(plugin_id)
    if not p:
        raise HTTPException(404, "插件不存在")
    cfg = load_config()
    enabled_map = (cfg.get("plugins", {}) or {}).get("enabled") or {}
    if not enabled_map.get(plugin_id, not p.needs_network):
        raise HTTPException(400, f"插件「{p.name}」未启用，请先在设置中开启")
    with db() as conn:
        row = conn.execute("SELECT * FROM actresses WHERE id=?", (actress_id,)).fetchone()
        if not row:
            raise HTTPException(404, "女优不存在")
        actress_name = row["name"]
        try:
            result = p.fetch(actress_name, cfg)
        except Exception as e:
            raise HTTPException(400, f"插件获取失败：{e}")
        updates: Dict[str, str] = {}
        # 头像：有 avatar_url 则落盘为本地文件
        avatar_url = result.get("avatar_url")
        if avatar_url:
            name_on_disk = images.save_avatar(actress_name, avatar_url, cfg)
            if name_on_disk:
                updates["avatar"] = name_on_disk
        for f in ("height", "bust", "waist", "hip", "cup", "birthday"):
            v = result.get(f)
            if v and not row.get(f):
                updates[f] = str(v)
        if updates:
            sets = ", ".join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE actresses SET {sets} WHERE id=?", [*updates.values(), actress_id])
        return {"ok": True, "plugin_id": plugin_id, "applied": updates}


@router.post("/actresses/fill-avatars-gfriends")
def fill_actress_avatars_gfriends_api(limit: int = Query(0)) -> Dict[str, Any]:
    """（异步）从 gfriends 插件批量补全无头像女优，进度见任务中心。

    需已启用 gfriends 插件；limit<=0 表示全部。仅处理 avatar 为空的女优，
    已有头像的跳过。
    """
    return _start_actress_fetch("gfriends", limit)


@router.post("/actresses/fetch-profile")
def fetch_actress_profile_api(limit: int = Query(0)) -> Dict[str, Any]:
    """（异步）用已启用的资料插件批量补全女优文字档案，进度见任务中心。

    仅对缺失字段做补充（已有不覆盖）。limit<=0 表示全部。
    """
    return _start_actress_fetch("profile", limit)


@router.post("/actresses/{actress_id}/fetch-profile")
def fetch_one_actress_profile_api(actress_id: int) -> Dict[str, Any]:
    """（同步）对单个女优立即用启用插件补全档案，返回变更结果。"""
    cfg = load_config()
    profile_plugins = [p for p in plugins.enabled_plugins(cfg)
                       if set(p.capabilities) & {"height", "measurements", "birthday", "avatar"}]
    if not profile_plugins:
        raise HTTPException(400, "未启用任何女优资料插件（如 JavBus 女优资料、gfriends 头像）")
    with db() as conn:
        row = query_one(conn, "SELECT id, name FROM actresses WHERE id=?", (actress_id,))
        if not row:
            raise HTTPException(404, "女优不存在")
        # 单女优是用户手动触发的重试，绕过负缓存，否则点了没反应
        changed = _apply_actress_plugins(conn, row["id"], row["name"], profile_plugins, cfg,
                                         use_cache=False)
    return {"ok": True, "changed": changed, "actress_id": actress_id}


#: 插件 capability -> 它能填的数据库字段
_CAP_FIELDS = {
    "height": ("height",),
    "measurements": ("bust", "waist", "hip", "cup"),
    "cup": ("cup",),
    "birthday": ("birthday",),
    "birthplace": ("birthplace",),
    "hobby": ("hobby",),
    "profile": ("profile",),
}

#: 「查无此人」负缓存：(插件 id, 女优名) -> 时间戳。批量补全时女优数量多、
#: 查不到的往往占多数，而「查不到」恰恰最慢（要把直取与候选全试一遍）。
#: 不缓存的话每点一次按钮都会把同样的失败重跑一遍。
_ACTRESS_MISS_CACHE: Dict[Any, float] = {}
_ACTRESS_MISS_TTL = 6 * 3600  # 6 小时内不再重复试探


def _apply_actress_plugins(conn, actress_id: int, name: str,
                          plugin_list, cfg: Dict[str, Any],
                          use_cache: bool = True) -> bool:
    """用一组资料插件拉取女优档案并合并落库（已有字段不覆盖）。

    返回是否对数据库产生了实际变更。头像若插件返回 avatar_url 且本地无头像则落盘。

    use_cache：是否启用「查无此人」负缓存。批量任务用 True；单个女优手动重试时
    传 False，否则用户点了重试却因缓存被跳过。
    """
    # 当前库中该女优已有字段
    cur = query_one(conn,
                    "SELECT height,bust,waist,hip,cup,birthday,birthplace,hobby,profile,avatar "
                    "FROM actresses WHERE id=?", (actress_id,))
    sets: Dict[str, Any] = {}
    has_local_avatar = bool(cur and cur["avatar"])
    now = time.time()

    for p in plugin_list:
        # 短路：该插件能提供的字段库里都已齐全（头像也有了），就没必要再联网
        caps = set(getattr(p, "capabilities", ()) or ())
        need_avatar = "avatar" in caps and not has_local_avatar
        need_fields = [f for c in caps for f in _CAP_FIELDS.get(c, ())
                       if not ((cur or {}).get(f) or "" if isinstance((cur or {}).get(f), str)
                               else (cur or {}).get(f))]
        if not need_avatar and not need_fields:
            continue
        # 负缓存命中：上次已经确认这个插件查不到此人，直接跳过
        mkey = (getattr(p, "id", "") or type(p).__name__, name)
        if use_cache and now - _ACTRESS_MISS_CACHE.get(mkey, 0) < _ACTRESS_MISS_TTL:
            continue
        try:
            result = p.fetch(name, cfg)
        except Exception:
            _ACTRESS_MISS_CACHE[mkey] = now
            continue
        if not result:
            _ACTRESS_MISS_CACHE[mkey] = now
            continue
        # 抓到了：清掉该键的负缓存，避免后续误判
        _ACTRESS_MISS_CACHE.pop(mkey, None)
        for fld in ("height", "bust", "waist", "hip", "cup", "birthday",
                    "birthplace", "hobby", "profile"):
            val = (result.get(fld) or "").strip() if isinstance(result.get(fld), str) \
                else result.get(fld)
            if val in (None, "", 0):
                continue
            # 已有非空不覆盖；但 profile（简介）允许用更完整的整篇替换旧的首段
            existing = cur.get(fld) if cur else None
            if fld == "profile":
                if existing and len(val) <= len(existing):
                    continue
            elif existing not in (None, ""):
                continue
            sets[fld] = val
        # 头像：仅当本地无头像且插件提供时落盘
        if not has_local_avatar and result.get("avatar_url"):
            disk = images.save_avatar(name, result["avatar_url"], cfg)
            if disk:
                sets["avatar"] = disk
                has_local_avatar = True

    if sets:
        cols = ", ".join(f"{k}=?" for k in sets)
        vals = list(sets.values()) + [actress_id]
        conn.execute(f"UPDATE actresses SET {cols} WHERE id=?", vals)
        return True
    return False


def _start_actress_fetch(mode: str, limit: int = 0) -> Dict[str, Any]:
    """统一入口：校验后用共享线程池异步执行女优资料抓取，状态写入 ACTRESS_FETCH。"""
    if not ACTRESS_FETCH.start():
        raise HTTPException(409, "已有女优资料抓取任务在执行中")
    cfg = load_config()
    from .threadpool import submit_long
    submit_long(_run_actress_fetch, mode, limit, cfg)
    return {"ok": True, "mode": mode}


def _run_actress_fetch(mode: str, limit: int, cfg: Dict[str, Any]) -> None:
    """女优资料抓取后台执行体（共享线程池内运行）。

    统一通过 ACTRESS_FETCH 上报进度/日志；支持取消。日志进入统一任务中心。
    """
    from .plugins.gfriends import _load_file_tree  # 局部导入，避免循环依赖

    job = ACTRESS_FETCH

    def log(msg, level="info"):
        job.log(msg, level)

    try:
        if mode == "cache":
            # 重新刮削已刮削影片，补全女优头像
            providers_list = providers.build_providers(cfg)
            if not providers_list:
                job.error("未启用任何数据源，无法补全女优头像")
                job.finish("未启用数据源")
                return
            with db() as conn:
                before = query_one(
                    conn, "SELECT COUNT(*) c FROM actresses WHERE avatar='' OR avatar IS NULL")["c"]
                movie_ids = [r["id"] for r in query_all(
                    conn, "SELECT id FROM movies WHERE code<>'' AND scraped_at IS NOT NULL")]
                job.update(total=len(movie_ids), phase="fetching")
                log(f"开始补全女优头像：扫描 {len(movie_ids)} 部影片")
                for mid in movie_ids:
                    if job.cancelled:
                        break
                    try:
                        scraper.scrape_one(conn, mid, providers_list, cfg, overwrite=False)
                    except Exception as e:
                        job.fail += 1
                        log(f"影片 {mid} 刮削失败：{e}", "warn")
                    job.tick()
                after = query_one(
                    conn, "SELECT COUNT(*) c FROM actresses WHERE avatar='' OR avatar IS NULL")["c"]
                filled = max(before - after, 0)
                job.ok = filled
                job.finish(f"已补全 {filled} 个女优头像（扫描 {len(movie_ids)} 部影片）")
            return

        if mode == "gfriends":
            p = plugins.get_plugin("gfriends")
            if not p:
                job.error("gfriends 插件不存在")
                job.finish("插件不存在")
                return
            enabled_map = (cfg.get("plugins", {}) or {}).get("enabled") or {}
            if not enabled_map.get("gfriends", not p.needs_network):
                job.error("gfriends 插件未启用，请先在设置中开启")
                job.finish("gfriends 未启用")
                return
            with db() as conn:
                rows = query_all(
                    conn, "SELECT id, name FROM actresses WHERE avatar='' OR avatar IS NULL ORDER BY id")
                if limit and limit > 0:
                    rows = rows[:limit]
                job.update(total=len(rows), phase="fetching")
                log(f"待补全女优数：{len(rows)}；正在探测 gfriends 仓库连通性…")
                # 预先探测 gfriends 仓库连通性：不可达则整体快速失败
                try:
                    _load_file_tree(timeout=8.0)
                except Exception as e:
                    job.error(f"gfriends 仓库不可达：{e}")
                    job.finish("gfriends 仓库不可达")
                    return
                log(f"开始从 gfriends 补全 {len(rows)} 个女优头像")
                filled = failed = skipped = 0
                for r in rows:
                    if job.cancelled:
                        break
                    try:
                        result = p.fetch(r["name"], cfg)
                        url = result.get("avatar_url")
                        if not url:
                            skipped += 1
                            continue
                        name_on_disk = images.save_avatar(r["name"], url, cfg)
                        if name_on_disk:
                            conn.execute("UPDATE actresses SET avatar=? WHERE id=?",
                                         (name_on_disk, r["id"]))
                            filled += 1
                        else:
                            failed += 1
                    except Exception as e:
                        failed += 1
                        log(f"「{r['name']}」获取失败：{e}", "warn")
                    job.tick(r["name"])
                    job.update(ok=filled, fail=failed)
                job.ok = filled
                job.finish(f"gfriends 补全完成：成功 {filled} · 失败 {failed} · 跳过 {skipped}")
            return

        if mode == "profile":
            # 用已启用的「资料类插件」补全女优档案（身高/三围/生日/出生地/爱好/头像等）
            profile_plugins = [p for p in plugins.enabled_plugins(cfg)
                               if set(p.capabilities) & {"height", "measurements", "birthday", "avatar"}]
            if not profile_plugins:
                job.error("未启用任何女优资料插件（如 JavBus 女优资料、gfriends 头像），请先在设置中开启")
                job.finish("无可用资料插件")
                return
            with db() as conn:
                # 只处理确实缺资料的女优。原来不加过滤会全表重跑，
                # 资料已完整的女优也要白白联网一遍（批量任务慢的主因之一）。
                rows = query_all(
                    conn,
                    "SELECT id, name FROM actresses WHERE "
                    "(height IS NULL OR height='') OR (bust IS NULL OR bust='') "
                    "OR (cup IS NULL OR cup='') OR (birthday IS NULL OR birthday='') "
                    "OR (avatar IS NULL OR avatar='') ORDER BY id")
                if limit and limit > 0:
                    rows = rows[:limit]
                job.update(total=len(rows), phase="fetching")
                log(f"开始用 {len(profile_plugins)} 个资料插件补全 {len(rows)} 个女优档案")
                updated = failed = skipped = 0
                for r in rows:
                    if job.cancelled:
                        break
                    try:
                        changed = _apply_actress_plugins(conn, r["id"], r["name"], profile_plugins, cfg)
                        if changed:
                            updated += 1
                        else:
                            skipped += 1
                    except Exception as e:
                        failed += 1
                        log(f"「{r['name']}」资料补全失败：{e}", "warn")
                    job.tick(r["name"])
                    job.update(ok=updated, fail=failed)
                job.ok = updated
                job.finish(f"女优资料补全完成：更新 {updated} · 失败 {failed} · 跳过 {skipped}")
            return

        job.error(f"未知模式：{mode}")
        job.finish("未知模式")
    except Exception as e:
        job.error(str(e))
        job.finish("女优资料抓取异常：" + str(e))


@router.get("/actresses/fetch-status")
def actress_fetch_status() -> Dict[str, Any]:
    """女优资料抓取任务进度（任务中心轮询）。"""
    return ACTRESS_FETCH.snapshot()


@router.post("/actresses/fetch-cancel")
def actress_fetch_cancel() -> Dict[str, Any]:
    """取消正在进行的女优资料抓取任务。"""
    ACTRESS_FETCH.cancel()
    return {"ok": True}





# ------------------------------------------------------------------ 分类/统计


@router.get("/facets")
def get_facets(limit: int = 300) -> Dict[str, Any]:
    with db() as conn:
        return store.facets(conn, limit)


@router.get("/actresses")
def get_actresses(q: str = "", sort: str = "count", limit: int = 500) -> Dict[str, Any]:
    with db() as conn:
        return {"items": store.actress_wall(conn, q, sort, limit)}


@router.get("/actresses/{actress_id}")
def get_actress_detail(actress_id: str, page: int = 1, page_size: int = 24,
                       sort: str = "date") -> Dict[str, Any]:
    with db() as conn:
        d = store.actress_detail(conn, actress_id, page, page_size, sort)
    if not d:
        raise HTTPException(status_code=404, detail="女优不存在")
    return d


@router.put("/actresses/{actress_id}")
def edit_actress(actress_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    allowed = {"alias", "avatar", "birthday", "note", "favorite",
               "height", "bust", "waist", "hip", "cup", "birthplace", "hobby", "profile"}
    fields = {k: str(v) for k, v in payload.items() if k in allowed}
    if not fields:
        raise HTTPException(400, "没有可更新的字段")
    sets = ", ".join(f"{k} = ?" for k in fields)
    with db() as conn:
        conn.execute(f"UPDATE actresses SET {sets} WHERE id = ?", [*fields.values(), actress_id])
        return {"ok": True}


@router.post("/actresses/{actress_id}/rename")
def rename_actress(actress_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """重命名女优（若新名已存在同名记录则自动合并）。"""
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "名字不能为空")
    try:
        with db() as conn:
            return store.rename_actress(conn, actress_id, name)
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.post("/actresses/{target_id}/merge")
def merge_actress(target_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """把 source 女优合并到 target 女优。payload: { source_id }"""
    source_id = int(payload.get("source_id") or 0)
    if not source_id:
        raise HTTPException(400, "缺少 source_id")
    try:
        with db() as conn:
            return store.merge_actresses(conn, source_id, target_id, delete_source=True)
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.post("/actresses/{ident}/favorite")
def toggle_actress_favorite(ident: str) -> Dict[str, Any]:
    """收藏/取消收藏女优（ident 可为 id 或名称）。"""
    with db() as conn:
        a = (query_one(conn, "SELECT * FROM actresses WHERE id = ?", (int(ident),))
             if str(ident).isdigit()
             else query_one(conn, "SELECT * FROM actresses WHERE name = ?", (str(ident),)))
        if not a:
            raise HTTPException(404, "女优不存在")
        new_val = 0 if (a.get("favorite") or 0) else 1
        conn.execute("UPDATE actresses SET favorite = ? WHERE id = ?", (new_val, a["id"]))
        return {"ok": True, "favorite": new_val}


@router.post("/actresses/{ident}/follow")
def toggle_actress_follow(ident: str) -> Dict[str, Any]:
    """关注 / 取消关注女优（ident 可为 id 或名称）。"""
    with db() as conn:
        a = (query_one(conn, "SELECT * FROM actresses WHERE id = ?", (int(ident),))
             if str(ident).isdigit()
             else query_one(conn, "SELECT * FROM actresses WHERE name = ?", (str(ident),)))
        if not a:
            raise HTTPException(404, "女优不存在")
        new_val = store.toggle_follow(conn, a["id"])
    return {"ok": True, "followed": new_val}


@router.get("/stats")
def get_stats() -> Dict[str, Any]:
    with db() as conn:
        data = store.stats(conn)
        data["recent"] = [store._row_to_card(r) for r in data["recent"]]
        data["scan_logs"] = query_all(
            conn, "SELECT * FROM scan_logs ORDER BY id DESC LIMIT 10")
    # 原挂在免令牌 /api/health 上的运行时信息（暴露面收敛后移到需鉴权的这里）
    data["runtime"] = {
        "python": sys.version.split()[0],
        "data_dir": str(DATA_DIR),
        "scan_running": SCAN.running,
        "scrape_running": SCRAPE.running,
    }
    return data


@router.get("/profile")
def get_profile_route() -> Dict[str, Any]:
    with db() as conn:
        return store.taxonomy(conn)


@router.get("/rankings")
def get_rankings(kind: str = "watched", limit: int = 30) -> Dict[str, Any]:
    with db() as conn:
        return {"items": store.rankings(conn, kind, limit)}


@router.get("/watch-history")
def get_watch_history(
    page: int = 1,
    size: int = 50,
    from_: str = Query(None, alias="from"),
    to: str = Query(None, alias="to"),
    method: str = Query(None),
    q: str = Query(None),
) -> Dict[str, Any]:
    with db() as conn:
        return store.watch_history(conn, page, size, from_, to, method, q)


@router.get("/stats-enhanced")
def get_stats_enhanced() -> Dict[str, Any]:
    with db() as conn:
        return store.stats_enhanced(conn)


@router.get("/stats/taste-profile")
def get_taste_profile(year: int = 0) -> Dict[str, Any]:
    """观影口味画像：8 个维度（0~100），用于雷达图。year=0 表示全部时间。"""
    with db() as conn:
        return store.taste_profile(conn, year)


# ------------------------------------------------------------------ 年度回顾


@router.get("/year-in-review")
def get_year_in_review(year: int = None) -> Dict[str, Any]:
    if not year:
        year = datetime.now().year
    try:
        year = int(year)
    except (TypeError, ValueError):
        year = datetime.now().year
    with db() as conn:
        return store.year_in_review(conn, year)


@router.get("/stats/monthly-report")
def stats_monthly_report(month: str = "") -> Dict[str, Any]:
    """统计月报：返回自包含 HTML 文档字符串（封面内嵌、离线可看）。"""
    try:
        monthly_report._bounds(month)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    with db() as conn:
        return monthly_report.build(conn, month)


# ------------------------------------------------------------------ 扫描


@router.post("/scan")
def start_scan(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    incremental = bool(payload.get("incremental", True))
    workers = payload.get("workers") or None
    hash_files = bool(payload.get("hash_files", False))
    auto_cleanup = payload.get("auto_cleanup", None)
    # 没配目录时不要让扫描「静默成功」：新人最常在这里以为软件坏了。
    # 直接给出可照做的下一步（容器里填的是容器内路径）。
    # 用 roots_to_scan 判断，兼容老配置的 library.roots 字段。
    if not roots_to_scan(load_config()):
        raise HTTPException(
            400,
            "还没有添加媒体库目录：请先在「设置 → 媒体库」添加影片所在文件夹"
            "（Docker / NAS 里要填容器内路径，如 /media）。",
        )
    if not SCAN.start():
        raise HTTPException(409, "已有扫描任务在执行中")
    def _run():
        try:
            result = scanner.run_scan(
                progress_cb=SCAN.update,
                incremental=incremental,
                workers=workers,
                hash_files=hash_files,
                auto_cleanup=auto_cleanup,
            )
            SCAN.finish(json.dumps(result, ensure_ascii=False))
        except Exception as e:
            SCAN.error(str(e))
            SCAN.finish("扫描失败：" + str(e))
    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True}


@router.get("/scan/status")
def scan_status() -> Dict[str, Any]:
    snap = SCAN.snapshot()
    # 扫描结果以 JSON 字符串存在 message 里（见 start_scan）。0 结果时把排查线索
    # 提到顶层，供首次向导 / 起步清单直接渲染「下一步」，不让新用户自己猜。
    if snap.get("phase") == "done" and (snap.get("message") or "").startswith("{"):
        try:
            hint = json.loads(snap["message"]).get("hint")
            if hint:
                snap["hint"] = hint
        except (ValueError, TypeError, AttributeError):
            pass
    return snap


@router.post("/scan/cancel")
def scan_cancel() -> Dict[str, Any]:
    SCAN.cancel()
    return {"ok": True}


@router.post("/scan/local-covers")
def rescan_local_covers() -> Dict[str, Any]:
    """重新嗅探所有无封面影片的本地图片，命中则落盘写回 cover。

    用于「补上本地已有的封面」：新增本地封面文件后，无需全量重扫即可补图。
    命名规则见 images.find_local_cover（{视频名}-poster/cover 或同名、poster/cover 等）。
    """
    from . import scanner
    cfg = load_config()
    with db() as conn:
        before = query_one(
            conn, "SELECT COUNT(*) c FROM movies WHERE cover='' OR cover IS NULL")["c"]
        rows = query_all(
            conn,
            "SELECT DISTINCT m.id FROM movies m "
            "WHERE (m.cover IS NULL OR m.cover = '') "
            "AND EXISTS (SELECT 1 FROM movie_files f WHERE f.movie_id = m.id AND f.missing = 0 "
            "AND COALESCE(f.kind,'local') <> 'online')",
        )
        found = 0
        for r in rows:
            try:
                if scraper.sniff_local_cover(conn, r["id"], cfg):
                    found += 1
            except Exception:
                pass
        # 背景图（fanart / backdrop / landscape / thumb）单独补，只填空的
        fan_rows = query_all(
            conn,
            "SELECT DISTINCT m.id FROM movies m "
            "WHERE (m.fanart IS NULL OR m.fanart = '') "
            "AND EXISTS (SELECT 1 FROM movie_files f WHERE f.movie_id = m.id AND f.missing = 0 "
            "AND COALESCE(f.kind,'local') <> 'online')",
        )
        fanarts = 0
        for r in fan_rows:
            try:
                if scraper.sniff_local_fanart(conn, r["id"], cfg):
                    fanarts += 1
            except Exception:
                pass
        after = query_one(
            conn, "SELECT COUNT(*) c FROM movies WHERE cover='' OR cover IS NULL")["c"]
    return {"ok": True, "movies_scanned": len(rows),
            "covers_before_empty": before, "covers_after_empty": after,
            "filled": max(before - after, 0), "fanarts": fanarts}


@router.post("/parse-preview")
def parse_preview(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    names = payload.get("names") or []
    if isinstance(names, str):
        names = [n for n in names.splitlines() if n.strip()]
    return {"items": scanner.preview_parse(list(names)[:200])}


# ------------------------------------------------------------------ 抓取


@router.get("/providers")
def list_providers() -> Dict[str, Any]:
    cfg = load_config()
    active = [p.name for p in providers.build_providers(cfg)]
    return {"available": providers.describe(), "active": active}


@router.post("/scraper/test")
def test_scrape(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """
    快速验证当前（或临时覆盖的）抓取配置能否真实抓到元数据。

    不写入数据库，仅做探测，用于国内网络下确认代理 / CF Cookie 配置有效，
    再决定是否全量抓取。可携带 ``override`` 传入临时代理 / Cookie 即时测试，
    也可携带 ``code`` 指定测试番号（留空则用库里第一个有番号的影片）。
    """
    base_cfg = load_config(refresh=True)
    override = payload.get("override") or {}
    cfg = _deep_merge(base_cfg, override) if override else copy.deepcopy(base_cfg)

    plist = providers.build_providers(cfg)
    if not plist:
        return {"ok": False, "reason": "没有启用任何元数据源", "code": None,
                "results": [], "cover_ok": False, "cover_url": None}

    code = str(payload.get("code") or "").strip()
    movie_for_test: Optional[Dict[str, Any]] = None
    if not code:
        with db() as conn:
            row = query_one(
                conn,
                "SELECT code, title FROM movies WHERE has_code=1 AND code != '' "
                "ORDER BY id LIMIT 1",
            )
            if row:
                code = row["code"]
                movie_for_test = {"code": row["code"], "title": row["title"], "key": row["code"]}
    if not code:
        return {"ok": False, "reason": "库里没有可用番号，请在「测试番号」框填一个真实番号",
                "code": None, "results": [], "cover_ok": False, "cover_url": None}
    if movie_for_test is None:
        movie_for_test = {"code": code, "title": code, "key": code}
        # 本地 NFO 源要按影片文件路径去找同名 .nfo / .json，只有番号是查不到的。
        # 若库里存在该番号，就取真实影片（含 files）来测，否则本地源必然「返回空」。
        try:
            with db() as conn:
                row = query_one(conn, "SELECT id FROM movies WHERE code=? LIMIT 1", (code,))
                if row:
                    det = store.movie_detail(conn, int(row["id"]))
                    if det and det.get("files"):
                        movie_for_test = det
        except Exception:
            pass

    results: List[Dict[str, Any]] = []
    first_cover: Optional[str] = None
    for p in plist:
        # 智能刮削会跳过的源（如 avwiki 只收录素人片）：直接标注「跳过」，
        # 不发请求。否则测普通番号时会因反爬/404 报红，看起来像故障。
        try:
            if not p.can_handle(movie_for_test):
                results.append({
                    "provider": p.name, "ok": False, "skipped": True,
                    "reason": "该番号类型不在本源收录范围（实际刮削会自动跳过，非故障）",
                })
                continue
        except Exception:
            pass
        try:
            meta = p.fetch(movie_for_test)
        except Exception as exc:
            results.append({"provider": p.name, "ok": False, "reason": f"请求异常: {exc}"})
            continue
        if meta:
            fields = {k: v for k, v in meta.items() if k != "source"}
            results.append({"provider": p.name, "ok": True, "fields": fields})
            if not first_cover and meta.get("cover"):
                first_cover = str(meta["cover"])
        else:
            reason = getattr(p, "last_error", "") or "返回空（验证页 / 番号不存在 / 代理不通）"
            results.append({"provider": p.name, "ok": False, "reason": reason})

    cover_ok = False
    if first_cover:
        try:
            data = images.download(first_cover, cfg)
            cover_ok = bool(data)
        except Exception:
            cover_ok = False

    success = any(r.get("ok") for r in results)
    return {
        "ok": success,
        "code": code,
        "cover_ok": cover_ok,
        "cover_url": first_cover,
        "results": results,
    }


@router.post("/scrape")
def start_scrape(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    ids = payload.get("ids")
    scope = str(payload.get("scope", "missing"))
    overwrite = payload.get("overwrite")
    force = bool(payload.get("force", False))
    force_cover = bool(payload.get("force_cover", False))
    if not scraper.start_scrape_async(ids, scope, overwrite, force=force,
                                      force_cover=force_cover):
        raise HTTPException(409, "已有抓取任务在执行中")
    return {"ok": True}


@router.get("/scrape/status")
def scrape_status() -> Dict[str, Any]:
    return SCRAPE.snapshot()


@router.post("/scrape/cancel")
def scrape_cancel() -> Dict[str, Any]:
    SCRAPE.cancel()
    return {"ok": True}


@router.get("/scrape/tasks")
def scrape_tasks(limit: int = 50) -> Dict[str, Any]:
    """列出历史刮削任务汇总（用于日志查询页选择任务）。"""
    with db() as conn:
        rows = query_all(
            conn,
            """
            SELECT task_id,
                   MIN(started_at) AS started_at,
                   COUNT(*)        AS total,
                   SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END)    AS ok,
                   SUM(CASE WHEN status='miss' THEN 1 ELSE 0 END)   AS miss,
                   SUM(CASE WHEN status='error' THEN 1 ELSE 0 END)  AS error,
                   ROUND(AVG(elapsed_ms), 1)                        AS avg_ms
            FROM scrape_logs
            GROUP BY task_id
            ORDER BY MAX(id) DESC
            LIMIT ?
            """,
            (limit,),
        )
        return {"items": rows}


@router.post("/maintenance/check-missing")
def check_missing() -> Dict[str, Any]:
    """快速核对缺失：只检查库里已入库的路径是否还存在（不遍历目录）。

    比全盘扫描快得多，可随手点一次；发现消失的文件即标记缺失并开始宽限期计时。

    安全前提：先探测存储根。位于不可用根（外接盘 / NAS 掉线、盘符变了）下的
    文件会被跳过并计入 skipped_offline，不会因为「盘没插」把整盘影片标成缺失。
    返回值里的 roots 给出每个存储位置的当前状态。
    """
    with db() as conn:
        result = store.check_missing_files(conn)
        conn.commit()
    down = [r for r in (result.get("roots") or []) if not r.get("usable")]
    if down:
        try:
            from . import notify
            notify.event(
                "disk_alert", "片匣：存储位置不可用",
                "以下目录当前不可用，其下影片未参与缺失判定：\n" +
                "\n".join(str(r.get("path") or "") for r in down),
                url="/#/maintenance", key=",".join(sorted(str(r.get("path") or "") for r in down)))
        except Exception:  # noqa: BLE001 通知失败不影响核对结果
            pass
    return {"ok": True, **result}


@router.post("/maintenance/genres/normalize")
def genres_normalize() -> Dict[str, Any]:
    """把已入库的重复类型合并成规范名。

    入库时的归一只管新数据；这个接口修历史数据（例如早先并存下来的 絲襪 / パンスト /
    stockings）。幂等，可以重复点。
    """
    with db() as conn:
        result = store.merge_duplicate_genres(conn)
        conn.commit()
    return {"ok": True, **result}


@router.get("/maintenance/providers-health")
def providers_health(days: int = 30) -> Dict[str, Any]:
    """数据源健康总览：按源聚合最近 N 天的真实刮削结果。

    只列出**当前启用**的源（外加有历史记录但已停用的），每个都带成功率、最后一次
    成功时间与最后一次失败原因，用来回答「刮不到是哪个源的问题」。
    """
    from . import providers

    cfg = load_config()
    active = providers.build_providers(cfg)
    with db() as conn:
        stat = {r["name"]: r for r in store.provider_health(conn, days)}

    items: List[Dict[str, Any]] = []
    for p in active:
        s = stat.pop(p.name, None)
        item = {
            "name": p.name,
            "label": getattr(p, "label", "") or p.name,
            "active": True,
            "total": 0, "ok": 0, "miss": 0, "error": 0, "rate": 0,
            "last_ok_at": "", "last_at": "", "last_status": "", "last_reason": "",
            "avg_ms": 0,
        }
        if s:
            item.update({k: s[k] for k in
                         ("total", "ok", "miss", "error", "rate", "last_ok_at",
                          "last_at", "last_status", "last_reason", "avg_ms")})
        items.append(item)
    # 已停用但历史有记录的源：留在列表里，免得用户以为「这个源从没坏过」
    for name, s in stat.items():
        items.append({**s, "label": name, "active": False})
    return {"ok": True, "days": days, "items": items}


@router.get("/maintenance/missing")
def missing_overview() -> Dict[str, Any]:
    """缺失文件明细（按影片聚合）：每部的缺失次数、缺失起始时间、宽限剩余、
    是否有观看历史，以及各存储位置状态。前端据此逐部/批量处置。"""
    with db() as conn:
        return {"ok": True, **store.missing_overview(conn)}


@router.post("/maintenance/missing/resolve")
def missing_resolve(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """处置缺失影片。四种方式，语义不同，界面要说清：

    * ``archive`` —— 归档：文件记录保持原样，影片从列表/待办隐藏，历史保留，可恢复
    * ``forget``  —— 移除文件记录：确认文件确实不会回来了，删掉缺失记录；影片一并
      转入归档（否则会变成没有文件的空壳，下次扫描还会被清掉），历史同样保留
    * ``drop_local`` —— 只移除本地缺失记录；条目若还有在线来源就保持在线收藏状态，
      不再归档；只有既无本地文件又无在线来源时才归档
    * ``purge``   —— 彻底删除：**先写历史快照**，再删影片与级联数据，不可恢复
    """
    ids = [int(x) for x in (payload.get("ids") or []) if str(x).strip().isdigit()]
    action = str(payload.get("action") or "").strip().lower()
    if not ids:
        raise HTTPException(400, "请先选择要处理的影片")
    if action not in ("archive", "forget", "purge", "drop_local"):
        raise HTTPException(400, "未知的处理方式")

    with db() as conn:
        if action == "archive":
            result = {"archived": store.archive_movies(conn, ids, reason="missing")}
        elif action == "forget":
            ph = ",".join("?" * len(ids))
            # 只删「缺失」的本地记录，同片还存活的分卷与在线虚拟记录不动
            cur = conn.execute(
                "DELETE FROM movie_files WHERE movie_id IN (" + ph + ") "
                "AND COALESCE(missing,0) = 1 AND COALESCE(kind,'local') <> 'online'", ids)
            result = {"removed_files": int(cur.rowcount or 0),
                      "archived": store.archive_movies(conn, ids, reason="file_removed")}
        elif action == "drop_local":
            ph = ",".join("?" * len(ids))
            cur = conn.execute(
                "DELETE FROM movie_files WHERE movie_id IN (" + ph + ") "
                "AND COALESCE(missing,0) = 1 AND COALESCE(kind,'local') <> 'online'", ids)
            # 只剩在线来源的条目保留；本地和在线都没有的才归档，避免空壳
            empties = [int(r["id"]) for r in query_all(
                conn,
                "SELECT m.id FROM movies m WHERE m.id IN (" + ph + ") "
                "AND NOT EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id = m.id "
                "               AND COALESCE(f.kind,'local') <> 'online') "
                "AND NOT EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id)",
                ids)]
            result = {"removed_files": int(cur.rowcount or 0),
                      "archived": store.archive_movies(conn, empties, reason="file_removed")}
        else:
            result = store.purge_movies(conn, ids, reason="file_deleted")
        conn.commit()
    return {"ok": True, "action": action, **result}


@router.get("/archive")
def archive_list(page: int = 1, size: int = 60) -> Dict[str, Any]:
    """已归档影片：记录与观看历史都还在，只是不在正常列表里。"""
    with db() as conn:
        return {"ok": True, **store.list_archived(conn, page, size)}


@router.post("/archive/{movie_id}/restore")
def archive_restore(movie_id: int) -> Dict[str, Any]:
    """取消归档，重新出现在列表里。"""
    with db() as conn:
        n = store.restore_movies(conn, [movie_id])
        conn.commit()
    if not n:
        raise HTTPException(404, "影片不存在或未归档")
    return {"ok": True, "restored": n}


@router.get("/archive/stats")
def archive_stats() -> Dict[str, Any]:
    """已离库影片的汇总（读历史快照）：统计页展示「曾经看过、文件已不在」的部分。"""
    with db() as conn:
        return {"ok": True, **store.archive_stats(conn)}


@router.get("/maintenance/orphans")
def orphans() -> Dict[str, Any]:
    """孤儿数据体检：数据库里指向已删影片的悬空行 + 磁盘上无主的封面 / 背景文件。"""
    with db() as conn:
        return {"ok": True, **store.orphan_media_stats(conn)}


@router.post("/maintenance/orphans/clean")
def clean_orphans(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """清理孤儿数据。targets 可取 db / covers / fanarts，默认只清数据库悬空行。

    磁盘文件的清理会**按当前库内引用重新判定一遍**再删，不依赖前端传来的清单，
    避免界面数据过期时误删。
    """
    targets = [str(t) for t in (payload.get("targets") or ["db"]) if str(t)]
    result: Dict[str, Any] = {}
    with db() as conn:
        if "db" in targets:
            result["db"] = store.clean_dangling(conn)
        media = [t for t in targets
                 if t in ("covers", "fanarts", "previews", "subs", "adcheck", "remux")]
        if media:
            result.update(store.clean_orphan_media(conn, media))
        conn.commit()
    return {"ok": True, **result}


@router.get("/maintenance/storage-roots")
def storage_roots() -> Dict[str, Any]:
    """各存储位置当前是否可用。

    维护页用它解释「为什么这次没判缺失」：盘没挂载时列出离线根 + 上次可用时间，
    让用户先去插盘，而不是对着一堆「文件缺失」乱点清理。
    """
    from . import roots as roots_mod
    from .config import load_config, roots_to_scan

    with db() as conn:
        states = roots_mod.probe_roots(roots_to_scan(load_config()), conn)
        conn.commit()
    return {"ok": True, "roots": roots_mod.states_as_list(states)}


@router.get("/maintenance/summary")
def maintenance_summary() -> Dict[str, Any]:
    """维护中心聚合数据：待办概览 + 最近一次扫描信息。"""
    with db() as conn:
        hc = store.health_check(conn)
        counts = hc.get("counts", {})
        noscrape = query_one(conn,
            "SELECT COUNT(*) AS c FROM movies m "
            "WHERE (m.scraped_at IS NULL OR m.scraped_at='') "
            "AND (EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id=m.id AND f.missing=0 "
            "     AND COALESCE(f.kind,'local') <> 'online') "
            "     OR EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id=m.id))")["c"]
        watchlist = query_one(conn, "SELECT COUNT(*) AS c FROM movies WHERE watchlist=1")["c"]
        total = query_one(conn, "SELECT COUNT(*) AS c FROM movies")["c"]
        last_scan = query_one(conn,
            "SELECT started_at, added, updated, removed FROM scan_logs ORDER BY id DESC LIMIT 1")
        # 存储位置健康：让概览页能解释「为什么缺失数看着吓人」——多半是外接盘没插
        from . import roots as roots_mod
        from .config import roots_to_scan

        _states = roots_mod.probe_roots(roots_to_scan(load_config()))
        roots_down = [s.to_dict() for s in _states.values() if not s.usable]
        return {
            "ok": True,
            "roots_down": roots_down,
            "total": total,
            "noscrape": noscrape,
            "watchlist": watchlist,
            "missing_files": counts.get("missing_files", 0),
            "missing_cover": counts.get("missing_cover", 0),
            "placeholder_cover": counts.get("placeholder_cover", 0),
            "unrecognized": counts.get("unrecognized", 0),
            "duplicates": counts.get("duplicates", 0),
            "split_incomplete": counts.get("split_incomplete", 0),
            "last_scan": dict(last_scan) if last_scan else None,
        }


@router.get("/scrape/logs")
def scrape_logs(task_id: str = "", status: str = "", code: str = "",
                page: int = 1, size: int = 50) -> Dict[str, Any]:
    """逐文件刮削日志查询：可按任务、状态、番号过滤，支持分页。

    - task_id：某次刮削任务 id（来自 /scrape/status 的 task_id 或 /scrape/tasks）
    - status ：ok | miss | error（空=全部）
    - code   ：番号模糊搜索
    """
    page = max(1, int(page))
    size = max(1, min(200, int(size)))
    where = []
    args: List[Any] = []
    if task_id:
        where.append("task_id = ?")
        args.append(task_id)
    if status:
        where.append("status = ?")
        args.append(status)
    if code:
        where.append("code LIKE ?")
        args.append(f"%{code}%")
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    with db() as conn:
        total = query_one(conn, f"SELECT COUNT(*) AS n FROM scrape_logs {sql_where}", args)["n"]
        rows = query_all(
            conn,
            f"""SELECT id, task_id, started_at, file_path, code, provider,
                       status, reason, elapsed_ms, movie_id
                FROM scrape_logs {sql_where}
                ORDER BY id DESC LIMIT ? OFFSET ?""",
            args + [size, (page - 1) * size],
        )
    return {
        "items": rows,
        "total": total,
        "page": page,
        "size": size,
        "pages": (total + size - 1) // size if total else 0,
    }


@router.delete("/scrape/logs")
def scrape_logs_delete(task_id: str = "", status: str = "") -> Dict[str, Any]:
    """清理刮削日志。

    - task_id：仅删除某次任务日志（空=不限）
    - status ：ok | miss | error（空=全部状态）
    两者皆空时清空整张 scrape_logs 表，请在前端二次确认。
    """
    where = []
    args: List[Any] = []
    if task_id:
        where.append("task_id = ?")
        args.append(task_id)
    if status:
        where.append("status = ?")
        args.append(status)
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    with db() as conn:
        deleted = query_one(
            conn, f"SELECT COUNT(*) AS n FROM scrape_logs {sql_where}", args
        )["n"]
        if deleted:
            conn.execute(f"DELETE FROM scrape_logs {sql_where}", args)
            conn.commit()
    return {"deleted": deleted, "task_id": task_id, "status": status}


@router.get("/scrape/skips")
def scrape_skips() -> Dict[str, Any]:
    """列出刮削跳过名单（已知稳定失败的影片），供维护页查看与解除。"""
    with db() as conn:
        rows = query_all(
            conn,
            """SELECT s.id, s.movie_id, s.code, s.reason, s.kind, s.count, s.auto,
                      s.created_at, s.updated_at, m.title, m.cover
               FROM scrape_skip s
               LEFT JOIN movies m ON m.id = s.movie_id
               ORDER BY s.count DESC, s.updated_at DESC""",
        )
    return {"items": rows, "total": len(rows)}


@router.get("/scrape/failures")
def scrape_failures(
    limit: int = 200,
    group: str = "",      # blocked | neterr | miss | parse_err | code_issue | mixed | 空=全部
    only_unskipped: bool = True,  # 默认不显示已被稳定跳过（自动屏蔽）的项
) -> Dict[str, Any]:
    """刮削失败原因面板数据源。

    返回每个失败影片的逐源诊断（kind/原因/推荐操作），并按归类分组计数。
    与 scrape_skip 自愈名单区分：被稳定跳过的项默认排除（它们已不再反复尝试）。
    """
    with db() as conn:
        logs = query_all(conn,
                         "SELECT * FROM scrape_logs WHERE status<>'ok' "
                         "ORDER BY started_at DESC LIMIT ?", (int(limit),))
        skips = set()
        if only_unskipped:
            for r in query_all(conn, "SELECT code FROM scrape_skip"):
                skips.add((r["code"] or "").upper())
    items = []
    for row in logs:
        code = (row.get("code") or "").upper()
        if only_unskipped and code in skips:
            continue
        diag = scrape_diag.diagnose(row.get("detail"))
        if group and diag["summary_kind"] != group:
            if not any(s["kind"] == group for s in diag["sources"]):
                continue
        items.append({
            "code": row.get("code"),
            "file_path": row.get("file_path"),
            "movie_id": row.get("movie_id"),
            "provider": row.get("provider"),
            "reason": row.get("reason"),
            "ts": row.get("started_at"),
            "diagnosis": diag,
        })
    groups = scrape_diag.group_failures([it["diagnosis"] for it in items])
    return {"ok": True, "items": items, "groups": groups, "total": len(items)}


@router.post("/open-file")
def open_file(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """在文件管理器中定位并选中指定路径（用于刮削失败但未入库的影片）。"""
    path = (payload.get("path") or "").strip()
    if not path:
        raise HTTPException(400, "缺少 path 参数")
    if not os.path.exists(path) and not os.path.exists(os.path.dirname(path)):
        raise HTTPException(404, f"文件不存在：{path}")
    try:
        _open_path(path, reveal=True)
    except Exception as exc:
        raise HTTPException(500, f"打开文件夹失败：{exc}")
    return {"ok": True, "path": path}


@router.post("/scrape/retry-neterr")
def retry_neterr_failures(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """一键重试所有「临时网络错误/反爬拦截」的影片（不碰稳定 miss/解析失败）。"""
    with db() as conn:
        codes = set()
        logs = query_all(conn,
                         "SELECT code, detail FROM scrape_logs WHERE status<>'ok' "
                         "ORDER BY started_at DESC LIMIT 500")
        for row in logs:
            diag = scrape_diag.diagnose(row.get("detail"))
            if diag["summary_kind"] in ("neterr", "blocked") or any(
                    s["kind"] in ("neterr", "blocked") for s in diag["sources"]):
                if row.get("code"):
                    codes.add(row["code"])
        if codes:
            placeholders = ",".join("?" for _ in codes)
            conn.execute(
                f"DELETE FROM scrape_skip WHERE UPPER(code) IN ({placeholders}) "
                f"AND kind IN ('net','neterr','blocked')", tuple(c.upper() for c in codes))
        # codes -> movie ids，交给 run_scrape 强制重抓（run_scrape 内部自行连接、按 ids 直接命中）
        ids = [r["id"] for r in query_all(
            conn, f"SELECT id FROM movies WHERE UPPER(code) IN ({placeholders})",
            tuple(c.upper() for c in codes))] if codes else []
        if not ids:
            return {"ok": True, "retried_codes": sorted(codes), "matched": 0}
        scraper.run_scrape(ids=ids, force=True)
        result = query_one(conn, "SELECT COUNT(*) c FROM movies WHERE id IN "
                                 "(SELECT movie_id FROM scrape_logs WHERE status<>'ok')")
    return {"ok": True, "retried_codes": sorted(codes), "matched": result["c"] if result else 0}


@router.post("/scrape/retry-with-provider")
def retry_with_provider(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """带指定数据源重试：仅对已失败影片用指定 provider 重抓（换源）。

    body: { "provider": "av-wiki", "codes": ["ABC-123", ...] 可选 }

    换源重抓为耗时操作（需联网），放到后台线程执行，立即返回「已触发」，
    前端可轮询 /api/scrape/status 查看进度。
    """
    provider_name = str(payload.get("provider", "")).strip()
    codes = payload.get("codes") or []
    if not provider_name:
        raise HTTPException(400, "provider 不能为空")
    cfg = load_config(refresh=True)
    all_plist = providers.build_providers(cfg)
    plist = [p for p in all_plist if p.name == provider_name]
    if not plist:
        raise HTTPException(400, f"未启用数据源：{provider_name}")
    with db() as conn:
        # 目标 code：显式指定则用之，否则取所有刮削失败的影片
        target_codes = [str(c).upper() for c in codes] if codes else \
            [r["code"].upper() for r in query_all(conn,
                "SELECT DISTINCT code FROM scrape_logs WHERE status<>'ok' AND code<>''")]
        if target_codes:
            ph = ",".join("?" for _ in target_codes)
            conn.execute(f"DELETE FROM scrape_skip WHERE UPPER(code) IN ({ph})",
                         tuple(target_codes))
            rows = query_all(conn, f"SELECT id FROM movies WHERE UPPER(code) IN ({ph})",
                             tuple(target_codes))
            ids = [r["id"] for r in rows]
        else:
            ids = []

    def _task(mids: List[int], pl: list, pcfg, pname: str) -> None:
        try:
            c = connect()
            try:
                for mid in mids:
                    try:
                        scraper.scrape_one(c, mid, pl, pcfg, overwrite=True)
                    except Exception as exc:
                        c.execute(
                            "INSERT INTO scrape_logs (task_id, code, provider, status, reason, movie_id) "
                            "VALUES ('retry-provider', '', ?, 'error', ?, ?)",
                            (pname, f"重试失败：{exc}", mid))
                        c.commit()
            finally:
                c.close()
        except Exception as exc:
            SCRAPE.error(f"换源重抓线程异常：{exc}")

    if ids:
        threading.Thread(target=_task, args=(ids, plist, cfg, provider_name), daemon=True).start()
    return {"ok": True, "provider": provider_name, "triggered": len(ids),
            "message": "已在后台用该数据源重抓，可到刮削状态页查看进度"}


@router.delete("/scrape/skips")
def scrape_skips_delete(movie_id: int = 0) -> Dict[str, Any]:
    """解除跳过名单。

    - movie_id>0：仅解除该影片（重新纳入刮削候选）。
    - movie_id=0 ：清空整张 scrape_skip（全部重新尝试），请前端二次确认。
    返回解除条数。
    """
    with db() as conn:
        if movie_id:
            cur = conn.execute("DELETE FROM scrape_skip WHERE movie_id = ?", (movie_id,))
        else:
            cur = conn.execute("DELETE FROM scrape_skip")
        conn.commit()
        removed = cur.rowcount
    return {"removed": removed, "movie_id": movie_id}


@router.post("/reparse-codes")
def reparse_codes(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """存量番号重解析：用最新 parser 重新识别未识别/全部影片的番号。"""
    only_missing = bool(payload.get("only_missing", True))
    with db() as conn:
        result = store.reparse_all_codes(conn, only_missing=only_missing)
    return {"ok": True, **result}


# ------------------------------------------------------------------ AI 增强
@router.get("/ai/status")
def ai_status() -> Dict[str, Any]:
    """返回 AI 是否可用（基于当前配置），并附调用统计与提示词版本。

    model 取「当前实际会用的模型」——池化之后 ai.model 只是遗留字段，不再参与调用，
    直接回它会让前端徽标显示错模型。
    """
    cfg = load_config(refresh=True)
    from . import ai_core
    current = ai_core.AIConfig.from_config(cfg)
    return {
        "enabled": current.enabled,
        "model": current.model,
        "model_name": current.name,
        "kind": current.kind,
        # 能力握手：前端据此判断「后端是不是旧进程」。缺这个字段的老后端会被
        # 明确提示「请重启」，而不是让用户以为「AI 就是查不出」。
        "agent": True,
        "stats": ai_core.stats(),
        "prompts": ai_core.prompt_versions(),
    }


@router.get("/ai/prompts")
def ai_prompt_list() -> Dict[str, Any]:
    """可审查的提示词清单：默认值 / 当前生效值 / 是否被自定义 / 变量说明。"""
    from . import ai_prompts
    return {"items": ai_prompts.list_prompts()}


@router.put("/ai/prompts/{prompt_id}")
def ai_prompt_save(prompt_id: str,
                   payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """保存自定义提示词；传空白等同于恢复默认。"""
    from . import ai_prompts
    try:
        item = ai_prompts.save_prompt(prompt_id, str(payload.get("system") or ""))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e.args[0] if e.args else "未知提示词"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "item": item}


@router.delete("/ai/prompts/{prompt_id}")
def ai_prompt_reset(prompt_id: str) -> Dict[str, Any]:
    """恢复默认提示词。"""
    from . import ai_prompts
    try:
        item = ai_prompts.reset_prompt(prompt_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e.args[0] if e.args else "未知提示词"))
    return {"ok": True, "item": item}


@router.get("/ai/traces")
def ai_trace_list(limit: int = 20, purpose: str = "") -> Dict[str, Any]:
    """最近的 AI 调用轨迹：提示词、原始返回、耗时、是否命中缓存。"""
    from . import ai_core
    return {"items": ai_core.traces(limit=limit, purpose=purpose)}


@router.delete("/ai/traces")
def ai_trace_clear() -> Dict[str, Any]:
    """清空调用记录：轨迹只在内存里，平时也只增不减，用户看着不直观。"""
    from . import ai_core
    return {"ok": True, "cleared": ai_core.clear_traces()}


@router.get("/ai/asr/status")
def ai_asr_status() -> Dict[str, Any]:
    """语音对白提取能力：依赖是否安装、模型是否就位。"""
    return asr.status()


# ------------------------------------------------------------------ 扩展组件














@router.get("/movies/{movie_id}/dialog")
def movie_dialog(movie_id: int, preview: int = 0) -> Dict[str, Any]:
    """对白提取状态与统计；preview>0 时附带前 N 字文本。"""
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(status_code=404, detail="影片不存在")
    return asr.summary(movie_id, preview=max(0, min(20000, int(preview or 0))))


@router.post("/movies/{movie_id}/dialog")
def extract_movie_dialog(movie_id: int,
                         payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """后台提取语音对白（只用于 AI 剧情，不产出外挂字幕）。"""
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(status_code=404, detail="影片不存在")
    video = asr.video_of(movie_id)
    if not video or not os.path.isfile(video):
        raise HTTPException(status_code=400,
                            detail="没有可读取的视频文件（网络串流不支持语音提取）")
    try:
        job = asr.start(movie_id, video,
                        max_seconds=int(payload.get("max_seconds") or 0),
                        size=str(payload.get("model") or ""),
                        language=str(payload.get("language") or ""),
                        start_seconds=int(payload.get("start_seconds") or 0))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **job}


@router.post("/movies/{movie_id}/dialog/cancel")
def cancel_movie_dialog(movie_id: int) -> Dict[str, Any]:
    """中途停止对白提取（保留已提取的内容，不清理结果）。

    整片识别可能跑十几分钟，且占着长任务线程池；只有「删除」能停下会把
    已有结果一起清掉，所以单独给一个取消入口。
    """
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(status_code=404, detail="影片不存在")
    asr.cancel(movie_id)
    return {"ok": True, **asr.summary(movie_id)}


@router.delete("/movies/{movie_id}/dialog")
def delete_movie_dialog(movie_id: int) -> Dict[str, Any]:
    asr.cancel(movie_id)
    asr.clear(movie_id)
    return {"ok": True}


@router.post("/movies/{movie_id}/dialog/export-srt")
def export_movie_dialog_srt(movie_id: int) -> Dict[str, Any]:
    """把对白导出成草稿 SRT 并登记为字幕（播放器字幕菜单可直接选）。

    草稿字幕来自语音识别，可能有错字；可由用户导出后用字幕工具校对，
    也可以在字幕区用现有的 AI 翻译生成中文轨。
    """
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(status_code=404, detail="影片不存在")
    try:
        asr_lang = str((load_config().get("asr") or {}).get("language") or "ja")
        return asr.export_srt(movie_id, lang=asr_lang)
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _ai_plot_for_movie(movie_id: int, preview: bool = False) -> Dict[str, Any]:
    """AI 剧情分析：字幕优先 → 元数据回退。

    preview=True 时只返回结果、不写库，交给详情页先比对再决定是否采用。
    单部同步接口与批量任务共用（批量任务始终写库）。
    """
    cfg = load_config(refresh=True)
    if not ai_mod.is_available(cfg):
        raise ValueError("AI 未启用：请先在 设置 → AI 中配置接口与模型")
    with db() as conn:
        m = store.movie_detail(conn, movie_id)
    if not m:
        raise ValueError("影片不存在")
    # 抽字幕会调用 ffmpeg，放到数据库连接之外，避免长时间占用
    sub = subtext.collect(m.get("files") or [], m.get("subtitles") or [], cfg,
                          prefer_original=bool(((cfg.get("ai") or {}).get("prefer_original_sub", True))))
    # 依次尝试：字幕 → 语音对白 → 元数据。
    # 模型对某些内容会返回空串（内容过滤），这种情况下继续降级，而不是让用户看到
    # 「全部分段摘要都失败了」这种无法操作的错误。
    sources = []
    if sub["text"]:
        sources.append(("subtitle",
                        lambda: ai_mod.summarize_subtitles(sub["text"], m, cfg)))
    dlg = asr.dialog_text(movie_id)
    if dlg:
        sources.append(("dialog", lambda: ai_mod.summarize_dialog(dlg, m, cfg)))
    expected = sources[0][0] if sources else "meta"

    text = ""
    used = ""
    for name, produce in sources:
        text = produce()
        if text:
            used = name
            break
    if not text:
        text = ai_mod.generate_synopsis(m, cfg)
        used = "meta"
    degraded_from = expected if (used == "meta" and expected != "meta") else ""
    text = (text or "").strip()
    if not text:
        raise ValueError("AI 没有返回内容（可能触发内容过滤）：可到「提示词」调整措辞，"
                         "或换一个模型后重试")
    old_plot = (m.get("plot") or "").strip()
    source = {"subtitle": "ai-subtitle", "dialog": "ai-dialog"}.get(used, "ai-meta")
    if not preview:
        with db() as conn:
            store.update_movie(conn, movie_id, {"plot": text})
            conn.execute(
                "UPDATE movies SET plot_source = ?, ai_plot_at = datetime('now','localtime') "
                "WHERE id = ?",
                (source, movie_id),
            )
            conn.commit()
    return {"ok": True, "plot": text, "old_plot": old_plot, "source": used,
            "degraded_from": degraded_from,
            "chars": sub["chars"], "track": sub["track"], "written": not preview}


@router.post("/ai/plot/apply/{movie_id}")
def ai_apply_plot(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """采用 AI 预览结果：写入 plot 并标记来源，避免前端走人工编辑把来源改成 manual。"""
    plot = str(payload.get("plot") or "").strip()
    if not plot:
        raise HTTPException(status_code=400, detail="简介内容为空")
    if len(plot) > 8000:
        raise HTTPException(status_code=400, detail="简介过长（上限 8000 字）")
    source = "ai-subtitle" if str(payload.get("source") or "") == "subtitle" else "ai-meta"
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(status_code=404, detail="影片不存在")
        conn.execute("UPDATE movies SET plot = ?, plot_source = ?, "
                     "ai_plot_at = datetime('now','localtime') WHERE id = ?",
                     (plot, source, movie_id))
        conn.commit()
    return {"ok": True, "plot": plot, "plot_source": source}


@router.post("/ai/generate-synopsis/{movie_id}")
def ai_generate_synopsis(movie_id: int,
                         payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """生成剧情简介。默认写回 movies.plot；preview=true 时只预览不落库。"""
    try:
        return _ai_plot_for_movie(movie_id, preview=bool(payload.get("preview")))
    except ValueError as e:
        raise HTTPException(status_code=400 if "未启用" in str(e) or "不存在" in str(e) else 502,
                            detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


# ------------------------------------------------------------------ AI 批量任务
def _ai_translate_handler(movie_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config(refresh=True)
    if not ai_mod.is_available(cfg):
        raise ValueError("AI 未启用：请先在 AI 中心配置模型并启用")
    target = str(payload.get("target") or "zh-Hans")
    bilingual = bool(payload.get("bilingual"))
    r = translate.translate_movie(movie_id, cfg, target, bilingual)
    return {"path": r["path"], "chars": r["chars"], "cues": r["cues"],
            "model": ai_core.AIConfig.from_config(cfg).model}


def _ai_plot_handler(movie_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    r = _ai_plot_for_movie(movie_id)
    return {"chars": r["chars"],
            "model": ai_core.AIConfig.from_config(load_config(refresh=True)).model}


def _ai_tags_handler(movie_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    """批量 AI 标签：只写 tags_ai 待定区，不直接进正式标签库。"""
    cfg = load_config(refresh=True)
    if not ai_mod.is_available(cfg):
        raise ValueError("AI 未启用：请先在 AI 中心配置模型并启用")
    with db() as conn:
        movie = store.movie_detail(conn, movie_id)
        if not movie:
            raise ValueError("影片不存在")
        pending = movie.get("tags_ai") or []
        if pending and str(payload.get("mode") or "skip") != "replace":
            return {"skipped": True, "count": len(pending),
                    "model": ai_core.AIConfig.from_config(cfg).model}
        names = ai_mod.suggest_tags(movie, cfg)
        store.update_movie(conn, movie_id, {"tags_ai": names})
        stored = store.movie_detail(conn, movie_id) or {}
        conn.commit()
    return {"tags": len(stored.get("tags_ai") or []),
            "model": ai_core.AIConfig.from_config(cfg).model}


def _ai_meta_handler(movie_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    """批量元数据翻译：译标题 / 简介并写缓存（不改原文）。"""
    target = str(payload.get("target") or "zh-Hans")
    r = meta_translate.translate_movie(movie_id, target,
                                       force=bool(payload.get("force")))
    fields = r.get("fields") or {}
    errored = [k for k, v in fields.items() if str(v.get("error") or "")]
    if not r.get("translated") and not any(v.get("skipped") for v in fields.values()) \
            and errored:
        raise RuntimeError("；".join(str(fields[k]["error"]) for k in errored))
    return {"chars": int(r.get("chars") or 0),
            "fields": r.get("translated") or 0,
            "model": str(r.get("model") or
                         ai_core.AIConfig.from_config(load_config(refresh=True)).model)}


ai_jobs.register_handler("translate", _ai_translate_handler)
ai_jobs.register_handler("plot", _ai_plot_handler)
ai_jobs.register_handler("tags", _ai_tags_handler)
ai_jobs.register_handler("meta", _ai_meta_handler)

# 每种任务支持的范围预设：前端据此渲染下拉，后端只做白名单校验
_AI_SCOPES: Dict[str, List[str]] = ai_job_scope.SCOPES

# 翻译目标语言（与 translate.TARGETS 同源，前端下拉直接用它）
_AI_TARGETS = list(translate.TARGETS)


def _ai_scope_ids(kind: str, payload: Dict[str, Any]) -> List[int]:
    """兼容旧调用：范围解析统一走 ``ai_job_scope``。"""
    return ai_job_scope.scope_ids(kind, payload)


@router.post("/ai/jobs/preview")
def ai_jobs_preview(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """只估算命中数量与样例，不提交任务（用于新建任务面板的「预估」）。"""
    kind = str(payload.get("kind") or "").strip()
    if kind not in ai_jobs.handlers():
        raise HTTPException(status_code=400, detail="未知任务类型：%s" % kind)
    try:
        ids = _ai_scope_ids(kind, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    sample: List[Dict[str, Any]] = []
    if ids:
        ph = ",".join("?" for _ in ids[:10])
        with db() as conn:
            sample = query_all(
                conn,
                "SELECT id, code, title, plot, embed_sub FROM movies WHERE id IN (%s) "
                "ORDER BY id DESC" % ph, tuple(ids[:10]))
    # 粗估：翻译按每部约 8k 字、简介按每次约 6k 字（真实值取决于字幕长度）
    per = {"translate": 8000, "plot": 6000, "tags": 1500, "meta": 1200}.get(kind, 6000)
    return {"ok": True, "kind": kind, "count": len(ids),
            "sample": sample, "estimate_chars": len(ids) * per, "ids": ids}


@router.get("/ai/jobs")
def ai_jobs_list(limit: int = 20, offset: int = 0) -> Dict[str, Any]:
    """批次列表（当前 + 历史）+ 全局配置回显。"""
    active = ai_jobs.active_batch()
    out = ai_jobs.status()
    out.update({
        "batches": ai_jobs.batches(limit=limit, offset=offset),
        "active": active,
        "targets": _AI_TARGETS,
        "scopes": _AI_SCOPES,
    })
    return out


@router.get("/ai/jobs/{batch_id}")
def ai_jobs_detail(batch_id: str, status: str = "", page: int = 1,
                   size: int = 50) -> Dict[str, Any]:
    try:
        return ai_jobs.batch_detail(batch_id, status=status, page=page, size=size)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/ai/jobs")
def ai_jobs_create(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    kind = str(payload.get("kind") or "").strip()
    if kind not in ai_jobs.handlers():
        raise HTTPException(status_code=400,
                            detail="未知任务类型：%s（可用：%s）"
                                   % (kind, "/".join(ai_jobs.handlers())))
    try:
        ids = _ai_scope_ids(kind, payload)
        if not ids:
            return {"ok": True, "batch_id": "", "count": 0,
                    "message": "按当前条件没有命中任何影片"}
        items = [{"movie_id": i} for i in ids]
        batch_id, job_ids = ai_jobs.submit(
            kind, items,
            payload={"target": str(payload.get("target") or "zh-Hans"),
                     "bilingual": bool(payload.get("bilingual")),
                     "force": bool(payload.get("force"))},
            meta={"scope": str(payload.get("scope") or ""),
                  "filters": payload.get("filters") or {},
                  "limit": len(ids),
                  "concurrency": payload.get("concurrency"),
                  "budget": payload.get("budget")})
        return {"ok": True, "batch_id": batch_id, "count": len(job_ids)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/ai/jobs/{batch_id}/cancel")
def ai_jobs_cancel(batch_id: str) -> Dict[str, Any]:
    try:
        return ai_jobs.cancel_batch(batch_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/ai/jobs/{batch_id}/retry")
def ai_jobs_retry(batch_id: str, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return ai_jobs.retry_batch(batch_id, overrides=payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/ai/jobs/{batch_id}")
def ai_jobs_delete(batch_id: str) -> Dict[str, Any]:
    return ai_jobs.delete_batch(batch_id)


@router.post("/ai/jobs/cancel")
def ai_jobs_cancel_active() -> Dict[str, Any]:
    """兼容旧接口：取消当前正在跑的批次。"""
    active = ai_jobs.active_batch()
    if not active:
        return {"ok": True, "cancelled": 0}
    try:
        return ai_jobs.cancel_batch(active["id"])
    except ValueError:
        return {"ok": True, "cancelled": 0}


# ------------------------------------------------------------------ AI 字幕翻译
@router.post("/ai/translate/{movie_id}")
def ai_translate_subtitle(movie_id: int, target: str = "zh-Hans",
                          bilingual: bool = False,
                          sub_id: Optional[int] = None) -> Dict[str, Any]:
    """单部片字幕翻译：**后台任务**（长片要几分钟，同步请求会被浏览器/反代判超时）。

    立即返回任务状态，前端轮询 ``GET /ai/translate/{id}`` 看进度；
    产物仍落 data/subs/{id}/ 并登记到字幕列表。
    ``sub_id`` 可选：指定翻译某条已登记字幕（在线采纳后「翻译这一条」），
    不传则按「原文优先」自动取材，绝不选中 AI 自己生成的译文。
    """
    cfg = load_config(refresh=True)
    if not ai_mod.is_available(cfg):
        raise HTTPException(status_code=400, detail="AI 未启用：请先在 设置 → AI 中配置接口与模型")
    with db() as conn:
        if not query_one(conn, "SELECT 1 FROM movies WHERE id = ?", (movie_id,)):
            raise HTTPException(status_code=404, detail="影片不存在")
        if sub_id:
            row = query_one(conn, "SELECT 1 FROM movie_subtitles WHERE id=? AND movie_id=?",
                            (sub_id, movie_id))
            if not row:
                raise HTTPException(status_code=404, detail="指定的字幕不存在")
    from . import translate_job
    return translate_job.start(movie_id, cfg, target, bool(bilingual), sub_id)


@router.get("/ai/translate/{movie_id}")
def ai_translate_status(movie_id: int) -> Dict[str, Any]:
    """单部翻译任务进度（前端 1 秒轮询一次）。"""
    from . import translate_job
    return translate_job.state(movie_id)


@router.post("/ai/translate/{movie_id}/cancel")
def ai_translate_cancel(movie_id: int) -> Dict[str, Any]:
    """取消单部翻译：在下一批结束时中断，已译好的批次结果不落盘。"""
    from . import translate_job
    return translate_job.cancel(movie_id)


@router.post("/ai/ask/{movie_id}")
def ai_ask_plot(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """基于字幕回答剧情问题，返回答案与字幕时间戳依据。"""
    question = str(payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="请输入问题")
    cfg = load_config(refresh=True)
    if not ai_mod.is_available(cfg):
        raise HTTPException(status_code=400, detail="AI 未启用：请先在 设置 → AI 中配置接口与模型")
    with db() as conn:
        mv = store.movie_detail(conn, movie_id)
    if not mv:
        raise HTTPException(status_code=404, detail="影片不存在")
    # 抽字幕与调用模型都可能几十秒，放在数据库连接之外，避免长时间占用 SQLite 连接
    cue_info = subtext.collect_cues(mv.get("files") or [], mv.get("subtitles") or [], cfg,
                                    prefer_original=bool(((cfg.get("ai") or {}).get("prefer_original_sub", True))))
    if not cue_info["cues"]:
        raise HTTPException(status_code=400, detail="这部影片没有可用字幕，无法问答")
    try:
        ans = ai_extra.answer_about_plot(question, cue_info["cues"], mv, cfg=cfg,
                                     orig_cues=cue_info.get("orig_cues") or [])
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    if ans.get("reason") == "no-match":
        raise HTTPException(status_code=404, detail="字幕里没有找到与问题相关的内容")
    with db() as conn:
        conn.execute(
            "INSERT INTO ai_qa(movie_id, question, answer, refs, source) VALUES(?,?,?,?,?)",
            (movie_id, question, ans.get("answer") or "",
             json.dumps(ans.get("refs") or [], ensure_ascii=False),
             cue_info.get("source") or ""))
        conn.commit()
    return {"ok": True, **ans, "track": cue_info.get("track"),
            "cue_count": cue_info.get("count")}


@router.get("/ai/ask/{movie_id}")
def ai_ask_history(movie_id: int, limit: int = 10) -> Dict[str, Any]:
    with db() as conn:
        rows = query_all(
            conn,
            "SELECT id, question, answer, refs, source, created_at FROM ai_qa "
            "WHERE movie_id = ? ORDER BY id DESC LIMIT ?",
            (movie_id, max(1, min(50, limit))))
    for r in rows:
        try:
            r["refs"] = json.loads(r.get("refs") or "[]")
        except ValueError:
            r["refs"] = []
    return {"items": rows}


@router.get("/ai/similar/{movie_id}")
def ai_similar(movie_id: int, limit: int = 5) -> Dict[str, Any]:
    with db() as conn:
        mv = store.movie_detail(conn, movie_id)
        if not mv:
            raise HTTPException(status_code=404, detail="影片不存在")
        items = ai_extra.similar_movies(
            mv, store.similar_candidates(conn, movie_id),
            max(1, min(20, limit)))
    return {"items": items}


@router.get("/ai/glossary")
def ai_glossary_list() -> Dict[str, Any]:
    items = translate.list_glossary()
    return {
        "items": items,
        "targets": list(translate.TARGETS),
        # 供前端提示「通用 N 条 / 指定语言 M 条」
        "counts": {
            "total": len(items),
            "shared": sum(1 for i in items if not i.get("lang") or i.get("lang") == "any"),
        },
    }


@router.put("/ai/glossary")
def ai_glossary_save(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    items = payload.get("items") or []
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="items 应为数组")
    res = translate.replace_glossary(items)
    return {"ok": True, **res}


# 假名（平假名 / 片假名 / 半角片假名）：只有这类名字才需要「保持原名」兜底，
# 纯汉字名模型一般不会乱改，硬加条目反而会挤占术语表额度。
_KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9f]")


@router.get("/ai/glossary/suggest")
def ai_glossary_suggest(limit: int = 200) -> Dict[str, Any]:
    """从库里的女优 / 系列生成术语候选（不落库，前端确认后写进编辑框）。

    三类候选，都是「库里有依据」的，不做机器翻译猜测：
      * alias  → name ：化名 / 别名映射到正式名（最有用）
      * 假名name → 同名：防止音译在不同批次里写成不同结果
      * 系列名（≥2 部）→ 同名：同一系列在不同影片里不被译成不同中文
    """
    limit = max(10, min(500, int(limit or 200)))
    with db() as conn:
        alias_rows = query_all(
            conn,
            "SELECT a.name AS name, a.alias AS alias, COUNT(ma.movie_id) AS n "
            "FROM actresses a JOIN movie_actress ma ON ma.actress_id = a.id "
            "WHERE TRIM(COALESCE(a.alias, '')) <> '' AND TRIM(a.alias) <> TRIM(a.name) "
            "GROUP BY a.id ORDER BY n DESC LIMIT ?", (limit,))
        kana_rows = query_all(
            conn,
            "SELECT a.name AS name, COUNT(ma.movie_id) AS n "
            "FROM actresses a JOIN movie_actress ma ON ma.actress_id = a.id "
            "GROUP BY a.id ORDER BY n DESC", ())
        series_rows = query_all(
            conn,
            "SELECT s.name AS name, COUNT(m.id) AS n FROM series s "
            "JOIN movies m ON m.series_id = s.id "
            "GROUP BY s.id HAVING n >= 2 ORDER BY n DESC LIMIT ?", (limit,))
        existing = {str(r["term"]).strip()
                    for r in query_all(conn, "SELECT term FROM ai_glossary")}

    items: List[Dict[str, Any]] = []
    seen = set()

    def add(term: Any, translation: Any, source: str) -> None:
        t = str(term or "").strip()
        tr = str(translation or "").strip()
        if not t or not tr or t in seen or t in existing:
            return
        seen.add(t)
        items.append({"term": t, "translation": tr, "source": source})

    for r in alias_rows:
        add(r["alias"], r["name"], "alias")
    for r in kana_rows:
        if len(items) >= limit:
            break
        if _KANA_RE.search(str(r["name"] or "")):
            add(r["name"], r["name"], "kana")
    for r in series_rows:
        if len(items) >= limit:
            break
        add(r["name"], r["name"], "series")

    items = items[:limit]
    counts = {"alias": 0, "kana": 0, "series": 0}
    for it in items:
        counts[it["source"]] = counts.get(it["source"], 0) + 1
    return {"ok": True, "items": items, "counts": {**counts, "total": len(items)}}


@router.get("/movies/{movie_id}/subtitles/{sub_id}/file")
def download_subtitle_file(movie_id: int, sub_id: int) -> FileResponse:
    """下载字幕文件：外挂字幕与本机路径可直下；AI 译文只允许取服务端 data/subs 下的产物。"""
    with db() as conn:
        row = conn.execute(
            "SELECT id, file_path, source FROM movie_subtitles WHERE id=? AND movie_id=?",
            (int(sub_id), int(movie_id))).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="字幕不存在")
    path = row["file_path"]
    norm = path.replace("\\", "/")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="字幕文件已不存在")
    # 防止用「字幕路径」当任意文件读取：AI 译文与在线下载产物都必须落在 data/subs 下
    src = row["source"] or ""
    if (src == "ai-translate" or src.startswith("external:")) \
            and "/data/subs/" not in norm and "/subs/" not in norm:
        raise HTTPException(status_code=403, detail="非法的字幕路径")
    return FileResponse(path, media_type="text/plain; charset=utf-8",
                        filename=os.path.basename(path))


# ------------------------------------------------------------------ DLNA 投屏
def _cast_base(request: Request) -> str:
    """电视能访问到的地址：优先配置/环境变量，其次本次请求的 Host。"""
    base = public_base_url()
    if not base:
        base = str(request.base_url).rstrip("/")
    return base


@router.get("/dlna/devices")
def dlna_devices(timeout: float = 2.0) -> Dict[str, Any]:
    """扫描局域网 DLNA 渲染器（组播）。容器内看不到组播时返回已缓存的设备。"""
    try:
        found = dlna.discover(max(0.5, min(5.0, timeout)))
    except Exception as e:
        found = []
        dlna.log.warning("DLNA 发现失败：%s", e)
    cached = dlna.list_cached()
    merged = {d["usn"]: d for d in cached}
    for d in found:
        merged[d["usn"]] = d
    return {"items": list(merged.values()), "multicast": bool(found)}


@router.post("/dlna/devices")
def dlna_add_device(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """按 IP 单播探测设备（容器 / 跨网段时组播不可用）。"""
    ip = str(payload.get("ip") or "").strip()
    port = int(payload.get("port") or 1900)
    if not ip:
        raise HTTPException(status_code=400, detail="请填写设备 IP")
    try:
        info = dlna.probe_ip(ip, port)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail="探测失败：%s" % e)
    return info


@router.post("/dlna/cast")
def dlna_cast(payload: Dict[str, Any] = Body(default={}), request: Request = None) -> Dict[str, Any]:
    """把某部影片推送到 DLNA 渲染器播放。"""
    movie_id = int(payload.get("movie_id") or 0)
    usn = str(payload.get("usn") or "").strip()
    if not movie_id or not usn:
        raise HTTPException(status_code=400, detail="缺少 movie_id / usn")
    with db() as conn:
        mv = store.movie_detail(conn, movie_id)
        if not mv:
            raise HTTPException(status_code=404, detail="影片不存在")
        title = mv.get("title") or mv.get("code") or ""
    link = dlna.make_token(movie_id, _cast_base(request))
    try:
        result = dlna.cast(usn, link["media_url"], title)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail="投屏失败：%s" % e)
    result.update({"media_url": link["media_url"], "movie_id": movie_id})
    return result


@router.post("/dlna/stop")
def dlna_stop(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    usn = str(payload.get("usn") or "").strip()
    if not usn:
        raise HTTPException(status_code=400, detail="缺少 usn")
    try:
        return dlna.stop(usn)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail="停止失败：%s" % e)


def _serve_local_range(path: str, media: str, request: Request) -> Response:
    """本地文件 + Range：电视拖动进度条依赖 206，浏览器也能边下边播。"""
    size = os.path.getsize(path)
    rng = request.headers.get("range") or ""
    m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
    if m:
        start_s, end_s = m.group(1), m.group(2)
        start = int(start_s) if start_s else 0
        end = int(end_s) if end_s else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            return Response(status_code=416, headers={"Content-Range": "bytes */%d" % size})
        length = end - start + 1

        def chunks():
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    buf = f.read(min(64 * 1024, left))
                    if not buf:
                        break
                    left -= len(buf)
                    yield buf

        return StreamingResponse(chunks(), status_code=206, media_type=media, headers={
            "Content-Range": "bytes %d-%d/%d" % (start, end, size),
            "Content-Length": str(length),
            "Accept-Ranges": "bytes",
        })
    return FileResponse(path, media_type=media, headers={"Accept-Ranges": "bytes"})


@router.get("/cast/media/{token}")
def cast_media(token: str, request: Request):
    """DLNA 投屏的媒体出口：短时令牌 → 影片，支持 Range。"""
    movie_id = dlna.token_movie(token)
    if not movie_id:
        raise HTTPException(status_code=403, detail="投屏链接已失效，请在详情页重新投屏")
    with db() as conn:
        src = store.movie_play_source(conn, movie_id)
    if not src:
        raise HTTPException(status_code=404, detail="影片不存在或未入库")

    if src["strm_url"]:
        return _proxy_upstream(src["strm_url"], request, movie_id)

    path = src["path"]
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="视频文件不存在")
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    media = {"mp4": "video/mp4", "webm": "video/webm", "mkv": "video/x-matroska",
             "mov": "video/quicktime", "m4v": "video/mp4", "ts": "video/mp2t",
             "avi": "video/x-msvideo", "flv": "video/x-flv"}.get(ext, "application/octet-stream")
    return _serve_local_range(path, media, request)


# ------------------------------------------------------------------ 播放器字幕轨
def _vtt_cache_dir(movie_id: int) -> str:
    d = os.path.join(str(DATA_DIR), "subs", str(movie_id), "vtt")
    os.makedirs(d, exist_ok=True)
    return d


def _serve_vtt(cache_path: str, build) -> FileResponse:
    """按需生成 VTT 并返回；空结果说明这条轨没有可用文本。"""
    if not (os.path.isfile(cache_path) and os.path.getsize(cache_path) > 0):
        text = build()
        if not text:
            raise HTTPException(status_code=404, detail="字幕转换结果为空")
        # 并发请求各写各的临时文件再原子替换，避免共用 xxx.tmp 时互相截断
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(cache_path), suffix=".vtt.tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, cache_path)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    return FileResponse(cache_path, media_type="text/vtt; charset=utf-8",
                        headers={"Cache-Control": "max-age=3600"})


@router.post("/movies/{movie_id}/subtitles/scan")
def scan_movie_sidecars(movie_id: int) -> Dict[str, Any]:
    """扫描该片同目录的外挂字幕并登记（幂等）。

    典型场景：用 VSE / Subtitle Edit 把硬字幕 OCR 成 SRT，放到视频旁边，
    点一下这里就能被播放器与 AI 剧情/问答用上，不用再手动上传对齐。
    """
    with db() as conn:
        mv = store.movie_detail(conn, movie_id)
        if not mv:
            raise HTTPException(status_code=404, detail="影片不存在")
        paths = [f["path"] for f in (mv.get("files") or [])
                 if not f.get("missing") and not (f.get("strm_url") or "")]
        added = subtitles.register_sidecars(conn, movie_id, paths, mv.get("code") or "")
    return {"ok": True, "added": added,
            "total": len((mv.get("subtitles") or [])) + added}


@router.get("/movies/{movie_id}/subtitle-tracks")
def movie_subtitle_tracks(movie_id: int) -> Dict[str, Any]:
    """播放器可用的字幕轨：内嵌文本轨 + 已登记字幕（均转 VTT）。"""
    with db() as conn:
        mv = store.movie_detail(conn, movie_id)
        if not mv:
            raise HTTPException(status_code=404, detail="影片不存在")
        tracks: List[Dict[str, Any]] = []
        # 内嵌轨先按「中文优先、完整优先」排序，再按语言去重：
        # 同一部片子常带多条同语种轨（正片 + forced + 章节），全塞进菜单只会让人选错。
        emb: List[Dict[str, Any]] = []
        for f in mv.get("files") or []:
            if not f.get("sub_tracks"):
                continue
            try:
                info = json.loads(f["sub_tracks"] or "{}")
            except ValueError:
                continue
            for t in (info.get("tracks") or []):
                if t.get("kind") != "text":
                    continue
                si = int(t.get("si") or 0)
                lang = t.get("lang") or ""
                title = (t.get("title") or "").strip()
                emb.append({
                    "prio": subtext._track_priority(t),
                    "key": (lang or "").lower().strip() or ("si:%s:%d" % (f["id"], si)),
                    "track": {
                        "kind": "embedded",
                        "id": "%d:%d" % (f["id"], si),
                        "label": "内嵌 · %s" % (title or lang or ("轨道 %d" % (si + 1))),
                        "lang": lang,
                        "source": "embedded",
                        "url": "/api/movies/%d/subtitle-tracks/emb/%d/%d.vtt" % (movie_id, f["id"], si),
                    },
                })
        emb.sort(key=lambda x: x["prio"])
        seen_emb: set = set()
        for e in emb:
            if e["key"] in seen_emb:
                continue
            seen_emb.add(e["key"])
            tracks.append(e["track"])

        # 文件字幕（外挂 / AI 译文 / 语音识别 / 在线下载）：同语言同来源只留
        # 质检分最高的那条。语言统一归一到标准码后再比较，避免「简体中文」与
        # zh-Hans 被当成两种语言、或把不同内容的字幕折叠掉。
        seen_file: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for s in mv.get("subtitles") or []:
            name = os.path.splitext(s.get("filename") or "")[0]
            code = subqc.normalize_lang(s.get("lang"))
            key_lang = code if code != "und" else (name.lower() or str(s.get("id")))
            # 0 字节 / 已丢失的字幕文件不进播放器菜单（登记记录仍保留，可在详情页删除）
            try:
                if os.path.getsize(s.get("path") or "") <= 0:
                    continue
            except OSError:
                continue
            key = (key_lang, s.get("source") or "")
            prev = seen_file.get(key)
            if prev and int(prev.get("score") or 0) >= int(s.get("score") or 0):
                continue
            seen_file[key] = s
        for s in seen_file.values():
            name = os.path.splitext(s.get("filename") or "")[0]
            src = s.get("source") or ""
            prefix = "AI 译文 · " if src == "ai-translate" else ""
            if src.startswith("external:"):
                pid = (s.get("provider") or "").split(":", 1)[-1] or src.split(":", 1)[-1]
                prefix = "在线 · %s · " % _ONLINE_SUB_LABELS.get(pid, pid)
            elif src == "asr":
                prefix = "语音识别 · "
            elif src in ("sidecar", "matched"):
                prefix = "本地 · "
            label = subqc.lang_label(s.get("lang")) if (s.get("lang") or "").strip() else (name or "字幕")
            tracks.append({
                "kind": "file",
                "id": str(s["id"]),
                "label": prefix + label,
                "lang": subqc.normalize_lang(s.get("lang")),
                "source": src,
                "url": "/api/movies/%d/subtitles/%d/vtt" % (movie_id, s["id"]),
            })
        # 字幕校准元数据：播放器字幕台据此显示「已校准 / 未校准」并恢复上次的偏移
        sync_map: Dict[str, Dict[str, Any]] = {}
        try:
            for r in conn.execute(
                    "SELECT sub_id, offset_ms, scale, anchor_sec, pos_y, method, confidence "
                    "FROM subtitle_sync").fetchall():
                sync_map[str(r["sub_id"])] = {
                    "offset_ms": int(r["offset_ms"] or 0),
                    "scale": float(r["scale"] or 1.0),
                    "anchor_sec": float(r["anchor_sec"] or 0),
                    "pos_y": int(r["pos_y"] or 0),
                    "method": r["method"] or "",
                    "confidence": float(r["confidence"] or 0),
                }
        except Exception:
            pass            # 老库尚未迁移时不影响播放
        file_tracks = []
        for tr in tracks:
            if tr.get("kind") != "file":
                continue
            tr["sync"] = sync_map.get(tr["id"])
            file_tracks.append(tr)
        if not tracks:
            sub_status = "none"
        elif file_tracks and all(t.get("sync") for t in file_tracks):
            sub_status = "ready"
        else:
            sub_status = "unchecked"
        out = {"tracks": tracks, "status": sub_status,
               "skip_intro": float(mv.get("skip_intro") or 0),
               "skip_outro": float(mv.get("skip_outro") or 0)}
    return out


@router.get("/movies/{movie_id}/subtitle-tracks/emb/{file_id}/{si}.vtt")
def embedded_subtitle_vtt(movie_id: int, file_id: int, si: int):
    """抽取内嵌文本字幕轨并转成 VTT（带缓存，重复播放不重新抽）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT path, sub_tracks FROM movie_files WHERE id=? AND movie_id=?",
            (int(file_id), int(movie_id))).fetchone()
    if not row or not row["sub_tracks"]:
        raise HTTPException(status_code=404, detail="字幕轨不存在")
    try:
        info = json.loads(row["sub_tracks"] or "{}")
    except ValueError:
        info = {}
    # 注意：si 可能为 0，不能用 `t.get("si") or -1`（0 会被当成缺省值）
    track = next((t for t in (info.get("tracks") or [])
                  if int(t.get("si") or 0) == int(si) and t.get("kind") == "text"), None)
    if not track:
        raise HTTPException(status_code=404, detail="不是文本字幕轨")
    cfg = load_config(refresh=True)
    lang = track.get("lang") or ""
    cache = os.path.join(_vtt_cache_dir(movie_id),
                         "emb-%d-%d%s.vtt" % (file_id, si, ("-" + lang) if lang else ""))

    def build() -> str:
        raw = subprobe.extract_track_text(row["path"], int(si), cfg)
        return vtt.srt_to_vtt(raw) if raw else ""

    return _serve_vtt(cache, build)


@router.get("/movies/{movie_id}/subtitles/{sub_id}/vtt")
def file_subtitle_vtt(movie_id: int, sub_id: int,
                      offset_ms: Optional[int] = None,
                      scale: Optional[float] = None,
                      anchor: Optional[float] = None):
    """已登记字幕（外挂 / AI 译文）转 VTT，供 `<track>` 使用。

    带 offset_ms / scale / anchor 查询参数时按参数渲染（播放器实时预览用），
    不带则用库里保存的校准值。参数不写库，只有 PATCH sync 才会落盘。
    渲染始终由后端生成，前端只换 URL——浏览器原生解析 VTT 才能保证
    时间轴顺序与显示区间正确，这比在内存里改 cue 时间可靠得多。
    """
    with db() as conn:
        row = conn.execute(
            "SELECT file_path FROM movie_subtitles WHERE id=? AND movie_id=?",
            (int(sub_id), int(movie_id))).fetchone()
        try:
            sync = conn.execute(
                "SELECT offset_ms, scale, anchor_sec FROM subtitle_sync WHERE sub_id=?",
                (int(sub_id),)).fetchone()
        except Exception:
            sync = None
    if not row:
        raise HTTPException(status_code=404, detail="字幕不存在")
    path = row["file_path"]
    if offset_ms is not None:
        offset_ms = max(-600000, min(600000, int(offset_ms)))
    else:
        offset_ms = int(sync["offset_ms"] or 0) if sync else 0
    if scale is not None:
        scale = max(0.90, min(1.10, float(scale)))
    else:
        scale = float(sync["scale"] or 1.0) if sync else 1.0
    if anchor is not None:
        anchor = max(0.0, float(anchor))
    else:
        anchor = float(sync["anchor_sec"] or 0) if sync else 0.0
    # 缓存名带上 mtime 与校准参数：字幕被替换、或用户微调后都要重新生成，
    # 否则会一直返回旧 VTT，表现为「调了偏移却没反应」。
    try:
        mtime = int(os.path.getmtime(path)) if os.path.isfile(path) else 0
    except OSError:
        mtime = 0
    tag = "%d-%d-%d-%d-%d" % (sub_id, mtime, offset_ms,
                              int(round(scale * 10000)), int(round(anchor * 10)))
    cache = os.path.join(_vtt_cache_dir(movie_id), "sub-%s.vtt" % tag)
    return _serve_vtt(cache, lambda: vtt.file_to_vtt(path, offset_ms, scale, anchor))


@router.put("/movies/{movie_id}/skip")
def set_skip_points(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """设置片头 / 片尾跳过点（秒）。

    只更新请求里出现的字段：详情页分别标记片头、片尾时不会把另一个清掉。
    """
    def _sec(key: str) -> Optional[float]:
        if key not in payload:
            return None
        try:
            return max(0.0, float(payload.get(key) or 0))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="参数必须是秒数")

    intro, outro = _sec("intro_end"), _sec("outro_start")
    if intro is None and outro is None:
        raise HTTPException(status_code=400, detail="缺少 intro_end / outro_start")
    with db() as conn:
        mv = store.movie_detail(conn, movie_id)
        if not mv:
            raise HTTPException(status_code=404, detail="影片不存在")
        cur_intro = float(mv.get("skip_intro") or 0)
        cur_outro = float(mv.get("skip_outro") or 0)
        conn.execute("UPDATE movies SET skip_intro = ?, skip_outro = ? WHERE id = ?",
                     (cur_intro if intro is None else intro,
                      cur_outro if outro is None else outro, movie_id))
        conn.commit()
    return {"ok": True,
            "skip_intro": cur_intro if intro is None else intro,
            "skip_outro": cur_outro if outro is None else outro}


@router.delete("/movies/{movie_id}/subtitles/{sub_id}")
def delete_movie_subtitle(movie_id: int, sub_id: int) -> Dict[str, Any]:
    """删除字幕登记；AI 翻译产物同时删除磁盘文件（外挂文件不删）。"""
    with db() as conn:
        path = translate.unregister(conn, movie_id, sub_id)
        if path is None:
            raise HTTPException(status_code=404, detail="字幕不存在")
        # 同路径被其它记录引用时不要删文件（历史数据里可能多条记录共享一个译文文件）
        shared = False
        if path:
            shared = bool(conn.execute(
                "SELECT 1 FROM movie_subtitles WHERE file_path=? LIMIT 1", (path,)).fetchone())
        conn.commit()
    # 只删本程序产物：按路径是否真的在 data/subs 下判断，不能靠路径里出现
    # "/subs/" 字符串——用户视频目录里若有同名文件夹，外挂原字幕会被误删。
    if path and not shared:
        try:
            subs_root = (Path(str(DATA_DIR)) / "subs").resolve()
            target = Path(path).resolve()
            if target == subs_root or subs_root in target.parents:
                os.remove(path)
        except OSError:
            pass
    return {"ok": True}


def _mask_key(key: str) -> str:
    """API Key 只回传首尾各 4 位，避免设置页明文显示。"""
    key = str(key or "")
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return key[:4] + "****" + key[-4:]


def _ai_models_payload(cfg: Dict[str, Any]) -> Dict[str, Any]:
    a = cfg.get("ai") or {}
    default = str(a.get("default_model") or "")
    items = []
    for m in ai_core.model_entries(a):
        key = str(m.get("api_key") or a.get("api_key") or "")
        items.append({
            "name": str(m.get("name") or ""),
            "base_url": str(m.get("base_url") or a.get("base_url") or ""),
            "model": str(m.get("model") or a.get("model") or ""),
            "kind": str(m.get("kind") or "cloud"),
            "enabled": bool(m.get("enabled", a.get("enabled", False))),
            "has_key": bool(key),
            "key_hint": _mask_key(key),
            "temperature": m.get("temperature", a.get("temperature", 0.4)),
            "timeout": m.get("timeout", a.get("timeout", 60)),
            "is_default": str(m.get("name") or "") == default,
        })
    return {"enabled": bool(a.get("enabled", False)), "default": default, "models": items}


@router.get("/ai/models")
def ai_models_list() -> Dict[str, Any]:
    """模型池列表（key 脱敏），供 AI 中心页使用。"""
    return _ai_models_payload(load_config(refresh=True))


@router.post("/ai/models")
def ai_models_upsert(body: Dict[str, Any]) -> Dict[str, Any]:
    """新增或更新一个模型；api_key 传掩码值表示「保持不变」。"""
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="模型名称不能为空")
    cfg = load_config(refresh=True)
    a = cfg.get("ai") or {}
    models = [dict(m) for m in ai_core.model_entries(a)]
    idx = next((i for i, m in enumerate(models) if str(m.get("name")) == name), -1)
    entry = models[idx] if idx >= 0 else {
        "name": name, "kind": "cloud", "enabled": bool(a.get("enabled", False))}
    for key in ("base_url", "model", "kind", "temperature", "timeout",
                "max_retries", "enabled"):
        if key in body and body[key] not in (None, ""):
            entry[key] = body[key]
    key_in = body.get("api_key")
    if key_in is not None:
        key_in = str(key_in)
        if key_in and "****" not in key_in:
            entry["api_key"] = key_in
    if idx >= 0:
        models[idx] = entry
    else:
        models.append(entry)
    names = [str(m.get("name")) for m in models]
    default = str(a.get("default_model") or "")
    if body.get("make_default") or not default or default not in names:
        default = name
    update_config({"ai": {"models": models, "default_model": default}})
    return _ai_models_payload(load_config(refresh=True))


@router.delete("/ai/models/{name}")
def ai_models_delete(name: str) -> Dict[str, Any]:
    cfg = load_config(refresh=True)
    a = cfg.get("ai") or {}
    before = ai_core.model_entries(a)
    models = [dict(m) for m in before if str(m.get("name")) != name]
    if len(models) == len(before):
        raise HTTPException(status_code=404, detail="模型不存在")
    default = str(a.get("default_model") or "")
    if default == name:
        default = str(models[0].get("name") or "") if models else ""
    update_config({"ai": {"models": models, "default_model": default}})
    return _ai_models_payload(load_config(refresh=True))


@router.post("/ai/models/{name}/default")
def ai_models_set_default(name: str) -> Dict[str, Any]:
    cfg = load_config(refresh=True)
    a = cfg.get("ai") or {}
    names = [str(m.get("name")) for m in ai_core.model_entries(a)]
    if name not in names:
        raise HTTPException(status_code=404, detail="模型不存在")
    update_config({"ai": {"default_model": name}})
    return _ai_models_payload(load_config(refresh=True))


@router.post("/ai/models/{name}/test")
def ai_models_test(name: str) -> Dict[str, Any]:
    """连通性测试：发一条最短的 ping，返回耗时与回复片段。"""
    cfg = load_config(refresh=True)
    c = ai_core.AIConfig.from_config(cfg, name)
    if not c.base_url or not c.model:
        raise HTTPException(status_code=400, detail="模型地址或模型名未填写")
    started = time.time()
    try:
        out = ai_core.chat(
            c,
            [{"role": "system", "content": "你是连通性测试。只回复 OK 两个字母，不要任何其他内容。"},
             {"role": "user", "content": "ping"}],
            max_tokens=256, temperature=0, purpose="models.test", use_cache=False)
    except ai_core.AiError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "name": c.name, "model": c.model, "kind": c.kind,
            "ms": int((time.time() - started) * 1000), "reply": (out or "")[:40]}


@router.post("/ai/suggest-tags/{movie_id}")
def ai_suggest_tags(movie_id: int) -> Dict[str, Any]:
    cfg = load_config(refresh=True)
    with db() as conn:
        m = store.movie_detail(conn, movie_id)
        if not m:
            raise HTTPException(status_code=404, detail="影片不存在")
        try:
            tags = ai_mod.suggest_tags(m, cfg)
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, "tags": tags}


@router.post("/ai/search-intent")
def ai_search_intent(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    cfg = load_config(refresh=True)
    query = str(payload.get("query", "")).strip()
    if not query:
        raise HTTPException(status_code=400, detail="query 为空")
    try:
        cond = ai_mod.parse_search_intent(query, cfg)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, "conditions": cond}


@router.post("/ai/library-run")
def ai_library_run(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """按结构化规格执行问库查询：**不经过模型**，供「快捷提问」按钮使用。

    快捷提问本身就是已知的查询（如「评分最高还没看」= search + unwatched + rating_desc），
    再让模型解析一遍纯属浪费：既慢又花 token，AI 关掉时还会直接不可用。
    polish=true 时才会在本地执行后调用模型做「AI 解读」（仍只发送聚合摘要）。
    """
    from . import ai_library
    kind = str(payload.get("kind") or "search").strip()
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    with db() as conn:
        res = ai_library.execute_spec(conn, {"kind": kind, "params": params})
    res["privacy"] = "off"
    if payload.get("polish") and res.get("kind") == "rows":
        cfg = load_config(refresh=True)
        c = ai_core.AIConfig.from_config(cfg)
        mode = ai_library._polish_mode(cfg, c)
        if mode != "off":
            ai_library._polish(str(payload.get("question") or ""), res, cfg, c, mode)
    return res


@router.post("/ai/library-qa")
def ai_library_qa(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """问库：自然语言问题 → 查询意图 → 本地执行。

    隐私边界：模型只见到问题本身（意图解析），库数据全程不出本机。
    """
    from . import ai_library
    cfg = load_config(refresh=True)
    question = str(payload.get("question", "")).strip()
    if not question:
        raise HTTPException(status_code=400, detail="question 为空")
    try:
        return ai_library.ask_library(question, cfg,
                                      history=_chat_history(payload.get("history")))
    except ai_core.AiError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


def _chat_history(raw: Any, limit: int = 8) -> List[Dict[str, Any]]:
    """清洗前端传来的会话历史：只认 user/assistant 的纯文本，防超长 prompt。"""
    out: List[Dict[str, Any]] = []
    for h in (raw or []) if isinstance(raw, list) else []:
        if not isinstance(h, dict):
            continue
        role = str(h.get("role") or "")
        content = str(h.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        out.append({"role": role, "content": content[:600]})
    return out[-limit:]


@router.post("/ai/agent")
def ai_agent_run(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """内置 agent：多步工具调用（查字典 → 检索 → 换词重试 → 一句话结论）。

    与 /ai/library-qa 的差别：那边是「一次规划 + 一次重规划」，这边允许模型真正
    连续调工具；步数与调用次数有上限，全部只读本地库、不联网。
    """
    question = str(payload.get("question", "")).strip()
    if not question:
        raise HTTPException(status_code=400, detail="question 为空")
    from . import agent as agent_mod
    cfg = load_config(refresh=True)
    movie = payload.get("movie") if isinstance(payload.get("movie"), dict) else None
    session_id = str(payload.get("session_id") or "").strip()
    try:
        return agent_mod.run_agent(question, cfg, movie=movie,
                                   history=_chat_history(payload.get("history")),
                                   session_id=session_id)
    except ai_core.AiError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:                               # noqa: BLE001 接口层统一兜底
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/ai/agent/stream")
def ai_agent_stream(payload: Dict[str, Any] = Body(default={})) -> StreamingResponse:
    """同 /ai/agent，但边跑边推：每完成一次工具调用推一条 ``step``，结论逐字推 ``delta``。

    用 SSE 而不是 WebSocket：单向、纯文本、断开即结束，本地单用户场景够用，
    也不用改现有的令牌校验与反向代理配置。
    """
    question = str(payload.get("question", "")).strip()
    if not question:
        raise HTTPException(status_code=400, detail="question 为空")
    from . import agent as agent_mod
    cfg = load_config(refresh=True)
    movie = payload.get("movie") if isinstance(payload.get("movie"), dict) else None
    session_id = str(payload.get("session_id") or "").strip()

    def gen():
        try:
            for ev in agent_mod.iter_agent(question, cfg, movie=movie,
                                           history=_chat_history(payload.get("history")),
                                           session_id=session_id):
                yield "data: %s\n\n" % json.dumps(ev, ensure_ascii=False)
        except Exception as e:                       # noqa: BLE001 流里出错只能作为事件下发
            yield "data: %s\n\n" % json.dumps(
                {"type": "error", "message": str(e)[:300]}, ensure_ascii=False)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@router.get("/ai/websearch/status")
def ai_websearch_status() -> Dict[str, Any]:
    """联网搜索后端配置状态（不发起任何网络请求）。"""
    from . import websearch as ws_mod
    return ws_mod.status(load_config(refresh=True))


@router.post("/ai/websearch/check")
def ai_websearch_check(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """联网搜索连通性自检：把「没开 JSON 输出」「限流」「Key 无效」翻译成人话。"""
    from . import websearch as ws_mod
    return ws_mod.check(load_config(refresh=True), str(payload.get("query") or "test"))


@router.post("/movies/{movie_id}/scrape/preview")
def scrape_preview(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """刮削预览：真实抓取但不写库，返回逐字段差异、来源与锁定状态。

    只读探测，可携带 ``provider`` 指定单个数据源（换源前先看它会带来什么）。
    """
    cfg = load_config(refresh=True)
    plist = providers.build_providers(cfg)
    only = str(payload.get("provider") or "").strip()
    with db() as conn:
        return scraper.preview_scrape(conn, movie_id, plist, cfg, only=only)


@router.post("/movies/{movie_id}/scrape/apply")
def scrape_apply_preview(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """应用刮削预览：只写用户勾选的字段，并保存字段锁调整。

    body: { "token": "...", "fields": {"title": "apply", "plot": "keep"},
            "locks": {"title": true} }
    """
    token = str(payload.get("token") or "").strip()
    if not token:
        raise HTTPException(400, "缺少预览标识，请先预览再应用")
    cfg = load_config(refresh=True)
    with db() as conn:
        result = scraper.apply_scrape_preview(
            conn, movie_id, token,
            payload.get("fields") or {},
            payload.get("locks") or {},
            cfg,
        )
    if not result.get("ok"):
        raise HTTPException(410, result.get("reason") or "预览已过期，请重新预览")
    return result


@router.put("/movies/{movie_id}/locks")
def movie_locks_update(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """设置字段锁：锁定字段在后续刮削（含强制刮削）中永不被覆盖。"""
    with db() as conn:
        if not query_one(conn, "SELECT id FROM movies WHERE id = ?", (movie_id,)):
            raise HTTPException(404, "影片不存在")
        locks = store.set_field_locks(conn, movie_id, payload.get("locks") or {})
        conn.commit()
    return {"ok": True, "locks": locks}


@router.post("/movies/{movie_id}/scrape")
def scrape_single(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    cfg = load_config(refresh=True)
    plist = providers.build_providers(cfg)
    # 指定数据源重试：仅保留命中的 provider（换源）
    only = payload.get("provider")
    if only:
        plist = [p for p in plist if p.name == only] or plist
    with db() as conn:
        result = scraper.scrape_one(conn, movie_id, plist, cfg,
                                    bool(payload.get("overwrite", True)),
                                    force_cover=bool(payload.get("force_cover", False)))
        result["movie"] = store.movie_detail(conn, movie_id)
    return result


# ------------------------------------------------------------------ 导入导出


_SKIP_REASONS = {
    "disabled": "导出功能未开启（设置 → 媒体库 → 导出到媒体目录）",
    "no_file": "该影片没有可用的视频文件",
    "no_dir": "视频所在目录不存在",
    "read_only": "目标目录不可写（Docker 常以只读方式挂载媒体库，需改为 rw）",
    "exists_skip": "目录里已有 NFO，按当前策略跳过（可改为「合并」或「覆盖」）",
    "no_cover": "本地暂无封面，只写了 NFO",
}


@router.post("/movies/{movie_id}/nfo")
def export_nfo(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """把单部影片的 NFO + 封面写到视频所在目录（手动导出始终有效，不受总开关限制）。"""
    cfg = load_config(refresh=True)
    with db() as conn:
        movie = store.movie_detail(conn, movie_id)
        if not movie:
            raise HTTPException(404, "影片不存在")
        if not movie["files"]:
            raise HTTPException(400, "该影片没有关联文件")
        res = nfo_writer.export_detail(movie, cfg=cfg, force=True)

    if res.get("error") and not res.get("ok"):
        raise HTTPException(500, f"写入失败：{res['error']}")
    return {
        "ok": bool(res.get("ok")),
        # 兼容旧前端字段：优先给 NFO 路径，没有则退回目录
        "path": res.get("nfo") or (res.get("dirs") or [""])[0],
        "nfo": res.get("nfo", ""),
        "poster": res.get("poster", ""),
        "fanart": res.get("fanart", ""),
        "skipped": res.get("skipped", ""),
        "message": _SKIP_REASONS.get(res.get("skipped") or "", ""),
    }


@router.post("/nfo/export")
def nfo_export_batch(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """批量导出：不传 ids 时导出全库已刮削的影片。后台任务，前端轮询 /nfo/export/status。"""
    ids = payload.get("ids") or []
    force = bool(payload.get("force", False))
    try:
        res = nfo_writer.start_export(ids, force=force)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    if not res.get("total"):
        return {"ok": True, "total": 0, "message": "没有需要导出的影片"}
    return {"ok": True, "total": res["total"]}


@router.get("/nfo/export/status")
def nfo_export_status() -> Dict[str, Any]:
    return NFO_EXPORT.snapshot()


@router.post("/nfo/export/cancel")
def nfo_export_cancel() -> Dict[str, Any]:
    """停止批量导出：当前这部写完即停，不会留下半截文件；已导出的不受影响。"""
    NFO_EXPORT.cancel()
    return {"ok": True, "running": bool(getattr(NFO_EXPORT, "running", False))}


# ------------------------------------------------------------------ Emby 联动


@router.get("/emby/status")
def emby_status() -> Dict[str, Any]:
    """只回「是否已配置」+ 最近一次刷新结果，绝不下发 API Key。"""
    c = emby_cfg(load_config(refresh=True))
    return {
        "configured": emby_mod.configured(c),
        "base_url": c.get("base_url") or "",
        "has_key": bool(str(c.get("api_key") or "").strip()),
        "last": emby_mod.last_result(),
    }


@router.post("/emby/test")
def emby_test(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """测试连接：允许带上未保存的地址/Key 先试，避免用户必须先保存。"""
    c = emby_cfg(load_config(refresh=True))
    if str(payload.get("base_url") or "").strip():
        c["base_url"] = str(payload["base_url"]).strip()
    if str(payload.get("api_key") or "").strip():
        c["api_key"] = str(payload["api_key"]).strip()
    return emby_mod.test_connection(c)


@router.post("/emby/refresh")
def emby_refresh() -> Dict[str, Any]:
    res = emby_mod.refresh_library(load_config(refresh=True))
    emby_mod.note_result(res)
    return res


def _first_local_video(movie: Dict[str, Any]) -> Optional[str]:
    """预览抽帧只支持本地实体文件：跳过虚拟在线记录与 .strm 串流。"""
    for f in movie.get("files") or []:
        if (f.get("missing") or str(f.get("kind") or "local") == "online"
                or (f.get("strm_url") or "")):
            continue
        path = str(f.get("path") or "")
        if path:
            return path
    return None


def _gen_previews_sync(movie_id: int, target: str, quality: str = None):
    """同步生成并落库预览图（可在共享线程池内异步运行），返回 (paths, error)。"""
    cfg = load_config()
    from .ext_components import ffmpeg_exe
    ffmpeg = ffmpeg_exe(cfg)
    q = (quality or cfg.get("previews_quality") or "smart").strip() or "smart"
    out_dir = COVER_DIR / "preview" / str(movie_id)
    try:
        new_paths = store.generate_previews(target, str(out_dir), ffmpeg, 0, q)
    except Exception as exc:
        return None, str(exc)
    if not new_paths:
        return None, "预览抽帧失败：ffmpeg 未安装或不可用（设置 → 扩展组件 可一键安装），或视频无法解码"
    with db() as conn:
        store.set_previews(conn, movie_id, new_paths, q)
    return new_paths, None


@router.get("/movies/{movie_id}/previews")
def movie_previews(movie_id: int, generate: bool = False) -> Dict[str, Any]:
    with db() as conn:
        mv = store.movie_detail(conn, movie_id)
        if not mv:
            raise HTTPException(404, "影片不存在")
        paths, stored_q = store.get_previews_meta(conn, movie_id)
    current_q = (load_config().get("previews_quality") or "smart").strip() or "smart"
    regenerating = False
    target = _first_local_video(mv)
    # 网络串流 / 纯在线影片没有本地文件，抽帧只会得到 ffmpeg 报错
    if not target:
        return {"available": False, "error": "网络串流或纯在线影片不支持预览图",
                "paths": [], "urls": []}
    if generate:
        # 手动生成（详情页按钮）：强制按当前档位抽
        if not target or not os.path.exists(target):
            raise HTTPException(400, "找不到可播放的文件")
        paths, err = _gen_previews_sync(movie_id, target, current_q)
        if err:
            return {"available": False, "error": err, "paths": []}
    elif paths and stored_q != current_q:
        # 懒加载：配置密度档位变了，下次观看（读预览）时按新档位后台重抽，
        # 避免改配置后一次性全库重抽占用资源
        if target and os.path.exists(target):
            import shutil
            old_dir = COVER_DIR / "preview" / str(movie_id)
            if old_dir.exists():
                shutil.rmtree(old_dir, ignore_errors=True)
            with db() as conn:
                store.set_previews(conn, movie_id, [], current_q)
            from .threadpool import submit_long
            submit_long(_gen_previews_sync, movie_id, target, current_q)
            regenerating = True
    urls = [f"/covers/preview/{movie_id}/{os.path.basename(p)}" for p in (paths or [])]
    return {"available": True, "paths": paths or [], "urls": urls,
            "regenerating": regenerating}


@router.post("/movies/{movie_id}/previews/generate")
def generate_previews_bg(movie_id: int, body: dict = Body(default={})) -> Dict[str, Any]:
    """后台异步生成预览图（播放器打开时调用，不阻塞播放）。
    已存在则直接返回；force=True 时按当前密度档位重新生成（用于改档后刷新）。"""
    force = bool(body.get("force"))
    current_q = (load_config().get("previews_quality") or "smart").strip() or "smart"
    with db() as conn:
        mv = store.movie_detail(conn, movie_id)
        if not mv:
            raise HTTPException(404, "影片不存在")
        paths = store.get_previews(conn, movie_id)
        target = _first_local_video(mv)
        if not target:
            return {"started": False, "message": "网络串流或纯在线影片不支持预览图"}
        if not target or not os.path.exists(target):
            raise HTTPException(400, "找不到可播放的文件")
    if paths and not force:
        return {"started": False, "message": "预览图已存在"}
    if force:
        # 清空旧帧目录，避免新密度下旧文件残留
        import shutil
        old_dir = COVER_DIR / "preview" / str(movie_id)
        if old_dir.exists():
            shutil.rmtree(old_dir, ignore_errors=True)
        with db() as conn:
            store.set_previews(conn, movie_id, [], current_q)
    from .threadpool import submit_long
    submit_long(_gen_previews_sync, movie_id, target, current_q)
    return {"started": True, "message": "已在后台生成预览图"}


@router.post("/previews/regenerate-all")
def regenerate_all_previews() -> Dict[str, Any]:
    """按当前密度档位，后台重新生成全部影片的预览图（改档后刷新用）。"""

    current_q = (load_config().get("previews_quality") or "smart").strip() or "smart"

    def _run() -> None:
        with db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT movie_id FROM movie_files "
                "WHERE COALESCE(missing,0)=0 AND COALESCE(kind,'local') <> 'online'"
            ).fetchall()
        for r in rows:
            mid = int(r["movie_id"])
            with db() as conn:
                mv = store.movie_detail(conn, mid)
                target = _first_local_video(mv)
            if not target or not os.path.exists(target):
                continue
            import shutil
            old_dir = COVER_DIR / "preview" / str(mid)
            if old_dir.exists():
                shutil.rmtree(old_dir, ignore_errors=True)
            with db() as conn:
                store.set_previews(conn, mid, [], current_q)
            _gen_previews_sync(mid, target, current_q)

    from .threadpool import submit_long
    submit_long(_run)
    return {"started": True, "message": "已在后台重新生成全部预览图"}


@router.get("/covers/preview/{movie_id}/{fname}")
def preview_file(movie_id: int, fname: str) -> Response:
    p = COVER_DIR / "preview" / str(movie_id) / fname
    if not p.exists():
        raise HTTPException(404, "预览图不存在")
    return FileResponse(str(p), media_type="image/jpeg")


@router.post("/movies/{movie_id}/session/start")
def start_watch_session(movie_id: int, body: dict = Body(default={})):
    with db() as conn:
        sid = store.start_session(conn, movie_id, float(body.get('start_pos') or 0),
                                  body.get('method', 'external'))
    return {"session_id": sid}


@router.post("/movies/{movie_id}/session/{sid}/update")
def update_watch_session(movie_id: int, sid: int, body: dict = Body(default={})):
    with db() as conn:
        store.update_session(conn, sid, float(body.get('watched_sec') or 0), body.get('segments'))
    return {"ok": True}


@router.post("/movies/{movie_id}/session/{sid}/end")
def end_watch_session(movie_id: int, sid: int, body: dict = Body(default={})):
    with db() as conn:
        store.end_session(conn, sid, float(body.get('end_pos') or 0),
                          float(body.get('watched_sec') or 0),
                          int(body.get('finished') or 0), body.get('segments'))
    return {"ok": True}


@router.get("/movies/{movie_id}/sessions")
def movie_watch_sessions(movie_id: int, limit: int = Query(60, ge=1, le=500)):
    with db() as conn:
        return store.movie_sessions(conn, movie_id, limit)


@router.get("/watch-analytics")
def watch_analytics():
    with db() as conn:
        return store.watch_analytics(conn)


# ------------------------------------------------------------------ 网络串流（.strm）
# .strm 文件里只有一行网络地址（mp4 / m3u8）。播放走三条路：
#   1) 渐进式直链 → 302，让浏览器直连（省服务器带宽，最常用）
#   2) 渐进式 + 防盗链 → 服务端代理，透传 Range，可配置 UA / Referer
#   3) HLS → hls.js 需要同源且能读分片，走 /api/strm/hls + /api/strm/seg 改写代理
# 分片地址用一次性 token 映射，避免接口变成「任意 URL 代理」（SSRF / 开放代理）。
_STRM_SEG: Dict[str, tuple] = {}
_STRM_LOCK = threading.Lock()
_STRM_TTL = 600          # 分片 token 有效期（秒）
_STRM_MAX = 20000        # token 上限，防止长片把内存撑大
_STRM_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _stream_cfg() -> Dict[str, Any]:
    return load_config().get("stream") or {}


def _is_hls(url: str) -> bool:
    """HLS 判定：后缀之外还看查询串与 path，避免带签名地址被误判成直链。"""
    from . import movie_identity
    return movie_identity.is_hls_url(url)


def _is_playlist_url(url: str) -> bool:
    """严格判定「播放列表」，用于分片 / 密钥转发分支。

    不能复用 ``is_hls_url``：它对「路径含 /hls/」的站点会把 ``.ts`` 分片和
    AES 密钥也判成 HLS，导致 ``strm_seg`` 把二进制当 playlist 改写，
    播放器拿到被破坏的内容（黑屏 / 反复重试）。
    """
    try:
        p = urlsplit(str(url or "").lower())
    except ValueError:
        return False
    return (p.path.endswith(".m3u8") or ".m3u8" in p.query
            or p.path.endswith("/playlist"))


def _source_exists(src: Dict[str, Any]) -> bool:
    """网络串流没有本地文件；只有本地文件才检查磁盘路径是否存在。

    纯在线影片在 movie_files 里是一条 kind='online' 的虚拟记录，
    若沿用 os.path.exists(path) 会 404，表现为「列表看得到、点开播不了」。
    """
    if not src:
        return False
    if str(src.get("strm_url") or "").strip():
        return True
    return os.path.exists(str(src.get("path") or ""))


def _strm_source(movie_id: int) -> str:
    with db() as conn:
        src = store.movie_play_source(conn, movie_id)
    return (src or {}).get("strm_url") or ""


def _strm_headers(target: str, movie_id: int = 0) -> Dict[str, str]:
    """串流请求头：与来源验证共用一套 UA / Referer。

    Referer 优先用「影片页面」所在站点，而不是 CDN 自身 origin —— 后者是
    防盗链 403 最常见的原因。用户可在 stream.strm_referer 里显式覆盖。
    """
    from . import stream_verify
    return stream_verify.upstream_headers(target, movie_id=movie_id)


def _strm_proxies(target: str = ""):
    """上游请求代理：播放列表 / 分片与来源验证共用（全局代理 + stream 覆盖）。"""
    from . import stream_verify
    return stream_verify.upstream_proxies(target)


def _proxy_upstream(target: str, request: Request, movie_id: int = 0) -> Response:
    """代理上游字节流：透传 Range，原样返回 200 / 206。"""
    import requests
    if not movie_id:
        digits = [p for p in request.url.path.split("/") if p.isdigit()]
        movie_id = int(digits[0]) if digits else 0
    headers = _strm_headers(target, movie_id)
    rng = request.headers.get("range")
    from . import stream_cache
    # 分片缓存：命中直接返回，免掉一次回源往返（回看 / 拖动 / 抖动重取最常见）
    if not rng:
        hit = stream_cache.get(target)
        if hit:
            data, ctype = hit
            stream_cache.note_request(movie_id, target, headers, _strm_proxies(target))
            return Response(data, media_type=ctype,
                            headers={"Content-Length": str(len(data)),
                                     "Cache-Control": "private, max-age=300"})
    if rng:
        headers["Range"] = rng
    from . import http_pool
    t0 = time.time()
    try:
        up = http_pool.session().get(target, headers=headers, stream=True,
                                     timeout=(8, 30), allow_redirects=True,
                                     proxies=_strm_proxies(target))
    except Exception as exc:
        raise HTTPException(502, "串流源不可达：%s" % exc)
    ttfb = time.time() - t0
    if up.status_code >= 400:
        code = up.status_code
        up.close()
        # 分片 403/410 多为签名中途过期：只标 stale 并排队续期，不把整条来源换掉
        if code in (403, 410):
            from . import stream_verify
            tok = str(request.query_params.get("t") or "")
            with _STRM_LOCK:
                seg = _STRM_SEG.get(tok)
            mid = int(seg[0]) if seg else 0
            if mid:
                stream_verify.report_failure(mid, "分片返回 HTTP %d" % code, switch=False)
        raise HTTPException(502, "串流源返回 HTTP %d" % code)
    resp_headers = {}
    for key in ("Content-Length", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified"):
        val = up.headers.get(key)
        if val:
            resp_headers[key] = val
    # 分片类型按扩展名归一：上游常给 octet-stream / text/plain，甚至
    # video/vnd.dlna.mpeg-tts 这类变体，VHS 对非标准类型比较挑剔
    media = up.headers.get("Content-Type") or ""
    seg_types = {".ts": "video/mp2t", ".m4s": "video/iso.segment", ".vtt": "text/vtt",
                 ".aac": "audio/aac", ".m4a": "audio/mp4", ".mp3": "audio/mpeg"}
    ext = os.path.splitext(urlsplit(target).path)[1].lower()
    if ext in seg_types:
        media = seg_types[ext]
    elif not media or media.lower().startswith(("application/octet-stream", "text/plain")):
        media = "application/octet-stream"
    # 有的 CDN 给分片套伪装扩展名（.css / .json / .svg），Content-Type 也就跟着
    # 回 text/xx、image/xx。对 Content-Type 敏感的播放器（Safari 原生 HLS）会
    # 因此拒播，这里按首字节（0x47 = MPEG-TS 同步字节）纠正。
    # 只建一条迭代器：先取一块判断类型，再把它原样吐回，字节数不会少。
    upstream_iter = up.iter_content(64 * 1024)
    head = b""
    if media.lower().startswith(("text/", "image/")):
        try:
            head = next(upstream_iter, b"")
        except Exception:
            head = b""
        media = "video/mp2t" if head[:1] == b"\x47" else "application/octet-stream"

    # 只缓存「整段 GET 的分片 / 外挂字幕」；Range 请求与直链 MP4 一律透传
    cacheable = bool(not rng and stream_cache.cacheable(target, media))
    # 浏览器侧缓存：本地分片地址由「源地址哈希」生成，同一 URL 的字节不会变，
    # 允许浏览器用自己的磁盘缓存复用（同一个片子再看一遍 / 拖回原处不用再走网络）；
    # Range 与直链仍 no-store，避免把整部 MP4 塞进浏览器缓存。
    resp_headers["Cache-Control"] = "private, max-age=300" if cacheable else "no-store"

    def body():
        buf = [] if cacheable else None
        total = 0
        try:
            if head:
                total += len(head)
                if buf is not None:
                    buf.append(head)
                yield head
            for chunk in upstream_iter:
                if chunk:
                    total += len(chunk)
                    if buf is not None:
                        if total <= stream_cache.MAX_ITEM:
                            buf.append(chunk)
                        else:
                            buf = None      # 超过单段上限：放弃缓存，别把内存拖垮
                    yield chunk
        finally:
            up.close()
            # 边播边攒：播完这一段就进缓存，下次回看 / 预取直接命中
            if buf is not None and buf:
                stream_cache.put(target, b"".join(buf), media)
            stream_cache.note_request(movie_id, target, headers, _strm_proxies(target))
            # 分片耗时（仅 DEBUG 级）：首字节慢 = 代理握手 / 链路过长；
            # 下载慢（超过分片时长）= 带宽不够，后端再怎么并发也没用。
            if log.isEnabledFor(10):
                log.debug("seg %s ttfb=%.2fs total=%.2fs bytes=%d cached=%s",
                          os.path.basename(urlsplit(target).path)[-28:], ttfb,
                          time.time() - t0, total, cacheable)

    return StreamingResponse(body(), status_code=up.status_code,
                             media_type=media, headers=resp_headers)


def _seg_token(movie_id: int, url: str) -> str:
    """分片 → 稳定的本地 token（同一分片永远同一 token）。

    随机 token 会让每次 playlist 改写都新增上千条映射（长片一次 1700+），
    几轮之后就超过上限，而清理是「每次插入都全表扫描」，playlist 请求会从
    2 秒退化到几十秒——表现为「刚开始能播，越播越卡，最后干脆播不了」。
    用分片 URL 的哈希做键，字典规模只与唯一边片数有关，插入也变成覆盖。
    """
    token = hashlib.sha1(("%d|%s" % (int(movie_id), url)).encode("utf-8")).hexdigest()[:24]
    now = time.time()
    with _STRM_LOCK:
        if len(_STRM_SEG) >= _STRM_MAX:
            # 批量清理一次：先清过期项，仍超上限再按到期时间淘汰最旧的一半，
            # 避免每次插入都遍历全表（那是 O(n²) 的根源）
            for k in [k for k, v in _STRM_SEG.items() if v[2] < now]:
                _STRM_SEG.pop(k, None)
            if len(_STRM_SEG) >= _STRM_MAX:
                for k in sorted(_STRM_SEG, key=lambda x: _STRM_SEG[x][2])[:_STRM_MAX // 2]:
                    _STRM_SEG.pop(k, None)
        _STRM_SEG[token] = (movie_id, url, now + _STRM_TTL)
    return token


def _seg_path(movie_id: int, url: str) -> str:
    """分片代理地址：保留原文件名后缀（.ts / .m4s / .m3u8）。

    后缀很重要：Safari 原生 HLS 与 ffprobe 都按扩展名判断分片类型，
    去掉后缀会得到 "not in allowed_segment_extensions"。
    """
    name = os.path.basename(urlsplit(url).path) or "seg.ts"
    return "/api/strm/seg/%d/%s?t=%s" % (
        movie_id, quote(name, safe=""), _seg_token(movie_id, url))


def _rewrite_playlist(text: str, base: str, movie_id: int) -> str:
    """把 m3u8 里的分片 / 密钥 / 子播放列表地址换成本地代理地址。"""
    import re as _re
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append("")
        elif s.startswith("#"):
            # data: 内联密钥 / 内联 init 段不需要代理，原样保留
            out.append(_re.sub(
                r'URI="(?!data:)([^"]+)"',
                lambda m: 'URI="%s"' % _seg_path(movie_id, urljoin(base, m.group(1))),
                s))
        else:
            out.append(_seg_path(movie_id, urljoin(base, s)))
    return "\n".join(out)


def _serve_playlist(target: str, movie_id: int, _retried: bool = False,
                    allow_failover: bool = True, _renewed: bool = False) -> Response:
    """主播放列表：失败时先等同源续期重试，再降级换源。

    子 playlist（分片层）传 ``allow_failover=False``：那类 403 多是签名过期，
    只需要续期重建 playlist，不该把整条来源换掉。
    """
    import requests
    from . import http_pool
    from . import stream_cache
    err = ""
    bad_status = 0
    try:
        r = http_pool.session().get(target, headers=_strm_headers(target, movie_id),
                                    timeout=(8, 20), proxies=_strm_proxies(target))
        if r.status_code < 400:
            text = r.text or ""
            if not text.lstrip().startswith("#EXTM3U"):
                # 防御：不是播放列表就原样透传，绝不把二进制（分片 / 密钥）当文本改写
                return Response(r.content, status_code=r.status_code,
                                media_type=(r.headers.get("Content-Type")
                                            or "application/octet-stream"),
                                headers={"Cache-Control": "no-store"})
            body = _rewrite_playlist(text, r.url or target, movie_id)
            try:
                from . import stream_verify
                # 来源 id 只用于磁盘目录分层；取不到就让 stream_cache 退回主机名
                source_key = str(stream_verify.primary_source_id(movie_id) or "")
            except Exception:
                source_key = ""
            try:
                stream_cache.note_playlist(movie_id, text, r.url or target, source_key)
            except Exception:
                pass        # 记顺序失败只影响预取，不该让播放列表 500
            return Response(body, media_type="application/vnd.apple.mpegurl",
                            headers={"Cache-Control": "no-store"})
        err = "HTTP %d" % r.status_code
        bad_status = r.status_code
        # 403/登录墙通常返回 HTML 而不是媒体内容：把「回源站观看」写进原因，
        # 让来源的 check_note 与播放失败提示都指向现实的出路。
        ctype = str(r.headers.get("Content-Type") or "").lower()
        head = (r.text or "")[:200].lstrip().lower()
        if bool(r.headers.get("cf-ray")):
            # Cloudflare 硬阻断对浏览器同样拒绝：换出口 IP 或回源站
            err += "（Cloudflare 阻断该出口 IP，请换代理节点或回源站观看）"
        elif "html" in ctype or head.startswith(("<!doctype", "<html")):
            err += "（上游要求浏览器会话 / 登录，请回源站观看）"
    except Exception as exc:
        err = type(exc).__name__          # 不回显完整地址 / 异常里的查询串
    if not _retried:
        from . import stream_verify
        # 401/403/410 多半是防盗链头缺失或签名过期：先等同源续期（浏览器约 10s），
        # 成功就带着新头 / 新地址自动重试一次——用户不需要手动点重试。
        if not _renewed and allow_failover and bad_status in (401, 403, 410):
            sid = stream_verify.primary_source_id(movie_id)
            if sid and stream_verify.can_renew(sid) and stream_verify.refresh_now(sid, 20):
                alt = _strm_source(movie_id) or target
                if _is_playlist_url(alt):
                    return _serve_playlist(alt, movie_id, False, allow_failover, True)
        if allow_failover:
            alt = stream_verify.playback_failover(movie_id, target, err)
            if alt and alt != target and _is_hls(alt):
                return _serve_playlist(alt, movie_id, True, False)
        else:
            stream_verify.report_failure(movie_id, "播放列表获取失败：%s" % err, switch=False)
    raise HTTPException(502, "播放列表获取失败：%s" % err)


@router.get("/movies/{movie_id}/stream-info")
def stream_info(movie_id: int) -> Dict[str, Any]:
    """播放前判断串流类型，并顺带做一次来源保鲜（过期续期 / 失效自动降级）。

    优先用入库时记录的来源 kind，避免带签名、无 ``.m3u8`` 后缀的地址被误判。
    本地影片没有 movie_sources 记录，行为与改动前完全一致。
    """
    from . import stream_verify
    with db() as conn:
        src = store.movie_play_source(conn, movie_id)
        fresh = stream_verify.ensure_fresh(conn, movie_id)
        primary = None
        if fresh["source_id"]:
            primary = query_one(conn, "SELECT kind FROM movie_sources WHERE id = ?",
                                (fresh["source_id"],))
    if fresh.get("need_refresh"):
        from .config import load_config
        if (load_config().get("stream") or {}).get("auto_renew", True):
            # 旧地址已过期：有限等待后端重新取到新地址，成功就直接用新地址播；
            # 超时不阻塞（后台任务继续），前端仍按既有逻辑切源 / 提示。
            if stream_verify.refresh_now(fresh["source_id"], wait=6):
                with db() as conn:
                    row = query_one(
                        conn, "SELECT play_url FROM movie_sources WHERE id = ?",
                        (fresh["source_id"],))
                    if row and row["play_url"]:
                        fresh["url"] = str(row["play_url"])
        else:
            stream_verify.schedule_refresh(fresh["source_id"])
    target = fresh["url"] or str((src or {}).get("strm_url") or "")
    if not src and not target:
        raise HTTPException(404, "影片不存在或未入库")
    is_hls = bool(target) and (str((primary or {}).get("kind") or "") == "hls"
                               or _is_hls(target))
    # HLS 可选「浏览器直连」：源站对服务端请求做人机校验、但浏览器能过时用。
    # direct_url 是带签名的原始地址，只在开关开启时返回，不写日志、不在 UI 展示。
    from .config import load_config
    hls_direct = bool(is_hls and target
                      and (load_config().get("stream") or {}).get("hls_direct"))
    return {"stream": bool(target), "hls": is_hls,
            "hls_direct": hls_direct,
            "direct_url": target if hls_direct else "",
            "source_id": fresh["source_id"], "stale": fresh["stale"],
            # 正在后台重新获取播放地址：前端据此显示「正在获取播放地址」并自动重试
            "renewing": bool(fresh["source_id"]
                             and stream_verify.is_refreshing(fresh["source_id"]))}


@router.get("/strm/hls/{movie_id}")
def strm_hls(movie_id: int):
    """HLS 播放列表（已改写成同源分片地址，供 hls.js 使用）。"""
    target = _strm_source(movie_id)
    if not target or not _is_playlist_url(target):
        raise HTTPException(404, "该影片不是 HLS 串流")
    return _serve_playlist(target, movie_id)


@router.get("/strm/cache/{movie_id}")
def strm_cache_progress(movie_id: int) -> Dict[str, Any]:
    """分片缓存进度：已缓存的片内时间区间（秒），播放器进度条据此画「已缓存」段。

    纯内存读取，不触发任何网络请求；没有播放列表记录时 ``ranges`` 为空。
    """
    from . import stream_cache
    return stream_cache.progress(movie_id)


@router.get("/strm/cache-stats")
def strm_cache_stats() -> Dict[str, Any]:
    """分片缓存的规模：内存条数 / 磁盘文件数与占用 / 两层上限（设置页展示用）。"""
    from . import stream_cache
    return stream_cache.stats()


@router.post("/strm/cache-clear")
def strm_cache_clear() -> Dict[str, Any]:
    """清空分片缓存（内存 + 磁盘）：把磁盘上限调小、或想立刻收回空间时用。"""
    from . import stream_cache
    return {"ok": True, "removed": stream_cache.clear()}


@router.post("/strm/prefetch/{movie_id}")
def strm_idle_prefetch(movie_id: int,
                       payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """暂停时告知服务端「从当前位置往后预下」，恢复播放时取消。

    前端在 ``pause`` 时带 ``paused=true``、``position``、``source_id`` 调用；
    恢复播放 / 关闭播放器时带 ``paused=false``。这里只做参数转换，下载全在
    ``stream_cache`` 的独立线程池里跑，接口本身立即返回。
    """
    from . import stream_cache
    if not bool(payload.get("paused", True)):
        return stream_cache.stop_idle(movie_id, "resumed")
    try:
        position = max(0.0, float(payload.get("position") or 0))
    except (TypeError, ValueError):
        position = 0.0
    target = _strm_source(movie_id)
    return stream_cache.start_idle(
        movie_id, position, str(payload.get("source_id") or ""),
        _strm_headers(target, movie_id), _strm_proxies(target))


@router.get("/strm/prefetch/{movie_id}")
def strm_idle_prefetch_state(movie_id: int) -> Dict[str, Any]:
    """空闲预取状态：是否在跑、已下多少秒 / 多少段、为什么停的。"""
    from . import stream_cache
    return stream_cache.idle_status(movie_id)


@router.get("/strm/seg/{movie_id}/{name}")
def strm_seg(movie_id: int, name: str, t: str, request: Request):
    """转发放行过的分片（token 由服务端生成，避免任意 URL 代理）。"""
    with _STRM_LOCK:
        item = _STRM_SEG.get(t)
    if not item or item[0] != movie_id or item[2] < time.time():
        raise HTTPException(404, "分片地址已失效，请重新播放")
    url = item[1]
    # 只有真正的子播放列表才需要再改写；分片 / AES 密钥必须原样转发。
    # 这里曾用 is_hls_url（路径含 /hls/ 即判 HLS），把 /hls/ 目录下的
    # .ts 分片与密钥也当 playlist 改写，播放器拿到坏数据 → 黑屏。
    if _is_playlist_url(url):
        return _serve_playlist(url, movie_id, allow_failover=False)
    return _proxy_upstream(url, request, movie_id)


@router.get("/stream/{movie_id}")
def stream_movie(movie_id: int, request: Request):
    """流式播放主视频文件（支持 Range 断点续传）。

    * 普通文件：直接返回（必要时用「播放兼容层」重封装后的 MP4）；
    * ``.strm``：302 直连目标地址；``stream.strm_proxy`` / ``?proxy=1`` 时改走代理；
      HLS 由前端改用 ``/api/strm/hls/{id}``。
    """
    with db() as conn:
        src = store.movie_play_source(conn, movie_id)
    if not _source_exists(src):
        raise HTTPException(status_code=404, detail="视频文件不存在或未入库")

    target = src["strm_url"]
    if target:
        if _is_hls(target):
            raise HTTPException(status_code=409, detail="HLS 串流请改用 /api/strm/hls/%d" % movie_id)
        if bool(_stream_cfg().get("strm_proxy")) or str(request.query_params.get("proxy") or "") in ("1", "true"):
            return _proxy_upstream(target, request, movie_id)
        return RedirectResponse(target, status_code=302)

    path = src["path"]
    from . import remux as remux_mod
    if remux_mod.is_ready(movie_id, path):
        path = str(remux_mod.remuxed_path(movie_id))
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    media = {"mp4": "video/mp4", "webm": "video/webm", "ogg": "video/ogg",
             "mov": "video/quicktime", "mkv": "video/x-matroska", "avi": "video/x-msvideo",
             "m4v": "video/mp4", "ts": "video/mp2t", "flv": "video/x-flv"}.get(
        ext, "application/octet-stream")
    return FileResponse(path, media_type=media, filename=os.path.basename(path))


@router.get("/movies/{movie_id}/playback-info")
def playback_info(movie_id: int) -> Dict[str, Any]:
    """播放兼容性信息：能否直接播、是否值得重封装、当前准备进度。

    前端在网页播放失败时调用，据此决定「重封装后再试」还是「改用系统播放器」。
    """
    cfg = load_config(refresh=True)
    with db() as conn:
        src = store.movie_play_source(conn, movie_id)
    if not _source_exists(src):
        raise HTTPException(404, "视频文件不存在或未入库")
    # 网络串流：没有本地文件可分析，也不能重封装，直接告诉前端走直连 / HLS
    if src["strm_url"]:
        return {
            "stream": True,
            "hls": _is_hls(src["strm_url"]),
            "strm": True,
            "auto_remux": False,
            "prepared": False,
            "status": "ready",
            "percent": 100,
            "message": "网络串流",
            "formats": [], "ext": "strm", "vcodec": "", "acodec": "", "duration": 0,
        }
    path = src["path"]
    from . import remux as remux_mod
    st = remux_mod.status(movie_id)
    return {
        "stream": False,
        "hls": False,
        "strm": False,
        "auto_remux": bool((cfg.get("stream") or {}).get("auto_remux", True)),
        "prepared": remux_mod.is_ready(movie_id, path),
        "status": st.get("status"),
        "percent": st.get("percent", 0),
        "message": st.get("message", ""),
        **remux_mod.analyze(path, cfg),
    }


@router.post("/movies/{movie_id}/prepare-stream")
def prepare_stream(movie_id: int) -> Dict[str, Any]:
    """启动「重封装为 MP4」（异步、零重编码），返回当前进度。"""
    cfg = load_config(refresh=True)
    if not bool((cfg.get("stream") or {}).get("auto_remux", True)):
        raise HTTPException(400, "播放兼容层未启用")
    with db() as conn:
        src = store.movie_play_source(conn, movie_id)
    if not _source_exists(src):
        raise HTTPException(404, "视频文件不存在或未入库")
    if src["strm_url"]:
        raise HTTPException(400, "网络串流无需重封装")
    path = src["path"]
    from . import remux as remux_mod
    if remux_mod.is_ready(movie_id, path):
        return {"ok": True, "status": "done", "percent": 100, "message": "已就绪"}
    info = remux_mod.analyze(path, cfg)
    if not info.get("remuxable"):
        return {"ok": False, "status": "unsupported",
                "message": info.get("reason") or "该片需要转码，建议用系统播放器"}
    return {"ok": True, **remux_mod.start(movie_id, path, cfg)}


@router.get("/movies/{movie_id}/prepare-stream/status")
def prepare_stream_status(movie_id: int) -> Dict[str, Any]:
    """查询重封装进度（前端轮询）。"""
    with db() as conn:
        path = store.movie_primary_file(conn, movie_id)
    from . import remux as remux_mod
    st = remux_mod.status(movie_id)
    if path and remux_mod.is_ready(movie_id, path) and st.get("status") != "running":
        return {"status": "done", "percent": 100, "message": st.get("message") or "已就绪"}
    return st


@router.get("/stream-cache")
def stream_cache_stats() -> Dict[str, Any]:
    """重封装缓存占用（供设置页展示）。"""
    from . import remux as remux_mod
    return remux_mod.cache_stats()


@router.post("/stream-cache/clear")
def stream_cache_clear() -> Dict[str, Any]:
    """清空重封装缓存（可随时重建，只是下次播放要再等一次重封装）。"""
    from . import remux as remux_mod
    return {"ok": True, "removed": remux_mod.clear_cache()}


@router.get("/export/csv")
def export_csv() -> StreamingResponse:
    with db() as conn:
        rows = store.search_movies(conn, {"page": 1, "page_size": 100000})["items"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["番号", "标题", "女优", "类型", "厂商", "系列", "发行日期",
                     "时长", "评分", "字幕", "无码", "大小(GB)", "目录"])
    for r in rows:
        writer.writerow([
            r["display_code"], r["title"], " / ".join(r["actresses"]), " / ".join(r["genres"]),
            r["studio"], r["series"], r["release_date"], r["runtime"], r["rating"],
            "是" if r["subtitle"] else "", "是" if r["uncensored"] else "",
            round((r["size"] or 0) / 1024 ** 3, 2), r["folder"],
        ])
    data = "\ufeff" + buf.getvalue()
    return StreamingResponse(
        iter([data]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="av-museum.csv"'},
    )


# ------------------------------------------------------------------ 配置/文件浏览


def _session_or_token(request: Request) -> bool:
    """本次请求是否由「登录会话」或「访问令牌」认证（API Key 不算）。

    用于二维码这类「可以生成一次性凭据、但不交出长期令牌」的能力；
    访问保护关闭时一切本就公开，直接放行。
    """
    server = load_config().get("server") or {}
    if not bool(server.get("token_required", True)):
        return True
    return request.scope.get("avm_auth_type") in ("session", "token")


def _verify_credential(request: Request, payload: Dict[str, Any], action: str) -> None:
    """再次校验访问令牌（查看 / 更换令牌前的确认步骤），带失败限速与审计。

    存在的意义：会话被劫持（手机借人、浏览器同步）时，攻击者拿不到长期令牌，
    「踢设备 / 换令牌」这两个止血手段才有效。
    """
    from . import auth
    server = load_config().get("server") or {}
    ip = auth.client_ip(request.scope, server.get("trusted_proxies") or ["127.0.0.1", "::1"])
    ua = request.headers.get("user-agent", "")
    max_fails = int(server.get("login_max_fails") or 0)
    block_min = int(server.get("login_block_minutes") or 0)
    until = auth.blocked_until(ip, max_fails, block_min)
    now = time.time()
    if until > now:
        auth.audit(action, ip, ua, "处于封禁期，拒绝确认", ok=False)
        raise HTTPException(429, "尝试次数过多，请 %d 分钟后再试" % (int((until - now) // 60) + 1))
    credential = str((payload or {}).get("token") or "").strip()
    expected = current_access_token()
    if not expected or credential != expected:
        n = auth.record_fail(ip)
        auth.audit(action, ip, ua, "令牌确认失败（第 %d 次）" % n, ok=False)
        raise HTTPException(401, "访问令牌不正确")
    auth.clear_fails(ip)


@router.get("/config")
def get_config() -> Dict[str, Any]:
    # 统一走 config.public_config()：凭据剥离规则只维护一份，AI 助手的
    # settings_search 也复用同一份脱敏结果。
    return public_config(load_config(refresh=True))


@router.put("/config")
def put_config(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    # emby.api_key 不下发前端，前端保存设置时带回来的是空串 = 「没有修改」，
    # 直接落盘会把用户已填的 Key 抹掉，这里显式剔除。
    emby_patch = payload.get("emby")
    if isinstance(emby_patch, dict) and not str(emby_patch.get("api_key") or "").strip():
        emby_patch.pop("api_key", None)
    # metatube.token 同理：不下发前端，空串 = 没有修改
    mt_patch = payload.get("metatube")
    if isinstance(mt_patch, dict) and not str(mt_patch.get("token") or "").strip():
        mt_patch.pop("token", None)
    # 同理：ai.api_key 与模型条目里的 api_key 缺省 = 「没有修改」。
    # 模型列表是整体替换的，若条目里没有 api_key，按 name 沿用已保存的密钥，
    # 避免「把整份配置 PUT 回来」这种调用把密钥抹掉。
    ai_patch = payload.get("ai")
    if isinstance(ai_patch, dict):
        if not str(ai_patch.get("api_key") or "").strip():
            ai_patch.pop("api_key", None)
        models = ai_patch.get("models")
        if isinstance(models, list) and models:
            saved = {
                str(m.get("name") or ""): m.get("api_key")
                for m in ((load_config().get("ai") or {}).get("models") or [])
                if isinstance(m, dict)
            }
            for m in models:
                if not isinstance(m, dict):
                    continue
                if str(m.get("api_key") or "").strip():
                    continue
                keep = saved.get(str(m.get("name") or ""))
                if keep:
                    m["api_key"] = keep
                else:
                    m.pop("api_key", None)
    # 字幕源凭据同样不下发前端：空串 = 没改；自定义源的 headers 可能含密钥，
    # 按 name 沿用已保存的值，避免「把整份配置 PUT 回来」把密钥抹掉。
    sub_patch = payload.get("subtitles")
    if isinstance(sub_patch, dict):
        for field in ("opensubtitles_key", "assrt_token"):
            if not str(sub_patch.get(field) or "").strip():
                sub_patch.pop(field, None)
        customs = sub_patch.get("custom_sources")
        if isinstance(customs, list) and customs:
            saved = {
                str(s.get("name") or ""): s.get("headers")
                for s in ((load_config().get("subtitles") or {}).get("custom_sources") or [])
                if isinstance(s, dict)
            }
            for s in customs:
                if not isinstance(s, dict):
                    continue
                keep = saved.get(str(s.get("name") or ""))
                if keep and not (s.get("headers") or {}):
                    s["headers"] = keep
                elif not s.get("headers"):
                    s.pop("headers", None)
    # 异地备份目标密码同样不下发前端：留空 = 没改，按 id 沿用已保存的密码
    bk_patch = payload.get("backup")
    if isinstance(bk_patch, dict):
        dests = bk_patch.get("destinations")
        if isinstance(dests, list):
            saved = {
                str(d.get("id") or ""): d.get("password")
                for d in ((load_config().get("backup") or {}).get("destinations") or [])
                if isinstance(d, dict)
            }
            for d in dests:
                if not isinstance(d, dict) or str(d.get("password") or "").strip():
                    continue
                keep = saved.get(str(d.get("id") or ""))
                if keep:
                    d["password"] = keep
                else:
                    d.pop("password", None)
    result = update_config(payload)
    # 额外请求头是「整体替换」的字典：deep merge 会把 {} 当成没改动，
    # 导致删掉的请求头依然生效（例如旧的自定义 Referer 覆盖系统 Referer）。
    stream_patch = payload.get("stream")
    if isinstance(stream_patch, dict) and "strm_extra_headers" in stream_patch:
        from .config import save_config
        extra = stream_patch.get("strm_extra_headers")
        merged = dict(result)
        merged_stream = dict(merged.get("stream") or {})
        merged_stream["strm_extra_headers"] = extra if isinstance(extra, dict) else {}
        merged["stream"] = merged_stream
        result = save_config(merged)
    return result


def _lan_addresses() -> List[str]:
    """返回本机所有非回环 IPv4 地址（供局域网访问展示）。"""
    addrs: List[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            if info[0] == socket.AF_INET:
                ip = info[4][0]
                if ip and not ip.startswith("127.") and ip not in addrs:
                    addrs.append(ip)
    except Exception:
        pass
    # 兜底：UDP 探测本机对外 IP
    if not addrs:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                addrs.append(ip)
        except Exception:
            pass
        finally:
            s.close()
    # 排序：把大概率是虚拟化/容器网桥的网段（172.16/12、链路本地 169.254）排到最后，
    # 让真正的局域网地址（如 192.168.x / 10.x / 143.168.x 等）排在前面，二维码默认更可能正确。
    def _rank(ip: str) -> int:
        if ip.startswith("169.254."):
            return 2
        if ip.startswith("172."):
            oct2 = ip.split(".")[1]
            if oct2.isdigit() and 16 <= int(oct2) <= 31:
                return 2
        return 0
    return sorted(addrs, key=_rank)


# ------------------------------------------------------------------ 访问地址推断
# 容器经端口映射后，进程内只看得到容器网段地址（如 172.18.0.2），而请求头
# Host / X-Forwarded-Host 里带着「用户实际访问用的地址」，用它展示和生成二维码
# 比探测网卡可靠得多。注意：请求头可被客户端伪造，因此这里的结果**只用于展示**，
# 绝不参与任何鉴权判定（鉴权统一走 client_ip + 会话/令牌）。
_HOST_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-:[]")


def _clean_host(raw: str) -> str:
    """只接受形如 host[:port] / [IPv6]:port 的值，其它一律视为无效。"""
    val = (raw or "").strip()
    if not val or len(val) > 260:
        return ""
    for ch in val:
        if ch not in _HOST_CHARS:
            return ""
    return val


def _is_loopback_host(host: str) -> bool:
    low = (host or "").lower()
    return low.startswith(("127.", "localhost", "[::1]", "0.0.0.0"))


def _is_loopback_base(url: str) -> bool:
    return _is_loopback_host((url or "").split("://", 1)[-1].split("/", 1)[0])


def _request_host(request: Request) -> str:
    h = request.headers
    raw = (h.get("x-forwarded-host") or "").split(",")[0] or (h.get("host") or "")
    return _clean_host(raw)


def _request_scheme(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto if proto in ("http", "https") else (request.url.scheme or "http")


def _display_base(request: Request, port: int) -> str:
    """推断「当前访问地址」，规范成 scheme://host[:port]/ 形式（仅用于展示）。

    优先级：server.public_url / AVM_PUBLIC_URL → 请求头 Host（非回环）
    → 本机探测到的局域网 IP → 127.0.0.1。
    """
    public = public_base_url()
    if public:
        return public + "/"
    host = _request_host(request)
    if host and not _is_loopback_host(host):
        return f"{_request_scheme(request)}://{host}/"
    lan = _lan_addresses()
    return f"http://{lan[0] if lan else '127.0.0.1'}:{port}/"


def _qr_base(addr: str, request: Request, port: int) -> str:
    """把 addr / 推断结果归一化为 scheme://host[:port]/path/（丢弃 query）。"""
    raw = (addr or "").strip()
    if not raw:
        return _display_base(request, port)
    if not raw.lower().startswith(("http://", "https://")):
        raw = "http://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return _display_base(request, port)
    host = _clean_host(parts.netloc)
    if not host:
        return _display_base(request, port)
    if host.startswith("["):
        if host.endswith("]"):
            host = host + ":%d" % port
    elif ":" not in host:
        host = host + ":%d" % port
    path = parts.path or "/"
    if not path.endswith("/"):
        path += "/"
    return urlunsplit((parts.scheme or "http", host, path, "", ""))


def _qr_allowed(request: Request) -> bool:
    """能否生成二维码：会话 / 令牌即可（API Key 不行）。

    二维码里装的是一次性短链（默认 5 分钟、用一次失效），不含长期令牌；
    单一令牌模型下不再按来源 IP 区分，容器 / 手机 / 本机一视同仁。
    """
    return _session_or_token(request)


def _build_date() -> str:
    """返回编译/构建日期。

    - 若 BUILD_DATE 已被打包脚本改写为真实构建日期则直接使用；
    - 否则（源码直接运行）回退到本文件最近修改日期，作为"代码编译日期"。
    """
    import datetime as _dt
    default_placeholder = "2026-08-16"
    if BUILD_DATE and BUILD_DATE != default_placeholder:
        return BUILD_DATE
    try:
        mtime = os.path.getmtime(__file__)
        return _dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
    except Exception:
        return BUILD_DATE


@router.get("/server/info")
def server_info(request: Request) -> Dict[str, Any]:
    """返回监听信息与访问令牌（供前端设置页展示）。

    单一令牌模型：不再按来源 IP 区分本机 / 远程。持有会话或令牌即可看到完整值
    （手机上也一样），只有事务 API Key 这类低权限机器凭据只给掩码。
    """
    from . import auth
    from .config import ensure_access_token, mask_token
    cfg = load_config(refresh=True)
    server = cfg.get("server") or {}
    host = server.get("host", "127.0.0.1")
    port = server.get("port", 8770)
    tok = ensure_access_token()
    ip = auth.client_ip(request.scope, server.get("trusted_proxies") or ["127.0.0.1", "::1"])
    local_url = f"http://127.0.0.1:{port}/"
    public = public_base_url()
    # 访问地址：优先用请求头 / 对外地址推断（容器与反代场景才准确）；
    # 本机用回环地址打开时再回退到探测到的局域网网卡。
    base = _display_base(request, port)
    if _is_loopback_base(base):
        lan = _lan_addresses()
        extra = [f"http://{addr}:{port}/" for addr in lan]
    else:
        lan = []          # 已有准确地址，容器网段之类的探测结果不再展示
        extra = [base]
    # 地址列表只给地址：令牌不再拼进 URL（会进浏览器历史 / 转发记录），
    # 手机端用设置页二维码（一次性短链）登录一次即可。
    urls = [local_url] + extra
    return {
        "host": host,
        "port": port,
        # 完整令牌不再随本接口下发：前端点「显示」时另调 reveal-token（需再输令牌确认）
        "access_token": mask_token(tok),
        "token_masked": True,
        # 令牌由环境变量固定时，页面上的「修改 / 重置」无效，需要改编排后重启
        "token_env_locked": bool(os.environ.get("AVM_ACCESS_TOKEN", "").strip()),
        "token_required": bool(server.get("token_required", True)),
        "session_idle_days": int(server.get("session_idle_days", 7) or 0),
        "session_abs_days": int(server.get("session_abs_days", 30) or 0),
        "session_persist": bool(server.get("session_persist")),
        "client_ip": ip,
        "lan_addresses": lan,
        "access_urls": urls,
        "local_url": local_url,
        # 对外地址（AVM_PUBLIC_URL / server.public_url），未配置时为 ""
        "public_url": public,
        "in_container": IN_CONTAINER,
        # 能否生成二维码（本机 / 已登录会话 / 关闭远程验证）。
        # 二维码里是一次性短链，容器内也可用；前端据此决定显示二维码还是提示。
        "qr_available": _qr_allowed(request),
        "app_version": APP_VERSION,
        "build_date": _build_date(),
        "update_feed": server.get("update_feed", ""),
        # 容器 / 无桌面环境下「用系统播放器」「在文件夹中显示」不可用，
        # 前端据此隐藏按钮（Docker 镜像会设置 AVM_CONTAINER=1）。
        "capabilities": {
            "external_player": not os.environ.get("AVM_CONTAINER"),
            "reveal_folder": not os.environ.get("AVM_CONTAINER"),
        },
    }


def _parse_version(v: str) -> List[int]:
    """把 '1.9.0' 之类版本号解析为可比大小的整数元组（忽略非数字尾）。"""
    out: List[int] = []
    for part in str(v or "").split("."):
        num = ""
        for ch in part:
            if ch.isdigit():
                num += ch
            else:
                break
        out.append(int(num) if num else 0)
    return out


def _newer(ver: str, base: str) -> bool:
    """ver 是否比 base 更新（按数字段逐个比较）。"""
    a, b = _parse_version(ver), _parse_version(base)
    n = max(len(a), len(b))
    a += [0] * (n - len(a))
    b += [0] * (n - len(b))
    return a > b


@router.get("/server/check-update")
def check_update(channel: str = Query("stable")) -> Dict[str, Any]:
    """检查是否有新版本。

    从配置 server.update_feed 指向的版本清单读取最新版本信息，与当前版本比较。
    两种来源自动识别：
      1) GitHub Releases API（如 https://api.github.com/repos/owner/repo/releases/latest）：
         解析 tag_name(版本，自动去 v 前缀) / html_url(发布页) / body(更新说明) /
         published_at(日期)。发版即在 git 打 tag 并创建 Release 即可生效。
      2) 自建版本清单 JSON：{"version": "1.9.1", "channel": "stable",
         "download_url": "...", "released": "2026-08-15", "notes": "..."}
    若未配置 feed 或拉取失败，则仅返回当前版本（update_available=False）。
    """
    cfg = load_config(refresh=True)
    feed_url = (cfg.get("server", {}).get("update_feed") or "").strip()
    result: Dict[str, Any] = {
        "current": APP_VERSION,
        "channel": channel,
        "update_available": False,
        "latest": APP_VERSION,
        "download_url": "",
        "asset_url": "",
        "asset_name": "",
        "asset_size": 0,
        "released": "",
        "notes": "",
        "error": "",
    }
    if not feed_url:
        result["error"] = "未配置更新源 (server.update_feed)"
        return result
    try:
        import requests
        from .proxy import proxies_for
        headers = {"User-Agent": "AVM-update-check"}
        # 候选源：GitHub 公共加速镜像优先（墙内更稳），原始 API 兜底
        candidates = []
        if "api.github.com" in feed_url:
            for mirror in ("https://ghfast.top", "https://gh-proxy.com", "https://mirror.ghproxy.com"):
                candidates.append(feed_url.replace("https://api.github.com", f"{mirror}/https://api.github.com"))
        candidates.append(feed_url)

        def _valid(j) -> bool:
            # 403/限流会返回 {"message":..., "documentation_url":...} 而非版本数据
            return isinstance(j, dict) and (j.get("tag_name") or j.get("version"))

        last_err = ""
        feed = None
        for url in candidates:
            try:
                resp = requests.get(url, timeout=12, headers=headers,
                                    proxies=proxies_for(url))
                resp.raise_for_status()
                data = resp.json()
                if _valid(data):
                    feed = data
                    break
                last_err = f"响应不含版本信息（可能限流/403）：{str(data)[:120]}"
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
                continue
        if feed is None:
            result["error"] = f"无法获取更新信息：{last_err}"
            return result

        latest = ""
        download_url = ""
        released = ""
        notes = ""
        feed_channel = channel
        if isinstance(feed, dict) and feed.get("tag_name"):
            # GitHub Releases 结构
            tag = str(feed.get("tag_name") or "")
            latest = tag[1:] if tag.startswith("v") or tag.startswith("V") else tag
            download_url = feed.get("html_url") or ""
            # 应用内更新用：找 Release 里的 Windows exe 资产
            for asset in (feed.get("assets") or []):
                if not isinstance(asset, dict):
                    continue
                if str(asset.get("name") or "").lower().endswith(".exe"):
                    result["asset_url"] = asset.get("browser_download_url") or ""
                    result["asset_name"] = asset.get("name") or ""
                    result["asset_size"] = int(asset.get("size") or 0)
                    break
            notes = feed.get("body") or ""
            published = feed.get("published_at") or feed.get("created_at") or ""
            if published:
                released = published[:10]  # 取 YYYY-MM-DD
            prerelease = feed.get("prerelease", False)
            draft = feed.get("draft", False)
            if prerelease or draft:
                feed_channel = "beta"  # 预发布/草稿不参与 stable 更新判定
        else:
            # 通用版本清单 JSON
            latest = str(feed.get("version") or APP_VERSION)
            download_url = feed.get("download_url", "")
            released = feed.get("released", "")
            notes = feed.get("notes", "")
            feed_channel = feed.get("channel", channel)

        result["latest"] = latest or APP_VERSION
        result["download_url"] = download_url
        result["released"] = released
        result["notes"] = notes
        if feed_channel == channel and _newer(latest, APP_VERSION):
            result["update_available"] = True
    except Exception as e:  # noqa: BLE001
        result["error"] = f"无法获取更新信息：{e}"
    return result


# ------------------------------------------------------------------ 应用内更新（仅打包版 exe）
_UPDATE_JOB: Dict[str, Any] = {"running": False, "percent": 0, "message": "",
                               "error": "", "ready": False, "version": ""}
_UPDATE_LOCK = threading.Lock()


@router.get("/server/apply-update/status")
def apply_update_status() -> Dict[str, Any]:
    with _UPDATE_LOCK:
        return dict(_UPDATE_JOB)


def _apply_update_run(url: str, latest: str) -> None:
    """下载新 exe → 替换当前 exe → 拉起新进程并退出。"""
    import shutil as _shutil
    from .proxy import proxies_for
    try:
        exe = sys.executable
        tmp = Path(tempfile.gettempdir()) / ("AVM-update-%s.exe" % (latest or "new"))
        with requests.get(url, stream=True, timeout=60, proxies=proxies_for(url),
                          headers={"User-Agent": "AVM-updater"}) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(256 * 1024):
                    if not chunk:
                        continue
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        with _UPDATE_LOCK:
                            _UPDATE_JOB["percent"] = min(95, int(done * 100 / total))
                            _UPDATE_JOB["message"] = "下载中 %d / %d MB" % (
                                done // 1048576, max(1, total // 1048576))
        if not tmp.exists() or tmp.stat().st_size < 5 * 1024 * 1024:
            raise RuntimeError("下载文件不完整")
        old = exe + ".old"
        try:
            if os.path.exists(old):
                os.remove(old)
        except OSError:
            pass
        os.replace(exe, old)
        _shutil.move(str(tmp), exe)
        with _UPDATE_LOCK:
            _UPDATE_JOB.update(percent=100, message="更新完成，正在重启…", ready=True, running=False)
        try:
            from . import metatube
            metatube.shutdown()
        except Exception:
            pass
        subprocess.Popen([exe] + list(sys.argv[1:]), close_fds=True)
        os._exit(0)
    except Exception as exc:  # noqa: BLE001
        with _UPDATE_LOCK:
            _UPDATE_JOB.update(running=False, error=str(exc)[:200],
                               message="更新失败：%s" % str(exc)[:160])


@router.post("/server/apply-update")
def apply_update() -> Dict[str, Any]:
    """下载并替换为最新 exe（仅打包版）。源码 / Docker 请按常规方式升级。"""
    if not getattr(sys, "frozen", False):
        raise HTTPException(400, "仅打包版（exe）支持应用内更新，源码 / Docker 请按常规方式升级")
    with _UPDATE_LOCK:
        if _UPDATE_JOB.get("running"):
            return {"ok": True, **dict(_UPDATE_JOB)}
    info = check_update("stable")
    if not info.get("update_available"):
        raise HTTPException(400, "当前已是最新版本")
    asset_url = str(info.get("asset_url") or "")
    if not asset_url:
        raise HTTPException(400, "更新源没有提供 exe 下载地址")
    with _UPDATE_LOCK:
        _UPDATE_JOB.update(running=True, percent=0, message="开始下载…", error="",
                           ready=False, version=str(info.get("latest") or ""))
    submit_task(_apply_update_run, asset_url, str(info.get("latest") or ""))
    return {"ok": True, **apply_update_status()}


# ------------------------------------------------------------------ 桌面集成（托盘 / 开机自启）
@router.get("/server/desktop")
def get_desktop() -> Dict[str, Any]:
    from . import logs, tray
    return {
        "tray_supported": tray.tray_supported(),
        "tray_running": tray.active(),
        "autostart_supported": tray.autostart_supported(),
        "autostart": tray.autostart_enabled(),
        "self_update": bool(getattr(sys, "frozen", False)),
        "log_dir": str(logs.logs_dir()) if getattr(sys, "frozen", False) else "",
    }


@router.post("/server/desktop")
def set_desktop(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    from . import tray
    if "autostart" in payload:
        if not tray.autostart_supported():
            raise HTTPException(400, "开机自启仅在 Windows 打包版可用")
        if not tray.set_autostart(bool(payload.get("autostart"))):
            raise HTTPException(500, "写入开机自启设置失败")
    return get_desktop()


@router.post("/server/shutdown")
def shutdown_server(request: Request) -> Dict[str, Any]:
    """退出服务（仅打包版桌面程序）。

    无控制台后没有「关窗口」这条路，网页设置页的「退出服务」按钮是托盘的兜底：
    托盘异常或被关掉时仍能停掉后台服务。只允许本机发起的已登录请求。
    """
    if not getattr(sys, "frozen", False):
        raise HTTPException(400, "仅打包版（exe）支持网页退出服务；源码 / Docker 请用 Ctrl+C 或 docker stop")
    client = (request.client.host if request.client else "") or ""
    if client not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "只允许从本机退出服务")
    from . import tray
    threading.Timer(0.4, tray.quit_app).start()
    return {"ok": True, "message": "服务正在退出"}


@router.get("/server/qr")
def server_qr(request: Request, addr: str = "", size: int = 220) -> Response:
    """生成访问二维码（一次性短链，默认 5 分钟、用一次即失效），返回 PNG。

    addr 可为空（按请求头 / 对外地址自动推断）、主机名/IP，或完整 URL；
    其中的查询参数（例如 access_urls 里的 ?token=）会被丢弃，统一改写成
    ``?c=<一次性 code>`` —— 二维码里不再出现长期令牌。

    安全：二维码里只有一次性凭据；持有会话 / 令牌即可生成（与能否读取完整令牌
    同一判定），容器 / 手机 / 本机一视同仁。
    """
    from . import auth
    if not _qr_allowed(request):
        server = load_config().get("server") or {}
        ip = auth.client_ip(request.scope, server.get("trusted_proxies") or ["127.0.0.1", "::1"])
        auth.audit("deny", ip, request.headers.get("user-agent", ""), "未登录请求生成二维码", ok=False)
        raise HTTPException(403, "需要本机访问或已登录会话才能生成二维码")

    cfg = load_config(refresh=True)
    port = int((cfg.get("server") or {}).get("port") or 8770)
    base = _qr_base(addr, request, port)
    text = f"{base}?c={auth.new_login_link()}"

    import qrcode
    qr = qrcode.QRCode(box_size=8, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#111", back_color="#fff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    # X-QR-URL 便于抓包 / 自动化核对（同一张图里已经含着这个 URL，不算额外泄漏）；
    # 一次性 + 短有效期，且需要已登录才能取。
    return Response(content=buf.getvalue(), media_type="image/png",
                    headers={"X-QR-URL": text, "Cache-Control": "no-store"})


@router.post("/server/reveal-token")
def reveal_token(request: Request, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """查看完整访问令牌：必须再输一次当前令牌。

    这样即使会话被劫持（借出的手机、同步了 Cookie 的浏览器），攻击者也拿不到
    长期令牌；「退出全部设备」与「更换令牌」这两条止血路径才真正有效。
    """
    from . import auth
    _verify_credential(request, payload, "reveal-token")
    server = load_config().get("server") or {}
    ip = auth.client_ip(request.scope, server.get("trusted_proxies") or ["127.0.0.1", "::1"])
    auth.audit("reveal-token", ip, request.headers.get("user-agent", ""), "已查看完整访问令牌", ok=True)
    return {"token": current_access_token()}


@router.post("/server/reset-token")
def reset_token(request: Request, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """更换访问令牌：需再输一次当前令牌；换新后**吊销全部会话**（所有设备重新登录）。"""
    from . import auth
    from .config import ensure_access_token
    if os.environ.get("AVM_ACCESS_TOKEN", "").strip():
        raise HTTPException(
            409,
            "访问令牌由环境变量 AVM_ACCESS_TOKEN 固定，请在编排 / 启动参数里修改后重启",
        )
    _verify_credential(request, payload, "reset-token")
    update_config({"server": {"access_token": ""}})
    tok = ensure_access_token()
    n = auth.drop_all()
    # 令牌换了，旧令牌换来的「记住此设备」也必须一起失效
    devices = auth.drop_all_trust()
    server = load_config().get("server") or {}
    ip = auth.client_ip(request.scope, server.get("trusted_proxies") or ["127.0.0.1", "::1"])
    auth.audit("reset-token", ip, request.headers.get("user-agent", ""),
               "已更换访问令牌并吊销 %d 个会话 / %d 台受信设备" % (n, devices), ok=True)
    return {"access_token": tok, "revoked_sessions": n, "revoked_devices": devices}


@router.get("/fs/mounts")
def fs_mounts() -> Dict[str, Any]:
    """列出容器内可见的「外部挂载目录」，供媒体库路径选择。

    容器里只有挂载进来的目录才会出现影片，但用户并不知道 compose 里挂到了哪。
    `/proc/self/mountinfo` 的第 4 列是**挂载源**（Docker Desktop 下形如
    `/d/迅雷下载`），第 5 列是容器内挂载点，据此可以列出「宿主机 X → 容器 Y」。

    过滤掉 /proc /sys /dev /etc /run /data /app 等系统与应用自身的挂载。
    """
    skip = ("/proc", "/sys", "/dev", "/etc", "/run", "/var/lib/docker", "/data", "/app", "/tmp", "/srv")
    items: List[Dict[str, str]] = []
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split(" - ")
                if len(parts) != 2:
                    continue
                left = parts[0].split()
                right = parts[1].split()
                if len(left) < 5 or not right:
                    continue
                root, target = left[3], left[4]
                if target == "/" or target.startswith(skip):
                    continue
                items.append({"target": target, "root": root, "fstype": right[0]})
    except Exception:
        pass
    items.sort(key=lambda x: x["target"])
    return {"in_container": IN_CONTAINER, "items": items}


@router.get("/fs/list")
def fs_list(path: str = Query("")) -> Dict[str, Any]:
    """给设置页做目录选择用。path 为空时返回盘符 / 根目录。"""
    if not path:
        roots: List[Dict[str, str]] = []
        if platform.system() == "Windows":
            for letter in string.ascii_uppercase:
                drive = f"{letter}:\\"
                if os.path.exists(drive):
                    roots.append({"name": drive, "path": drive})
        else:
            roots.append({"name": "/", "path": "/"})
        home = str(Path.home())
        roots.append({"name": f"用户目录 ({home})", "path": home})
        return {"path": "", "parent": None, "dirs": roots}

    p = Path(path)
    if not p.is_dir():
        raise HTTPException(400, "目录不存在")
    dirs = []
    try:
        for child in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            if child.is_dir() and not child.name.startswith("."):
                dirs.append({"name": child.name, "path": str(child)})
    except PermissionError:
        raise HTTPException(403, "无权访问该目录")
    return {"path": str(p), "parent": str(p.parent) if p.parent != p else None, "dirs": dirs}


# ------------------------------------------------------------------ 发现与片单


@router.get("/movies/{movie_id}/similar")
def get_similar(movie_id: int, limit: int = 12) -> Dict[str, Any]:
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(404, "影片不存在")
        return store.similar_movies(conn, movie_id, limit)


@router.put("/movies/{movie_id}/progress")
def put_progress(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    position = float(payload.get("position", 0) or 0)
    duration = float(payload.get("duration", 0) or 0)
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(404, "影片不存在")
        store.set_watch_progress(conn, movie_id, position, duration)
    return {"ok": True, "position": position, "duration": duration}


@router.get("/continue-watching")
def get_continue_watching(limit: int = 20) -> Dict[str, Any]:
    with db() as conn:
        return store.continue_watching(conn, limit)


@router.get("/recent-watch")
def get_recent_watch(page: int = 1, size: int = 60) -> Dict[str, Any]:
    with db() as conn:
        return store.recent_watch(conn, page, size)


@router.delete("/continue-watching")
def clear_continue_watching() -> Dict[str, Any]:
    with db() as conn:
        conn.execute("DELETE FROM watch_progress")
    return {"ok": True}


@router.get("/collections")
def api_list_collections() -> Dict[str, Any]:
    with db() as conn:
        store.ensure_system_collections(conn)
        return {"items": store.list_collections(conn)}


@router.get("/tags")
def api_list_tags() -> Dict[str, Any]:
    with db() as conn:
        return {"items": store.list_tags(conn)}


@router.post("/movies/{movie_id}/tags/ai-promote")
def promote_ai_tags(movie_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """AI 建议转正：新标签以 source='ai' 入库，已有标签只加关联；随后清待定区。"""
    names = payload.get("names") or []
    op_id = uuid.uuid4().hex[:12]
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(status_code=404, detail="影片不存在")
        r = store.promote_ai_tags_batch(
            conn, [{"movie_id": movie_id, "names": names}], op_id)
        r["movie"] = store.movie_detail(conn, movie_id)
        return r


@router.get("/ai/tags/pending")
def ai_tags_pending(limit: int = 100, offset: int = 0) -> Dict[str, Any]:
    """AI 待审阅标签列表：有 tags_ai 的影片 + 已有 / 忽略 / 锁定标签。"""
    with db() as conn:
        return store.ai_tag_pending(conn, limit, offset)


@router.post("/ai/tags/reject")
def ai_tags_reject(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """从待审阅区移除建议，不创建正式标签。"""
    try:
        movie_id = int(payload.get("movie_id") or 0)
    except (TypeError, ValueError):
        movie_id = 0
    if not movie_id:
        raise HTTPException(400, "缺少 movie_id")
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(404, "影片不存在")
        return store.reject_ai_tags(conn, movie_id, payload.get("names") or [])


@router.post("/ai/tags/promote")
def ai_tags_promote(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """批量转正 AI 标签：写入正式关联并记录可撤销的转正日志。"""
    items = payload.get("items") or []
    if not isinstance(items, list) or not items:
        raise HTTPException(400, "items 不能为空")
    op_id = uuid.uuid4().hex[:12]
    with db() as conn:
        return store.promote_ai_tags_batch(conn, items, op_id)


@router.post("/ai/tags/undo")
def ai_tags_undo(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """撤销最近一次（或指定 op_id）的 AI 标签转正。"""
    with db() as conn:
        return store.undo_ai_tag_promotions(conn, str(payload.get("op_id") or ""))


@router.post("/tags/cleanup")
def api_cleanup_tags(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """按来源批量删除标签（含全部影片关联）。用于清理 AI 产生的标签。"""
    try:
        with db() as conn:
            return store.cleanup_tags_by_source(conn, str(payload.get("source") or ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/tags/rename")
def api_rename_tag(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        with db() as conn:
            return store.rename_tag(conn, payload.get("old"), payload.get("new"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/tags/delete")
def api_delete_tag(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        with db() as conn:
            return store.delete_tag(conn, payload.get("name"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/collections")
def api_create_collection(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    name = str(payload.get("name", "")).strip()
    kind = str(payload.get("kind", "manual"))
    rule = payload.get("rule", "")
    with db() as conn:
        try:
            cid = store.create_collection(conn, name, kind, rule)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        collection = next((c for c in store.list_collections(conn) if c["id"] == cid), None)
    return {"ok": True, "id": cid, "collection": collection}


@router.put("/collections/{cid}")
def api_rename_collection(cid: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    name = str(payload.get("name", "")).strip()
    with db() as conn:
        try:
            store.rename_collection(conn, cid, name)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    return {"ok": True}


@router.delete("/collections/{cid}")
def api_delete_collection(cid: int) -> Dict[str, Any]:
    with db() as conn:
        try:
            store.delete_collection(conn, cid)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    return {"ok": True}


@router.get("/collections/{cid}")
def api_collection_detail(cid: int, page: int = 1, page_size: int = 60) -> Dict[str, Any]:
    with db() as conn:
        data = store.collection_movies(conn, cid, page, page_size)
        data["collection"] = next((c for c in store.list_collections(conn) if c["id"] == cid), None)
    return data


@router.post("/collections/{cid}/movies")
def api_add_to_collection(cid: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    movie_id = int(payload.get("movie_id"))
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(404, "影片不存在")
        store.add_to_collection(conn, cid, movie_id)
    return {"ok": True}


@router.delete("/collections/{cid}/movies/{movie_id}")
def api_remove_from_collection(cid: int, movie_id: int) -> Dict[str, Any]:
    with db() as conn:
        store.remove_from_collection(conn, cid, movie_id)
    return {"ok": True}


@router.post("/collections/{cid}/order")
def api_reorder_collection(cid: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    ids = payload.get("ids") or []
    with db() as conn:
        try:
            store.reorder_collection(conn, cid, [int(x) for x in ids])
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    return {"ok": True}


@router.post("/collections/{cid}/playhead")
def api_set_playhead(cid: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    movie_id = int(payload.get("movie_id"))
    with db() as conn:
        store.set_collection_playhead(conn, cid, movie_id)
    return {"ok": True}


# ------------------------------------------------------------------ 去重 / 存储 / 批量


@router.get("/dedup")
def dedup_scan() -> Dict[str, Any]:
    with db() as conn:
        return dedupe.scan(conn)


@router.get("/dedup/phash")
def dedup_phash(threshold: int = 10, force: bool = False) -> Dict[str, Any]:
    """封面感知哈希相似组：缓存指纹后按汉明距离归组，只给人工确认候选。"""
    with db() as conn:
        return phash.scan(conn, threshold=threshold, force=force)


@router.get("/movies/{movie_id}/versions")
def movie_versions(movie_id: int) -> Dict[str, Any]:
    """单片版本对比：原版 / LTX / 中字 / 无码 / 4K / 分片与推荐保留项。"""
    with db() as conn:
        data = dedupe.movie_versions(conn, movie_id)
    if not data:
        raise HTTPException(404, "影片不存在")
    return {"ok": True, **data}


@router.post("/dedup/resolve")
def dedup_resolve(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    kind = str(payload.get("kind", "exact"))
    keep_file_id = int(payload.get("keep_file_id", 0))
    delete_files = bool(payload.get("delete_files", False))
    confirm_drop_original = bool(payload.get("confirm_drop_original", False))
    target_ids = [int(x) for x in (payload.get("target_ids") or []) if str(x).strip().isdigit()]
    if kind not in {"exact", "version"}:
        raise HTTPException(400, "kind 仅支持 exact / version")
    with db() as conn:
        res = dedupe.resolve_group_checked(
            conn, kind, keep_file_id, delete_files, confirm_drop_original, target_ids)
    if res.get("reason") in {"no_quick_hash", "keep_missing", "not_found"}:
        raise HTTPException(400, res.get("message") or "无法执行清理")
    return res


@router.post("/dedup/files/delete")
def dedup_delete_files(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """按明确文件 ID 清理（劣质片筛查「清理」按钮）：只动点名的记录。

    不做任何同体积 / 同番号推断，磁盘文件按 library.delete_to_recycle_bin 走回收站。
    """
    raw = payload.get("file_ids")
    if not isinstance(raw, list) or not raw:
        raise HTTPException(400, "请提供要清理的文件 ID 列表")
    file_ids = [int(x) for x in raw if str(x).strip().isdigit()]
    if not file_ids:
        raise HTTPException(400, "文件 ID 不合法")
    delete_files = bool(payload.get("delete_files", False))
    with db() as conn:
        return dedupe.resolve_files(conn, file_ids, delete_files)


@router.get("/quality")
def quality_scan() -> Dict[str, Any]:
    """劣质片智能筛查：广告/推销样片、低码率压片、同番号多版本劣质版、损坏不完整。"""
    with db() as conn:
        return dedupe.scan_quality(conn)


@router.get("/storage")
def storage() -> Dict[str, Any]:
    with db() as conn:
        return store.storage_stats(conn)


@router.get("/storage/software")
def software_storage() -> Dict[str, Any]:
    """软件自身数据目录占用（数据 / 缓存 / 组件三组）+ 可清理项。"""
    with db() as conn:
        return store.software_storage_stats(conn)


@router.post("/storage/software/clean")
def clean_software_storage_api(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """清理软件数据。targets 取值见 store.clean_software_storage 的注释。"""
    targets = payload.get("targets") or []
    if isinstance(targets, str):
        targets = [targets]
    valid = {"temp", "preview_orphan", "preview_all", "db_vacuum",
             "subs_orphan", "ad_orphan", "asr", "remux", "chrome", "logs", "backup"}
    targets = [t for t in targets if t in valid]
    if not targets:
        raise HTTPException(400, "没有可清理的目标")
    with db() as conn:
        return store.clean_software_storage(conn, targets)


@router.get("/integrity")
def integrity() -> Dict[str, Any]:
    with db() as conn:
        return store.integrity_issues(conn)


@router.get("/health-check")
def health_check() -> Dict[str, Any]:
    with db() as conn:
        return store.health_check(conn)


@router.post("/movies/batch")
def batch_update_movies(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    ids = payload.get("ids") or []
    if not isinstance(ids, list):
        raise HTTPException(400, "ids 必须是数组")
    ids = [int(i) for i in ids]
    with db() as conn:
        updated = store.batch_update(conn, ids, payload)
    return {"ok": True, "updated": updated}


@router.get("/health")
def health() -> Dict[str, Any]:
    """健康检查（免令牌白名单）：只回最小可判定信息，供探活 / 容器健康检查使用。

    早先这里一并回显 data_dir、库内影片数与扫描状态，等于让**匿名请求**就能探到
    数据目录与收藏规模；按设计文档 §L3「暴露面收敛」把这些字段移入需鉴权的
    /api/stats（键 runtime）。
    """
    return {"ok": True, "version": APP_VERSION}


# ------------------------------------------------------------------ 字幕匹配与对齐


@router.get("/movies/{movie_id}/subtitles")
def list_movie_subtitles(movie_id: int) -> List[Dict[str, Any]]:
    with db() as conn:
        if not store.movie_detail(conn, movie_id):
            raise HTTPException(404, "影片不存在")
        return subtitles.list_subtitles(conn, movie_id)


@router.post("/subtitles/match")
def match_subtitles(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """扫描字幕包目录，按番号匹配库内影片（仅探测，不改磁盘/库）。"""
    directory = str(payload.get("directory", "")).strip()
    if not directory or not os.path.isdir(directory):
        raise HTTPException(400, "请提供有效的字幕目录")
    with db() as conn:
        return subtitles.match_subtitles_to_movies(conn, directory)


@router.post("/subtitles/upload-and-match")
async def upload_and_match_subtitles(files: List[UploadFile] = File(default=[])) -> Dict[str, Any]:
    """前端用 <input type=file multiple> 选择字幕文件，上传后在服务端做匹配。

    文件先落到临时目录，再按番号匹配库内影片；不改写原上传文件，仅探测。
    """
    if not files:
        raise HTTPException(400, "请选择字幕文件")
    tmp_dir = Path(tempfile.gettempdir()) / "avm_subs"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    saved: List[str] = []
    for f in files:
        suffix = os.path.splitext(f.filename or "")[1].lower()
        if suffix not in subtitles.SUBTITLE_EXTS:
            continue
        dest = tmp_dir / f"{uuid.uuid4().hex}{suffix}"
        data = await f.read()
        dest.write_bytes(data)
        saved.append(str(dest))
    if not saved:
        raise HTTPException(400, "未识别到字幕文件（支持 srt/ass/ssa/vtt/sub/smi/txt）")
    with db() as conn:
        res = subtitles.match_subtitle_files(conn, saved)
    res["uploaded"] = saved
    return res


@router.post("/subtitles/align")
def align_subtitles(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """把字幕对齐到影片：重命名/复制到视频同目录，并登记数据库。

    body: { items: [{ subtitle_path, movie_id }], copy?: bool }
    对每个条目执行，并返回每个条目的对齐结果。
    """
    items = payload.get("items") or []
    if not isinstance(items, list) or not items:
        raise HTTPException(400, "items 不能为空")
    copy = bool(payload.get("copy", False))
    results = []
    with db() as conn:
        for it in items:
            sp = str(it.get("subtitle_path", "")).strip()
            mid = int(it.get("movie_id", 0))
            if not sp or not mid:
                results.append({"ok": False, "error": "参数缺失", "subtitle_path": sp})
                continue
            try:
                res = subtitles.align_subtitle(conn, sp, mid, copy=copy)
                results.append({"ok": True, **res})
            except Exception as e:  # noqa: BLE001
                results.append({"ok": False, "error": str(e), "subtitle_path": sp})
    return {"ok": True, "results": results}
