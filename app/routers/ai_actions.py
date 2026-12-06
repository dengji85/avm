# -*- coding: utf-8 -*-
"""AI 助手待确认变更接口：列表 / 详情 / 应用 / 撤销 / 取消。

应用与撤销必须由前端按钮触发；这些端点不在 agent 的 tool 清单里，模型
无法自行确认。鉴权沿用全局访问令牌中间件。
"""
from __future__ import annotations

import time
from collections import defaultdict, deque
from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException, Request

from .. import ai_actions

router = APIRouter()

# 应用 / 撤销按客户端限速：本地单用户够用，也能挡住脚本反复点
_RATE_LIMIT = 10
_RATE_WINDOW = 60.0
_RATE_HITS: Dict[str, deque] = defaultdict(deque)


def _rate_limit(request: Request, action: str) -> None:
    host = (request.client.host if request.client else "") or "local"
    key = f"{action}:{host}"
    now = time.monotonic()
    hits = _RATE_HITS[key]
    while hits and now - hits[0] > _RATE_WINDOW:
        hits.popleft()
    if len(hits) >= _RATE_LIMIT:
        raise HTTPException(429, "操作太频繁，请稍后再试")
    hits.append(now)


def _fail(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(404, str(exc).strip("'"))
    if isinstance(exc, ai_actions.ActionPermission):
        return HTTPException(403, str(exc))
    if isinstance(exc, ai_actions.ActionConflict):
        return HTTPException(409, str(exc))
    if isinstance(exc, (ai_actions.ActionError, ValueError)):
        return HTTPException(400, str(exc))
    return HTTPException(400, str(exc))


@router.get("/ai/actions")
def list_actions(status: str = "", limit: int = 50) -> Dict[str, Any]:
    return {"items": ai_actions.list_actions(limit=limit, status=status)}


@router.get("/ai/actions/{action_id}")
def get_action(action_id: int) -> Dict[str, Any]:
    try:
        return {"item": ai_actions.get_action(action_id)}
    except Exception as exc:  # noqa: BLE001 统一转中文
        raise _fail(exc)


@router.post("/ai/actions/{action_id}/apply")
def apply_action(action_id: int, request: Request,
                 payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    nonce = str((payload or {}).get("nonce") or "").strip()
    if not nonce:
        raise HTTPException(400, "缺少确认信息 nonce")
    accept = payload.get("accept")
    if accept is not None and not isinstance(accept, list):
        raise HTTPException(400, "accept 必须是路径数组")
    _rate_limit(request, "apply")
    try:
        return {"ok": True,
                "action": ai_actions.apply_action(action_id, nonce, accept=accept)}
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.post("/ai/actions/{action_id}/test-samples")
def test_samples(action_id: int, payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    try:
        return {"ok": True,
                "result": ai_actions.test_action_samples(
                    action_id, limit=int((payload or {}).get("limit") or 20))}
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.post("/ai/actions/{action_id}/undo")
def undo_action(action_id: int, request: Request) -> Dict[str, Any]:
    _rate_limit(request, "undo")
    try:
        return {"ok": True, "action": ai_actions.undo_action(action_id)}
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.post("/ai/actions/{action_id}/cancel")
def cancel_action(action_id: int) -> Dict[str, Any]:
    try:
        return {"ok": True, "action": ai_actions.cancel_action(action_id)}
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)
