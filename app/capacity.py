# -*- coding: utf-8 -*-
"""媒体库容量视图：卷空闲、占用排行、疑似冗余与容量趋势快照。

只读为主（snapshot 写一张轻量历史表），全部基于 movie_files + 磁盘探测，
不改动影片数据。冷归档（cold_at <> ''）的媒体文件单独统计，避免把冷盘
占用和主盘占用混在一起。
"""
from __future__ import annotations

import json
import os
import shutil
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import DATA_DIR, load_config, roots_to_scan
from .db import db
from . import roots as roots_mod

HISTORY_KEEP = 90


def cold_roots(cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """冷归档盘根：配置里的 + 库里实际用到的，去重。"""
    cfg = cfg or load_config()
    out: List[str] = []
    for r in ((cfg.get("archive") or {}).get("cold_roots") or []):
        s = str(r or "").strip()
        if s and s not in out:
            out.append(s)
    with db() as conn:
        for (r,) in conn.execute("SELECT DISTINCT cold_root FROM movies "
                                 "WHERE COALESCE(cold_at,'') <> '' AND COALESCE(cold_root,'') <> ''"):
            s = str(r or "").strip()
            if s and s not in out:
                out.append(s)
    return out


def _volume_key(p: str) -> str:
    """同一物理卷归为一组：Windows 按盘符，POSIX 按 st_dev。"""
    try:
        if os.name == "nt":
            drive = os.path.splitdrive(os.path.abspath(p))[0].upper()
            return "drive:" + (drive or "?")
        return "dev:%s" % os.stat(p).st_dev
    except OSError:
        return "path:" + str(Path(p).anchor or p)


def _load_file_rows() -> List[Dict[str, Any]]:
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT f.id AS file_id, f.movie_id, f.path, f.size, f.quick_hash, f.part, "
            "m.code, m.title, m.year, m.resolution, m.folder, m.cold_at, m.cold_root, "
            "COALESCE(st.name,'') AS studio, "
            "(SELECT group_concat(a.name,'||') FROM movie_actress ma "
            "  JOIN actresses a ON a.id = ma.actress_id WHERE ma.movie_id = m.id) AS actress_str "
            "FROM movie_files f JOIN movies m ON m.id = f.movie_id "
            "LEFT JOIN studios st ON st.id = m.studio_id "
            "WHERE COALESCE(f.kind,'local') <> 'online' AND COALESCE(f.missing,0) = 0 "
            "AND COALESCE(f.size,0) > 0")]


def _top_dir(path: str, prefixes: List[str]) -> str:
    """相对扫描根的第一层目录名，用于「按目录」占用排行。"""
    lp = str(path or "").replace("\\", "/").rstrip("/")
    best = ""
    for p in sorted(prefixes, key=len, reverse=True):
        np = roots_mod.normalize_prefix(p)
        if np and lp.lower().startswith(np + "/"):
            rest = lp[len(np) + 1:]
            if len(np) > len(best):
                best = rest.split("/", 1)[0] if rest else "(root)"
    return best or "(其他)"


