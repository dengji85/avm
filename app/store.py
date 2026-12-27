# -*- coding: utf-8 -*-
"""数据访问层：影片的增删改查、分类归并、检索与统计。"""
from __future__ import annotations

from datetime import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from . import subprobe, subtitles
from .concepts import canonical_term, expand_term
from .db import query_all, query_one, scalar

_TAXONOMY = {"actresses", "genres", "studios", "series", "tags"}

_REL_META = {
    "actress": ("movie_actress", "actress_id", "actresses"),
    "genre": ("movie_genre", "genre_id", "genres"),
    "tag": ("movie_tag", "tag_id", "tags"),
}

SORTS = {
    "added_desc": "m.created_at DESC, m.id DESC",
    "added_asc": "m.created_at ASC, m.id ASC",
    "code_asc": "m.code ASC, m.id ASC",
    "code_desc": "m.code DESC, m.id DESC",
    "date_desc": "(m.release_date = '') ASC, m.release_date DESC",
    "date_asc": "(m.release_date = '') ASC, m.release_date ASC",
    "size_desc": "m.size DESC",
    "size_asc": "m.size ASC",
    "rating_desc": "m.rating DESC, m.id DESC",
    "title_asc": "m.title ASC",
    "play_desc": "m.play_count DESC, m.id DESC",
    "random": "RANDOM()",
    "actress_count_desc": "(SELECT COUNT(*) FROM movie_actress mc WHERE mc.movie_id = m.id) DESC, m.id DESC",
    # 来源维度排序：可播优先 / 最近校验 / 来源最多
    "available_first": ("((EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id = m.id "
                        "AND f.missing = 0 AND COALESCE(f.kind,'local') <> 'online')) "
                        "OR (EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id "
                        "AND ms.available = 1 AND ms.play_url <> '' "
                        "AND ms.status NOT IN ('invalid','unsupported')))) DESC, m.id DESC"),
    "checked_desc": "(SELECT MAX(ms.last_checked) FROM movie_sources ms WHERE ms.movie_id = m.id) DESC, m.id DESC",
    "sites_desc": "(SELECT COUNT(*) FROM movie_sources ms WHERE ms.movie_id = m.id) DESC, m.id DESC",
}

FLAG_CLAUSES = {
    "subtitle": "m.subtitle = 1",
    # 真实内嵌中文字幕（区别于 JavBus 标注的 subtitle）
    "embedzh": "m.embed_sub_zh = 1",
    "uncensored": "m.uncensored = 1",
    "leak": "m.leak = 1",
    "hd4k": "m.hd4k = 1",
    "vr": "m.vr = 1",
    "favorite": "m.favorite = 1",
    "watched": "m.watched = 1",
    "watchlist": "m.watchlist = 1",
    "unwatched": "m.watched = 0",
    "hascover": "m.cover <> ''",
    "nocover": "m.cover = ''",
    "scraped": "m.scraped_at <> ''",
    "noscrape": "m.scraped_at = ''",
    "nocode": "m.has_code = 0",
    "multi": "m.id IN (SELECT movie_id FROM movie_actress GROUP BY movie_id HAVING COUNT(*) >= 2)",
    # 在线来源（浏览器接入）：登记过在线来源（页面/播放地址）的影片；
    # 「纯本地」即不含在线来源。两者是从文件/来源派生的事实，用派生查询
    # 而非冗余字段，避免双写不一致。基于 movie_sources 而非虚拟 movie_files：
    # 只登记了页面地址、还没拿到播放地址的收藏也应能被筛到。
    "online": ("EXISTS (SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id)"),
    "local": ("NOT EXISTS (SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id)"),
    # 归档影片默认被排除在所有列表外，只有显式带上这个标记才反过来「只看归档」
    "archived": "COALESCE(m.archived_at,'') <> ''",
}

# 派生来源口径（不落库，随 movie_sources / movie_files 实时变化）
_LOCAL_ALIVE = ("EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id = m.id "
                "AND f.missing = 0 AND COALESCE(f.kind,'local') <> 'online')")
_SRC_ANY = "EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id)"
_SRC_OK = ("EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id "
           "AND ms.available = 1 AND ms.play_url <> '' "
           "AND ms.status NOT IN ('invalid','unsupported'))")


def norm_name(name: Any) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip()


def _smart_code(s: Any) -> str:
    """番号智能归一：全角转半角、转小写、去掉 - _ 空格 等分隔符。
    这样 'MMC-004' / 'mmc004' / 'ＭＭＣ004' 都能互相命中。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s))
    s = s.lower()
    s = re.sub(r"[\s\-_/．.。·]", "", s)
    return s


# 分辨率质量排序，用于同番号多版本里挑选「最佳版」
_RES_ORDER = ["", "480p", "720p", "1080p", "1440p", "2160p"]


def _res_rank(label: str) -> int:
    try:
        return _RES_ORDER.index(label)
    except ValueError:
        return 0


# ----------------------------------------------------------------- 分类表


def get_or_create(conn: sqlite3.Connection, table: str, name: Any, source: str = "") -> Optional[int]:
    if table not in _TAXONOMY:
        raise ValueError(f"非法分类表: {table}")
    name = norm_name(name)
    if not name:
        return None
    if table == "genres":
        # 同一题材在不同源写法不同（絲襪 / パンスト / stockings / 裤袜），入库前先收敛。
        # 放在这里而不是刮削层：手工编辑、AI 建议转正、本地 NFO 导入都走这个入口。
        name = norm_name(canonical_term(name)) or name
    row = conn.execute(f"SELECT id FROM {table} WHERE name = ?", (name,)).fetchone()
    if row:
        return row[0]
    if table == "tags" and source:
        # 标签带来源（如 'ai' = AI 建议转正创建），供后续批量清理
        return conn.execute("INSERT INTO tags(name, source) VALUES(?, ?)", (name, source)).lastrowid
    return conn.execute(f"INSERT INTO {table}(name) VALUES(?)", (name,)).lastrowid


def ensure_tag(conn: sqlite3.Connection, name: Any) -> Optional[int]:
    """标签辅助：等价于 get_or_create(conn, 'tags', name)。"""
    return get_or_create(conn, "tags", name)


def movie_id_by_key(conn: sqlite3.Connection, key: Any) -> Optional[int]:
    """按归并键取影片 id；扫描写库后给文件名标签推导定位用。"""
    if not key:
        return None
    row = conn.execute("SELECT id FROM movies WHERE key = ?", (str(key),)).fetchone()
    return int(row[0]) if row else None


def set_relations(conn: sqlite3.Connection, movie_id: int, kind: str,
                  names: Iterable[Any], replace: bool = True, source: str = "") -> None:
    link_table, col, tax_table = _REL_META[kind]
    if replace:
        conn.execute(f"DELETE FROM {link_table} WHERE movie_id = ?", (movie_id,))
    for raw in names or []:
        rid = get_or_create(conn, tax_table, raw, source=source)
        if rid:
            conn.execute(
                f"INSERT OR IGNORE INTO {link_table}(movie_id, {col}) VALUES(?, ?)",
                (movie_id, rid),
            )


def merge_duplicate_genres(conn: sqlite3.Connection) -> Dict[str, Any]:
    """把库里已有的重复类型合并成规范名（修复历史数据）。

    入库时的归一只管新数据；老库里可能已经并存 絲襪 / パンスト / stockings 三行。
    这里按 ``canonical_term`` 把同组行找出来，把关联迁到规范行，再删掉别名行。
    幂等：没有可合并的组时返回 0，可以重复点。
    """
    rows = query_all(conn, "SELECT id, name FROM genres ORDER BY id")
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        name = str(r["name"] or "")
        canon = norm_name(canonical_term(name)) or name
        groups.setdefault(canon, []).append({"id": int(r["id"]), "name": name})

    groups_merged = 0
    removed = 0
    for canon, items in groups.items():
        if len(items) <= 1:
            continue
        # 规范行：优先已有同名行；否则复用第一条，把它改名成规范名
        keep = next((x for x in items if x["name"] == canon), items[0])
        keep_id = int(keep["id"])
        if keep["name"] != canon:
            conn.execute("UPDATE genres SET name = ? WHERE id = ?", (canon, keep_id))
        for x in items:
            aid = int(x["id"])
            if aid == keep_id:
                continue
            # 同一部片已经挂了规范行时会冲突，用 OR IGNORE 跳过重复关联
            conn.execute(
                "UPDATE OR IGNORE movie_genre SET genre_id = ? WHERE genre_id = ?",
                (keep_id, aid),
            )
            conn.execute("DELETE FROM movie_genre WHERE genre_id = ?", (aid,))
            conn.execute("DELETE FROM genres WHERE id = ?", (aid,))
            removed += 1
        groups_merged += 1
    return {"groups": groups_merged, "removed": removed}


def get_relations(conn: sqlite3.Connection, movie_id: int, kind: str) -> List[str]:
    link_table, col, tax_table = _REL_META[kind]
    hidden = (" AND COALESCE(l.suppressed, 0) = 0 AND COALESCE(t.hidden, 0) = 0"
              if kind == "tag" else "")
    rows = conn.execute(
        f"SELECT t.name FROM {link_table} l JOIN {tax_table} t ON t.id = l.{col} "
        f"WHERE l.movie_id = ?{hidden} ORDER BY t.name",
        (movie_id,),
    ).fetchall()
    return [r[0] for r in rows]


# ---- 标签溯源：origin 决定优先级，filename 推导的标签带置信度与证据 ----
_TAG_ORIGIN_PRIORITY = {"manual": 4, "scraper": 3, "filename": 2, "ai": 1, "": 0}
# 标签分类白名单：空值表示历史数据尚未分类
# topic = 旧版 avwiki 从标题提取的话题 / 化名，和官方刮削元数据分开
TAG_KINDS = ("", "meta", "topic", "custom", "derived", "ai")
_TAG_STYLES = ("", "solid", "outline", "dashed")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_TAG_ORIGIN_KIND = {"manual": "custom", "scraper": "meta", "filename": "derived", "ai": "ai"}
_TAG_ORIGIN_SOURCE = {"manual": "", "scraper": "scraper", "filename": "", "ai": "ai"}
# 标签词典的 kind 取「历史上最强来源」：人工 > 刮削 > 文件名 > AI。
# 用户后续可在标签管理器里改，自动流程只做升级、不改写更高等级的分类。
_TAG_KIND_PRIORITY = {"custom": 5, "meta": 4, "topic": 3, "derived": 2, "ai": 1, "": 0}


def _tag_origin_base(origin: Any) -> str:
    """把 scraper:javbus 这类细分来源归一成优先级用的基类。"""
    return str(origin or "").split(":", 1)[0]


def get_tag_items(conn: sqlite3.Connection, movie_id: int,
                  include_suppressed: bool = False) -> List[Dict[str, Any]]:
    """影片的标签明细：名称 + 分类 + 外观 + 来源/置信度/证据/锁定状态。"""
    where = "" if include_suppressed else (
        " AND COALESCE(mt.suppressed, 0) = 0 AND COALESCE(t.hidden, 0) = 0")
    rows = query_all(
        conn,
        "SELECT t.id, t.name, t.kind, t.color, t.text_color, t.style, t.hidden, "
        "       t.description, t.group_name, "
        "       mt.origin, mt.origins, mt.confidence, mt.evidence, mt.locked, mt.suppressed "
        "FROM movie_tag mt JOIN tags t ON t.id = mt.tag_id "
        "WHERE mt.movie_id = ?" + where + " ORDER BY t.name",
        (movie_id,),
    )
    for r in rows:
        r["kind"] = str(r.get("kind") or "")
        r["origin"] = str(r.get("origin") or "")
        origins = _parse_tag_origins(
            r.get("origins"), r.get("origin"), int(r.get("confidence") or 0),
            str(r.get("evidence") or ""))
        r["origins"] = sorted(origins.values(),
                              key=lambda x: (-_TAG_ORIGIN_PRIORITY.get(str(x["o"]), 0),
                                             -int(x.get("c") or 0)))
        r["confidence"] = int(r.get("confidence") or 0)
        r["locked"] = int(r.get("locked") or 0)
        r["suppressed"] = int(r.get("suppressed") or 0)
    return rows


def _parse_tag_origins(raw: Any, origin: Any = "", confidence: int = 0,
                       evidence: str = "") -> Dict[str, Dict[str, Any]]:
    """把 origins JSON 解析成 {基类来源: {o,c,e}}；兼容只有 origin 字段的旧记录。"""
    out: Dict[str, Dict[str, Any]] = {}
    if raw:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            data = []
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                base = _tag_origin_base(item.get("o") or item.get("origin") or "")
                if not base:
                    continue
                out[base] = {"o": base, "c": int(item.get("c") or 0),
                             "e": str(item.get("e") or "")}
    if not out and origin:
        base = _tag_origin_base(origin)
        if base:
            out[base] = {"o": base, "c": int(confidence or 0), "e": str(evidence or "")}
    return out


def _strongest_origin(origins: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    return max(origins.values(),
               key=lambda x: (_TAG_ORIGIN_PRIORITY.get(str(x.get("o") or ""), 0),
                              int(x.get("c") or 0)))


def _dump_origins(origins: Dict[str, Dict[str, Any]]) -> str:
    return json.dumps(list(origins.values()), ensure_ascii=False, separators=(",", ":"))


def set_tag_links(conn: sqlite3.Connection, movie_id: int, names: Iterable[Any],
                  origin: str = "manual", confidence: int = 0, evidence: str = "",
                  locked: int = 0, replace_origin: bool = True) -> None:
    """写入（或替换）某一来源的标签关联。

    每个影片-标签只保留一行，origins 记录所有来源，origin 是其中优先级最高的一个：
    manual > scraper > filename > ai。用户隐藏（suppressed）的标签不会被自动来源重新加回；
    用户锁定（locked）的标签也不会被更低优先级的来源覆盖。
    """
    base = _tag_origin_base(origin) or "manual"
    if base not in _TAG_ORIGIN_PRIORITY:
        base = "manual"
    desired = []
    for raw in names or []:
        name = norm_name(canonical_term(raw)) or norm_name(raw)
        if name and name not in desired:
            desired.append(name)

    if replace_origin:
        # 只移除同来源；若该标签还有其它来源（如文件名推导），降级而不是整行删除。
        # 用户隐藏/锁定的关联一律保留，避免用户操作被自动流程抹掉。
        rows = conn.execute(
            "SELECT tag_id, origin, origins, confidence, evidence, suppressed, locked "
            "FROM movie_tag WHERE movie_id = ?", (movie_id,)).fetchall()
        for r in rows:
            if int(r["suppressed"] or 0) or int(r["locked"] or 0):
                continue
            origins = _parse_tag_origins(
                r["origins"], r["origin"], r["confidence"], r["evidence"])
            if base not in origins:
                continue
            origins.pop(base, None)
            if not origins:
                conn.execute("DELETE FROM movie_tag WHERE movie_id = ? AND tag_id = ?",
                             (movie_id, int(r["tag_id"])))
                continue
            best = _strongest_origin(origins)
            conn.execute(
                "UPDATE movie_tag SET origin = ?, origins = ?, confidence = ?, evidence = ?, "
                "updated_at = datetime('now','localtime') WHERE movie_id = ? AND tag_id = ?",
                (best["o"], _dump_origins(origins), int(best.get("c") or 0),
                 str(best.get("e") or ""), movie_id, int(r["tag_id"])),
            )

    for name in desired:
        row = conn.execute("SELECT id, kind FROM tags WHERE name = ?", (name,)).fetchone()
        if row:
            tid = int(row["id"])
            cur_kind = str(row["kind"] or "")
            new_kind = _TAG_ORIGIN_KIND.get(base, "")
            if _TAG_KIND_PRIORITY.get(new_kind, 0) > _TAG_KIND_PRIORITY.get(cur_kind, 0):
                conn.execute("UPDATE tags SET kind = ? WHERE id = ?", (new_kind, tid))
        else:
            tid = int(conn.execute(
                "INSERT INTO tags(name, source, kind) VALUES(?, ?, ?)",
                (name, _TAG_ORIGIN_SOURCE.get(base, ""), _TAG_ORIGIN_KIND.get(base, "")),
            ).lastrowid)

        cur = conn.execute(
            "SELECT origin, origins, confidence, evidence, locked, suppressed "
            "FROM movie_tag WHERE movie_id = ? AND tag_id = ?",
            (movie_id, tid),
        ).fetchone()
        entry = {"o": base, "c": int(confidence or 0), "e": str(evidence or "")}
        if cur:
            if int(cur["suppressed"] or 0) and base != "manual":
                continue
            origins = _parse_tag_origins(
                cur["origins"], cur["origin"], cur["confidence"], cur["evidence"])
            origins[base] = entry
            best = _strongest_origin(origins)
            conn.execute(
                "UPDATE movie_tag SET origin = ?, origins = ?, confidence = ?, evidence = ?, "
                "locked = ?, suppressed = 0, updated_at = datetime('now','localtime') "
                "WHERE movie_id = ? AND tag_id = ?",
                (best["o"], _dump_origins(origins), int(best.get("c") or 0),
                 str(best.get("e") or ""), max(int(cur["locked"] or 0), int(locked or 0)),
                 movie_id, tid),
            )
        else:
            origins = {base: entry}
            conn.execute(
                "INSERT INTO movie_tag(movie_id, tag_id, origin, origins, confidence, evidence, "
                "locked, suppressed, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, 0, datetime('now','localtime'))",
                (movie_id, tid, base, _dump_origins(origins), int(confidence or 0),
                 evidence or "", int(locked or 0)),
            )


def replace_manual_tags(conn: sqlite3.Connection, movie_id: int, names: Iterable[Any]) -> None:
    """用户在详情页保存标签列表：新列表视为人工权威，未保留的自动标签转为隐藏。

    人工来源的旧关联直接删除；其它来源（刮削 / 文件名 / AI）改为 suppressed，
    这样后续刮削或重扫不会把用户删掉的标签又加回来。用户重新加回时恢复为 manual。
    """
    desired = []
    for raw in names or []:
        name = norm_name(canonical_term(raw)) or norm_name(raw)
        if name and name not in desired:
            desired.append(name)
    target = set(desired)
    rows = query_all(
        conn,
        "SELECT t.id, t.name, mt.origin, mt.origins, mt.confidence, mt.evidence "
        "FROM movie_tag mt JOIN tags t ON t.id = mt.tag_id WHERE mt.movie_id = ?",
        (movie_id,),
    )
    for r in rows:
        if r["name"] in target:
            continue
        origins = _parse_tag_origins(
            r["origins"], r["origin"], r["confidence"], r["evidence"])
        if _tag_origin_base(r["origin"]) == "manual":
            origins.pop("manual", None)
            if not origins:
                conn.execute("DELETE FROM movie_tag WHERE movie_id = ? AND tag_id = ?",
                             (movie_id, int(r["id"])))
                continue
            best = _strongest_origin(origins)
            conn.execute(
                "UPDATE movie_tag SET origin = ?, origins = ?, confidence = ?, evidence = ?, "
                "suppressed = 1, updated_at = datetime('now','localtime') "
                "WHERE movie_id = ? AND tag_id = ?",
                (best["o"], _dump_origins(origins), int(best.get("c") or 0),
                 str(best.get("e") or ""), movie_id, int(r["id"])),
            )
        else:
            conn.execute(
                "UPDATE movie_tag SET suppressed = 1, updated_at = datetime('now','localtime') "
                "WHERE movie_id = ? AND tag_id = ?",
                (movie_id, int(r["id"])),
            )
    for name in desired:
        set_tag_links(conn, movie_id, [name], origin="manual", locked=1, replace_origin=False)


# ----------------------------------------------------------------- 扫描入库


def _find_moved_file(conn: sqlite3.Connection, movie_id: int, parsed: Dict[str, Any],
                     size: int, quick_hash: int) -> Optional[Dict[str, Any]]:
    """在「同一影片」的缺失记录里，找出本次扫描文件对应的旧记录（移动/改名识别）。

    匹配优先级：
    1. 内容指纹 + 体积：最可靠，能覆盖「改名后移动」（需要扫描时计算指纹）；
    2. 文件名相同：只换了目录、没改名，最常见；
    3. 该影片只有唯一一条缺失记录：几乎可以确定就是它被移动/改名了。
    找不到返回 None（当作真正的全新文件）。
    """
    if quick_hash:
        r = query_one(
            conn,
            "SELECT * FROM movie_files WHERE movie_id=? AND missing=1 "
            "AND quick_hash=? AND size=? LIMIT 1",
            (movie_id, quick_hash, size))
        if r:
            return r
    r = query_one(
        conn,
        "SELECT * FROM movie_files WHERE movie_id=? AND missing=1 AND filename=? LIMIT 1",
        (movie_id, parsed["filename"]))
    if r:
        return r
    rows = query_all(
        conn,
        "SELECT * FROM movie_files WHERE movie_id=? AND missing=1 LIMIT 2",
        (movie_id,))
    if len(rows) == 1:
        return rows[0]
    return None


def upsert_scanned_file(conn: sqlite3.Connection, parsed: Dict[str, Any],
                        path: str, size: int, mtime: float, quick_hash: int = 0,
                        strm_url: str = "", sub_tracks: str = "",
                        sub_probe_at: str = "") -> str:
    """把一个扫描到的视频文件写入库，返回 'added' / 'updated' / 'unchanged'。

    ``strm_url`` 仅对 ``.strm`` 有值：文件里那一行网络地址，播放时据此直连 / 代理。
    ``sub_tracks`` / ``sub_probe_at`` 是内嵌字幕探测结果；为空表示本次没探测，
    保留库里的旧值（避免不探测的调用把已有结果清空）。
    """
    movie = query_one(conn, "SELECT * FROM movies WHERE key = ?", (parsed["key"],))
    if movie is None:
        cur = conn.execute(
            """INSERT INTO movies(key, code, code_norm, has_code, code_rule, title, folder,
                                  subtitle, uncensored, leak, hd4k, vr, resolution)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                parsed["key"], parsed["code"], _smart_code(parsed["code"]), parsed["has_code"], parsed["code_rule"],
                parsed["title"], parsed["folder"], parsed["subtitle"],
                parsed["uncensored"], parsed["leak"], parsed["hd4k"], parsed["vr"],
                parsed["resolution"],
            ),
        )
        movie_id = int(cur.lastrowid)
    else:
        movie_id = int(movie["id"])
        # 同一番号的不同版本：布尔标记取并集，分辨率取较高者
        new_res = parsed["resolution"]
        cur_res = movie["resolution"] or ""
        best_res = new_res if _res_rank(new_res) >= _res_rank(cur_res) else cur_res
        conn.execute(
            """UPDATE movies SET subtitle = MAX(subtitle, ?), uncensored = MAX(uncensored, ?),
                                 leak = MAX(leak, ?), hd4k = MAX(hd4k, ?), vr = MAX(vr, ?),
                                 resolution = ?
               WHERE id = ?""",
            (parsed["subtitle"], parsed["uncensored"], parsed["leak"],
             parsed["hd4k"], parsed["vr"], best_res, movie_id),
        )

    existing = query_one(conn, "SELECT * FROM movie_files WHERE path = ?", (path,))
    if existing is None:
        # 先判断是否「移动 / 改名」：同一影片下已有一条 missing 的旧记录。
        # 命中则原地更新路径，避免「新增一条 + 旧记录残留 missing」——
        # 后者会让详情 / 播放仍指向旧路径，表现为「提示文件不存在、无法播放」。
        moved = _find_moved_file(conn, movie_id, parsed, size, quick_hash)
        if moved:
            conn.execute(
                """UPDATE movie_files SET path = ?, filename = ?, ext = ?, part = ?,
                       size = ?, mtime = ?, missing = 0, missing_since = '', quick_hash = ?,
                       strm_url = ?, sub_tracks = ?, sub_probe_at = ?
                   WHERE id = ?""",
                (path, parsed["filename"], parsed["ext"], parsed["part"],
                 size, mtime, quick_hash, strm_url, sub_tracks, sub_probe_at,
                 moved["id"]),
            )
            result = "updated"
        else:
            conn.execute(
                """INSERT INTO movie_files(movie_id, path, filename, ext, size, mtime, part,
                                           missing, quick_hash, strm_url, sub_tracks,
                                           sub_probe_at)
                   VALUES(?,?,?,?,?,?,?,0,?,?,?,?)""",
                (movie_id, path, parsed["filename"], parsed["ext"], size, mtime,
                 parsed["part"], quick_hash, strm_url, sub_tracks, sub_probe_at),
            )
            result = "added"
    else:
        tracks_val = sub_tracks or (existing.get("sub_tracks") or "")
        probe_val = sub_probe_at or (existing.get("sub_probe_at") or "")
        if abs(float(existing["size"] or 0) - size) > 0.5 \
                or abs(float(existing["mtime"] or 0) - mtime) > 1 \
                or existing["missing"] or int(existing.get("quick_hash") or 0) != quick_hash \
                or (existing.get("strm_url") or "") != (strm_url or "") \
                or (sub_probe_at and sub_probe_at != (existing.get("sub_probe_at") or "")):
            conn.execute(
                "UPDATE movie_files SET size = ?, mtime = ?, missing = 0, missing_since = '', "
                "movie_id = ?, quick_hash = ?, strm_url = ?, sub_tracks = ?, sub_probe_at = ? "
                "WHERE id = ?",
                (size, mtime, movie_id, quick_hash, strm_url, tracks_val, probe_val,
                 existing["id"]),
            )
            result = "updated"
        else:
            result = "unchanged"

    refresh_aggregate(conn, movie_id)
    return result


def refresh_aggregate(conn: sqlite3.Connection, movie_id: int) -> None:
    # 纯在线影片的虚拟文件记录（kind='online'）不占磁盘，不计入体积与文件数
    row = conn.execute(
        "SELECT COALESCE(SUM(size),0), COUNT(*) FROM movie_files WHERE movie_id = ? "
        "AND missing = 0 AND COALESCE(kind,'local') <> 'online'",
        (movie_id,),
    ).fetchone()
    # 内嵌字幕：多文件取最优（文本中字 > 图形中字），语言取并集
    sub_rows = conn.execute(
        "SELECT sub_tracks FROM movie_files WHERE movie_id = ? AND missing = 0 "
        "AND sub_tracks <> ''", (movie_id,),
    ).fetchall()
    best = ""
    has_any = False
    langs = set()
    for r in sub_rows:
        info = subprobe.summarize(r[0])
        kind = info.get("zh") or ""
        has_any = has_any or bool(info.get("any"))
        if kind == "text":
            best = "text"
        elif kind == "image" and best != "text":
            best = "image"
        langs.update(info.get("langs") or [])
    conn.execute(
        "UPDATE movies SET size = ?, file_count = ?, embed_sub = ?, embed_sub_zh = ?, "
        "embed_sub_zh_kind = ?, embed_sub_langs = ?, updated_at = datetime('now','localtime') "
        "WHERE id = ?",
        (int(row[0]), int(row[1]), 1 if has_any else 0, 1 if best else 0, best,
         ",".join(sorted(langs)), movie_id),
    )


def _days_since(ts: str) -> float:
    """返回时间戳距今天数；解析失败返回 0（视为刚发生，宁可多保留）。"""
    from datetime import datetime
    s = (ts or "").strip()
    if not s:
        return 0.0
    for fmt, cut in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            return (datetime.now() - datetime.strptime(s[:cut], fmt)).total_seconds() / 86400.0
        except Exception:
            continue
    return 0.0


def prune_missing(conn: sqlite3.Connection, alive_paths: set[str], roots: Sequence[str],
                  grace_days: int = 0, skip_roots: Sequence[str] = ()) -> int:
    """清理「磁盘上确已消失」的文件记录，并连带清理空影片。

    grace_days > 0 时只清理「标记缺失已超过宽限期」的记录：文件刚消失（或外置盘
    临时掉线）只保留为 missing，留给用户插回磁盘 / 搬回文件恢复的机会，避免误删。
    grace_days = 0 时保持旧行为（发现即清理）。

    skip_roots：本次探测为不可用的存储根（外接盘 / NAS 掉线）。这些根下的记录
    **一律不清理**，即使宽限期已过 —— 否则「拔盘一个月」就等于自动删库。
    """
    if not roots:
        return 0
    from .roots import normalize_prefix, under_any

    skip_prefixes = [normalize_prefix(r) for r in (skip_roots or [])]
    removed = 0
    lowered_roots = [r.replace("\\", "/").lower().rstrip("/") for r in roots]
    rows = conn.execute(
        "SELECT id, path, movie_id, missing, missing_since FROM movie_files "
        "WHERE COALESCE(kind,'local') <> 'online' "
        "AND movie_id NOT IN (SELECT id FROM movies WHERE COALESCE(cold_at,'') <> '')").fetchall()
    for row in rows:
        if skip_prefixes and under_any(row["path"], skip_prefixes):
            continue  # 所在盘当前不可用：不动
        p = row["path"].replace("\\", "/").lower()
        if not any(p.startswith(r + "/") or p == r for r in lowered_roots):
            continue
        if row["path"] in alive_paths:
            continue
        if int(row["missing"] or 0) == 0:
            # 未被标记为缺失（例如直接调用清理）：保守跳过，交由扫描先标记。
            continue
        if grace_days > 0:
            since = row["missing_since"] or ""
            # 没有首次缺失时间（旧库遗留）的，视为刚发现，等下次扫描再判定。
            if not since or _days_since(since) < grace_days:
                continue
        conn.execute("DELETE FROM movie_files WHERE id = ?", (row["id"],))
        removed += 1
    # 只清「因为文件没了才变空」的影片；已归档的即使没有文件记录也要保留
    # （用户明确选择了「保留记录与历史」）。媒体文件随影片一起清掉。
    _delete_empty_movies(conn)
    return removed


