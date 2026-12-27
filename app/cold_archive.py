# -*- coding: utf-8 -*-
"""冷归档：把媒体实体迁到冷盘，库内保留可搜元数据与封面，按需回迁 / 撤销。

与已存在的 ``movies.archived_at``（无文件空壳的隐藏归档）严格区分：
  * 冷归档用 ``movies.cold_at / cold_root / cold_origin``；
  * 影片仍出现在正常列表，卡片带「已归档」标记，可看详情、标签、评分与观看历史；
  * 播放器 / 扫描遇到冷归档影片时按 ``cold_root`` 在线状态判断，不标缺失、不清理；
  * 每次归档 / 回迁写一条 ``cold_batches``，可按批次撤销（文件搬回并恢复库中路径）。

长任务契约与前端轮询对齐：running / total / done / percent / message / cancel。
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import notify, organize, roots as roots_mod
from .config import DATA_DIR, load_config, roots_to_scan
from .db import db
from .threadpool import submit_long

_SCHEDULE_FILE = DATA_DIR / "cold_schedule.json"

MODES = ("move", "copy", "hardlink")
MODE_VERBS = {"move": "移动", "copy": "复制", "hardlink": "硬链接"}
_PLANS: Dict[str, Dict[str, Any]] = {}
_PLANS_LOCK = threading.Lock()
_OP_LOCK = threading.Lock()
_ROOTS_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}
_ROOTS_TTL = 15.0

_JOB: Dict[str, Any] = {
    "running": False, "phase": "", "total": 0, "done": 0, "percent": 0,
    "message": "", "cancel": False, "current": "", "action": "",
    "started_at": 0, "finished_at": 0, "error": "", "batch_id": 0, "failed": 0,
}
_LOCK = threading.Lock()


def _set(**kw: Any) -> None:
    with _LOCK:
        _JOB.update(kw)


def state() -> Dict[str, Any]:
    with _LOCK:
        return dict(_JOB)


def cancel() -> Dict[str, Any]:
    _set(cancel=True, message="正在取消…")
    return state()


def _cancelled() -> bool:
    with _LOCK:
        return bool(_JOB.get("cancel"))


def _safe(name: str) -> str:
    return organize._safe(name or "unknown")


def _file_rows(movie_ids: Optional[Iterable[int]] = None, cold_only: bool = False) -> List[Dict[str, Any]]:
    where = ["COALESCE(f.kind,'local') <> 'online'", "COALESCE(f.missing,0) = 0"]
    params: List[Any] = []
    if cold_only:
        where.append("COALESCE(m.cold_at,'') <> ''")
    if movie_ids is not None:
        ids = [int(i) for i in movie_ids if str(i).isdigit()]
        if not ids:
            return []
        where.append("f.movie_id IN (" + ",".join("?" for _ in ids) + ")")
        params.extend(ids)
    sql = (
        "SELECT f.id AS file_id, f.movie_id, f.path, f.filename, f.size, f.part, "
        "m.code, m.title, m.folder, m.cold_at, m.cold_root, m.cold_origin, "
        "m.last_played, m.created_at, m.rating, m.watched, m.play_count "
        "FROM movie_files f JOIN movies m ON m.id = f.movie_id "
        "WHERE " + " AND ".join(where) + " ORDER BY f.movie_id, f.part, f.id"
    )
    with db() as conn:
        return [dict(r) for r in conn.execute(sql, params)]


def _days_since(ts: str) -> float:
    if not ts:
        return 99999.0
    try:
        d = datetime.strptime(str(ts)[:10], "%Y-%m-%d")
        return (datetime.now() - d).days + (datetime.now() - d).seconds / 86400.0
    except ValueError:
        return 99999.0


def candidates(filters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """归档候选：按最近观看、评分、体积、厂牌、所在卷筛选（只读）。"""
    f = filters or {}
    days = int(f.get("days_since_watch") or 0)
    min_rating = float(f.get("min_rating") or 0)
    min_size_mb = float(f.get("min_size_mb") or 0)
    studio = str(f.get("studio") or "").strip()
    root = str(f.get("root") or "").strip()
    limit = max(1, min(1000, int(f.get("limit") or 300)))
    include_cold = bool(f.get("include_cold", False))

    with db() as conn:
        sql = (
            "SELECT m.id, m.code, m.title, m.size, m.rating, m.last_played, m.created_at, "
            "m.watched, m.play_count, m.cold_at, m.cold_root, COALESCE(st.name,'') AS studio, "
            "(SELECT SUM(f.size) FROM movie_files f WHERE f.movie_id = m.id "
            "  AND COALESCE(f.kind,'local') <> 'online' AND COALESCE(f.missing,0)=0) AS live_size "
            "FROM movies m LEFT JOIN studios st ON st.id = m.studio_id "
            "WHERE EXISTS (SELECT 1 FROM movie_files f WHERE f.movie_id = m.id "
            "  AND COALESCE(f.kind,'local') <> 'online' AND COALESCE(f.missing,0)=0)"
        )
        if not include_cold:
            sql += " AND COALESCE(m.cold_at,'') = ''"
        rows = [dict(r) for r in conn.execute(sql)]

    out: List[Dict[str, Any]] = []
    for r in rows:
        size = int(r["live_size"] or r["size"] or 0)
        if min_size_mb and size < min_size_mb * 1048576:
            continue
        if min_rating and float(r["rating"] or 0) < min_rating:
            continue
        if studio and studio.lower() not in str(r["studio"] or "").lower():
            continue
        last = r["last_played"] or r["created_at"] or ""
        if days > 0 and _days_since(last) < days:
            continue
        item = dict(r)
        item["size"] = size
        item["idle_days"] = int(_days_since(last)) if last else None
        out.append(item)
    total_bytes = sum(int(x["size"] or 0) for x in out)
    out.sort(key=lambda x: int(x["size"] or 0), reverse=True)
    return {"ok": True, "items": out[:limit], "count": len(out), "total_bytes": total_bytes}


def _longest_root(path: str, prefixes: Iterable[str]) -> str:
    lp = str(path or "").replace("\\", "/").lower()
    best = ""
    for p in prefixes:
        np = roots_mod.normalize_prefix(p)
        if np and (lp.startswith(np + "/") or lp == np) and len(np) > len(best):
            best = p
    return best


def _relative(path: str, origin_root: str) -> str:
    """取相对根的子路径；不在根下时退化为 番号/文件名。"""
    if origin_root:
        lp = str(path or "").replace("\\", "/")
        rp = str(origin_root).replace("\\", "/").rstrip("/") + "/"
        if lp.lower().startswith(rp.lower()):
            return lp[len(rp):].lstrip("/")
    p = Path(path)
    return "%s/%s" % (_safe(p.parent.name or "misc"), p.name)


def _unique_dst(dst: Path, used: set) -> Path:
    key = str(dst).replace("\\", "/").lower()
    if not dst.exists() and key not in used:
        used.add(key)
        return dst
    n = 2
    while True:
        cand = dst.with_name("%s (%d)%s" % (dst.stem, n, dst.suffix))
        ck = str(cand).replace("\\", "/").lower()
        if not cand.exists() and ck not in used:
            used.add(ck)
            return cand
        n += 1


def _probe_target(target_root: str) -> Tuple[Optional[Path], str]:
    p = str(target_root or "").strip()
    if not p or p == "__origin__":
        return None, p
    st = roots_mod.probe_root(p)
    if st.state == roots_mod.STATE_OFFLINE:
        raise ValueError("目标目录不可用：" + st.reason)
    if st.state == roots_mod.STATE_SUSPICIOUS:
        # 空目录对「归档目标」完全正常（全新冷盘首次使用）；probe_root 的
        # 「空挂载点」判据只适用于扫描根防误删，这里改为实测可写即可。
        try:
            probe = Path(p) / (".avm-write-%d" % int(time.time() * 1000))
            probe.write_bytes(b"")
            probe.unlink()
        except OSError as e:
            raise ValueError("目标目录不可写：%s" % e)
    return Path(p), p


def _make_plan(action: str, movie_ids: Optional[List[int]] = None,
               filters: Optional[Dict[str, Any]] = None,
               target_root: str = "", mode: str = "move") -> Dict[str, Any]:
    if mode not in MODES:
        raise ValueError("不支持的放置方式：%s" % mode)
    target, target_root = _probe_target(target_root)
    if action == "archive" and target is None:
        raise ValueError("请先选择归档目标根目录")
    cfg = load_config()
    lib_roots = [str(r) for r in roots_to_scan(cfg) if r]
    cold_list = [str(r) for r in (cfg.get("archive") or {}).get("cold_roots") or [] if r]

    files = _file_rows(movie_ids=movie_ids, cold_only=(action == "restore"))
    if not files:
        raise ValueError("没有符合归档条件的影片（冷归档影片请走回迁）" if action == "archive"
                         else "没有已冷归档的影片可回迁")

    # 回迁时若未指定统一根目录，按每部影片记录的 cold_origin 归位
    per_movie_target: Dict[int, str] = {}
    if action == "restore":
        for f in files:
            mid = int(f["movie_id"])
            origin = str(f["cold_origin"] or "").strip()
            if target_root and target_root != "__origin__":
                per_movie_target[mid] = target_root
            elif origin:
                per_movie_target[mid] = origin
            elif lib_roots:
                per_movie_target[mid] = lib_roots[0]
            else:
                raise ValueError("该影片没有记录原目录，请指定回迁目标根目录")

    # 归档时，排除已在目标根下的文件（幂等）
    tp = roots_mod.normalize_prefix(target_root)
    used: set = set()
    items: List[Dict[str, Any]] = []
    skipped = 0
    for f in files:
        src = Path(f["path"])
        if not src.is_file():
            skipped += 1
            continue
        if action == "archive":
            if roots_mod.under_any(str(src), [tp]):
                skipped += 1
                continue
            origin_root = _longest_root(str(src), lib_roots + cold_list)
            rel = _relative(str(src), origin_root) if origin_root else \
                "%s/%s" % (_safe(f["code"] or "misc"), src.name)
            dst = target / rel
        else:
            base = per_movie_target.get(int(f["movie_id"]))
            if not base:
                skipped += 1
                continue
            croot = str(f["cold_root"] or "").strip()
            rel = _relative(str(src), croot) if croot else \
                "%s/%s" % (_safe(f["code"] or "misc"), src.name)
            dst = Path(base) / rel
            # 避免原地回迁
            if str(dst).replace("\\", "/").lower() == str(src).replace("\\", "/").lower():
                skipped += 1
                continue
        dst = _unique_dst(dst, used)
        subs = organize.sidecar_subtitles(src, "all")
        items.append({
            "file_id": int(f["file_id"]), "movie_id": int(f["movie_id"]),
            "code": f["code"] or "", "title": f["title"] or "",
            "src": str(src), "dst": str(dst),
            "origin_root": str(origin_root) if action == "archive" else "",
            "cold_before": f["cold_at"] or "", "cold_root_before": f["cold_root"] or "",
            "cold_origin_before": f["cold_origin"] or "",
            "folder_before": f["folder"] or "",
            "size": int(f["size"] or 0),
            "subs": [{"src": s["path"], "name": s["name"], "zh": s["zh"]} for s in subs],
        })

    check_roots = [str(target_root)] if target else sorted(set(per_movie_target.values()))
    free = min((shutil.disk_usage(r).free for r in check_roots if os.path.isdir(r)), default=0)
    total_bytes = sum(x["size"] for x in items)
    need_bytes = 0 if mode == "hardlink" else total_bytes
    space_ok = (need_bytes == 0) or (free >= need_bytes * 1.02)
    plan = {
        "token": uuid.uuid4().hex,
        "action": action,
        "mode": mode,
        "target_root": target_root,
        "items": items,
        "total": len(items),
        "bytes": total_bytes,
        "free_bytes": free,
        "need_bytes": need_bytes,
        "space_ok": space_ok,
        "skipped": skipped,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _PLANS_LOCK:
        # 只保留最近 8 份计划，避免内存堆积
        for old in sorted(_PLANS.keys(), key=lambda k: _PLANS[k].get("created_at") or "")[:-8]:
            _PLANS.pop(old, None)
        _PLANS[plan["token"]] = plan
    return plan


def archive_plan(movie_ids: Optional[List[int]] = None,
                 filters: Optional[Dict[str, Any]] = None,
                 target_root: str = "", mode: str = "move") -> Dict[str, Any]:
    return _make_plan("archive", movie_ids, filters, target_root, mode)


def restore_plan(movie_ids: Optional[List[int]] = None,
                 target_root: str = "__origin__", mode: str = "move") -> Dict[str, Any]:
    return _make_plan("restore", movie_ids, None, target_root, mode)


def _get_plan(token: str) -> Dict[str, Any]:
    with _PLANS_LOCK:
        p = _PLANS.get(str(token or ""))
    if not p:
        raise ValueError("计划不存在或已过期，请重新预检")
    return p


def _place(src: Path, dst: Path, mode: str) -> str:
    """放置单个文件；move 用 shutil.move 以支持跨盘（organize.place_file 仅支持同盘 rename）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if mode == "move":
        shutil.move(str(src), str(dst))
        return "move"
    if mode == "copy":
        shutil.copy2(str(src), str(dst))
        return "copy"
    try:
        os.link(str(src), str(dst))
        return "hardlink"
    except OSError as e:
        if getattr(e, "errno", None) in (errno.EXDEV, errno.EPERM, errno.EACCES) \
                or getattr(e, "winerror", None) == 1314:
            shutil.copy2(str(src), str(dst))
            return "copy"
        raise


