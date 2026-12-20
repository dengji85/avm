# -*- coding: utf-8 -*-
"""Web 整理页接口：按模板预览 / 执行 / 撤销整理（核心逻辑在 app/organize.py）。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from .. import organize
from ..db import db, query_all

router = APIRouter()


def _params(payload: Dict[str, Any]) -> Dict[str, str]:
    root = str(payload.get("root") or "").strip()
    template = str(payload.get("template") or "").strip()
    mode = str(payload.get("mode") or "move")
    subtitle = str(payload.get("subtitle") or "none")
    if mode not in organize.ORGANIZE_MODES:
        raise HTTPException(400, "不支持的整理模式：%s" % mode)
    if subtitle not in ("none", "zh", "all"):
        raise HTTPException(400, "字幕选项仅支持 none / zh / all")
    return {"root": root, "template": template, "mode": mode, "subtitle": subtitle}


@router.post("/organize/preview")
def organize_preview(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """dry-run：只返回整理方案，不动任何文件。"""
    p = _params(payload)
    with db() as conn:
        try:
            plan = organize.build_plan(conn, p["root"], p["template"], p["subtitle"])
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    return {
        "ok": True,
        "total": len(plan),
        "subtitle_count": sum(len(x.get("subs") or []) for x in plan),
        "items": plan[:300],
        "truncated": len(plan) > 300,
    }


@router.post("/organize/apply")
def organize_apply(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """执行整理（后台长任务）：先校验参数，再交给 organize.start_apply。"""
    p = _params(payload)
    if not p["root"] or not p["template"]:
        raise HTTPException(400, "请填写整理根目录与路径模板")
    return {"ok": True, **organize.start_apply(p["root"], p["template"], p["mode"], p["subtitle"])}


@router.get("/organize/status")
def organize_status() -> Dict[str, Any]:
    return organize.state()


@router.post("/organize/cancel")
def organize_cancel() -> Dict[str, Any]:
    return organize.cancel()


@router.post("/organize/undo")
def organize_undo() -> Dict[str, Any]:
    """撤销最近一次未撤销的整理。"""
    with db() as conn:
        res = organize.undo_last(conn)
    if not res.get("ok"):
        raise HTTPException(400, res.get("message") or "没有可撤销的整理记录")
    return res


@router.get("/organize/log")
def organize_log(limit: int = 20) -> Dict[str, Any]:
    """最近的整理记录（是否可撤销 / 已撤销）。"""
    with db() as conn:
        rows = query_all(
            conn,
            "SELECT id, mode, created_at, undone_at, items_json FROM organize_log "
            "ORDER BY id DESC LIMIT ?", (max(1, min(100, int(limit or 20))),))
    items = []
    for r in rows:
        try:
            import json
            n = len(json.loads(r.get("items_json") or "[]"))
        except Exception:
            n = 0
        items.append({"id": r["id"], "mode": r["mode"], "count": n,
                      "created_at": r["created_at"], "undone_at": r["undone_at"] or ""})
    return {"items": items}
