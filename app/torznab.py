# -*- coding: utf-8 -*-
"""Torznab 资源候选：调用 Prowlarr / Jackett 的标准 Torznab 搜索接口。

只拿候选条目给用户跳转或复制磁力链接，不下载、不自动转存；接口密钥只存在
服务端配置里，返回给前端的链接会剥掉 ``apikey`` 查询参数，磁力优先用 infohash 现拼。
失败一律降级为空候选 + 错误说明，不影响订阅提醒本身。
"""
from __future__ import annotations

from typing import Any, Dict, List
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

from .config import load_config

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "url": "",            # 例：http://127.0.0.1:9696/1/api （Prowlarr indexer）或 Jackett .../api/v2.0/indexers/all/results/torznab/api
    "api_key": "",
    "categories": "",     # 可选，逗号分隔，如 6000,7000
    "limit": 10,
    "timeout": 8,
}


def config(cfg: Dict[str, Any] | None = None) -> Dict[str, Any]:
    full = cfg if cfg is not None else load_config()
    out = dict(DEFAULTS)
    raw = full.get("torznab") if isinstance(full.get("torznab"), dict) else {}
    for k in DEFAULTS:
        if k in raw and raw.get(k) is not None:
            out[k] = raw[k]
    return out


def status(cfg: Dict[str, Any] | None = None) -> Dict[str, Any]:
    t = config(cfg)
    return {"enabled": bool(t["enabled"]), "configured": bool(t["enabled"] and str(t["url"] or "").strip()),
            "url": str(t["url"] or ""), "has_key": bool(str(t["api_key"] or "").strip()),
            "categories": str(t["categories"] or ""), "limit": int(t["limit"] or 10)}


def _strip_key(url: str, api_key: str = "") -> str:
    try:
        sp = urlsplit(str(url or ""))
        q = [(k, v) for k, v in parse_qsl(sp.query, keep_blank_values=True)
             if k.lower() != "apikey"]
        return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(q), ""))
    except Exception:
        return str(url or "")


def _local(tag: str) -> str:
    t = str(tag or "")
    return t.rsplit("}", 1)[-1].lower()


def search(cfg: Dict[str, Any] | None, query: str, limit: int = 0) -> Dict[str, Any]:
    t = config(cfg)
    base = str(t.get("url") or "").strip()
    q = str(query or "").strip()
    if not t.get("enabled") or not base or not q:
        return {"items": [], "error": ""}
    try:
        n = max(1, min(50, int(limit or t.get("limit") or 10)))
    except (TypeError, ValueError):
        n = 10
    sp = urlsplit(base)
    params = [(k, v) for k, v in parse_qsl(sp.query, keep_blank_values=True)
              if k.lower() not in ("t", "q", "cat", "limit", "apikey")]
    params.extend([("t", "search"), ("q", q)])
    if str(t.get("categories") or "").strip():
        params.append(("cat", str(t["categories"]).strip()))
    params.append(("limit", str(n)))
    if str(t.get("api_key") or "").strip():
        params.append(("apikey", str(t["api_key"]).strip()))
    url = urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(params), ""))
    api_key = str(t.get("api_key") or "")
    try:
        import requests
        from .config import outbound_verify_tls
        from .proxy import proxies_for
        resp = requests.get(url, timeout=max(2, int(t.get("timeout") or 8)),
                            verify=outbound_verify_tls(),
                            proxies=proxies_for(url),
                            headers={"User-Agent": "AVM/1.0"})
        if resp.status_code >= 400:
            return {"items": [], "error": "Torznab 返回 HTTP %d" % resp.status_code}
        import xml.etree.ElementTree as ET
        root = ET.fromstring(resp.content)
    except Exception as e:  # noqa: BLE001
        return {"items": [], "error": "Torznab 请求失败：%s" % str(e)[:160]}

    items: List[Dict[str, Any]] = []

    def _text(el, tag: str) -> str:
        node = el.find(tag)
        return str(node.text or "").strip() if node is not None else ""

    for el in root.iter():
        if _local(el.tag) != "item":
            continue
        title = _text(el, "title") or _text(el, "description") or "Torznab 结果"
        link = _text(el, "link")
        guid = _text(el, "guid")
        size = 0
        try:
            size = int(_text(el, "size") or 0)
        except ValueError:
            size = 0
        enc = el.find("enclosure")
        if enc is not None:
            if not size:
                try:
                    size = int(str(enc.attrib.get("length") or 0))
                except ValueError:
                    size = 0
            link = link or str(enc.attrib.get("url") or "")
        attrs: Dict[str, str] = {}
        for child in el:
            if _local(child.tag) != "attr":
                continue
            nm = str(child.attrib.get("name") or "").lower()
            if nm:
                attrs[nm] = str(child.attrib.get("value") or "")
        magnet = str(attrs.get("magneturl") or "").strip()
        infohash = str(attrs.get("infohash") or "").strip()
        if not magnet and infohash:
            magnet = "magnet:?xt=urn:btih:%s&dn=%s" % (infohash, quote_plus(title[:120]))
        seeders = 0
        for k in ("seeders", "seeds"):
            if attrs.get(k):
                try:
                    seeders = int(attrs[k])
                    break
                except ValueError:
                    pass
        link_clean = _strip_key(link, api_key)
        guid_clean = _strip_key(guid, api_key) if guid.startswith("http") else guid
        items.append({
            "source": "torznab", "title": title[:200], "kind": "torznab",
            "page_url": "", "link": link_clean, "magnet": magnet, "guid": guid_clean,
            "size": size, "seeders": seeders,
        })
        if len(items) >= n:
            break
    return {"items": items, "error": ""}
