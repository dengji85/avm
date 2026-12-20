# -*- coding: utf-8 -*-
"""通知出口的设置接口（渠道列表脱敏、保存、测试、最近发送记录）。

从 api.py 拆出：路由前缀仍是 /api。发送逻辑与渠道模板在 ``app/notify.py``。
"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Body, HTTPException

from .. import notify
from ..config import load_config, update_config

router = APIRouter()


@router.get("/notify/config")
def get_notify_config() -> Dict[str, Any]:
    """当前通知配置：渠道列表里的密钥字段已清空，用 ``*_set`` 标明是否已配置。"""
    ncfg = (load_config(refresh=True).get("notify") or {})
    events = dict(notify.DEFAULT_EVENTS)
    for k, v in (ncfg.get("events") or {}).items():
        if k in events:
            events[k] = bool(v)
    return {
        "enabled": bool(ncfg.get("enabled", True)),
        "events": events,
        "channels": notify.mask_channels(ncfg.get("channels") or []),
        "types": list(notify.CHANNEL_TYPES),
    }


@router.put("/notify/config")
def put_notify_config(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """保存通知配置。前端回传的渠道里密钥留空 = 沿用已保存的值。"""
    saved = (load_config(refresh=True).get("notify") or {})
    channels_in = payload.get("channels")
    if channels_in is not None and not isinstance(channels_in, list):
        raise HTTPException(400, "channels 必须是列表")
    channels = notify.merge_channels(channels_in or [], saved.get("channels") or [])
    # 渠道数量与基本字段校验（防止前端误传把配置写坏）
    clean: List[Dict[str, Any]] = []
    for i, ch in enumerate(channels):
        if not isinstance(ch, dict):
            continue
        kind = str(ch.get("type") or "webhook")
        if kind not in notify.CHANNEL_TYPES:
            raise HTTPException(400, "不支持的渠道类型：%s" % kind)
        item = dict(ch)
        item["type"] = kind
        item["id"] = str(item.get("id") or "ch%d" % (i + 1))
        item["name"] = str(item.get("name") or "").strip()[:60]
        item["enabled"] = bool(item.get("enabled", True))
        clean.append(item)
    events = {}
    for k in notify.EVENT_KEYS:
        events[k] = bool((payload.get("events") or {}).get(k, notify.DEFAULT_EVENTS.get(k, True)))
    update_config({"notify": {
        "enabled": bool(payload.get("enabled", True)),
        "events": events,
        "channels": clean,
    }})
    return get_notify_config()


@router.post("/notify/test")
def test_notify(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """发一条测试消息。传 ``channel`` 测单个渠道（未保存的也可测），不传测全部已启用渠道。"""
    saved = (load_config(refresh=True).get("notify") or {})
    ch = payload.get("channel")
    if isinstance(ch, dict):
        merged = notify.merge_channels([ch], saved.get("channels") or [])
        target = merged[0] if merged else ch
        return notify.send_test(target)
    results = []
    for item in notify.enabled_channels():
        results.append({"name": item.get("name") or item.get("type"),
                        **notify.send_test(item)})
    if not results:
        raise HTTPException(400, "还没有启用的通知渠道")
    return {"ok": all(r["ok"] for r in results), "results": results}


@router.get("/notify/log")
def notify_log(limit: int = 20) -> Dict[str, Any]:
    """最近的通知发送结果（内存态，最多保留 50 条）。"""
    return {"items": notify.recent_log(limit)}
