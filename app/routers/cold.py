# -*- coding: utf-8 -*-
"""冷归档接口：候选 / 计划 / 执行 / 回迁 / 撤销 / 批次记录（逻辑在 app/cold_archive.py）。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException

from .. import cold_archive
from ..cron import CronError, upcoming

router = APIRouter()


@router.get("/cold/candidates")
def cold_candidates(
    days_since_watch: int = 0,
    min_rating: float = 0,
    min_size_mb: float = 0,
    studio: str = "",
    root: str = "",
    include_cold: bool = False,
    limit: int = 300,
) -> Dict[str, Any]:
    return cold_archive.candidates({
        "days_since_watch": days_since_watch, "min_rating": min_rating,
        "min_size_mb": min_size_mb, "studio": studio, "root": root,
        "include_cold": include_cold, "limit": limit,
    })


@router.post("/cold/plan")
def cold_plan(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return cold_archive.archive_plan(
            movie_ids=payload.get("movie_ids"),
            filters=payload.get("filters"),
            target_root=str(payload.get("target_root") or ""),
            mode=str(payload.get("mode") or "move"),
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/cold/restore-plan")
def cold_restore_plan(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return cold_archive.restore_plan(
            movie_ids=payload.get("movie_ids"),
            target_root=str(payload.get("target_root") or "__origin__"),
            mode=str(payload.get("mode") or "move"),
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/cold/start")
def cold_start(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return cold_archive.start(str(payload.get("plan_token") or ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@router.get("/cold/state")
def cold_state() -> Dict[str, Any]:
    return cold_archive.state()


@router.post("/cold/cancel")
def cold_cancel() -> Dict[str, Any]:
    return cold_archive.cancel()


@router.get("/cold/batches")
def cold_batches(limit: int = 30) -> Dict[str, Any]:
    return cold_archive.batches(limit)


@router.get("/cold/status")
def cold_status(force: bool = False) -> Dict[str, Any]:
    """冷盘根目录在线 / 离线状态（供卡片角标与详情页提示）。"""
    return {"ok": True, **cold_archive.roots_status(force=bool(force))}


@router.get("/cold/schedule/preview")
def cold_schedule_preview(expr: str = "", count: int = 3) -> Dict[str, Any]:
    """自动冷归档配置回显 + cron 预览（只读，不触发任务）。"""
    a = cold_archive.auto_config()
    use = expr or a["cron"]
    try:
        times = upcoming(use, count)
    except CronError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "enabled": a["enabled"], "cron": use,
            "target_root": cold_archive.auto_target(), "mode": a["mode"],
            "upcoming": [t.strftime("%Y-%m-%d %H:%M") for t in times]}


@router.post("/cold/undo/{batch_id}")
def cold_undo(batch_id: int) -> Dict[str, Any]:
    try:
        return cold_archive.undo(batch_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
