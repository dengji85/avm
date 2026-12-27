# -*- coding: utf-8 -*-
"""影片级重复合并与撤销。

把 source 影片的全部文件、在线来源、外部 ID、标签/演员/类型关系、观看记录、
字幕、精彩时刻、片单归属与翻译缓存并入 target，然后删除 source 行。
合并前的 source 整行与关系快照、迁走的明细 id 写入 ``movie_merge_log``，
撤销时按快照把 source 重建并把迁走的记录移回（文件/字幕/标记素材同步搬回）。
"""
from __future__ import annotations

import json
import os
import shutil
from typing import Any, Dict, List, Optional

from .config import COVER_DIR, DATA_DIR
from .db import db, query_all, query_one


# ------------------------------------------------------------------ 候选

def duplicate_groups() -> Dict[str, Any]:
    """疑似重复的影片分组。

    两组规则：
    - **同番号**：归一后的 ``code_norm`` 相同，强候选；
    - **同标题**：仅当该标题下没有多个不同番号时才参与，避免把系列名 / 通用名
      （如「TayTO AVS Museum 01」「NOWATERMARK」）下的不同作品误并；没有番号的
      记录可以靠标题与同标题的单条有番号记录归到一组。
    """
    with db() as conn:
        rows = query_all(
            conn,
            "SELECT m.id, m.code, m.code_norm, m.title, m.size, m.created_at, m.cover, "
            "  (SELECT COUNT(*) FROM movie_files f WHERE f.movie_id = m.id "
            "   AND COALESCE(f.missing,0) = 0 AND COALESCE(f.kind,'local') <> 'online') AS files "
            "FROM movies m WHERE COALESCE(m.archived_at,'') = '' ORDER BY m.id")
    by_id = {int(r["id"]): r for r in rows}
    parent = {mid: mid for mid in by_id}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    by_code: Dict[str, List[int]] = {}
    for r in rows:
        cn = str(r.get("code_norm") or "").strip()
        if cn:
            by_code.setdefault(cn, []).append(int(r["id"]))
    for ids in by_code.values():
        for other in ids[1:]:
            union(ids[0], other)

    title_of: Dict[int, str] = {}
    by_title: Dict[str, List[int]] = {}
    for r in rows:
        t = " ".join(str(r.get("title") or "").lower().split())
        if len(t) >= 4:
            by_title.setdefault(t, []).append(int(r["id"]))
    for t, ids in by_title.items():
        # 同标题下出现两个及以上不同番号：视为系列 / 通用标题，不合并
        codes = {str(by_id[i].get("code_norm") or "").strip() for i in ids}
        codes.discard("")
        if len(codes) > 1:
            continue
        for i in ids:
            title_of[i] = t
            union(ids[0], i)

    components: Dict[int, List[int]] = {}
    for mid in by_id:
        components.setdefault(find(mid), []).append(mid)

    groups: List[Dict[str, Any]] = []
    for comp in components.values():
        if len(comp) < 2:
            continue
        comp.sort()
        dup_codes = sorted({
            str(by_id[i].get("code_norm") or "").strip()
            for i in comp
            if str(by_id[i].get("code_norm") or "").strip()
            and len(by_code.get(str(by_id[i].get("code_norm") or "").strip(), [])) >= 2
        })
        if dup_codes:
            reason, key = "code", ",".join(dup_codes)
        else:
            titles = [title_of[i] for i in comp if title_of.get(i)]
            reason = "title"
            key = (max(titles, key=titles.count) if titles else "")[:60]
        items = [dict(by_id[i]) for i in comp]
        groups.append({"key": key, "reason": reason, "movies": items})
    groups.sort(key=lambda g: -len(g["movies"]))
    return {"ok": True, "groups": groups, "count": len(groups)}


