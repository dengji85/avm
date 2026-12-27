# -*- coding: utf-8 -*-
"""内置 agent 的工具注册表。

`agent.py` 只负责「模型 → 工具 → 结果回灌」的循环；工具定义与实现放在这里，
避免循环逻辑被十几个工具淹没。所有工具都遵守同一条边界：

* L0 只读：查库、查设置、测正则；
* L1 草稿：只创建 ``ai_actions`` 待确认记录，不改业务数据；
* 应用 / 撤销不在 tool 清单里，只能由前端按钮调用独立接口。
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from . import (ai_actions, ai_jobs, ai_library, config, config_meta, dedupe, jobs,
               poster_job, regex_safety, scrape_diag, store, subscription,
               subscription_job, subscription_probe_job, tag_job, tag_rules,
               vocab, websearch)
from .db import query_all

_DETAIL_KEYS = ("id", "code", "title", "original_title", "plot", "release_date", "year",
                "runtime", "rating", "studio", "series", "director", "actresses", "genres",
                "tags", "watched", "play_count", "resolution")

_CARD_KEYS = ("id", "code", "title", "release_date", "year", "runtime", "rating",
              "actresses", "genres", "tags", "watched")


def card(m: Dict[str, Any]) -> Dict[str, Any]:
    """返回给模型 / 前端的紧凑影片卡片（不含封面路径、文件列表）。"""
    return {k: m.get(k) for k in _CARD_KEYS if m.get(k) not in (None, "", [])}


def detail(m: Dict[str, Any]) -> Dict[str, Any]:
    return {k: m.get(k) for k in _DETAIL_KEYS if m.get(k) not in (None, "", [])}


# ------------------------------------------------------------------ 只读工具

def _tool_web(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """联网查资料：搜索 + 抓正文，交给模型汇总（结论必须带来源）。"""
    query = str(args.get("query") or "").strip()
    if not query:
        return {"error": "query 为空"}
    try:
        return websearch.lookup(ctx.get("cfg"), query, limit=int(args.get("limit") or 3))
    except Exception as e:                        # noqa: BLE001 错误信息直接给模型转述给用户
        return {"error": str(e)[:200]}


def _tool_search(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    params: Dict[str, Any] = {
        "page_size": max(1, min(20, int(args.get("page_size") or 8))),
        "sort": str(args.get("sort") or "added_desc"),
    }
    for key in ("q", "genres", "tags", "like", "flags"):
        val = args.get(key)
        if val:
            params[key] = val if isinstance(val, (list, tuple)) else [val]
    for key in ("actress", "studio", "series"):
        if args.get(key):
            params[key] = str(args[key])
    for key in ("actress_age_min", "actress_age_max", "year_min", "year_max"):
        if args.get(key):
            params[key] = int(args[key])
    if args.get("min_rating"):
        params["min_rating"] = float(args["min_rating"])

    res = ai_library.execute_spec(conn, {"kind": "search", "params": params})
    items = [card(m) for m in (res.get("items") or [])]
    return {
        "count": len(items),
        "understood_as": res.get("note") or "",
        "items": items,
        "hint": "" if items else "0 条。换同义词或去掉部分条件再试，不要重复同样的查询。",
    }


def _tool_detail(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    key = str(args.get("code_or_id") or "").strip()
    if not key:
        return {"found": False, "error": "code_or_id 为空"}
    mid = int(key) if key.isdigit() else 0
    if not mid:
        res = store.search_movies(conn, {"q": [key], "page_size": 1})
        items = res.get("items") or []
        if not items:
            return {"found": False, "error": "没有匹配的影片"}
        mid = int(items[0]["id"])
    m = store.movie_detail(conn, mid)
    if not m:
        return {"found": False, "error": "该 id 不存在"}
    return {"found": True, "movie": detail(m)}


def _tool_stats(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(args.get("kind") or "health")
    if kind not in ("taste", "watch_stats", "health", "recent", "recommend"):
        return {"error": "kind 只能是 taste/watch_stats/health/recent/recommend"}
    params: Dict[str, Any] = {}
    if kind in ("recent", "recommend"):
        params["limit"] = max(1, min(24, int(args.get("limit") or 8)))
    if kind == "taste" and args.get("year"):
        params["year"] = int(args["year"])
    res = ai_library.execute_spec(conn, {"kind": kind, "params": params})
    return {
        "kind": res.get("kind"),
        "rows": res.get("rows") or [],
        "items": [card(m) for m in (res.get("items") or [])],
    }


def _tool_vocab(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    return {"vocab": vocab.block(conn)}


def _tool_settings_search(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    cfg = config.load_config(refresh=True)
    fields = config_meta.search(
        cfg,
        query=str(args.get("query") or ""),
        section=str(args.get("section") or ""),
        limit=int(args.get("limit") or 20),
    )
    return {"count": len(fields), "fields": fields}


def _tool_settings_read(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    raw = args.get("paths")
    paths = raw if isinstance(raw, list) else [raw] if raw else []
    cfg = config.load_config(refresh=True)
    try:
        fields = config_meta.read(cfg, paths)
    except ValueError as exc:
        return {"error": str(exc)}
    return {"fields": fields}


def _tool_tag_rules_list(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    cfg = config.load_config(refresh=True)
    return {"rules": tag_rules.describe_rules(cfg),
            "hint": "要修改某条规则时，先 regex_test 验证候选，再 tag_rules_plan 生成草稿；只列规则不算完成。"}


def _tool_subscription_rules_list(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    target_id = args.get("target_id")
    return {"rules": subscription.list_rules(
        conn, int(target_id) if target_id not in (None, "") else None)}


def _expect_match(raw: Any) -> Optional[bool]:
    if isinstance(raw, bool):
        return raw
    text = str(raw or "").strip().lower()
    if text in ("match", "hit", "yes", "1", "true"):
        return True
    if text in ("no_match", "miss", "no", "0", "false"):
        return False
    return None


def _tool_regex_test(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    # 单轮最多测试 5 次；MCP 的 ctx 没有这个计数，不受影响
    if "regex_tests" in ctx:
        if int(ctx.get("regex_tests") or 0) >= 5:
            return {"error": "单轮最多测试 5 次正则；先确认已有候选与样例"}
        ctx["regex_tests"] = int(ctx.get("regex_tests") or 0) + 1
    raw_patterns = args.get("patterns")
    patterns = ([str(p) for p in raw_patterns if str(p or "").strip()]
                if isinstance(raw_patterns, list) else [])
    if not patterns:
        patterns = [str(args.get("pattern") or "")]
    cases = args.get("cases")
    if not isinstance(cases, list):
        cases = []
    if not cases:
        samples = args.get("samples")
        samples = samples if isinstance(samples, list) else ([samples] if samples else [])
        cases = [{"name": str(s)} for s in samples]
    normalized = [c for c in cases
                  if isinstance(c, dict) and str(c.get("name") or "").strip()]
    names = [str(c.get("name") or "") for c in normalized]
    expects = [_expect_match(c.get("expect")) for c in normalized]

    candidates: List[Dict[str, Any]] = []
    for pattern in patterns[:3]:
        res = regex_safety.test_pattern(
            pattern, names, flags=str(args.get("flags") or "i"))
        passed = failed = 0
        for idx, item in enumerate(res.get("results") or []):
            expected = expects[idx] if idx < len(expects) else None
            item["expect"] = expected
            if expected is None:
                item["verdict"] = "unknown"
            elif bool(item.get("matched")) == expected:
                item["verdict"] = "pass"
                passed += 1
            else:
                item["verdict"] = "fail"
                failed += 1
        candidates.append({
            **res,
            "pattern": pattern,
            "passed": passed,
            "failed": failed,
        })
    return {"candidates": candidates, "count": len(candidates),
            "hint": "候选通过后，把胜出的 patterns / cases 传给 tag_rules_plan 生成草稿。"}


def _tool_task_status(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """汇总后台任务状态；默认只看运行中的任务。"""
    selected = args.get("kinds")
    wanted = {str(k) for k in selected} if isinstance(selected, list) else set()
    only_running = bool(args.get("running_only", True))
    items: List[Dict[str, Any]] = []

    def add(kind: str, label: str, state: Dict[str, Any], link: Dict[str, Any]) -> None:
        if wanted and kind not in wanted:
            return
        running = bool(state.get("running"))
        if only_running and not running:
            return
        total = int(state.get("total") or 0)
        done = int(state.get("done") or 0)
        percent = state.get("percent")
        if percent is None:
            percent = round(done / total * 100, 1) if total else (100.0 if not running else 0.0)
        items.append({
            "kind": kind, "label": label, "running": running,
            "cancelable": running and not bool(state.get("cancel") or state.get("cancelled")),
            "total": total, "done": done, "percent": percent,
            "message": str(state.get("message") or ""),
            "started_at": state.get("started_at") or 0,
            "finished_at": state.get("finished_at") or state.get("ended_at") or 0,
            "link": link,
        })

    maint = {"label": "去维护中心", "view": "maintenance", "tab": "overview"}
    ai_link = {"label": "去 AI 中心 → 批量任务", "view": "ai", "section": "jobs"}
    add("scan", "媒体库扫描", jobs.SCAN.snapshot(), maint)
    add("scrape", "刮削", jobs.SCRAPE.snapshot(), maint)
    add("actress_fetch", "女优资料抓取", jobs.ACTRESS_FETCH.snapshot(), maint)
    add("nfo_export", "NFO 导出", jobs.NFO_EXPORT.snapshot(), maint)
    add("subscription_scan", "订阅扫描", subscription_job.state(), maint)
    add("subscription_probe", "订阅资源探测", subscription_probe_job.state(), maint)
    add("tag_rebuild", "整库标签重算", tag_job.state(), maint)
    add("poster", "批量竖版海报", poster_job.state(), maint)
    ai_state = ai_jobs.status()
    add("ai_batch", "AI 批量任务", ai_state, ai_link)
    links: List[Dict[str, Any]] = [maint]
    for item in items:
        link = item.get("link")
        if isinstance(link, dict) and link not in links:
            links.append(link)
    return {
        "running": sum(1 for i in items if i["running"]),
        "items": items,
        "links": links,
        "hint": "" if items else "当前没有运行中的任务",
    }


def _tool_ai_actions_list(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    return {"actions": ai_actions.list_actions(
        limit=int(args.get("limit") or 20),
        status=str(args.get("status") or ""))}


def _tool_scrape_diagnostics(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """最近刮削失败的逐源诊断；只读，不触发重试。"""
    limit = max(1, min(50, int(args.get("limit") or 10)))
    where = ["status <> 'ok'"]
    params: List[Any] = []
    if args.get("movie_id"):
        where.append("movie_id = ?")
        params.append(int(args["movie_id"]))
    if str(args.get("code") or "").strip():
        where.append("UPPER(code) = ?")
        params.append(str(args["code"]).strip().upper())
    rows = query_all(
        conn,
        "SELECT * FROM scrape_logs WHERE " + " AND ".join(where) +
        " ORDER BY started_at DESC LIMIT ?", tuple(params) + (limit,))
    skips = {str(r.get("code") or "").upper()
             for r in query_all(conn, "SELECT code FROM scrape_skip")}
    items: List[Dict[str, Any]] = []
    for row in rows:
        code = str(row.get("code") or "").upper()
        diag = scrape_diag.diagnose(row.get("detail"))
        items.append({
            "code": row.get("code") or "",
            "movie_id": row.get("movie_id"),
            "file_name": str(row.get("file_path") or "").replace("\\", "/").rsplit("/", 1)[-1],
            "provider": row.get("provider") or "",
            "reason": row.get("reason") or "",
            "ts": row.get("started_at") or "",
            "skipped": code in skips,
            "diagnosis": diag,
        })
    groups = scrape_diag.group_failures([i["diagnosis"] for i in items])
    return {
        "total": len(items),
        "groups": groups,
        "items": items,
        "links": [{"label": "去维护中心 → 刮削失败", "view": "maintenance", "tab": "failures"}],
    }


def _tool_movie_versions(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """单片多版本对比（只读）；删除仍由详情页的确认流程处理。"""
    key = str(args.get("code_or_id") or "").strip()
    if not key:
        return {"found": False, "error": "code_or_id 为空"}
    mid = int(key) if key.isdigit() else 0
    if not mid:
        res = store.search_movies(conn, {"q": [key], "page_size": 1})
        items = res.get("items") or []
        if not items:
            return {"found": False, "error": "没有匹配的影片"}
        mid = int(items[0]["id"])
    res = dedupe.movie_versions(conn, mid)
    if not res:
        return {"found": False, "error": "该 id 不存在"}
    files = []
    for f in res.get("files") or []:
        if f.get("kind") == "online":
            continue
        files.append({k: f.get(k) for k in (
            "id", "filename", "size", "resolution", "labels", "is_original",
            "missing", "part", "kind") if f.get(k) not in (None, "", [])})
    return {
        "found": True,
        "movie_id": res.get("movie_id"),
        "code": res.get("code") or "",
        "title": res.get("title") or "",
        "files": files,
        "recommended_file_id": res.get("recommended_file_id") or 0,
        "has_original": bool(res.get("has_original")),
        "links": [{"label": "打开影片详情", "view": "detail",
                   "movie_id": res.get("movie_id")}],
    }


# ------------------------------------------------------------------ 草稿工具

def _action_result(action: Dict[str, Any]) -> Dict[str, Any]:
    """模型只看到摘要；完整 action（含 nonce）由 _exec_tool 放进 step 给前端。"""
    out = {
        "ok": True,
        "draft": True,
        "applied": False,
        "change_id": action.get("change_id"),
        "title": action.get("title") or "",
        "diff_count": len(action.get("diff") or []),
        "warnings": action.get("warnings") or [],
        "requires_restart": bool(action.get("requires_restart")),
        "action": action,
    }
    # 把影响面数量直接回给模型：否则它容易在总结里编造「0 部」
    meta = action.get("meta") if isinstance(action.get("meta"), dict) else {}
    preview = meta.get("preview") if isinstance(meta.get("preview"), dict) else {}
    if preview.get("count") is not None:
        out["count"] = preview.get("count")
    if preview.get("scope"):
        out["scope"] = preview.get("scope")
    return out


def _tool_settings_plan(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    patch = args.get("patch")
    if not isinstance(patch, dict) or not patch:
        return {"error": "patch 必须是非空对象"}
    try:
        action = ai_actions.plan_settings(
            patch, str(args.get("reason") or ""), session_id=ctx.get("session_id") or "")
    except Exception as exc:  # noqa: BLE001 让模型转述中文原因
        return {"error": str(exc)[:300]}
    return _action_result(action)


def _tool_tag_rules_plan(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    patch = args.get("patch")
    if not isinstance(patch, dict) or not patch:
        return {"error": "patch 必须是非空对象"}
    samples = args.get("samples")
    samples = [str(s) for s in samples] if isinstance(samples, list) else []
    cases = args.get("cases")
    cases = [c for c in cases if isinstance(c, dict)] if isinstance(cases, list) else []
    try:
        action = ai_actions.plan_tag_rules(
            str(args.get("rule_id") or ""), patch, samples,
            str(args.get("reason") or ""), session_id=ctx.get("session_id") or "",
            cases=cases)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:300]}
    return _action_result(action)


def _tool_subscription_rule_plan(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    rule = args.get("rule")
    if not isinstance(rule, dict) or not rule:
        return {"error": "rule 必须是非空对象"}
    rule_id = args.get("rule_id")
    try:
        action = ai_actions.plan_subscription_rule(
            int(rule_id) if rule_id not in (None, "") else None,
            rule, str(args.get("reason") or ""), session_id=ctx.get("session_id") or "")
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:300]}
    return _action_result(action)


def _tool_ai_job_plan(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(args.get("kind") or "").strip()
    scope = str(args.get("scope") or "").strip()
    if not kind or not scope:
        return {"error": "kind / scope 不能为空"}
    try:
        action = ai_actions.plan_ai_job(
            kind, scope,
            filters=args.get("filters") if isinstance(args.get("filters"), dict) else {},
            limit=int(args.get("limit") or 200),
            target=str(args.get("target") or "zh-Hans"),
            ids=args.get("ids") if isinstance(args.get("ids"), list) else [],
            from_batch=str(args.get("from_batch") or ""),
            budget=int(args.get("budget") or 0),
            concurrency=int(args.get("concurrency") or 0),
            force=bool(args.get("force")),
            reason=str(args.get("reason") or ""),
            session_id=ctx.get("session_id") or "")
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:300]}
    return _action_result(action)


def _tool_scrape_plan(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    scope = str(args.get("scope") or "missing").strip()
    try:
        action = ai_actions.plan_scrape(
            scope, str(args.get("reason") or ""), session_id=ctx.get("session_id") or "")
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:300]}
    return _action_result(action)


def _tool_poster_plan(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    scope = str(args.get("scope") or "missing").strip()
    try:
        action = ai_actions.plan_poster(
            scope, str(args.get("reason") or ""), session_id=ctx.get("session_id") or "")
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:300]}
    return _action_result(action)


def _tool_nfo_plan(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    scope = str(args.get("scope") or "scraped").strip()
    try:
        action = ai_actions.plan_nfo(
            scope, str(args.get("reason") or ""), session_id=ctx.get("session_id") or "")
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:300]}
    return _action_result(action)


def _tool_tag_rebuild_plan(conn, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    try:
        action = ai_actions.plan_tag_rebuild(
            str(args.get("reason") or ""), session_id=ctx.get("session_id") or "")
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:300]}
    return _action_result(action)


# ------------------------------------------------------------------ 注册表

TOOLS: List[Dict[str, Any]] = [
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "search_movies",
                "description": "在本地影片库按条件检索影片（只读、不联网）",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "q": {"type": "array", "items": {"type": "string"},
                              "description": "关键词：番号/标题/简介/导演/女优名"},
                        "genres": {"type": "array", "items": {"type": "string"},
                                   "description": "类型名，用库字典里的原文"},
                        "tags": {"type": "array", "items": {"type": "string"},
                                 "description": "标签名，用库字典里的原文"},
                        "actress": {"type": "string"},
                        "studio": {"type": "string"},
                        "series": {"type": "string"},
                        "like": {"type": "array", "items": {"type": "string"},
                                 "description": "题材词模糊匹配（字典里没有对应写法时用）"},
                        "actress_age_min": {"type": "integer", "description": "女优年龄下限（按发行年）"},
                        "actress_age_max": {"type": "integer", "description": "女优年龄上限"},
                        "year_min": {"type": "integer"},
                        "year_max": {"type": "integer"},
                        "min_rating": {"type": "number"},
                        "flags": {"type": "array", "items": {"type": "string"}},
                        "sort": {"type": "string"},
                        "page_size": {"type": "integer"},
                    },
                },
            },
        },
        "fn": _tool_search,
        "label": "检索",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "movie_detail",
                "description": "按番号或库内 id 取一部影片的完整资料",
                "parameters": {
                    "type": "object",
                    "properties": {"code_or_id": {"type": "string"}},
                    "required": ["code_or_id"],
                },
            },
        },
        "fn": _tool_detail,
        "label": "影片资料",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "library_stats",
                "description": "整库统计：口味画像 / 观看统计 / 库健康 / 最近入库 / 推荐",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string",
                                 "enum": ["taste", "watch_stats", "health", "recent", "recommend"]},
                        "limit": {"type": "integer"},
                        "year": {"type": "integer"},
                    },
                    "required": ["kind"],
                },
            },
        },
        "fn": _tool_stats,
        "label": "统计",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "library_vocab",
                "description": "库字典：真实存在的类型/标签/片商/系列/女优（含数量）",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        "fn": _tool_vocab,
        "label": "库字典",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "web_lookup",
                "description": "联网搜索并抓取网页正文（需要用户已配置搜索后端）。"
                               "用于：库里没有的元数据、用户要求「查一下/搜一下」、"
                               "需要剧情简介或口碑等库内没有的信息。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string",
                                  "description": "搜索词：番号 + 关键词效果最好，如 IPX-123 简介"},
                        "limit": {"type": "integer", "description": "要抓几个网页，默认 3"},
                    },
                    "required": ["query"],
                },
            },
        },
        "fn": _tool_web,
        "label": "联网查询",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "settings_search",
                "description": "搜索可被助手修改的设置项。返回路径、中文名、说明、类型、"
                               "当前值（密钥不会出现）。修改前先用它确认准确的键名。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "关键词，如「置信度」「订阅 定时」「4K」"},
                        "section": {"type": "string", "description": "限定分区，如 tags / subscription / ai"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["query"],
                },
            },
        },
        "fn": _tool_settings_search,
        "label": "查设置",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "settings_read",
                "description": "读取指定设置项的当前值；只能读白名单里的非密钥项。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "paths": {"type": "array", "items": {"type": "string"},
                                  "description": "设置路径，如 tags.min_confidence"},
                    },
                    "required": ["paths"],
                },
            },
        },
        "fn": _tool_settings_read,
        "label": "读设置",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "settings_plan",
                "description": "生成设置修改草稿。只创建待确认记录，不会立即修改配置；"
                               "应用由用户在界面上点击。支持标量 / 枚举 / 数字。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "patch": {"type": "object",
                                  "description": "嵌套配置片段，如 {\"tags\":{\"min_confidence\":50}}"},
                        "reason": {"type": "string", "description": "一句中文，解释为什么改"},
                    },
                    "required": ["patch", "reason"],
                },
            },
        },
        "fn": _tool_settings_plan,
        "label": "设置草稿",
        "risk": "draft",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "tag_rules_list",
                "description": "列出文件名标签内置规则：id、标签、当前正则、置信度、开关。"
                               "改正则前先看这条清单，不要凭记忆猜 rule_id。",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        "fn": _tool_tag_rules_list,
        "label": "标签规则",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "subscription_rules_list",
                "description": "列出现有订阅规则（全局 + 指定目标），修改前先用它拿 rule_id。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "integer", "description": "只看某个订阅目标的规则"},
                    },
                },
            },
        },
        "fn": _tool_subscription_rules_list,
        "label": "订阅规则",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "regex_test",
                "description": "用真实文件名测试 1–3 个候选正则：返回逐样例命中、"
                               "是否符合 expect（match / no_match）、分组与耗时，"
                               "并检查明显的 ReDoS 风险。先用正例和反例筛选候选。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "patterns": {"type": "array", "items": {"type": "string"},
                                     "description": "候选正则，最多 3 个"},
                        "cases": {"type": "array",
                                  "items": {"type": "object",
                                            "properties": {
                                                "name": {"type": "string"},
                                                "expect": {"type": "string",
                                                           "enum": ["match", "no_match"]},
                                            },
                                            "required": ["name"]},
                                  "description": "文件名与预期；正例 match，反例 no_match"},
                        "pattern": {"type": "string", "description": "兼容单候选"},
                        "samples": {"type": "array", "items": {"type": "string"},
                                    "description": "兼容无预期样例"},
                        "flags": {"type": "string", "description": "默认 i（忽略大小写）"},
                    },
                },
            },
        },
        "fn": _tool_regex_test,
        "label": "正则测试",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "tag_rules_plan",
                "description": "生成文件名标签规则修改草稿。先用 regex_test 筛选候选，"
                               "再传入 cases（正例 / 反例）让服务端用真实规则引擎复测；不会立即保存。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "rule_id": {"type": "string", "description": "内置规则 id，如 uhd4k / sub_cn / ltx_ai"},
                        "patch": {"type": "object",
                                  "description": "可改 enabled / tag / confidence / pattern / group"},
                        "samples": {"type": "array", "items": {"type": "string"},
                                    "description": "兼容无预期样例"},
                        "cases": {"type": "array",
                                  "items": {"type": "object",
                                            "properties": {
                                                "name": {"type": "string"},
                                                "expect": {"type": "string",
                                                           "enum": ["match", "no_match"]},
                                            },
                                            "required": ["name"]},
                                  "description": "文件名与预期；正例 match，反例 no_match"},
                        "reason": {"type": "string"},
                    },
                    "required": ["rule_id", "patch", "reason"],
                },
            },
        },
        "fn": _tool_tag_rules_plan,
        "label": "标签规则草稿",
        "risk": "draft",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "subscription_rule_plan",
                "description": "生成订阅规则草稿（新增或修改）。会先用现有发现数据预览"
                               "可见 / 被挡数量与前几条样例；不会立即保存。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "rule_id": {"type": "integer", "description": "修改已有规则时传入；新增不传"},
                        "rule": {"type": "object",
                                 "description": "如 {\"rule_type\":\"exclude_co_star\",\"value\":\"\"}；"
                                                "可带 target_id / enabled"},
                        "reason": {"type": "string"},
                    },
                    "required": ["rule", "reason"],
                },
            },
        },
        "fn": _tool_subscription_rule_plan,
        "label": "订阅规则草稿",
        "risk": "draft",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "task_status",
                "description": "查看后台任务：扫描 / 刮削 / 订阅扫描 / 订阅探测 / 标签重算 / "
                               "AI 批次 / 海报任务。默认只返回运行中的任务与进度。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "kinds": {"type": "array", "items": {"type": "string"},
                                  "description": "scan / scrape / subscription_scan / "
                                                 "subscription_probe / tag_rebuild / poster / ai_batch"},
                        "running_only": {"type": "boolean", "description": "默认 true"},
                    },
                },
            },
        },
        "fn": _tool_task_status,
        "label": "任务状态",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "scrape_diagnostics",
                "description": "查最近刮削失败的原因：逐源诊断、建议动作、是否已被稳定跳过。只读。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "movie_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                },
            },
        },
        "fn": _tool_scrape_diagnostics,
        "label": "刮削诊断",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "ai_actions_list",
                "description": "查看助手最近生成 / 已应用 / 已撤销的变更记录（只读）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string",
                                   "description": "pending / applied / reverted / cancelled / expired"},
                        "limit": {"type": "integer"},
                    },
                },
            },
        },
        "fn": _tool_ai_actions_list,
        "label": "变更记录",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "movie_versions",
                "description": "对比一部影片的多个本地版本：分辨率、字幕、原版标记、"
                               "推荐保留项。只读；删除仍走详情页确认。",
                "parameters": {
                    "type": "object",
                    "properties": {"code_or_id": {"type": "string"}},
                    "required": ["code_or_id"],
                },
            },
        },
        "fn": _tool_movie_versions,
        "label": "版本对比",
        "risk": "read",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "ai_job_plan",
                "description": "生成 AI 批量任务草稿：字幕翻译 / 剧情简介 / AI 标签 / 元数据翻译。"
                               "先估算命中数量、样例、预计字符与预算，不会立即提交。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["translate", "plot", "tags", "meta"]},
                        "scope": {"type": "string",
                                  "description": "translate: untranslated/all_subtitled/failed/ids/latest/filters；"
                                                 "plot: no_plot/from_meta/failed/ids/latest/filters；"
                                                 "tags: no_ai_tags/ids/latest/filters；"
                                                 "meta: no_translation/stale/ids/latest/filters"},
                        "filters": {"type": "object"},
                        "limit": {"type": "integer"},
                        "target": {"type": "string"},
                        "force": {"type": "boolean",
                                  "description": "meta 任务强制重译（忽略已有译文，含同语言）"},
                        "ids": {"type": "array", "items": {"type": "integer"}},
                        "from_batch": {"type": "string"},
                        "budget": {"type": "integer"},
                        "concurrency": {"type": "integer"},
                        "reason": {"type": "string"},
                    },
                    "required": ["kind", "scope", "reason"],
                },
            },
        },
        "fn": _tool_ai_job_plan,
        "label": "批量任务草稿",
        "risk": "draft",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "scrape_plan",
                "description": "生成批量刮削 / 补封面草稿：先预览要处理多少部与样例，"
                               "不会立即启动任务。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scope": {"type": "string", "enum": ["missing", "nocover", "retry"],
                                  "description": "missing=还没刮过的；nocover=没封面的；"
                                                 "retry=重试之前稳定失败、被跳过的"},
                        "reason": {"type": "string"},
                    },
                    "required": ["scope", "reason"],
                },
            },
        },
        "fn": _tool_scrape_plan,
        "label": "刮削草稿",
        "risk": "draft",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "poster_plan",
                "description": "生成批量竖版海报草稿：先预览要处理多少部与样例，"
                               "不会立即启动任务。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scope": {"type": "string", "enum": ["missing", "all", "upgrade"],
                                  "description": "missing=还没有竖版海报的；all=全部重新生成；"
                                                 "upgrade=尝试 DMM 官方竖版"},
                        "reason": {"type": "string"},
                    },
                    "required": ["scope", "reason"],
                },
            },
        },
        "fn": _tool_poster_plan,
        "label": "海报草稿",
        "risk": "draft",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "nfo_plan",
                "description": "生成批量 NFO 导出草稿：先预览要导出多少部与样例，"
                               "不会立即写盘。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scope": {"type": "string", "enum": ["scraped", "all"],
                                  "description": "scraped=只导出已刮削的；all=全部并覆盖已有 NFO"},
                        "reason": {"type": "string"},
                    },
                    "required": ["scope", "reason"],
                },
            },
        },
        "fn": _tool_nfo_plan,
        "label": "NFO 导出草稿",
        "risk": "draft",
    },
    {
        "schema": {
            "type": "function",
            "function": {
                "name": "tag_rebuild_plan",
                "description": "生成整库文件名标签重算草稿：先预览要处理多少部，"
                               "不会立即写库。",
                "parameters": {
                    "type": "object",
                    "properties": {"reason": {"type": "string"}},
                    "required": ["reason"],
                },
            },
        },
        "fn": _tool_tag_rebuild_plan,
        "label": "标签重算草稿",
        "risk": "draft",
    },
]

_BY_NAME: Dict[str, Dict[str, Any]] = {t["schema"]["function"]["name"]: t for t in TOOLS}


def _exec_tool(conn, call: Dict[str, Any],
               ctx: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """执行一次工具调用，返回 (结果, 步骤摘要)。

    草稿工具返回的 ``action`` 会从「给模型的结果」里摘出来，只放进 step，
    这样模型看不到 nonce，也无法把 nonce 转述成「已确认」。
    """
    name = str(call.get("name") or "")
    t0 = time.time()
    try:
        args = json.loads(call.get("arguments") or "{}")
        if not isinstance(args, dict):
            raise ValueError("参数不是对象")
    except (ValueError, TypeError) as e:
        return ({"error": "参数解析失败：%s" % e},
                {"name": name, "ok": False, "ms": 0, "summary": "参数解析失败"})

    tool = _BY_NAME.get(name)
    if not tool:
        return ({"error": "未知工具 %s" % name},
                {"name": name, "ok": False, "ms": 0, "summary": "未知工具"})

    try:
        out = tool["fn"](conn, args, ctx or {})
    except Exception as e:  # noqa: BLE001 工具失败要回灌给模型继续，而不是整轮报错
        return ({"error": "%s: %s" % (type(e).__name__, str(e)[:200])},
                {"name": name, "ok": False, "ms": int((time.time() - t0) * 1000),
                 "summary": "执行失败"})

    action = None
    links = None
    if isinstance(out, dict):
        act = out.pop("action", None)
        if isinstance(act, dict):
            action = act
        raw_links = out.pop("links", None)
        if isinstance(raw_links, list) and raw_links:
            links = [x for x in raw_links if isinstance(x, dict)][:8]

    summary = ""
    if isinstance(out, dict):
        if action:
            summary = str(action.get("title") or "已生成草稿")
        elif out.get("fields"):
            summary = "%d 个设置项" % len(out["fields"])
        elif out.get("rules"):
            summary = "%d 条规则" % len(out["rules"])
        elif out.get("actions"):
            summary = "%d 条变更记录" % len(out["actions"])
        elif "running" in out and isinstance(out.get("items"), list):
            summary = "%d 个任务运行中" % int(out.get("running") or 0)
        elif "total" in out and "groups" in out:
            summary = "%d 条刮削失败" % int(out.get("total") or 0)
        elif "count" in out:
            summary = "%d 条%s" % (out.get("count") or 0,
                                   ("（%s）" % out["understood_as"]) if out.get("understood_as") else "")
        elif out.get("found") is not None:
            summary = "已取到资料" if out.get("found") else str(out.get("error") or "未找到")
        elif out.get("rows"):
            summary = "%d 行统计" % len(out["rows"])
        elif out.get("items"):
            summary = "%d 条" % len(out["items"])
        elif out.get("candidates"):
            failed = sum(int(c.get("failed") or 0) for c in out["candidates"])
            summary = "%d 个候选，%d 个样例未通过" % (len(out["candidates"]), failed)
        elif out.get("results"):
            hits = sum(1 for r in out["results"] if r.get("matched"))
            summary = "测试 %d 个样例，%d 命中" % (len(out["results"]), hits)
        elif out.get("vocab"):
            summary = "已读取库字典"
        elif out.get("error"):
            summary = str(out["error"])[:80]
    step = {"name": name, "label": tool["label"], "ok": True,
            "ms": int((time.time() - t0) * 1000), "summary": summary}
    if action:
        step["action"] = action
    if links:
        step["links"] = links
    return (out, step)
