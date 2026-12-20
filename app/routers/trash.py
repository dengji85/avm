# -*- coding: utf-8 -*-
"""「最近删除」接口：列出删除记录、从应用回收站还原、清理过期文件（逻辑在 app/trash.py）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body

from .. import trash
from ..config import load_config
from ..db import db

router = APIRouter()


@router.get("/trash")
def list_trash(limit: int = 100) -> Dict[str, Any]:
    cfg = load_config()
    with db() as conn:
        try:
            trash.purge_expired(conn, cfg)
        except Exception:
            pass
        items = trash.list_deleted(conn, limit)
    keep_days = int((cfg.get("library") or {}).get("trash_keep_days", trash.DEFAULT_KEEP_DAYS) or trash.DEFAULT_KEEP_DAYS)
    return {"ok": True, "items": items, "keep_days": keep_days,
            "trash_dir": trash.TRASH_DIR_NAME}


@router.post("/trash/{deleted_id}/restore")
def restore_trash(deleted_id: int) -> Dict[str, Any]:
    with db() as conn:
        res = trash.restore(conn, deleted_id)
    return res


@router.post("/trash/purge")
def purge_trash(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """立即清理过期回收站文件。"""
    with db() as conn:
        removed = trash.purge_expired(conn, load_config())
    return {"ok": True, "removed": removed}
