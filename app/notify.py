# -*- coding: utf-8 -*-
"""统一通知出口：把片匣里发生的事推到用户配置的渠道。

事件（可在设置里逐项开关）：
- ``subscription_new``  订阅发现新片
- ``scan_done``         媒体库扫描完成（有新增）
- ``disk_alert``        存储位置不可用（外接盘 / NAS 掉线）
- ``task_done``         后台任务完成（批量海报 / 整库重算标签）
- ``backup_done``       全量备份 / 恢复完成或失败

渠道类型：webhook（通用 JSON POST）/ bark / ntfy / telegram / wecom / feishu。

约定：
* 发送一律异步（``submit_task``），网络失败只记日志，不影响主流程；
* 同一事件 + 同一 key 在 ``DEDUPE_SEC`` 内只发一次，避免一次扫描刷屏；
* 渠道里的密钥字段（url / token / key）不回显给前端，见 ``mask_channels``。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .config import load_config
from .proxy import proxies_for
from .threadpool import submit_task

CHANNEL_TYPES = ("webhook", "bark", "ntfy", "telegram", "wecom", "feishu")
EVENT_KEYS = ("subscription_new", "scan_done", "disk_alert", "task_done", "backup_done")
DEFAULT_EVENTS: Dict[str, bool] = {
    "subscription_new": True,
    "scan_done": True,
    "disk_alert": True,
    "task_done": False,
    "backup_done": True,
}
# 渠道配置里属于凭据的字段：不回显，保存时留空 = 不修改
SECRET_FIELDS = ("url", "token", "key")

DEDUPE_SEC = 60
_LOG_MAX = 50

_lock = threading.Lock()
_last: Dict[str, float] = {}
_log: List[Dict[str, Any]] = []


# ------------------------------------------------------------------ 发送实现

def _post_json(url: str, payload: Dict[str, Any], headers: Optional[Dict[str, str]] = None,
               timeout: int = 10) -> None:
    import requests
    resp = requests.post(url, json=payload, headers=headers or {}, timeout=timeout,
                         proxies=proxies_for(url))
    if resp.status_code >= 400:
        raise RuntimeError("HTTP %d" % resp.status_code)


def _full_text(title: str, body: str, url: str = "") -> str:
    text = str(title or "").strip()
    if body:
        text = (text + "\n" + str(body)).strip()
    if url and str(url).startswith(("http://", "https://")):
        text += "\n" + str(url)
    return text


def _send_one(ch: Dict[str, Any], event: str, title: str, body: str, url: str = "") -> Tuple[bool, str]:
    """按渠道类型发一条。返回 (ok, error)。"""
    kind = str(ch.get("type") or "webhook")
    try:
        if kind == "webhook":
            target = str(ch.get("url") or "").strip()
            if not target:
                return False, "未配置 Webhook 地址"
            _post_json(target, {
                "app": "avm", "event": event, "title": title, "body": body,
                "url": url, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
        elif kind == "bark":
            server = str(ch.get("server") or "https://api.day.app").strip().rstrip("/")
            key = str(ch.get("key") or "").strip()
            if not key:
                return False, "未配置 Bark 设备 Key"
            payload = {"device_key": key, "title": title, "body": body,
                       "group": str(ch.get("group") or "AVM")}
            if url:
                payload["url"] = url
            _post_json(server + "/push", payload)
        elif kind == "ntfy":
            server = str(ch.get("server") or "https://ntfy.sh").strip().rstrip("/")
            topic = str(ch.get("topic") or "").strip()
            if not topic:
                return False, "未配置 ntfy 主题"
            payload = {"topic": topic, "title": title, "message": body, "tags": ["avm"]}
            if url:
                payload["click"] = url
            headers = {}
            token = str(ch.get("token") or "").strip()
            if token:
                headers["Authorization"] = "Bearer " + token
            _post_json(server, payload, headers=headers)
        elif kind == "telegram":
            token = str(ch.get("token") or "").strip()
            chat_id = str(ch.get("chat_id") or "").strip()
            if not token or not chat_id:
                return False, "未配置 Telegram Bot Token / Chat ID"
            _post_json("https://api.telegram.org/bot%s/sendMessage" % token, {
                "chat_id": chat_id, "text": _full_text(title, body, url),
                "disable_web_page_preview": True,
            })
        elif kind == "wecom":
            target = str(ch.get("url") or "").strip()
            if not target:
                return False, "未配置企业微信机器人地址"
            _post_json(target, {"msgtype": "text", "text": {"content": _full_text(title, body, url)}})
        elif kind == "feishu":
            target = str(ch.get("url") or "").strip()
            if not target:
                return False, "未配置飞书机器人地址"
            _post_json(target, {"msg_type": "text", "content": {"text": _full_text(title, body, url)}})
        else:
            return False, "未知渠道类型：%s" % kind
        return True, ""
    except Exception as exc:  # noqa: BLE001 单渠道失败不影响其它渠道
        return False, str(exc)[:200]


def _record(name: str, ok: bool, err: str) -> None:
    with _lock:
        _log.insert(0, {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "channel": name,
                        "ok": bool(ok), "error": err})
        del _log[_LOG_MAX:]


def _dispatch(channels: List[Dict[str, Any]], event: str, title: str, body: str, url: str) -> None:
    for ch in channels:
        name = str(ch.get("name") or ch.get("type") or "通知")
        ok, err = _send_one(ch, event, title, body, url)
        _record(name, ok, err)


# ------------------------------------------------------------------ 对外接口

def enabled_channels(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    cfg = cfg or load_config()
    ncfg = cfg.get("notify") or {}
    out = []
    for ch in ncfg.get("channels") or []:
        if isinstance(ch, dict) and ch.get("enabled", True):
            out.append(ch)
    return out


def event(name: str, title: str, body: str = "", url: str = "", key: str = "") -> bool:
    """触发一个通知事件。返回是否排进了发送队列（不等待网络）。"""
    try:
        cfg = load_config()
        ncfg = cfg.get("notify") or {}
        if not ncfg.get("enabled", True):
            return False
        events = ncfg.get("events") or {}
        if not events.get(name, DEFAULT_EVENTS.get(name, True)):
            return False
        channels = enabled_channels(cfg)
        if not channels:
            return False
        dedupe_key = "%s:%s" % (name, key)
        now = time.time()
        with _lock:
            prev = _last.get(dedupe_key, 0)
            if key and now - prev < DEDUPE_SEC:
                return False
            _last[dedupe_key] = now
        submit_task(_dispatch, channels, name, str(title or ""), str(body or ""), str(url or ""))
        return True
    except Exception:  # noqa: BLE001 通知失败绝不影响主流程
        return False


def send_test(channel: Dict[str, Any]) -> Dict[str, Any]:
    """同步发一条测试消息，供设置页「测试」按钮使用。"""
    ok, err = _send_one(channel, "test", "片匣测试通知", "这是一条来自片匣的测试消息。", "")
    _record(str(channel.get("name") or channel.get("type") or "测试"), ok, err)
    return {"ok": ok, "error": err}


def recent_log(limit: int = 20) -> List[Dict[str, Any]]:
    with _lock:
        return [dict(x) for x in _log[:max(1, int(limit or 20))]]


# ------------------------------------------------------------------ 配置读写辅助

def mask_channels(channels: Any) -> List[Dict[str, Any]]:
    """下发给前端前抹掉凭据：密钥字段清空，并用 ``*_set`` 标明是否已配置。"""
    out: List[Dict[str, Any]] = []
    for ch in channels or []:
        if not isinstance(ch, dict):
            continue
        item = {k: v for k, v in ch.items() if k not in SECRET_FIELDS}
        for f in SECRET_FIELDS:
            item[f] = ""
            item[f + "_set"] = bool(str(ch.get(f) or "").strip())
        out.append(item)
    return out


def merge_channels(incoming: Any, saved: Any) -> List[Dict[str, Any]]:
    """保存时合并：前端留空的密钥字段沿用已保存的值（按渠道 id 对应）。"""
    saved_by_id = {str(c.get("id")): c for c in (saved or []) if isinstance(c, dict) and c.get("id")}
    out: List[Dict[str, Any]] = []
    for ch in incoming or []:
        if not isinstance(ch, dict):
            continue
        item = dict(ch)
        old = saved_by_id.get(str(item.get("id") or "")) or {}
        for f in SECRET_FIELDS:
            if not str(item.get(f) or "").strip() and str(old.get(f) or "").strip():
                item[f] = old[f]
        out.append(item)
    return out