def check_missing_files(conn: sqlite3.Connection,
                        root_states: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """快速核对：只检查库里已有路径是否还存在（不遍历目录）。

    比全盘扫描快得多，可随手点一次。发现消失的文件就标记 missing 并记录
    首次缺失时间（宽限期清理据此计算）。返回核对与新增缺失的数量。

    **安全前提**：先探一次存储根。外接盘 / NAS 没挂载时，目录取不到，但
    ``os.path.exists`` 对所有文件都会返回 False —— 若不先判断根，一次「检查
    缺失」就会把整盘影片标成缺失，宽限期过后 auto_cleanup 直接删记录。
    因此：位于不可用根下的文件一律跳过，只就近核对可用根下的文件。
    """
    from . import roots as roots_mod
    from .config import load_config, roots_to_scan

    states = root_states
    if states is None:
        states = roots_mod.probe_roots(roots_to_scan(load_config()), conn)
    ok_prefixes = roots_mod.usable_prefixes(states)
    down = roots_mod.down_prefixes(states)

    rows = query_all(
        conn,
        "SELECT id, path FROM movie_files WHERE COALESCE(missing,0)=0 "
        "AND COALESCE(kind,'local') <> 'online' "
        "AND movie_id NOT IN (SELECT id FROM movies WHERE COALESCE(cold_at,'') <> '')",
    )
    checked = 0
    marked = 0
    skipped = 0
    for r in rows:
        p = str(r["path"] or "")
        if not p:
            continue
        # 所在盘当前不可用（且不属于任何可用根）→ 跳过，绝不标记
        if down and roots_mod.under_any(p, down) and not roots_mod.under_any(p, ok_prefixes):
            skipped += 1
            continue
        checked += 1
        if os.path.exists(p):
            continue
        conn.execute(
            "UPDATE movie_files SET missing = 1, missing_since = ? "
            "WHERE id = ? AND COALESCE(missing,0) = 0",
            (datetime_now(), r["id"]),
        )
        marked += 1

    # 反向核对：盘插回来之后，把已标缺失的记录重新验证并复活。
    # 只对「当前可用根」下的记录做，离线根一律不碰 —— 顺手也能修掉历史上
    # 因为拔盘被误标的记录（用户插回外接盘后点一次「快速核对」即可自愈）。
    restored = 0
    if ok_prefixes:
        stale = query_all(
            conn,
            "SELECT id, path FROM movie_files WHERE COALESCE(missing,0)=1 "
            "AND COALESCE(kind,'local') <> 'online'",
        )
        for r in stale:
            p = str(r["path"] or "")
            if not p or not roots_mod.under_any(p, ok_prefixes):
                continue
            if not os.path.exists(p):
                continue
            conn.execute(
                "UPDATE movie_files SET missing = 0, missing_since = '' WHERE id = ?",
                (r["id"],),
            )
            restored += 1

    if marked:
        _delete_empty_movies(conn)
    # 记录各根状态，供维护页显示「上次可用时间」
    roots_mod.save_states(conn, states)
    return {"checked": checked, "marked": marked, "restored": restored,
            "skipped_offline": skipped, "roots": roots_mod.states_as_list(states)}


def datetime_now() -> str:
    """本地时间字符串（与 SQLite datetime('now','localtime') 格式一致）。"""
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ----------------------------------------------------------------- 检索


_LIST_SELECT = """
SELECT m.id, m.key, m.code, m.has_code, m.title, m.original_title, m.release_date, m.year,
       m.runtime, m.rating, m.favorite, m.watched, m.watchlist, m.play_count, m.cover, m.size,
       m.file_count, m.subtitle, m.embed_sub, m.embed_sub_zh, m.embed_sub_zh_kind,
       m.uncensored, m.leak, m.hd4k, m.vr, m.scraped_at,
       m.archived_at, m.archive_reason,
       m.cold_at, m.cold_root, m.cold_origin,
       m.created_at, m.folder,
       st.name AS studio, se.name AS series,
       (SELECT group_concat(a.name, '||') FROM movie_actress ma
          JOIN actresses a ON a.id = ma.actress_id WHERE ma.movie_id = m.id) AS actress_str,
       (SELECT group_concat(g.name, '||') FROM movie_genre mg
          JOIN genres g ON g.id = mg.genre_id WHERE mg.movie_id = m.id) AS genre_str,
       (SELECT group_concat(t.name, '||') FROM movie_tag mt
          JOIN tags t ON t.id = mt.tag_id WHERE mt.movie_id = m.id
            AND COALESCE(mt.suppressed, 0) = 0
            AND COALESCE(t.hidden, 0) = 0) AS tag_str,
       COALESCE(wp.position, 0) AS progress_seconds,
       COALESCE(wp.duration, 0) AS duration_seconds,
       COALESCE(wp.finished, 0) AS progress_finished,
       (SELECT COUNT(*) FROM movie_files f
          WHERE f.movie_id = m.id AND COALESCE(f.missing, 0) = 0
            AND COALESCE(f.kind, 'local') <> 'online') AS local_playable_cnt,
       EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id = m.id AND COALESCE(f.missing,0)=0
                AND COALESCE(f.kind,'local') <> 'online' AND COALESCE(f.strm_url,'') <> '') AS has_strm,
       EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id
                AND ms.available = 1 AND ms.play_url <> ''
                AND ms.status NOT IN ('invalid', 'unsupported')) AS online_playable,
       (SELECT COUNT(*) FROM movie_sources ms WHERE ms.movie_id = m.id) AS source_count,
       (SELECT group_concat(DISTINCT ms.site) FROM movie_sources ms
          WHERE ms.movie_id = m.id AND ms.site <> '') AS source_sites,
       (SELECT MAX(ms.last_checked) FROM movie_sources ms WHERE ms.movie_id = m.id) AS source_checked
FROM movies m
LEFT JOIN studios st ON st.id = m.studio_id
LEFT JOIN series  se ON se.id = m.series_id
LEFT JOIN watch_progress wp ON wp.movie_id = m.id
"""


def _build_where(params: Dict[str, Any],
                 conn: Optional[sqlite3.Connection] = None) -> Tuple[str, List[Any]]:
    clauses: List[str] = []
    args: List[Any] = []
    op = " OR " if str(params.get("op") or "AND").upper() == "OR" else " AND "

    # q 支持字符串或数组：数组时按「任一命中」展开。
    # 数组形式给「问库」用——模型拆出来的多个关键词不该被拼成一个长串再 LIKE。
    q_val = params.get("q")
    q_items = q_val if isinstance(q_val, (list, tuple)) else [q_val]
    q_subs: List[str] = []
    for qv in q_items:
        q = norm_name(qv)
        if not q:
            continue
        like = f"%{q}%"
        code_like = f"%{_smart_code(q)}%"
        q_subs.append(
            "(m.code_norm LIKE ?"
            " OR m.title LIKE ? OR m.original_title LIKE ? OR m.plot LIKE ?"
            " OR m.director LIKE ? OR m.folder LIKE ?"
            " OR EXISTS(SELECT 1 FROM movie_actress ma JOIN actresses a ON a.id = ma.actress_id"
            "           WHERE ma.movie_id = m.id AND a.name LIKE ?)"
            " OR EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id = m.id AND f.filename LIKE ?)"
            " OR EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id"
            "           AND (ms.site LIKE ? OR ms.title LIKE ?))"
            " OR EXISTS(SELECT 1 FROM movie_translations mt WHERE mt.movie_id = m.id"
            "           AND mt.text LIKE ?))"
        )
        args.append(code_like)
        args.extend([like] * 10)
    if q_subs:
        clauses.append("(" + " OR ".join(q_subs) + ")")

    # 单数 / 复数都认：问库的意图规格用的是 genres / tags / actress，
    # 早期的筛选接口用的是 genre / tag。只认单数会让模型给的复数条件被静默丢弃，
    # 表现就是「不管问什么都返回全库」。
    for kind, keys in (
        ("actress", ("actress", "actresses")),
        ("genre", ("genre", "genres")),
        ("tag", ("tag", "tags")),
    ):
        value = next((params.get(k) for k in keys if params.get(k)), None)
        if kind == "tag":
            include_children = str(params.get("tag_include_children", "1")).lower() \
                not in ("0", "false", "no", "off")
            sub = _tag_clause(value, op, args, include_children)
        else:
            sub = _multi_clause(kind, value, op, args)
        if sub:
            clauses.append(sub)

    studio = norm_name(params.get("studio"))
    if studio:
        clauses.append("st.name = ?")
        args.append(studio)

    series_name = norm_name(params.get("series"))
    if series_name:
        clauses.append("se.name = ?")
        args.append(series_name)

    year = params.get("year")
    if year:
        clauses.append("m.year = ?")
        args.append(int(year))
    # 年份区间：「最近三年」「2020 年之后」这类
    year_min = _int_or_zero(params.get("year_min"))
    if year_min:
        clauses.append("m.year >= ?")
        args.append(year_min)
    year_max = _int_or_zero(params.get("year_max"))
    if year_max:
        clauses.append("m.year <= ?")
        args.append(year_max)

    prefix = norm_name(params.get("prefix"))
    if prefix:
        clauses.append("m.code LIKE ?")
        args.append(f"{prefix}-%")

    # ---- 女优年龄：「50岁以上的影片」这类问法 ----
    # 用「发行年份 - 出生年份」，精确到年（对筛选足够，也不依赖生日是否带日月）。
    # 只有填了生日的女优参与判断：库里的生日靠「补全女优资料」慢慢攒，
    # 覆盖率低时结果会偏少，界面上要把这句说明白，否则会被当成「搜不到」。
    age_min = _int_or_zero(params.get("actress_age_min"))
    age_max = _int_or_zero(params.get("actress_age_max"))
    if age_min or age_max:
        rel_year = ("CAST(COALESCE(NULLIF(substr(m.release_date,1,4),''), "
                    "strftime('%Y','now')) AS INTEGER)")
        age_expr = f"({rel_year} - CAST(substr(a.birthday,1,4) AS INTEGER))"
        cond = ["a.birthday GLOB '[0-9][0-9][0-9][0-9]*'"]
        if age_min:
            cond.append(f"{age_expr} >= ?")
            args.append(age_min)
        if age_max:
            cond.append(f"{age_expr} <= ?")
            args.append(age_max)
        clauses.append(
            "EXISTS(SELECT 1 FROM movie_actress ma JOIN actresses a ON a.id = ma.actress_id"
            f" WHERE ma.movie_id = m.id AND {' AND '.join(cond)})"
        )

    # ---- 题材词模糊匹配：「丝袜」「护士」这类，库里可能写成日文或繁体 ----
    # 先在 concepts 里展开同义词（丝袜 → パンスト / 絲襪 / stockings），
    # 再对「类型 + 标签」做子串匹配；表里没有的词原样参与匹配。
    like_terms: List[str] = []
    raw_like = params.get("like")
    raw_items = (raw_like if isinstance(raw_like, (list, tuple, set))
                 else re.split(r"[,，、;；/]", str(raw_like or "")))
    for raw in raw_items:
        # 再按空格切一次：模型偶尔会把一句话塞进一个数组元素
        for piece in re.split(r"\s+", str(raw or "")):
            for term in expand_term(piece):
                if term and term not in like_terms:
                    like_terms.append(term)
    if like_terms:
        subs: List[str] = []
        for term in like_terms:
            pattern = f"%{term}%"
            subs.append("EXISTS(SELECT 1 FROM movie_genre mx JOIN genres my ON my.id = mx.genre_id"
                        " WHERE mx.movie_id = m.id AND my.name LIKE ?)")
            args.append(pattern)
            subs.append("EXISTS(SELECT 1 FROM movie_tag tx JOIN tags ty ON ty.id = tx.tag_id"
                        " WHERE tx.movie_id = m.id AND ty.name LIKE ?"
                        " AND COALESCE(ty.hidden, 0) = 0)")
            args.append(pattern)
        clauses.append("(" + " OR ".join(subs) + ")")

    for flag in _split_multi(params.get("flags")):
        clause = FLAG_CLAUSES.get(flag)
        if clause:
            clauses.append(clause)

    # ---- 来源维度筛选（派生状态，不新增冗余列）----
    states = _split_multi(params.get("source_state"))
    if states:
        subs: List[str] = []
        for s in states:
            if s == "local":
                subs.append(f"({_LOCAL_ALIVE} AND NOT {_SRC_ANY})")
            elif s == "hybrid":
                subs.append(f"({_LOCAL_ALIVE} AND {_SRC_ANY})")
            elif s == "online":
                subs.append(f"(NOT {_LOCAL_ALIVE} AND {_SRC_OK})")
            elif s == "page":
                subs.append(f"(NOT {_LOCAL_ALIVE} AND {_SRC_ANY} AND NOT {_SRC_OK})")
            elif s == "empty":
                # 无任何持有：本地没有存活文件，也没有登记过在线来源
                subs.append(f"(NOT {_LOCAL_ALIVE} AND NOT {_SRC_ANY})")
        if subs:
            # 来源状态互斥（一部影片只处于一种），多选只能是「任一满足」，
            # 不能跟随全局 AND 逻辑，否则选两项必然为空。
            clauses.append("(" + " OR ".join(subs) + ")")

    for site in _split_multi(params.get("site")):
        clauses.append("EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id "
                       "AND ms.site = ?)")
        args.append(site)

    if params.get("has_strm") in (1, "1", True, "true", "on"):
        clauses.append("EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id = m.id "
                       "AND f.missing = 0 AND COALESCE(f.kind,'local') <> 'online' "
                       "AND COALESCE(f.strm_url,'') <> '')")

    if params.get("no_strm") in (1, "1", True, "true", "on"):
        clauses.append("NOT EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id = m.id "
                       "AND f.missing = 0 AND COALESCE(f.kind,'local') <> 'online' "
                       "AND COALESCE(f.strm_url,'') <> '')")

    # 顶层布尔 flag（智能清单规则以 {unwatched:1, favorite:1, ...} 形式直接传入）
    for fk, clause in FLAG_CLAUSES.items():
        val = params.get(fk)
        if val in (1, "1", True, "true", "on"):
            clauses.append(clause)

    # 评分区间
    if "min_rating" in params and params["min_rating"] not in (None, ""):
        clauses.append("m.rating >= ?")
        args.append(float(params["min_rating"]))
    if "max_rating" in params and params["max_rating"] not in (None, ""):
        clauses.append("m.rating <= ?")
        args.append(float(params["max_rating"]))

    where = ""
    if clauses:
        joined = op.join(clauses)
        # OR 模式要给整体加括号，否则后面追加的 AND 条件（归档过滤）会抢走优先级
        where = (" WHERE (" + joined + ")") if (len(clauses) > 1 and op.strip() == "OR") \
            else (" WHERE " + joined)
    # 归档影片默认不出现在浏览 / 检索结果里（记录与观看历史都还在，可随时恢复）。
    # 这条始终用 AND 追加，不受用户选的 OR 影响。
    # 例外：勾了「已归档」标记时反过来只看归档（条件由 FLAG_CLAUSES 提供），
    # 否则默认排除会把它们一起滤掉，归档就成了「查不到的孤岛」。
    if "archived" in _split_multi(params.get("flags")):
        pass
    elif not params.get("include_archived"):
        where += (" AND " if where else " WHERE ") + "COALESCE(m.archived_at, '') = ''"
    # 黑名单 / 屏蔽规则：默认从列表、搜索、合集与 AI 找片中排除；显式 include_blocked=1 可回看
    if conn is not None and not params.get("include_blocked"):
        from . import blacklist
        bclause, bargs = blacklist.sql_filter(conn)
        if bclause:
            where += (" AND " if where else " WHERE ") + bclause
            args.extend(bargs)
    return where, args


def _multi_clause(kind: str, value: Any, op: str, args: List[Any]) -> Optional[str]:
    """为女优/类型/标签等多值筛选项生成 (EXISTS(...) OP EXISTS(...)) 子句。

    op 控制多值之间的逻辑关系：AND=全部满足，OR=任一满足。"""
    names = _split_multi(value)
    if not names:
        return None
    table = {
        "actress": ("movie_actress", "actresses", "actress_id"),
        "genre": ("movie_genre", "genres", "genre_id"),
        "tag": ("movie_tag", "tags", "tag_id"),
    }[kind]
    subs: List[str] = []
    hidden = " AND COALESCE(x.suppressed, 0) = 0" if kind == "tag" else ""
    for n in names:
        subs.append(
            f"EXISTS(SELECT 1 FROM {table[0]} x JOIN {table[1]} y ON y.id = x.{table[2]}"
            f" WHERE x.movie_id = m.id{hidden} AND y.name = ?)"
        )
        args.append(n)
    return "(" + op.join(subs) + ")"


def _tag_clause(value: Any, op: str, args: List[Any],
                include_children: bool = True) -> Optional[str]:
    """标签筛选：默认父标签包含所有后代（最多 3 层）。

    标签量小，直接用相关子查询展开，避免为了一个筛选条件额外建闭包表。
    """
    names = _split_multi(value)
    if not names:
        return None
    subs: List[str] = []
    for name in names:
        if include_children:
            subs.append(
                "EXISTS(SELECT 1 FROM movie_tag x JOIN tags y ON y.id = x.tag_id "
                "WHERE x.movie_id = m.id AND COALESCE(x.suppressed, 0) = 0 AND ("
                "y.name = ? "
                "OR y.parent_id = (SELECT tp.id FROM tags tp WHERE tp.name = ?) "
                "OR y.parent_id IN (SELECT tc.id FROM tags tc WHERE tc.parent_id = "
                "(SELECT tp2.id FROM tags tp2 WHERE tp2.name = ?))))"
            )
            args.extend([name, name, name])
        else:
            subs.append(
                "EXISTS(SELECT 1 FROM movie_tag x JOIN tags y ON y.id = x.tag_id "
                "WHERE x.movie_id = m.id AND COALESCE(x.suppressed, 0) = 0 "
                "AND y.name = ?)"
            )
            args.append(name)
    return "(" + op.join(subs) + ")"


def _int_or_zero(value: Any) -> int:
    """把查询参数里的数字宽松地转成 int：空串、None、脏数据一律 0。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def has_birthdays(conn: sqlite3.Connection) -> bool:
    """库里是否有任何女优生日：没有的话年龄筛选必然 0 条，应当提前放弃这个条件。"""
    try:
        return int(scalar(conn, "SELECT COUNT(*) FROM actresses WHERE COALESCE(birthday,'')<>''")) > 0
    except Exception:  # noqa: BLE001 查询失败时按「没有」处理，宁可不筛年龄
        return False


def _split_multi(value: Any) -> List[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = str(value).split(",")
    return [norm_name(i) for i in items if norm_name(i)]


def _row_to_card(row: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(row)
    row["actresses"] = [x for x in (row.pop("actress_str", None) or "").split("||") if x]
    row["genres"] = [x for x in (row.pop("genre_str", None) or "").split("||") if x]
    row["tags"] = [x for x in (row.pop("tag_str", None) or "").split("||") if x]
    row["studio"] = row.get("studio") or ""
    row["series"] = row.get("series") or ""
    row["watchlist"] = int(row.get("watchlist") or 0)
    # 可播 = 本地有存活实体文件，或有一条已验证可用的在线播放地址。
    # 虚拟在线记录不再单独算「可播」，否则链接失效的条目会一直显示可播。
    row["local_playable"] = int(row.get("local_playable_cnt") or 0) > 0
    row["online_playable"] = bool(row.get("online_playable"))
    row["playable"] = row["local_playable"] or row["online_playable"]
    # 来源状态（派生，不落库）：本地 / 双源 / 在线可播 / 仅页面可达 / 空壳
    src = int(row.get("source_count") or 0)
    if row["local_playable"] and src:
        row["source_state"] = "hybrid"
    elif row["local_playable"]:
        row["source_state"] = "local"
    elif src and row["online_playable"]:
        row["source_state"] = "online"
    elif src:
        row["source_state"] = "page"
    else:
        row["source_state"] = "empty"
    row["site_count"] = src
    row["source_sites"] = [x for x in (row.get("source_sites") or "").split(",") if x]
    row["source_checked"] = row.get("source_checked") or ""
    row["has_strm"] = bool(row.get("has_strm"))
    row["display_code"] = row["code"] if row["has_code"] else ""
    return row


def find_movies(conn: sqlite3.Connection, params: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """全量检索别名：返回与 search_movies 相同的结构（默认拉取前 500 条）。CLI 导出等场景使用。"""
    params = dict(params or {})
    params.setdefault("page_size", 500)
    return search_movies(conn, params)


def search_movies(conn: sqlite3.Connection, params: Dict[str, Any]) -> Dict[str, Any]:
    where, args = _build_where(params, conn)
    order = SORTS.get(str(params.get("sort") or "added_desc"), SORTS["added_desc"])
    page = max(1, int(params.get("page") or 1))
    size = min(500, max(1, int(params.get("page_size") or 60)))
    offset = (page - 1) * size

    total = int(scalar(
        conn,
        "SELECT COUNT(*) FROM movies m "
        "LEFT JOIN studios st ON st.id = m.studio_id "
        "LEFT JOIN series se ON se.id = m.series_id" + where,
        args,
    ))
    rows = query_all(
        conn,
        f"{_LIST_SELECT}{where} ORDER BY {order} LIMIT ? OFFSET ?",
        [*args, size, offset],
    )
    items = [_row_to_card(r) for r in rows]
    # 冷归档影片：冷盘离线时卡片打标记（根状态 15 秒短缓存，不会每片都探测磁盘）
    if any(c.get("cold_at") for c in items):
        from . import cold_archive
        offline = {str(x).replace("\\", "/").lower()
                   for x in cold_archive.roots_status().get("offline") or []}
        for card in items:
            if card.get("cold_at"):
                root = str(card.get("cold_root") or "").replace("\\", "/").lower()
                card["cold_offline"] = bool(root and root in offline)
    # 卡片标题译文：按调用方界面语言传入 tl；只回传与当前源文本匹配的译文
    lang = str(params.get("tl") or "").strip()
    if lang and items:
        from . import meta_translate
        tr = meta_translate.title_map(conn, items, lang)
        for card in items:
            text = tr.get(int(card["id"]))
            if text:
                card["title_tr"] = text
    return {
        "total": total,
        "page": page,
        "page_size": size,
        "pages": max(1, (total + size - 1) // size),
        "items": items,
    }


# ---------------------------------------------------------------------------
# 观看历史 / 分段记录（A+B 档）
# ---------------------------------------------------------------------------

def _j(v):
    return json.dumps(v, ensure_ascii=False) if v is not None else None


def _parsej(v):
    if not v:
        return []
    try:
        return json.loads(v)
    except Exception:
        return []


def start_session(conn: sqlite3.Connection, movie_id: int, start_pos: float = 0.0,
                  method: str = 'external') -> int:
    cur = conn.execute(
        "INSERT INTO watch_sessions (movie_id, start_pos, method, started_at) "
        "VALUES (?,?,?,datetime('now','localtime'))",
        (int(movie_id), float(start_pos or 0), method))
    return cur.lastrowid


def update_session(conn: sqlite3.Connection, session_id: int, watched_sec: float,
                   segments) -> None:
    conn.execute(
        "UPDATE watch_sessions SET watched_sec=?, segments=? WHERE id=?",
        (float(watched_sec or 0), _j(segments), int(session_id)))


def end_session(conn: sqlite3.Connection, session_id: int, end_pos: float,
                watched_sec: float, finished: int = 0, segments=None) -> None:
    conn.execute(
        "UPDATE watch_sessions SET ended_at=datetime('now','localtime'), end_pos=?, "
        "watched_sec=?, finished=?, segments=? WHERE id=?",
        (float(end_pos or 0), float(watched_sec or 0), int(finished or 0),
         _j(segments), int(session_id)))


def movie_sessions(conn: sqlite3.Connection, movie_id: int, limit: int = 60) -> list:
    rows = query_all(conn,
        "SELECT * FROM watch_sessions WHERE movie_id=? ORDER BY started_at DESC LIMIT ?",
        (int(movie_id), int(limit)))
    for r in rows:
        r['segments'] = _parsej(r.get('segments'))
    return rows


def movie_play_source(conn: sqlite3.Connection, movie_id: int):
    """播放源：主文件路径 + （.strm 才有）目标网络地址。

    只挑仍然存在的文件：缺 missing 过滤时，移动/改名后残留的旧记录会排在前面，
    导致流式播放 404「视频文件不存在」。
    """
    row = query_one(conn,
                    "SELECT path, strm_url FROM movie_files WHERE movie_id=? AND missing=0 "
                    "ORDER BY part ASC, size DESC LIMIT 1",
                    (int(movie_id),))
    if row:
        return {"path": row["path"], "strm_url": (row["strm_url"] or "").strip()}
    # 纯在线影片可能还没有虚拟 movie_files 记录（例如先收藏页面、播放地址是
    # 后来才补进来源表的）。直接从可用主源取地址，让 stream-info / HLS / 直链
    # 播放都不必依赖那条虚拟记录，避免出现「列表里看得到、点开播不了」。
    from .stream_verify import source_order   # 延迟导入，避免与来源模块循环引用
    online = query_one(
        conn,
        "SELECT play_url FROM movie_sources WHERE movie_id = ? "
        "AND available = 1 AND play_url <> '' "
        "AND status NOT IN ('invalid','unsupported') "
        "ORDER BY is_primary DESC, " + source_order() + " LIMIT 1",
        (int(movie_id),))
    if not online:
        return None
    from .movie_identity import virtual_path       # 延迟导入，避免模块循环
    return {"path": virtual_path(movie_id),
            "strm_url": str(online["play_url"] or "").strip()}


def movie_primary_file(conn: sqlite3.Connection, movie_id: int):
    src = movie_play_source(conn, movie_id)
    return src["path"] if src else None


def similar_candidates(conn: sqlite3.Connection, movie_id: int,
                       limit: int = 400) -> List[Dict[str, Any]]:
    """AI 相似推荐的候选集：带剧情文本与分类关系（女优/类型/标签/厂商/系列）。

    候选池由两部分组成，避免「只看最近更新」时老片永远不出现：
    1) 与目标影片共享女优 / 类型 / 标签 / 系列 / 厂商的影片（按命中数排序，最多 300 部）；
    2) 最近更新的 N 部（兜底：目标影片没有任何共同分类时仍有候选）。
    评分交给 app/ai_extra.py 的规则，这里只负责把候选捞全。
    """
    mid = int(movie_id)
    related = query_all(
        conn,
        """WITH tgt AS (SELECT series_id, studio_id FROM movies WHERE id = ?)
           SELECT m.id,
                  (SELECT COUNT(*) FROM movie_actress x WHERE x.movie_id = m.id
                     AND x.actress_id IN (SELECT actress_id FROM movie_actress WHERE movie_id = ?))
                + (SELECT COUNT(*) FROM movie_genre x WHERE x.movie_id = m.id
                     AND x.genre_id IN (SELECT genre_id FROM movie_genre WHERE movie_id = ?))
                + (SELECT COUNT(*) FROM movie_tag x WHERE x.movie_id = m.id
                     AND x.tag_id IN (SELECT tag_id FROM movie_tag WHERE movie_id = ?)) AS hits
           FROM movies m, tgt
           WHERE m.id <> ?
             AND ((tgt.series_id IS NOT NULL AND m.series_id = tgt.series_id)
               OR (tgt.studio_id IS NOT NULL AND m.studio_id = tgt.studio_id)
               OR EXISTS(SELECT 1 FROM movie_actress x WHERE x.movie_id = m.id
                         AND x.actress_id IN (SELECT actress_id FROM movie_actress WHERE movie_id = ?))
               OR EXISTS(SELECT 1 FROM movie_genre x WHERE x.movie_id = m.id
                         AND x.genre_id IN (SELECT genre_id FROM movie_genre WHERE movie_id = ?))
               OR EXISTS(SELECT 1 FROM movie_tag x WHERE x.movie_id = m.id
                         AND x.tag_id IN (SELECT tag_id FROM movie_tag WHERE movie_id = ?)))
           ORDER BY hits DESC, m.updated_at DESC
           LIMIT 300""",
        (mid,) * 8)
    ids: List[int] = [int(r["id"]) for r in related]
    seen = set(ids)
    for r in query_all(conn, "SELECT id FROM movies WHERE id <> ? "
                             "ORDER BY updated_at DESC LIMIT ?",
                       (mid, max(10, min(2000, limit)))):
        i = int(r["id"])
        if i not in seen:
            seen.add(i)
            ids.append(i)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = query_all(
        conn,
        "SELECT m.id, m.code, m.title, m.cover, m.rating, m.plot, "
        "       st.name AS studio, se.name AS series "
        "FROM movies m "
        "LEFT JOIN studios st ON st.id = m.studio_id "
        "LEFT JOIN series se ON se.id = m.series_id "
        "WHERE m.id IN (%s)" % marks,
        ids)

    def rel_map(sql: str) -> Dict[int, set]:
        out: Dict[int, set] = {}
        for r in query_all(conn, sql % marks, ids):
            out.setdefault(int(r["movie_id"]), set()).add(str(r["name"]))
        return out

    genres = rel_map("SELECT movie_id, g.name AS name FROM movie_genre x "
                     "JOIN genres g ON g.id = x.genre_id WHERE x.movie_id IN (%s)")
    tags = rel_map("SELECT movie_id, t.name AS name FROM movie_tag x "
                   "JOIN tags t ON t.id = x.tag_id WHERE x.movie_id IN (%s) "
                   "AND COALESCE(x.suppressed, 0) = 0 "
                   "AND COALESCE(t.hidden, 0) = 0")
    actress = rel_map("SELECT movie_id, a.name AS name FROM movie_actress x "
                       "JOIN actresses a ON a.id = x.actress_id WHERE x.movie_id IN (%s)")
    for r in rows:
        mid = int(r["id"])
        r["genres"] = sorted(genres.get(mid, ()))
        r["tags"] = sorted(tags.get(mid, ()))
        r["actresses"] = sorted(actress.get(mid, ()))
    from . import blacklist as _blacklist
    _blocked = _blacklist.blocked_ids(conn)
    if _blocked:
        rows = [r for r in rows if int(r["id"]) not in _blocked]
    return rows


def watch_analytics(conn: sqlite3.Connection) -> Dict[str, Any]:
    """基于真实观看时长，分析用户的观影偏好与习惯。"""
    tot = query_one(conn, """
        SELECT COUNT(*) AS sessions, COALESCE(SUM(watched_sec),0) AS total_sec,
               COUNT(DISTINCT movie_id) AS movies,
               COUNT(DISTINCT DATE(started_at)) AS days,
               MIN(started_at) AS first_at, MAX(started_at) AS last_at
        FROM watch_sessions""") or {}
    sessions = int(tot.get('sessions') or 0)
    total_sec = float(tot.get('total_sec') or 0)

    by_hour = [0.0] * 24
    for r in query_all(conn,
        "SELECT CAST(strftime('%H', started_at) AS INTEGER) AS h, "
        "COALESCE(SUM(watched_sec),0) AS ws FROM watch_sessions GROUP BY h"):
        by_hour[r['h']] = float(r['ws'])

    def profile(sql):
        return [{'name': x['name'], 'sec': float(x['ws'])} for x in query_all(conn, sql)]

    genres = profile(
        "SELECT g.name AS name, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movie_genre mg ON mg.movie_id=s.movie_id JOIN genres g ON g.id=mg.genre_id "
        "GROUP BY g.id ORDER BY ws DESC LIMIT 15")
    actresses = profile(
        "SELECT a.name AS name, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movie_actress ma ON ma.movie_id=s.movie_id JOIN actresses a ON a.id=ma.actress_id "
        "GROUP BY a.id ORDER BY ws DESC LIMIT 15")
    studios = profile(
        "SELECT st.name AS name, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movies m ON m.id=s.movie_id JOIN studios st ON st.id=m.studio_id "
        "WHERE m.studio_id IS NOT NULL GROUP BY st.id ORDER BY ws DESC LIMIT 15")
    series = profile(
        "SELECT se.name AS name, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movies m ON m.id=s.movie_id JOIN series se ON se.id=m.series_id "
        "WHERE m.series_id IS NOT NULL GROUP BY se.id ORDER BY ws DESC LIMIT 15")
    directors = profile(
        "SELECT m.director AS name, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movies m ON m.id=s.movie_id WHERE m.director IS NOT NULL AND m.director<>'' "
        "GROUP BY m.director ORDER BY ws DESC LIMIT 15")

    recent = query_all(conn, """
        SELECT s.id, s.movie_id, s.started_at, s.watched_sec, s.finished, s.method, s.segments,
               m.code, m.title, m.cover
        FROM watch_sessions s JOIN movies m ON m.id=s.movie_id
        ORDER BY s.started_at DESC LIMIT 30""")
    for r in recent:
        r['segments'] = _parsej(r.get('segments'))

    top_movies = query_all(conn, """
        SELECT m.id, m.code, m.title, m.cover,
               COALESCE(SUM(s.watched_sec),0) AS total_sec, COUNT(*) AS sessions
        FROM watch_sessions s JOIN movies m ON m.id=s.movie_id
        GROUP BY m.id ORDER BY total_sec DESC LIMIT 12""")

    # 播放方式分布
    by_method = [{'method': x['method'] or 'external', 'sessions': int(x['c']),
                  'sec': float(x['ws'])}
                 for x in query_all(conn,
                 "SELECT method, COUNT(*) AS c, COALESCE(SUM(watched_sec),0) AS ws "
                 "FROM watch_sessions GROUP BY method ORDER BY c DESC")]

    # 月度趋势（观看时长）
    by_month = [{'month': x['ym'], 'sessions': int(x['c']), 'sec': float(x['ws'])}
                for x in query_all(conn,
                "SELECT strftime('%Y-%m', started_at) AS ym, COUNT(*) AS c, "
                "COALESCE(SUM(watched_sec),0) AS ws FROM watch_sessions "
                "GROUP BY ym ORDER BY ym")]

    # ---- 完成度与复看 ----
    comp = query_one(conn, """
        SELECT
            COUNT(*) AS sessions,
            SUM(CASE WHEN finished=1 THEN 1 ELSE 0 END) AS finished_s,
            COALESCE(SUM(s.watched_sec),0) AS ws,
            COALESCE(SUM(CASE WHEN m.runtime>0 THEN s.watched_sec END),0) AS ws_with_rt,
            COALESCE(SUM(CASE WHEN m.runtime>0 THEN m.runtime*60.0 END),0) AS rt_total
        FROM watch_sessions s
        LEFT JOIN movies m ON m.id=s.movie_id""") or {}
    sessions_n = int(comp.get('sessions') or 0)
    finished_n = int(comp.get('finished_s') or 0)
    overall_rate = (float(comp.get('ws_with_rt') or 0) /
                    float(comp.get('rt_total') or 1)) if comp.get('rt_total') else 0.0
    completion = {
        'finish_rate': (finished_n / sessions_n) if sessions_n else 0.0,
        'avg_completion': min(1.0, overall_rate),
    }

    # 复看：每片被看次数，含二刷及以上占比
    rew = query_all(conn,
        "SELECT movie_id, COUNT(*) AS c FROM watch_sessions GROUP BY movie_id")
    movie_count = len(rew)
    rewatched = [r for r in rew if int(r['c']) >= 2]
    avg_rewatch = (sum(int(r['c']) for r in rew) / movie_count) if movie_count else 0.0
    rewatch = {
        'rewatched_movies': len(rewatched),
        'rewatch_rate': (len(rewatched) / movie_count) if movie_count else 0.0,
        'avg_sessions_per_movie': avg_rewatch,
        'top': [{'movie_id': r['movie_id'], 'sessions': int(r['c'])}
                for r in sorted(rew, key=lambda x: -int(x['c']))[:10]],
    }

    # ---- 星期节律 ----
    by_weekday = []
    for r in query_all(conn,
        "SELECT CAST(strftime('%w', started_at) AS INTEGER) AS wd, "
        "COUNT(*) AS c, COALESCE(SUM(watched_sec),0) AS ws "
        "FROM watch_sessions GROUP BY wd ORDER BY wd"):
        by_weekday.append({'wd': int(r['wd']), 'sessions': int(r['c']),
                           'sec': float(r['ws'])})
    # 工作日为 1-5，周末 0,6
    work_s = sum(x['sec'] for x in by_weekday if x['wd'] in (1, 2, 3, 4, 5))
    week_s = sum(x['sec'] for x in by_weekday if x['wd'] in (0, 6))
    weekday_split = {'workday_sec': work_s, 'weekend_sec': week_s,
                     'ratio': (work_s / week_s) if week_s else (1.0 if work_s else 0.0)}

    # ---- 连续打卡 / 空窗 ----
    days = sorted({r['d'] for r in query_all(conn,
        "SELECT DATE(started_at) AS d FROM watch_sessions")})
    streak_cur = streak_max = 0
    gap_max = 0
    if days:
        streak_cur = streak_max = 1
        max_gap = None
        for i in range(1, len(days)):
            d0 = datetime.strptime(days[i - 1], '%Y-%m-%d')
            d1 = datetime.strptime(days[i], '%Y-%m-%d')
            delta = (d1 - d0).days
            if delta == 1:
                streak_cur += 1
                streak_max = max(streak_max, streak_cur)
            else:
                streak_cur = 1
                if max_gap is None or delta > max_gap:
                    max_gap = delta
        gap_max = max_gap or 0
    # 当前连续（从最近一天往前数）
    streak_now = 0
    if days:
        streak_now = 1
        for i in range(len(days) - 1, 0, -1):
            d0 = datetime.strptime(days[i - 1], '%Y-%m-%d')
            d1 = datetime.strptime(days[i], '%Y-%m-%d')
            if (d1 - d0).days == 1:
                streak_now += 1
            else:
                break
    streak = {'current': streak_now, 'max': streak_max, 'longest_gap_days': gap_max}

    # ---- 近 12 周 vs 前 12 周 活跃度 ----
    wk = query_all(conn,
        "SELECT strftime('%Y-W%W', started_at) AS yw, "
        "COUNT(*) AS c, COALESCE(SUM(watched_sec),0) AS ws "
        "FROM watch_sessions GROUP BY yw ORDER BY yw")
    if len(wk) >= 2:
        half = len(wk) // 2
        recent_ws = sum(float(x['ws']) for x in wk[half:])
        older_ws = sum(float(x['ws']) for x in wk[:half]) or 1
        trend = {'recent_sec': recent_ws,
                 'older_sec': sum(float(x['ws']) for x in wk[:half]),
                 'growth': (recent_ws / older_ws) - 1.0}
    else:
        trend = {'recent_sec': 0.0, 'older_sec': 0.0, 'growth': 0.0}

    # ---- 偏好 × 内容 结合分析（需 join movies 属性）----
    def join_agg(sql):
        return query_all(conn, sql)

    # 评分档 × 平均观看时长/次数
    rating_x = []
    for r in join_agg(
        "SELECT CASE WHEN m.rating>=4 THEN '4-5' WHEN m.rating>=3 THEN '3-4' "
        "WHEN m.rating>0 THEN '1-3' ELSE 'unrated' END AS band, "
        "COUNT(*) AS c, COALESCE(SUM(s.watched_sec),0) AS ws "
        "FROM watch_sessions s JOIN movies m ON m.id=s.movie_id GROUP BY band"):
        rating_x.append({'band': r['band'], 'sessions': int(r['c']),
                         'sec': float(r['ws']),
                         'avg_sec': (float(r['ws']) / int(r['c'])) if r['c'] else 0.0})
    # 无码 vs 有码
    unc_x = []
    for r in join_agg(
        "SELECT CASE WHEN m.uncensored=1 THEN 'uncensored' ELSE 'censored' END AS k, "
        "COUNT(*) AS c, COALESCE(SUM(s.watched_sec),0) AS ws, "
        "COUNT(DISTINCT s.movie_id) AS mv FROM watch_sessions s "
        "JOIN movies m ON m.id=s.movie_id GROUP BY k"):
        unc_x.append({'key': r['k'], 'sessions': int(r['c']),
                      'sec': float(r['ws']), 'movies': int(r['mv'])})
    # 时长档位：观看分布 vs 库存量分布
    def bucket(minutes):
        if minutes <= 0:
            return 'unknown'
        if minutes < 40:
            return 'lt40'
        if minutes <= 90:
            return '40_90'
        return 'gt90'
    watched_buckets = {'lt40': 0.0, '40_90': 0.0, 'gt90': 0.0, 'unknown': 0.0}
    for r in join_agg(
        "SELECT m.runtime AS rt, COALESCE(SUM(s.watched_sec),0) AS ws "
        "FROM watch_sessions s JOIN movies m ON m.id=s.movie_id GROUP BY s.movie_id"):
        watched_buckets[bucket(int(r['rt'] or 0))] += float(r['ws'] or 0)
    library_buckets = {'lt40': 0, '40_90': 0, 'gt90': 0, 'unknown': 0}
    for r in query_all(conn, "SELECT runtime FROM movies WHERE runtime>0"):
        library_buckets[bucket(int(r['runtime'] or 0))] += 1
    duration_profile = {'watched': watched_buckets, 'library': library_buckets}

    return {
        'total_sec': total_sec,
        'sessions': sessions,
        'movies': int(tot.get('movies') or 0),
        'days': int(tot.get('days') or 0),
        'first_at': tot.get('first_at'),
        'last_at': tot.get('last_at'),
        'avg_session_sec': (total_sec / sessions) if sessions else 0,
        'by_hour': by_hour,
        'by_method': by_method,
        'by_month': by_month,
        'profile': {'genres': genres, 'actresses': actresses, 'studios': studios,
                    'series': series, 'directors': directors},
        'recent': [dict(r) for r in recent],
        'top_movies': [dict(r) for r in top_movies],
        # 新增：完成度 / 复看 / 时间节律 / 结合分析
        'completion': completion,
        'rewatch': rewatch,
        'by_weekday': by_weekday,
        'weekday_split': weekday_split,
        'streak': streak,
        'trend': trend,
        'rating_x': rating_x,
        'uncensored_x': unc_x,
        'duration_profile': duration_profile,
    }


def actress_stats(conn: sqlite3.Connection, aid: int) -> Dict[str, Any]:
    """女优 Rich 档案聚合：数值指标 + 类型/厂商/系列分布 + 代表作。

    通过 movie_actress 桥表聚合该女优出演的全部影片，结果全部来自已有数据，
    不依赖任何外部二进制（如 ffmpeg）。
    """
    row = query_one(
        conn,
        """SELECT MIN(m.year) AS first_year, MAX(m.year) AS last_year,
                  AVG(CASE WHEN m.rating > 0 THEN m.rating END) AS avg_rating,
                  SUM(m.runtime) AS total_runtime,
                  SUM(m.size) AS total_size,
                  SUM(CASE WHEN m.watched THEN 1 ELSE 0 END) AS watched,
                  SUM(CASE WHEN m.favorite THEN 1 ELSE 0 END) AS favorited,
                  SUM(CASE WHEN m.cover <> '' THEN 1 ELSE 0 END) AS with_cover
           FROM movie_actress ma JOIN movies m ON m.id = ma.movie_id
           WHERE ma.actress_id = ?""",
        (aid,),
    ) or {}

    top_genres = query_all(
        conn,
        """SELECT g.name AS name, COUNT(*) AS count
           FROM movie_actress ma
           JOIN movie_genre mg ON mg.movie_id = ma.movie_id
           JOIN genres g ON g.id = mg.genre_id
           WHERE ma.actress_id = ?
           GROUP BY g.id ORDER BY count DESC, g.name LIMIT 12""",
        (aid,),
    )
    top_studios = query_all(
        conn,
        """SELECT s.name AS name, COUNT(*) AS count
           FROM movie_actress ma
           JOIN movies m ON m.id = ma.movie_id
           JOIN studios s ON s.id = m.studio_id
           WHERE ma.actress_id = ? AND m.studio_id IS NOT NULL
           GROUP BY s.id ORDER BY count DESC, s.name LIMIT 12""",
        (aid,),
    )
    top_series = query_all(
        conn,
        """SELECT se.name AS name, COUNT(*) AS count
           FROM movie_actress ma
           JOIN movies m ON m.id = ma.movie_id
           JOIN series se ON se.id = m.series_id
           WHERE ma.actress_id = ? AND m.series_id IS NOT NULL
           GROUP BY se.id ORDER BY count DESC, se.name LIMIT 12""",
        (aid,),
    )
    best = query_all(
        conn,
        """SELECT m.id, m.code, m.title, m.cover, m.rating, m.release_date
           FROM movie_actress ma JOIN movies m ON m.id = ma.movie_id
           WHERE ma.actress_id = ? AND m.rating > 0
           ORDER BY m.rating DESC, m.id DESC LIMIT 4""",
        (aid,),
    )
    return {
        "first_year": row.get("first_year"),
        "last_year": row.get("last_year"),
        "avg_rating": round(float(row.get("avg_rating") or 0), 1),
        "total_runtime": int(row.get("total_runtime") or 0),
        "total_size": int(row.get("total_size") or 0),
        "watched": int(row.get("watched") or 0),
        "favorited": int(row.get("favorited") or 0),
        "with_cover": int(row.get("with_cover") or 0),
        "total": int(scalar(conn, "SELECT COUNT(*) FROM movie_actress WHERE actress_id = ?", (aid,)) or 0),
        "top_genres": [{"name": r["name"], "count": int(r["count"])} for r in top_genres],
        "top_studios": [{"name": r["name"], "count": int(r["count"])} for r in top_studios],
        "top_series": [{"name": r["name"], "count": int(r["count"])} for r in top_series],
        "best": [dict(r) for r in best],
    }


def actress_detail(conn: sqlite3.Connection, ident: Any, page: int = 1,
                    size: int = 24, sort: str = "date") -> Optional[Dict[str, Any]]:
    """女优详情：基本信息 + 其出演的影片（分页卡片）。ident 可为 id 或名称。

    sort: date=按上映时间倒序（默认）, rating=按评分倒序, favorite=按收藏,
          watched=按最近观看, recent=按最近入库。
    """
    if str(ident).isdigit():
        a = query_one(conn, "SELECT * FROM actresses WHERE id = ?", (int(ident),))
    else:
        a = query_one(conn, "SELECT * FROM actresses WHERE name = ?", (str(ident),))
    if not a:
        return None
    aid = a["id"]
    count = int(scalar(conn, "SELECT COUNT(*) FROM movie_actress WHERE actress_id = ?", (aid,)) or 0)
    sample = query_one(
        conn,
        "SELECT m.id FROM movie_actress ma JOIN movies m ON m.id = ma.movie_id "
        "WHERE ma.actress_id = ? ORDER BY m.id LIMIT 1",
        (aid,),
    )
    info = {k: a.get(k) for k in ("id", "name", "alias", "avatar", "birthday", "note", "favorite",
                                  "height", "bust", "waist", "hip", "cup",
                                  "birthplace", "hobby", "profile")}
    info["count"] = count
    info["sample_id"] = sample["id"] if sample else None
    co = query_all(
        conn,
        """SELECT a.name AS name, COUNT(*) AS c
           FROM movie_actress ma2
           JOIN movie_actress ma1 ON ma1.movie_id = ma2.movie_id
           JOIN actresses a ON a.id = ma2.actress_id
           WHERE ma1.actress_id = ? AND ma2.actress_id <> ?
           GROUP BY a.id ORDER BY c DESC LIMIT 12""",
        (aid, aid),
    )
    info["co_actresses"] = [{"name": r["name"], "count": int(r["c"])} for r in co]
    info["stats"] = actress_stats(conn, aid)
    total = count
    pages = max(1, (total + size - 1) // size)
    page = max(1, min(int(page), pages))
    offset = (page - 1) * size
    order = {
        "date": "m.release_date DESC, m.id DESC",
        "rating": "COALESCE(m.rating, 0) DESC, m.release_date DESC, m.id DESC",
        "favorite": "COALESCE(m.favorite, 0) DESC, m.release_date DESC, m.id DESC",
        "watched": "COALESCE(m.last_played, '') DESC, m.id DESC",
        "recent": "m.id DESC",
    }.get(sort, "m.release_date DESC, m.id DESC")
    rows = query_all(
        conn,
        f"SELECT m.* FROM movie_actress ma JOIN movies m ON m.id = ma.movie_id "
        f"WHERE ma.actress_id = ? ORDER BY {order} LIMIT ? OFFSET ?",
        (aid, size, offset),
    )
    return {
        "info": info,
        "total": total,
        "page": page,
        "pages": pages,
        "items": [_row_to_card(r) for r in rows],
    }


def rename_actress(conn: sqlite3.Connection, actress_id: int, new_name: str) -> Dict[str, Any]:
    """重命名女优：改名并同步更新该女优出演的所有影片的关联关系。

    若新名称已存在同名的其他女优记录，则执行合并（避免唯一约束冲突）。
    """
    new_name = (new_name or "").strip()
    if not new_name:
        raise ValueError("名字不能为空")
    old = conn.execute("SELECT * FROM actresses WHERE id=?", (actress_id,)).fetchone()
    if not old:
        raise ValueError("女优不存在")
    if old["name"] == new_name:
        return {"ok": True, "merged": False}
    existing = conn.execute("SELECT id FROM actresses WHERE name=? AND id<>?", (new_name, actress_id)).fetchone()
    if existing:
        # 同名已存在 → 合并当前到 existing
        return merge_actresses(conn, actress_id, existing["id"], delete_source=True)
    conn.execute("UPDATE actresses SET name=? WHERE id=?", (new_name, actress_id))
    return {"ok": True, "merged": False}


def merge_actresses(conn: sqlite3.Connection, source_id: int, target_id: int,
                    delete_source: bool = True) -> Dict[str, Any]:
    """合并女优：把 source 的影片关联、收藏/关注/档案信息归并到 target，再删除 source。

    - 影片关联：source 的 movie_actress 转移到 target（按 movie 去重）
    - 档案：target 缺失的字段用 source 补全
    - 收藏/关注：任一为 1 则保留
    """
    if source_id == target_id:
        return {"ok": True, "merged": False}
    for aid in (source_id, target_id):
        if not conn.execute("SELECT id FROM actresses WHERE id=?", (aid,)).fetchone():
            raise ValueError("女优不存在")

    # 1) 转移影片关联（去重）
    conn.execute(
        "INSERT OR IGNORE INTO movie_actress (movie_id, actress_id) "
        "SELECT movie_id, ? FROM movie_actress WHERE actress_id=?",
        (target_id, source_id),
    )
    conn.execute("DELETE FROM movie_actress WHERE actress_id=?", (source_id,))
    # 2) 补全档案字段
    src = conn.execute("SELECT * FROM actresses WHERE id=?", (source_id,)).fetchone()
    tgt = conn.execute("SELECT * FROM actresses WHERE id=?", (target_id,)).fetchone()
    for f in ("alias", "avatar", "birthday", "note", "height", "bust", "waist", "hip", "cup",
              "birthplace", "hobby", "profile"):
        if not tgt.get(f) and src.get(f):
            conn.execute(f"UPDATE actresses SET {f}=? WHERE id=?", (src[f], target_id))
    # 3) 收藏/关注取并集
    conn.execute(
        "UPDATE actresses SET favorite = MAX(favorite, ?), followed = MAX(followed, ?) WHERE id=?",
        (src["favorite"] or 0, src["followed"] or 0, target_id),
    )
    moved = int(scalar(conn,
                       "SELECT COUNT(*) FROM movie_actress WHERE actress_id=?", (target_id,)) or 0)
    if delete_source:
        conn.execute("DELETE FROM actresses WHERE id=?", (source_id,))
    return {"ok": True, "merged": True, "target_id": target_id, "total_movies": moved}


def movie_detail(conn: sqlite3.Connection, movie_id: int) -> Optional[Dict[str, Any]]:
    row = query_one(
        conn,
        """SELECT m.*, st.name AS studio, pb.name AS publisher, se.name AS series
           FROM movies m
           LEFT JOIN studios st ON st.id = m.studio_id
           LEFT JOIN studios pb ON pb.id = m.publisher_id
           LEFT JOIN series  se ON se.id = m.series_id
           WHERE m.id = ?""",
        (movie_id,),
    )
    if not row:
        return None
    row["studio"] = row.get("studio") or ""
    row["publisher"] = row.get("publisher") or ""
    row["series"] = row.get("series") or ""
    row["display_code"] = row["code"] if row["has_code"] else ""
    row["actresses"] = get_relations(conn, movie_id, "actress")
    row["genres"] = get_relations(conn, movie_id, "genre")
    row["tags"] = get_relations(conn, movie_id, "tag")
    # 标签明细：分类 / 颜色 / 来源 / 置信度 / 证据，供详情页做来源标识与维护
    row["tag_items"] = get_tag_items(conn, movie_id)
    # AI 建议标签：影片上的待定建议（JSON），与正式标签分离，不参与检索/统计
    try:
        parsed = json.loads(row.get("tags_ai") or "[]")
        row["tags_ai"] = parsed if isinstance(parsed, list) else []
    except Exception:
        row["tags_ai"] = []
    # 字段锁：只回传「已锁定」的字段，前端直接按 key 判断
    try:
        locks = json.loads(row.get("field_locks") or "{}")
        row["field_locks"] = (
            {str(k): True for k, v in locks.items() if v}
            if isinstance(locks, dict) else {}
        )
    except Exception:
        row["field_locks"] = {}
    row["files"] = query_all(
        conn,
        "SELECT id, path, filename, ext, size, mtime, part, missing, strm_url, sub_tracks, "
        "COALESCE(kind, 'local') AS kind "
        "FROM movie_files WHERE movie_id = ? ORDER BY missing ASC, part, filename",
        (movie_id,),
    )
    # 在线来源列表：不回显 play_url（可能带签名，属临时凭据）
    row["sources"] = query_all(
        conn,
        "SELECT id, kind, site, site_id, is_primary, available, status, title, "
        "check_note, page_url, play_url, fetched_at, expires_at, last_checked "
        "FROM movie_sources "
        "WHERE movie_id = ? ORDER BY is_primary DESC, priority DESC, id ASC",
        (movie_id,),
    )
    # 「回源站观看」与「打开源站」需要页面的规范地址；原始地址仍只给脱敏形态
    from .movie_identity import canonical_url, mask_url
    for s in row["sources"]:
        s["open_url"] = canonical_url(str(s.get("page_url") or ""))
        s["page_url"] = mask_url(str(s.get("page_url") or ""))
        s["play_url"] = mask_url(str(s.get("play_url") or ""))
        s["needs_site"] = "回源站观看" in str(s.get("check_note") or "")
        # 页面入口是稳定身份；playable 反映「现在能否直接播」
        s["has_page"] = bool(s["open_url"])
        # 只有「已验证可用」才算可播；stale / invalid 都退回「回源站」主入口
        s["playable"] = bool(
            str(s.get("status") or "") == "valid"
            and int(s.get("available") or 0) and s["play_url"])
        s["page_label"] = str(s["page_url"]).replace("https://", "").replace("http://", "")
        s["page_path"] = urlsplit(str(s["page_url"])).path or "/"
    # 前端播放按钮的开关：哪怕还没有虚拟文件记录，只要有可用在线地址就能播
    row["online_playable"] = bool(query_one(
        conn,
        "SELECT 1 FROM movie_sources WHERE movie_id = ? AND available = 1 "
        "AND play_url <> '' AND status NOT IN ('invalid','unsupported') LIMIT 1",
        (movie_id,)))
    row["progress"] = movie_progress(conn, movie_id)
    row["subtitles"] = subtitles.list_subtitles(conn, movie_id)
    # 元数据翻译缓存：只回传与当前标题 / 简介源文本匹配的译文，{lang: {title, plot}}
    from . import meta_translate
    row["translations"] = meta_translate.cached_map(conn, movie_id)
    # 冷归档影片：冷盘离线时详情页给出提示并仍允许尝试回迁
    row["cold_offline"] = False
    if row.get("cold_at"):
        from . import cold_archive
        offline = {str(x).replace("\\", "/").lower()
                   for x in cold_archive.roots_status().get("offline") or []}
        row["cold_offline"] = str(row.get("cold_root") or "").replace("\\", "/").lower() in offline
    return row


_EDITABLE = {
    "title", "original_title", "plot", "release_date", "runtime", "director",
    "rating", "favorite", "watched", "watchlist", "note", "code", "subtitle", "uncensored",
    "leak", "hd4k", "vr",
}

#: 可被字段锁保护、刮削不得覆盖的字段。与刮削 apply_metadata 的写入口径一致。
FIELD_LOCKABLE = (
    "title", "original_title", "plot", "release_date", "director", "runtime",
    "rating", "studio", "publisher", "series", "actresses", "genres", "tags",
    "cover", "fanart",
)


def get_field_locks(conn: sqlite3.Connection, movie_id: int) -> Dict[str, bool]:
    """读取某部影片的字段锁（只返回值为真的键）。"""
    row = query_one(conn, "SELECT field_locks FROM movies WHERE id = ?", (movie_id,))
    if not row:
        return {}
    try:
        data = json.loads(row.get("field_locks") or "{}")
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): True for k, v in data.items() if v and str(k) in FIELD_LOCKABLE}


def set_field_locks(conn: sqlite3.Connection, movie_id: int,
                    patch: Dict[str, Any]) -> Dict[str, bool]:
    """合并更新字段锁（patch 里 false/空值表示解锁），返回更新后的锁。"""
    locks = dict(get_field_locks(conn, movie_id))
    for key, value in (patch or {}).items():
        key = str(key)
        if key not in FIELD_LOCKABLE:
            continue
        if value:
            locks[key] = True
        else:
            locks.pop(key, None)
    conn.execute(
        "UPDATE movies SET field_locks = ?, updated_at = datetime('now','localtime') WHERE id = ?",
        (json.dumps(locks, ensure_ascii=False), movie_id),
    )
    return locks


def update_movie(conn: sqlite3.Connection, movie_id: int, payload: Dict[str, Any],
                 tag_source: str = "") -> None:
    sets: List[str] = []
    args: List[Any] = []

    for field in _EDITABLE:
        if field in payload:
            value = payload[field]
            if field in {"runtime", "favorite", "watched", "watchlist", "subtitle", "uncensored", "leak", "hd4k", "vr"}:
                value = int(value or 0)
            elif field == "rating":
                value = float(value or 0)
            else:
                value = norm_name(value) if field != "plot" else str(value or "")
            sets.append(f"{field} = ?")
            args.append(value)

    if "release_date" in payload:
        m = re.search(r"(\d{4})", str(payload.get("release_date") or ""))
        sets.append("year = ?")
        args.append(int(m.group(1)) if m else None)

    # 人工改过简介后不再标记为 AI 生成（AI 接口随后会自己覆写来源）
    if "plot" in payload:
        sets.append("plot_source = ?")
        args.append("manual")

    # 人工补填番号后，应当同步标记为「已识别」
    if "code" in payload:
        sets.append("has_code = ?")
        args.append(1 if norm_name(payload["code"]) else 0)
        sets.append("code_norm = ?")
        args.append(_smart_code(payload["code"]))

    # AI 建议标签：只写入影片上的待定建议列（JSON），**不建标签关联**——
    # 标签库 / 检索 / 统计全部读正式关联，AI 建议零污染；「转正」由前端并入 tags 再走关联写入
    if "tags_ai" in payload:
        items: List[str] = []
        for x in (payload.get("tags_ai") or []):
            name = norm_name(x)
            if name and name not in items:
                items.append(name)
        sets.append("tags_ai = ?")
        args.append(json.dumps(items[:12], ensure_ascii=False))

    for field, table in (("studio", "studios"), ("publisher", "studios"), ("series", "series")):
        if field in payload:
            col = "series_id" if field == "series" else f"{field}_id"
            sets.append(f"{col} = ?")
            args.append(get_or_create(conn, table, payload[field]))

    if sets:
        sets.append("updated_at = datetime('now','localtime')")
        conn.execute(f"UPDATE movies SET {', '.join(sets)} WHERE id = ?", [*args, movie_id])

    for kind, field in (("actress", "actresses"), ("genre", "genres")):
        if field in payload:
            set_relations(conn, movie_id, kind, _split_multi(payload[field]))

    if "tags" in payload:
        names = _split_multi(payload["tags"])
        if tag_source == "scraper":
            # 只替换解析来源的关联：人工 / 文件名推导 / AI 的标签不会被刮削清空
            set_tag_links(conn, movie_id, names, origin="scraper", replace_origin=True)
        elif tag_source == "ai":
            set_tag_links(conn, movie_id, names, origin="ai", replace_origin=False)
        else:
            replace_manual_tags(conn, movie_id, names)


# ------------------------------------------------------- 影片删除时的媒体清理
#
# 只删数据库行的话，封面 / 海报 / 预览图 / 字幕 / 证据图 / 转封装缓存会永久留在
# data/ 里且再没有任何引用（实测某库 247 部影片的 covers 目录里 378 个文件无主，
# 占 63MB）。这里在删库行之后统一清理，但严格限定在「软件自己管理的目录」内，
# 且只删「不再被其它影片引用」的文件 —— 用户媒体库里的 NFO / 外挂字幕一律不碰。

def collect_assets(conn: sqlite3.Connection, ids: Sequence[int]) -> List[Dict[str, Any]]:
    """删除前记下这批影片的封面 / 背景字段值（删完就查不到了）。"""
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    return query_all(conn, "SELECT id, cover, fanart FROM movies WHERE id IN (%s)" % ph, ids)


def purge_movie_assets(conn: sqlite3.Connection, entries: Sequence[Dict[str, Any]],
                       keep_covers: bool = False) -> Dict[str, int]:
    """删除这批影片独占的软件数据文件，返回 {"files", "bytes"}。

    **必须在 DELETE FROM movies 之后调用**：否则「还有没有别的影片引用这张封面」
    会把自己也算进去，等于永远不删。

    只处理 data/ 下由程序自己生成的东西：
      covers/preview/<id>/   subs/<id>/   adcheck/<id>.jpg   remux/<id>.mp4
      covers/<cover> + <stem>_poster.{jpg,json}   <fanart_dir>/<fanart>

    keep_covers=True 时保留封面与背景（「彻底删除」会写 history_archive 快照，
    「已离库」页要用封面图，留着更好看；这类操作次数少，占不了多少空间）。
    """
    from .config import COVER_DIR, DATA_DIR, REMUX_DIR, fanart_dir

    files = 0
    freed = 0

    def drop(p: Path) -> None:
        nonlocal files, freed
        try:
            if p.is_file():
                sz = p.stat().st_size
                p.unlink()
                files += 1
                freed += sz
            elif p.is_dir():
                n, b = _dir_size(p)
                shutil.rmtree(p, ignore_errors=True)
                files += n
                freed += b
        except OSError:                     # 被占用 / 权限不足：跳过，不影响删库
            pass

    for e in entries or []:
        mid = int(e.get("id") or 0)
        if mid <= 0:
            continue
        # 1) 以影片 id 命名的产物：天生只属于这一部，直接删
        drop(COVER_DIR / "preview" / str(mid))
        drop(DATA_DIR / "subs" / str(mid))
        drop(DATA_DIR / "adcheck" / ("%d.jpg" % mid))
        drop(REMUX_DIR / ("%d.mp4" % mid))
        # 2) 以文件名引用的封面 / 背景：还有别的影片在用、或要留给历史快照，就留着
        for field, base, derived in (
                ("cover", COVER_DIR, ("_poster.jpg", "_poster.json")),
                ("fanart", fanart_dir(), ())):
            if keep_covers:
                continue
            raw = str(e.get(field) or "").strip()
            fname = Path(raw).name           # 只取文件名，杜绝路径穿越
            if not fname:
                continue
            if query_one(conn, "SELECT 1 FROM movies WHERE %s = ? LIMIT 1" % field, (raw,)):
                continue
            stem = Path(fname).stem
            drop(base / fname)
            for sfx in derived:
                drop(base / (stem + sfx))
    return {"files": files, "bytes": freed}


def _delete_empty_movies(conn: sqlite3.Connection) -> Dict[str, Any]:
    """删掉没有任何文件记录的影片（已归档的保留），并清理它们的软件数据文件。"""
    where = ("id NOT IN (SELECT DISTINCT movie_id FROM movie_files) "
             "AND COALESCE(archived_at,'') = ''")
    victims = query_all(conn, "SELECT id, cover, fanart FROM movies WHERE " + where)
    if not victims:
        return {"movies": 0, "files": 0, "bytes": 0}
    conn.execute("DELETE FROM movies WHERE " + where)
    return {"movies": len(victims), **purge_movie_assets(conn, victims)}


def delete_empty_movies(conn: sqlite3.Connection) -> Dict[str, Any]:
    """公开入口：清掉没有任何文件记录的影片（劣质片清理删完记录后调用）。"""
    return _delete_empty_movies(conn)


def delete_movie(conn: sqlite3.Connection, movie_id: int,
                 purge_assets: bool = True) -> Dict[str, int]:
    """删除影片记录；默认一并清理它独占的软件数据文件。

    返回清理统计，调用方可以据此提示「同时回收了多少空间」。
    """
    entries = collect_assets(conn, [movie_id]) if purge_assets else []
    conn.execute("DELETE FROM movies WHERE id = ?", (movie_id,))
    return purge_movie_assets(conn, entries) if entries else {"files": 0, "bytes": 0}


# ----------------------------------------------------------------- 归档 / 清理

def archive_movies(conn: sqlite3.Connection, ids: Sequence[int], reason: str = "user") -> int:
    """归档：保留影片记录与观看历史，但从浏览 / 检索 / 待办里隐藏。

    与「删除」的区别是数据都还在，随时能恢复；与「标记缺失」的区别是不再出现在
    正常列表里，也不会被当成待处理项反复提醒。适合「文件删了、历史想留着」。
    """
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    cur = conn.execute(
        "UPDATE movies SET archived_at = datetime('now','localtime'), archive_reason = ? "
        "WHERE id IN (" + ph + ") AND COALESCE(archived_at, '') = ''",
        [str(reason or "user"), *ids],
    )
    return int(cur.rowcount or 0)


def restore_movies(conn: sqlite3.Connection, ids: Sequence[int]) -> int:
    """取消归档：重新出现在列表里（历史与进度本就一起保留着）。"""
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    cur = conn.execute(
        "UPDATE movies SET archived_at = '', archive_reason = '' "
        "WHERE id IN (" + ph + ") AND COALESCE(archived_at, '') <> ''",
        ids,
    )
    return int(cur.rowcount or 0)


def _movie_snapshot(conn: sqlite3.Connection, movie_id: int, reason: str) -> bool:
    """把一部影片的核心信息与观看历史写进 history_archive。

    **必须在删除之前调用**：watch_progress / watch_sessions 都是 CASCADE，
    影片一删历史就没了，而且表里没有任何可重建的来源（连 code/title 都没冗余）。
    """
    m = query_one(conn, "SELECT * FROM movies WHERE id = ?", (movie_id,))
    if not m:
        return False
    actresses = [r["name"] for r in query_all(
        conn,
        "SELECT a.name FROM movie_actress ma JOIN actresses a ON a.id = ma.actress_id "
        "WHERE ma.movie_id = ? ORDER BY a.name", (movie_id,))]
    genres = [r["name"] for r in query_all(
        conn,
        "SELECT g.name FROM movie_genre mg JOIN genres g ON g.id = mg.genre_id "
        "WHERE mg.movie_id = ? ORDER BY g.name", (movie_id,))]
    files = [{"path": r["path"], "size": r["size"]} for r in query_all(
        conn, "SELECT path, size FROM movie_files WHERE movie_id = ? "
              "AND COALESCE(kind,'local') <> 'online'", (movie_id,))]
    prog = query_one(
        conn, "SELECT position, finished FROM watch_progress WHERE movie_id = ?",
        (movie_id,)) or {}
    watched = float(scalar(
        conn, "SELECT COALESCE(SUM(watched_sec),0) FROM watch_sessions WHERE movie_id = ?",
        (movie_id,)) or 0)
    conn.execute(
        "INSERT INTO history_archive(code, title, cover, runtime, play_count, watched_sec, "
        "finished, progress, rating, favorite, genres_json, actresses_json, files_json, reason) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (m["code"] or "", m["title"] or "", m["cover"] or "", int(m["runtime"] or 0),
         int(m["play_count"] or 0), watched, int(prog.get("finished") or 0),
         float(prog.get("position") or 0), float(m["rating"] or 0), int(m["favorite"] or 0),
         json.dumps(genres, ensure_ascii=False), json.dumps(actresses, ensure_ascii=False),
         json.dumps(files, ensure_ascii=False), str(reason or "user_purge")),
    )
    return True


def purge_movies(conn: sqlite3.Connection, ids: Sequence[int],
                 reason: str = "user_purge") -> Dict[str, Any]:
    """彻底删除：**先写历史快照，再删影片**，最后清孤儿元数据与媒体文件。

    顺序不能反 —— 快照是观看历史唯一的可重建来源。
    媒体清理保留封面（快照里存了文件名，「已离库」页要用），只删预览图 / 字幕 /
    证据图 / 转封装缓存这些以影片 id 命名的派生产物。
    """
    ids = [int(i) for i in (ids or [])]
    out: Dict[str, Any] = {"snapshots": 0, "deleted": 0, "orphans": {}, "assets": {}}
    if not ids:
        return out
    entries = collect_assets(conn, ids)
    for mid in ids:
        if _movie_snapshot(conn, mid, reason):
            out["snapshots"] += 1
        conn.execute("DELETE FROM movies WHERE id = ?", (mid,))
        out["deleted"] += 1
    out["assets"] = purge_movie_assets(conn, entries, keep_covers=True)
    try:
        out["orphans"] = cleanup_orphans(conn)
    except Exception:
        out["orphans"] = {}
    return out


def cleanup_orphans(conn: sqlite3.Connection) -> Dict[str, int]:
    """清理没有任何关联影片的女优/类型/厂商/系列。"""
    result = {}
    result["actresses"] = conn.execute(
        "DELETE FROM actresses WHERE id NOT IN (SELECT actress_id FROM movie_actress)").rowcount
    result["genres"] = conn.execute(
        "DELETE FROM genres WHERE id NOT IN (SELECT genre_id FROM movie_genre)").rowcount
    result["tags"] = conn.execute(
        "DELETE FROM tags WHERE id NOT IN (SELECT tag_id FROM movie_tag)").rowcount
    result["studios"] = conn.execute(
        "DELETE FROM studios WHERE id NOT IN (SELECT COALESCE(studio_id,-1) FROM movies "
        "UNION SELECT COALESCE(publisher_id,-1) FROM movies)").rowcount
    result["series"] = conn.execute(
        "DELETE FROM series WHERE id NOT IN (SELECT COALESCE(series_id,-1) FROM movies)").rowcount
    return result


# ----------------------------------------------------------------- 发现与片单


def movie_progress(conn: sqlite3.Connection, movie_id: int) -> Optional[Dict[str, Any]]:
    row = query_one(
        conn, "SELECT position, duration, finished FROM watch_progress WHERE movie_id = ?", (movie_id,))
    if not row:
        return None
    return {"position": row["position"], "duration": row["duration"], "finished": row["finished"]}


def mark_played(conn: sqlite3.Connection, movie_id: int) -> None:
    """网页播放器开始播放时调用：播放次数 +1，并标记已看、更新最后播放时间。
    不会打开系统播放器，也不会启动外部监控。"""
    conn.execute(
        "UPDATE movies SET play_count = play_count + 1, watched = 1, "
        "last_played = datetime('now','localtime') WHERE id = ?",
        (movie_id,),
    )


def set_watch_progress(conn: sqlite3.Connection, movie_id: int,
                       position: float = 0, duration: float = 0) -> None:
    """记录/更新播放进度（秒）。position=0 视为清除进度；看过即标记 watched。

    duration 防御：心跳在流元数据未就绪（hls.js 切换期）时会报出极短的假时长，
    实测把 150 分钟的正片写成 11.97 秒，继续播放判断全乱——
    正片不可能短于 60 秒，这类值不采信；与已有时长骤降超 40% 的同样不采信。
    """
    position = float(position or 0)
    duration = float(duration or 0)
    old = query_one(
        conn, "SELECT position, duration FROM watch_progress WHERE movie_id = ?", (movie_id,))
    old_dur = float(old["duration"]) if old and old["duration"] else 0.0
    if 0 < duration < 60:
        duration = old_dur if old_dur >= 60 else 0.0
    elif duration > 0 and old_dur > 0 and duration < old_dur * 0.6:
        duration = old_dur
    finished = 1 if (duration and position >= duration * 0.95) else 0
    conn.execute(
        """INSERT INTO watch_progress(movie_id, position, duration, finished, updated_at)
           VALUES(?,?,?,?,datetime('now','localtime'))
           ON CONFLICT(movie_id) DO UPDATE SET
             position=excluded.position, duration=excluded.duration,
             finished=excluded.finished, updated_at=datetime('now','localtime')""",
        (movie_id, position, duration, finished),
    )
    if position > 0:
        conn.execute(
            "UPDATE movies SET watched = 1, last_played = datetime('now','localtime') WHERE id = ?",
            (movie_id,),
        )
    else:
        conn.execute("UPDATE movies SET watched = 0 WHERE id = ?", (movie_id,))


def continue_watching(conn: sqlite3.Connection, limit: int = 20) -> Dict[str, Any]:
    """返回「还没看完」的影片（有进度且未标记为看完），按最近观看排序。"""
    ids = [r["movie_id"] for r in query_all(
        conn,
        "SELECT movie_id FROM watch_progress WHERE position > 0 AND finished = 0 "
        "ORDER BY updated_at DESC LIMIT ?", (limit,))]
    if not ids:
        return {"items": [], "total": 0}
    placeholders = ",".join("?" * len(ids))
    rows = query_all(conn, f"{_LIST_SELECT} WHERE m.id IN ({placeholders}) "
            f"AND COALESCE(m.archived_at,'') = ''", ids)
    prog = {r["movie_id"]: r for r in query_all(
        conn,
        f"SELECT movie_id, position, duration FROM watch_progress WHERE movie_id IN ({placeholders})",
        ids)}
    order = {mid: i for i, mid in enumerate(ids)}
    items = []
    for r in rows:
        card = _row_to_card(r)
        p = prog.get(card["id"], {})
        pos = p.get("position") or 0
        dur = p.get("duration") or 0
        card["progress"] = {
            "position": pos,
            "duration": dur,
            "percent": round(pos / dur * 100, 1) if dur else 0,
        }
        items.append(card)
    items.sort(key=lambda c: order.get(c["id"], 999))
    return {"items": items, "total": len(items)}


def recent_watch(conn: sqlite3.Connection, page: int = 1, size: int = 60) -> Dict[str, Any]:
    """返回「最近观看」的影片（按最近一次观看去重），含观看进度与最近观看时间。

    与 continue_watching 不同：后者只含未看完；这里包含全部看过的影片（含看完的），
    按 watch_sessions.started_at 最近一次倒序去重，供「最近观看」片单式预览与连播。
    """
    page = max(1, int(page or 1))
    size = min(200, max(1, int(size or 60)))
    offset = (page - 1) * size

    # 每个影片取最近一次观看的 started_at
    total = int(scalar(conn, "SELECT COUNT(DISTINCT movie_id) FROM watch_sessions") or 0)
    ids = [r["movie_id"] for r in query_all(
        conn,
        """SELECT movie_id FROM watch_sessions
           GROUP BY movie_id ORDER BY MAX(started_at) DESC, movie_id DESC
           LIMIT ? OFFSET ?""", (size, offset))]

    items: list = []
    if ids:
        placeholders = ",".join("?" * len(ids))
        rows = query_all(conn, f"{_LIST_SELECT} WHERE m.id IN ({placeholders}) "
            f"AND COALESCE(m.archived_at,'') = ''", ids)
        prog = {r["movie_id"]: r for r in query_all(
            conn,
            f"SELECT movie_id, position, duration FROM watch_progress WHERE movie_id IN ({placeholders})",
            ids)}
        last_seen = {r["movie_id"]: r["started_at"] for r in query_all(
            conn,
            f"""SELECT movie_id, MAX(started_at) AS started_at FROM watch_sessions
                WHERE movie_id IN ({placeholders}) GROUP BY movie_id""", ids)}
        order = {mid: i for i, mid in enumerate(ids)}
        for r in rows:
            card = _row_to_card(r)
            p = prog.get(card["id"], {})
            pos = p.get("position") or 0
            dur = p.get("duration") or 0
            card["progress"] = {
                "position": pos,
                "duration": dur,
                "percent": round(pos / dur * 100, 1) if dur else 0,
            }
            card["last_played_at"] = last_seen.get(card["id"])
            items.append(card)
        items.sort(key=lambda c: order.get(c["id"], 999))

    return {"items": items, "total": total, "page": page, "page_size": size,
            "pages": max(1, (total + size - 1) // size)}


def similar_movies(conn: sqlite3.Connection, movie_id: int, limit: int = 12) -> Dict[str, Any]:
    """基于共演女优(权重10) / 同类型(4) / 同厂商(3) / 同系列(3) / 同导演(2) 的相似度推荐。

    兜底增强：即使影片未刮削（无 series_id / 女优等），只要番号可识别，仍可凭「番号前缀
    即系列代码」(如 F2C / SSIS) 归入同系列，从而参与相似推荐——命名不同(编号不同)的同一
    系列影片因此也能被推荐出来。
    """
    # 目标影片的番号前缀（大写，取 '-' 之前的部分），无番号则为空串
    tgt_code = query_one(conn, "SELECT code FROM movies WHERE id = ?", (movie_id,))
    tgt_prefix = ""
    if tgt_code and tgt_code["code"]:
        c = tgt_code["code"].upper()
        pos = c.find("-")
        tgt_prefix = c[:pos] if pos > 0 else c
    has_prefix = tgt_prefix != ""

    score_sql = """
        WITH scored AS (
            SELECT m.id AS mid, m.created_at AS cdate,
              (SELECT COUNT(*) FROM movie_actress ma2
                  JOIN movie_actress ma_t ON ma_t.actress_id = ma2.actress_id
                  WHERE ma_t.movie_id = ? AND ma2.movie_id = m.id) * 10
              + (SELECT COUNT(*) FROM movie_genre mg2
                  JOIN movie_genre mg_t ON mg_t.genre_id = mg2.genre_id
                  WHERE mg_t.movie_id = ? AND mg2.movie_id = m.id) * 4
              + (CASE WHEN m.studio_id IS NOT NULL AND m.studio_id = (SELECT studio_id FROM movies WHERE id = ?) THEN 3 ELSE 0 END)
              + (CASE
                   WHEN m.series_id IS NOT NULL AND m.series_id = (SELECT series_id FROM movies WHERE id = ?) THEN 3
                   WHEN ? = 1 AND m.has_code = 1 THEN
                     (CASE WHEN substr(UPPER(m.code), 1, CASE WHEN instr(UPPER(m.code), '-') > 1 THEN instr(UPPER(m.code), '-') - 1 ELSE length(m.code) END) = ? THEN 3 ELSE 0 END)
                   ELSE 0 END)
              + (CASE WHEN m.director <> '' AND m.director = (SELECT director FROM movies WHERE id = ?) THEN 2 ELSE 0 END) AS score
            FROM movies m
            WHERE m.id <> ?
        )
        SELECT mid, score FROM scored WHERE score > 0 ORDER BY score DESC, cdate DESC LIMIT ?
    """
    # 参数顺序: 女优?, 类型?, studio?, series?, has_prefix?, prefix?, 导演?, id, limit
    rows = query_all(conn, score_sql,
                     [movie_id, movie_id, movie_id, movie_id, (1 if has_prefix else 0), tgt_prefix, movie_id, movie_id, limit])
    ids = [r["mid"] for r in rows]
    if not ids:
        return {"items": [], "total": 0}
    placeholders = ",".join("?" * len(ids))
    cards = {c["id"]: c for c in (
        _row_to_card(r) for r in query_all(conn, f"{_LIST_SELECT} WHERE m.id IN ({placeholders}) "
            f"AND COALESCE(m.archived_at,'') = ''", ids))}
    ordered = [cards[i] for i in ids if i in cards]
    return {"items": ordered, "total": len(ordered)}


# ----- 用户自建片单 -----

# 系统预置片单：随影片库自动更新，不可删除/手动编辑。
# 本质是按特殊排序键动态聚合的 smart 片单。
SYSTEM_COLLECTIONS = [
    {"key": "top_played", "name": "播放最多", "sort": "play_desc", "desc": "按播放次数从高到低"},
    {"key": "top_rated", "name": "评分最高", "sort": "rating_desc", "desc": "按用户评分从高到低"},
    {"key": "most_actresses", "name": "群星荟萃", "sort": "actress_count_desc", "desc": "出演女优最多的作品"},
    {"key": "latest_added", "name": "最近入库", "sort": "added_desc", "desc": "最近加入影片库的影片"},
]


def ensure_system_collections(conn: sqlite3.Connection) -> None:
    """保证系统片单存在（按 system_key 去重），已存在则跳过。"""
    existing = {r["system_key"] for r in query_all(conn, "SELECT system_key FROM collections WHERE system_key <> ''")}
    for sc in SYSTEM_COLLECTIONS:
        if sc["key"] in existing:
            continue
        create_collection(
            conn, sc["name"], kind="system",
            rule={"params": {"sort": sc["sort"]}},
            system_key=sc["key"],
        )


def system_collection_desc(system_key: str) -> str:
    for sc in SYSTEM_COLLECTIONS:
        if sc["key"] == system_key:
            return sc["desc"]
    return ""


def list_collections(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = query_all(
        conn,
        """SELECT c.id, c.name, c.kind, c.rule, c.system_key, c.cover_movie_id,
                  (SELECT COUNT(*) FROM collection_items ci WHERE ci.collection_id = c.id) AS count,
                  (SELECT m.cover FROM collection_items ci JOIN movies m ON m.id = ci.movie_id
                      WHERE ci.collection_id = c.id AND m.cover <> '' LIMIT 1) AS cover,
                  (SELECT m.id FROM collection_items ci JOIN movies m ON m.id = ci.movie_id
                      WHERE ci.collection_id = c.id AND m.cover <> '' LIMIT 1) AS cover_id
           FROM collections c ORDER BY c.created_at DESC, c.id DESC""",
    )
    out = []
    for r in rows:
        d = dict(r)
        if (d.get("kind") or "manual") != "manual":
            # 智能片单：影片由规则动态计算，不存 collection_items，需实时统计
            try:
                params = _smart_params(d.get("rule"))
            except Exception:
                params = {}
            res = search_movies(conn, {**params, "page_size": 3})
            d["count"] = int(res.get("total") or 0)
            previews = [m for m in res.get("items", []) if m.get("cover")]
            d["preview_ids"] = [int(m["id"]) for m in previews[:3]]
            if previews:
                d["cover"] = previews[0]["cover"]
                d["cover_id"] = int(previews[0]["id"])
            else:
                d["cover"] = ""
                d["cover_id"] = None
            d["rule_params"] = params
            if d.get("kind") == "system":
                d["system_desc"] = system_collection_desc(d.get("system_key") or "")
        else:
            # 前 3 部有封面的影片 id，用于列表拼图预览
            previews = query_all(
                conn,
                """SELECT m.id FROM collection_items ci
                     JOIN movies m ON m.id = ci.movie_id
                     WHERE ci.collection_id = ? AND m.cover <> ''
                     ORDER BY ci.position ASC LIMIT 3""",
                (d["id"],),
            )
            d["preview_ids"] = [int(x["id"]) for x in previews]
        out.append(d)
    return out


def _smart_params(rule: Any) -> Dict[str, Any]:
    """从 collections.rule 解析出 search_movies 用的参数。"""
    if isinstance(rule, str):
        if not rule:
            return {}
        try:
            rule = json.loads(rule)
        except Exception:
            return {}
    if isinstance(rule, dict):
        return rule.get("params") or {}
    return {}


def create_collection(conn: sqlite3.Connection, name: str, kind: str = "manual", rule: Any = "",
                      system_key: str = "") -> int:
    name = norm_name(name)
    if not name:
        raise ValueError("片单名称不能为空")
    if isinstance(rule, (dict, list)):
        rule = _j(rule)
    return int(conn.execute(
        "INSERT INTO collections(name, kind, rule, system_key) VALUES(?,?,?,?)",
        (name, kind, rule or "", system_key or "")).lastrowid)


def rename_collection(conn: sqlite3.Connection, cid: int, name: str) -> None:
    name = norm_name(name)
    if not name:
        raise ValueError("片单名称不能为空")
    conn.execute("UPDATE collections SET name = ? WHERE id = ?", (name, cid))


def delete_collection(conn: sqlite3.Connection, cid: int) -> None:
    info = conn.execute("SELECT kind FROM collections WHERE id=?", (cid,)).fetchone()
    if info and (info["kind"] or "manual") == "system":
        raise ValueError("系统片单不可删除")
    conn.execute("DELETE FROM collections WHERE id = ?", (cid,))


def add_to_collection(conn: sqlite3.Connection, cid: int, movie_id: int) -> None:
    info = conn.execute("SELECT kind FROM collections WHERE id=?", (cid,)).fetchone()
    if info and (info["kind"] or "manual") != "manual":
        raise ValueError("智能/系统清单由规则自动生成，不能手动添加")
    conn.execute(
        "INSERT OR IGNORE INTO collection_items(collection_id, movie_id, position) "
        "SELECT ?, ?, COALESCE(MAX(position), 0) + 1 FROM collection_items WHERE collection_id = ?",
        (cid, movie_id, cid))


def remove_from_collection(conn: sqlite3.Connection, cid: int, movie_id: int) -> None:
    conn.execute(
        "DELETE FROM collection_items WHERE collection_id = ? AND movie_id = ?", (cid, movie_id))


def reorder_collection(conn: sqlite3.Connection, cid: int, ordered_ids: List[int]) -> None:
    """按给定的 movie_id 顺序重排手动清单（仅 manual 生效）。"""
    info = conn.execute("SELECT kind FROM collections WHERE id=?", (cid,)).fetchone()
    if info and (info["kind"] or "manual") == "smart":
        raise ValueError("智能清单由规则自动生成，不能手动排序")
    # 仅保留确实属于该清单的 id，按传入顺序写回 position
    valid = {r[0] for r in conn.execute(
        "SELECT movie_id FROM collection_items WHERE collection_id = ?", (cid,)).fetchall()}
    seq = [mid for mid in ordered_ids if mid in valid]
    for pos, mid in enumerate(seq, start=1):
        conn.execute(
            "UPDATE collection_items SET position = ? WHERE collection_id = ? AND movie_id = ?",
            (pos, cid, mid))


def get_collection_playhead(conn: sqlite3.Connection, cid: int):
    row = conn.execute(
        "SELECT movie_id FROM collection_playhead WHERE collection_id = ?", (cid,)).fetchone()
    return row["movie_id"] if row else None


def set_collection_playhead(conn: sqlite3.Connection, cid: int, movie_id: int) -> None:
    conn.execute(
        "INSERT INTO collection_playhead(collection_id, movie_id) VALUES(?, ?) "
        "ON CONFLICT(collection_id) DO UPDATE SET movie_id = excluded.movie_id, "
        "updated_at = datetime('now','localtime')",
        (cid, movie_id))


def smart_query(conn: sqlite3.Connection, rule: Any, page: int = 1,
                 size: int = 60) -> Dict[str, Any]:
    """按智能清单规则聚合影片。

    rule 可以是 JSON 字符串（库里存储形态）或 dict；约定取 rule["params"] 作为
    筛选参数。参数键与 search_movies 基本一致：cond 为状态标志（watched/unwatched/
    favorite 等，见 FLAG_CLAUSES）、min_rating 评分下限、genre/actress 分类名、
    sort 排序键。"""
    params: Dict[str, Any] = {}
    if isinstance(rule, str):
        try:
            rule = json.loads(rule)
        except Exception:
            rule = {}
    if isinstance(rule, dict):
        params = rule.get("params") if isinstance(rule.get("params"), dict) else dict(rule)
    params = params or {}

    # cond 是前端单选的状态条件（如 unwatched/watched/favorite），映射到 FLAG_CLAUSES
    cond = params.get("cond")
    if cond and cond not in params:
        params[cond] = 1

    where, args = _build_where(params, conn)
    order = SORTS.get(str(params.get("sort") or "added_desc"), SORTS["added_desc"])
    page = max(1, int(page or 1))
    size = min(500, max(1, int(size or 60)))
    offset = (page - 1) * size

    total = int(scalar(
        conn,
        "SELECT COUNT(*) FROM movies m "
        "LEFT JOIN studios st ON st.id = m.studio_id "
        "LEFT JOIN series se ON se.id = m.series_id" + where,
        args,
    ))
    rows = query_all(
        conn,
        f"{_LIST_SELECT}{where} ORDER BY {order} LIMIT ? OFFSET ?",
        [*args, size, offset],
    )
    return {
        "total": total,
        "page": page,
        "page_size": size,
        "pages": max(1, (total + size - 1) // size),
        "items": [_row_to_card(r) for r in rows],
    }


def collection_movies(conn: sqlite3.Connection, cid: int, page: int = 1,
                      size: int = 60) -> Dict[str, Any]:
    info = conn.execute("SELECT kind, rule FROM collections WHERE id=?", (cid,)).fetchone()
    if info and (info["kind"] or "manual") != "manual":
        return smart_query(conn, info["rule"], page, size)
    total = int(scalar(conn, "SELECT COUNT(*) FROM collection_items WHERE collection_id = ?", (cid,)))
    pages = max(1, (total + size - 1) // size)
    page = max(1, min(int(page), pages))
    offset = (page - 1) * size
    rows = query_all(
        conn,
        f"{_LIST_SELECT} JOIN collection_items ci ON ci.movie_id = m.id "
        "WHERE ci.collection_id = ? ORDER BY ci.position ASC, m.id DESC LIMIT ? OFFSET ?",
        (cid, size, offset),
    )
    return {
        "total": total,
        "page": page,
        "page_size": size,
        "pages": pages,
        "playhead": get_collection_playhead(conn, cid),
        "items": [_row_to_card(r) for r in rows],
    }


# ----------------------------------------------------------------- 聚合面板


def facets(conn: sqlite3.Connection, limit: int = 300) -> Dict[str, Any]:
    def top(sql: str) -> List[Dict[str, Any]]:
        return query_all(conn, sql, (limit,))

    return {
        "actresses": top(
            "SELECT a.name, COUNT(*) AS count FROM movie_actress ma "
            "JOIN actresses a ON a.id = ma.actress_id GROUP BY a.id "
            "ORDER BY count DESC, a.name LIMIT ?"),
        "genres": top(
            "SELECT g.name, COUNT(*) AS count FROM movie_genre mg "
            "JOIN genres g ON g.id = mg.genre_id GROUP BY g.id "
            "ORDER BY count DESC, g.name LIMIT ?"),
        "studios": top(
            "SELECT st.name, COUNT(*) AS count FROM movies m "
            "JOIN studios st ON st.id = m.studio_id GROUP BY st.id "
            "ORDER BY count DESC, st.name LIMIT ?"),
        "series": top(
            "SELECT se.name, COUNT(*) AS count FROM movies m "
            "JOIN series se ON se.id = m.series_id GROUP BY se.id "
            "ORDER BY count DESC, se.name LIMIT ?"),
        "tags": top(
            "SELECT * FROM ("
            "  SELECT t.id AS id, t.name, COALESCE(t.parent_id, 0) AS parent_id, "
            "    (SELECT COUNT(DISTINCT mt.movie_id) FROM movie_tag mt "
            "       JOIN tags x ON x.id = mt.tag_id "
            "      WHERE COALESCE(mt.suppressed, 0) = 0 AND COALESCE(x.hidden, 0) = 0 "
            "        AND (x.id = t.id OR x.parent_id = t.id "
            "             OR x.parent_id IN (SELECT tc.id FROM tags tc WHERE tc.parent_id = t.id))"
            "    ) AS count "
            "  FROM tags t WHERE COALESCE(t.hidden, 0) = 0"
            ") WHERE count > 0 ORDER BY count DESC, name LIMIT ?"),
        "years": query_all(
            conn,
            "SELECT year AS name, year, COUNT(*) AS count FROM movies WHERE year IS NOT NULL "
            "GROUP BY year ORDER BY year DESC"),
        "prefixes": query_all(
            conn,
            "SELECT substr(code, 1, instr(code, '-') - 1) AS name, COUNT(*) AS count "
            "FROM movies WHERE has_code = 1 AND instr(code, '-') > 1 "
            "GROUP BY name ORDER BY count DESC, name LIMIT ?", (limit,)),
        # 内嵌中文字幕：text（文本轨，可直接读）/ image（图形轨，需 OCR）
        "embed_zh": query_all(
            conn,
            "SELECT CASE WHEN embed_sub_zh = 0 THEN 'none' "
            "WHEN embed_sub_zh_kind = 'text' THEN 'text' ELSE 'image' END AS kind, "
            "COUNT(*) AS count FROM movies GROUP BY kind"),
        # 来源状态（派生）：纯本地 / 双源 / 在线可播 / 仅页面可达
        "source_states": [
            {"name": "local", "count": int(scalar(
                conn, f"SELECT COUNT(*) FROM movies m WHERE {_LOCAL_ALIVE} AND NOT {_SRC_ANY}"))},
            {"name": "hybrid", "count": int(scalar(
                conn, f"SELECT COUNT(*) FROM movies m WHERE {_LOCAL_ALIVE} AND {_SRC_ANY}"))},
            {"name": "online", "count": int(scalar(
                conn, f"SELECT COUNT(*) FROM movies m WHERE NOT {_LOCAL_ALIVE} AND {_SRC_OK}"))},
            {"name": "page", "count": int(scalar(
                conn, f"SELECT COUNT(*) FROM movies m WHERE NOT {_LOCAL_ALIVE} "
                      f"AND {_SRC_ANY} AND NOT {_SRC_OK}"))},
            {"name": "empty", "count": int(scalar(
                conn, f"SELECT COUNT(*) FROM movies m WHERE NOT {_LOCAL_ALIVE} "
                      f"AND NOT {_SRC_ANY}"))},
        ],
        # 站点分面：登记过的来源站点及覆盖条目数，用于「按站点看收藏」
        "sites": top(
            "SELECT ms.site AS name, COUNT(DISTINCT ms.movie_id) AS count "
            "FROM movie_sources ms WHERE ms.site <> '' GROUP BY ms.site "
            "ORDER BY count DESC, ms.site LIMIT ?"),
    }


def actress_wall(conn: sqlite3.Connection, q: str = "", sort: str = "count",
                 limit: int = 500, followed_only: bool = False) -> List[Dict[str, Any]]:
    order = {"count": "count DESC, a.name", "name": "a.name", "recent": "last_add DESC", "followed": "a.followed DESC, count DESC"}.get(sort, "count DESC")
    where, args = ("WHERE a.name LIKE ?", [f"%{norm_name(q)}%"]) if norm_name(q) else ("", [])
    if followed_only:
        where = where + " AND a.followed=1" if where else "WHERE a.followed=1"
    return query_all(
        conn,
        f"""SELECT a.id, a.name, a.avatar, a.favorite, a.followed, COUNT(ma.movie_id) AS count,
                   MAX(m.created_at) AS last_add,
                   (SELECT m2.cover FROM movie_actress ma2 JOIN movies m2 ON m2.id = ma2.movie_id
                     WHERE ma2.actress_id = a.id AND m2.cover <> '' LIMIT 1) AS sample_cover,
                   (SELECT m3.id FROM movie_actress ma3 JOIN movies m3 ON m3.id = ma3.movie_id
                     WHERE ma3.actress_id = a.id AND m3.cover <> '' LIMIT 1) AS sample_id
            FROM actresses a
            LEFT JOIN movie_actress ma ON ma.actress_id = a.id
            LEFT JOIN movies m ON m.id = ma.movie_id
            {where}
            GROUP BY a.id
            ORDER BY {order}
            LIMIT ?""",
        [*args, limit],
    )


def storage_stats(conn):
    """磁盘占用分布：按盘符、厂商、年份、文件类型，最大文件，以及整体汇总。

    纯在线影片的虚拟记录（kind='online'）不占磁盘，全部排除在文件口径之外。
    """
    local = "COALESCE(f.kind,'local') <> 'online'"
    by_disk = conn.execute(
        "SELECT substr(f.path, 1, 3) AS drive, COUNT(*) AS files, "
        "SUM(f.size) AS bytes, COUNT(DISTINCT f.movie_id) AS movies "
        "FROM movie_files f WHERE f.missing = 0 AND " + local + " GROUP BY drive ORDER BY bytes DESC"
    ).fetchall()
    by_studio = conn.execute(
        "SELECT COALESCE(s.name, '未知') AS studio, "
        "COUNT(*) AS n, SUM(f.size) AS bytes "
        "FROM movies m JOIN movie_files f ON f.movie_id = m.id AND f.missing = 0 "
        "LEFT JOIN studios s ON s.id = m.studio_id "
        "WHERE " + local + " GROUP BY studio ORDER BY bytes DESC LIMIT 15"
    ).fetchall()
    by_year = conn.execute(
        "SELECT COALESCE(m.year, 0) AS year, COUNT(*) AS n, SUM(f.size) AS bytes "
        "FROM movies m JOIN movie_files f ON f.movie_id = m.id AND f.missing = 0 "
        "WHERE " + local + " GROUP BY year ORDER BY year DESC LIMIT 15"
    ).fetchall()
    by_ext = conn.execute(
        "SELECT COALESCE(NULLIF(f.ext, ''), '未知') AS ext, "
        "COUNT(*) AS files, SUM(f.size) AS bytes "
        "FROM movie_files f WHERE f.missing = 0 AND " + local + " GROUP BY ext ORDER BY bytes DESC"
    ).fetchall()
    by_genre = conn.execute(
        "SELECT COALESCE(g.name, '未分类') AS genre, "
        "COUNT(DISTINCT m.id) AS movies, SUM(f.size) AS bytes "
        "FROM movies m "
        "JOIN movie_files f ON f.movie_id = m.id AND f.missing = 0 "
        "LEFT JOIN movie_genre mg ON mg.movie_id = m.id "
        "LEFT JOIN genres g ON g.id = mg.genre_id "
        "WHERE " + local + " GROUP BY g.id ORDER BY bytes DESC LIMIT 15"
    ).fetchall()
    largest = conn.execute(
        "SELECT f.id AS file_id, f.size AS bytes, f.filename, f.ext, f.movie_id, "
        "COALESCE(NULLIF(m.title, ''), m.code, '#' || m.id) AS movie_name "
        "FROM movie_files f JOIN movies m ON m.id = f.movie_id "
        "WHERE f.missing = 0 AND " + local + " ORDER BY f.size DESC LIMIT 8"
    ).fetchall()
    total = conn.execute(
        "SELECT COUNT(*) AS movies, SUM(file_count) AS files, SUM(size) AS bytes FROM movies"
    ).fetchone()
    return {
        "by_disk": [dict(r) for r in by_disk],
        "by_studio": [dict(r) for r in by_studio],
        "by_year": [dict(r) for r in by_year],
        "by_ext": [dict(r) for r in by_ext],
        "by_genre": [dict(r) for r in by_genre],
        "largest": [dict(r) for r in largest],
        "total": dict(total),
    }


def _dir_size(p: Path) -> Tuple[int, int]:
    """统计目录下文件个数与总字节数（不递归子目录的文件数按需）。"""
    if not p.exists() or not p.is_dir():
        return 0, 0
    n = 0
    total = 0
    for f in p.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
                n += 1
            except OSError:
                pass
    return n, total


def _list_temp_files() -> List[Path]:
    """covers 下的临时抽帧/候选文件（_extract_ / _cand_ / _dbg_）。"""
    from .config import COVER_DIR as _CD
    if not _CD.is_dir():
        return []
    return [f for f in _CD.iterdir()
            if f.is_file() and f.name.startswith(("_extract_", "_cand_", "_dbg_"))]


# Chrome 用户目录下纯缓存性质的子目录：删掉只是下次重新下载资源，不影响登录态
_CHROME_CACHE_DIRS = frozenset({
    "Cache", "Code Cache", "GPUCache", "ShaderCache", "DawnCache",
    "GrShaderCache", "DawnGraphiteCache", "DawnWebGPUCache", "Media Cache",
})


def _orphan_ids(conn: sqlite3.Connection, base: Path) -> List[str]:
    """base 下以影片 id 命名的子项（目录或文件主干），id 已不在 movies 表。"""
    if not base.is_dir():
        return []
    valid = {r["id"] for r in query_all(conn, "SELECT id FROM movies")}
    out: List[str] = []
    for p in base.iterdir():
        try:
            mid = int(p.name if p.is_dir() else os.path.splitext(p.name)[0])
        except (ValueError, OSError):
            continue
        if mid not in valid:
            out.append(p.name)
    return out


def software_storage_stats(conn: sqlite3.Connection) -> Dict[str, Any]:
    """统计软件自身的数据目录占用，按「数据 / 缓存 / 组件」三组返回。

    历史上只统计了封面、预览图、头像、背景图、临时文件、数据库；随着功能增加，
    字幕下载、广告证据图、播放重封装、刮削浏览器目录、扩展组件与模型都占了不少
    空间（实测能到 180MB 以上），这里一并补上，并给出一键清理项。

    covers 已扣除 covers/preview 子目录，避免与 previews 重复计数。
    """
    from .config import (AVATAR_DIR, CONFIG_PATH, COVER_DIR, DATA_DIR, DB_PATH,
                         REMUX_DIR, avatar_dir, fanart_dir)

    def entry(label: str, n: int, b: int, group: str = "data") -> Dict[str, Any]:
        return {"label": label, "files": n, "bytes": b, "group": group}

    # ---- 数据：封面 / 预览 / 头像 / 背景 / 字幕 / 证据图 / 数据库 / 配置
    preview_dir = COVER_DIR / "preview"
    pv_n, pv_bytes = _dir_size(preview_dir)
    cover_n, cover_bytes = _dir_size(COVER_DIR)
    cover_n -= pv_n                       # 预览图单独成项，主目录里扣掉
    cover_bytes -= pv_bytes

    av_n, av_bytes = _dir_size(avatar_dir())
    fa_n, fa_bytes = _dir_size(fanart_dir())
    # 在线字幕 + 语音识别草稿：data/subs/<movie_id>/
    subs_dir = DATA_DIR / "subs"
    subs_n, subs_bytes = _dir_size(subs_dir)
    # 广告证据图：data/adcheck/<movie_id>.jpg
    ad_dir = DATA_DIR / "adcheck"
    ad_n, ad_bytes = _dir_size(ad_dir)

    db_bytes = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    cfg_bytes = CONFIG_PATH.stat().st_size if CONFIG_PATH.exists() else 0

    # ---- 缓存：可随时清理，不影响已入库数据
    temp_files = _list_temp_files()
    temp_n = len(temp_files)
    temp_bytes = 0
    for f in temp_files:
        try:
            temp_bytes += f.stat().st_size
        except OSError:
            pass
    rm_n, rm_bytes = _dir_size(REMUX_DIR)
    asr_tmp = DATA_DIR / "asr"                # 提取对白的临时音轨（正常情况下提取完即删）
    at_n, at_bytes = _dir_size(asr_tmp)
    chrome_dir = DATA_DIR / "chrome_profile"  # 刮削用的浏览器用户目录
    ch_n, ch_bytes = _dir_size(chrome_dir)
    # 其中真正可安全清理的只有浏览器自己的缓存目录（登录态 / Cookie 不能动）
    cc_n = cc_bytes = 0
    if chrome_dir.is_dir():
        for d in chrome_dir.rglob("*"):
            if d.is_dir() and d.name in _CHROME_CACHE_DIRS:
                n, b = _dir_size(d)
                cc_n += n
                cc_bytes += b
    log_n = log_bytes = 0
    for f in sorted(DATA_DIR.glob("*.log")):
        try:
            log_bytes += f.stat().st_size
            log_n += 1
        except OSError:
            pass
    # 数据库备份（library.db.bak20261107 这类），保留最新一份即可
    bak_files = sorted(p for p in DATA_DIR.glob("*.db.bak*") if p.is_file())
    bak_n = len(bak_files)
    bak_bytes = 0
    for f in bak_files:
        try:
            bak_bytes += f.stat().st_size
        except OSError:
            pass

    # ---- 组件：功能性二进制与模型，占空间但删了功能就坏，不参与清理
    ext_n = ext_bytes = 0
    try:
        from .ext_components import ext_root
        ext_n, ext_bytes = _dir_size(Path(ext_root()))
    except Exception:
        pass
    mdl_n, mdl_bytes = _dir_size(DATA_DIR / "models")

    dirs = [
        entry("covers", cover_n, cover_bytes),
        entry("previews", pv_n, pv_bytes),
        entry("avatars", av_n, av_bytes),
        entry("fanarts", fa_n, fa_bytes),
        entry("subs", subs_n, subs_bytes),
        entry("adcheck", ad_n, ad_bytes),
        entry("db", 1, db_bytes),
        entry("config", 1, cfg_bytes),
        entry("temp", temp_n, temp_bytes, "cache"),
        entry("remux", rm_n, rm_bytes, "cache"),
        entry("asr", at_n, at_bytes, "cache"),
        entry("chrome", ch_n, ch_bytes, "cache"),
        entry("logs", log_n, log_bytes, "cache"),
        entry("backup", bak_n, bak_bytes, "cache"),
        entry("ext", ext_n, ext_bytes, "component"),
        entry("models", mdl_n, mdl_bytes, "component"),
    ]
    total_files = sum(d["files"] for d in dirs)
    total_bytes = sum(d["bytes"] for d in dirs)

    # ---- 可清理项（孤儿 / 临时 / 缓存）
    def orphan_stat(base: Path) -> Dict[str, Any]:
        names = _orphan_ids(conn, base)
        n = b = 0
        for name in names:
            p = base / name
            nn, bb = _dir_size(p) if p.is_dir() else (1, p.stat().st_size if p.exists() else 0)
            n += nn
            b += bb
        return {"files": n, "bytes": b, "items": names}

    return {
        "dirs": dirs,
        "groups": {
            "data": {"files": sum(d["files"] for d in dirs if d["group"] == "data"),
                     "bytes": sum(d["bytes"] for d in dirs if d["group"] == "data")},
            "cache": {"files": sum(d["files"] for d in dirs if d["group"] == "cache"),
                      "bytes": sum(d["bytes"] for d in dirs if d["group"] == "cache")},
            "component": {"files": sum(d["files"] for d in dirs if d["group"] == "component"),
                          "bytes": sum(d["bytes"] for d in dirs if d["group"] == "component")},
        },
        "total": {"files": total_files, "bytes": total_bytes},
        "cleanable": {
            "temp": {"files": temp_n, "bytes": temp_bytes},
            "preview_orphan": orphan_stat(preview_dir),
            "subs_orphan": orphan_stat(subs_dir),
            "ad_orphan": orphan_stat(ad_dir),
            "asr": {"files": at_n, "bytes": at_bytes},
            "remux": {"files": rm_n, "bytes": rm_bytes},
            "chrome": {"files": cc_n, "bytes": cc_bytes},
            "logs": {"files": log_n, "bytes": log_bytes},
            "backup": {"files": max(0, bak_n - 1), "bytes": sum(
                f.stat().st_size for f in bak_files[1:] if f.exists()) if bak_n > 1 else 0},
        },
    }


def clean_software_storage(conn: sqlite3.Connection, targets: List[str]) -> Dict[str, Any]:
    """按 targets 清理软件数据。targets 可取：
    - 'temp'            : 临时抽帧/候选文件
    - 'preview_orphan'  : 孤儿预览图（影片已不存在的预览目录）
    - 'preview_all'     : 全部预览图（需在详情页重新生成）
    - 'subs_orphan'     : 孤儿字幕（影片已删除的 data/subs/<id>/）
    - 'ad_orphan'       : 孤儿广告证据图（data/adcheck/<id>.jpg）
    - 'asr'             : 提取对白留下的临时音轨（data/asr/）
    - 'remux'           : 播放重封装缓存（data/remux/），下次播放自动重建
    - 'chrome'          : 刮削浏览器的缓存目录（保留登录态与 Cookie）
    - 'logs'            : data/ 下的运行日志
    - 'backup'          : 旧数据库备份（保留最新一份）
    - 'db_vacuum'       : 收缩数据库未用空间
    返回清理统计。"""
    from .config import COVER_DIR
    removed = 0
    freed = 0
    cleared: List[str] = []

    if "temp" in targets:
        for f in _list_temp_files():
            try:
                sz = f.stat().st_size
                f.unlink()
                removed += 1
                freed += sz
            except OSError:
                pass
        cleared.append("temp")

    if "preview_orphan" in targets:
        valid_ids = {r["id"] for r in query_all(conn, "SELECT id FROM movies")}
        preview_dir = COVER_DIR / "preview"
        if preview_dir.is_dir():
            for d in preview_dir.iterdir():
                if not d.is_dir():
                    continue
                try:
                    mid = int(d.name)
                except ValueError:
                    mid = -1
                if mid in valid_ids:
                    continue
                n, b = _dir_size(d)
                try:
                    import shutil as _sh
                    _sh.rmtree(d)
                    removed += n
                    freed += b
                except OSError:
                    pass
        cleared.append("preview_orphan")

    if "preview_all" in targets:
        preview_dir = COVER_DIR / "preview"
        if preview_dir.is_dir():
            for d in preview_dir.iterdir():
                if d.is_dir():
                    n, b = _dir_size(d)
                    try:
                        import shutil as _sh
                        _sh.rmtree(d)
                        removed += n
                        freed += b
                    except OSError:
                        pass
        # 清空预览记录，详情页可重新生成
        conn.execute("DELETE FROM movie_previews")
        cleared.append("preview_all")

    if "subs_orphan" in targets or "ad_orphan" in targets:
        from .config import DATA_DIR as _DD
        for key, sub in (("subs_orphan", "subs"), ("ad_orphan", "adcheck")):
            if key not in targets:
                continue
            base = _DD / sub
            for name in _orphan_ids(conn, base):
                p = base / name
                try:
                    if p.is_dir():
                        n, b = _dir_size(p)
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        b, n = p.stat().st_size, 1
                        p.unlink()
                    removed += n
                    freed += b
                except OSError:
                    pass
            cleared.append(key)

    if "asr" in targets:
        from .config import DATA_DIR as _DD
        d = _DD / "asr"                      # 提取对白的临时音轨，删了不影响成品字幕
        if d.is_dir():
            for p in list(d.iterdir()):
                try:
                    if p.is_dir():
                        n, b = _dir_size(p)
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        b, n = p.stat().st_size, 1
                        p.unlink()
                    removed += n
                    freed += b
                except OSError:
                    pass
        cleared.append("asr")

    if "remux" in targets:
        from .config import REMUX_DIR as _RD
        if _RD.is_dir():
            n, b = _dir_size(_RD)
            try:
                shutil.rmtree(_RD, ignore_errors=True)
                removed += n
                freed += b
            except OSError:
                pass
        cleared.append("remux")

    if "chrome" in targets:
        from .config import DATA_DIR as _DD
        root = _DD / "chrome_profile"        # 只删纯缓存目录，登录态与 Cookie 保留
        if root.is_dir():
            for d in [p for p in root.rglob("*")
                      if p.is_dir() and p.name in _CHROME_CACHE_DIRS]:
                n, b = _dir_size(d)
                try:
                    shutil.rmtree(d, ignore_errors=True)
                    removed += n
                    freed += b
                except OSError:
                    pass
        cleared.append("chrome")

    if "logs" in targets:
        from .config import DATA_DIR as _DD
        for f in list(_DD.glob("*.log")):
            try:
                sz = f.stat().st_size
                f.unlink()
                removed += 1
                freed += sz
            except OSError:                  # 正在被写入的日志删不掉，跳过即可
                pass
        cleared.append("logs")

    if "backup" in targets:
        from .config import DATA_DIR as _DD
        baks = sorted(p for p in _DD.glob("*.db.bak*") if p.is_file())
        for f in baks[1:]:                   # 保留最新一份，其余删掉
            try:
                sz = f.stat().st_size
                f.unlink()
                removed += 1
                freed += sz
            except OSError:
                pass
        cleared.append("backup")

    if "db_vacuum" in targets:
        try:
            conn.commit()
            conn.execute("VACUUM")
            cleared.append("db_vacuum")
        except Exception:
            pass

    conn.commit()
    return {"cleared": cleared, "removed": removed, "freed": freed}


def integrity_issues(conn):
    """完整性概览：缺失文件、缺封面、未识别番号。

    条目是否「在库」= 有存活本地文件，或登记过在线来源；纯在线条目也应参与
    封面 / 番号完整性检查，虚拟文件记录不算本地文件。
    """
    alive = ("(EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id = m.id "
             "AND f.missing = 0 AND COALESCE(f.kind,'local') <> 'online') "
             "OR EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id))")
    missing = conn.execute(
        "SELECT COUNT(*) AS c FROM movie_files "
        "WHERE missing = 1 AND COALESCE(kind,'local') <> 'online'").fetchone()["c"]
    no_cover = conn.execute(
        "SELECT COUNT(*) AS c FROM movies m WHERE (m.cover IS NULL OR m.cover = '') "
        "AND " + alive).fetchone()["c"]
    unrecognized = conn.execute(
        "SELECT COUNT(*) AS c FROM movies m WHERE m.has_code = 0 AND " + alive
    ).fetchone()["c"]
    return {"missing_files": missing, "missing_cover": no_cover, "unrecognized": unrecognized}


def batch_update(conn, movie_ids, payload):
    """批量更新：收藏/评分/已看标记，以及标签并集替换。返回影响影片数。"""
    updated = 0
    tags = payload.get("tags")
    for mid in movie_ids:
        sets, args = [], []
        if "favorite" in payload:
            sets.append("favorite = ?"); args.append(int(payload["favorite"]))
        if "rating" in payload:
            sets.append("rating = ?"); args.append(int(payload["rating"]))
        if "watched" in payload:
            sets.append("watched = ?"); args.append(int(payload["watched"]))
        if "watchlist" in payload:
            sets.append("watchlist = ?"); args.append(int(payload["watchlist"]))
        if sets:
            args.append(mid)
            conn.execute("UPDATE movies SET " + ", ".join(sets) + " WHERE id = ?", args)
            updated += 1
        if tags is not None:
            # 批量追加人工标签：不删除其它来源的标签，也不覆盖用户已有的抑制状态
            for t in tags:
                if t:
                    set_tag_links(conn, mid, [t], origin="manual", locked=1,
                                  replace_origin=False)
            updated += 1
        genres = payload.get("genres")
        if genres is not None:
            cur = set(get_relations(conn, mid, "genre"))
            for g in genres:
                cur.add(g)
            set_relations(conn, mid, "genre", cur, replace=True)
            updated += 1
        actresses = payload.get("actresses")
        if actresses is not None:
            cur = set(get_relations(conn, mid, "actress"))
            for a in actresses:
                cur.add(a)
            set_relations(conn, mid, "actress", cur, replace=True)
            updated += 1
    conn.commit()
    return updated


def stats(conn: sqlite3.Connection) -> Dict[str, Any]:
    total = int(scalar(conn, "SELECT COUNT(*) FROM movies"))
    return {
        "movies": total,
        "files": int(scalar(conn, "SELECT COUNT(*) FROM movie_files "
                                     "WHERE COALESCE(kind,'local') <> 'online'")),
        "size": int(scalar(conn, "SELECT COALESCE(SUM(size),0) FROM movies")),
        "runtime": int(scalar(conn, "SELECT COALESCE(SUM(runtime),0) FROM movies")),
        "actresses": int(scalar(conn, "SELECT COUNT(*) FROM actresses")),
        "genres": int(scalar(conn, "SELECT COUNT(*) FROM genres")),
        "studios": int(scalar(conn, "SELECT COUNT(*) FROM studios")),
        "series": int(scalar(conn, "SELECT COUNT(*) FROM series")),
        "with_cover": int(scalar(conn, "SELECT COUNT(*) FROM movies WHERE cover <> ''")),
        "scraped": int(scalar(conn, "SELECT COUNT(*) FROM movies WHERE scraped_at <> ''")),
        "no_code": int(scalar(conn, "SELECT COUNT(*) FROM movies WHERE has_code = 0")),
        "subtitle": int(scalar(conn, "SELECT COUNT(*) FROM movies WHERE subtitle = 1")),
        "uncensored": int(scalar(conn, "SELECT COUNT(*) FROM movies WHERE uncensored = 1")),
        "favorite": int(scalar(conn, "SELECT COUNT(*) FROM movies WHERE favorite = 1")),
        "watched": int(scalar(conn, "SELECT COUNT(*) FROM movies WHERE watched = 1")),
        "watchlist": int(scalar(conn, "SELECT COUNT(*) FROM movies WHERE watchlist = 1")),
        # 在线收藏口径（与「本地资产」分开统计，避免容量/文件数被混算）
        "sources": {
            "online_movies": int(scalar(
                conn, "SELECT COUNT(DISTINCT movie_id) FROM movie_sources")),
            "hybrid": int(scalar(
                conn, f"SELECT COUNT(*) FROM movies m WHERE {_LOCAL_ALIVE} AND {_SRC_ANY}")),
            "online_only": int(scalar(
                conn, f"SELECT COUNT(*) FROM movies m WHERE NOT {_LOCAL_ALIVE} AND {_SRC_ANY}")),
            "page_only": int(scalar(
                conn, f"SELECT COUNT(*) FROM movies m WHERE NOT {_LOCAL_ALIVE} "
                      f"AND {_SRC_ANY} AND NOT {_SRC_OK}")),
            "playable_online": int(scalar(
                conn, "SELECT COUNT(DISTINCT movie_id) FROM movie_sources "
                      "WHERE available = 1 AND play_url <> '' "
                      "AND status NOT IN ('invalid','unsupported')")),
            "invalid_sources": int(scalar(
                conn, "SELECT COUNT(*) FROM movie_sources WHERE status = 'invalid'")),
            "sites": int(scalar(
                conn, "SELECT COUNT(DISTINCT site) FROM movie_sources WHERE site <> ''")),
            "last_checked": str(scalar(
                conn, "SELECT COALESCE(MAX(last_checked),'') FROM movie_sources") or ""),
        },
        "top_actresses": query_all(
            conn,
            "SELECT a.name, COUNT(*) AS count FROM movie_actress ma "
            "JOIN actresses a ON a.id = ma.actress_id GROUP BY a.id ORDER BY count DESC LIMIT 12"),
        "top_studios": query_all(
            conn,
            "SELECT st.name, COUNT(*) AS count FROM movies m JOIN studios st ON st.id = m.studio_id "
            "GROUP BY st.id ORDER BY count DESC LIMIT 12"),
        "top_genres": query_all(
            conn,
            "SELECT g.name, COUNT(*) AS count FROM movie_genre mg "
            "JOIN genres g ON g.id = mg.genre_id GROUP BY g.id ORDER BY count DESC LIMIT 16"),
        "top_series": query_all(
            conn,
            "SELECT se.name, COUNT(*) AS count FROM movies m "
            "JOIN series se ON se.id = m.series_id GROUP BY se.id ORDER BY count DESC LIMIT 12"),
        "by_year": query_all(
            conn,
            "SELECT year, COUNT(*) AS count FROM movies WHERE year IS NOT NULL "
            "GROUP BY year ORDER BY year"),
        "recent": query_all(
            conn,
            f"{_LIST_SELECT} ORDER BY m.created_at DESC, m.id DESC LIMIT 12"),
    }


# ----------------------------------------------------------------- 关注女优
def toggle_follow(conn: sqlite3.Connection, actress_id: int) -> int:
    cur = conn.execute("SELECT followed FROM actresses WHERE id=?", (actress_id,)).fetchone()
    if not cur:
        return 0
    nv = 0 if cur[0] else 1
    conn.execute("UPDATE actresses SET followed=? WHERE id=?", (nv, actress_id))
    return nv


# ----------------------------------------------------------------- 智能片单下拉用高频词
def taxonomy(conn: sqlite3.Connection) -> Dict[str, Any]:
    """返回用于智能片单筛选下拉的高频类型/女优/系列，避免用户手敲。"""
    return {
        "genres": [
            {"name": r["name"], "count": int(r["count"])}
            for r in query_all(
                conn,
                "SELECT g.name, COUNT(*) AS count FROM movie_genre mg "
                "JOIN genres g ON g.id = mg.genre_id GROUP BY g.id ORDER BY count DESC LIMIT 60")
        ],
        "actresses": [
            {"name": r["name"], "count": int(r["count"])}
            for r in query_all(
                conn,
                "SELECT a.name, COUNT(*) AS count FROM movie_actress ma "
                "JOIN actresses a ON a.id = ma.actress_id GROUP BY a.id ORDER BY count DESC LIMIT 60")
        ],
        "series": [
            {"name": r["name"], "count": int(r["count"])}
            for r in query_all(
                conn,
                "SELECT se.name, COUNT(*) AS count FROM movies m "
                "JOIN series se ON se.id = m.series_id GROUP BY se.id ORDER BY count DESC LIMIT 60")
        ],
    }


# ----------------------------------------------------------------- 排行榜
def rankings(conn: sqlite3.Connection, kind: str = "watched", limit: int = 30) -> List[Dict[str, Any]]:
    kind = str(kind or "watched")
    if kind == "watched":
        sel = _LIST_SELECT.replace(
            "FROM movies m",
            ", (SELECT COALESCE(SUM(watched_sec),0) FROM watch_sessions ws WHERE ws.movie_id=m.id) AS watched_sec "
            "FROM movies m",
            1,
        )
        rows = query_all(conn, f"{sel} ORDER BY watched_sec DESC, m.rating DESC LIMIT ?", (limit,))
    elif kind == "rating":
        rows = query_all(conn, f"{_LIST_SELECT} WHERE m.rating>0 ORDER BY m.rating DESC, m.play_count DESC LIMIT ?", (limit,))
    elif kind == "favorite":
        rows = query_all(conn, f"{_LIST_SELECT} WHERE m.favorite=1 ORDER BY m.rating DESC, m.play_count DESC LIMIT ?", (limit,))
    else:  # play
        rows = query_all(conn, f"{_LIST_SELECT} ORDER BY m.play_count DESC, m.rating DESC LIMIT ?", (limit,))
    return [_row_to_card(r) for r in rows]


def watch_history(conn: sqlite3.Connection, page: int = 1, size: int = 50,
                  from_: str = None, to_: str = None,
                  method: str = None, q: str = None) -> Dict[str, Any]:
    """按时间倒序返回每次观看的明细（一条观看记录一行），支持筛选与汇总。

    from_/to_: 起始/结束时间（YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS）
    method:    播放方式过滤（builtin/external/system）
    q:         番号或标题关键字
    """
    page = max(1, int(page or 1))
    size = min(200, max(1, int(size or 50)))
    offset = (page - 1) * size

    where = []
    args: list = []
    if from_:
        where.append("s.started_at >= ?")
        args.append(from_)
    if to_:
        # 兼容只给日期的情况：补齐到当天末尾
        to_val = to_
        if len(to_val) == 10:
            to_val += " 23:59:59"
        where.append("s.started_at <= ?")
        args.append(to_val)
    if method:
        where.append("s.method = ?")
        args.append(method)
    if q:
        code_like = f"%{_smart_code(q)}%"
        like = f"%{q}%"
        where.append("(m.code_norm LIKE ? OR m.title LIKE ?)")
        args.extend([code_like, like])

    # 排除「点了外部播放按钮但从未真正播放」的占位会话：无时长、未结束、
    # 上游也没写进度的行不进明细，避免 0 秒垃圾占据观看记录
    where.append("(COALESCE(s.watched_sec,0) > 0 OR COALESCE(s.finished,0) = 1 "
                 "OR s.ended_at IS NOT NULL)")
    wsql = (" WHERE " + " AND ".join(where)) if where else ""

    total = int(scalar(conn, f"SELECT COUNT(*) FROM watch_sessions s JOIN movies m ON m.id=s.movie_id{wsql}", args) or 0)
    rows = query_all(conn, f"""
        SELECT s.id, s.movie_id, s.started_at, s.ended_at, s.watched_sec,
               s.finished, s.method, s.start_pos, s.end_pos,
               m.code, m.title, m.cover, m.year, st.name AS studio,
               (SELECT f.filename FROM movie_files f
                  WHERE f.movie_id = m.id AND COALESCE(f.kind,'local') <> 'online'
                  ORDER BY f.part ASC, f.id ASC LIMIT 1) AS file_name,
               (SELECT ms.site FROM movie_sources ms WHERE ms.movie_id = m.id
                  ORDER BY ms.is_primary DESC, ms.priority DESC, ms.id ASC LIMIT 1) AS site,
               (SELECT COUNT(*) FROM movie_files f
                  WHERE f.movie_id = m.id AND COALESCE(f.missing,0)=0
                    AND COALESCE(f.kind,'local') <> 'online') AS local_playable_cnt,
               EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id = m.id
                        AND ms.available = 1 AND ms.play_url <> ''
                        AND ms.status NOT IN ('invalid','unsupported')) AS online_playable
        FROM watch_sessions s
        JOIN movies m ON m.id = s.movie_id
        LEFT JOIN studios st ON st.id = m.studio_id
        {wsql}
        ORDER BY s.started_at DESC, s.id DESC LIMIT ? OFFSET ?""", args + [size, offset])

    # 汇总（基于筛选后的全集，而非当前页）
    summ = query_one(conn, f"""
        SELECT COALESCE(SUM(s.watched_sec),0) AS total_sec,
               COUNT(DISTINCT s.movie_id) AS movies,
               COUNT(DISTINCT DATE(s.started_at)) AS days
        FROM watch_sessions s
        JOIN movies m ON m.id = s.movie_id
        {wsql}""", args) or {}

    items = [{
        "id": r["id"],
        "movie_id": r["movie_id"],
        "code": r["code"],
        "title": r["title"],
        "cover": r["cover"],
        "studio": r["studio"],
        "year": r["year"],
        "file_name": r["file_name"] or r["site"] or "",
        "site": r["site"] or "",
        "playable": int(r["local_playable_cnt"] or 0) > 0 or bool(r["online_playable"]),
        "started_at": r["started_at"],
        "ended_at": r["ended_at"],
        "watched_sec": float(r["watched_sec"] or 0),
        "finished": int(r["finished"] or 0),
        "method": r["method"] or "external",
        "start_pos": float(r["start_pos"] or 0),
        "end_pos": float(r["end_pos"] or 0),
    } for r in rows]
    return {
        "total": total,
        "page": page,
        "page_size": size,
        "pages": max(1, (total + size - 1) // size),
        "summary": {
            "total_sec": float(summ.get("total_sec") or 0),
            "movies": int(summ.get("movies") or 0),
            "days": int(summ.get("days") or 0),
            "sessions": total,
        },
        "items": items,
    }


# ----------------------------------------------------------------- 文件体检（明细）
def missing_overview(conn: sqlite3.Connection) -> Dict[str, Any]:
    """缺失文件明细（按影片聚合），供维护页逐部处置。

    同时给出存储位置状态：**位于离线位置下的缺失文件不该被清理**（只是盘没插），
    前端据此把这些行标成「离线等待」并禁用清理按钮。
    """
    from . import roots as roots_mod
    from .config import load_config, roots_to_scan

    cfg = load_config()
    states = roots_mod.probe_roots(roots_to_scan(cfg))
    down = roots_mod.down_prefixes(states)
    try:
        grace = max(0, int(cfg.get("library", {}).get("missing_grace_days", 30) or 0))
    except Exception:
        grace = 30

    rows = query_all(conn, """
        SELECT m.id AS movie_id, m.code, m.title, m.cover, m.favorite, m.rating,
               m.play_count, m.watched,
               COUNT(f.id) AS missing_files,
               MIN(NULLIF(COALESCE(f.missing_since,''),'')) AS since,
               (SELECT COUNT(*) FROM movie_files x WHERE x.movie_id = m.id
                  AND COALESCE(x.kind,'local') <> 'online') AS total_files,
               (SELECT COUNT(*) FROM movie_files x WHERE x.movie_id = m.id
                  AND COALESCE(x.missing,0) = 0
                  AND COALESCE(x.kind,'local') <> 'online') AS alive_files,
               (SELECT COUNT(*) FROM movie_sources x WHERE x.movie_id = m.id) AS online_sources,
               EXISTS(SELECT 1 FROM movie_sources x WHERE x.movie_id = m.id
                        AND x.available = 1 AND x.play_url <> ''
                        AND x.status NOT IN ('invalid','unsupported')) AS online_playable,
               (SELECT COALESCE(SUM(watched_sec),0) FROM watch_sessions w
                  WHERE w.movie_id = m.id) AS watched_sec,
               (SELECT COALESCE(position,0) FROM watch_progress p
                  WHERE p.movie_id = m.id) AS progress
        FROM movies m JOIN movie_files f ON f.movie_id = m.id
        WHERE COALESCE(f.missing,0) = 1 AND COALESCE(f.kind,'local') <> 'online'
          AND COALESCE(m.archived_at,'') = ''
        GROUP BY m.id
        ORDER BY m.play_count DESC, since ASC
    """)
    paths: Dict[int, List[str]] = {}
    for r in query_all(conn, "SELECT movie_id, path FROM movie_files "
                             "WHERE COALESCE(missing,0) = 1 AND COALESCE(kind,'local') <> 'online'"):
        paths.setdefault(int(r["movie_id"]), []).append(str(r["path"] or ""))

    items: List[Dict[str, Any]] = []
    offline_cnt = expired_cnt = 0
    for r in rows:
        mid = int(r["movie_id"])
        ps = paths.get(mid) or []
        # 这部片所有缺失文件都落在离线位置 → 只是盘没插，绝不能清
        offline = bool(down) and bool(ps) and all(roots_mod.under_any(p, down) for p in ps)
        days = int(round(_days_since(r["since"] or ""))) if r["since"] else 0
        expired = (not offline) and (grace <= 0 or days >= grace)
        offline_cnt += 1 if offline else 0
        expired_cnt += 1 if expired else 0
        items.append({
            "movie_id": mid,
            "code": r["code"] or "",
            "title": r["title"] or "",
            "cover": r["cover"] or "",
            "favorite": int(r["favorite"] or 0),
            "rating": float(r["rating"] or 0),
            "play_count": int(r["play_count"] or 0),
            "watched_sec": float(r["watched_sec"] or 0),
            "progress": float(r["progress"] or 0),
            "missing_files": int(r["missing_files"] or 0),
            "total_files": int(r["total_files"] or 0),
            "alive_files": int(r["alive_files"] or 0),
            "online_sources": int(r["online_sources"] or 0),
            "online_playable": bool(int(r["online_playable"] or 0)),
            "since": r["since"] or "",
            "days": days,
            "offline": offline,
            "expired": expired,
            "has_history": bool(int(r["play_count"] or 0) or float(r["watched_sec"] or 0)),
        })
    return {
        "grace_days": grace,
        "roots": roots_mod.states_as_list(states),
        "roots_down": [s.to_dict() for s in states.values() if not s.usable],
        "counts": {"total": len(items), "offline": offline_cnt, "expired": expired_cnt},
        "items": items,
    }


def archive_stats(conn: sqlite3.Connection, limit: int = 12) -> Dict[str, Any]:
    """已离库影片的汇总（读 history_archive 快照）：统计页用它展示
    「曾经看过、但文件已不在库里」的那部分，删除影片后数据依然成立。"""
    row = query_one(
        conn,
        "SELECT COUNT(*) AS n, COALESCE(SUM(watched_sec),0) AS secs, "
        "COALESCE(SUM(play_count),0) AS plays FROM history_archive") or {}
    items = query_all(
        conn,
        "SELECT code, title, cover, watched_sec, play_count, rating, favorite, "
        "archived_at, reason FROM history_archive ORDER BY archived_at DESC, id DESC LIMIT ?",
        (max(1, min(50, int(limit or 12))),))
    return {
        "movies": int(row.get("n") or 0),
        "watched_sec": float(row.get("secs") or 0),
        "plays": int(row.get("plays") or 0),
        "items": items,
    }


def provider_health(conn: sqlite3.Connection, days: int = 30) -> List[Dict[str, Any]]:
    """按数据源聚合最近 N 天的真实刮削结果。

    失败面板逐条看日志很费劲，这里回答的是「哪个源长期不行」：成功率、最后一次
    成功时间、最后一次失败原因。数据来自真实刮削（scrape_logs），不需要额外发请求；
    这也意味着一个源若长期没被调用，这里会显示 0 次，而不是伪造一个「正常」。
    """
    days = max(1, min(365, int(days or 30)))
    since = "-%d days" % days
    # 先取「历史上有过调用的全部源」，再逐源算窗口内统计 + 全表最近状态。
    # 不能只按窗口分组：偶发使用的源（素人、FC2）可能 30 天里一次都没跑，
    # 那样会整条消失，用户看不到「上次成功是几个月前」这个关键信息。
    names = [str(r["provider"]) for r in query_all(
        conn, "SELECT DISTINCT provider FROM scrape_logs "
              "WHERE COALESCE(provider,'') <> '' ORDER BY provider")]
    out: List[Dict[str, Any]] = []
    for name in names:
        w = query_one(
            conn,
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok, "
            "SUM(CASE WHEN status='miss' THEN 1 ELSE 0 END) AS miss, "
            "SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS err, "
            "CAST(AVG(elapsed_ms) AS INTEGER) AS avg_ms "
            "FROM scrape_logs WHERE provider = ? AND started_at >= datetime('now', ?)",
            (name, since),
        ) or {}
        last = query_one(
            conn,
            "SELECT status, reason, started_at FROM scrape_logs "
            "WHERE provider = ? ORDER BY id DESC LIMIT 1", (name,)) or {}
        last_ok = query_one(
            conn,
            "SELECT started_at FROM scrape_logs WHERE provider = ? AND status = 'ok' "
            "ORDER BY id DESC LIMIT 1", (name,)) or {}
        total = int(w.get("total") or 0)
        ok = int(w.get("ok") or 0)
        out.append({
            "name": name,
            "total": total,
            "ok": ok,
            "miss": int(w.get("miss") or 0),
            "error": int(w.get("err") or 0),
            "rate": round(ok * 100.0 / total) if total else 0,
            "last_ok_at": str(last_ok.get("started_at") or ""),
            "last_at": str(last.get("started_at") or ""),
            "last_status": str(last.get("status") or ""),
            "last_reason": str(last.get("reason") or ""),
            "avg_ms": int(w.get("avg_ms") or 0),
        })
    out.sort(key=lambda x: (-x["total"], x["name"]))
    return out


# ----------------------------------------------------------------- 孤儿数据

def dangling_stats(conn: sqlite3.Connection) -> Dict[str, int]:
    """数据库里指向「已不存在影片」的悬空行。

    这几张表当初没建外键（ai_qa / ai_jobs / scrape_skip），
    `collections.cover_movie_id` 也是裸 id，删片后会留下永远指向空气的记录。
    """
    def n(sql: str) -> int:
        return int(scalar(conn, sql) or 0)

    return {
        "ai_qa": n("SELECT COUNT(*) FROM ai_qa WHERE movie_id NOT IN (SELECT id FROM movies)"),
        "ai_jobs": n("SELECT COUNT(*) FROM ai_jobs WHERE movie_id NOT IN (SELECT id FROM movies)"),
        "scrape_skip": n("SELECT COUNT(*) FROM scrape_skip "
                         "WHERE movie_id NOT IN (SELECT id FROM movies)"),
        "collection_cover": n(
            "SELECT COUNT(*) FROM collections WHERE COALESCE(cover_movie_id,0) <> 0 "
            "AND cover_movie_id NOT IN (SELECT id FROM movies)"),
    }


def clean_dangling(conn: sqlite3.Connection) -> Dict[str, int]:
    """清理悬空行。只删「指向已删影片」的那些，不动任何有效数据。"""
    out = {
        "ai_qa": conn.execute(
            "DELETE FROM ai_qa WHERE movie_id NOT IN (SELECT id FROM movies)").rowcount,
        "ai_jobs": conn.execute(
            "DELETE FROM ai_jobs WHERE movie_id NOT IN (SELECT id FROM movies)").rowcount,
        "scrape_skip": conn.execute(
            "DELETE FROM scrape_skip WHERE movie_id NOT IN (SELECT id FROM movies)").rowcount,
        "collection_cover": conn.execute(
            "UPDATE collections SET cover_movie_id = NULL "
            "WHERE COALESCE(cover_movie_id,0) <> 0 "
            "AND cover_movie_id NOT IN (SELECT id FROM movies)").rowcount,
    }
    return {k: int(v or 0) for k, v in out.items()}


def _orphan_files(dir_path: Path, valid_stems: set, samples: int = 8) -> Dict[str, Any]:
    """目录下「主文件名不在库里」的文件（海报 / 海报元信息跟着主封面一起算）。

    只统计不删：covers 目录里可能有人手动放图，交给用户显式点按钮。
    """
    n = 0
    total = 0
    found: List[str] = []
    try:
        entries = list(dir_path.iterdir())
    except OSError:
        entries = []
    for f in entries:
        try:
            if not f.is_file():
                continue
            name = f.name
            if name.startswith(("_extract_", "_cand_", "_dbg_", ".")):
                continue
            stem = name
            for suffix in ("_poster.json", "_poster.jpg"):
                if stem.endswith(suffix):
                    stem = stem[: -len(suffix)]
                    break
            else:
                stem = Path(stem).stem
            if stem in valid_stems:
                continue
            n += 1
            total += f.stat().st_size
            if len(found) < samples:
                found.append(name)
        except OSError:
            continue
    return {"files": n, "bytes": total, "samples": found}


def _orphan_dir_stat(conn: sqlite3.Connection, base: Path) -> Dict[str, Any]:
    """base 下以影片 id 命名的孤儿项统计（目录或文件都算）。"""
    names = _orphan_ids(conn, base)
    n = b = 0
    for name in names:
        p = base / name
        nn, bb = _dir_size(p) if p.is_dir() else (1, p.stat().st_size if p.exists() else 0)
        n += nn
        b += bb
    return {"files": n, "bytes": b, "items": names[:8]}


def orphan_media_stats(conn: sqlite3.Connection) -> Dict[str, Any]:
    """孤儿数据体检：磁盘上没有归属的软件数据 + 数据库里指向已删影片的悬空行。

    正常删除路径（delete_movie / purge_movies / 扫描清理）现在会把媒体文件一起
    带走，正常情况下这里应该接近 0；非 0 说明有历史遗留、手动改库、程序异常退出
    或外部工具删了库文件 —— 这时才需要它兜底。
    """
    from .config import COVER_DIR, DATA_DIR, REMUX_DIR, fanart_dir

    cover_stems = {Path(str(r["cover"])).stem for r in query_all(
        conn, "SELECT DISTINCT cover FROM movies WHERE COALESCE(cover,'') <> ''")}
    fanart_stems = {Path(str(r["fanart"])).stem for r in query_all(
        conn, "SELECT DISTINCT fanart FROM movies WHERE COALESCE(fanart,'') <> ''")}
    out: Dict[str, Any] = {
        "covers": _orphan_files(COVER_DIR, cover_stems),
        "fanarts": _orphan_files(fanart_dir(), fanart_stems),
        "previews": _orphan_dir_stat(conn, COVER_DIR / "preview"),
        "subs": _orphan_dir_stat(conn, DATA_DIR / "subs"),
        "adcheck": _orphan_dir_stat(conn, DATA_DIR / "adcheck"),
        "remux": _orphan_dir_stat(conn, REMUX_DIR),
        "dangling": dangling_stats(conn),
    }
    media = [v for k, v in out.items() if k != "dangling"]
    out["total"] = {"files": sum(v.get("files", 0) for v in media),
                    "bytes": sum(v.get("bytes", 0) for v in media)}
    return out


def clean_orphan_media(conn: sqlite3.Connection, targets: Sequence[str]) -> Dict[str, Any]:
    """删除无归属的软件数据。targets 取：
    'covers' / 'fanarts'（按文件名引用）或
    'previews' / 'subs' / 'adcheck' / 'remux'（按影片 id 命名）。

    先按库内引用集合重新判定一遍（而不是用前端传来的清单），避免界面数据过期误删。
    """
    from .config import COVER_DIR, DATA_DIR, REMUX_DIR, fanart_dir

    by_id = {
        "previews": COVER_DIR / "preview",
        "subs": DATA_DIR / "subs",
        "adcheck": DATA_DIR / "adcheck",
        "remux": REMUX_DIR,
    }
    done: Dict[str, int] = {}
    freed = 0
    for target in targets or []:
        if target in by_id:
            base = by_id[target]
            removed = 0
            for name in _orphan_ids(conn, base):
                p = base / name
                try:
                    if p.is_dir():
                        n, b = _dir_size(p)
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        b, n = p.stat().st_size, 1
                        p.unlink()
                    removed += n
                    freed += b
                except OSError:
                    continue
            done[target] = removed
            continue
        if target == "covers":
            dir_path, sql = COVER_DIR, "SELECT DISTINCT cover FROM movies WHERE COALESCE(cover,'') <> ''"
        elif target == "fanarts":
            dir_path, sql = fanart_dir(), "SELECT DISTINCT fanart FROM movies WHERE COALESCE(fanart,'') <> ''"
        else:
            continue
        stems = {Path(str(r[0])).stem for r in conn.execute(sql).fetchall()}
        removed = 0
        try:
            entries = list(dir_path.iterdir())
        except OSError:
            entries = []
        for f in entries:
            try:
                if not f.is_file():
                    continue
                name = f.name
                if name.startswith(("_extract_", "_cand_", "_dbg_", ".")):
                    continue
                stem = name
                for suffix in ("_poster.json", "_poster.jpg"):
                    if stem.endswith(suffix):
                        stem = stem[: -len(suffix)]
                        break
                else:
                    stem = Path(stem).stem
                if stem in stems:
                    continue
                sz = f.stat().st_size
                f.unlink()
                removed += 1
                freed += sz
            except OSError:
                continue
        done[target] = removed
    done["bytes"] = freed
    return done


def list_archived(conn: sqlite3.Connection, page: int = 1, size: int = 60) -> Dict[str, Any]:
    """已归档影片列表（保留记录与历史，只是不在正常视图里）。"""
    page = max(1, int(page or 1))
    size = min(200, max(1, int(size or 60)))
    total = int(scalar(
        conn, "SELECT COUNT(*) FROM movies WHERE COALESCE(archived_at,'') <> ''") or 0)
    rows = query_all(
        conn,
        f"{_LIST_SELECT} WHERE COALESCE(m.archived_at,'') <> '' "
        "ORDER BY m.archived_at DESC LIMIT ? OFFSET ?",
        (size, (page - 1) * size),
    )
    return {"total": total, "page": page, "page_size": size,
            "items": [_row_to_card(r) for r in rows]}


def health_check(conn: sqlite3.Connection) -> Dict[str, Any]:
    missing = query_all(
        conn,
        "SELECT f.movie_id, m.code, m.title, f.path, f.part "
        "FROM movie_files f LEFT JOIN movies m ON m.id=f.movie_id "
        "WHERE f.missing=1 AND COALESCE(f.kind,'local') <> 'online' "
        "AND COALESCE(m.archived_at,'') = ''")
    # 「是否在库」= 有存活本地文件，或登记过在线来源；纯在线条目也要查封面与番号
    alive = "(EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id=m.id AND f.missing=0 " \
            "AND COALESCE(f.kind,'local') <> 'online') " \
            "OR EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id=m.id))"
    no_cover = query_all(
        conn,
        "SELECT m.id, m.code, m.title FROM movies m "
        "WHERE (m.cover IS NULL OR m.cover='') AND " + alive)
    unrecognized = query_all(
        conn,
        "SELECT m.id, m.code, m.title, m.folder FROM movies m "
        "WHERE m.has_code=0 AND " + alive)
    # 跨影片的"内容完全相同"文件（体检里叫重复影片）。
    # 判定依据是内容指纹 quick_hash 相同，而不是 size 相等——不同文件体积恰好相同
    # 是常态（尤其同一下载站拆出的等大分卷，如 FC2 的 xxx_1 / xxx_2），
    # 仅凭 size 会把它们误报成重复。quick_hash = size + 首尾采样哈希，几乎不会碰撞。
    #
    # 只比 f1.movie_id < f2.movie_id 的跨影片配对：同一影片里的多个文件是
    # 分卷/多版本，即使碰巧同体积也不算"跨片重复"。从未算过指纹的（quick_hash=0）
    # 不判定，避免误报，交由去重面板的精确扫描兜底。
    dup_rows = query_all(
        conn,
        "SELECT movie_id, size, quick_hash, path "
        "FROM movie_files WHERE missing=0 AND quick_hash>0")
    by_hash: Dict[tuple, List[tuple]] = {}
    for r in dup_rows:
        by_hash.setdefault((r["quick_hash"], r["size"]), []).append(
            (r["movie_id"], r["path"]))
    duplicates = []
    for (qh, sz), items in by_hash.items():
        if len(items) < 2:
            continue
        seen_movies = set()
        uniq = []
        for mid, p in items:
            if mid in seen_movies:
                continue  # 同一影片内部（分卷/多版本）不去重
            seen_movies.add(mid)
            uniq.append((mid, p))
        # 取两两里最代表性的几对：按 movie_id 升序取首对，足够提醒用户
        if len(uniq) >= 2:
            a, b = uniq[0], uniq[1]
            duplicates.append({
                "a": a[0], "b": b[0], "size": sz,
                "p1": a[1], "p2": b[1],
            })
        if len(duplicates) >= 200:
            break
    # 分片不完整：有 part=1 但同片无 part=2 的多文件影片
    split_incomplete = query_all(
        conn,
        "SELECT m.id, m.code, m.title, COUNT(*) AS parts FROM movies m "
        "JOIN movie_files f ON f.movie_id=m.id AND f.missing=0 "
        "AND COALESCE(f.kind,'local') <> 'online' "
        "WHERE m.file_count>1 GROUP BY m.id HAVING MAX(f.part) < m.file_count")
    # 占位图封面：文件存在但内容哈希命中已知占位图（如 DMM jppl.jpg）
    placeholder = query_all(
        conn,
        "SELECT m.id, m.code, m.title, m.cover FROM movies m "
        "WHERE m.cover <> '' AND " + alive)
    placeholder = [dict(r) for r in placeholder if cover_is_placeholder(r["cover"])]
    return {
        "missing_files": [dict(r) for r in missing],
        "missing_cover": [dict(r) for r in no_cover],
        "placeholder_cover": placeholder,
        "unrecognized": [dict(r) for r in unrecognized],
        "duplicates": [dict(r) for r in duplicates],
        "split_incomplete": [dict(r) for r in split_incomplete],
        "counts": {
            "missing_files": len(missing),
            "missing_cover": len(no_cover),
            "placeholder_cover": len(placeholder),
            "unrecognized": len(unrecognized),
            "duplicates": len(duplicates),
            "split_incomplete": len(split_incomplete),
        },
    }


# ----------------------------------------------------------------- 存量番号重解析
_PLACEHOLDER_HASHES = {
    # DMM 无封面占位图 jppl.jpg 等已知无效封面
    "8c6455760bf9c0c487142280fcef1877",
}


def cover_is_placeholder(cover_file: str) -> bool:
    """判断封面文件是否为已知占位图（内容哈希命中）。"""
    if not cover_file:
        return False
    from .config import COVER_DIR
    import hashlib
    p = COVER_DIR / cover_file
    if not p.exists():
        return False
    try:
        h = hashlib.md5(p.read_bytes()).hexdigest()
    except Exception:
        return False
    return h in _PLACEHOLDER_HASHES


def reparse_all_codes(conn: sqlite3.Connection, only_missing: bool = True) -> Dict[str, Any]:
    """存量番号重解析：用最新 parser 重新识别影片番号。

    only_missing=True 只处理 has_code=0 的影片；False 则全部重解析（谨慎）。
    返回重解析结果统计。
    """
    from . import parser as _parser
    if only_missing:
        rows = query_all(conn, "SELECT id, title, folder, key FROM movies WHERE has_code = 0")
    else:
        rows = query_all(conn, "SELECT id, title, folder, key FROM movies")
    fixed, failed, unchanged = 0, 0, 0
    for r in rows:
        # 优先用文件夹名，其次标题，最后 key
        candidates = [r["folder"], r["title"], r["key"]]
        new_code = ""
        for cand in candidates:
            parsed = _parser.extract_code(str(cand or ""))
            code = parsed[0] if parsed else ""
            if code:
                # extract_code 返回 (番号, 原始匹配串, 规则名)，这里要的是规则名
                new_code, used_rule = code, parsed[2] if len(parsed) > 2 else "reparse"
                break
        if new_code:
            conn.execute(
                "UPDATE movies SET code = ?, has_code = 1, code_rule = ? WHERE id = ?",
                (new_code, used_rule, r["id"]),
            )
            fixed += 1
        else:
            failed += 1
    conn.commit()
    return {"total": len(rows), "fixed": fixed, "failed": failed, "unchanged": unchanged}


# ----------------------------------------------------------------- 统计可视化增强
def stats_enhanced(conn: sqlite3.Connection) -> Dict[str, Any]:
    tag_cloud = query_all(
        conn,
        "SELECT t.name, COUNT(*) AS count FROM movie_tag mt JOIN tags t ON t.id=mt.tag_id "
        "WHERE COALESCE(mt.suppressed, 0) = 0 AND COALESCE(t.hidden, 0) = 0 "
        "GROUP BY t.id ORDER BY count DESC LIMIT 80")
    runtime_by_year = query_all(
        conn,
        "SELECT COALESCE(year,0) AS year, COUNT(*) AS count, "
        "SUM(COALESCE(runtime,0)) AS minutes FROM movies WHERE runtime>0 GROUP BY year ORDER BY year")
    watch_calendar = query_all(
        conn,
        "SELECT substr(started_at,1,10) AS day, COUNT(*) AS sessions, "
        "SUM(watched_sec) AS sec FROM watch_sessions GROUP BY day ORDER BY day")
    return {
        "tag_cloud": [dict(r) for r in tag_cloud],
        "runtime_by_year": [dict(r) for r in runtime_by_year],
        "watch_calendar": [dict(r) for r in watch_calendar],
    }


def taste_profile(conn: sqlite3.Connection, year: int = 0) -> Dict[str, Any]:
    """观影口味画像：8 个维度（0~100），全部基于真实观看行为（watch_sessions）。

    year=0 表示全部时间；否则只统计该年份开始观看的场次。
    每个维度返回 {key, value(0-100), raw(0-1), top(top 项名称, 可选)}，
    文案由前端 i18n 按 key 渲染，后端不返回中文。
    """
    yc = "substr(s.started_at,1,4)=?" if year else "1=1"
    ya = [str(year)] if year else []

    tot = query_one(
        conn,
        "SELECT COUNT(*) AS sessions, COALESCE(SUM(s.watched_sec),0) AS total_sec, "
        f"COUNT(DISTINCT s.movie_id) AS movies FROM watch_sessions s WHERE {yc}",
        tuple(ya),
    ) or {}
    sessions = int(tot.get("sessions") or 0)
    total_sec = float(tot.get("total_sec") or 0)
    movies = int(tot.get("movies") or 0)
    if sessions <= 0 or total_sec <= 0:
        return {"year": year, "dims": [],
                "totals": {"sessions": 0, "total_sec": 0, "movies": 0}}

    def pct(numer: float) -> float:
        """按时长占比换算成 0~100，用于雷达图数值。"""
        return round(max(0.0, min(100.0, (numer / total_sec) * 100.0)), 1)

    def sum_sec(sql: str, extra: tuple = ()) -> float:
        """求和观看秒数；约定年份条件 yc 放在 WHERE 末尾，因此 ya 参数放最后。"""
        row = query_one(conn, sql, tuple(extra) + tuple(ya)) or {}
        return float(row.get("ws") or 0)

    # 1 类型专注：观看时长 top3 类型占比
    g_rows = query_all(
        conn,
        "SELECT g.name AS name, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movie_genre mg ON mg.movie_id=s.movie_id JOIN genres g ON g.id=mg.genre_id "
        f"WHERE {yc} GROUP BY g.id ORDER BY ws DESC LIMIT 3",
        tuple(ya),
    )
    genre_focus = pct(sum(float(r["ws"] or 0) for r in g_rows))

    # 2 女优专一：观看时长 top3 女优占比
    a_rows = query_all(
        conn,
        "SELECT a.name AS name, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movie_actress ma ON ma.movie_id=s.movie_id JOIN actresses a ON a.id=ma.actress_id "
        f"WHERE {yc} GROUP BY a.id ORDER BY ws DESC LIMIT 3",
        tuple(ya),
    )
    actress_loyalty = pct(sum(float(r["ws"] or 0) for r in a_rows))

    # 3 长片偏好：单片时长 > 120 分钟的观看占比
    long_sec = sum_sec(
        "SELECT COALESCE(SUM(s.watched_sec),0) AS ws FROM watch_sessions s "
        f"JOIN movies m ON m.id=s.movie_id WHERE COALESCE(m.runtime,0)>120 AND {yc}")

    # 4 追新：发行年份 >= 今年-2 的观看占比
    import datetime as _dt
    cut = _dt.date.today().year - 2
    fresh_sec = sum_sec(
        "SELECT COALESCE(SUM(s.watched_sec),0) AS ws FROM watch_sessions s "
        f"JOIN movies m ON m.id=s.movie_id WHERE COALESCE(m.year,0)>=? AND {yc}", (cut,))

    # 5 无码倾向：无码影片的观看占比
    unc_sec = sum_sec(
        "SELECT COALESCE(SUM(s.watched_sec),0) AS ws FROM watch_sessions s "
        f"JOIN movies m ON m.id=s.movie_id WHERE COALESCE(m.uncensored,0)=1 AND {yc}")

    # 6 夜猫子：20:00~04:00 开始的观看占比
    night_sec = sum_sec(
        "SELECT COALESCE(SUM(s.watched_sec),0) AS ws FROM watch_sessions s "
        "WHERE (CAST(strftime('%H',s.started_at) AS INTEGER)>=20 OR "
        f"CAST(strftime('%H',s.started_at) AS INTEGER)<4) AND {yc}")

    # 7 看完率：标记为看完的场次占比（按场次，不按时长）
    fin = query_one(
        conn,
        f"SELECT COUNT(*) AS c FROM watch_sessions s "
        f"WHERE COALESCE(s.finished,0)=1 AND {yc}", tuple(ya)) or {}
    completion = round((int(fin.get("c") or 0) / sessions) * 100, 1) if sessions else 0.0

    # 8 重温：看过 2 次以上的影片占已看影片的比例
    rw = query_one(
        conn,
        "SELECT COUNT(*) AS c FROM (SELECT s.movie_id FROM watch_sessions s "
        f"WHERE {yc} GROUP BY s.movie_id HAVING COUNT(*)>1)", tuple(ya)) or {}
    rewatch = round((int(rw.get("c") or 0) / movies) * 100, 1) if movies else 0.0

    def dim(key: str, value: float, raw: float, top: list = None) -> Dict[str, Any]:
        return {"key": key, "value": value, "raw": round(raw, 3), "top": top or []}

    return {
        "year": year,
        "totals": {"sessions": sessions, "total_sec": total_sec, "movies": movies},
        "dims": [
            dim("genre_focus", genre_focus, genre_focus / 100.0,
                [str(r["name"]) for r in g_rows]),
            dim("actress_loyalty", actress_loyalty, actress_loyalty / 100.0,
                [str(r["name"]) for r in a_rows]),
            dim("long_form", pct(long_sec), long_sec / total_sec),
            dim("freshness", pct(fresh_sec), fresh_sec / total_sec),
            dim("uncensored", pct(unc_sec), unc_sec / total_sec),
            dim("night_owl", pct(night_sec), night_sec / total_sec),
            dim("completion", completion, completion / 100.0),
            dim("rewatch", rewatch, rewatch / 100.0),
        ],
    }


def recommend_movies(conn: sqlite3.Connection, limit: int = 30, seed: int = None,
                     exclude_watched: bool = True, explore: float = 1.0) -> Dict[str, Any]:
    """口味加权推荐：用观看历史算出偏好，对候选影片打分后**加权随机**抽取。

    偏好来源：观看时长在 类型/女优/厂商/系列 上的分布，以及时长/年份/无码倾向。
    打分后按 (score+ε)^explore 加权随机（Efraimidis-Spirakis），
    保证高分片更容易出现，但每次结果不同且冷门片也有机会，避免信息茧房。

    返回 {items:[{影片字段..., score, reasons:[{kind,name}]}], has_history, total}
    """
    import random as _rnd

    # ---- 1. 观看历史 → 偏好权重 ----
    sess = query_all(conn, "SELECT movie_id, watched_sec FROM watch_sessions")
    total_sec = sum(float(r["watched_sec"] or 0) for r in sess)
    watched_ids = {int(r["movie_id"]) for r in sess if r["movie_id"]}
    has_history = total_sec > 0 and bool(watched_ids)

    def _weights(sql: str) -> Dict[int, float]:
        """按观看时长占比归一化成 0~1 的权重。"""
        out: Dict[int, float] = {}
        if not has_history:
            return out
        for r in query_all(conn, sql):
            k = r["k"]
            v = float(r["ws"] or 0)
            if k is not None and v > 0:
                out[int(k)] = v / total_sec
        return out

    w_genre = _weights(
        "SELECT mg.genre_id AS k, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movie_genre mg ON mg.movie_id=s.movie_id GROUP BY mg.genre_id")
    w_actress = _weights(
        "SELECT ma.actress_id AS k, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movie_actress ma ON ma.movie_id=s.movie_id GROUP BY ma.actress_id")
    w_studio = _weights(
        "SELECT m.studio_id AS k, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movies m ON m.id=s.movie_id WHERE m.studio_id IS NOT NULL GROUP BY m.studio_id")
    w_series = _weights(
        "SELECT m.series_id AS k, SUM(s.watched_sec) AS ws FROM watch_sessions s "
        "JOIN movies m ON m.id=s.movie_id WHERE m.series_id IS NOT NULL GROUP BY m.series_id")

    pref_dur = pref_year = pref_unc = 0.0
    if has_history:
        d_rows = query_all(
            conn,
            "SELECT COALESCE(m.runtime,0) AS rt, COALESCE(m.year,0) AS yr, "
            "COALESCE(m.uncensored,0) AS unc, s.watched_sec AS ws "
            "FROM watch_sessions s JOIN movies m ON m.id=s.movie_id")
        s_all = sum(float(r["ws"] or 0) for r in d_rows) or 1.0
        pref_dur = sum(float(r["rt"] or 0) * float(r["ws"] or 0) for r in d_rows) / s_all
        pref_year = sum(float(r["yr"] or 0) * float(r["ws"] or 0) for r in d_rows) / s_all
        pref_unc = sum(float(r["unc"] or 0) * float(r["ws"] or 0) for r in d_rows) / s_all

    # ---- 2. 候选影片 + 特征索引 ----
    movies = query_all(
        conn,
        "SELECT id, code, title, cover, year, runtime, rating, uncensored, "
        "studio_id, series_id, favorite, watchlist FROM movies")
    # 推荐与发现同样排除命中屏蔽规则的影片
    from . import blacklist as _blacklist
    _blocked = _blacklist.blocked_ids(conn)
    if _blocked:
        movies = [m for m in movies if int(m["id"]) not in _blocked]
    gmap: Dict[int, List[int]] = {}
    for r in query_all(conn, "SELECT movie_id, genre_id FROM movie_genre"):
        gmap.setdefault(int(r["movie_id"]), []).append(int(r["genre_id"]))
    amap: Dict[int, List[int]] = {}
    for r in query_all(conn, "SELECT movie_id, actress_id FROM movie_actress"):
        amap.setdefault(int(r["movie_id"]), []).append(int(r["actress_id"]))

    gname = {int(r["id"]): r["name"] for r in query_all(conn, "SELECT id, name FROM genres")}
    aname = {int(r["id"]): r["name"] for r in query_all(conn, "SELECT id, name FROM actresses")}
    sname = {int(r["id"]): r["name"] for r in query_all(conn, "SELECT id, name FROM studios")}
    sename = {int(r["id"]): r["name"] for r in query_all(conn, "SELECT id, name FROM series")}

    # ---- 3. 逐部打分 ----
    rng = _rnd.Random(seed)
    scored: List[Dict[str, Any]] = []
    for mv in movies:
        mid = int(mv["id"])
        if exclude_watched and mid in watched_ids:
            continue
        score = 0.0
        reasons: List[Dict[str, Any]] = []
        if has_history:
            # 类型（权重 3.0）
            gs = [(g, w_genre.get(g, 0.0)) for g in gmap.get(mid, [])]
            gs = [x for x in gs if x[1] > 0]
            if gs:
                top = max(gs, key=lambda x: x[1])
                score += 3.0 * sum(w for _, w in gs)
                reasons.append({"kind": "genre", "name": gname.get(top[0], ""), "w": round(top[1], 3)})
            # 女优（权重 3.5，口味里最显著的信号）
            acts = [(a, w_actress.get(a, 0.0)) for a in amap.get(mid, [])]
            acts = [x for x in acts if x[1] > 0]
            if acts:
                top = max(acts, key=lambda x: x[1])
                score += 3.5 * sum(w for _, w in acts)
                reasons.append({"kind": "actress", "name": aname.get(top[0], ""), "w": round(top[1], 3)})
            # 厂商 / 系列
            if mv["studio_id"] and w_studio.get(int(mv["studio_id"])):
                score += 1.0 * w_studio[int(mv["studio_id"])]
                reasons.append({"kind": "studio", "name": sname.get(int(mv["studio_id"]), ""),
                                "w": round(w_studio[int(mv["studio_id"])], 3)})
            if mv["series_id"] and w_series.get(int(mv["series_id"])):
                score += 0.8 * w_series[int(mv["series_id"])]
                reasons.append({"kind": "series", "name": sename.get(int(mv["series_id"]), ""),
                                "w": round(w_series[int(mv["series_id"])], 3)})
            # 时长契合（0~1.2）
            rt = float(mv["runtime"] or 0)
            if pref_dur > 0 and rt > 0:
                fit = 1.0 - min(1.0, abs(rt - pref_dur) / max(60.0, pref_dur))
                if fit > 0:
                    score += 1.2 * fit
                    if fit > 0.6:
                        reasons.append({"kind": "runtime", "name": "", "w": round(fit, 3)})
            # 年份契合（0~0.6）
            yr = float(mv["year"] or 0)
            if pref_year > 0 and yr > 0:
                fit = 1.0 - min(1.0, abs(yr - pref_year) / 12.0)
                if fit > 0:
                    score += 0.6 * fit
                    if fit > 0.75:
                        reasons.append({"kind": "year", "name": "", "w": round(fit, 3)})
            # 无码倾向契合
            unc = 1.0 if (mv["uncensored"] or 0) else 0.0
            score += 0.5 * (1.0 - abs(unc - pref_unc))
        else:
            # 无观看历史：按评分 / 收藏兜底（冷启动）
            score = float(mv["rating"] or 0) / 2.0 + (0.5 if mv["favorite"] else 0.0)
        # 轻微随机扰动：每次结果不同，且给冷门片出头机会
        score *= 0.85 + 0.3 * rng.random()
        reasons.sort(key=lambda x: -x["w"])
        scored.append({
            "id": mid, "code": mv["code"], "title": mv["title"], "cover": mv["cover"],
            "year": mv["year"], "runtime": mv["runtime"], "rating": mv["rating"],
            "uncensored": mv["uncensored"], "favorite": mv["favorite"],
            "watchlist": mv["watchlist"],
            "score": round(score, 4), "reasons": reasons[:3],
        })

    # ---- 4. 加权随机排序（避免信息茧房） ----
    exp = max(0.0, float(explore or 1.0))
    for it in scored:
        w = max(1e-6, (it["score"] + 0.15)) ** exp
        it["_k"] = rng.random() ** (1.0 / w)
    scored.sort(key=lambda x: -x["_k"])
    items = scored[:max(1, int(limit or 30))]
    for it in items:
        it.pop("_k", None)

    # 前端发现页要靠这些字段判断「能否自动播放片段」与展示标签，
    # 打分用的轻量查询没带它们，这里对结果集一次性补齐，避免每部单独查库。
    if items:
        ids = [int(it["id"]) for it in items]
        code_by_id = {int(it["id"]): (it.get("code") or "") for it in items}
        ph = ",".join("?" for _ in ids)
        extra: Dict[int, Dict[str, Any]] = {}
        for r in query_all(conn, f"""
            SELECT m.id,
                   (SELECT COUNT(*) FROM movie_files f
                      WHERE f.movie_id=m.id AND COALESCE(f.missing,0)=0
                        AND COALESCE(f.kind,'local')<>'online') AS local_cnt,
                   EXISTS(SELECT 1 FROM movie_files f WHERE f.movie_id=m.id
                        AND COALESCE(f.missing,0)=0 AND COALESCE(f.kind,'local')<>'online'
                        AND COALESCE(f.strm_url,'')<>'') AS has_strm,
                   (SELECT COUNT(*) FROM movie_sources ms WHERE ms.movie_id=m.id) AS src_cnt,
                   EXISTS(SELECT 1 FROM movie_sources ms WHERE ms.movie_id=m.id
                        AND ms.available=1 AND ms.play_url<>''
                        AND ms.status NOT IN ('invalid','unsupported')) AS online_ok,
                   COALESCE(m.has_code,1) AS has_code
              FROM movies m WHERE m.id IN ({ph})""", ids):
            eid = int(r["id"])
            local = int(r["local_cnt"] or 0) > 0
            online = bool(r["online_ok"])
            src = int(r["src_cnt"] or 0)
            if local and src:
                state = "hybrid"
            elif local:
                state = "local"
            elif src and online:
                state = "online"
            elif src:
                state = "page"
            else:
                state = "empty"
            extra[eid] = {
                "local_playable": local, "online_playable": online,
                "has_strm": bool(r["has_strm"]), "source_state": state,
                "display_code": code_by_id.get(eid, "") if int(r["has_code"]) else "",
                "actresses": [aname[aid] for aid in amap.get(eid, []) if aid in aname][:8],
                "genres": [gname[gid] for gid in gmap.get(eid, []) if gid in gname][:8],
                "tags": [],
            }
        for it in items:
            it.update(extra.get(int(it["id"]), {}))
    return {"items": items, "has_history": has_history,
            "total": len(scored), "explore": exp}


# ----------------------------------------------------------------- 标签字典（已有标签）
def list_tags(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """返回所有已存在的标签及其使用次数，用于详情页标签输入建议与标签管理器。"""
    rows = conn.execute(
        "SELECT t.id AS id, t.name AS name, t.source AS source, t.kind AS kind, "
        "       t.color AS color, t.text_color AS text_color, t.style AS style, "
        "       t.description AS description, t.group_name AS group_name, "
        "       t.parent_id AS parent_id, COALESCE(t.sort, 0) AS sort, t.hidden AS hidden, "
        "       COUNT(mt.movie_id) AS count "
        "FROM tags t LEFT JOIN movie_tag mt ON mt.tag_id = t.id "
        "  AND COALESCE(mt.suppressed, 0) = 0 "
        "GROUP BY t.id ORDER BY count DESC, t.name"
    ).fetchall()
    return [{
        "id": r["id"], "name": r["name"], "source": r["source"] or "",
        "kind": r["kind"] or "", "color": r["color"] or "",
        "text_color": r["text_color"] or "", "style": r["style"] or "",
        "description": r["description"] or "", "group_name": r["group_name"] or "",
        "parent_id": int(r["parent_id"]) if r["parent_id"] else 0,
        "sort": int(r["sort"] or 0),
        "hidden": int(r["hidden"] or 0),
        "count": r["count"],
    } for r in rows]


_ALIAS_NAME_RE = re.compile(r"(\d+\s*[歳岁]|さん$|ちゃん$|くん$)")


def _looks_alias(name: Any) -> bool:
    """旧版 avwiki 把女优化名写成标签：带年龄 / さん / ちゃん 的多半是化名。"""
    return bool(_ALIAS_NAME_RE.search(norm_name(name)))


def _tag_dedupe_key(name: Any) -> str:
    """标签去重键：先走 concepts 的跨语言规范名，再做大小写/标点归一。"""
    base = unicodedata.normalize("NFKC", canonical_term(name) or "")
    base = base.lower()
    return re.sub(r"[\s\-_/．.。·・:：!！?？#＃()（）\[\]【】]+", "", base)


def tag_review(conn: sqlite3.Connection) -> Dict[str, Any]:
    """标签待整理数据：疑似重复分组、疑似化名、未分类。"""
    items = list_tags(conn)
    visible = [x for x in items if not x["hidden"]]
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for item in visible:
        key = _tag_dedupe_key(item["name"])
        if key:
            groups.setdefault(key, []).append(item)
    duplicates = []
    for key, group in groups.items():
        if len(group) < 2:
            continue
        target = next((x for x in group if x["name"] == canonical_term(x["name"])), None)
        if target is None:
            target = sorted(group, key=lambda x: (-x["count"], x["name"]))[0]
        duplicates.append({
            "key": key,
            "target_id": target["id"],
            "tags": sorted(group, key=lambda x: (-x["count"], x["name"])),
        })
    duplicates.sort(key=lambda g: -sum(x["count"] for x in g["tags"]))
    aliases = [x for x in visible
               if x["kind"] in ("topic", "") and _looks_alias(x["name"])]
    unclassified = [x for x in visible if not x["kind"]]
    no_description = [x for x in visible if not str(x.get("description") or "").strip()]
    no_group = [x for x in visible if not str(x.get("group_name") or "").strip()]
    last_merge = query_one(
        conn, "SELECT id, created_at, summary FROM tag_merge_log ORDER BY id DESC LIMIT 1")
    if last_merge:
        try:
            last_merge["summary"] = json.loads(last_merge.get("summary") or "{}")
        except (TypeError, ValueError):
            last_merge["summary"] = {}
    return {
        "duplicates": duplicates,
        "aliases": aliases,
        "unclassified": unclassified,
        "no_description": no_description,
        "no_group": no_group,
        "last_merge": last_merge,
        "hidden": len(items) - len(visible),
    }


def set_tags_hidden(conn: sqlite3.Connection, ids: Iterable[Any],
                    hidden: Any = True) -> Dict[str, Any]:
    """批量隐藏 / 恢复标签：只影响展示，不删除数据与影片关联。"""
    clean: List[int] = []
    for value in ids or []:
        try:
            clean.append(int(value))
        except (TypeError, ValueError):
            continue
    if not clean:
        return {"ok": True, "updated": 0}
    marks = ",".join("?" * len(clean))
    cur = conn.execute(
        f"UPDATE tags SET hidden=? WHERE id IN ({marks})",
        [1 if hidden else 0, *clean])
    return {"ok": True, "updated": cur.rowcount}


_TAG_MERGE_KEEP = 20


def _tag_snapshot(conn: sqlite3.Connection, ids: List[int]) -> Dict[str, Any]:
    """合并前快照：涉及标签（含直接子标签）的整行 + 影片关联。"""
    clean = sorted({int(i) for i in ids if i})
    if not clean:
        return {"tags": [], "links": []}
    marks = ",".join("?" * len(clean))
    # 合并会把这些标签的直接子标签挂到目标下，撤销时必须一并还原
    tags = [dict(r) for r in conn.execute(
        f"SELECT * FROM tags WHERE id IN ({marks}) OR parent_id IN ({marks})",
        [*clean, *clean])]
    all_ids = sorted({int(t["id"]) for t in tags})
    if not all_ids:
        return {"tags": [], "links": []}
    all_marks = ",".join("?" * len(all_ids))
    links = [dict(r) for r in conn.execute(
        f"SELECT * FROM movie_tag WHERE tag_id IN ({all_marks})", all_ids)]
    return {"tags": tags, "links": links}


def _restore_tag_snapshot(conn: sqlite3.Connection, snapshot: Dict[str, Any]) -> Dict[str, int]:
    """把快照原样写回：先清理这些标签的当前状态，再恢复标签行与关联。"""
    tags = snapshot.get("tags") or []
    links = snapshot.get("links") or []
    ids = sorted({int(t["id"]) for t in tags if t.get("id")})
    if not ids:
        return {"tags": 0, "links": 0}
    marks = ",".join("?" * len(ids))
    conn.execute(f"DELETE FROM movie_tag WHERE tag_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM tags WHERE id IN ({marks})", ids)

    tag_cols = {r[1] for r in conn.execute("PRAGMA table_info(tags)").fetchall()}
    link_cols = {r[1] for r in conn.execute("PRAGMA table_info(movie_tag)").fetchall()}
    for row in tags:
        cols = [c for c in row.keys() if c in tag_cols]
        if not cols:
            continue
        conn.execute(
            f"INSERT INTO tags({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
            [row[c] for c in cols])
    for row in links:
        cols = [c for c in row.keys() if c in link_cols]
        if not cols:
            continue
        conn.execute(
            f"INSERT INTO movie_tag({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
            [row[c] for c in cols])
    return {"tags": len(tags), "links": len(links)}


def undo_tag_merge(conn: sqlite3.Connection, log_id: Any = 0) -> Dict[str, Any]:
    """撤销最近一次（或指定）标签合并：恢复标签行与影片关联。"""
    try:
        lid = int(log_id or 0)
    except (TypeError, ValueError):
        lid = 0
    if lid:
        row = query_one(conn, "SELECT * FROM tag_merge_log WHERE id=?", (lid,))
    else:
        row = query_one(conn, "SELECT * FROM tag_merge_log ORDER BY id DESC LIMIT 1")
    if not row:
        return {"ok": False, "reason": "没有可撤销的合并记录"}
    try:
        snapshot = json.loads(row.get("snapshot") or "{}")
        summary = json.loads(row.get("summary") or "{}")
    except (TypeError, ValueError):
        raise ValueError("合并快照已损坏，无法撤销")
    try:
        restored = _restore_tag_snapshot(conn, snapshot)
    except sqlite3.IntegrityError as exc:
        raise ValueError("撤销失败：标签名已被其他标签占用（%s）" % exc)
    conn.execute("DELETE FROM tag_merge_log WHERE id=?", (row["id"],))
    return {"ok": True, "restored": restored, "summary": summary, "log_id": row["id"]}


def merge_tags(conn: sqlite3.Connection, source_ids: Iterable[Any],
               target_id: Any) -> Dict[str, Any]:
    """把多个标签合并到目标标签：迁移影片关联、合并来源，再删除源标签。"""
    try:
        target_id = int(target_id)
    except (TypeError, ValueError):
        raise ValueError("目标标签不存在")
    target = conn.execute("SELECT * FROM tags WHERE id=?", (target_id,)).fetchone()
    if not target:
        raise ValueError("目标标签不存在")
    sources: List[int] = []
    for value in source_ids or []:
        try:
            sid = int(value)
        except (TypeError, ValueError):
            continue
        if sid != target_id and sid not in sources:
            sources.append(sid)
    if not sources:
        return {"ok": True, "merged": 0, "relations": 0}

    # 快照必须在任何改动之前：撤销时按这份快照原样恢复标签行与影片关联
    snapshot = _tag_snapshot(conn, [target_id, *sources])
    target_name = str(target["name"] or "")
    source_names: List[str] = []

    relations = 0
    for sid in sources:
        src = conn.execute("SELECT * FROM tags WHERE id=?", (sid,)).fetchone()
        if not src:
            continue
        source_names.append(str(src["name"] or ""))
        rows = conn.execute(
            "SELECT movie_id, origin, origins, confidence, evidence, locked, suppressed "
            "FROM movie_tag WHERE tag_id=?", (sid,)).fetchall()
        for r in rows:
            mid = int(r["movie_id"])
            existing = conn.execute(
                "SELECT origin, origins, confidence, evidence, locked, suppressed "
                "FROM movie_tag WHERE movie_id=? AND tag_id=?",
                (mid, target_id)).fetchone()
            if existing:
                merged = _parse_tag_origins(
                    existing["origins"], existing["origin"],
                    existing["confidence"], existing["evidence"])
                extra = _parse_tag_origins(
                    r["origins"], r["origin"], r["confidence"], r["evidence"])
                for base, entry in extra.items():
                    cur = merged.get(base)
                    if cur is None or int(entry.get("c") or 0) > int(cur.get("c") or 0):
                        merged[base] = entry
                best = _strongest_origin(merged)
                locked = max(int(existing["locked"] or 0), int(r["locked"] or 0))
                suppressed = (1 if int(existing["suppressed"] or 0)
                              and int(r["suppressed"] or 0) else 0)
                conn.execute(
                    "UPDATE movie_tag SET origin=?, origins=?, confidence=?, evidence=?, "
                    "locked=?, suppressed=?, updated_at=datetime('now','localtime') "
                    "WHERE movie_id=? AND tag_id=?",
                    (best["o"], _dump_origins(merged), int(best.get("c") or 0),
                     str(best.get("e") or ""), locked, suppressed, mid, target_id))
                conn.execute(
                    "DELETE FROM movie_tag WHERE movie_id=? AND tag_id=?", (mid, sid))
            else:
                conn.execute(
                    "UPDATE movie_tag SET tag_id=? WHERE movie_id=? AND tag_id=?",
                    (target_id, mid, sid))
            relations += 1
        # 目标没有外观 / 说明时，顺手继承源标签的
        fields: List[str] = []
        values: List[Any] = []
        if not target["color"] and src["color"]:
            fields += ["color=?", "text_color=?"]
            values += [src["color"], src["text_color"] or ""]
        if not target["description"] and src["description"]:
            fields.append("description=?")
            values.append(src["description"])
        if not target["group_name"] and src["group_name"]:
            fields.append("group_name=?")
            values.append(src["group_name"])
        if fields:
            conn.execute(f"UPDATE tags SET {', '.join(fields)} WHERE id=?",
                         [*values, target_id])
            target = conn.execute("SELECT * FROM tags WHERE id=?", (target_id,)).fetchone()
        _move_tag_children(conn, sid, target_id)
        conn.execute("DELETE FROM movie_tag WHERE tag_id=?", (sid,))
        conn.execute("DELETE FROM tags WHERE id=?", (sid,))
    summary = {"target": target_name, "sources": source_names, "relations": relations}
    cur = conn.execute(
        "INSERT INTO tag_merge_log(summary, snapshot) VALUES(?, ?)",
        (json.dumps(summary, ensure_ascii=False), json.dumps(snapshot, ensure_ascii=False)))
    log_id = int(cur.lastrowid or 0)
    # 只保留最近 N 次，避免快照无限增长
    conn.execute(
        "DELETE FROM tag_merge_log WHERE id NOT IN "
        "(SELECT id FROM tag_merge_log ORDER BY id DESC LIMIT ?)",
        (_TAG_MERGE_KEEP,))
    return {"ok": True, "merged": len(sources), "relations": relations, "log_id": log_id}


def promote_ai_tags(conn: sqlite3.Connection, movie_id: int, names: Iterable[Any]) -> Dict[str, Any]:
    """AI 建议转正：已有标签直接关联（来源不变），新标签以 source='ai' 创建；
    然后从影片的 tags_ai 待定区移除已转正项。"""
    promoted: List[str] = []
    for raw in names or []:
        name = norm_name(raw)
        if not name:
            continue
        set_tag_links(conn, movie_id, [name], origin="ai", replace_origin=False)
        promoted.append(name)
    try:
        pending = json.loads(conn.execute("SELECT tags_ai FROM movies WHERE id = ?", (movie_id,)).fetchone()[0] or "[]")
    except Exception:
        pending = []
    left = [x for x in (pending if isinstance(pending, list) else []) if x not in set(promoted)]
    conn.execute("UPDATE movies SET tags_ai = ? WHERE id = ?",
                 (json.dumps(left, ensure_ascii=False), movie_id))
    return {"promoted": promoted, "tags_ai": left}


def _ai_pending_names(conn: sqlite3.Connection, movie_id: int) -> List[str]:
    row = conn.execute("SELECT tags_ai FROM movies WHERE id=?", (movie_id,)).fetchone()
    if not row:
        return []
    try:
        data = json.loads(row["tags_ai"] or "[]")
    except (TypeError, ValueError):
        return []
    return [str(x).strip() for x in data if str(x).strip()] if isinstance(data, list) else []


def ai_tag_pending(conn: sqlite3.Connection, limit: int = 100,
                   offset: int = 0) -> Dict[str, Any]:
    """AI 待审阅标签：只返回有 tags_ai 的影片，附已有 / 被忽略 / 锁定标签。"""
    limit = max(1, min(300, int(limit or 100)))
    offset = max(0, int(offset or 0))
    total = int(scalar(
        conn, "SELECT COUNT(*) FROM movies WHERE COALESCE(TRIM(tags_ai), '') NOT IN ('', '[]')"))
    rows = query_all(
        conn,
        "SELECT id, code, title, cover, tags_ai FROM movies "
        "WHERE COALESCE(TRIM(tags_ai), '') NOT IN ('', '[]') "
        "ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
        (limit, offset))
    for row in rows:
        row["tags_ai"] = _ai_pending_names(conn, int(row["id"]))
        items = get_tag_items(conn, int(row["id"]), include_suppressed=True)
        row["existing"] = [x["name"] for x in items if not int(x.get("suppressed") or 0)]
        row["suppressed"] = [x["name"] for x in items if int(x.get("suppressed") or 0)]
        row["locked"] = [x["name"] for x in items if int(x.get("locked") or 0)]
    return {"items": rows, "total": total}


def reject_ai_tags(conn: sqlite3.Connection, movie_id: int,
                   names: Iterable[Any]) -> Dict[str, Any]:
    """从待审阅区移除指定建议（不创建正式标签）。"""
    drop = {norm_name(x) for x in names or [] if norm_name(x)}
    current = _ai_pending_names(conn, movie_id)
    left = [x for x in current if x not in drop]
    conn.execute("UPDATE movies SET tags_ai=? WHERE id=?",
                 (json.dumps(left, ensure_ascii=False), movie_id))
    return {"ok": True, "tags_ai": left}


def promote_ai_tags_batch(conn: sqlite3.Connection, items: Iterable[Dict[str, Any]],
                          op_id: str) -> Dict[str, Any]:
    """批量 AI 标签转正：记录每条标签的创建状态，供之后精确撤销。"""
    promoted = 0
    for item in items or []:
        try:
            mid = int(item.get("movie_id"))
        except (TypeError, ValueError):
            continue
        names: List[str] = []
        for raw in item.get("names") or []:
            name = norm_name(raw)
            if name and name not in names:
                names.append(name)
        if not names:
            continue
        before = _ai_pending_names(conn, mid)
        done: List[str] = []
        for name in names:
            rel = conn.execute(
                "SELECT mt.suppressed FROM movie_tag mt JOIN tags t ON t.id = mt.tag_id "
                "WHERE mt.movie_id=? AND t.name=?", (mid, name)).fetchone()
            if rel and int(rel["suppressed"] or 0):
                continue  # 用户明确忽略过的标签，自动流程不得加回
            row = conn.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
            created = 0 if row else 1
            tag_id = int(row["id"]) if row else int(get_or_create(conn, "tags", name, source="ai"))
            # 已有正式关联时不再叠加 ai 来源：AI 建议只负责「转正」，不污染人工/刮削来源
            linked = conn.execute(
                "SELECT 1 FROM movie_tag WHERE movie_id=? AND tag_id=?", (mid, tag_id)).fetchone()
            if not linked:
                set_tag_links(conn, mid, [name], origin="ai", replace_origin=False)
            conn.execute(
                "INSERT INTO ai_tag_promotions(op_id, movie_id, tag_id, tag_name, "
                "created_tag, previous_tags_ai) VALUES(?,?,?,?,?,?)",
                (op_id, mid, tag_id, name, created,
                 json.dumps(before, ensure_ascii=False)))
            done.append(name)
            promoted += 1
        if done:
            left = [x for x in before if x not in done]
            conn.execute("UPDATE movies SET tags_ai=? WHERE id=?",
                         (json.dumps(left, ensure_ascii=False), mid))
    conn.execute(
        "DELETE FROM ai_tag_promotions WHERE op_id NOT IN "
        "(SELECT op_id FROM ai_tag_promotions GROUP BY op_id ORDER BY MAX(id) DESC LIMIT 20)")
    return {"ok": True, "promoted": promoted, "op_id": op_id}


def undo_ai_tag_promotions(conn: sqlite3.Connection, op_id: str = "") -> Dict[str, Any]:
    """撤销一次 AI 标签转正：只移除 ai 来源，保留人工/刮削关联。"""
    op_id = str(op_id or "").strip()
    if not op_id:
        row = query_one(conn, "SELECT op_id FROM ai_tag_promotions ORDER BY id DESC LIMIT 1")
        op_id = str(row["op_id"]) if row else ""
    if not op_id:
        return {"ok": False, "reason": "没有可撤销的 AI 标签转正记录"}
    rows = query_all(
        conn, "SELECT * FROM ai_tag_promotions WHERE op_id=? ORDER BY id", (op_id,))
    if not rows:
        return {"ok": False, "reason": "没有可撤销的 AI 标签转正记录"}
    removed = 0
    tags_deleted = 0
    seen_prev: Dict[int, List[str]] = {}
    for r in rows:
        mid = int(r["movie_id"])
        tid = int(r["tag_id"])
        rel = conn.execute(
            "SELECT origin, origins, confidence, evidence, locked, suppressed "
            "FROM movie_tag WHERE movie_id=? AND tag_id=?", (mid, tid)).fetchone()
        if rel:
            origins = _parse_tag_origins(
                rel["origins"], rel["origin"], rel["confidence"], rel["evidence"])
            origins.pop("ai", None)
            if origins:
                best = _strongest_origin(origins)
                conn.execute(
                    "UPDATE movie_tag SET origin=?, origins=?, confidence=?, evidence=?, "
                    "updated_at=datetime('now','localtime') WHERE movie_id=? AND tag_id=?",
                    (best["o"], _dump_origins(origins), int(best.get("c") or 0),
                     str(best.get("e") or ""), mid, tid))
            else:
                conn.execute("DELETE FROM movie_tag WHERE movie_id=? AND tag_id=?", (mid, tid))
                removed += 1
        if int(r["created_tag"] or 0):
            left = conn.execute(
                "SELECT COUNT(*) FROM movie_tag WHERE tag_id=?", (tid,)).fetchone()[0]
            src = conn.execute("SELECT source FROM tags WHERE id=?", (tid,)).fetchone()
            if int(left or 0) == 0 and src and str(src["source"] or "") == "ai":
                conn.execute("DELETE FROM tags WHERE id=?", (tid,))
                tags_deleted += 1
        try:
            prev = json.loads(r["previous_tags_ai"] or "[]")
        except (TypeError, ValueError):
            prev = []
        if isinstance(prev, list):
            seen_prev[mid] = [str(x) for x in prev if str(x).strip()]
    # 恢复待审阅建议：当前为空则原样恢复；用户后来又生成了建议则只合并未转正的旧名字
    for mid, prev in seen_prev.items():
        current = _ai_pending_names(conn, mid)
        if not current:
            merged = prev
        else:
            formal = {row["name"] for row in conn.execute(
                "SELECT t.name FROM movie_tag mt JOIN tags t ON t.id = mt.tag_id "
                "WHERE mt.movie_id=?", (mid,))}
            merged = current + [x for x in prev if x not in formal and x not in current]
        conn.execute("UPDATE movies SET tags_ai=? WHERE id=?",
                     (json.dumps(merged, ensure_ascii=False), mid))
    conn.execute("DELETE FROM ai_tag_promotions WHERE op_id=?", (op_id,))
    return {"ok": True, "op_id": op_id, "removed": removed, "tags_deleted": tags_deleted}


def cleanup_tags_by_source(conn: sqlite3.Connection, source: str) -> Dict[str, Any]:
    """按来源批量删除标签（含全部影片关联）。用于清理 AI 产生的标签。"""
    source = (source or "").strip()
    if not source:
        raise ValueError("必须指定要清理的来源")
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM tags WHERE source = ? AND id NOT IN "
        "(SELECT tag_id FROM movie_tag WHERE COALESCE(locked, 0) = 1)",
        (source,)).fetchall()]
    for tid in ids:
        conn.execute("DELETE FROM movie_tag WHERE tag_id = ?", (tid,))
    conn.execute("DELETE FROM tags WHERE source = ?", (source,))
    return {"ok": True, "removed": len(ids)}


def rename_tag(conn: sqlite3.Connection, old_name: str, new_name: str) -> Dict[str, Any]:
    """重命名标签；若新名称已存在则合并（旧标签关联并入新标签并删除旧条目）。"""
    old_name = (old_name or "").strip()
    new_name = (new_name or "").strip()
    if not old_name or not new_name:
        raise ValueError("标签名不能为空")
    if old_name == new_name:
        return {"ok": True, "merged": False}
    old = conn.execute("SELECT id FROM tags WHERE name=?", (old_name,)).fetchone()
    if not old:
        raise ValueError("原标签不存在")
    old_id = old["id"]
    new = conn.execute("SELECT id FROM tags WHERE name=?", (new_name,)).fetchone()
    if new:
        new_id = new["id"]
        # 合并：旧标签关联改指新标签（去重）
        conn.execute(
            "UPDATE OR IGNORE movie_tag SET tag_id=? WHERE tag_id=? "
            "AND movie_id NOT IN (SELECT movie_id FROM movie_tag WHERE tag_id=?)",
            (new_id, old_id, new_id),
        )
        _move_tag_children(conn, old_id, new_id)
        conn.execute("DELETE FROM movie_tag WHERE tag_id=?", (old_id,))
        conn.execute("DELETE FROM tags WHERE id=?", (old_id,))
        return {"ok": True, "merged": True, "into": new_name}
    conn.execute("UPDATE tags SET name=? WHERE id=?", (new_name, old_id))
    return {"ok": True, "merged": False}


_MAX_TAG_DEPTH = 2  # 顶层 0 + 两级子标签 = 最多 3 层


def _tag_ancestors(conn: sqlite3.Connection, tag_id: int) -> List[int]:
    """沿父链上溯，返回祖先 id 列表（最近的在最前）。"""
    out: List[int] = []
    seen = set()
    cur = int(tag_id)
    while cur and cur not in seen and len(out) < 20:
        seen.add(cur)
        row = conn.execute("SELECT parent_id FROM tags WHERE id=?", (cur,)).fetchone()
        if not row:
            break
        cur = int(row["parent_id"] or 0)
        if cur:
            out.append(cur)
    return out


def _tag_depth(conn: sqlite3.Connection, tag_id: int) -> int:
    """标签深度：顶层为 0。"""
    return len(_tag_ancestors(conn, tag_id))


def _clean_parent_id(conn: sqlite3.Connection, tag_id: int, value: Any) -> Optional[int]:
    """校验并返回合法父标签 id：不能自指、不能成环、层级不超过 3 层。"""
    try:
        pid = int(value or 0)
    except (TypeError, ValueError):
        pid = 0
    if not pid:
        return None
    if pid == int(tag_id):
        raise ValueError("不能把标签设为自己的父标签")
    if not conn.execute("SELECT 1 FROM tags WHERE id=?", (pid,)).fetchone():
        raise ValueError("父标签不存在")
    if _tag_depth(conn, pid) + 1 > _MAX_TAG_DEPTH:
        raise ValueError("标签层级最多 3 层")
    if int(tag_id) in _tag_ancestors(conn, pid):
        raise ValueError("不能把标签移动到自己的子标签下")
    return pid


def _move_tag_children(conn: sqlite3.Connection, old_id: int,
                       new_id: Optional[int]) -> None:
    """父标签被合并 / 删除时处理其子标签：能挂到新父级就挂，否则提升为顶层。"""
    children = conn.execute(
        "SELECT id FROM tags WHERE parent_id=?", (old_id,)).fetchall()
    for row in children:
        cid = int(row["id"])
        target = None
        if new_id and cid != new_id:
            try:
                target = _clean_parent_id(conn, cid, new_id)
            except ValueError:
                target = None
        conn.execute("UPDATE tags SET parent_id=? WHERE id=?", (target, cid))


def delete_tag(conn: sqlite3.Connection, name: str) -> Dict[str, Any]:
    """删除标签及其全部影片关联。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("标签名不能为空")
    row = conn.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
    if not row:
        raise ValueError("标签不存在")
    tid = row["id"]
    conn.execute("UPDATE tags SET parent_id=NULL WHERE parent_id=?", (tid,))
    conn.execute("DELETE FROM movie_tag WHERE tag_id=?", (tid,))
    conn.execute("DELETE FROM tags WHERE id=?", (tid,))
    return {"ok": True}