def logs(limit: int = 30) -> Dict[str, Any]:
    with db() as conn:
        rows = query_all(
            conn,
            "SELECT * FROM movie_merge_log ORDER BY id DESC LIMIT ?",
            (max(1, min(100, int(limit))),))
    out: List[Dict[str, Any]] = []
    for r in rows:
        try:
            snap = json.loads(r.get("source_json") or "{}")
            moved = json.loads(r.get("moved_json") or "{}")
        except Exception:
            snap, moved = {}, {}
        src = snap.get("movie") or {}
        tgt = snap.get("target") or {}
        out.append({
            "id": int(r["id"]),
            "source_id": int(r["source_id"]),
            "target_id": int(r["target_id"]),
            "source_code": src.get("code") or "",
            "source_title": src.get("title") or "",
            "target_code": tgt.get("code") or "",
            "target_title": tgt.get("title") or "",
            "created_at": r.get("created_at") or "",
            "undone_at": r.get("undone_at") or "",
            "counts": {
                "files": len(moved.get("file_ids") or []),
                "sources": len(moved.get("source_ids") or []),
                "tags": len(moved.get("tags") or []),
                "markers": len(moved.get("markers") or []),
                "subtitles": len(moved.get("subtitles") or []),
            },
        })
    return {"ok": True, "items": out}


# ------------------------------------------------------------------ 素材搬迁

def _remap_sub_path(path: str, from_id: int, to_id: int) -> str:
    p = str(path or "")
    for sep in ("/", "\\"):
        seg = "%ssubs%s%d%s" % (sep, sep, int(from_id), sep)
        if seg in p:
            return p.replace(seg, "%ssubs%s%d%s" % (sep, sep, int(to_id), sep), 1)
    return p


def _move_marker_assets(marker_ids: List[int], from_movie: int, to_movie: int) -> None:
    if not marker_ids:
        return
    sdir = COVER_DIR / "marker" / str(int(from_movie))
    ddir = COVER_DIR / "marker" / str(int(to_movie))
    if not sdir.is_dir():
        return
    try:
        ddir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    for mid in marker_ids:
        for ext in (".jpg", ".mp4"):
            sp = sdir / ("%d%s" % (int(mid), ext))
            if not sp.is_file():
                continue
            dp = ddir / sp.name
            try:
                if dp.exists():
                    dp.unlink()
                shutil.move(str(sp), str(dp))
            except OSError:
                pass
    try:
        sdir.rmdir()
    except OSError:
        pass


def _move_file(src: str, dst: str) -> None:
    try:
        s = str(src or "")
        d = str(dst or "")
        if not s or not d or s == d or not os.path.isfile(s):
            return
        parent = os.path.dirname(d)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.exists(d):
            os.remove(d)
        shutil.move(s, d)
    except OSError:
        pass


def _row_insert(conn, table: str, row: Dict[str, Any], replace: bool = False) -> None:
    cols = [c for c in row.keys()]
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    conn.execute("%s INTO %s(%s) VALUES(%s)" % (
        verb, table, ",".join(cols), ",".join("?" for _ in cols)),
        [row[c] for c in cols])


def _rel_ids(conn, table: str, col: str, mid: int) -> set:
    return {int(r[0]) for r in conn.execute(
        "SELECT %s FROM %s WHERE movie_id = ?" % (col, table), (int(mid),))}


# ------------------------------------------------------------------ 合并

def preview(source_id: int, target_id: int) -> Dict[str, Any]:
    """合并前影响预览（只读）。"""
    source_id, target_id = int(source_id), int(target_id)
    if source_id == target_id:
        raise ValueError("不能把影片合并到自己")
    with db() as conn:
        src = query_one(conn, "SELECT id, code, title, size FROM movies WHERE id = ?", (source_id,))
        tgt = query_one(conn, "SELECT id, code, title, size FROM movies WHERE id = ?", (target_id,))
        if not src:
            raise ValueError("要被合并的影片不存在")
        if not tgt:
            raise ValueError("要保留的影片不存在")
        counts = {}
        for key, table in (("files", "movie_files"), ("sources", "movie_sources"),
                           ("external_ids", "movie_external_ids"), ("tags", "movie_tag"),
                           ("sessions", "watch_sessions"), ("markers", "movie_markers"),
                           ("subtitles", "movie_subtitles")):
            counts[key] = int(conn.execute(
                "SELECT COUNT(*) FROM %s WHERE movie_id = ?" % table, (source_id,)).fetchone()[0])
    return {"ok": True, "source": src, "target": tgt, "move": counts}