def _move_sub(sub: Dict[str, Any], dst_video: Path, mode: str) -> Dict[str, str]:
    """迁移与视频同名的外挂字幕到目标视频旁，命名规则与 organize.copy_subtitle 一致。"""
    src = Path(sub["src"])
    tag = ".zh" if sub.get("zh") else ""
    target = dst_video.with_name(dst_video.stem + tag + src.suffix)
    n = 2
    while target.exists():
        target = dst_video.with_name("%s%s-%d%s" % (dst_video.stem, tag, n, src.suffix))
        n += 1
    act = "copy" if mode in ("copy", "hardlink") else "move"
    _place(src, target, act)
    return {"src": str(src), "dst": str(target), "actual": act}


def _run_plan(plan: Dict[str, Any]) -> Dict[str, Any]:
    action = plan["action"]
    mode = plan["mode"]
    items = plan["items"]
    verb = MODE_VERBS.get(mode, mode)
    title = "冷归档" if action == "archive" else "回迁"
    _set(running=True, phase="run", total=len(items), done=0, percent=0,
         message="准备%s %d 个文件…" % (title, len(items)), cancel=False,
         current="", action=action, started_at=int(time.time()), finished_at=0,
         error="", batch_id=0, failed=0)
    done_items: List[Dict[str, Any]] = []
    failed: List[Dict[str, str]] = []
    try:
        with db() as c:
            for i, it in enumerate(items, 1):
                if _cancelled():
                    break
                src, dst = Path(it["src"]), Path(it["dst"])
                try:
                    actual = _place(src, dst, mode)
                    subs_out: List[Dict[str, str]] = []
                    for s in it.get("subs") or []:
                        try:
                            subs_out.append(_move_sub(s, dst, mode))
                        except Exception:  # noqa: BLE001 字幕失败不影响视频
                            pass
                    # 更新库中路径 + 冷归档标记
                    c.execute("UPDATE movie_files SET path = ? WHERE id = ?", (str(dst), it["file_id"]))
                    if action == "archive":
                        c.execute(
                            "UPDATE movies SET folder = ?, cold_at = datetime('now','localtime'), "
                            "cold_root = ?, cold_origin = ? WHERE id = ?",
                            (str(dst.parent), plan["target_root"], it["origin_root"], it["movie_id"]))
                    else:
                        c.execute(
                            "UPDATE movies SET folder = ?, cold_at = '', cold_root = '', "
                            "cold_origin = '' WHERE id = ?", (str(dst.parent), it["movie_id"]))
                    c.commit()
                    done_items.append({**it, "actual": actual, "subs": subs_out})
                except Exception as exc:  # noqa: BLE001 单文件失败不中断整批
                    failed.append({"src": str(src), "dst": str(dst), "error": str(exc)[:180]})
                _set(done=i, percent=int(i * 100 / max(1, len(items))), current=dst.name,
                     message="%s %d/%d" % (verb, i, len(items)))
            batch_id = 0
            if done_items:
                cur = c.execute(
                    "INSERT INTO cold_batches(action, mode, items_json, note) VALUES (?,?,?,?)",
                    (action, mode, json.dumps(done_items, ensure_ascii=False), plan["target_root"]))
                batch_id = int(cur.lastrowid or 0)
                c.commit()
    except Exception as exc:  # noqa: BLE001
        _set(running=False, phase="error", message="%s失败：%s" % (title, str(exc)[:160]),
             error=str(exc)[:400], finished_at=int(time.time()))
        return {"ok": False, "error": str(exc)}
    if action == "archive":
        _remember_cold_root(plan["target_root"])
    moved_bytes = sum(int(x["size"] or 0) for x in done_items)
    size_text = ("%.1f GB" % (moved_bytes / 1073741824.0)) if moved_bytes >= 1073741824 \
        else ("%.1f MB" % (moved_bytes / 1048576.0))
    msg = "%s完成：%s %d 个文件（%s）" % (title, verb, len(done_items), size_text)
    if failed:
        msg += "，%d 个失败" % len(failed)
    _set(running=False, phase="done", percent=100, message=msg, current="",
         finished_at=int(time.time()), batch_id=batch_id, failed=len(failed))
    notify.event("task_done", "片匣：" + msg, "\n".join(x["error"] for x in failed[:5]))
    return {"ok": True, "batch_id": batch_id, "done": len(done_items), "failed": failed}