def _clean_tag_kind(value: Any) -> str:
    kind = str(value or "").strip()
    if kind not in TAG_KINDS:
        raise ValueError("未知的标签分类")
    return kind


def _clean_tag_color(value: Any) -> str:
    color = str(value or "").strip()
    if color and not _COLOR_RE.match(color):
        raise ValueError("颜色格式不正确")
    return color


def update_tag(conn: sqlite3.Connection, tag_id: int,
               patch: Dict[str, Any]) -> Dict[str, Any]:
    """更新标签的分类 / 外观 / 说明。只写入显式传入的字段。"""
    row = conn.execute("SELECT id FROM tags WHERE id=?", (tag_id,)).fetchone()
    if not row:
        raise ValueError("标签不存在")
    fields: List[str] = []
    values: List[Any] = []
    if "kind" in patch:
        fields.append("kind=?")
        values.append(_clean_tag_kind(patch.get("kind")))
    for key in ("color", "text_color"):
        if key in patch:
            fields.append(f"{key}=?")
            values.append(_clean_tag_color(patch.get(key)))
    if "style" in patch:
        style = str(patch.get("style") or "").strip()
        if style not in _TAG_STYLES:
            raise ValueError("未知的标签样式")
        fields.append("style=?")
        values.append(style)
    if "description" in patch:
        fields.append("description=?")
        values.append(str(patch.get("description") or "").strip()[:200])
    if "group_name" in patch:
        # 用户自定义分组：只是展示与筛选维度，不参与 kind 分类语义
        fields.append("group_name=?")
        values.append(str(patch.get("group_name") or "").strip()[:40])
    if "parent_id" in patch:
        fields.append("parent_id=?")
        values.append(_clean_parent_id(conn, tag_id, patch.get("parent_id")))
    if "hidden" in patch:
        fields.append("hidden=?")
        values.append(1 if patch.get("hidden") else 0)
    if not fields:
        return {"ok": True, "changed": 0}
    values.append(tag_id)
    conn.execute(f"UPDATE tags SET {', '.join(fields)} WHERE id=?", values)
    return {"ok": True, "changed": 1}


