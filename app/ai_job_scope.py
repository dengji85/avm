# -*- coding: utf-8 -*-
"""AI 批量任务的范围解析：把预设 / 筛选 / ids 转成影片 id 列表。

从 ``api.py`` 抽出来，供 AI 助手草稿（``ai_actions``）与 HTTP 接口共用，
避免「预览」和「真正提交」用两套筛选逻辑导致数量对不上。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

from . import meta_translate, subqc
from .db import db, query_all, query_one

#: 每种任务支持的范围预设：前端据此渲染下拉，后端只做白名单校验
SCOPES: Dict[str, List[str]] = {
    "translate": ["untranslated", "all_subtitled", "failed", "ids", "latest", "filters"],
    "plot": ["no_plot", "from_meta", "failed", "ids", "latest", "filters"],
    "tags": ["no_ai_tags", "ids", "latest", "filters"],
    "meta": ["no_translation", "stale", "ids", "latest", "filters"],
}


def parse_ids(raw: Any) -> List[int]:
    if isinstance(raw, str):
        raw = [s for s in raw.replace("，", ",").split(",") if s.strip()]
    out: List[int] = []
    for i in raw or []:
        s = str(i).strip()
        if s.isdigit():
            out.append(int(s))
    return out


def filter_clauses(filters: Dict[str, Any]) -> Tuple[List[str], List[Any]]:
    """把前端筛选条件翻成 SQL 片段（只支持媒体库常用的那几项）。"""
    clauses: List[str] = []
    args: List[Any] = []
    f = filters or {}
    if f.get("genre"):
        clauses.append("EXISTS(SELECT 1 FROM movie_genre mg JOIN genres g ON g.id=mg.genre_id "
                       "WHERE mg.movie_id=m.id AND g.name=?)")
        args.append(str(f["genre"]))
    if f.get("actress"):
        clauses.append("EXISTS(SELECT 1 FROM movie_actress ma JOIN actresses a "
                       "ON a.id=ma.actress_id WHERE ma.movie_id=m.id AND a.name=?)")
        args.append(str(f["actress"]))
    if f.get("studio"):
        clauses.append("EXISTS(SELECT 1 FROM studios st WHERE st.id=m.studio_id AND st.name=?)")
        args.append(str(f["studio"]))
    if f.get("series"):
        clauses.append("EXISTS(SELECT 1 FROM series se WHERE se.id=m.series_id AND se.name=?)")
        args.append(str(f["series"]))
    if f.get("year"):
        clauses.append("m.year = ?")
        args.append(int(f["year"]))
    if f.get("q"):
        clauses.append("(m.code LIKE ? OR m.title LIKE ?)")
        like = "%" + str(f["q"]) + "%"
        args.extend([like, like])
    return clauses, args


def scope_ids(kind: str, payload: Dict[str, Any]) -> List[int]:
    """按范围预设解析出影片 id 列表（批量任务预览 / 提交共用）。"""
    scope = str(payload.get("scope") or "").strip()
    if not scope:
        # 兼容老请求体：{ids} 或 {latest}
        scope = "ids" if (payload.get("ids") or payload.get("latest")) else ""
    if scope not in SCOPES.get(kind, []):
        raise ValueError("不支持的范围：%s（可用：%s）"
                         % (scope or "空", "/".join(SCOPES.get(kind, []))))

    target = str(payload.get("target") or "zh-Hans")
    if kind == "meta" and target not in meta_translate.TARGETS:
        raise ValueError("不支持的目标语言：%s（可用：%s）"
                         % (target, "/".join(meta_translate.TARGETS)))

    ids = parse_ids(payload.get("ids"))
    if ids:
        return ids[:500]
    if scope == "ids":
        return []

    clauses: List[str] = []
    args: List[Any] = []

    if scope == "failed":
        from_batch = str(payload.get("from_batch") or "").strip()
        with db() as conn:
            if not from_batch:
                last = query_one(
                    conn,
                    "SELECT id FROM ai_batches WHERE kind=? ORDER BY created_at DESC, "
                    "rowid DESC LIMIT 1", (kind,))
                if not last:
                    return []
                from_batch = last["id"]
            rows = query_all(
                conn,
                "SELECT DISTINCT movie_id FROM ai_jobs WHERE batch_id=? AND status IN "
                "('failed','skipped','cancelled')", (from_batch,))
        return [int(r["movie_id"]) for r in rows][:500]

    if kind == "translate" and scope in ("untranslated", "all_subtitled"):
        clauses.append("(m.embed_sub=1 OR EXISTS(SELECT 1 FROM movie_subtitles s "
                       "WHERE s.movie_id=m.id))")
        if scope == "untranslated":
            # 旧数据里在线/本地字幕写的是「简体中文」这类展示名，AI 译文写
            # zh-Hans；只比 target 会把已有中文字幕的片误判成未翻译。
            langs = subqc.lang_equivalents(target)
            clauses.append("NOT EXISTS(SELECT 1 FROM movie_subtitles s2 "
                           "WHERE s2.movie_id=m.id AND s2.lang IN (%s))"
                           % ",".join("?" for _ in langs))
            args.extend(langs)
    elif kind == "plot":
        if scope == "no_plot":
            clauses.append("COALESCE(TRIM(m.plot), '') = ''")
        elif scope == "from_meta":
            clauses.append("m.plot_source = 'ai-meta'")
    elif kind == "tags":
        if scope == "no_ai_tags":
            clauses.append("COALESCE(TRIM(m.tags_ai), '') IN ('', '[]')")
    elif kind == "meta":
        if scope == "no_translation":
            # 有标题 / 简介、并且还没有该目标语言的缓存记录（已同语言的也记缓存，
            # 所以不会反复被选中；改了源文本的旧缓存按「已翻译」算，需 force 重译）
            clauses.append("(COALESCE(TRIM(m.title), '') <> '' OR "
                           "COALESCE(TRIM(m.plot), '') <> '')")
            clauses.append("NOT EXISTS(SELECT 1 FROM movie_translations t "
                           "WHERE t.movie_id = m.id AND t.lang = ?)")
            args.append(target)
        elif scope == "stale":
            # 未翻译 + 原文改过（旧缓存哈希对不上）：逐片比对哈希在 Python 侧做
            clauses.append("(COALESCE(TRIM(m.title), '') <> '' OR "
                           "COALESCE(TRIM(m.plot), '') <> '')")

    f_clauses, f_args = filter_clauses(payload.get("filters") or {})
    clauses.extend(f_clauses)
    args.extend(f_args)

    limit = payload.get("limit")
    try:
        n = int(limit or 200)
    except (TypeError, ValueError):
        n = 200
    n = max(1, min(500, n))

    # 归档影片已从正常视图隐藏，批量任务也不该再选中它们：没有文件，
    # 翻译 / 简介跑起来只会失败，白白消耗额度。
    clauses.append("COALESCE(m.archived_at,'') = ''")

    with db() as conn:
        if kind == "meta" and scope == "stale":
            sql = "SELECT m.id, m.title, m.original_title, m.plot FROM movies m"
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY m.id DESC LIMIT ?"
            # 先多取一批候选再按源文本哈希过滤，避免刚改过标题的旧片被 LIMIT 截掉
            rows = query_all(conn, sql, tuple(args) + (max(n * 4, 2000),))
            return meta_translate.stale_ids(conn, rows, target)[:n]
        sql = "SELECT m.id FROM movies m"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY m.id DESC LIMIT ?"
        rows = query_all(conn, sql, tuple(args) + (n,))
    return [int(r["id"]) for r in rows]
