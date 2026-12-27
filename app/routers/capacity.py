# -*- coding: utf-8 -*-
"""容量视图接口：卷空闲、占用排行、疑似冗余与容量趋势（逻辑在 app/capacity.py）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter

from .. import capacity

router = APIRouter()


@router.get("/capacity")
def capacity_overview() -> Dict[str, Any]:
    return capacity.overview()


@router.post("/capacity/snapshot")
def capacity_snapshot() -> Dict[str, Any]:
    return capacity.snapshot()