def classify_tags(conn: sqlite3.Connection, ids: Iterable[Any],
                  kind: Any) -> Dict[str, Any]:
    """批量归类：把选中的标签统一改成同一分类。"""
    clean_kind = _clean_tag_kind(kind)
    clean_ids: List[int] = []
    for value in ids or []:
        try:
            clean_ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if not clean_ids:
        return {"ok": True, "updated": 0}
    marks = ",".join("?" * len(clean_ids))
    cur = conn.execute(
        f"UPDATE tags SET kind=? WHERE id IN ({marks})", [clean_kind, *clean_ids])
    return {"ok": True, "updated": cur.rowcount}


_TAG_ORIGIN_BY_KIND = {"meta": "scraper", "topic": "scraper", "custom": "manual",
                       "derived": "filename", "ai": "ai"}
_TAG_KIND_BY_ORIGIN = {"manual": "custom", "scraper": "meta", "filename": "derived", "ai": "ai"}


def init_tag_kinds(conn: sqlite3.Connection, kind: Any = "meta",
                   backfill_origin: Any = True) -> Dict[str, Any]:
    """初始化历史标签：给未分类标签归类，并把旧关联补上来源。

    有明确来源的标签按来源归类（人工 > 刮削 > 文件名 > AI），
    完全没有来源线索的按调用方选择（默认「刮削」，历史标签主要来自刮削）。
    只补 origin 为空的历史关联，不覆盖已有来源。
    """
    target = _clean_tag_kind(kind)
    if not target:
        raise ValueError("请选择要初始化成的分类")
    rows = conn.execute(
        "SELECT id FROM tags WHERE COALESCE(kind,'')=''").fetchall()
    if not rows:
        return {"ok": True, "updated": 0, "relations": 0}
    kinds: Dict[str, int] = {}
    for row in rows:
        tag_id = row["id"]
        origins = [x["origin"] for x in conn.execute(
            "SELECT DISTINCT origin FROM movie_tag WHERE tag_id=? AND COALESCE(origin,'')<>''",
            (tag_id,)) if x["origin"]]
        best = next((o for o in ("manual", "scraper", "filename", "ai") if o in origins), "")
        resolved = _TAG_KIND_BY_ORIGIN.get(best, target)
        conn.execute("UPDATE tags SET kind=? WHERE id=?", (resolved, tag_id))
        kinds[resolved] = kinds.get(resolved, 0) + 1

    relations = 0
    if backfill_origin:
        # 覆盖所有已分类标签的旧关联：包括这次刚初始化的和此前已归类的（如文件名标签）
        for row in conn.execute(
                "SELECT id, kind FROM tags WHERE COALESCE(kind,'')<>''").fetchall():
            origin = _TAG_ORIGIN_BY_KIND.get(row["kind"])
            if not origin:
                continue
            payload = json.dumps([{"o": origin, "c": 0, "e": ""}], ensure_ascii=False)
            cur = conn.execute(
                "UPDATE movie_tag SET origin=?, origins=?, "
                "updated_at=datetime('now','localtime') "
                "WHERE tag_id=? AND COALESCE(origin,'')=''",
                (origin, payload, row["id"]))
            relations += cur.rowcount
    return {"ok": True, "updated": len(rows), "relations": relations, "kinds": kinds}


