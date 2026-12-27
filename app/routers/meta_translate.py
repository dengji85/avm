# -*- coding: utf-8 -*-
"""元数据翻译接口：单部影片标题 / 简介的 AI 翻译（结果缓存，不改原文）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from .. import meta_translate
from ..ai_core import AiError
from ..db import db, query_one

router = APIRouter()


@router.post("/movies/{movie_id}/meta-translate")
def translate_movie_meta(movie_id: int,
                         payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """翻译本片标题 / 简介；已有且源文本未变的译文直接命中缓存，不重复调用模型。"""
    with db() as conn:
        if not query_one(conn, "SELECT 1 FROM movies WHERE id = ?", (movie_id,)):
            raise HTTPException(status_code=404, detail="影片不存在")
    target = str(payload.get("target") or "zh-Hans").strip()
    raw_fields = payload.get("fields")
    fields = None
    if isinstance(raw_fields, list) and raw_fields:
        fields = [str(x) for x in raw_fields if str(x) in meta_translate.FIELDS]
        if not fields:
            raise HTTPException(status_code=400, detail="fields 只能是 title / plot")
    try:
        r = meta_translate.translate_movie(
            movie_id, target, fields=fields, force=bool(payload.get("force")))
    except ValueError as e:
        msg = str(e)
        raise HTTPException(status_code=404 if "不存在" in msg else 400, detail=msg)
    except AiError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, **r}