def overview() -> Dict[str, Any]:
    cfg = load_config()
    lib_roots = [str(r) for r in roots_to_scan(cfg) if r]
    c_roots = cold_roots(cfg)
    all_roots = []
    for r in lib_roots + c_roots + [str(DATA_DIR)]:
        if r not in all_roots:
            all_roots.append(r)

    states = roots_mod.probe_roots(all_roots)
    rows = _load_file_rows()

    # 卷聚合
    vol_map: Dict[str, Dict[str, Any]] = {}
    for r in all_roots:
        key = _volume_key(r)
        try:
            du = shutil.disk_usage(r)
            total, used, free = int(du.total), int(du.used), int(du.free)
        except OSError:
            continue
        st = states.get(r)
        item = vol_map.setdefault(key, {
            "key": key, "label": os.path.splitdrive(os.path.abspath(r))[0].upper() if os.name == "nt" else r,
            "total": total, "used": used, "free": free,
            "percent": round(used * 100 / total, 1) if total else 0,
            "media_bytes": 0, "hot_bytes": 0, "cold_bytes": 0,
            "state": "ok", "roots": [], "is_data": False,
        })
        if r not in item["roots"]:
            item["roots"].append(r)
        if str(DATA_DIR).lower().startswith(r.lower().replace("\\", "/")) or \
                r.lower() == str(DATA_DIR).lower():
            item["is_data"] = True
        if st and st.state != roots_mod.STATE_OK:
            item["state"] = st.state

    # 把每个媒体文件按最长匹配前缀归卷
    norm_by_vol: Dict[str, List[str]] = {
        k: [roots_mod.normalize_prefix(p) for p in v["roots"]] for k, v in vol_map.items()
    }
    for f in rows:
        lp = str(f["path"] or "").replace("\\", "/").lower()
        best_key, best_len = "", -1
        for key, prefixes in norm_by_vol.items():
            for p in prefixes:
                if p and (lp.startswith(p + "/") or lp == p) and len(p) > best_len:
                    best_key, best_len = key, len(p)
        if not best_key:
            continue
        v = vol_map[best_key]
        sz = int(f["size"] or 0)
        v["media_bytes"] += sz
        if f["cold_at"]:
            v["cold_bytes"] += sz
        else:
            v["hot_bytes"] += sz

    # 多维占用排行（按文件）
    studios: Dict[str, List] = defaultdict(lambda: [0, 0])
    years: Dict[str, List] = defaultdict(lambda: [0, 0])
    resolutions: Dict[str, List] = defaultdict(lambda: [0, 0])
    folders: Dict[str, List] = defaultdict(lambda: [0, 0])
    actresses: Dict[str, List] = defaultdict(lambda: [0, 0])
    movies: Dict[int, Dict[str, Any]] = {}
    by_hash: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
    hot_bytes = cold_bytes = 0
    hot_files = cold_files = 0

    for f in rows:
        sz = int(f["size"] or 0)
        is_cold = bool(f["cold_at"])
        if is_cold:
            cold_bytes += sz
            cold_files += 1
        else:
            hot_bytes += sz
            hot_files += 1
        key = f["studio"] or "(未标注)"
        studios[key][0] += sz; studios[key][1] += 1
        key = str(f["year"] or "未知")
        years[key][0] += sz; years[key][1] += 1
        key = f["resolution"] or "未知"
        resolutions[key][0] += sz; resolutions[key][1] += 1
        folders[_top_dir(f["path"], lib_roots + c_roots)][0] += sz
        folders[_top_dir(f["path"], lib_roots + c_roots)][1] += 1
        for a in str(f["actress_str"] or "").split("||"):
            if a.strip():
                actresses[a.strip()][0] += sz; actresses[a.strip()][1] += 1
        mid = int(f["movie_id"])
        m = movies.setdefault(mid, {"movie_id": mid, "code": f["code"] or "",
                                    "title": f["title"] or "", "bytes": 0, "cold": is_cold})
        m["bytes"] += sz
        qh = int(f["quick_hash"] or 0)
        if qh and sz > 0:
            by_hash[qh].append(f)

    def rank(d: Dict[str, List], limit: int = 12) -> List[Dict[str, Any]]:
        out = [{"name": k, "bytes": v[0], "count": v[1]} for k, v in d.items()]
        out.sort(key=lambda x: x["bytes"], reverse=True)
        return out[:limit]

    # 疑似同内容副本（quick_hash 首尾采样相同，仅作提示）
    dup_groups = [v for v in by_hash.values() if len(v) > 1]
    wasted = sum(sum(int(x["size"] or 0) for x in g) - max(int(x["size"] or 0) for x in g)
                 for g in dup_groups)
    with db() as conn:
        unique_codes = conn.execute(
            "SELECT COUNT(DISTINCT code_norm) FROM movies WHERE COALESCE(has_code,0)=1 "
            "AND COALESCE(archived_at,'')=''").fetchone()[0]
        cold_count = conn.execute(
            "SELECT COUNT(*) FROM movies WHERE COALESCE(cold_at,'') <> ''").fetchone()[0]
        title_count = conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0]
        history = [dict(r) for r in conn.execute(
            "SELECT captured_at, media_bytes, cold_bytes, free_bytes FROM capacity_snapshots "
            "ORDER BY id DESC LIMIT 30")]

    volumes = sorted(vol_map.values(), key=lambda x: x["media_bytes"], reverse=True)
    c_states = roots_mod.probe_roots(c_roots)
    cold_info = {
        "movie_count": cold_count,
        "bytes": cold_bytes,
        "file_count": cold_files,
        "roots": [{"path": r, "state": c_states[r].state, "reason": c_states[r].reason}
                  for r in c_roots],
        "online": [r for r in c_roots if c_states[r].usable],
        "offline": [r for r in c_roots if not c_states[r].usable],
    }
    return {
        "volumes": volumes,
        "totals": {
            "media_bytes": hot_bytes + cold_bytes,
            "hot_bytes": hot_bytes, "cold_bytes": cold_bytes,
            "hot_files": hot_files, "cold_files": cold_files,
            "title_count": title_count, "unique_codes": unique_codes,
            "free_bytes": min((v["free"] for v in volumes), default=0),
        },
        "by_studio": rank(studios),
        "by_year": rank(years, 10),
        "by_resolution": rank(resolutions, 10),
        "by_folder": rank(folders, 10),
        "by_actress": rank(actresses, 10),
        "largest": sorted(movies.values(), key=lambda x: x["bytes"], reverse=True)[:15],
        "redundancy": {
            "groups": len(dup_groups),
            "wasted_bytes": wasted,
            "extra_copies": sum(len(g) - 1 for g in dup_groups),
        },
        "cold": cold_info,
        "history": list(reversed(history)),
    }