def _remember_cold_root(root: str) -> None:
    from .config import update_config
    cfg = load_config()
    acfg = dict(cfg.get("archive") or {})
    roots = list(acfg.get("cold_roots") or [])
    if root not in roots:
        roots.append(root)
        acfg["cold_roots"] = roots
        update_config({"archive": acfg})


def start(plan_token: str) -> Dict[str, Any]:
    plan = _get_plan(plan_token)
    if not plan["space_ok"]:
        raise ValueError("目标盘空间不足（需 %.1f GB，可用 %.1f GB）" % (
            plan["need_bytes"] / 1073741824.0, plan["free_bytes"] / 1073741824.0))
    if not _OP_LOCK.acquire(blocking=False):
        raise RuntimeError("已有归档 / 回迁 / 撤销任务在进行中，请稍候")
    try:
        submit_long(_start_locked, plan)
    except Exception:
        try:
            _OP_LOCK.release()
        except RuntimeError:
            pass
        raise
    return state()


def _start_locked(plan: Dict[str, Any]) -> None:
    try:
        _run_plan(plan)
    finally:
        try:
            _OP_LOCK.release()
        except RuntimeError:
            pass


# ------------------------------------------------------------------ 定时自动归档

def auto_config() -> Dict[str, Any]:
    """自动归档配置（缺省值与 config.py 的 archive.auto 一致）。"""
    acfg = (load_config().get("archive") or {}).get("auto") or {}
    return {
        "enabled": bool(acfg.get("enabled")),
        "cron": str(acfg.get("cron") or "0 4 * * *"),
        "target_root": str(acfg.get("target_root") or "").strip(),
        "mode": str(acfg.get("mode") or "move"),
        "days_since_watch": int(acfg.get("days_since_watch") or 0),
        "min_rating": float(acfg.get("min_rating") or 0),
        "min_size_mb": float(acfg.get("min_size_mb") or 0),
        "limit": max(1, int(acfg.get("limit") or 50)),
    }