def set_tag_state(conn: sqlite3.Connection, movie_id: int, tag_id: int,
                  locked: Any = None, suppressed: Any = None) -> Dict[str, Any]:
    """用户对「某部影片的某个标签」表态：固定（不被自动流程覆盖）或忽略（不再自动加回）。"""
    row = conn.execute(
        "SELECT locked, suppressed FROM movie_tag WHERE movie_id=? AND tag_id=?",
        (movie_id, tag_id)).fetchone()
    if not row:
        raise LookupError("标签关联不存在")
    new_locked = int(row["locked"] or 0) if locked is None else (1 if locked else 0)
    new_suppressed = (int(row["suppressed"] or 0) if suppressed is None
                      else (1 if suppressed else 0))
    if new_suppressed:
        # 忽略后不再视为用户固定，避免下次重算把它当成必须保留的标签
        new_locked = 0
    if locked is not None or suppressed is not None:
        conn.execute(
            "UPDATE movie_tag SET locked=?, suppressed=?, "
            "updated_at=datetime('now','localtime') WHERE movie_id=? AND tag_id=?",
            (new_locked, new_suppressed, movie_id, tag_id))
    return {"ok": True, "locked": new_locked, "suppressed": new_suppressed}


# ----------------------------------------------------------------- 预览图墙（ffmpeg 抽帧）
def _ffprobe_duration(path: str, ffprobe: str) -> Optional[float]:
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30,
        ).stdout.decode().strip()
        return float(out) if out else None
    except Exception:
        return None