def snapshot() -> Dict[str, Any]:
    """记录当天容量快照（同一天覆盖更新；保留最近 HISTORY_KEEP 条）。"""
    ov = overview()
    t = ov["totals"]
    day = datetime.now().strftime("%Y-%m-%d")
    detail = {
        "volumes": [{"key": v["key"], "free": v["free"], "media_bytes": v["media_bytes"],
                     "cold_bytes": v["cold_bytes"]} for v in ov["volumes"]],
        "redundancy": ov["redundancy"],
    }
    with db() as conn:
        row = conn.execute("SELECT id FROM capacity_snapshots WHERE captured_at LIKE ? LIMIT 1",
                           (day + "%",)).fetchone()
        vals = (int(t["media_bytes"]), int(t["cold_bytes"]), int(t["free_bytes"]),
                json.dumps(detail, ensure_ascii=False))
        if row:
            conn.execute("UPDATE capacity_snapshots SET media_bytes=?, cold_bytes=?, "
                         "free_bytes=?, detail_json=? WHERE id=?", (*vals, row["id"]))
        else:
            conn.execute("INSERT INTO capacity_snapshots(media_bytes, cold_bytes, free_bytes, "
                         "detail_json) VALUES (?,?,?,?)", vals)
        conn.execute("DELETE FROM capacity_snapshots WHERE id NOT IN "
                     "(SELECT id FROM capacity_snapshots ORDER BY id DESC LIMIT %d)" % HISTORY_KEEP)
        history = [dict(r) for r in conn.execute(
            "SELECT captured_at, media_bytes, cold_bytes, free_bytes FROM capacity_snapshots "
            "ORDER BY id DESC LIMIT 30")]
    return {"ok": True, "date": day, "history": list(reversed(history))}


_ALERT_FILE = DATA_DIR / "capacity_alert.json"


def alert_check() -> Dict[str, Any]:
    """容量 / 存储根告警：空闲低于阈值或冷盘离线时推送 disk_alert（按卷 / 根去重）。"""
    from . import notify
    cfg = load_config()
    acfg = cfg.get("archive") or {}
    pct = float(acfg.get("alert_free_pct") or 0)
    gb = float(acfg.get("alert_free_gb") or 0)
    if pct <= 0 and gb <= 0:
        return {"ok": True, "sent": 0, "reason": "disabled"}
    try:
        interval_h = float(acfg.get("alert_interval_hours") or 24)
    except (TypeError, ValueError):
        interval_h = 24.0
    now = datetime.now()
    try:
        raw = json.loads(_ALERT_FILE.read_text(encoding="utf-8")) if _ALERT_FILE.is_file() else {}
        last = raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        last = {}
    ov = overview()
    sent = 0
    changed = False

    def due(key: str) -> bool:
        try:
            prev = datetime.strptime(str(last.get(key) or ""), "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            prev = 0.0
        return not (interval_h > 0 and now.timestamp() - prev < interval_h * 3600)

    def mark(key: str) -> None:
        nonlocal sent, changed
        last[key] = now.strftime("%Y-%m-%d %H:%M:%S")
        sent += 1
        changed = True

    for v in ov.get("volumes") or []:
        key = str(v.get("key") or "")
        if not key:
            continue
        total = int(v.get("total") or 0)
        free = int(v.get("free") or 0)
        reasons: List[str] = []
        free_pct = free * 100.0 / total if total else 100.0
        if pct > 0 and total and free_pct < pct:
            reasons.append("空闲 %.1f%% 低于 %.1f%%" % (free_pct, pct))
        if gb > 0 and free < gb * 1073741824:
            reasons.append("空闲 %.1f GB 低于 %.1f GB" % (free / 1073741824.0, gb))
        if str(v.get("state") or "ok") != "ok":
            reasons.append("存储根状态异常（%s）" % v.get("state"))
        if not reasons or not due(key):
            continue
        title = "片匣：磁盘空间提醒（%s）" % (v.get("label") or key)
        body = "；".join(reasons) + "\n可用 %.1f GB / 共 %.1f GB" % (
            free / 1073741824.0, total / 1073741824.0)
        notify.event("disk_alert", title, body, key=key)
        mark(key)

    for r in (ov.get("cold") or {}).get("roots") or []:
        path = str(r.get("path") or "")
        state = str(r.get("state") or "")
        if not path or state == "ok":
            continue
        key = "cold:" + path
        if not due(key):
            continue
        reason = str(r.get("reason") or state)
        notify.event("disk_alert", "片匣：冷盘不可用（%s）" % path,
                     "冷归档根目录当前不可用：%s\n依赖它的冷归档影片暂时不能播放或回迁。" % reason,
                     key=key)
        mark(key)

    if changed:
        try:
            _ALERT_FILE.write_text(json.dumps(last, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return {"ok": True, "sent": sent}


def schedule_should_run() -> bool:
    """每日定时快照判断：按 archive.snapshot_hour（默认 3 点），同小时只跑一次。"""
    try:
        cfg = load_config()
        acfg = cfg.get("archive") or {}
        hour = int(acfg.get("snapshot_hour", 3))
        if hour < 0 or hour > 23:
            return False
        now = datetime.now()
        if now.hour != hour or now.minute > 5:
            return False
        key = now.strftime("%Y-%m-%d %H")
        with db() as conn:
            row = conn.execute("SELECT captured_at FROM capacity_snapshots ORDER BY id DESC LIMIT 1").fetchone()
        return not (row and str(row["captured_at"] or "").startswith(key))
    except Exception:  # noqa: BLE001
        return False