def merge_movies(source_id: int, target_id: int) -> Dict[str, Any]:
    source_id, target_id = int(source_id), int(target_id)
    if source_id == target_id:
        raise ValueError("不能把影片合并到自己")
    marker_ids: List[int] = []
    sub_moves: List[tuple] = []
    with db() as conn:
        src = query_one(conn, "SELECT * FROM movies WHERE id = ?", (source_id,))
        tgt = query_one(conn, "SELECT * FROM movies WHERE id = ?", (target_id,))
        if not src:
            raise ValueError("要被合并的影片不存在")
        if not tgt:
            raise ValueError("要保留的影片不存在")

        src_act = _rel_ids(conn, "movie_actress", "actress_id", source_id)
        tgt_act = _rel_ids(conn, "movie_actress", "actress_id", target_id)
        src_gen = _rel_ids(conn, "movie_genre", "genre_id", source_id)
        tgt_gen = _rel_ids(conn, "movie_genre", "genre_id", target_id)
        src_tag_rows = query_all(conn, "SELECT * FROM movie_tag WHERE movie_id = ?", (source_id,))
        tgt_tag_ids = _rel_ids(conn, "movie_tag", "tag_id", target_id)
        src_colls = [int(r["collection_id"]) for r in query_all(
            conn, "SELECT collection_id FROM collection_items WHERE movie_id = ?", (source_id,))]
        tgt_colls = {int(r["collection_id"]) for r in query_all(
            conn, "SELECT collection_id FROM collection_items WHERE movie_id = ?", (target_id,))}
        src_progress = query_one(conn, "SELECT * FROM watch_progress WHERE movie_id = ?", (source_id,))
        src_markers = query_all(conn, "SELECT * FROM movie_markers WHERE movie_id = ?", (source_id,))
        src_subs = query_all(conn, "SELECT * FROM movie_subtitles WHERE movie_id = ?", (source_id,))
        src_trs = query_all(conn, "SELECT * FROM movie_translations WHERE movie_id = ?", (source_id,))
        src_aliases = query_all(conn, "SELECT * FROM movie_aliases WHERE movie_id = ?", (source_id,))

        file_ids = [int(r[0]) for r in conn.execute(
            "SELECT id FROM movie_files WHERE movie_id = ?", (source_id,))]
        conn.execute("UPDATE movie_files SET movie_id = ? WHERE movie_id = ?", (target_id, source_id))

        # 在线来源：同站同页的重复项直接丢掉，其余并入 target
        moved_src_ids: List[int] = []
        tkeys = {(r["site"], r["site_id"], r["page_url"], r["play_url"]) for r in query_all(
            conn, "SELECT site, site_id, page_url, play_url FROM movie_sources WHERE movie_id = ?",
            (target_id,))}
        for r in query_all(conn, "SELECT * FROM movie_sources WHERE movie_id = ?", (source_id,)):
            key = (r["site"], r["site_id"], r["page_url"], r["play_url"])
            if key in tkeys:
                continue
            tkeys.add(key)
            conn.execute("UPDATE movie_sources SET movie_id = ? WHERE id = ?", (target_id, r["id"]))
            moved_src_ids.append(int(r["id"]))

        moved_ext_ids: List[int] = []
        ekeys = {(r["site"], r["site_id"], r["endpoint"]) for r in query_all(
            conn, "SELECT site, site_id, endpoint FROM movie_external_ids WHERE movie_id = ?",
            (target_id,))}
        for r in query_all(conn, "SELECT * FROM movie_external_ids WHERE movie_id = ?", (source_id,)):
            key = (r["site"], r["site_id"], r["endpoint"])
            if key in ekeys:
                continue
            ekeys.add(key)
            conn.execute("UPDATE movie_external_ids SET movie_id = ? WHERE id = ?", (target_id, r["id"]))
            moved_ext_ids.append(int(r["id"]))

        for table, col, s_ids, t_ids in (
                ("movie_actress", "actress_id", src_act, tgt_act),
                ("movie_genre", "genre_id", src_gen, tgt_gen)):
            for x in s_ids - t_ids:
                conn.execute("INSERT OR IGNORE INTO %s(movie_id, %s) VALUES(?,?)" % (table, col),
                             (target_id, x))
            conn.execute("DELETE FROM %s WHERE movie_id = ?" % table, (source_id,))

        moved_tag_ids: List[int] = []
        for r in src_tag_rows:
            tid = int(r["tag_id"])
            if tid in tgt_tag_ids:
                conn.execute("DELETE FROM movie_tag WHERE movie_id = ? AND tag_id = ?",
                             (source_id, tid))
            else:
                conn.execute("UPDATE movie_tag SET movie_id = ? WHERE movie_id = ? AND tag_id = ?",
                             (target_id, source_id, tid))
                moved_tag_ids.append(tid)

        session_ids = [int(r[0]) for r in conn.execute(
            "SELECT id FROM watch_sessions WHERE movie_id = ?", (source_id,))]
        conn.execute("UPDATE watch_sessions SET movie_id = ? WHERE movie_id = ?",
                     (target_id, source_id))

        progress_moved = False
        if src_progress:
            has_tgt = conn.execute("SELECT 1 FROM watch_progress WHERE movie_id = ?",
                                   (target_id,)).fetchone()
            if has_tgt:
                conn.execute("DELETE FROM watch_progress WHERE movie_id = ?", (source_id,))
            else:
                conn.execute("UPDATE watch_progress SET movie_id = ? WHERE movie_id = ?",
                             (target_id, source_id))
                progress_moved = True

        marker_ids = [int(r["id"]) for r in src_markers]
        for r in src_markers:
            thumb = str(r.get("thumb") or "").replace(
                "marker/%d/" % source_id, "marker/%d/" % target_id)
            preview_path = str(r.get("preview") or "").replace(
                "marker/%d/" % source_id, "marker/%d/" % target_id)
            conn.execute("UPDATE movie_markers SET movie_id = ?, thumb = ?, preview = ? WHERE id = ?",
                         (target_id, thumb, preview_path, r["id"]))

        subtitle_ids: List[int] = []
        for r in src_subs:
            old = str(r.get("file_path") or "")
            new = _remap_sub_path(old, source_id, target_id)
            conn.execute("UPDATE movie_subtitles SET movie_id = ?, file_path = ? WHERE id = ?",
                         (target_id, new, r["id"]))
            subtitle_ids.append(int(r["id"]))
            if old != new:
                sub_moves.append((old, new))

        moved_colls = [c for c in src_colls if c not in tgt_colls]
        for cid in moved_colls:
            conn.execute("INSERT OR IGNORE INTO collection_items(collection_id, movie_id) "
                         "VALUES(?,?)", (cid, target_id))
        conn.execute("DELETE FROM collection_items WHERE movie_id = ?", (source_id,))
        conn.execute("DELETE FROM collection_playhead WHERE movie_id = ?", (source_id,))
        conn.execute("UPDATE collections SET cover_movie_id = ? WHERE cover_movie_id = ?",
                     (target_id, source_id))

        for r in src_trs:
            conn.execute(
                "INSERT OR IGNORE INTO movie_translations(movie_id, lang, field, source_hash, "
                "source_text, text, model, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (target_id, r["lang"], r["field"], r["source_hash"], r["source_text"],
                 r["text"], r["model"], r["updated_at"]))
        conn.execute("DELETE FROM movie_translations WHERE movie_id = ?", (source_id,))
        conn.execute("UPDATE movie_aliases SET movie_id = ? WHERE movie_id = ?",
                     (target_id, source_id))

        # 目标缺失的字段用源补齐；布尔标记取或
        fill_cols = ("original_title", "plot", "plot_source", "ai_plot_at", "release_date",
                     "year", "runtime", "studio_id", "publisher_id", "series_id", "director",
                     "rating", "cover", "folder", "note")
        sets: List[str] = []
        args: List[Any] = []
        for col in fill_cols:
            tv, sv = tgt.get(col), src.get(col)
            if tv in (None, "", 0, "0") and sv not in (None, "", 0, "0"):
                sets.append("%s = ?" % col)
                args.append(sv)
        for col in ("favorite", "watched", "watchlist", "uncensored", "hd4k", "vr", "subtitle"):
            if int(src.get(col) or 0) and not int(tgt.get(col) or 0):
                sets.append("%s = 1" % col)
        try:
            t_ai = json.loads(tgt.get("tags_ai") or "[]") or []
            s_ai = json.loads(src.get("tags_ai") or "[]") or []
            merged_ai = list(dict.fromkeys([*t_ai, *s_ai]))
            if merged_ai and len(merged_ai) != len(t_ai):
                sets.append("tags_ai = ?")
                args.append(json.dumps(merged_ai, ensure_ascii=False))
        except Exception:
            pass
        if sets:
            sets.append("updated_at = datetime('now','localtime')")
            conn.execute("UPDATE movies SET %s WHERE id = ?" % ", ".join(sets), (*args, target_id))

        snapshot = {
            "movie": src,
            "target": {"id": target_id, "code": tgt.get("code"), "title": tgt.get("title")},
            "actress": sorted(src_act), "genre": sorted(src_gen),
            "tags": src_tag_rows, "markers": src_markers, "subtitles": src_subs,
            "translations": src_trs, "collections": src_colls, "progress": src_progress,
            "aliases": src_aliases,
        }
        moved = {
            "file_ids": file_ids, "source_ids": moved_src_ids, "external_ids": moved_ext_ids,
            "sessions": session_ids, "progress_moved": progress_moved,
            "markers": marker_ids, "subtitles": subtitle_ids, "tags": moved_tag_ids,
            "collections": moved_colls,
            "actress": sorted(src_act - tgt_act), "genre": sorted(src_gen - tgt_gen),
        }
        cur = conn.execute(
            "INSERT INTO movie_merge_log(source_id, target_id, source_json, moved_json) "
            "VALUES(?,?,?,?)",
            (source_id, target_id, json.dumps(snapshot, ensure_ascii=False),
             json.dumps(moved, ensure_ascii=False)))
        log_id = int(cur.lastrowid)
        conn.execute("DELETE FROM movies WHERE id = ?", (source_id,))

    # 素材搬迁放事务之后（失败不影响数据合并）
    _move_marker_assets(marker_ids, source_id, target_id)
    for old, new in sub_moves:
        _move_file(old, new)
    return {"ok": True, "log_id": log_id, "source_id": source_id, "target_id": target_id,
            "moved": {"files": len(file_ids), "sources": len(moved_src_ids),
                      "tags": len(moved_tag_ids), "markers": len(marker_ids),
                      "subtitles": len(subtitle_ids)}}


