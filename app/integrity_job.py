# -*- coding: utf-8 -*-
"""全量哈希与坏片巡检 + 完全同内容副本整合。

与 ``dedupe.py`` 的分工：
  * ``dedupe.quick_hash`` = size + 首尾采样，快，用于日常扫描精确去重；
  * 本模块 ``movie_files.full_hash`` = 整文件 SHA256，慢，用于：
      1) 证明两份文件**逐字节完全相同**（消除首尾采样误判），
      2) 建立基线后定期重算，发现硬盘静默损坏（bit rot），
      3) 配合 ffprobe 容器探测 / 可选全片解码，发现截断与坏片。

整合动作只针对 full_hash 一致的副本：
  * ``hardlink``：把副本路径原子替换为指向保留文件的硬链接，路径与库记录不变，
    释放 N-1 份磁盘空间；撤销时从保留文件复制一份独立副本回原路径。
  * ``delete``：把副本移入应用回收站并删文件记录；撤销时从回收站还原。

长任务契约与前端轮询对齐：running / total / done / percent / message / cancel。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import capacity, notify, trash
from .config import DATA_DIR, load_config, roots_to_scan
from .db import db
from .ext_components import ffprobe_exe, ffmpeg_exe
from .threadpool import submit_long

SCHEDULE_FILE = DATA_DIR / "integrity_schedule.json"
ACTIONS = ("hash", "verify", "probe", "decode", "full")
CONSOLIDATE_ACTIONS = ("hardlink", "delete")

_JOB: Dict[str, Any] = {
    "running": False, "phase": "", "total": 0, "done": 0, "percent": 0,
    "message": "", "cancel": False, "current": "", "action": "",
    "started_at": 0, "finished_at": 0, "error": "",
    "hashed": 0, "mismatches": 0, "probe_failed": 0, "io_errors": 0,
    "done_count": 0, "freed_bytes": 0, "failed": 0,
}
_LOCK = threading.Lock()
_OP_LOCK = threading.Lock()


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


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------ 问题记录

def _record_issue(conn, file_id: int, movie_id: int, path: str,
                  kind: str, detail: str, size: int = 0) -> None:
    conn.execute(
        "INSERT INTO integrity_issues(file_id, movie_id, path, kind, detail, size, detected_at, resolved_at) "
        "VALUES (?,?,?,?,?,?,?,'') "
        "ON CONFLICT(file_id, kind) DO UPDATE SET "
        "detail=excluded.detail, size=excluded.size, detected_at=excluded.detected_at, resolved_at=''",
        (int(file_id), int(movie_id), str(path or ""), kind, str(detail or "")[:300],
         int(size or 0), _now()))


def _clear_issue(conn, file_id: int, kind: str) -> None:
    conn.execute("UPDATE integrity_issues SET resolved_at = ? "
                 "WHERE file_id = ? AND kind = ? AND COALESCE(resolved_at,'') = ''",
                 (_now(), int(file_id), kind))


def issues(limit: int = 100, unresolved_only: bool = True) -> Dict[str, Any]:
    with db() as conn:
        where = "WHERE COALESCE(i.resolved_at,'') = ''" if unresolved_only else ""
        rows = [dict(r) for r in conn.execute(
            "SELECT i.*, m.code, m.title FROM integrity_issues i "
            "LEFT JOIN movies m ON m.id = i.movie_id " + where +
            " ORDER BY i.detected_at DESC, i.id DESC LIMIT ?", (max(1, min(500, int(limit))),))]
        counts = {r["kind"]: r["n"] for r in conn.execute(
            "SELECT kind, COUNT(*) AS n FROM integrity_issues "
            "WHERE COALESCE(resolved_at,'') = '' GROUP BY kind")}
    return {"ok": True, "items": rows, "counts": counts,
            "unresolved": sum(counts.values())}


def resolve_issue(issue_id: int) -> Dict[str, Any]:
    with db() as conn:
        cur = conn.execute("UPDATE integrity_issues SET resolved_at = ? "
                           "WHERE id = ? AND COALESCE(resolved_at,'') = ''", (_now(), int(issue_id)))
        if not cur.rowcount:
            return {"ok": False, "message": "问题不存在或已处理"}
    return {"ok": True}


# ------------------------------------------------------------------ 哈希与探测

def _file_rows(conn, file_ids: Optional[Iterable[int]] = None,
               movie_ids: Optional[Iterable[int]] = None) -> List[Dict[str, Any]]:
    sql = (
        "SELECT f.id, f.movie_id, f.path, f.size, f.full_hash, f.hash_state, f.hash_at, "
        "f.probe_state, f.probe_note, f.probe_at, "
        "m.code, m.title, COALESCE(m.cold_at,'') AS cold_at "
        "FROM movie_files f JOIN movies m ON m.id = f.movie_id "
        "WHERE f.missing = 0 AND COALESCE(f.kind,'local') <> 'online' "
        "AND COALESCE(m.cold_at,'') = ''"
    )
    params: List[Any] = []
    if file_ids is not None:
        ids = [int(x) for x in file_ids if str(x).isdigit()]
        if not ids:
            return []
        sql += " AND f.id IN (" + ",".join("?" for _ in ids) + ")"
        params.extend(ids)
    if movie_ids is not None:
        mids = [int(x) for x in movie_ids if str(x).isdigit()]
        if not mids:
            return []
        sql += " AND f.movie_id IN (" + ",".join("?" for _ in mids) + ")"
        params.extend(mids)
    sql += " ORDER BY f.id"
    return [dict(r) for r in conn.execute(sql, params)]


def _sha256_file(path: str) -> Tuple[str, int, str]:
    """整文件 SHA256；返回 (hex, size, error)。"""
    h = hashlib.sha256()
    total = 0
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                if _cancelled():
                    return "", total, "已取消"
                h.update(chunk)
                total += len(chunk)
        return h.hexdigest(), total, ""
    except OSError as e:
        return "", total, "读取失败（%s）" % type(e).__name__


def _probe_file(path: str) -> Tuple[str, str]:
    """ffprobe 快速容器探测：能抓到容器损坏 / 截断 / 无视频流。返回 (state, note)。"""
    cfg = load_config()
    exe = ffprobe_exe(cfg)
    found = os.path.isfile(exe) if os.path.dirname(exe) else bool(shutil.which(exe))
    if not found:
        return "unavailable", "未安装 ffprobe，跳过探测（设置 → 扩展组件可安装）"
    cmd = [exe, "-v", "error", "-show_entries",
           "format=duration,size:stream=codec_type,codec_name",
           "-of", "json", "-probesize", "1000000", "-analyzeduration", "5000000", path]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=30, creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
    except subprocess.TimeoutExpired:
        return "error", "ffprobe 超时（30s），文件可能损坏或响应极慢"
    except OSError as e:
        return "error", "ffprobe 无法执行（%s）" % type(e).__name__
    err = (r.stderr or b"").decode("utf-8", "replace").strip()
    if r.returncode != 0 or err:
        first = next((l.strip() for l in err.splitlines() if l.strip()), "")
        return "error", ("ffprobe：" + first[:180]) if first else "ffprobe 退出码 %d" % r.returncode
    try:
        data = json.loads((r.stdout or b"").decode("utf-8", "ignore") or "{}")
    except ValueError:
        return "error", "ffprobe 输出无法解析"
    streams = data.get("streams") or []
    if not any(s.get("codec_type") == "video" for s in streams):
        return "error", "未找到视频流（文件可能损坏或不是视频）"
    dur = str((data.get("format") or {}).get("duration") or "")
    return "ok", ("时长 %ss" % dur[:10]) if dur else "容器可读"


def _decode_file(path: str) -> Tuple[str, str]:
    """全片解码检测（慢，按需触发）：ffmpeg -v error -i <path> -f null -。"""
    cfg = load_config()
    exe = ffmpeg_exe(cfg)
    found = os.path.isfile(exe) if os.path.dirname(exe) else bool(shutil.which(exe))
    if not found:
        return "unavailable", "未安装 ffmpeg，跳过解码检测"
    cmd = [exe, "-v", "error", "-i", path, "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           timeout=1800, creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
    except subprocess.TimeoutExpired:
        return "error", "全片解码超时（30 分钟）"
    except OSError as e:
        return "error", "ffmpeg 无法执行（%s）" % type(e).__name__
    err = (r.stderr or b"").decode("utf-8", "replace").strip()
    if r.returncode != 0 or err:
        first = next((l.strip() for l in err.splitlines() if l.strip()), "")
        return "error", ("解码错误：" + first[:200]) if first else "解码退出码 %d" % r.returncode
    return "ok", "全片解码通过"


def start(action: str = "full", file_ids: Optional[List[int]] = None,
          force: bool = False, movie_ids: Optional[List[int]] = None) -> Dict[str, Any]:
    """启动巡检；已在跑时返回当前进度（幂等）。

    force=True 且 action='hash' 时重建基线（用于用户合法替换文件后解除 mismatch）。
    movie_ids 非空时只巡检这些影片的本地文件（按片巡检）。
    """
    if action not in ACTIONS:
        raise ValueError("不支持的巡检方式：%s" % action)
    with _LOCK:
        if _JOB.get("running"):
            return dict(_JOB)
    if not _OP_LOCK.acquire(blocking=False):
        raise RuntimeError("已有巡检或副本整合在进行中，请稍候")
    with _LOCK:
        _JOB.update({
            "running": True, "phase": "prepare", "total": 0, "done": 0, "percent": 0,
            "message": "准备巡检…", "cancel": False, "current": "", "action": action,
            "started_at": int(time.time()), "finished_at": 0, "error": "",
            "hashed": 0, "mismatches": 0, "probe_failed": 0, "io_errors": 0,
            "done_count": 0, "freed_bytes": 0, "failed": 0,
        })
    try:
        submit_long(_run, action, file_ids, bool(force), movie_ids)
    except Exception:
        _OP_LOCK.release()
        raise
    return state()


def _run(action: str, file_ids: Optional[List[int]], force: bool = False,
         movie_ids: Optional[List[int]] = None) -> None:
    try:
        with db() as conn:
            rows = _file_rows(conn, file_ids, movie_ids)
            before_issues = {(int(r["file_id"]), str(r["kind"])) for r in conn.execute(
                "SELECT file_id, kind FROM integrity_issues "
                "WHERE COALESCE(resolved_at,'') = ''")}
        total = len(rows)
        _set(phase="run", total=total, message="开始巡检 %d 个文件…" % total)
        hashed = mismatches = probe_failed = io_errors = 0
        for i, r in enumerate(rows, 1):
            if _cancelled():
                break
            path = str(r["path"] or "")
            fid, mid = int(r["id"]), int(r["movie_id"])
            try:
                do_hash = action in ("hash", "verify", "full")
                do_probe = action in ("probe", "full")
                do_decode = action == "decode"

                if do_hash:
                    digest, size, err = _sha256_file(path)
                    if err:
                        io_errors += 1
                        with db() as conn:
                            conn.execute("UPDATE movie_files SET hash_state='error', hash_at=? WHERE id=?",
                                         (_now(), fid))
                            _record_issue(conn, fid, mid, path, "io_error", err, int(r["size"] or 0))
                    else:
                        old = str(r["full_hash"] or "")
                        if old and old != digest and not (force and action == "hash"):
                            mismatches += 1
                            with db() as conn:
                                conn.execute("UPDATE movie_files SET hash_state='corrupt', hash_at=? WHERE id=?",
                                             (_now(), fid))
                                _record_issue(conn, fid, mid, path, "hash_mismatch",
                                              "全量 SHA256 与基线不一致，疑似静默损坏（bit rot）", size)
                        else:
                            hashed += 1
                            with db() as conn:
                                conn.execute("UPDATE movie_files SET full_hash=?, hash_state='ok', hash_at=? "
                                             "WHERE id=?", (digest, _now(), fid))
                                _clear_issue(conn, fid, "hash_mismatch")
                                _clear_issue(conn, fid, "io_error")
                                if abs(size - int(r["size"] or 0)) > 1:
                                    _record_issue(conn, fid, mid, path, "size_changed",
                                                  "文件大小与库记录不符（库 %s → 实际 %s 字节）"
                                                  % (r["size"], size), size)
                                else:
                                    _clear_issue(conn, fid, "size_changed")
                        r["full_hash"] = digest

                if do_probe and not _cancelled():
                    st, note = _probe_file(path)
                    with db() as conn:
                        conn.execute("UPDATE movie_files SET probe_state=?, probe_note=?, probe_at=? WHERE id=?",
                                     (st, note[:200], _now(), fid))
                        if st == "error":
                            probe_failed += 1
                            _record_issue(conn, fid, mid, path, "probe_fail", note, int(r["size"] or 0))
                        elif st == "ok":
                            _clear_issue(conn, fid, "probe_fail")

                if do_decode and not _cancelled():
                    st, note = _decode_file(path)
                    with db() as conn:
                        conn.execute("UPDATE movie_files SET probe_state=?, probe_note=?, probe_at=? WHERE id=?",
                                     (st, note[:200], _now(), fid))
                        if st == "error":
                            probe_failed += 1
                            _record_issue(conn, fid, mid, path, "decode_fail", note, int(r["size"] or 0))
                        elif st == "ok":
                            _clear_issue(conn, fid, "decode_fail")
            except Exception as e:  # noqa: BLE001 单文件失败不中断整批
                io_errors += 1
                with db() as conn:
                    _record_issue(conn, fid, mid, path, "io_error", str(e)[:200], int(r["size"] or 0))
            _set(done=i, percent=int(i * 100 / max(1, total)), current=Path(path).name,
                 hashed=hashed, mismatches=mismatches, probe_failed=probe_failed, io_errors=io_errors)
        if action in ("probe", "decode"):
            label = "容器探测" if action == "probe" else "深度解码"
            msg = "%s完成：%d 个文件" % (label, total)
        else:
            msg = "巡检完成：%d 个文件，已校验 %d 个" % (total, hashed)
        if mismatches or probe_failed or io_errors:
            msg += "，发现 %d 处问题（哈希不一致 %d / 探测失败 %d / IO 错误 %d）" % (
                mismatches + probe_failed + io_errors, mismatches, probe_failed, io_errors)
        # 新问题：本轮开始前未处理问题之外、当前仍未处理的记录（含已处理后又复发的）
        new_issues: List[Dict[str, Any]] = []
        try:
            with db() as conn:
                for r in conn.execute(
                        "SELECT i.file_id, i.kind, i.detail, COALESCE(m.code,'') AS code "
                        "FROM integrity_issues i LEFT JOIN movies m ON m.id = i.movie_id "
                        "WHERE COALESCE(i.resolved_at,'') = ''"):
                    key = (int(r["file_id"]), str(r["kind"]))
                    if key not in before_issues:
                        new_issues.append(dict(r))
        except Exception:  # noqa: BLE001
            new_issues = []
        if new_issues:
            msg += "，新增 %d 处问题" % len(new_issues)
        _set(running=False, phase="done", percent=100, message=msg, current="",
             finished_at=int(time.time()), new_issues=len(new_issues))
        if (load_config().get("integrity") or {}).get("notify_on_issues", True):
            if new_issues:
                lines = ["%s %s：%s" % (str(x.get("code") or "").strip(), str(x.get("kind") or ""),
                                       str(x.get("detail") or "")[:120])
                         for x in new_issues[:8]]
                notify.event("task_done", "片匣：巡检发现 %d 处新问题" % len(new_issues),
                             "\n".join(lines), key="integrity-new")
            else:
                notify.event("task_done", "片匣：全量哈希与坏片巡检完成", msg, key="integrity-done")
    except Exception as e:  # noqa: BLE001
        _set(running=False, phase="error", message="巡检失败：" + str(e)[:160],
             error=str(e)[:400], finished_at=int(time.time()))
    finally:
        try:
            _OP_LOCK.release()
        except RuntimeError:
            pass


# ------------------------------------------------------------------ 自动修复（用健康副本替换）

def _healthy_copy(conn, fid: int, full_hash: str, path: str) -> Optional[Dict[str, Any]]:
    """找一份 full_hash 相同、校验状态健康、磁盘上实际存在的其它文件。"""
    if not full_hash:
        return None
    target_abs = os.path.abspath(path)
    rows = conn.execute(
        "SELECT f.id, f.movie_id, f.path, f.size, f.full_hash "
        "FROM movie_files f JOIN movies m ON m.id = f.movie_id "
        "WHERE f.id <> ? AND f.missing = 0 AND COALESCE(f.kind,'local') <> 'online' "
        "AND COALESCE(m.cold_at,'') = '' AND f.full_hash = ? AND f.hash_state = 'ok' "
        "AND f.path <> ? ORDER BY f.id", (int(fid), full_hash, path)).fetchall()
    for r in rows:
        p = str(r["path"] or "")
        if not p or not os.path.isfile(p):
            continue
        try:
            if os.path.abspath(p) == target_abs or os.path.samefile(p, path):
                continue
        except OSError:
            pass
        return dict(r)
    return None


def start_repair(file_ids: Optional[List[int]] = None,
                 issue_ids: Optional[List[int]] = None) -> Dict[str, Any]:
    """启动「健康副本修复」长任务：用同 full_hash 的健康副本替换损坏文件。

    损坏文件先移入应用回收站；修复批次记录在 integrity_batches(action='repair')，
    可按批撤销（把回收站里的原损坏文件放回并恢复问题记录）。
    """
    with db() as conn:
        if issue_ids:
            ids: List[int] = []
            for iid in issue_ids:
                r = conn.execute(
                    "SELECT file_id FROM integrity_issues WHERE id = ? "
                    "AND COALESCE(resolved_at,'') = ''", (int(iid),)).fetchone()
                if r and int(r["file_id"] or 0) > 0:
                    ids.append(int(r["file_id"]))
            file_ids = ids
        elif file_ids is None:
            file_ids = [int(r["file_id"]) for r in conn.execute(
                "SELECT DISTINCT file_id FROM integrity_issues "
                "WHERE COALESCE(resolved_at,'') = '' AND file_id > 0 "
                "AND kind IN ('hash_mismatch','io_error','probe_fail','decode_fail')")]
        else:
            file_ids = [int(x) for x in file_ids if str(x).isdigit()]
    file_ids = [int(x) for x in (file_ids or []) if str(x).isdigit()]
    if not file_ids:
        raise ValueError("没有可修复的问题文件")
    with _LOCK:
        if _JOB.get("running"):
            return dict(_JOB)
    if not _OP_LOCK.acquire(blocking=False):
        raise RuntimeError("已有巡检或副本整合在进行中，请稍候")
    with _LOCK:
        _JOB.update({
            "running": True, "phase": "prepare", "total": len(file_ids), "done": 0,
            "percent": 0, "message": "准备修复 %d 个文件…" % len(file_ids), "cancel": False,
            "current": "", "action": "repair", "started_at": int(time.time()),
            "finished_at": 0, "error": "", "hashed": 0, "mismatches": 0,
            "probe_failed": 0, "io_errors": 0, "done_count": 0, "freed_bytes": 0,
            "failed": 0, "batch_id": 0, "repaired": 0, "new_issues": 0,
        })
    try:
        submit_long(_run_repair, file_ids)
    except Exception:
        _OP_LOCK.release()
        raise
    return state()


def _run_repair(file_ids: List[int]) -> None:
    cfg = load_config()
    repaired: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    total = max(1, len(file_ids))
    try:
        for i, fid in enumerate(file_ids, 1):
            if _cancelled():
                break
            with db() as conn:
                row = conn.execute(
                    "SELECT f.id, f.movie_id, f.path, f.size, f.full_hash, f.hash_state, "
                    "m.code FROM movie_files f JOIN movies m ON m.id = f.movie_id "
                    "WHERE f.id = ? AND f.missing = 0 "
                    "AND COALESCE(f.kind,'local') <> 'online' "
                    "AND COALESCE(m.cold_at,'') = ''", (int(fid),)).fetchone()
                r = dict(row) if row else None
                healthy = _healthy_copy(conn, int(fid), str((r or {}).get("full_hash") or ""),
                                        str((r or {}).get("path") or "")) if r else None
            _set(current=Path(str((r or {}).get("path") or "")).name)
            if not r:
                failed.append({"file_id": int(fid), "path": "",
                               "error": "文件记录不存在或已冷归档 / 缺失"})
                _set(done=i, percent=int(i * 100 / total), failed=len(failed))
                continue
            path = str(r["path"] or "")
            if not healthy:
                failed.append({"file_id": int(fid), "path": path,
                               "error": "没有可用的健康副本（需 full_hash 相同且校验通过）"})
                _set(done=i, percent=int(i * 100 / total), failed=len(failed))
                continue
            healthy_path = str(healthy["path"] or "")
            target = Path(path)
            if not os.path.isfile(path):
                failed.append({"file_id": int(fid), "path": path, "error": "目标文件不存在"})
                _set(done=i, percent=int(i * 100 / total), failed=len(failed))
                continue
            tmp = target.with_name(target.name + ".avm-repair-tmp")
            ok_trash, trash_path, err_trash = trash.move_to_trash(path, cfg)
            if not ok_trash:
                failed.append({"file_id": int(fid), "path": path,
                               "error": err_trash or "移入回收站失败"})
                _set(done=i, percent=int(i * 100 / total), failed=len(failed))
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(healthy_path, str(tmp))
                os.replace(str(tmp), str(target))
                digest, size, err = _sha256_file(str(target))
                if err or digest != str(r["full_hash"] or ""):
                    raise RuntimeError(err or "修复后 SHA256 与基线不一致")
                pst, pnote = _probe_file(str(target))
                with db() as conn:
                    conn.execute(
                        "UPDATE movie_files SET hash_state='ok', hash_at=?, size=?, "
                        "probe_state=?, probe_note=?, probe_at=? WHERE id=?",
                        (_now(), int(size or 0), pst, pnote[:200], _now(), int(fid)))
                    for kind in ("hash_mismatch", "io_error", "size_changed", "decode_fail"):
                        _clear_issue(conn, int(fid), kind)
                    if pst == "ok":
                        _clear_issue(conn, int(fid), "probe_fail")
                    else:
                        _record_issue(conn, int(fid), int(r["movie_id"]), path, "probe_fail",
                                      pnote, int(size or 0))
                repaired.append({
                    "file_id": int(fid), "movie_id": int(r["movie_id"] or 0), "path": path,
                    "healthy_file_id": int(healthy["id"]), "healthy_path": healthy_path,
                    "trash_path": trash_path, "size": int(size or 0),
                })
            except Exception as exc:  # noqa: BLE001
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                # 修复失败：尽量把原损坏文件从回收站还原回原路径
                try:
                    if trash_path and Path(trash_path).exists():
                        if target.exists():
                            target.unlink()
                        shutil.move(str(trash_path), str(target))
                except OSError:
                    pass
                failed.append({"file_id": int(fid), "path": path, "error": str(exc)[:180]})
            _set(done=i, percent=int(i * 100 / total), failed=len(failed),
                 repaired=len(repaired))
        batch_id = 0
        if repaired:
            with db() as conn:
                cur = conn.execute(
                    "INSERT INTO integrity_batches(action, items_json, created_at) "
                    "VALUES ('repair', ?, ?)",
                    (json.dumps(repaired, ensure_ascii=False), _now()))
                batch_id = int(cur.lastrowid or 0)
        msg = "修复完成：%d 个文件已用健康副本替换" % len(repaired)
        if failed:
            msg += "，%d 个失败" % len(failed)
        _set(running=False, phase="done", percent=100, done=len(file_ids), message=msg,
             current="", finished_at=int(time.time()), batch_id=batch_id,
             failed=len(failed), repaired=len(repaired),
             error="" if repaired or not failed else "；".join(
                 str(x.get("error") or "") for x in failed[:3]))
        notify.event("task_done", "片匣：" + msg,
                     "\n".join("%s：%s" % (Path(str(x.get("path") or "")).name,
                                          x.get("error")) for x in failed[:5]),
                     key="integrity-repair")
    except Exception as exc:  # noqa: BLE001
        _set(running=False, phase="error", message="修复失败：" + str(exc)[:160],
             error=str(exc)[:400], finished_at=int(time.time()))
    finally:
        try:
            _OP_LOCK.release()
        except RuntimeError:
            pass


# ------------------------------------------------------------------ 副本整合

def stats() -> Dict[str, Any]:
    with db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM movie_files f JOIN movies m ON m.id=f.movie_id "
            "WHERE f.missing=0 AND COALESCE(f.kind,'local')<>'online' AND COALESCE(m.cold_at,'')=''"
        ).fetchone()[0]
        hashed = conn.execute(
            "SELECT COUNT(*) FROM movie_files WHERE COALESCE(full_hash,'') <> ''").fetchone()[0]
    groups = dup_groups()
    with db() as conn:
        batch_count = conn.execute("SELECT COUNT(*) FROM integrity_batches").fetchone()[0]
    return {
        "ok": True,
        "total_files": total, "hashed_files": hashed,
        "coverage": round(hashed * 100.0 / total, 1) if total else 0,
        "dup_groups": len(groups),
        "redundant_files": sum(len(g["files"]) - 1 for g in groups),
        "reclaimable_bytes": sum(g["wasted_bytes"] for g in groups),
        "batch_count": batch_count,
        "unresolved_issues": issues(1)["unresolved"],
    }


def _keep_score(f: Dict[str, Any], lib_prefixes: List[str]) -> tuple:
    """推荐保留哪一份：在扫描根内 > 路径更短 > 更早入库。"""
    p = str(f["path"] or "").replace("\\", "/").lower()
    in_lib = any(p.startswith(x + "/") or p == x for x in lib_prefixes)
    return (1 if in_lib else 0, -len(p), -int(f["id"] or 0))


def dup_groups() -> List[Dict[str, Any]]:
    """按 full_hash 列出逐字节完全相同的副本组（至少 2 份）。"""
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT f.id, f.movie_id, f.path, f.size, f.full_hash, f.hash_at, "
            "m.code, m.title FROM movie_files f JOIN movies m ON m.id = f.movie_id "
            "WHERE COALESCE(f.full_hash,'') <> '' AND f.missing = 0 "
            "AND COALESCE(f.kind,'local') <> 'online' ORDER BY f.id")]
    by_hash: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        by_hash.setdefault(r["full_hash"], []).append(r)
    lib_prefixes = [str(p).replace("\\", "/").lower().rstrip("/")
                    for p in roots_to_scan() if p]
    out: List[Dict[str, Any]] = []
    for h, files in by_hash.items():
        # 同组内 size 必须一致（防御哈希碰撞或脏数据）
        sizes = {int(f["size"] or 0) for f in files}
        if len(files) < 2 or len(sizes) != 1:
            continue
        scored = sorted(files, key=lambda f: _keep_score(f, lib_prefixes), reverse=True)
        keep = scored[0]
        vols = {capacity._volume_key(f["path"]) for f in files}
        out.append({
            "hash": h, "size": int(keep["size"] or 0),
            "files": files, "keep_file_id": keep["id"],
            "wasted_bytes": (len(files) - 1) * int(keep["size"] or 0),
            "same_volume": len(vols) == 1,
            "volume": capacity._volume_key(keep["path"]),
        })
    out.sort(key=lambda g: g["wasted_bytes"], reverse=True)
    return out


def consolidate_start(action: str, groups: List[Dict[str, Any]]) -> Dict[str, Any]:
    """启动副本整合；groups=[{keep_file_id, remove_file_ids}]。"""
    if action not in CONSOLIDATE_ACTIONS:
        raise ValueError("不支持的整合方式：%s" % action)
    if not groups:
        raise ValueError("没有要整合的副本")
    with _LOCK:
        if _JOB.get("running"):
            return dict(_JOB)
    if not _OP_LOCK.acquire(blocking=False):
        raise RuntimeError("已有巡检或副本整合在进行中，请稍候")
    # 展平成 (keep_file_id, remove_file_id) 任务对并预检 full_hash 一致
    pairs: List[Tuple[int, int]] = []
    with db() as conn:
        all_rows = {int(r["id"]): r for r in _file_rows(conn)}
    for g in groups:
        keep_id = int(g.get("keep_file_id") or 0)
        keep = all_rows.get(keep_id)
        if not keep or not keep["full_hash"]:
            continue
        for rid in g.get("remove_file_ids") or []:
            rid = int(rid)
            r = all_rows.get(rid)
            if r and rid != keep_id and r["full_hash"] == keep["full_hash"] and \
                    int(r["size"] or 0) == int(keep["size"] or 0):
                pairs.append((keep_id, rid))
    if not pairs:
        _OP_LOCK.release()
        raise ValueError("没有可安全整合的副本（请确认已跑过全量哈希且两边哈希一致）")
    with _LOCK:
        _JOB.update({
            "running": True, "phase": "consolidate", "total": len(pairs), "done": 0, "percent": 0,
            "message": "准备整合 %d 个副本…" % len(pairs), "cancel": False, "current": "",
            "action": action, "started_at": int(time.time()), "finished_at": 0, "error": "",
            "done_count": 0, "freed_bytes": 0, "failed": 0,
        })
    try:
        submit_long(_run_consolidate, action, pairs, all_rows)
    except Exception:
        _OP_LOCK.release()
        raise
    return state()


def _run_consolidate(action: str, pairs: List[Tuple[int, int]],
                     all_rows: Dict[int, Dict[str, Any]]) -> None:
    items: List[Dict[str, Any]] = []
    freed = failed = 0
    try:
        for i, (keep_id, dup_id) in enumerate(pairs, 1):
            if _cancelled():
                break
            keep, dup = all_rows[keep_id], all_rows[dup_id]
            kp, dp = Path(str(keep["path"])), Path(str(dup["path"]))
            try:
                if not kp.is_file() or not dp.is_file():
                    raise FileNotFoundError("保留文件或副本文件已不存在")
                if action == "hardlink":
                    if capacity._volume_key(str(kp)) != capacity._volume_key(str(dp)):
                        raise OSError("跨盘无法硬链接（请先在同一物理卷内整合）")
                    tmp = dp.with_name(".avm-hl-%d-%s" % (int(time.time() * 1000), dp.name))
                    os.link(str(kp), str(tmp))
                    try:
                        os.replace(str(tmp), str(dp))
                    except Exception:
                        try:
                            tmp.unlink()
                        except OSError:
                            pass
                        raise
                    items.append({"file_id": dup_id, "path": str(dp), "keep_path": str(kp),
                                  "size": int(dup["size"] or 0), "deleted_id": 0})
                else:
                    cfg = load_config()
                    deleted_id = 0
                    archived_movie = False
                    mid = int(dup["movie_id"])
                    with db() as conn:
                        ok, err = trash.delete_file(
                            conn, str(dp), file_id=dup_id, movie_id=mid,
                            code=str(dup.get("code") or ""), title=str(dup.get("title") or ""),
                            size=int(dup["size"] or 0), mode="integrity", cfg=cfg)
                        if not ok:
                            raise RuntimeError(err or "删除副本失败")
                        row = conn.execute("SELECT id FROM deleted_files "
                                           "WHERE file_id = ? ORDER BY id DESC LIMIT 1", (dup_id,)).fetchone()
                        deleted_id = int(row["id"]) if row else 0
                        conn.execute("DELETE FROM movie_files WHERE id = ?", (dup_id,))
                        # 影片已无任何文件记录时归档隐藏（保留影片行与封面，撤销时原样恢复）。
                        # 不能整行删除影片：回收站快照按 movie_id 重插文件记录，删了影片会导致撤销失败。
                        left = conn.execute("SELECT COUNT(*) FROM movie_files WHERE movie_id = ?",
                                            (mid,)).fetchone()[0]
                        if left == 0:
                            cur = conn.execute(
                                "UPDATE movies SET archived_at = datetime('now','localtime'), "
                                "archive_reason = 'integrity' "
                                "WHERE id = ? AND COALESCE(archived_at,'') = ''", (mid,))
                            archived_movie = bool(cur.rowcount)
                    items.append({"file_id": dup_id, "movie_id": mid, "path": str(dp),
                                  "keep_path": str(kp), "size": int(dup["size"] or 0),
                                  "deleted_id": deleted_id, "archived_movie": archived_movie})
                freed += int(dup["size"] or 0)
            except Exception as e:  # noqa: BLE001
                failed += 1
                with db() as conn:
                    _record_issue(conn, dup_id, int(dup["movie_id"]), str(dp),
                                  "consolidate_fail", str(e)[:200], int(dup["size"] or 0))
            _set(done=i, percent=int(i * 100 / len(pairs)), current=dp.name,
                 done_count=len(items), freed_bytes=freed, failed=failed)
        bid = 0
        if items:
            with db() as conn:
                cur = conn.execute("INSERT INTO integrity_batches(action, items_json) VALUES (?,?)",
                                   (action, json.dumps(items, ensure_ascii=False)))
                bid = int(cur.lastrowid or 0)
        msg = "整合完成：%s %d 个副本，释放 %.1f MB" % (
            "硬链接" if action == "hardlink" else "删除",
            len(items), freed / 1048576.0)
        if failed:
            msg += "，%d 个失败" % failed
        _set(running=False, phase="done", percent=100, message=msg, current="",
             finished_at=int(time.time()), done_count=len(items), freed_bytes=freed, failed=failed)
        notify.event("task_done", "片匣：完全同内容副本整合完成", msg)
    except Exception as e:  # noqa: BLE001
        _set(running=False, phase="error", message="整合失败：" + str(e)[:160],
             error=str(e)[:400], finished_at=int(time.time()))
    finally:
        try:
            _OP_LOCK.release()
        except RuntimeError:
            pass


def consolidate_batches(limit: int = 30) -> Dict[str, Any]:
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM integrity_batches ORDER BY id DESC LIMIT ?", (max(1, min(100, int(limit))),))]
    for r in rows:
        try:
            items = json.loads(r.pop("items_json") or "[]")
        except Exception:
            items = []
        r["count"] = len(items)
        r["freed_bytes"] = 0 if r.get("action") == "repair" else sum(
            int(x.get("size") or 0) for x in items)
    return {"ok": True, "items": rows}


def undo_batch(batch_id: int) -> Dict[str, Any]:
    """撤销一次整合：硬链接→复制独立副本；删除→从应用回收站还原。"""
    if not _OP_LOCK.acquire(blocking=False):
        raise RuntimeError("已有巡检或副本整合在进行中，请稍候")
    try:
        with db() as conn:
            row = conn.execute("SELECT * FROM integrity_batches WHERE id = ?", (int(batch_id),)).fetchone()
            if not row:
                raise ValueError("批次不存在")
            b = dict(row)
            if b.get("undone_at"):
                raise ValueError("该批次已撤销过")
            try:
                items = json.loads(b.get("items_json") or "[]")
            except Exception:
                items = []
            restored = failed = 0
            for it in items:
                path = str(it.get("path") or "")
                keep = str(it.get("keep_path") or "")
                try:
                    if b["action"] == "hardlink":
                        if keep and os.path.isfile(keep):
                            Path(path).parent.mkdir(parents=True, exist_ok=True)
                            if Path(path).exists():
                                Path(path).unlink()
                            shutil.copy2(keep, path)
                        else:
                            raise FileNotFoundError("保留文件已不存在，无法复原独立副本")
                    elif b["action"] == "repair":
                        trash_path = str(it.get("trash_path") or "")
                        if not trash_path or not os.path.isfile(trash_path):
                            raise FileNotFoundError("原损坏文件已不在回收站，无法撤销修复")
                        Path(path).parent.mkdir(parents=True, exist_ok=True)
                        if Path(path).exists():
                            Path(path).unlink()
                        shutil.move(trash_path, path)
                        fid = int(it.get("file_id") or 0)
                        mid = int(it.get("movie_id") or 0)
                        conn.execute("UPDATE movie_files SET hash_state='corrupt', hash_at=? "
                                     "WHERE id=?", (_now(), fid))
                        if fid and mid:
                            _record_issue(conn, fid, mid, path, "hash_mismatch",
                                          "已撤销修复：文件恢复为修复前的损坏版本",
                                          int(it.get("size") or 0))
                    else:
                        did = int(it.get("deleted_id") or 0)
                        if not did:
                            raise RuntimeError("缺少回收站记录，无法还原")
                        prev = conn.execute("SELECT restored_at FROM deleted_files WHERE id = ?",
                                            (did,)).fetchone()
                        # 上次部分失败后重试：已还原过且文件在位就跳过，避免误报失败
                        if not (prev and prev["restored_at"] and os.path.isfile(path)):
                            res = trash.restore(conn, did)
                            if not res.get("ok"):
                                raise RuntimeError(res.get("message") or "回收站还原失败")
                        mid = int(it.get("movie_id") or 0)
                        if it.get("archived_movie") and mid:
                            conn.execute(
                                "UPDATE movies SET archived_at = '', archive_reason = '' "
                                "WHERE id = ? AND archive_reason = 'integrity' "
                                "AND COALESCE(archived_at,'') <> ''", (mid,))
                    restored += 1
                except Exception:  # noqa: BLE001
                    failed += 1
            # 只有全部成功才标记已撤销；有失败时保留可重试状态
            if failed == 0:
                conn.execute("UPDATE integrity_batches SET undone_at = ? WHERE id = ?",
                             (_now(), int(batch_id)))
            conn.commit()
            return {"ok": failed == 0, "restored": restored, "failed": failed}
    finally:
        try:
            _OP_LOCK.release()
        except RuntimeError:
            pass


# ------------------------------------------------------------------ 定时调度

def schedule_should_run() -> bool:
    """按 integrity.cron 判断本分钟是否该跑（同分钟只跑一次）。"""
    try:
        from .cron import parse
        cfg = load_config()
        icfg = cfg.get("integrity") or {}
        if not icfg.get("enabled", False):
            return False
        spec = parse(str(icfg.get("cron") or "0 4 * * 0"))
        now = datetime.now()
        if now.minute not in spec.minutes or now.hour not in spec.hours:
            return False
        if not (now.month in spec.months and
                (spec.dom_any or now.day in spec.days) and
                (spec.dow_any or now.isoweekday() % 7 in spec.weekdays)):
            return False
        key = now.strftime("%Y-%m-%d %H:%M")
        try:
            data = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8")) if SCHEDULE_FILE.exists() else {}
        except Exception:  # noqa: BLE001
            data = {}
        return str(data.get("last_run") or "") != key
    except Exception:  # noqa: BLE001
        return False


def mark_ran() -> None:
    try:
        SCHEDULE_FILE.write_text(
            json.dumps({"last_run": datetime.now().strftime("%Y-%m-%d %H:%M")}, ensure_ascii=False),
            encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
