# -*- coding: utf-8 -*-
"""屏蔽 / 黑名单规则管理接口（逻辑在 app/blacklist.py）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from .. import blacklist

router = APIRouter()


@router.get("/blacklist")
def blacklist_list() -> Dict[str, Any]:
    return blacklist.list_rules()


@router.post("/blacklist")
def blacklist_add(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return blacklist.add_rule(
            payload.get("kind"), payload.get("pattern"),
            note=payload.get("note") or "",
            enabled=bool(payload.get("enabled", True)))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.put("/blacklist/{rule_id}")
def blacklist_update(rule_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return blacklist.update_rule(rule_id, payload)
    except ValueError as e:
        raise HTTPException(404 if "不存在" in str(e) else 400, str(e))


@router.delete("/blacklist/{rule_id}")
def blacklist_delete(rule_id: int) -> Dict[str, Any]:
    try:
        return blacklist.delete_rule(rule_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