# ------------------------------------------------------------------ 撤销

def undo_merge(log_id: int) -> Dict[str, Any]:
    log_id = int(log_id)
    marker_moves: List[tuple] = []
    sub_moves: List[tuple] = []
    with db() as conn:
        log = query_one(conn, "SELECT * FROM movie_merge_log WHERE id = ?", (log_id,))
        if not log:
            raise ValueError("合并记录不存在")
        if log.get("undone_at"):
            raise ValueError("该合并已撤销过")
        try:
            snap = json.loads(log.get("source_json") or "{}")
            moved = json.loads(log.get("moved_json") or "{}")
        except Exception:
            raise ValueError("合并记录损坏，无法撤销")
        source_id = int(log["source_id"])
        target_id = int(log["target_id"])
        if query_one(conn, "SELECT 1 FROM movies WHERE id = ?", (source_id,)):
            raise ValueError("源影片已存在（可能已手动重建），无法撤销")
        if not query_one(conn, "SELECT 1 FROM movies WHERE id = ?", (target_id,)):
            raise ValueError("保留的影片已不存在，无法撤销")
        movie = snap.get("movie") or {}
        if not movie:
            raise ValueError("合并记录缺少源影片快照")
        cur_cols = {r[1] for r in conn.execute("PRAGMA table_info(movies)").fetchall()}
        use = [c for c in movie.keys() if c in cur_cols]
        conn.execute("INSERT INTO movies(%s) VALUES(%s)" % (
            ",".join(use), ",".join("?" for _ in use)), [movie[c] for c in use])

        # 关系
        for table, col, key in (("movie_actress", "actress_id", "actress"),
                                ("movie_genre", "genre_id", "genre")):
            for x in moved.get(key) or []:
                conn.execute("DELETE FROM %s WHERE movie_id = ? AND %s = ?" % (table, col),
                             (target_id, x))
            for x in snap.get(key) or []:
                conn.execute("INSERT OR IGNORE INTO %s(movie_id, %s) VALUES(?,?)" % (table, col),
                             (source_id, x))

        for tid in moved.get("tags") or []:
            conn.execute("DELETE FROM movie_tag WHERE movie_id = ? AND tag_id = ?", (target_id, tid))
        for row in snap.get("tags") or []:
            r = dict(row)
            r["movie_id"] = source_id
            _row_insert(conn, "movie_tag", r, replace=True)

        for key, table in (("file_ids", "movie_files"), ("source_ids", "movie_sources"),
                           ("external_ids", "movie_external_ids"), ("sessions", "watch_sessions")):
            ids = [int(x) for x in (moved.get(key) or [])]
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                conn.execute("UPDATE %s SET movie_id = ? WHERE id IN (%s)" % (
                    table, ",".join("?" for _ in chunk)), (source_id, *chunk))

        if moved.get("progress_moved"):
            conn.execute("UPDATE watch_progress SET movie_id = ? WHERE movie_id = ?",
                         (source_id, target_id))
        elif snap.get("progress"):
            r = dict(snap["progress"])
            r["movie_id"] = source_id
            _row_insert(conn, "watch_progress", r, replace=True)

        for row in snap.get("markers") or []:
            r = dict(row)
            r["movie_id"] = source_id
            conn.execute("UPDATE movie_markers SET movie_id = ?, thumb = ?, preview = ? WHERE id = ?",
                         (source_id, r.get("thumb") or "", r.get("preview") or "", r["id"]))
            marker_moves.append((int(r["id"]), target_id, source_id))

        for row in snap.get("subtitles") or []:
            r = dict(row)
            old_now = _remap_sub_path(str(r.get("file_path") or ""), source_id, target_id)
            conn.execute("UPDATE movie_subtitles SET movie_id = ?, file_path = ? WHERE id = ?",
                         (source_id, r.get("file_path") or "", r["id"]))
            if str(r.get("file_path") or "") != old_now:
                sub_moves.append((old_now, str(r.get("file_path") or "")))

        for cid in moved.get("collections") or []:
            conn.execute("DELETE FROM collection_items WHERE collection_id = ? AND movie_id = ?",
                         (int(cid), target_id))
        for cid in snap.get("collections") or []:
            conn.execute("INSERT OR IGNORE INTO collection_items(collection_id, movie_id) "
                         "VALUES(?,?)", (int(cid), source_id))

        for row in snap.get("translations") or []:
            r = dict(row)
            r["movie_id"] = source_id
            _row_insert(conn, "movie_translations", r, replace=True)

        for row in snap.get("aliases") or []:
            r = dict(row)
            r["movie_id"] = source_id
            _row_insert(conn, "movie_aliases", r)

        conn.execute("UPDATE movie_merge_log SET undone_at = datetime('now','localtime') "
                     "WHERE id = ?", (log_id,))

    for mid, frm, to in marker_moves:
        _move_marker_assets([mid], frm, to)
    for old, new in sub_moves:
        _move_file(old, new)
    return {"ok": True, "log_id": log_id, "restored_id": source_id, "target_id": target_id}