def auto_target() -> str:
    a = auto_config()
    if a["target_root"]:
        return a["target_root"]
    roots = (load_config().get("archive") or {}).get("cold_roots") or []
    return str(roots[0] or "").strip() if roots else ""


def auto_plan(filters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """按配置生成自动归档计划（只做 dry-run，不启动任务）。"""
    a = auto_config()
    target = auto_target()
    if not target:
        raise ValueError("未配置自动归档目标（archive.auto.target_root 或 archive.cold_roots）")
    f: Dict[str, Any] = dict(filters or {})
    f.setdefault("days_since_watch", a["days_since_watch"])
    f.setdefault("min_rating", a["min_rating"])
    f.setdefault("min_size_mb", a["min_size_mb"])
    f.setdefault("limit", a["limit"])
    cand = candidates(f)
    items = cand.get("items") or []
    if not items:
        raise ValueError("按自动归档规则没有命中候选影片")
    ids = [int(x["id"]) for x in items][:a["limit"]]
    return archive_plan(movie_ids=ids, filters=f, target_root=target, mode=a["mode"])


def auto_start() -> Dict[str, Any]:
    """定时自动归档：生成计划并启动后台任务（正在归档时跳过）。"""
    if state().get("running"):
        return {"ok": False, "message": "归档任务进行中"}
    plan = auto_plan()
    st = start(plan["token"])
    n = len(plan.get("items") or [])
    notify.event("task_done", "片匣：自动冷归档已开始",
                 "目标：%s，%d 个文件" % (plan.get("target_root") or "", n),
                 key="cold-auto")
    return {"ok": True, "items": n, "target_root": plan.get("target_root") or "",
            "state": st}


def schedule_should_run() -> bool:
    """定时自动归档判断：按 archive.auto.cron，同分钟只跑一次（关机错过则启动补跑）。"""
    try:
        from .cron import parse
        a = auto_config()
        if not a["enabled"]:
            return False
        spec = parse(a["cron"])
        now = datetime.now()
        if now.minute not in spec.minutes or now.hour not in spec.hours:
            return False
        if not (now.month in spec.months and
                (spec.dom_any or now.day in spec.days) and
                (spec.dow_any or now.isoweekday() % 7 in spec.weekdays)):
            return False
        minute_key = now.strftime("%Y-%m-%d %H:%M")
        try:
            data = json.loads(_SCHEDULE_FILE.read_text(encoding="utf-8")) \
                if _SCHEDULE_FILE.exists() else {}
        except Exception:  # noqa: BLE001
            data = {}
        return str(data.get("last_run") or "") != minute_key
    except Exception:  # noqa: BLE001
        return False


def mark_ran() -> None:
    try:
        _SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _SCHEDULE_FILE.write_text(
            json.dumps({"last_run": datetime.now().strftime("%Y-%m-%d %H:%M")},
                       ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def roots_status(force: bool = False) -> Dict[str, Any]:
    """冷盘根目录可用状态（带 15 秒短缓存，避免列表每张卡片都探测磁盘）。"""
    now = time.time()
    with _LOCK:
        cached = _ROOTS_CACHE.get("data")
        if not force and cached is not None and \
                now - float(_ROOTS_CACHE.get("at") or 0) < _ROOTS_TTL:
            return cached
    from . import capacity
    c_roots = capacity.cold_roots()
    states = roots_mod.probe_roots(c_roots)
    data = {
        "roots": [{"path": r, "state": states[r].state, "reason": states[r].reason}
                  for r in c_roots],
        "offline": [r for r in c_roots if not states[r].usable],
        "online": [r for r in c_roots if states[r].usable],
    }
    with _LOCK:
        _ROOTS_CACHE.update(at=now, data=data)
    return data


def batches(limit: int = 30) -> Dict[str, Any]:
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, action, mode, note, created_at, undone_at, items_json "
            "FROM cold_batches ORDER BY id DESC LIMIT ?", (max(1, min(100, int(limit))),))]
    for r in rows:
        try:
            items = json.loads(r.pop("items_json") or "[]")
        except Exception:
            items = []
        r["count"] = len(items)
        r["bytes"] = sum(int(x.get("size") or 0) for x in items)
    return {"ok": True, "items": rows}


def undo(batch_id: int) -> Dict[str, Any]:
    """按批次撤销归档 / 回迁：文件搬回原处并恢复库中路径与冷归档标记。"""
    if not _OP_LOCK.acquire(blocking=False):
        raise RuntimeError("已有归档 / 回迁任务在进行中，请稍候")
    try:
        with db() as conn:
            row = conn.execute("SELECT * FROM cold_batches WHERE id = ?", (int(batch_id),)).fetchone()
            if not row:
                raise ValueError("批次不存在")
            batch = dict(row)
            if batch.get("undone_at"):
                raise ValueError("该批次已撤销过")
            try:
                items = json.loads(batch.get("items_json") or "[]")
            except Exception:
                items = []
            done = 0
            failed: List[Dict[str, str]] = []
            for it in reversed(items):
                src, dst = Path(it["dst"]), Path(it["src"])
                actual = it.get("actual") or batch.get("mode") or "move"
                try:
                    if actual == "move":
                        if dst.exists():
                            raise FileExistsError("原位置已被占用：%s" % dst)
                        _place(src, dst, "move")
                    else:
                        if src.exists():
                            src.unlink()       # 复制 / 硬链接模式：删副本，原文件仍在
                    conn.execute("UPDATE movie_files SET path = ? WHERE id = ?",
                                 (str(dst), it["file_id"]))
                    conn.execute(
                        "UPDATE movies SET folder = ?, cold_at = ?, cold_root = ?, "
                        "cold_origin = ? WHERE id = ?",
                        (it.get("folder_before") or str(dst.parent),
                         it.get("cold_before") or "", it.get("cold_root_before") or "",
                         it.get("cold_origin_before") or "", it["movie_id"]))
                    for s in it.get("subs") or []:
                        try:
                            sp = Path(s.get("dst") or "")
                            if sp.exists():
                                if s.get("actual") == "copy":
                                    sp.unlink()
                                else:
                                    shutil.move(str(sp), str(s.get("src") or ""))
                        except OSError:
                            pass
                    done += 1
                except Exception as exc:  # noqa: BLE001
                    failed.append({"src": str(src), "error": str(exc)[:160]})
            conn.execute("UPDATE cold_batches SET undone_at = datetime('now','localtime') WHERE id = ?",
                         (int(batch_id),))
            conn.commit()
            return {"ok": True, "restored": done, "failed": failed}
    finally:
        try:
            _OP_LOCK.release()
        except RuntimeError:
            pass
