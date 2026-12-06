# -*- coding: utf-8 -*-
"""标签维护：分类 / 外观 / 单影片固定与忽略，以及整库重算文件名推导标签（长任务）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from .. import regex_safety, store, tag_job, tag_rules
from ..db import db

router = APIRouter()


def _clean_rule_patches(raw: Any) -> Dict[str, Dict[str, Any]]:
    """校验设置页提交的规则覆盖：正则必须能编译，置信度收敛到 0–100。"""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for rule_id, patch in raw.items():
        if not isinstance(patch, dict):
            continue
        item: Dict[str, Any] = {}
        if "enabled" in patch:
            item["enabled"] = bool(patch["enabled"])
        if "tag" in patch:
            tag = str(patch.get("tag") or "").strip()
            if not tag:
                raise HTTPException(400, "规则 %s 的标签名不能为空" % rule_id)
            item["tag"] = tag[:80]
        if "group" in patch:
            item["group"] = str(patch.get("group") or "").strip()[:40]
        if "confidence" in patch:
            try:
                item["confidence"] = max(0, min(100, int(patch.get("confidence") or 0)))
            except (TypeError, ValueError):
                raise HTTPException(400, "规则 %s 的置信度必须是 0–100 的整数" % rule_id)
        if "pattern" in patch:
            pattern = str(patch.get("pattern") or "").strip()
            if not pattern:
                raise HTTPException(400, "规则 %s 的正则不能为空；不需要请直接关闭该规则" % rule_id)
            chk = regex_safety.check_pattern(pattern)
            if not chk["ok"]:
                raise HTTPException(400, "规则 %s 的正则无效：%s" % (rule_id, chk["error"]))
            item["pattern"] = pattern
        if item:
            out[str(rule_id)] = item
    return out


@router.get("/tags/rules")
def tag_rules_list() -> Dict[str, Any]:
    """文件名标签内置规则及当前生效的启用状态 / 置信度 / 正则。"""
    return {"items": tag_rules.describe_rules()}


@router.put("/tags/rules")
def save_tag_rules(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """整体保存文件名标签规则。

    配置的通用 PUT 是深合并，无法删除 extra_studios / extra_codes 里的旧键；
    这里直接替换 tags 块后整份落盘。
    """
    from ..config import load_config, save_config
    cfg = load_config(refresh=True)
    tags = dict(cfg.get("tags") or {})
    for key in ("derive_enabled", "min_confidence", "rules",
                "extra_studios", "extra_codes"):
        if key in payload:
            tags[key] = payload.get(key)
    tags["derive_enabled"] = bool(tags.get("derive_enabled", True))
    try:
        tags["min_confidence"] = max(0, min(100, int(tags.get("min_confidence") or 0)))
    except (TypeError, ValueError):
        tags["min_confidence"] = 30
    tags["rules"] = _clean_rule_patches(tags.get("rules"))
    tags["extra_studios"] = (tags.get("extra_studios")
                             if isinstance(tags.get("extra_studios"), dict) else {})
    tags["extra_codes"] = (tags.get("extra_codes")
                           if isinstance(tags.get("extra_codes"), dict) else {})
    cfg["tags"] = tags
    save_config(cfg)
    return {"ok": True, "tags": tags}


@router.post("/tags/rules/test")
def test_tag_rules(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """用当前草稿规则测试文件名，返回命中标签 / 置信度 / 证据。

    兼容旧的单文件名 ``name``；新调用可传 ``names: []`` 一次测多个样例，
    助手据此判断「正例是否命中、反例是否误命中」。设置页保存前也走这里。
    """
    raw_names = payload.get("names")
    if isinstance(raw_names, list):
        names = [str(n or "").strip() for n in raw_names if str(n or "").strip()]
    else:
        names = []
    legacy_name = str(payload.get("name") or "").strip()
    if not names and legacy_name:
        names = [legacy_name]
    if not names:
        raise HTTPException(400, "请填写测试文件名")
    names = names[:50]
    tags = payload.get("tags")
    cfg = None
    derive = None
    if isinstance(tags, dict):
        draft = dict(tags)
        draft["rules"] = _clean_rule_patches(draft.get("rules"))
        cfg = {"tags": draft}
        derive = bool(draft.get("derive_enabled", True))
    results = [{"name": n, "items": tag_rules.match_paths([n], folder="", cfg=cfg)}
               for n in names]
    if len(results) == 1:
        return {"ok": True, "name": results[0]["name"], "derive_enabled": derive,
                "items": results[0]["items"], "results": results}
    return {"ok": True, "derive_enabled": derive, "results": results}


@router.put("/tags/{tag_id}")
def update_tag(tag_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """更新标签分类或外观；只写入显式传入的字段。"""
    try:
        with db() as conn:
            return store.update_tag(conn, tag_id, payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/tags/init")
def init_tags(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """初始化历史标签分类：未分类标签按来源或指定分类归类，并补全旧关联来源。"""
    try:
        with db() as conn:
            return store.init_tag_kinds(conn, payload.get("kind") or "meta",
                                        payload.get("backfill_origin", True))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/tags/review")
def review_tags() -> Dict[str, Any]:
    """待整理：疑似重复分组、疑似化名、未分类。"""
    with db() as conn:
        return store.tag_review(conn)


@router.post("/tags/merge")
def merge_tags(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """批量合并标签到目标标签，保留双方来源并迁移全部影片关联。"""
    try:
        with db() as conn:
            return store.merge_tags(conn, payload.get("source_ids") or [],
                                    payload.get("target_id"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/tags/merge/undo")
def undo_merge_tags(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """撤销最近一次（或指定 log_id）标签合并，恢复标签与影片关联。"""
    try:
        with db() as conn:
            return store.undo_tag_merge(conn, payload.get("log_id") or 0)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/tags/hide")
def hide_tags(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """批量隐藏 / 恢复标签（只影响展示）。"""
    with db() as conn:
        return store.set_tags_hidden(conn, payload.get("ids") or [],
                                     payload.get("hidden", True))


@router.post("/tags/classify")
def classify_tags(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """批量归类：把选中的标签统一改成同一分类。"""
    try:
        with db() as conn:
            return store.classify_tags(conn, payload.get("ids") or [], payload.get("kind"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.put("/movies/{movie_id}/tags/{tag_id}")
def set_movie_tag_state(movie_id: int, tag_id: int,
                        payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """固定或忽略本片的某个标签（固定后自动流程不再改它，忽略后不再加回）。"""
    try:
        with db() as conn:
            return store.set_tag_state(conn, movie_id, tag_id,
                                       locked=payload.get("locked"),
                                       suppressed=payload.get("suppressed"))
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@router.post("/tags/rebuild-derived")
def rebuild_derived_tags() -> Dict[str, Any]:
    """按文件名重算全库标签；重复点击返回同一任务。"""
    return tag_job.start()


@router.get("/tags/rebuild-derived/status")
def rebuild_derived_status() -> Dict[str, Any]:
    return tag_job.state()


@router.post("/tags/rebuild-derived/cancel")
def rebuild_derived_cancel() -> Dict[str, Any]:
    return tag_job.cancel()
