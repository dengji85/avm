# -*- coding: utf-8 -*-
"""JSON 全量导出 / 智能合并导入接口（逻辑在 app/data_exchange.py）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from .. import data_exchange

router = APIRouter()


@router.get("/data/export")
def data_export() -> Dict[str, Any]:
    return data_exchange.export_data()


@router.post("/data/import")
def data_import(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise HTTPException(400, "请求缺少 data 对象（导出文件的 JSON 内容）")
    try:
        return data_exchange.import_data(data, apply=bool(payload.get("apply")))
    except ValueError as e:
        raise HTTPException(400, str(e))