def generate_previews(media_path: str, out_dir: str, ffmpeg: str = "ffmpeg",
                      count: int = 0, quality: str = "smart") -> Optional[List[str]]:
    """用 ffmpeg 在影片中等距抽 count 帧。ffmpeg 不存在 / 探测失败返回 None。

    抽帧为等距（t = dur*(i+1)/(count+1)），前端可按比例反推帧下标：
    index = round(ratio*(count+1)) - 1。

    count 为 0 时按 quality 档位 + 时长自适应：
      smart：每 ~5 分钟一帧，8~24 张（均衡，默认）
      low  ：每 ~8 分钟一帧，6~12 张（省空间、生成快）
      high ：每 ~3 分钟一帧，12~40 张（精细预览）

    注：ffmpeg 可能是 PATH 名（"ffmpeg"）或绝对路径（.../bin/ffmpeg.exe），
    不能用字符串 replace 拼 ffprobe（会误伤路径目录名里的 "ffmpeg"），
    应基于目录 + 文件名替换。"""
    # 由 ffmpeg 路径推导 ffprobe：绝对路径则同名替换文件名，PATH 名则保持 PATH 查找
    if os.path.dirname(ffmpeg):
        base = os.path.basename(ffmpeg)
        ext = os.path.splitext(base)[1] or ".exe"
        ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe" + ext)
    else:
        ffprobe = "ffprobe"
    dur = _ffprobe_duration(media_path, ffprobe)
    if not dur or dur <= 0:
        return None
    if count <= 0:
        if quality == "low":
            count = max(6, min(12, int(dur / 480) + 1))
        elif quality == "high":
            count = max(12, min(40, int(dur / 180) + 1))
        else:  # smart
            count = max(8, min(24, int(dur / 300) + 1))
    os.makedirs(out_dir, exist_ok=True)
    times = [dur * (i + 1) / (count + 1) for i in range(count)]

    def _grab(i: int) -> Optional[str]:
        outp = os.path.join(out_dir, f"shot_{i + 1:02d}.jpg")
        cmd = [ffmpeg, "-y", "-ss", f"{times[i]:.2f}", "-i", media_path,
               "-frames:v", "1", "-q:v", "3", outp]
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=30, check=True)
        except Exception:
            return None
        return outp if os.path.exists(outp) else None

    # 每帧是「-ss 快速 seek + 解一帧」，主要开销在 ffmpeg 进程启动与磁盘 IO。
    # 62 分钟片源 / 8 帧实测：串行 1.43s、并发 4 路 0.75s；改用 fps 滤镜一次抽完
    # 需要解码全片，反而要 144s。所以保留逐点 seek，只做限流并发。
    # 限 4 路避免低端机器同时拉起过多 ffmpeg；map 保序，前端按 index 反推时间点的约定不变。
    from concurrent.futures import ThreadPoolExecutor
    workers = min(4, max(1, os.cpu_count() or 2), count)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        got = list(ex.map(_grab, range(count)))
    paths: List[str] = [p for p in got if p]
    return paths or None


