# -*- coding: utf-8 -*-
"""影片级重复合并接口（逻辑在 app/movie_merge.py）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from .. import movie_merge

router = APIRouter()


@router.get("/merge/candidates")
def merge_candidates() -> Dict[str, Any]:
    return movie_merge.duplicate_groups()


@router.post("/merge/preview")
def merge_preview(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return movie_merge.preview(int(payload.get("source_id") or 0),
                                   int(payload.get("target_id") or 0))
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))


@router.post("/movies/{source_id}/merge")
def merge_movie(source_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return movie_merge.merge_movies(source_id, int(payload.get("target_id") or 0))
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))


@router.get("/merge/logs")
def merge_logs(limit: int = 30) -> Dict[str, Any]:
    return movie_merge.logs(limit)


@router.post("/merge/undo/{log_id}")
def merge_undo(log_id: int) -> Dict[str, Any]:
    try:
        return movie_merge.undo_merge(log_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
