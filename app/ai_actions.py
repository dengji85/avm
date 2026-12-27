# -*- coding: utf-8 -*-
"""AI 助手的待确认变更（草稿 / 应用 / 撤销 / 审计）。

模型只能调用 ``plan_*`` 生成草稿；真正写配置、写规则、提交任务由独立 HTTP
接口完成，而且必须带前端拿到的 nonce。这样即使模型被提示词注入，也无法自己
确认一次变更。

P0 支持三类：
* ``settings``：白名单配置项；
* ``tag_rules``：文件名标签规则；
* ``subscription_rule``：新增 / 修改一条订阅规则。
"""
from __future__ import annotations

import copy
import json
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from . import (ai_job_scope, ai_jobs, config, config_meta, nfo_writer, poster_job,
               providers, regex_safety, scraper, subscription, tag_job, tag_rules)
from .db import db, query_all, query_one
from .jobs import NFO_EXPORT, SCRAPE

ACTION_TTL_MINUTES = 30
#: 单次草稿最多保留的样例 / 预览条目
MAX_SAMPLES = 10


class ActionError(ValueError):
    """可直接展示给用户的变更错误。"""


class ActionConflict(ActionError):
    """草稿生成后，目标配置已被其他方式修改。"""


class ActionPermission(ActionError):
    """nonce / 状态不允许执行。"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _after(minutes: int) -> str:
    return (datetime.now() + timedelta(minutes=max(1, int(minutes)))).strftime("%Y-%m-%d %H:%M:%S")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(raw: Any, default: Any) -> Any:
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except Exception:  # noqa: BLE001
        return default


def _row(action_id: int) -> Dict[str, Any]:
    with db() as conn:
        row = query_one(conn, "SELECT * FROM ai_actions WHERE id = ?", (int(action_id),))
    if not row:
        raise KeyError("变更不存在")
    return row


def _expired(row: Dict[str, Any]) -> bool:
    exp = str(row.get("expires_at") or "")
    return bool(exp) and exp < _now()


def expire_pending() -> None:
    with db() as conn:
        conn.execute(
            "UPDATE ai_actions SET status = 'expired' "
            "WHERE status = 'pending' AND expires_at != '' AND expires_at < ?",
            (_now(),))


def _public(row: Dict[str, Any], with_nonce: bool = False) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "id": int(row["id"]),
        "change_id": int(row["id"]),
        "created_at": row.get("created_at") or "",
        "expires_at": row.get("expires_at") or "",
        "kind": row.get("kind") or "",
        "title": row.get("title") or "",
        "reason": row.get("reason") or "",
        "diff": _loads(row.get("diff_json"), []),
        "meta": _loads(row.get("meta_json"), {}),
        "warnings": _loads(row.get("warnings_json"), []),
        "risk": row.get("risk") or "low",
        "requires_restart": bool(row.get("requires_restart")),
        "status": row.get("status") or "pending",
        "applied_at": row.get("applied_at") or "",
        "reverted_at": row.get("reverted_at") or "",
        "error": row.get("error") or "",
        "result": _loads(row.get("result_json"), {}),
    }
    if with_nonce:
        data["nonce"] = row.get("nonce") or ""
    return data


def create_action(*, kind: str, title: str, reason: str, patch: Dict[str, Any],
                  diff: List[Dict[str, Any]], meta: Optional[Dict[str, Any]] = None,
                  warnings: Optional[List[str]] = None, risk: str = "low",
                  requires_restart: bool = False, before: Optional[Dict[str, Any]] = None,
                  session_id: str = "", ttl_minutes: int = ACTION_TTL_MINUTES) -> Dict[str, Any]:
    nonce = secrets.token_urlsafe(24)
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO ai_actions(expires_at, kind, title, reason, patch_json, before_json, "
            "diff_json, meta_json, warnings_json, risk, requires_restart, status, nonce, session_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?, 'pending', ?, ?)",
            (_after(ttl_minutes), str(kind), str(title)[:120], str(reason)[:500],
             _dumps(patch), _dumps(before or {}), _dumps(diff), _dumps(meta or {}),
             _dumps(warnings or []), str(risk)[:20], 1 if requires_restart else 0,
             nonce, str(session_id or "")[:80]))
        # 只保留最近 500 条 / 90 天，避免审计表无限增长
        conn.execute("DELETE FROM ai_actions WHERE created_at < "
                     "datetime('now','localtime','-90 day')")
        conn.execute("DELETE FROM ai_actions WHERE id NOT IN "
                     "(SELECT id FROM ai_actions ORDER BY id DESC LIMIT 500)")
        row = query_one(conn, "SELECT * FROM ai_actions WHERE id = ?", (int(cur.lastrowid),))
    return _public(row, with_nonce=True)


def list_actions(limit: int = 50, status: str = "") -> List[Dict[str, Any]]:
    expire_pending()
    sql = "SELECT * FROM ai_actions"
    args: List[Any] = []
    if status:
        sql += " WHERE status = ?"
        args.append(str(status))
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(200, int(limit or 50))))
    with db() as conn:
        rows = query_all(conn, sql, tuple(args))
    return [_public(r, with_nonce=False) for r in rows]


def get_action(action_id: int, with_nonce: bool = True) -> Dict[str, Any]:
    expire_pending()
    return _public(_row(action_id), with_nonce=with_nonce)


def cancel_action(action_id: int) -> Dict[str, Any]:
    row = _row(action_id)
    if row.get("status") != "pending":
        raise ActionConflict("只有待确认的草稿可以取消")
    with db() as conn:
        conn.execute("UPDATE ai_actions SET status = 'cancelled' WHERE id = ?", (int(action_id),))
    return get_action(action_id)


# ------------------------------------------------------------------ 设置

def plan_settings(patch: Dict[str, Any], reason: str, session_id: str = "") -> Dict[str, Any]:
    cfg = config.load_config(refresh=True)
    plan = config_meta.plan(cfg, patch)
    return create_action(
        kind="settings",
        title="设置变更 · %d 项" % len(plan["diff"]),
        reason=reason,
        patch=patch,
        diff=plan["diff"],
        warnings=plan["warnings"],
        risk=plan["risk"],
        requires_restart=plan["requires_restart"],
        session_id=session_id,
    )


def _check_settings_current(current: Dict[str, Any], diff: List[Dict[str, Any]]) -> None:
    for item in diff or []:
        path = str(item.get("path") or "")
        now = config_meta.get_value(current, path)
        existed = config_meta.value_exists(current, path)
        if item.get("existed_before"):
            if not existed or now != item.get("before"):
                raise ActionConflict("设置项 %s 已变化，请重新生成草稿" % path)
        elif existed:
            raise ActionConflict("设置项 %s 已存在，请重新生成草稿" % path)


def _restore_diff(cfg: Dict[str, Any], diff: List[Dict[str, Any]]) -> None:
    for item in reversed(diff or []):
        path = str(item.get("path") or "")
        if not path:
            continue
        if item.get("existed_before"):
            config_meta.set_value(cfg, path, item.get("before"))
        else:
            config_meta.delete_value(cfg, path)


def _apply_settings(row: Dict[str, Any]) -> Dict[str, Any]:
    diff = _loads(row.get("diff_json"), [])
    patch = _loads(row.get("patch_json"), {})
    current = config.load_config(refresh=True)
    _check_settings_current(current, diff)
    if not isinstance(patch, dict) or not patch:
        raise ActionError("草稿缺少可应用的变更内容")
    # 用 update_config 而不是「整份覆盖」：只合并本草稿涉及的键，
    # 不把用户在同一时间通过设置页做的其他修改盖掉。
    config.update_config(patch)
    return {"kind": "settings", "changed": len(diff)}


def _undo_settings(row: Dict[str, Any]) -> Dict[str, Any]:
    diff = _loads(row.get("diff_json"), [])
    current = config.load_config(refresh=True)
    # 撤销前确认当前值仍是「应用后的值」，避免覆盖用户后来的修改
    for item in diff or []:
        path = str(item.get("path") or "")
        now = config_meta.get_value(current, path)
        existed = config_meta.value_exists(current, path)
        if not existed or now != item.get("after"):
            raise ActionConflict("设置项 %s 在应用后又被修改，无法安全撤销" % path)
    target = copy.deepcopy(current)
    _restore_diff(target, diff)
    config.save_config(target)
    return {"kind": "settings", "restored": len(diff)}


# ------------------------------------------------------------------ 文件名标签规则

_TAG_PATCH_KEYS = ("enabled", "tag", "confidence", "pattern", "group")


def _validate_tag_patch(patch: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in (patch or {}).items():
        if key not in _TAG_PATCH_KEYS:
            raise ActionError("不支持的标签规则字段：%s" % key)
        if key == "enabled":
            if not isinstance(value, bool):
                raise ActionError("enabled 需要 true / false")
            out[key] = value
        elif key == "tag":
            text = str(value or "").strip()
            if not text:
                raise ActionError("标签名不能为空")
            out[key] = text[:80]
        elif key == "group":
            out[key] = str(value or "").strip()[:40]
        elif key == "confidence":
            if isinstance(value, bool):
                raise ActionError("confidence 需要 0–100 的整数")
            try:
                out[key] = max(0, min(100, int(value)))
            except (TypeError, ValueError):
                raise ActionError("confidence 需要 0–100 的整数")
        elif key == "pattern":
            text = str(value or "").strip()
            chk = regex_safety.check_pattern(text)
            if not chk["ok"]:
                raise ActionError(chk["error"])
            out[key] = text
    if not out:
        raise ActionError("patch 为空")
    return out


def plan_tag_rules(rule_id: str, patch: Dict[str, Any], samples: List[str],
                   reason: str, session_id: str = "",
                   cases: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    rule_id = str(rule_id or "").strip()
    cfg = config.load_config(refresh=True)
    rules = tag_rules.describe_rules(cfg)
    rule = next((r for r in rules if r.get("id") == rule_id), None)
    if not rule:
        raise ActionError("没有这条文件名标签规则：%s" % rule_id)
    clean = _validate_tag_patch(patch)
    tags_cfg = copy.deepcopy(cfg.get("tags") or {})
    overrides = tags_cfg.get("rules")
    overrides = copy.deepcopy(overrides) if isinstance(overrides, dict) else {}
    current_patch = overrides.get(rule_id)
    current_patch = current_patch if isinstance(current_patch, dict) else {}
    next_patch = dict(current_patch)
    next_patch.update(clean)
    overrides[rule_id] = next_patch
    tags_cfg["rules"] = overrides

    diff: List[Dict[str, Any]] = []
    for key, after in clean.items():
        before = rule.get(key)
        if before == after:
            continue
        diff.append({
            "path": "tags.rules.%s.%s" % (rule_id, key),
            "label": "%s · %s" % (rule.get("tag") or rule_id, key),
            "type": type(after).__name__,
            "before": before,
            "after": after,
            "existed_before": key in current_patch,
        })
    if not diff:
        raise ActionError("没有检测到变化：这条规则已经是目标值")

    tests: List[Dict[str, Any]] = []
    normalized_cases = [c for c in (cases or []) if isinstance(c, dict)]
    if not normalized_cases:
        normalized_cases = [{"name": str(s or "").strip()} for s in (samples or [])]
    rule_tag = str(next_patch.get("tag") or rule.get("tag") or "").strip()
    expect_map = {"match": True, "hit": True, "yes": True, "1": True, "true": True,
                  "no_match": False, "miss": False, "no": False, "0": False, "false": False}
    for case in normalized_cases[:MAX_SAMPLES]:
        text = str(case.get("name") or "").strip()
        if not text:
            continue
        hits = tag_rules.match_paths([text], folder="", cfg={"tags": tags_cfg})
        raw_expect = case.get("expect")
        if isinstance(raw_expect, bool):
            expect: Optional[bool] = raw_expect
        else:
            expect = expect_map.get(str(raw_expect or "").strip().lower())
        ok = None if expect is None else (any(h.get("name") == rule_tag for h in hits) == expect)
        tests.append({"name": text, "items": hits, "rule_tag": rule_tag,
                      "expect": expect, "ok": ok})
    warnings: List[str] = []
    if not tests:
        warnings.append("没有提供样例：建议给 2–3 个文件名，确认命中与不误命中")
    bad = [t["name"] for t in tests if t.get("ok") is False]
    if bad:
        warnings.append("有 %d 个样例不符合预期，请先调整正则：%s"
                        % (len(bad), " / ".join(bad[:3])))
    if "pattern" in clean and not tests:
        warnings.append("新正则尚未用真实文件名验证，保存前建议先测试")
    return create_action(
        kind="tag_rules",
        title="文件名标签规则 · %s" % (rule.get("tag") or rule_id),
        reason=reason,
        patch={"tags": {"rules": {rule_id: clean}}},
        diff=diff,
        meta={"rule_id": rule_id, "samples": list(samples or [])[:MAX_SAMPLES],
              "cases": normalized_cases[:MAX_SAMPLES], "tests": tests},
        warnings=warnings,
        risk="medium",
        session_id=session_id,
    )


def _apply_tag_rules(row: Dict[str, Any]) -> Dict[str, Any]:
    result = _apply_settings(row)
    result["kind"] = "tag_rules"
    return result


def _undo_tag_rules(row: Dict[str, Any]) -> Dict[str, Any]:
    result = _undo_settings(row)
    result["kind"] = "tag_rules"
    return result


def test_action_samples(action_id: int, limit: int = 20) -> Dict[str, Any]:
    """用库内最近文件名测试草稿正则；只读，由用户显式点击触发。"""
    row = _row(action_id)
    if str(row.get("kind") or "") != "tag_rules":
        raise ActionError("只有文件名标签规则草稿可以做库内样例测试")
    patch = _loads(row.get("patch_json"), {})
    tags_patch = patch.get("tags") if isinstance(patch.get("tags"), dict) else {}
    rules_patch = tags_patch.get("rules") if isinstance(tags_patch.get("rules"), dict) else {}
    cfg = config.load_config(refresh=True)
    tags_cfg = copy.deepcopy(cfg.get("tags") or {})
    current_rules = tags_cfg.get("rules")
    current_rules = copy.deepcopy(current_rules) if isinstance(current_rules, dict) else {}
    for rule_id, values in rules_patch.items():
        if isinstance(values, dict):
            row_patch = dict(current_rules.get(rule_id) or {})
            row_patch.update(values)
            current_rules[rule_id] = row_patch
    tags_cfg["rules"] = current_rules
    rule_id = next(iter(rules_patch.keys()), "")
    rule_tag = ""
    for item in tag_rules.describe_rules({"tags": tags_cfg}):
        if item.get("id") == rule_id:
            rule_tag = str(item.get("tag") or "")
            break
    n = max(1, min(50, int(limit or 20)))
    with db() as conn:
        rows = query_all(
            conn,
            "SELECT filename FROM movie_files WHERE COALESCE(kind,'local') != 'online' "
            "AND filename != '' ORDER BY id DESC LIMIT ?", (n,))
    items: List[Dict[str, Any]] = []
    for r in rows:
        name = str(r.get("filename") or "").strip()
        if not name:
            continue
        hits = tag_rules.match_paths([name], folder="", cfg={"tags": tags_cfg})
        items.append({"name": name, "items": hits, "rule_tag": rule_tag})
    return {"items": items, "count": len(items), "rule_tag": rule_tag,
            "source": "library"}


# ------------------------------------------------------------------ AI 批量任务

_JOB_TITLES = {"translate": "字幕翻译", "plot": "剧情简介", "tags": "AI 标签",
               "meta": "元数据翻译"}
_JOB_CHARS = {"translate": 8000, "plot": 6000, "tags": 1500, "meta": 1200}


def plan_ai_job(kind: str, scope: str, *, filters: Optional[Dict[str, Any]] = None,
                limit: int = 200, target: str = "zh-Hans", ids: Optional[List[int]] = None,
                from_batch: str = "", budget: int = 0, concurrency: int = 0,
                force: bool = False, reason: str = "", session_id: str = "") -> Dict[str, Any]:
    """生成批量任务草稿：只估算，不提交。"""
    kind = str(kind or "").strip()
    if kind not in ai_job_scope.SCOPES:
        raise ActionError("未知任务类型：%s" % kind)
    payload = {
        "kind": kind, "scope": scope, "filters": filters or {}, "limit": limit,
        "target": target, "ids": ids or [], "from_batch": from_batch,
        "force": bool(force),
    }
    try:
        movie_ids = ai_job_scope.scope_ids(kind, payload)
    except ValueError as exc:
        raise ActionError(str(exc))
    if not movie_ids:
        raise ActionError("按当前条件没有命中任何影片")
    movie_ids = movie_ids[:500]
    sample: List[Dict[str, Any]] = []
    with db() as conn:
        ph = ",".join("?" for _ in movie_ids[:10])
        sample = query_all(
            conn,
            "SELECT id, code, title FROM movies WHERE id IN (%s) ORDER BY id DESC" % ph,
            tuple(movie_ids[:10]))
    estimate = len(movie_ids) * int(_JOB_CHARS.get(kind, 6000))
    cfg = config.load_config(refresh=True)
    global_budget = int((cfg.get("ai") or {}).get("budget_chars_per_run") or 0)
    effective_budget = int(budget or global_budget or 0)
    warnings: List[str] = []
    if effective_budget and estimate > effective_budget:
        warnings.append("预计字符超过本批预算（%d > %d），实际会被预算截断"
                        % (estimate, effective_budget))
    if not bool((cfg.get("ai") or {}).get("enabled")):
        warnings.append("AI 未启用：提交后任务会失败，请先到 AI 中心配置模型")
    title = "AI 批量任务 · %s" % _JOB_TITLES.get(kind, kind)
    patch = {
        "kind": kind, "scope": scope, "filters": filters or {}, "limit": len(movie_ids),
        "target": target, "ids": movie_ids, "from_batch": from_batch,
        "budget": effective_budget, "concurrency": int(concurrency or 0),
        "force": bool(force),
    }
    return create_action(
        kind="ai_job",
        title=title,
        reason=reason,
        patch=patch,
        diff=[],
        meta={"preview": {
            "kind": kind, "scope": scope, "count": len(movie_ids),
            "estimate_chars": estimate, "budget": effective_budget,
            "sample": sample,
            "links": [{"label": "去 AI 中心 → 批量任务", "view": "ai", "section": "jobs"}],
        }},
        warnings=warnings,
        risk="medium",
        session_id=session_id,
    )


def _apply_ai_job(row: Dict[str, Any]) -> Dict[str, Any]:
    patch = _loads(row.get("patch_json"), {})
    kind = str(patch.get("kind") or "")
    ids = [int(i) for i in (patch.get("ids") or []) if str(i).isdigit()]
    if not kind or not ids:
        raise ActionError("草稿缺少可提交的影片范围")
    items = [{"movie_id": i} for i in ids[:500]]
    payload = {"target": str(patch.get("target") or "zh-Hans"),
               "force": bool(patch.get("force"))}
    batch_id, job_ids = ai_jobs.submit(
        kind, items, payload=payload,
        meta={"scope": str(patch.get("scope") or ""), "filters": patch.get("filters") or {},
              "limit": len(items), "concurrency": patch.get("concurrency") or None,
              "budget": patch.get("budget") or None})
    return {"kind": "ai_job", "batch_id": batch_id, "count": len(job_ids)}


def _undo_ai_job(row: Dict[str, Any]) -> Dict[str, Any]:
    result = _loads(row.get("result_json"), {})
    batch_id = str(result.get("batch_id") or "")
    if not batch_id:
        raise ActionError("找不到已提交的批次")
    detail = ai_jobs.batch_detail(batch_id)
    status = str((detail.get("batch") or {}).get("status") or "")
    if status in ("queued", "running"):
        ai_jobs.cancel_batch(batch_id)
        return {"kind": "ai_job", "cancelled": True, "batch_id": batch_id}
    if status == "cancelled":
        return {"kind": "ai_job", "cancelled": True, "batch_id": batch_id}
    raise ActionError("批量任务已结束，无法撤销；已生成的结果不会回滚")


# ------------------------------------------------------------------ 批量刮削 / 补封面

_SCRAPE_TITLES = {
    "missing": "批量刮削 · 缺失元数据",
    "nocover": "批量补封面",
    "retry": "批量刮削 · 重试失败项",
}


def plan_scrape(scope: str = "missing", reason: str = "",
                session_id: str = "") -> Dict[str, Any]:
    """生成批量刮削 / 补封面草稿；只预览影响面，不启动任务。"""
    scope = str(scope or "missing").strip()
    if scope not in _SCRAPE_TITLES:
        raise ActionError("scope 只能是 missing / nocover / retry")
    cfg = config.load_config(refresh=True)
    with db() as conn:
        preview = scraper.preview_scrape_targets(conn, scope, limit=MAX_SAMPLES)
    total = int(preview.get("total") or 0)
    if total <= 0:
        raise ActionError("没有需要处理的影片")
    warnings: List[str] = []
    if SCRAPE.running:
        warnings.append("已有刮削任务在运行；应用草稿会失败，请等当前任务结束")
    try:
        if not providers.build_providers(cfg):
            warnings.append("没有启用任何元数据源：任务启动后会立即结束，请先到设置里配置")
    except Exception:
        pass
    return create_action(
        kind="scrape",
        title=_SCRAPE_TITLES[scope],
        reason=reason,
        patch={"scope": scope, "force_cover": scope == "nocover"},
        diff=[],
        meta={"preview": {
            "mode": "scrape",
            "scope": scope,
            "count": total,
            "sample": preview.get("sample") or [],
            "links": [{"label": "去维护中心看进度", "view": "maintenance", "tab": "overview"}],
        }},
        warnings=warnings,
        risk="medium",
        session_id=session_id,
    )


def _apply_scrape(row: Dict[str, Any]) -> Dict[str, Any]:
    patch = _loads(row.get("patch_json"), {})
    scope = str(patch.get("scope") or "missing")
    force_cover = bool(patch.get("force_cover"))
    if not scraper.start_scrape_async(None, scope, overwrite=False, force=False,
                                     force_cover=force_cover):
        raise ActionError("已有抓取任务在执行中")
    return {"kind": "scrape", "scope": scope, "task_id": SCRAPE.task_id}


def _undo_scrape(row: Dict[str, Any]) -> Dict[str, Any]:
    result = _loads(row.get("result_json"), {})
    task_id = str(result.get("task_id") or "")
    if task_id and SCRAPE.running and str(SCRAPE.task_id) == task_id:
        SCRAPE.cancel()
        return {"kind": "scrape", "cancelled": True, "task_id": task_id}
    raise ActionError("刮削任务已结束，无法撤销；已写入的元数据不会自动回滚")


# ------------------------------------------------------------------ 批量海报 / NFO 导出

_POSTER_TITLES = {
    "missing": "批量海报 · 缺少竖版",
    "all": "批量海报 · 全部重新生成",
    "upgrade": "批量海报 · 升级官方竖版",
}
_NFO_TITLES = {
    "scraped": "NFO 导出 · 已刮削",
    "all": "NFO 导出 · 全部覆盖",
}


def plan_poster(scope: str = "missing", reason: str = "",
                session_id: str = "") -> Dict[str, Any]:
    """生成批量竖版海报草稿；只预览影响面，不启动任务。"""
    scope = str(scope or "missing").strip()
    if scope not in _POSTER_TITLES:
        raise ActionError("scope 只能是 missing / all / upgrade")
    force = scope == "all"
    upgrade = scope == "upgrade"
    preview = poster_job.preview_targets(force=force, upgrade=upgrade, limit=MAX_SAMPLES)
    total = int(preview.get("total") or 0)
    if total <= 0:
        raise ActionError("没有需要生成海报的影片")
    warnings: List[str] = []
    if poster_job.state().get("running"):
        warnings.append("已有海报任务在运行；应用草稿会失败，请等当前任务结束")
    if scope == "all":
        warnings.append("会删除并重新生成已有竖版海报")
    if scope == "upgrade":
        warnings.append("会尝试联网获取 DMM 官方竖版，可能较慢")
    return create_action(
        kind="poster",
        title=_POSTER_TITLES[scope],
        reason=reason,
        patch={"scope": scope, "force": force, "upgrade": upgrade},
        diff=[],
        meta={"preview": {
            "mode": "poster",
            "scope": scope,
            "count": total,
            "sample": preview.get("sample") or [],
            "links": [{"label": "去设置页看海报进度", "view": "settings", "tab": "library"}],
        }},
        warnings=warnings,
        risk="medium",
        session_id=session_id,
    )


def _apply_poster(row: Dict[str, Any]) -> Dict[str, Any]:
    patch = _loads(row.get("patch_json"), {})
    if poster_job.state().get("running"):
        raise ActionError("已有海报任务在执行中")
    state = poster_job.start(force=bool(patch.get("force")),
                             upgrade=bool(patch.get("upgrade")))
    # 任务刚提交时 state.total 还没算出来，审计里用草稿预览的数量
    preview = _loads(row.get("meta_json"), {}).get("preview") or {}
    return {
        "kind": "poster",
        "total": int(preview.get("count") or 0),
        "started_at": state.get("started_at") or 0,
    }


def _undo_poster(row: Dict[str, Any]) -> Dict[str, Any]:
    if poster_job.state().get("running"):
        poster_job.cancel()
        return {"kind": "poster", "cancelled": True}
    raise ActionError("海报任务已结束，无法撤销；已生成的海报不会删除")


def plan_nfo(scope: str = "scraped", reason: str = "",
             session_id: str = "") -> Dict[str, Any]:
    """生成批量 NFO 导出草稿；只预览影响面，不写盘。"""
    scope = str(scope or "scraped").strip()
    if scope not in _NFO_TITLES:
        raise ActionError("scope 只能是 scraped / all")
    force = scope == "all"
    with db() as conn:
        ids = nfo_writer.select_targets(conn, None, only_scraped=not force)
        sample: List[Dict[str, Any]] = []
        if ids:
            take = ids[:MAX_SAMPLES]
            marks = ",".join("?" for _ in take)
            rows = query_all(
                conn,
                "SELECT id, code, title FROM movies WHERE id IN (%s) ORDER BY id" % marks,
                tuple(take),
            )
            sample = [{"id": r["id"], "code": r["code"] or "",
                       "title": r["title"] or ""} for r in rows]
    total = len(ids)
    if total <= 0:
        raise ActionError("没有需要导出的影片")
    warnings: List[str] = []
    if NFO_EXPORT.running:
        warnings.append("已有导出任务在运行；应用草稿会失败，请等当前任务结束")
    if force:
        warnings.append("会覆盖已有 NFO，并包含未刮削影片")
    return create_action(
        kind="nfo_export",
        title=_NFO_TITLES[scope],
        reason=reason,
        patch={"scope": scope, "force": force},
        diff=[],
        meta={"preview": {
            "mode": "nfo",
            "scope": scope,
            "count": total,
            "sample": sample,
            "links": [{"label": "去维护中心 → 导出", "view": "maintenance", "tab": "export"}],
        }},
        warnings=warnings,
        risk="medium",
        session_id=session_id,
    )


def _apply_nfo(row: Dict[str, Any]) -> Dict[str, Any]:
    patch = _loads(row.get("patch_json"), {})
    try:
        res = nfo_writer.start_export(None, force=bool(patch.get("force")))
    except RuntimeError as exc:
        raise ActionError(str(exc))
    if not res.get("total"):
        raise ActionError("没有需要导出的影片")
    return {"kind": "nfo_export", **res}


def _undo_nfo(row: Dict[str, Any]) -> Dict[str, Any]:
    if NFO_EXPORT.running:
        NFO_EXPORT.cancel()
        return {"kind": "nfo_export", "cancelled": True}
    raise ActionError("导出任务已结束，无法撤销；已写出的 NFO 不会删除")


# ------------------------------------------------------------------ 整库文件名标签重算

def plan_tag_rebuild(reason: str = "", session_id: str = "") -> Dict[str, Any]:
    """生成整库文件名标签重算草稿；只预览影响面，不写库。"""
    cfg = config.load_config(refresh=True)
    with db() as conn:
        rows = query_all(conn, "SELECT id, code, title FROM movies ORDER BY id")
    total = len(rows)
    if total <= 0:
        raise ActionError("库里还没有影片")
    sample = [{"id": r["id"], "code": r["code"] or "", "title": r["title"] or ""}
              for r in rows[:MAX_SAMPLES]]
    warnings: List[str] = []
    if tag_job.state().get("running"):
        warnings.append("已有标签重算任务在运行；应用草稿会失败，请等当前任务结束")
    if (cfg.get("tags") or {}).get("derive_enabled", True) is False:
        warnings.append("文件名标签推导已关闭；即使重算也不会产生新标签，请先在设置里开启")
    return create_action(
        kind="tag_rebuild",
        title="整库重算 · 文件名标签",
        reason=reason,
        patch={},
        diff=[],
        meta={"preview": {
            "mode": "tag_rebuild",
            "count": total,
            "sample": sample,
            "links": [{"label": "去设置页 → 文件名标签规则",
                       "view": "settings", "tab": "tags"}],
        }},
        warnings=warnings,
        risk="medium",
        session_id=session_id,
    )


def _apply_tag_rebuild(row: Dict[str, Any]) -> Dict[str, Any]:
    if tag_job.state().get("running"):
        raise ActionError("已有标签重算任务在执行中")
    state = tag_job.start()
    # 与海报一致：用草稿预览数量，避免任务启动瞬间读到 total=0
    preview = _loads(row.get("meta_json"), {}).get("preview") or {}
    return {
        "kind": "tag_rebuild",
        "total": int(preview.get("count") or 0),
        "started_at": state.get("started_at") or 0,
    }


def _undo_tag_rebuild(row: Dict[str, Any]) -> Dict[str, Any]:
    if tag_job.state().get("running"):
        tag_job.cancel()
        return {"kind": "tag_rebuild", "cancelled": True}
    raise ActionError("标签重算已结束，无法撤销；已写入的文件名标签不会自动移除")


# ------------------------------------------------------------------ 订阅规则

def _subscription_diff(old: Optional[Dict[str, Any]], new: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for key in ("rule_type", "value", "enabled", "target_id"):
        before = (old or {}).get(key)
        after = new.get(key)
        if key == "enabled":
            before = bool(old.get("enabled")) if old else None
            after = bool(new.get("enabled"))
        if key == "target_id" and after is None and old is None:
            continue
        if old is not None and before == after:
            continue
        out.append({
            "path": "subscription.rules.%s" % key,
            "label": "订阅规则 · %s" % key,
            "type": type(after).__name__,
            "before": before,
            "after": after,
            "existed_before": old is not None,
        })
    return out


def plan_subscription_rule(rule_id: Optional[int], rule: Dict[str, Any],
                           reason: str, session_id: str = "") -> Dict[str, Any]:
    if not isinstance(rule, dict):
        raise ActionError("rule 必须是对象")
    rid = int(rule_id) if rule_id not in (None, "") else None
    with db() as conn:
        preview = subscription.preview_rule_change(conn, {"rule_id": rid, "rule": rule})
        old = None
        if rid is not None:
            old = query_one(conn, "SELECT * FROM subscription_rules WHERE id = ?", (rid,))
            if not old:
                raise ActionError("订阅规则不存在")
            if "target_id" in rule and (rule.get("target_id") or None) != (old.get("target_id") or None):
                raise ActionError("暂不支持修改规则的订阅目标；请新建一条规则")
    new = preview.get("rule") or {}
    diff = _subscription_diff(old, new)
    if not diff:
        raise ActionError("没有检测到变化：这条订阅规则已经是目标值")
    title = ("订阅规则 · 修改 #%d" % rid) if rid is not None else "订阅规则 · 新增"
    return create_action(
        kind="subscription_rule",
        title=title,
        reason=reason,
        patch={"rule_id": rid, "rule": rule},
        diff=diff,
        meta={"preview": preview, "rule_id": rid},
        warnings=[] if preview.get("total") else ["当前没有发现数据，预览为空"],
        risk="medium",
        before={"rule": old or {}},
        session_id=session_id,
    )


def _apply_subscription_rule(row: Dict[str, Any]) -> Dict[str, Any]:
    patch = _loads(row.get("patch_json"), {})
    rule = patch.get("rule") or {}
    rid = patch.get("rule_id")
    with db() as conn:
        if rid is not None:
            result = subscription.update_rule(conn, int(rid), rule)
        else:
            result = subscription.create_rule(conn, rule)
    return {"kind": "subscription_rule", "rule": result}


def _undo_subscription_rule(row: Dict[str, Any]) -> Dict[str, Any]:
    before = _loads(row.get("before_json"), {}).get("rule") or {}
    result = _loads(row.get("result_json"), {}).get("rule") or {}
    with db() as conn:
        if before:
            subscription.update_rule(conn, int(before["id"]), {
                "rule_type": before.get("rule_type"),
                "value": before.get("value"),
                "enabled": before.get("enabled"),
            })
        elif result.get("id"):
            subscription.delete_rule(conn, int(result["id"]))
    return {"kind": "subscription_rule"}


# ------------------------------------------------------------------ 入口

_APPLY = {
    "settings": _apply_settings,
    "tag_rules": _apply_tag_rules,
    "subscription_rule": _apply_subscription_rule,
    "ai_job": _apply_ai_job,
    "scrape": _apply_scrape,
    "poster": _apply_poster,
    "nfo_export": _apply_nfo,
    "tag_rebuild": _apply_tag_rebuild,
}
_UNDO = {
    "settings": _undo_settings,
    "tag_rules": _undo_tag_rules,
    "subscription_rule": _undo_subscription_rule,
    "ai_job": _undo_ai_job,
    "scrape": _undo_scrape,
    "poster": _undo_poster,
    "nfo_export": _undo_nfo,
    "tag_rebuild": _undo_tag_rebuild,
}


def _partial_row(row: Dict[str, Any], accept: Optional[List[str]]) -> Tuple[Dict[str, Any], List[str]]:
    """按用户勾选的 diff 路径裁剪草稿；返回 (row, accepted_paths)。"""
    if accept is None:
        return row, []
    kind = str(row.get("kind") or "")
    if kind in ("ai_job", "scrape", "poster", "nfo_export", "tag_rebuild"):
        return row, []
    wanted = {str(p) for p in accept if str(p or "").strip()}
    diff = _loads(row.get("diff_json"), [])
    chosen = [d for d in diff if str(d.get("path") or "") in wanted]
    if not chosen:
        raise ActionError("没有选择任何变更")
    patch = _loads(row.get("patch_json"), {})
    if kind in ("settings", "tag_rules"):
        partial: Dict[str, Any] = {}
        for d in chosen:
            config_meta.set_value(partial, str(d.get("path") or ""), d.get("after"))
        patch = partial
    elif kind == "subscription_rule":
        if patch.get("rule_id") is None:
            # 新规则必须同时有 rule_type / value；逐字段裁剪会造出非法规则
            return row, []
        rule = dict(patch.get("rule") or {})
        for d in chosen:
            key = str(d.get("path") or "").split(".")[-1]
            if key in ("rule_type", "value", "enabled", "target_id"):
                rule[key] = d.get("after")
        patch = {**patch, "rule": rule}
    out = dict(row)
    out["diff_json"] = _dumps(chosen)
    out["patch_json"] = _dumps(patch)
    paths = [str(d.get("path") or "") for d in chosen]
    meta = _loads(out.get("meta_json"), {})
    meta["accepted_paths"] = paths
    out["meta_json"] = _dumps(meta)
    return out, paths


def apply_action(action_id: int, nonce: str,
                 accept: Optional[List[str]] = None) -> Dict[str, Any]:
    row = _row(action_id)
    if row.get("status") != "pending":
        raise ActionConflict("该变更不是待确认状态，不能应用")
    if _expired(row):
        with db() as conn:
            conn.execute("UPDATE ai_actions SET status = 'expired' WHERE id = ?", (int(action_id),))
        raise ActionConflict("草稿已过期，请重新生成")
    if not nonce or not secrets.compare_digest(str(row.get("nonce") or ""), str(nonce)):
        raise ActionPermission("确认信息无效，请从草稿卡上重新应用")
    kind = str(row.get("kind") or "")
    fn = _APPLY.get(kind)
    if not fn:
        raise ActionError("不支持的变更类型：%s" % kind)
    row, _accepted = _partial_row(row, accept)
    result = fn(row)
    with db() as conn:
        conn.execute(
            "UPDATE ai_actions SET status = 'applied', applied_at = ?, result_json = ?, "
            "diff_json = ?, patch_json = ?, meta_json = ?, error = '' WHERE id = ?",
            (_now(), _dumps(result), row.get("diff_json") or "[]",
             row.get("patch_json") or "{}", row.get("meta_json") or "{}", int(action_id)))
    return get_action(action_id)


def undo_action(action_id: int) -> Dict[str, Any]:
    row = _row(action_id)
    if row.get("status") != "applied":
        raise ActionConflict("只有已应用的变更可以撤销")
    kind = str(row.get("kind") or "")
    fn = _UNDO.get(kind)
    if not fn:
        raise ActionError("不支持的变更类型：%s" % kind)
    fn(row)
    with db() as conn:
        conn.execute(
            "UPDATE ai_actions SET status = 'reverted', reverted_at = ? WHERE id = ?",
            (_now(), int(action_id)))
    return get_action(action_id)