def _score_frame(path: os.PathLike) -> Optional[float]:
    """给抽出的帧打分，越高代表越适合做封面。
    综合考量：亮度适中、色彩丰富、宏观边缘结构、信息量高（避开黑场、纯色、花屏、过曝）。
    PIL 不可用时返回 None（调用方回退到单帧策略）。"""
    try:
        from PIL import Image, ImageStat
    except Exception:
        return None
    try:
        im = Image.open(path).convert("RGB")
        im.thumbnail((96, 96))  # 缩略打分，速度快
        # 轻微模糊，抑制像素级噪点，凸显宏观结构
        try:
            im = im.filter(__import__('PIL').ImageFilter.GaussianBlur(1.2))
        except Exception:
            pass
        gray = im.convert("L")
        # 亮度：过亮/过暗都扣分
        stat = ImageStat.Stat(gray)
        bright = stat.mean[0] / 255.0
        if bright < 0.05 or bright > 0.95:
            return 0.0  # 纯黑/纯白直接弃用
        b_score = 1.0 - abs(bright - 0.5) * 1.6

        # 色彩丰富度：max(R,G,B)-min(R,G,B) 的全图均值。
        # 原来是 Python 双层循环每隔 2 像素取样；改用 Pillow 的 C 原语对全部像素求均值，
        # 期望相同、方差更小，且彻底去掉逐像素 Python 循环。
        from PIL import ImageChops
        r_ch, g_ch, b_ch = im.split()
        mx = ImageChops.lighter(ImageChops.lighter(r_ch, g_ch), b_ch)
        mn = ImageChops.darker(ImageChops.darker(r_ch, g_ch), b_ch)
        color = ImageStat.Stat(ImageChops.subtract(mx, mn)).mean[0] / 255.0
        c_score = min(1.0, color * 2.0)

        # 宏观边缘结构：按 step 把灰度图点采样到宏观网格（NEAREST 等价于原循环
        # 每隔 step 取一个像素），再算相邻网格差分均值，全部由 Pillow C 完成。
        # 用 BOX 平均会额外平滑、系统性压低 edge，导致选帧结果与旧版漂移。
        w, h = gray.size
        step = max(4, min(w, h) // 24)
        sw, sh = max(2, w // step), max(2, h // step)
        small = gray.resize((sw, sh), getattr(Image, "Resampling", Image).NEAREST)
        dx = ImageChops.difference(small.crop((0, 0, sw - 1, sh)),
                                   small.crop((1, 0, sw, sh)))
        dy = ImageChops.difference(small.crop((0, 0, sw, sh - 1)),
                                   small.crop((0, 1, sw, sh)))
        edge = (ImageStat.Stat(dx).mean[0] + ImageStat.Stat(dy).mean[0]) / 510.0
        # 边缘过低=纯色/平滑；过高=花屏噪声；理想区间约 0.05~0.30
        if edge < 0.02:
            e_score = 0.0
        elif edge <= 0.30:
            e_score = edge / 0.30  # 0.02~0.30 线性到 1
        else:
            e_score = max(0.0, 1.0 - (edge - 0.30) * 3.0)  # 花屏/极端噪声重罚

        # 直方图熵：信息量
        hist = gray.histogram()
        total = sum(hist)
        ent = 0.0
        for c in hist:
            if c:
                p = c / total
                ent -= p * (p and _ln(p))
        ent_score = min(1.0, ent / 4.0)  # 8bit 熵最高约 8

        return b_score * 0.28 + c_score * 0.28 + e_score * 0.30 + ent_score * 0.14
    except Exception:
        return None


def _ln(x: float) -> float:
    try:
        import math
        return math.log(x)
    except Exception:
        return 0.0


def _extract_frame(video: str, t: float, ffmpeg: str, outp: os.PathLike) -> bool:
    """抽单帧：input seeking 优先（快），失败回退 output seeking（稳）。成功返回 True。"""
    cmds = [
        [ffmpeg, "-y", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1", "-q:v", "3", str(outp)],
        [ffmpeg, "-y", "-i", video, "-ss", f"{t:.2f}", "-frames:v", "1", "-q:v", "3", str(outp)],
    ]
    for cmd in cmds:
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, check=True)
        except Exception:
            pass
        if os.path.exists(outp) and os.path.getsize(outp) >= 512:
            return True
        if os.path.exists(outp):
            try:
                os.unlink(outp)
            except OSError:
                pass
    return False


def extract_cover_from_video(conn: sqlite3.Connection, movie_id: int,
                             ffmpeg: str = "ffmpeg") -> Optional[str]:
    """从影片主视频中「智能」抽取一帧作为封面。成功返回 cover 文件名，失败返回 None。

    智能选帧：在中段范围（20%~80%）均匀采样多帧，逐帧打分（亮度/色彩/清晰度/信息量），
    挑出最能反映影片内容、且避开黑场/字幕/花屏/纯色的那一帧作封面。
    需要外部 ffmpeg（调用方一般已传 ffmpeg_exe() 解析结果；此处兜底：PATH → 组件目录 → tools/ffmpeg）。"""
    from . import images
    from .config import COVER_DIR
    # 解析 ffmpeg：PATH 找不到时依次探测组件目录、项目自带
    if not os.path.dirname(ffmpeg) and not shutil.which(ffmpeg):
        try:
            from .ext_components import ffmpeg_ext_paths
            for cand in ffmpeg_ext_paths():
                if cand.exists():
                    ffmpeg = str(cand)
                    break
        except Exception:
            pass
        if not os.path.dirname(ffmpeg):
            cand = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "tools", "ffmpeg", "bin", "ffmpeg.exe")
            if os.path.exists(cand):
                ffmpeg = cand
    video = movie_primary_file(conn, movie_id)
    if not video or not os.path.exists(video):
        return None
    # 推导 ffprobe
    if os.path.dirname(ffmpeg):
        base = os.path.basename(ffmpeg)
        ext = os.path.splitext(base)[1] or ".exe"
        ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe" + ext)
    else:
        ffprobe = "ffprobe"
    dur = _ffprobe_duration(video, ffprobe)
    if not dur or dur <= 0:
        return None
    row = query_one(conn, "SELECT key, cover, cover_source FROM movies WHERE id=?", (int(movie_id),))
    if not row:
        return None
    # 仅当「无封面」或「当前封面是视频抽帧」时才写入，避免覆盖正式刮削/上传封面
    if row["cover"] and row["cover_source"] not in ("", "video"):
        return "skipped"
    key = row["key"]
    outp = COVER_DIR / f"_extract_{int(movie_id)}_{os.getpid()}.jpg"

    # —— 智能选帧：中段采样 N 帧打分，选最佳 ——
    # 采样数：时长越长越能多采样，最多 14 帧；短影片少抽（抽帧开销也小）
    n = max(6, min(14, int(dur / 240) + 4))
    best_score = -1.0
    best_cand: Optional[os.PathLike] = None
    any_frame = False
    for i in range(n):
        # 时间点在中段 20%~85% 均匀分布，正片内容最集中的区域
        ratio = 0.20 + 0.65 * (i / max(1, n - 1))
        t = max(0.05, min(dur * ratio, dur * 0.9))
        if not _extract_frame(video, t, ffmpeg, outp):
            continue
        any_frame = True
        s = _score_frame(outp)
        if s is None:
            # PIL 不可用：放弃打分，直接用当前帧（保持兼容）
            name = images.save_local_file(key, outp)
            try:
                outp.unlink()
            except OSError:
                pass
            return name
        # 时间偏好：40%~65% 轻微加分（正片黄金区）
        time_bonus = 0.15 if 0.40 <= ratio <= 0.65 else 0.0
        score = s + time_bonus
        if score > best_score:
            best_score = score
            cand = COVER_DIR / f"_cand_{int(movie_id)}_{os.getpid()}.jpg"
            try:
                if os.path.exists(cand):
                    os.unlink(cand)
                import shutil as _sh
                _sh.copyfile(outp, cand)
                best_cand = cand
            except Exception:
                pass
    # 清理本轮中间抽帧
    try:
        if outp.exists():
            outp.unlink()
    except OSError:
        pass
    if not best_cand:
        return None
    # 迁移最优候选到正式封面文件
    name = images.save_local_file(key, best_cand)
    try:
        best_cand.unlink()
    except OSError:
        pass
    if not name:
        return None
    if name:
        conn.execute(
            "UPDATE movies SET cover = ?, cover_source = 'video' WHERE id = ?",
            (name, int(movie_id)),
        )
    return name


def get_previews(conn: sqlite3.Connection, movie_id: int) -> List[str]:
    row = conn.execute("SELECT paths FROM movie_previews WHERE movie_id=?", (movie_id,)).fetchone()
    return _parsej(row["paths"]) if row and row["paths"] else []


def get_previews_meta(conn: sqlite3.Connection, movie_id: int) -> Tuple[List[str], str]:
    """返回 (路径列表, 生成时的密度档位 quality)。无记录时 quality 返回 'smart'。"""
    row = conn.execute(
        "SELECT paths, quality FROM movie_previews WHERE movie_id=?", (movie_id,)).fetchone()
    if not row or not row["paths"]:
        return [], (row["quality"] if row else "smart")
    return _parsej(row["paths"]), (row["quality"] or "smart")


def set_previews(conn: sqlite3.Connection, movie_id: int, paths: List[str],
                 quality: str = "smart") -> None:
    conn.execute(
        "INSERT INTO movie_previews(movie_id, paths, quality) VALUES(?, ?, ?) "
        "ON CONFLICT(movie_id) DO UPDATE SET paths=excluded.paths, quality=excluded.quality, "
        "created_at=datetime('now','localtime')",
        (movie_id, _j(paths), quality),
    )


def year_in_review(conn: sqlite3.Connection, year: int) -> Dict[str, Any]:
    """返回某一年度的观影回顾数据，用于「年度回顾」页面。

    聚合维度：
      - 年度观看总览（时长、影片数、次数、天数）
      - 最长连续观看天数（streak）
      - 月度热力图（每月观看次数/时长）
      - 最爱厂商 / 女优 / 类型（按当年观看计数）
      - 年度新增到库的影片数（按 added_at 年份）
      - 评分分布（当年观看影片的 rating 分桶）
      - 状态分布（当年已看/未看/想看）
    """
    y = int(year)
    start = f"{y}-01-01 00:00:00"
    end = f"{y}-12-31 23:59:59"

    # 年度观看总览
    summ = query_one(conn, """
        SELECT COALESCE(SUM(s.watched_sec),0) AS total_sec,
               COUNT(DISTINCT s.movie_id) AS movies,
               COUNT(*) AS sessions,
               COUNT(DISTINCT DATE(s.started_at)) AS days
        FROM watch_sessions s
        WHERE s.started_at >= ? AND s.started_at <= ?
    """, (start, end)) or {}
    total_sec = float(summ.get("total_sec") or 0)
    movies = int(summ.get("movies") or 0)
    sessions = int(summ.get("sessions") or 0)
    days = int(summ.get("days") or 0)

    # 最长连续观看天数（按观看日期序列计算）
    dates = [r["d"] for r in query_all(conn, """
        SELECT DISTINCT DATE(s.started_at) AS d
        FROM watch_sessions s
        WHERE s.started_at >= ? AND s.started_at <= ?
        ORDER BY d
    """, (start, end))]
    streak = 0
    if dates:
        streak = 1
        cur = 1
        from datetime import datetime as _dt
        for i in range(1, len(dates)):
            a = _dt.strptime(dates[i - 1], "%Y-%m-%d").date()
            b = _dt.strptime(dates[i], "%Y-%m-%d").date()
            if (b - a).days == 1:
                cur += 1
                streak = max(streak, cur)
            else:
                cur = 1
    longest_streak = streak

    # 月度热力图
    months = []
    for m in range(1, 13):
        mm = f"{y}-{m:02d}"
        r = query_one(conn, """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(s.watched_sec),0) AS sec
            FROM watch_sessions s
            WHERE s.started_at >= ? AND s.started_at < ?
        """, (f"{mm}-01 00:00:00", f"{y}-{m+1:02d}-01 00:00:00" if m < 12 else f"{y+1}-01-01 00:00:00"))
        months.append({
            "month": m,
            "count": int(r.get("cnt") or 0),
            "sec": float(r.get("sec") or 0),
        })

    # 最爱厂商 / 女优 / 类型（当年观看计数 top5）
    def top_by(sql, args):
        return [{"name": r["name"], "count": int(r["cnt"])} for r in query_all(conn, sql, args)]

    top_studios = top_by("""
        SELECT st.name AS name, COUNT(DISTINCT s.movie_id) AS cnt
        FROM watch_sessions s JOIN movies m ON m.id = s.movie_id
        LEFT JOIN studios st ON st.id = m.studio_id
        WHERE s.started_at >= ? AND s.started_at <= ? AND st.name IS NOT NULL
        GROUP BY st.id ORDER BY cnt DESC LIMIT 5
    """, (start, end))
    top_actresses = top_by("""
        SELECT a.name AS name, COUNT(DISTINCT s.movie_id) AS cnt
        FROM watch_sessions s JOIN movie_actress ma ON ma.movie_id = s.movie_id
        JOIN actresses a ON a.id = ma.actress_id
        WHERE s.started_at >= ? AND s.started_at <= ?
        GROUP BY a.id ORDER BY cnt DESC LIMIT 5
    """, (start, end))
    top_genres = top_by("""
        SELECT g.name AS name, COUNT(DISTINCT s.movie_id) AS cnt
        FROM watch_sessions s JOIN movie_genre mg ON mg.movie_id = s.movie_id
        JOIN genres g ON g.id = mg.genre_id
        WHERE s.started_at >= ? AND s.started_at <= ?
        GROUP BY g.id ORDER BY cnt DESC LIMIT 5
    """, (start, end))

    # 年度新增到库的影片数（按 created_at 年份）
    added = int(scalar(conn, """
        SELECT COUNT(*) FROM movies
        WHERE created_at >= ? AND created_at <= ?
    """, (start, end)) or 0)

    # 评分分布（当年观看影片的 rating 分桶 0/1/2/3/4/5）
    rating_rows = query_all(conn, """
        SELECT CAST(COALESCE(m.rating,0) AS INTEGER) AS bucket, COUNT(DISTINCT s.movie_id) AS cnt
        FROM watch_sessions s JOIN movies m ON m.id = s.movie_id
        WHERE s.started_at >= ? AND s.started_at <= ?
        GROUP BY bucket
    """, (start, end))
    rating_dist = {str(i): 0 for i in range(6)}
    for r in rating_rows:
        rating_dist[str(int(r["bucket"]))] = int(r["cnt"])

    # 状态分布（当年已看/未看/想看）
    status = query_one(conn, """
        SELECT
            SUM(CASE WHEN m.watched = 1 THEN 1 ELSE 0 END) AS watched,
            SUM(CASE WHEN m.watched = 0 THEN 1 ELSE 0 END) AS unwatched,
            SUM(CASE WHEN m.watchlist = 1 THEN 1 ELSE 0 END) AS watchlist
        FROM watch_sessions s JOIN movies m ON m.id = s.movie_id
        WHERE s.started_at >= ? AND s.started_at <= ?
    """, (start, end)) or {}
    status_dist = {
        "watched": int(status.get("watched") or 0),
        "unwatched": int(status.get("unwatched") or 0),
        "watchlist": int(status.get("watchlist") or 0),
    }

    # 年度最佳（当年观看中评分最高的几部）
    best = [{
        "id": r["id"], "code": r["code"], "title": r["title"],
        "cover": r["cover"], "rating": float(r["rating"] or 0),
    } for r in query_all(conn, """
        SELECT DISTINCT m.id, m.code, m.title, m.cover, m.rating
        FROM watch_sessions s JOIN movies m ON m.id = s.movie_id
        WHERE s.started_at >= ? AND s.started_at <= ? AND m.rating > 0
        ORDER BY m.rating DESC LIMIT 6
    """, (start, end))]

    return {
        "year": y,
        "summary": {
            "total_sec": total_sec,
            "movies": movies,
            "sessions": sessions,
            "days": days,
            "longest_streak": longest_streak,
            "added": added,
        },
        "months": months,
        "top_studios": top_studios,
        "top_actresses": top_actresses,
        "top_genres": top_genres,
        "rating_dist": rating_dist,
        "status_dist": status_dist,
        "best": best,
    }
