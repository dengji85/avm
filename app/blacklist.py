# -*- coding: utf-8 -*-
"""屏蔽 / 黑名单：按演员、标签、关键词或正则排除影片。

规则存在 ``blacklist_rules`` 表；命中结果用于：
  * 影片库列表 / 搜索 / 合集 / 智能清单（``store._build_where`` 统一追加排除）；
  * 推荐与相似候选（``store.recommend_movies`` / ``similar_candidates``）；
  * 订阅发现过滤（``subscription._evaluate_rows`` 额外给出 ``blacklist`` 原因）；
  * 「问库」/ AI 找片（走 ``store.search_movies``，自动继承排除）。
管理接口在 ``app/routers/blacklist.py``，界面在维护中心 →「屏蔽规则」。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .db import db, query_all, query_one

KINDS = ("actress", "tag", "keyword", "regex")
_MAX_PATTERN = 200
_MAX_RULES = 500


def _clean(s: Any) -> str:
    return str(s or "").strip()


def validate(kind: Any, pattern: Any) -> Tuple[str, str]:
    kind = _clean(kind)
    if kind not in KINDS:
        raise ValueError("不支持的规则类型：%s（可用：%s）" % (kind or "空", "/".join(KINDS)))
    pattern = _clean(pattern)
    if not pattern:
        raise ValueError("规则内容不能为空")
    if len(pattern) > _MAX_PATTERN:
        raise ValueError("规则内容过长（上限 %d 字符）" % _MAX_PATTERN)
    if kind == "regex":
        try:
            re.compile(pattern, re.I)
        except re.error as e:
            raise ValueError("正则有误：%s" % e)
    return kind, pattern


def list_rules() -> Dict[str, Any]:
    with db() as conn:
        rows = query_all(
            conn,
            "SELECT id, kind, pattern, note, enabled, created_at FROM blacklist_rules "
            "ORDER BY id DESC")
    for r in rows:
        r["enabled"] = bool(r.get("enabled"))
    return {"ok": True, "items": rows, "count": len(rows), "kinds": list(KINDS)}


def add_rule(kind: Any, pattern: Any, note: Any = "", enabled: bool = True) -> Dict[str, Any]:
    kind, pattern = validate(kind, pattern)
    with db() as conn:
        n = int(conn.execute("SELECT COUNT(*) FROM blacklist_rules").fetchone()[0])
        if n >= _MAX_RULES:
            raise ValueError("屏蔽规则已达上限（%d 条）" % _MAX_RULES)
        dup = conn.execute("SELECT id FROM blacklist_rules WHERE kind = ? AND pattern = ?",
                           (kind, pattern)).fetchone()
        if dup:
            raise ValueError("相同规则已存在")
        cur = conn.execute(
            "INSERT INTO blacklist_rules(kind, pattern, note, enabled) VALUES(?,?,?,?)",
            (kind, pattern, _clean(note)[:200], 1 if enabled else 0))
    return {"ok": True, "id": int(cur.lastrowid)}


def update_rule(rule_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    with db() as conn:
        row = query_one(conn, "SELECT * FROM blacklist_rules WHERE id = ?", (int(rule_id),))
        if not row:
            raise ValueError("规则不存在")
        kind = row["kind"]
        pattern = row["pattern"]
        if "kind" in payload or "pattern" in payload:
            kind, pattern = validate(payload.get("kind", kind), payload.get("pattern", pattern))
        note = _clean(payload.get("note", row.get("note") or ""))[:200]
        enabled = int(bool(payload.get("enabled", row.get("enabled"))))
        try:
            conn.execute(
                "UPDATE blacklist_rules SET kind = ?, pattern = ?, note = ?, enabled = ? "
                "WHERE id = ?", (kind, pattern, note, enabled, int(rule_id)))
        except Exception as e:  # noqa: BLE001 唯一约束等
            raise ValueError("规则更新失败：%s" % e)
    return {"ok": True}


def delete_rule(rule_id: int) -> Dict[str, Any]:
    with db() as conn:
        cur = conn.execute("DELETE FROM blacklist_rules WHERE id = ?", (int(rule_id),))
        if not cur.rowcount:
            raise ValueError("规则不存在")
    return {"ok": True}


# ------------------------------------------------------------------ 命中判断

def _load_rules(conn) -> List[Dict[str, Any]]:
    rows = query_all(conn, "SELECT kind, pattern FROM blacklist_rules WHERE enabled = 1")
    out: List[Dict[str, Any]] = []
    for r in rows:
        kind = str(r.get("kind") or "")
        pat = _clean(r.get("pattern"))
        if kind not in KINDS or not pat:
            continue
        item: Dict[str, Any] = {"kind": kind, "pattern": pat}
        if kind == "regex":
            try:
                item["re"] = re.compile(pat, re.I)
            except re.error:
                continue
        else:
            item["low"] = pat.casefold()
        out.append(item)
    return out


def load_active_rules(conn) -> List[Dict[str, Any]]:
    """预加载启用中的规则（供批量场景复用，如订阅发现过滤）。"""
    return _load_rules(conn)


def _match(rules: List[Dict[str, Any]], *, code: Any = "", title: Any = "",
           original_title: Any = "", plot: Any = "", folder: Any = "",
           actresses: Sequence[Any] = (), tags: Sequence[Any] = ()) -> Optional[str]:
    if not rules:
        return None
    act = [str(x or "") for x in actresses if str(x or "").strip()]
    tag = [str(x or "") for x in tags if str(x or "").strip()]
    low_act = [x.casefold() for x in act]
    low_tag = [x.casefold() for x in tag]
    hay = "\n".join([str(code or ""), str(title or ""), str(original_title or ""),
                     str(plot or ""), str(folder or ""), *act, *tag])
    low = hay.casefold()
    for r in rules:
        kind = r["kind"]
        if kind == "actress":
            if any(r["low"] in n for n in low_act):
                return r["pattern"]
        elif kind == "tag":
            if any(r["low"] in n for n in low_tag):
                return r["pattern"]
        elif kind == "keyword":
            if r["low"] and r["low"] in low:
                return r["pattern"]
        else:
            if r["re"].search(hay):
                return r["pattern"]
    return None


def blocked_map(conn) -> Dict[int, str]:
    """返回 {movie_id: 命中的规则内容}（只含命中屏蔽规则的影片）。"""
    rules = _load_rules(conn)
    if not rules:
        return {}
    movies = query_all(
        conn,
        "SELECT id, code, title, original_title, plot, folder FROM movies")
    acts: Dict[int, List[str]] = {}
    for r in query_all(conn, "SELECT ma.movie_id, a.name FROM movie_actress ma "
                             "JOIN actresses a ON a.id = ma.actress_id"):
        acts.setdefault(int(r["movie_id"]), []).append(str(r["name"] or ""))
    tags: Dict[int, List[str]] = {}
    for r in query_all(conn, "SELECT mt.movie_id, t.name FROM movie_tag mt "
                             "JOIN tags t ON t.id = mt.tag_id"):
        tags.setdefault(int(r["movie_id"]), []).append(str(r["name"] or ""))
    out: Dict[int, str] = {}
    for m in movies:
        mid = int(m["id"])
        hit = _match(rules, code=m.get("code"), title=m.get("title"),
                     original_title=m.get("original_title"), plot=m.get("plot"),
                     folder=m.get("folder"), actresses=acts.get(mid, ()),
                     tags=tags.get(mid, ()))
        if hit:
            out[mid] = hit
    return out


def blocked_ids(conn) -> set:
    return set(blocked_map(conn).keys())


def sql_filter(conn) -> Tuple[str, List[Any]]:
    """生成 ``m.id NOT IN (...)`` 片段（按 400 个一批分组，避开 SQLite 参数上限）。"""
    ids = sorted(blocked_ids(conn))
    if not ids:
        return "", []
    parts: List[str] = []
    args: List[Any] = []
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        parts.append("m.id NOT IN (%s)" % ",".join("?" for _ in chunk))
        args.extend(chunk)
    return " AND ".join(parts), args


def match_finding(rules: List[Dict[str, Any]], finding: Dict[str, Any]) -> Optional[str]:
    """订阅发现条目是否命中全局屏蔽规则（复用预加载的规则列表）。"""
    try:
        meta = json.loads(finding.get("meta_json") or "{}")
    except Exception:
        meta = {}
    acts = meta.get("actresses") or []
    tags = meta.get("tags") or []
    if isinstance(acts, str):
        acts = [acts]
    if isinstance(tags, str):
        tags = [tags]
    return _match(rules, code=finding.get("code"), title=finding.get("title"),
                  plot=finding.get("summary") or "", actresses=acts or (), tags=tags or ())
