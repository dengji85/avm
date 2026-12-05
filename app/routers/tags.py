# -*- coding: utf-8 -*-
"""标签维护：分类 / 外观 / 单影片固定与忽略，以及整库重算文件名推导标签（长任务）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from .. import store, tag_job
from ..db import db

router = APIRouter()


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
