# -*- coding: utf-8 -*-
"""数据源体检回归检查（无网络、纯 mock）：

1. 镜像地址强制直连（绕过全局/环境代理）；
2. 镜像返回反爬验证页时自动回退原站并走代理；
3. 数据源 direct=True 时原站也强制直连；
4. blocked / neterr 诊断归类与 hint_key 正确；
5. 一键全测包含所有数据源（未启用的标 disabled）与 summary 计数。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="avm_scrtest_")
os.environ["AVM_DATA_DIR"] = _TMP

from app import scraper_test  # noqa: E402
from app.proxy import proxies_for  # noqa: E402

VALID = (
    '<html><head><title>Test</title></head><body>'
    '<h3>Test Title ABC-001</h3>'
    '<div id="cover"><img src="/pics/cover/abc.jpg"></div>'
    '<div class="info"><p><span class="header">發行日期：</span>2024-01-01</p></div>'
    '</body></html>'
)
BLOCKED = (
    '<html><head><title>Just a moment...</title></head>'
    '<body><div id="challenge-form">cf-browser-verification __cf_chl</div></body></html>'
)


class Resp:
    def __init__(self, status=200, text=VALID):
        self.status_code = status
        self.text = text
        self.encoding = "utf-8"
        self.charset_encoding = "utf-8"

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError("status %d" % self.status_code, response=self)


CFG = {
    "network": {"proxy": "http://127.0.0.1:7890"},
    "scraper": {
        "timeout": 10,
        "order": ["javbus"],
        "javbus": {
            "enabled": True, "base_url": "https://www.javbus.com",
            "mirrors": ["https://mirror.example.com"], "direct": False, "cookie": "",
        },
    },
}


def main() -> int:
    assert proxies_for("https://example.com", force_direct=True) == {"http": None, "https": None}
    assert proxies_for("https://example.com", override="http://127.0.0.1:7890") == {
        "http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}

    # 1) 镜像直连成功，不碰原站与代理
    calls = []

    def fake_mirror_ok(url, **kw):
        calls.append({"url": url, "proxies": kw.get("proxies")})
        return Resp(200, VALID) if "mirror.example.com" in url else Resp(500, "boom")

    with patch("requests.get", side_effect=fake_mirror_ok):
        r = scraper_test.run({"providers": ["javbus"], "code": "ABC-001",
                              "override": CFG, "check_cover": False})
    res = r["results"][0]
    assert r["ok"] and res["status"] == "ok" and res["channel"] == "mirror", res
    assert res["host"] == "mirror.example.com" and res["fields"].get("title") == "Test Title ABC-001", res
    assert calls[0]["url"] == "https://mirror.example.com/ABC-001"
    assert calls[0]["proxies"] == {"http": None, "https": None}

    # 2) 镜像被拦 → 原站经全局代理成功，attempts 记录两段过程
    calls.clear()

    def fake_blocked_mirror(url, **kw):
        calls.append({"url": url, "proxies": kw.get("proxies")})
        return Resp(200, BLOCKED) if "mirror.example.com" in url else Resp(200, VALID)

    with patch("requests.get", side_effect=fake_blocked_mirror):
        r = scraper_test.run({"providers": ["javbus"], "code": "ABC-001",
                              "override": CFG, "check_cover": False})
    res = r["results"][0]
    assert r["ok"] and res["channel"] == "proxy" and res["host"] == "www.javbus.com", res
    assert len(res["attempts"]) == 2 and res["attempts"][0]["via"] == "mirror", res["attempts"]
    assert res["attempts"][0]["error"], res["attempts"][0]
    assert res["attempts"][1]["via"] == "base" and res["attempts"][1]["route"] == "proxy"
    assert calls[0]["proxies"] == {"http": None, "https": None}
    assert calls[1]["proxies"] == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}

    # 3) direct=True：原站也直连
    cfg_direct = json.loads(json.dumps(CFG))
    cfg_direct["scraper"]["javbus"]["mirrors"] = []
    cfg_direct["scraper"]["javbus"]["direct"] = True
    calls.clear()
    with patch("requests.get", side_effect=fake_blocked_mirror):
        r = scraper_test.run({"providers": ["javbus"], "code": "ABC-001",
                              "override": cfg_direct, "check_cover": False})
    res = r["results"][0]
    assert r["ok"] and res["channel"] == "direct", res
    assert calls[0]["proxies"] == {"http": None, "https": None}

    # 4) 全部被拦 / 网络失败分类
    with patch("requests.get", side_effect=lambda url, **kw: Resp(200, BLOCKED)):
        r = scraper_test.run({"providers": ["javbus"], "code": "ABC-001",
                              "override": CFG, "check_cover": False})
    res = r["results"][0]
    assert res["status"] == "blocked" and res["hint_key"] == "blocked_cookie", res

    def raise_conn(url, **kw):
        import requests
        raise requests.exceptions.ConnectionError("boom connection")

    with patch("requests.get", side_effect=raise_conn):
        r = scraper_test.run({"providers": ["javbus"], "code": "ABC-001",
                              "override": CFG, "check_cover": False})
    res = r["results"][0]
    assert res["status"] == "neterr" and res["hint_key"].startswith("neterr"), res

    # 4b) HTTP 403 归为被拦截，不被「换代理」措辞误判成网络错误
    with patch("requests.get", side_effect=lambda url, **kw: Resp(403, "Forbidden")):
        r = scraper_test.run({"providers": ["javbus"], "code": "ABC-001",
                              "override": CFG, "check_cover": False})
    res = r["results"][0]
    assert res["status"] == "blocked" and res["hint_key"] == "blocked_cookie", res
    assert res["http_status"] == 403, res

    # 4c) 能收录该番号的源严格按用户番号测，不换号
    with patch("requests.get", side_effect=fake_blocked_mirror):
        r = scraper_test.run({"providers": ["fc2db"], "code": "FC2-PPV-1234567",
                              "override": CFG, "check_cover": False})
    res = r["results"][0]
    assert res["code"] == "FC2-PPV-1234567" and not res["auto_code"], res

    # 5) 一键全测：所有注册源都有结果，未启用的标 disabled
    with patch("requests.get", side_effect=fake_mirror_ok), \
            patch("app.providers.avwiki.cdp_fetch", return_value=""):
        r = scraper_test.run({"code": "ABC-001", "override": CFG, "check_cover": False})
    ids = {x["provider"] for x in r["results"]}
    assert {"javbus", "javdb", "fc2db", "avwiki", "local_nfo", "metatube",
            "http_json", "http_html"} <= ids, ids
    assert r["summary"]["total"] == len(r["results"])
    assert any(x["status"] == "disabled" for x in r["results"])
    by_id = {x["provider"]: x for x in r["results"]}
    # 不适用于专用源的普通番号自动换用适配 test_code，并带 auto_code 标记
    assert by_id["fc2db"]["code"] == "FC2-PPV-4936167" and by_id["fc2db"]["auto_code"], by_id["fc2db"]
    assert by_id["avwiki"]["code"] == "MFC-354" and by_id["avwiki"]["auto_code"], by_id["avwiki"]

    print("SCRAPER_SOURCE_CHECKS_OK")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
