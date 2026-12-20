# -*- coding: utf-8 -*-
"""按模板整理影片文件（Web 整理页与 CLI 共用）。

- 计划：按模板把每个在库文件映射到目标路径（目标已存在则跳过），可选顺带复制外挂字幕；
- 执行：move / copy / hardlink / symlink，链接失败自动降级复制；move 同步更新库中路径；
- 撤销：最近一次整理记录在 ``organize_log``，可把 move 的文件移回原处并改回库中路径；
- 长任务：``start_apply`` 走 ``submit_long``，状态字典与前端轮询对齐。
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional

from .db import query_all
from .threadpool import submit_long

_ILLEGAL = '\\/:*?"<>|'
ORGANIZE_MODES = ("move", "copy", "hardlink", "symlink")
ORGANIZE_VERBS = {"move": "移动", "copy": "复制", "hardlink": "硬链接", "symlink": "软链接"}

#: 整理时可一并复制的字幕（按语言筛选用）
_SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi", ".txt"}
_ZH_SUB_HINTS = ("中字", "中文", "简体", "繁体", "chs", "cht", "zh", "cn", "chinese", "gb", "big5")


def _safe(name: str) -> str:
    # strip 必须放在截断之后：[:80] 可能恰好停在空格处，而 Windows 不允许
    # 目录名以空格结尾（mkdir 会被系统剥掉，后续按带空格路径操作就找不到了）
    s = "".join("_" if c in _ILLEGAL else c for c in (name or ""))
    return s[:80].strip().strip(".") or "unknown"


def _is_zh_sub(name: str) -> bool:
    low = str(name or "").lower()
    return any(token in low for token in _ZH_SUB_HINTS)


def sidecar_subtitles(video: Path, scope: str) -> list:
    """找出与视频同名的外挂字幕；scope = none / zh / all。"""
    if scope == "none":
        return []
    out = []
    stem = video.stem.lower()
    try:
        entries = list(video.parent.iterdir())
    except OSError:
        return out
    for p in entries:
        try:
            if not p.is_file() or p.suffix.lower() not in _SUB_EXTS:
                continue
        except OSError:
            continue
        if not p.stem.lower().startswith(stem):
            continue
        zh = _is_zh_sub(p.name)
        if scope == "zh" and not zh:
            continue
        out.append({"path": str(p), "name": p.name, "zh": zh})
    return sorted(out, key=lambda x: x["name"])


def copy_subtitle(src: Path, dst_video: Path, zh: bool) -> Path:
    """把字幕复制到整理后的视频旁，命名成 <视频名>.zh.srt 之类，播放器可自动加载。"""
    tag = ".zh" if zh else ""
    target = dst_video.with_name(dst_video.stem + tag + src.suffix)
    n = 2
    while target.exists():
        target = dst_video.with_name(f"{dst_video.stem}{tag}-{n}{src.suffix}")
        n += 1
    shutil.copy2(src, target)
    return target


def build_dst(template: str, m: dict, f: dict, root: str) -> Path:
    code = m.get("code") or "unknown"
    title = _safe(m.get("title") or code)
    studio = _safe(m.get("studio") or "Unknown")
    actresses = [str(a) for a in (m.get("actresses") or []) if str(a).strip()]
    actress = _safe(actresses[0]) if actresses else "Unknown"
    all_actresses = _safe(" / ".join(actresses)) if actresses else "Unknown"
    prefix = code.split("-")[0] if "-" in code else code
    ext = Path(f["path"]).suffix
    part = f.get("part") or 1
    suffix = f"-{part}" if part and part > 1 else ""
    dst_dir = template.format(studio=studio, code=code, title=title, prefix=prefix,
                              actress=actress, actresses=all_actresses)
    dst_name = f"{code}{suffix}{ext}"
    return Path(root) / dst_dir / dst_name


def place_file(mode: str, src: Path, dst: Path) -> str:
    """按整理模式放置单个文件，返回实际生效的模式。

    链接模式建链失败（hardlink 跨盘、Windows 未开开发者模式 / 非管理员）时
    自动降级为复制，保证批量任务不因个别文件中断。
    """
    if mode == "move":
        src.replace(dst)
        return "move"
    if mode == "copy":
        shutil.copy2(src, dst)
        return "copy"
    try:
        if mode == "hardlink":
            os.link(src, dst)
        else:
            os.symlink(src, dst)
        return mode
    except OSError as e:
        # EXDEV=跨盘硬链；EPERM/EACCES/winerror 1314=Windows 建链权限不足
        if getattr(e, "errno", None) in (errno.EXDEV, errno.EPERM, errno.EACCES) \
                or getattr(e, "winerror", None) == 1314:
            shutil.copy2(src, dst)
            return "copy"
        raise


def build_plan(conn, root: str, template: str, subtitle: str = "none") -> List[Dict[str, Any]]:
    """生成整理方案（只读）：返回 [{file_id, movie_id, code, title, src, dst, subs}]。"""
    root = str(root or "").strip()
    template = str(template or "").strip()
    if not root:
        raise ValueError("请先选择整理目标根目录")
    if not template:
        raise ValueError("请填写路径模板，例如 {studio}/{code}")
    try:
        template.format(studio="x", code="x", title="x", prefix="x", actress="x", actresses="x")
    except (KeyError, IndexError, ValueError) as exc:
        raise ValueError("模板占位符不合法：%s（可用 {studio} {code} {title} {prefix} {actress} {actresses}）"
                         % exc)
    movies = query_all(conn, "SELECT * FROM movies WHERE has_code = 1")
    plan: List[Dict[str, Any]] = []
    used: set = set()
    for m in movies:
        m["actresses"] = [r["name"] for r in query_all(
            conn,
            "SELECT a.name FROM movie_actress ma JOIN actresses a ON a.id = ma.actress_id "
            "WHERE ma.movie_id = ? ORDER BY a.id", (m["id"],))]
        files = query_all(conn, "SELECT * FROM movie_files WHERE movie_id = ? AND missing = 0 "
                                "AND COALESCE(kind,'local') <> 'online'", (m["id"],))
        for f in files:
            dst = build_dst(template, m, f, root)
            if dst.exists():
                continue
            if PurePosixPath(str(dst)) == PurePosixPath(f["path"]):
                continue
            # 同一番号多版本会映射到同一个目标文件名：加序号避免同批互相覆盖（数据丢失）
            key = str(dst).replace("\\", "/").lower()
            if key in used:
                n = 2
                while True:
                    cand = dst.with_name("%s (%d)%s" % (dst.stem, n, dst.suffix))
                    ck = str(cand).replace("\\", "/").lower()
                    if not cand.exists() and ck not in used:
                        dst, key = cand, ck
                        break
                    n += 1
            used.add(key)
            plan.append({"file_id": f["id"], "movie_id": m["id"],
                         "code": m.get("code") or "", "title": m.get("title") or "",
                         "src": f["path"], "dst": str(dst),
                         "subs": sidecar_subtitles(Path(f["path"]), subtitle)})
    return plan


def apply_plan(conn, plan: List[Dict[str, Any]], mode: str,
               progress_cb=None, should_cancel=None) -> Dict[str, Any]:
    """执行整理方案，记录 organize_log 以便撤销。返回统计与失败明细。"""
    if mode not in ORGANIZE_MODES:
        raise ValueError("不支持的整理模式：%s" % mode)
    verb = ORGANIZE_VERBS[mode]
    done = 0
    fallback = 0
    failed: List[Dict[str, str]] = []
    undo_items: List[Dict[str, Any]] = []
    total = len(plan)
    for idx, item in enumerate(plan, 1):
        if should_cancel and should_cancel():
            break
        src, dst = Path(item["src"]), Path(item["dst"])
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            actual = place_file(mode, src, dst)
            if actual == "copy" and mode != "copy":
                fallback += 1
            sub_copies: List[Dict[str, str]] = []
            for sub in item.get("subs") or []:
                try:
                    target = copy_subtitle(Path(sub["path"]), dst, bool(sub.get("zh")))
                    sub_copies.append({"src": str(sub["path"]), "dst": str(target)})
                except Exception:  # noqa: BLE001 字幕复制失败不影响视频
                    pass
            if mode == "move":
                conn.execute("UPDATE movie_files SET path = ? WHERE id = ?", (str(dst), item["file_id"]))
                conn.execute("UPDATE movies SET folder = ? WHERE id = ?",
                             (str(dst.parent), item["movie_id"]))
            undo_items.append({"file_id": item["file_id"], "movie_id": item["movie_id"],
                               "src": str(src), "dst": str(dst), "actual": actual,
                               "subs": sub_copies})
            done += 1
            conn.commit()
        except Exception as exc:  # noqa: BLE001 单文件失败不影响整批
            failed.append({"src": str(src), "dst": str(dst), "error": str(exc)[:160]})
        if progress_cb:
            try:
                progress_cb(done=idx, total=total, percent=int(idx * 100 / total) if total else 100,
                            message="%s %d/%d" % (verb, idx, total))
            except Exception:
                pass
    log_id = 0
    if undo_items:
        cur = conn.execute(
            "INSERT INTO organize_log(mode, root, template, items_json) VALUES (?,?,?,?)",
            (mode, "", "", json.dumps(undo_items, ensure_ascii=False)))
        log_id = int(cur.lastrowid or 0)
    conn.commit()
    return {"done": done, "failed": failed, "fallback": fallback, "total": total,
            "log_id": log_id, "mode": mode}


def undo_last(conn) -> Dict[str, Any]:
    """撤销最近一次未撤销的整理：move 移回原路径并改回库中路径；复制 / 链接删除目标文件。"""
    row = conn.execute(
        "SELECT * FROM organize_log WHERE COALESCE(undone_at, '') = '' ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return {"ok": False, "message": "没有可撤销的整理记录"}
    log = dict(row)
    try:
        items = json.loads(log.get("items_json") or "[]")
    except Exception:
        items = []
    restored = 0
    removed = 0
    failed: List[Dict[str, str]] = []
    for it in reversed(items):
        src, dst = Path(it["src"]), Path(it["dst"])
        actual = it.get("actual") or log.get("mode") or "move"
        try:
            if actual == "move":
                if dst.exists() and not src.exists():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    dst.replace(src)
                    conn.execute("UPDATE movie_files SET path = ? WHERE id = ?", (str(src), it["file_id"]))
                    conn.execute("UPDATE movies SET folder = ? WHERE id = ?",
                                 (str(src.parent), it["movie_id"]))
                    restored += 1
            else:
                if dst.exists():
                    dst.unlink()
                    removed += 1
            for sub in it.get("subs") or []:
                try:
                    sp = Path(sub["dst"])
                    if sp.exists():
                        sp.unlink()
                except OSError:
                    pass
        except Exception as exc:  # noqa: BLE001
            failed.append({"dst": str(dst), "error": str(exc)[:160]})
    conn.execute("UPDATE organize_log SET undone_at = datetime('now','localtime') WHERE id = ?",
                 (int(log["id"]),))
    conn.commit()
    return {"ok": True, "restored": restored, "removed": removed, "failed": failed,
            "mode": log.get("mode"), "log_id": int(log["id"])}


# ------------------------------------------------------------------ 后台任务（Web 整理页）

_JOB: Dict[str, Any] = {
    "running": False, "total": 0, "done": 0, "percent": 0, "message": "",
    "cancel": False, "started_at": 0, "finished_at": 0,
    "done_count": 0, "failed": 0, "fallback": 0, "log_id": 0, "error": "",
}
_LOCK = threading.Lock()


def _set(**kw) -> None:
    with _LOCK:
        _JOB.update(kw)


def state() -> Dict[str, Any]:
    with _LOCK:
        out = dict(_JOB)
    out["failed"] = out.get("failed") if isinstance(out.get("failed"), int) else len(out.get("failed") or [])
    return out


def cancel() -> Dict[str, Any]:
    _set(cancel=True, message="正在取消…")
    return state()


def start_apply(root: str, template: str, mode: str, subtitle: str = "none") -> Dict[str, Any]:
    """启动一次整理（长任务）。重复点击返回同一任务。"""
    with _LOCK:
        if _JOB.get("running"):
            return dict(_JOB)
        _JOB.update({"running": True, "total": 0, "done": 0, "percent": 0,
                     "message": "准备整理方案…", "cancel": False,
                     "started_at": int(time.time()), "finished_at": 0,
                     "done_count": 0, "failed": 0, "fallback": 0, "log_id": 0, "error": ""})
    submit_long(_run_apply, root, template, mode, subtitle)
    return state()


def _run_apply(root: str, template: str, mode: str, subtitle: str) -> None:
    from .db import connect
    conn = connect()
    try:
        plan = build_plan(conn, root, template, subtitle)
        _set(total=len(plan), message="开始整理 %d 个文件…" % len(plan))
        if not plan:
            _set(running=False, finished_at=int(time.time()), percent=100,
                 message="没有需要整理的文件（目标路径都已存在或已在位）")
            return
        res = apply_plan(conn, plan, mode,
                         progress_cb=lambda **kw: _set(**kw),
                         should_cancel=lambda: bool(state().get("cancel")))
        msg = "完成：%s %d 个文件" % (ORGANIZE_VERBS.get(mode, mode), res["done"])
        if res["fallback"]:
            msg += "，其中 %d 个降级为复制" % res["fallback"]
        if res["failed"]:
            msg += "，%d 个失败" % len(res["failed"])
        _set(running=False, finished_at=int(time.time()), percent=100,
             done_count=res["done"], failed=len(res["failed"]), fallback=res["fallback"],
             log_id=res["log_id"], message=msg)
    except Exception as exc:  # noqa: BLE001 任务线程不能静默死掉
        _set(running=False, finished_at=int(time.time()), error=str(exc)[:200],
             message="整理失败：%s" % str(exc)[:160])
    finally:
        try:
            conn.close()
        except Exception:
            pass
