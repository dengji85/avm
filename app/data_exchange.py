# -*- coding: utf-8 -*-
"""JSON 全量导出与智能合并导入。

导出只含「与机器/路径无关」的条目：影片元数据、分类关系（按名字）、收藏/观看标记、
观看进度与会话、精彩时刻、片单归属；不含文件路径、封面文件与缓存译文。
导入按 番号（code_norm）→ key 匹配已有影片：已存在的只补空字段、合并关系与标记，
不存在的新建（无本地文件记录）；默认先 ``apply=False`` 预览差异，再由用户确认应用。
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List, Optional

from . import __version__ as APP_VERSION
from .db import db, query_all, query_one

FORMAT = "avm-data"
VERSION = 1
MAX_MOVIES = 20000


def _code_norm(code: Any) -> str:
    from .store import _smart_code
    try:
        return str(_smart_code(code) or "").strip().lower()
    except Exception:
        return str(code or "").strip().lower()


def _tags_ai(raw: Any) -> List[str]:
    try:
        v = json.loads(raw or "[]") if isinstance(raw, str) else raw
    except Exception:
        return []
    return [str(x) for x in (v or []) if str(x or "").strip()][:20]


# ------------------------------------------------------------------ 导出

def export_data() -> Dict[str, Any]:
    with db() as conn:
        movies = query_all(
            conn,
            "SELECT * FROM movies WHERE COALESCE(archived_at,'') = '' ORDER BY id")
        ids = [int(m["id"]) for m in movies]
        if not ids:
            return {"format": FORMAT, "version": VERSION, "exported_at":
                    time.strftime("%Y-%m-%d %H:%M:%S"), "app_version": APP_VERSION,
                    "movies": [], "collections": []}
        act: Dict[int, List[str]] = {}
        for r in query_all(
                conn, "SELECT ma.movie_id, a.name FROM movie_actress ma "
                      "JOIN actresses a ON a.id = ma.actress_id "
                      "JOIN movies m ON m.id = ma.movie_id "
                      "WHERE COALESCE(m.archived_at,'') = ''"):
            act.setdefault(int(r["movie_id"]), []).append(str(r["name"] or ""))
        gen: Dict[int, List[str]] = {}
        for r in query_all(
                conn, "SELECT mg.movie_id, g.name FROM movie_genre mg "
                      "JOIN genres g ON g.id = mg.genre_id "
                      "JOIN movies m ON m.id = mg.movie_id "
                      "WHERE COALESCE(m.archived_at,'') = ''"):
            gen.setdefault(int(r["movie_id"]), []).append(str(r["name"] or ""))
        tgs: Dict[int, List[str]] = {}
        for r in query_all(
                conn, "SELECT mt.movie_id, t.name FROM movie_tag mt "
                      "JOIN tags t ON t.id = mt.tag_id "
                      "JOIN movies m ON m.id = mt.movie_id "
                      "WHERE COALESCE(m.archived_at,'') = '' "
                      "AND COALESCE(mt.suppressed, 0) = 0 AND COALESCE(t.hidden, 0) = 0"):
            tgs.setdefault(int(r["movie_id"]), []).append(str(r["name"] or ""))
        studios = {int(r["id"]): str(r["name"] or "") for r in query_all(
            conn, "SELECT id, name FROM studios")}
        series = {int(r["id"]): str(r["name"] or "") for r in query_all(
            conn, "SELECT id, name FROM series")}
        prog = {int(r["movie_id"]): {
            "position": float(r["position"] or 0), "duration": float(r["duration"] or 0),
            "finished": int(r["finished"] or 0), "updated_at": r["updated_at"] or "",
        } for r in query_all(conn, "SELECT * FROM watch_progress")}
        markers: Dict[int, List[Dict[str, Any]]] = {}
        for r in query_all(conn, "SELECT * FROM movie_markers ORDER BY movie_id, sort, id"):
            markers.setdefault(int(r["movie_id"]), []).append({
                "start_sec": float(r["start_sec"] or 0), "end_sec": float(r["end_sec"] or 0),
                "label": r["label"] or "", "kind": r["kind"] or "marker",
                "color": r["color"] or "", "sort": int(r["sort"] or 0),
                "is_primary": int(r["is_primary"] or 0),
            })
        sessions: Dict[int, List[Dict[str, Any]]] = {}
        for r in query_all(
                conn, "SELECT movie_id, started_at, ended_at, start_pos, end_pos, "
                      "watched_sec, finished, method FROM watch_sessions "
                      "WHERE movie_id IS NOT NULL ORDER BY id"):
            sessions.setdefault(int(r["movie_id"]), []).append({
                "started_at": r["started_at"] or "", "ended_at": r["ended_at"] or "",
                "start_pos": float(r["start_pos"] or 0), "end_pos": float(r["end_pos"] or 0),
                "watched_sec": float(r["watched_sec"] or 0),
                "finished": int(r["finished"] or 0), "method": r["method"] or "external",
            })
        coll_rows = query_all(conn, "SELECT id, name FROM collections ORDER BY id")
        coll_items: Dict[int, List[str]] = {}
        for r in query_all(conn, "SELECT ci.collection_id, m.key FROM collection_items ci "
                                 "JOIN movies m ON m.id = ci.movie_id"):
            coll_items.setdefault(int(r["collection_id"]), []).append(str(r["key"] or ""))
        keys = {int(m["id"]): str(m["key"] or "") for m in movies}

    out_movies: List[Dict[str, Any]] = []
    for m in movies:
        mid = int(m["id"])
        out_movies.append({
            "key": keys[mid], "code": m.get("code") or "",
            "has_code": int(m.get("has_code") or 0),
            "title": m.get("title") or "", "original_title": m.get("original_title") or "",
            "plot": m.get("plot") or "", "plot_source": m.get("plot_source") or "",
            "release_date": m.get("release_date") or "", "year": m.get("year"),
            "runtime": int(m.get("runtime") or 0), "director": m.get("director") or "",
            "rating": float(m.get("rating") or 0),
            "favorite": int(m.get("favorite") or 0), "watched": int(m.get("watched") or 0),
            "watchlist": int(m.get("watchlist") or 0),
            "uncensored": int(m.get("uncensored") or 0), "leak": int(m.get("leak") or 0),
            "hd4k": int(m.get("hd4k") or 0), "vr": int(m.get("vr") or 0),
            "subtitle": int(m.get("subtitle") or 0), "note": m.get("note") or "",
            "tags_ai": _tags_ai(m.get("tags_ai")),
            "studio": studios.get(m.get("studio_id"), ""),
            "publisher": studios.get(m.get("publisher_id"), ""),
            "series": series.get(m.get("series_id"), ""),
            "actresses": sorted(set(act.get(mid, []))),
            "genres": sorted(set(gen.get(mid, []))),
            "tags": sorted(set(tgs.get(mid, []))),
            "progress": prog.get(mid),
            "markers": markers.get(mid, []),
            "watch_sessions": sessions.get(mid, []),
        })
    collections = [{"name": c["name"], "movies": sorted(set(coll_items.get(int(c["id"]), [])))}
                   for c in coll_rows]
    return {
        "format": FORMAT, "version": VERSION,
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "app_version": APP_VERSION,
        "count": len(out_movies),
        "movies": out_movies, "collections": collections,
    }


# ------------------------------------------------------------------ 导入 / 智能合并

def _name_id(conn, table: str, name: Any) -> int:
    n = str(name or "").strip()[:120]
    if not n:
        return 0
    row = conn.execute("SELECT id FROM %s WHERE name = ?" % table, (n,)).fetchone()
    if row:
        return int(row[0])
    cur = conn.execute("INSERT INTO %s(name) VALUES(?)" % table, (n,))
    return int(cur.lastrowid)


def _clean(v: Any, limit: int = 5000) -> str:
    return str(v or "").strip()[:limit]


def _int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def import_data(data: Dict[str, Any], apply: bool = False) -> Dict[str, Any]:
    """导入 JSON 并智能合并；apply=False 只计算差异预览，不写库。"""
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("不是片匣导出的数据文件（缺少 format=avm-data）")
    if _int(data.get("version"), 0) > VERSION:
        raise ValueError("数据文件来自更新版本的片匣，无法导入")
    items = data.get("movies")
    if not isinstance(items, list):
        raise ValueError("数据文件缺少 movies 列表")
    if len(items) > MAX_MOVIES:
        raise ValueError("数据文件条目过多（上限 %d）" % MAX_MOVIES)
    colls = data.get("collections") if isinstance(data.get("collections"), list) else []

    summary = {"movies_in": len(items), "create": 0, "update": 0, "unchanged": 0,
               "collections_create": 0, "collections_add": 0}
    changes: List[Dict[str, Any]] = []
    apply = bool(apply)

    with db() as conn:
        existing = query_all(conn, "SELECT * FROM movies")
        by_code: Dict[str, Dict[str, Any]] = {}
        by_key: Dict[str, Dict[str, Any]] = {}
        for m in existing:
            cn = str(m.get("code_norm") or "").strip().lower()
            if cn:
                by_code[cn] = m
            if m.get("key"):
                by_key[str(m["key"])] = m

        rel_cache: Dict[str, Dict[str, int]] = {}

        def link_names(target_id: int, table: str, col: str, names: List[str],
                       fields: List[str]) -> None:
            src_table = {"actress": "actresses", "genre": "genres", "tag": "tags"}[table]
            for name in names:
                n = _clean(name, 120)
                if not n:
                    continue
                ids = rel_cache.setdefault(table, {})
                nid = ids.get(n)
                if nid is None:
                    row = conn.execute("SELECT id FROM %s WHERE name = ?" % src_table,
                                       (n,)).fetchone()
                    nid = int(row[0]) if row else _name_id(conn, src_table, n)
                    ids[n] = nid
                exists = conn.execute(
                    "SELECT 1 FROM movie_%s WHERE movie_id = ? AND %s = ?" % (table, col),
                    (target_id, nid)).fetchone() if table in ("actress", "genre") else None
                if table in ("actress", "genre"):
                    if not exists:
                        conn.execute("INSERT OR IGNORE INTO movie_%s(movie_id, %s) VALUES(?,?)"
                                     % (table, col), (target_id, nid))
                        fields.append("%s:%s" % (table, n))
                else:
                    row = conn.execute("SELECT 1 FROM movie_tag WHERE movie_id = ? AND tag_id = ?",
                                       (target_id, nid)).fetchone()
                    if not row:
                        conn.execute(
                            "INSERT INTO movie_tag(movie_id, tag_id, origin, confidence, origins) "
                            "VALUES(?,?,'import',100,'[]')", (target_id, nid))
                        fields.append("tag:%s" % n)

        for raw in items:
            if not isinstance(raw, dict):
                continue
            code = _clean(raw.get("code"), 80)
            cn = _code_norm(code)
            key = _clean(raw.get("key"), 300)
            cur = by_code.get(cn) if cn else None
            if cur is None and key:
                cur = by_key.get(key)
            names = {
                "actresses": [str(x) for x in (raw.get("actresses") or [])][:60]
                if isinstance(raw.get("actresses"), list) else [],
                "genres": [str(x) for x in (raw.get("genres") or [])][:60]
                if isinstance(raw.get("genres"), list) else [],
                "tags": [str(x) for x in (raw.get("tags") or [])][:120]
                if isinstance(raw.get("tags"), list) else [],
            }
            if cur is not None:
                mid = int(cur["id"])
                fields: List[str] = []
                sets: List[str] = []
                args: List[Any] = []
                for col, limit in (("title", 500), ("original_title", 500), ("plot", 5000),
                                   ("release_date", 40), ("director", 200),
                                   ("plot_source", 40)):
                    v = _clean(raw.get(col), limit)
                    if col == "plot_source" and not _clean(raw.get("plot"), 5000):
                        continue
                    if v and not _clean(cur.get(col), limit):
                        sets.append("%s = ?" % col)
                        args.append(v)
                        fields.append(col)
                for col in ("year", "runtime"):
                    v = _int(raw.get(col), 0)
                    if v and not _int(cur.get(col), 0):
                        sets.append("%s = ?" % col)
                        args.append(v)
                        fields.append(col)
                rating = _float(raw.get("rating"), 0)
                if rating > 0 and _float(cur.get("rating"), 0) <= 0:
                    sets.append("rating = ?")
                    args.append(min(5.0, rating))
                    fields.append("rating")
                for col in ("favorite", "watched", "watchlist", "uncensored", "leak", "hd4k",
                            "vr", "subtitle"):
                    if _int(raw.get(col), 0) and not _int(cur.get(col), 0):
                        sets.append("%s = 1" % col)
                        fields.append(col)
                note = _clean(raw.get("note"), 2000)
                cur_note = _clean(cur.get("note"), 2000)
                if note and note not in cur_note:
                    merged_note = (cur_note + "\n" + note) if cur_note else note
                    sets.append("note = ?")
                    args.append(merged_note[:2000])
                    fields.append("note")
                merged_ai = list(dict.fromkeys([*_tags_ai(cur.get("tags_ai")),
                                                *_tags_ai(raw.get("tags_ai"))]))
                if merged_ai and len(merged_ai) != len(_tags_ai(cur.get("tags_ai"))):
                    sets.append("tags_ai = ?")
                    args.append(json.dumps(merged_ai[:12], ensure_ascii=False))
                    fields.append("tags_ai")
                for col, table in (("studio", "studios"), ("publisher", "studios"),
                                   ("series", "series")):
                    nm = _clean(raw.get(col), 120)
                    if nm and (cur.get(col + "_id") in (None, 0)):
                        nid = _name_id(conn, table, nm) if apply else 0
                        if apply:
                            sets.append("%s_id = ?" % col)
                            args.append(nid)
                        fields.append(col)
                if sets and apply:
                    sets.append("updated_at = datetime('now','localtime')")
                    conn.execute("UPDATE movies SET %s WHERE id = ?" % ", ".join(sets),
                                 (*args, mid))
                if fields and apply:
                    for table, col in (("actress", "actress_id"), ("genre", "genre_id")):
                        link_names(mid, table, col,
                                   names["actresses" if table == "actress" else "genres"], fields)
                    link_names(mid, "tag", "tag_id", names["tags"], fields)

                # 观看进度与记录
                p = raw.get("progress") if isinstance(raw.get("progress"), dict) else None
                if p:
                    curp = query_one(conn, "SELECT * FROM watch_progress WHERE movie_id = ?", (mid,))
                    pos = _float(p.get("position"), 0)
                    fin = _int(p.get("finished"), 0)
                    better = curp is None or (fin and not _int(curp.get("finished"), 0)) \
                        or pos > _float(curp.get("position"), 0)
                    if better:
                        fields.append("progress")
                        if apply:
                            conn.execute(
                                "INSERT INTO watch_progress(movie_id, position, duration, finished) "
                                "VALUES(?,?,?,?) ON CONFLICT(movie_id) DO UPDATE SET "
                                "position=excluded.position, duration=excluded.duration, "
                                "finished=excluded.finished",
                                (mid, pos, _float(p.get("duration"), 0), fin))
                ws = raw.get("watch_sessions") if isinstance(raw.get("watch_sessions"), list) else []
                for s in ws[:500]:
                    if not isinstance(s, dict):
                        continue
                    sta = _clean(s.get("started_at"), 30)
                    if not sta:
                        continue
                    dup = conn.execute(
                        "SELECT 1 FROM watch_sessions WHERE movie_id = ? AND started_at = ? "
                        "AND watched_sec = ?", (mid, sta, _float(s.get("watched_sec"), 0))).fetchone()
                    if dup:
                        continue
                    fields.append("session")
                    if apply:
                        conn.execute(
                            "INSERT INTO watch_sessions(movie_id, started_at, ended_at, start_pos, "
                            "end_pos, watched_sec, finished, method) VALUES(?,?,?,?,?,?,?,?)",
                            (mid, sta, _clean(s.get("ended_at"), 30), _float(s.get("start_pos"), 0),
                             _float(s.get("end_pos"), 0), _float(s.get("watched_sec"), 0),
                             _int(s.get("finished"), 0), _clean(s.get("method"), 20) or "external"))
                mk = raw.get("markers") if isinstance(raw.get("markers"), list) else []
                for m in mk[:200]:
                    if not isinstance(m, dict):
                        continue
                    sta = _float(m.get("start_sec"), 0)
                    end = _float(m.get("end_sec"), 0)
                    label = _clean(m.get("label"), 200)
                    dup = conn.execute(
                        "SELECT 1 FROM movie_markers WHERE movie_id = ? AND ABS(start_sec - ?) < 0.5 "
                        "AND ABS(end_sec - ?) < 0.5 AND COALESCE(label,'') = ?",
                        (mid, sta, end, label)).fetchone()
                    if dup:
                        continue
                    fields.append("marker")
                    if apply:
                        conn.execute(
                            "INSERT INTO movie_markers(movie_id, start_sec, end_sec, label, kind, "
                            "color, sort, is_primary) VALUES(?,?,?,?,?,?,?,?)",
                            (mid, sta, end, label, _clean(m.get("kind"), 20) or "marker",
                             _clean(m.get("color"), 20), _int(m.get("sort"), 0),
                             _int(m.get("is_primary"), 0)))
                # 名称关系即使目标已有也补一遍（用于 dry-run 之外的实际新增）
                if apply:
                    for table, col in (("actress", "actress_id"), ("genre", "genre_id")):
                        link_names(mid, table, col,
                                   names["actresses" if table == "actress" else "genres"], fields)
                    link_names(mid, "tag", "tag_id", names["tags"], fields)
                if fields:
                    summary["update"] += 1
                    if len(changes) < 200:
                        changes.append({"action": "update", "id": mid,
                                        "code": cur.get("code") or code,
                                        "title": cur.get("title") or "", "fields": fields[:30]})
                else:
                    summary["unchanged"] += 1
                if apply:
                    cur["code_norm"] = cn or cur.get("code_norm")
                    cur["key"] = cur["key"]
                continue

            # ---- 新建影片（仅 apply 时落库；无本地文件记录）
            summary["create"] += 1
            if len(changes) < 200:
                changes.append({"action": "create", "code": code,
                                "title": _clean(raw.get("title"), 500),
                                "fields": ["movie", "relations"]})
            if not apply:
                continue
            new_key = key
            if not new_key or query_one(conn, "SELECT 1 FROM movies WHERE key = ?", (new_key,)):
                base = cn or _clean(raw.get("title"), 80) or "movie"
                new_key = "imp-" + hashlib.sha1(
                    ("%s|%s" % (base, time.time())).encode("utf-8")).hexdigest()[:16]
            studio_id = _name_id(conn, "studios", raw.get("studio"))
            publisher_id = _name_id(conn, "studios", raw.get("publisher"))
            series_id = _name_id(conn, "series", raw.get("series"))
            cur_m = conn.execute(
                "INSERT INTO movies(key, code, code_norm, has_code, title, original_title, plot, "
                "plot_source, release_date, year, runtime, director, rating, favorite, watched, "
                "watchlist, uncensored, leak, hd4k, vr, subtitle, note, tags_ai, studio_id, "
                "publisher_id, series_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_key, code, cn, _int(raw.get("has_code"), 1 if cn else 0),
                 _clean(raw.get("title"), 500), _clean(raw.get("original_title"), 500),
                 _clean(raw.get("plot"), 5000), _clean(raw.get("plot_source"), 40) or "import",
                 _clean(raw.get("release_date"), 40), _int(raw.get("year"), 0) or None,
                 _int(raw.get("runtime"), 0), _clean(raw.get("director"), 200),
                 min(5.0, max(0.0, _float(raw.get("rating"), 0))),
                 _int(raw.get("favorite"), 0), _int(raw.get("watched"), 0),
                 _int(raw.get("watchlist"), 0), _int(raw.get("uncensored"), 0),
                 _int(raw.get("leak"), 0), _int(raw.get("hd4k"), 0), _int(raw.get("vr"), 0),
                 _int(raw.get("subtitle"), 0), _clean(raw.get("note"), 2000),
                 json.dumps(_tags_ai(raw.get("tags_ai"))[:12], ensure_ascii=False),
                 studio_id or None, publisher_id or None, series_id or None))
            mid = int(cur_m.lastrowid)
            fields = []
            for table, col in (("actress", "actress_id"), ("genre", "genre_id")):
                link_names(mid, table, col,
                           names["actresses" if table == "actress" else "genres"], fields)
            link_names(mid, "tag", "tag_id", names["tags"], fields)
            p = raw.get("progress")
            if isinstance(p, dict):
                conn.execute(
                    "INSERT OR REPLACE INTO watch_progress(movie_id, position, duration, finished) "
                    "VALUES(?,?,?,?)", (mid, _float(p.get("position"), 0),
                                        _float(p.get("duration"), 0), _int(p.get("finished"), 0)))
            for s in (raw.get("watch_sessions") if isinstance(raw.get("watch_sessions"), list) else [])[:500]:
                if isinstance(s, dict) and _clean(s.get("started_at"), 30):
                    conn.execute(
                        "INSERT INTO watch_sessions(movie_id, started_at, ended_at, start_pos, "
                        "end_pos, watched_sec, finished, method) VALUES(?,?,?,?,?,?,?,?)",
                        (mid, _clean(s.get("started_at"), 30), _clean(s.get("ended_at"), 30),
                         _float(s.get("start_pos"), 0), _float(s.get("end_pos"), 0),
                         _float(s.get("watched_sec"), 0), _int(s.get("finished"), 0),
                         _clean(s.get("method"), 20) or "external"))
            for m in (raw.get("markers") if isinstance(raw.get("markers"), list) else [])[:200]:
                if isinstance(m, dict):
                    conn.execute(
                        "INSERT INTO movie_markers(movie_id, start_sec, end_sec, label, kind, "
                        "color, sort, is_primary) VALUES(?,?,?,?,?,?,?,?)",
                        (mid, _float(m.get("start_sec"), 0), _float(m.get("end_sec"), 0),
                         _clean(m.get("label"), 200), _clean(m.get("kind"), 20) or "marker",
                         _clean(m.get("color"), 20), _int(m.get("sort"), 0),
                         _int(m.get("is_primary"), 0)))
            by_key[new_key] = {"id": mid, "key": new_key, "code": code, "code_norm": cn,
                               "title": raw.get("title") or ""}
            if cn:
                by_code[cn] = by_key[new_key]

        # ---- 片单
        for c in colls:
            if not isinstance(c, dict):
                continue
            cname = _clean(c.get("name"), 120)
            mkeys = [str(x) for x in (c.get("movies") or []) if str(x or "").strip()][:5000] \
                if isinstance(c.get("movies"), list) else []
            if not cname or not mkeys:
                continue
            row = conn.execute("SELECT id FROM collections WHERE name = ? AND "
                               "COALESCE(kind,'manual') = 'manual'", (cname,)).fetchone()
            if not row:
                summary["collections_create"] += 1
                if not apply:
                    continue
                cur = conn.execute("INSERT INTO collections(name, kind) VALUES(?, 'manual')",
                                   (cname,))
                cid = int(cur.lastrowid)
            else:
                cid = int(row[0])
            added_any = False
            for k in mkeys:
                mrow = by_key.get(k)
                if not mrow:
                    continue
                mid = int(mrow["id"]) if isinstance(mrow, dict) and mrow.get("id") else 0
                if not mid or not apply:
                    continue
                cur2 = conn.execute(
                    "INSERT OR IGNORE INTO collection_items(collection_id, movie_id) VALUES(?,?)",
                    (cid, mid))
                added_any = added_any or bool(cur2.rowcount)
            if added_any:
                summary["collections_add"] += 1

    return {"ok": True, "apply": apply, "summary": summary, "changes": changes}
