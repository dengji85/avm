# -*- coding: utf-8 -*-
"""日志与诊断接口（设置 → 关于 → 日志与诊断）。

日志本体在 ``app/logs.py``：分类落盘、脱敏、轮询折叠、自动清理、诊断包。
所有接口都在鉴权中间件之后（/api 下默认需要会话或令牌）。
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import Response

from .. import logs

router = APIRouter()


@router.get("/logs/summary")
def logs_summary() -> Dict[str, Any]:
    return logs.summary()


@router.get("/logs/files")
def logs_files(category: str = "") -> Dict[str, Any]:
    cat = (category or "").strip()
    if cat and cat not in logs.CATEGORIES:
        raise HTTPException(400, "未知日志类别")
    return {"files": logs.list_files(cat), "categories": list(logs.CATEGORIES)}


@router.get("/logs/tail")
def logs_tail(file: str = Query(...), lines: int = 300) -> Dict[str, Any]:
    try:
        return logs.tail_file(file, lines)
    except FileNotFoundError:
        raise HTTPException(404, "日志文件不存在或已被清理")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/logs/download")
def logs_download(file: str = Query(...)) -> Response:
    try:
        p = logs._resolve(file)
        data = p.read_bytes()
    except FileNotFoundError:
        raise HTTPException(404, "日志文件不存在或已被清理")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return Response(
        content=data,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="%s"' % p.name,
            "Cache-Control": "no-store",
        },
    )


@router.get("/logs/diagnostics")
def logs_diagnostics(redact_paths: int = 0, include_access: int = 0) -> Response:
    """一键诊断包（zip）：日志 + 脱敏配置 + 环境信息，便于反馈问题。"""
    fname, data = logs.build_diagnostics(
        redact_paths=bool(redact_paths), include_access=bool(include_access))
    return Response(
        content=data,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="%s"' % fname,
            "Cache-Control": "no-store",
        },
    )


@router.post("/logs/clear")
def logs_clear() -> Dict[str, Any]:
    res = logs.clear_logs()
    return {"ok": True, **res}


@router.post("/logs/level")
def logs_set_level(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    lv = str(payload.get("level") or "").strip().upper()
    try:
        cur = logs.set_level(lv)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "level": cur, "note": "仅本次运行生效，重启后恢复配置值"}


@router.post("/logs/open-dir")
def logs_open_dir() -> Dict[str, Any]:
    if not getattr(sys, "frozen", False):
        raise HTTPException(400, "仅打包版（exe）支持打开日志目录")
    d = logs.logs_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.startfile(str(d))  # type: ignore[attr-defined]
    except Exception as exc:
        raise HTTPException(500, "打开日志目录失败：%s" % str(exc)[:120])
    return {"ok": True, "dir": str(d)}
