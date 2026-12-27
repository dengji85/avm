# -*- coding: utf-8 -*-
"""应用内回收站：删除的影片文件先移到同盘隐藏目录，可在「最近删除」里一键还原。

为什么不用系统回收站：Windows 回收站 / macOS 废纸篓 / Linux XDG 没有统一的
「按原路径还原」接口，应用自己管一个同盘目录反而能「一键还原 + 过期自动清理」。
（影片删除的 ``trash_file`` 仍沿用系统回收站，记录进同一张表，仅提示去系统回收站恢复。）

- 位置：文件所在媒体库根目录下的 ``.avm_trash/``（同盘 rename，不复制）；
  不在任何媒体库根下时退到 ``data/trash/``；
- 记录：``deleted_files`` 表（原路径、文件行快照、删除方式、回收站路径、时间）；
- 过期：``library.trash_keep_days``（默认 30 天），启动与列表时清理；
- 扫描时跳过 ``.avm_trash``（见 ``scanner.iter_video_files``）。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import DATA_DIR, load_config, roots_to_scan

TRASH_DIR_NAME = ".avm_trash"
DEFAULT_KEEP_DAYS = 30


def _norm(p: str) -> str:
    return str(p or "").replace("\\", "/").lower().rstrip("/")


def trash_dir_for(path: str, cfg: Optional[Dict[str, Any]] = None) -> Path:
    """同盘回收站目录：落在文件所属媒体库根下的 ``.avm_trash``；找不到根就退到 data/trash。"""
    cfg = cfg or load_config()
    np = _norm(path)
    best = ""
    for root in roots_to_scan(cfg):
        nr = _norm(root)
        if nr and (np == nr or np.startswith(nr + "/")) and len(nr) > len(best):
            best = nr
    if best:
        # 保留原始大小写：用配置里的根路径（不是归一化后的小写）
        for root in roots_to_scan(cfg):
            if _norm(root) == best:
                return Path(root) / TRASH_DIR_NAME
    return Path(DATA_DIR) / "trash"


def _snapshot_row(row: Optional[Dict[str, Any]]) -> str:
    if not row:
        return ""
    keep = {}
    for k in ("id", "movie_id", "path", "filename", "size", "mtime", "part", "quick_hash",
              "full_hash", "hash_state", "hash_at", "probe_state", "probe_note", "probe_at",
              "kind", "sub_tracks", "sub_probe_at", "strm_url"):
        if k in row:
            keep[k] = row.get(k)
    try:
        return json.dumps(keep, ensure_ascii=False)
    except Exception:
        return ""


def _record(conn, *, movie_id: int, file_id: int, code: str, title: str, path: str,
            trash_path: str, size: int, mode: str, file_row: Optional[Dict[str, Any]] = None,
            note: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO deleted_files(movie_id, file_id, code, title, path, trash_path, size, mode, note, file_json) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (int(movie_id or 0), int(file_id or 0), str(code or "")[:80], str(title or "")[:200],
         str(path or ""), str(trash_path or ""), int(size or 0), str(mode or "app"),
         str(note or "")[:200], _snapshot_row(file_row)))
    return int(cur.lastrowid or 0)


def _file_meta(conn, file_id: int) -> Tuple[Dict[str, Any], str, str]:
    """取文件行 + 所属影片的番号 / 标题。"""
    if not file_id:
        return {}, "", ""
    row = conn.execute("SELECT * FROM movie_files WHERE id = ?", (int(file_id),)).fetchone()
    if not row:
        return {}, "", ""
    f = dict(row)
    m = conn.execute("SELECT code, title FROM movies WHERE id = ?", (f.get("movie_id"),)).fetchone()
    return f, str(m["code"] if m else ""), str(m["title"] if m else "")


def move_to_trash(path: str, cfg: Optional[Dict[str, Any]] = None) -> Tuple[bool, str, str]:
    """把文件移入应用回收站。返回 (ok, 回收站路径, 失败原因)。"""
    src = Path(str(path or ""))
    if not str(path or "").strip():
        return False, "", "路径为空"
    if not src.exists():
        return True, "", ""          # 文件本来就不在了，按已删除处理
    dst_dir = trash_dir_for(str(path), cfg)
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / ("%d_%s" % (int(time.time() * 1000), src.name))
        n = 2
        while dst.exists():
            dst = dst_dir / ("%d_%d_%s" % (int(time.time() * 1000), n, src.name))
            n += 1
        shutil.move(str(src), str(dst))
        return True, str(dst), ""
    except Exception as exc:  # noqa: BLE001
        return False, "", "移入回收站失败（%s）" % type(exc).__name__


def delete_file(conn, path: str, *, file_id: int = 0, movie_id: int = 0, code: str = "",
                title: str = "", size: int = 0, mode: str = "dedupe",
                cfg: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """删除一个磁盘文件并记录到「最近删除」。

    ``library.delete_to_recycle_bin`` 为真（默认）→ 移入应用回收站（可还原）；
    为假 → 永久删除（记录仍保留，用于审计）。
    返回 (ok, 失败原因)；文件本来就不存在视为成功。
    """
    cfg = cfg or load_config()
    if not str(path or "").strip():
        return False, "路径为空"
    file_row, m_code, m_title = _file_meta(conn, file_id)
    code = code or m_code
    title = title or m_title
    size = int(size or (file_row.get("size") or 0))
    exists = os.path.exists(path)
    if exists and bool((cfg.get("library") or {}).get("delete_to_recycle_bin", True)):
        ok, trash_path, err = move_to_trash(path, cfg)
        if not ok:
            return False, err
        _record(conn, movie_id=movie_id or int(file_row.get("movie_id") or 0), file_id=file_id,
                code=code, title=title, path=path, trash_path=trash_path, size=size,
                mode="app", file_row=file_row, note=mode)
        return True, ""
    if exists:
        try:
            os.remove(path)
        except OSError as exc:
            return False, "删除失败（%s）" % type(exc).__name__
    _record(conn, movie_id=movie_id or int(file_row.get("movie_id") or 0), file_id=file_id,
            code=code, title=title, path=path, trash_path="", size=size,
            mode="permanent", file_row=file_row, note=mode)
    return True, ""


def record_system_trash(conn, path: str, *, file_id: int = 0, movie_id: int = 0, size: int = 0,
                        note: str = "") -> None:
    """记录一次「移入系统回收站」的删除（还原需到系统回收站操作）。"""
    file_row, code, title = _file_meta(conn, file_id)
    _record(conn, movie_id=movie_id or int(file_row.get("movie_id") or 0), file_id=file_id,
            code=code, title=title, path=path, trash_path="", size=int(size or (file_row.get("size") or 0)),
            mode="system", file_row=file_row, note=note)


def record_permanent(conn, path: str, *, file_id: int = 0, movie_id: int = 0, size: int = 0,
                     note: str = "") -> None:
    """记录一次永久删除。"""
    file_row, code, title = _file_meta(conn, file_id)
    _record(conn, movie_id=movie_id or int(file_row.get("movie_id") or 0), file_id=file_id,
            code=code, title=title, path=path, trash_path="", size=int(size or (file_row.get("size") or 0)),
            mode="permanent", file_row=file_row, note=note)


def list_deleted(conn, limit: int = 100) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, movie_id, file_id, code, title, path, trash_path, size, mode, note, "
        "deleted_at, restored_at FROM deleted_files ORDER BY id DESC LIMIT ?",
        (max(1, min(500, int(limit or 100))),)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        tp = d.get("trash_path") or ""
        d["restorable"] = bool(d.get("mode") == "app" and not d.get("restored_at")
                               and tp and os.path.exists(tp))
        out.append(d)
    return out


def restore(conn, deleted_id: int) -> Dict[str, Any]:
    """把一条「应用回收站」记录还原回原路径，并恢复数据库记录。"""
    row = conn.execute("SELECT * FROM deleted_files WHERE id = ?", (int(deleted_id),)).fetchone()
    if not row:
        return {"ok": False, "message": "记录不存在"}
    d = dict(row)
    if d.get("restored_at"):
        return {"ok": False, "message": "已经恢复过了"}
    if d.get("mode") != "app":
        return {"ok": False, "message": "该文件删除时未进入应用回收站，请到系统回收站恢复"}
    trash_path = str(d.get("trash_path") or "")
    if not trash_path or not os.path.exists(trash_path):
        return {"ok": False, "message": "回收站中的文件已不存在（可能已过期清理）"}
    orig = str(d.get("path") or "")
    if not orig:
        return {"ok": False, "message": "缺少原路径"}
    if os.path.exists(orig):
        return {"ok": False, "message": "原路径已存在同名文件，请先处理后再恢复"}
    try:
        Path(orig).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(trash_path, orig)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": "恢复失败（%s）" % type(exc).__name__}
    # 恢复文件记录：存在就标记 missing=0；不存在（已被清理）就按快照重新插入
    fid = int(d.get("file_id") or 0)
    frow = None
    try:
        snap = json.loads(d.get("file_json") or "{}")
        if isinstance(snap, dict):
            frow = snap
    except Exception:
        frow = None
    restored_file = False
    if fid:
        cur = conn.execute("SELECT id FROM movie_files WHERE id = ?", (fid,)).fetchone()
        if cur:
            conn.execute("UPDATE movie_files SET missing = 0, missing_since = '', path = ? WHERE id = ?",
                         (orig, fid))
            restored_file = True
        elif frow:
            cols = [k for k in ("id", "movie_id", "path", "filename", "size", "mtime", "part",
                                "quick_hash", "full_hash", "hash_state", "hash_at",
                                "probe_state", "probe_note", "probe_at",
                                "kind", "sub_tracks", "sub_probe_at", "strm_url")
                    if k in frow]
            if "id" in cols and "movie_id" in cols:
                vals = [frow.get(c) for c in cols]
                conn.execute(
                    "INSERT INTO movie_files(%s, missing) VALUES (%s, 0)"
                    % (",".join(cols), ",".join("?" * len(cols))), vals)
                restored_file = True
    conn.execute("UPDATE deleted_files SET restored_at = datetime('now','localtime') WHERE id = ?",
                 (int(deleted_id),))
    conn.commit()
    return {"ok": True, "path": orig, "file_restored": restored_file}


def purge_expired(conn, cfg: Optional[Dict[str, Any]] = None) -> int:
    """清理超过保留天数的回收站文件与记录。返回清掉的文件数。"""
    cfg = cfg or load_config()
    try:
        days = int((cfg.get("library") or {}).get("trash_keep_days", DEFAULT_KEEP_DAYS) or DEFAULT_KEEP_DAYS)
    except (TypeError, ValueError):
        days = DEFAULT_KEEP_DAYS
    if days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    removed = 0
    rows = conn.execute(
        "SELECT id, trash_path FROM deleted_files WHERE mode = 'app' AND COALESCE(restored_at, '') = '' "
        "AND trash_path <> ''").fetchall()
    for r in rows:
        tp = str(r["trash_path"] or "")
        try:
            if tp and os.path.exists(tp) and os.path.getmtime(tp) < cutoff:
                os.remove(tp)
                removed += 1
        except OSError:
            continue
    # 记录保留（列表里显示「已过期」），只清理文件；太老的记录一并删掉
    try:
        conn.execute("DELETE FROM deleted_files WHERE deleted_at < datetime('now','localtime', ?)",
                     ("-%d days" % max(days * 3, 90),))
    except Exception:
        pass
    conn.commit()
    return removed
