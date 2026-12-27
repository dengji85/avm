# -*- coding: utf-8 -*-
"""全量哈希 / 坏片巡检 / 完全同内容副本整合接口（逻辑在 app/integrity_job.py）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from .. import integrity_job
from ..cron import CronError, upcoming

router = APIRouter()


@router.get("/hashcheck")
def integrity_overview() -> Dict[str, Any]:
    out = integrity_job.stats()
    out["job"] = integrity_job.state()
    return out


@router.get("/hashcheck/state")
def integrity_state() -> Dict[str, Any]:
    return integrity_job.state()


@router.post("/hashcheck/start")
def integrity_start(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return integrity_job.start(
            action=str(payload.get("action") or "full"),
            file_ids=payload.get("file_ids"),
            force=bool(payload.get("force", False)),
            movie_ids=payload.get("movie_ids"),
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@router.post("/hashcheck/repair")
def integrity_repair(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """用同 full_hash 的健康副本替换损坏文件（不传 issue_ids / file_ids 则修复全部问题文件）。"""
    try:
        return integrity_job.start_repair(
            file_ids=payload.get("file_ids"),
            issue_ids=payload.get("issue_ids"),
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@router.post("/hashcheck/cancel")
def integrity_cancel() -> Dict[str, Any]:
    return integrity_job.cancel()


@router.get("/hashcheck/issues")
def integrity_issues(limit: int = 100, unresolved_only: bool = True) -> Dict[str, Any]:
    return integrity_job.issues(limit, unresolved_only)


@router.post("/hashcheck/issues/{issue_id}/resolve")
def integrity_resolve_issue(issue_id: int) -> Dict[str, Any]:
    return integrity_job.resolve_issue(issue_id)


@router.get("/hashcheck/duplicates")
def integrity_duplicates() -> Dict[str, Any]:
    groups = integrity_job.dup_groups()
    return {"ok": True, "groups": groups,
            "reclaimable_bytes": sum(g["wasted_bytes"] for g in groups)}


@router.post("/hashcheck/consolidate")
def integrity_consolidate(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return integrity_job.consolidate_start(
            action=str(payload.get("action") or "hardlink"),
            groups=payload.get("groups") or [],
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@router.get("/hashcheck/batches")
def integrity_batches(limit: int = 30) -> Dict[str, Any]:
    return integrity_job.consolidate_batches(limit)


@router.post("/hashcheck/undo/{batch_id}")
def integrity_undo(batch_id: int) -> Dict[str, Any]:
    try:
        return integrity_job.undo_batch(batch_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@router.get("/hashcheck/schedule/preview")
def integrity_schedule_preview(expr: str = "", count: int = 3) -> Dict[str, Any]:
    try:
        times = upcoming(expr or "0 4 * * 0", count)
    except CronError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "upcoming": [t.strftime("%Y-%m-%d %H:%M") for t in times]}
