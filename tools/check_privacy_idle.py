# -*- coding: utf-8 -*-
"""隐私锁回归：idle_lock_minutes=0 时，页面不应自动进入空闲锁定。

这是给开发/验收用的最小脚本，只验证「0 = 永不自动锁」这一条最容易复发的规则。
10 分钟阈值的验证需要真实等待，手工在浏览器里做即可（见 docs/安全与隐私设计.md）。

用法：
    python tools/check_privacy_idle.py                    # 默认观察 90 秒
    python tools/check_privacy_idle.py --seconds 30       # 快速冒烟
    python tools/check_privacy_idle.py --url http://127.0.0.1:5173 --api http://127.0.0.1:8770

依赖：playwright（仅本脚本需要，不属于应用运行依赖）。
令牌从 data/access_token.txt 读取，不会打印到控制台。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN_FILE = ROOT / "data" / "access_token.txt"


def api(base: str, path: str, token: str, method: str = "GET", body=None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "X-Access-Token": token},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def main() -> int:
    parser = argparse.ArgumentParser(description="验证隐私锁 idle=0 不会自动锁定")
    parser.add_argument("--url", default="http://127.0.0.1:5173", help="前端页面地址")
    parser.add_argument("--api", default="http://127.0.0.1:8770", help="后端 API 地址")
    parser.add_argument("--seconds", type=int, default=90, help="观察时长（秒）")
    parser.add_argument("--browser", help="Chromium 可执行文件；默认自动找 Chrome / Edge")
    args = parser.parse_args()

    if not TOKEN_FILE.exists():
        print("找不到 data/access_token.txt，请先启动一次服务生成令牌")
        return 2
    token = TOKEN_FILE.read_text(encoding="utf-8-sig").strip()
    if not token:
        print("data/access_token.txt 是空的")
        return 2

    api_base = args.api.rstrip("/")
    cfg = api(api_base, "/api/config", token).get("privacy") or {}
    idle = int(cfg.get("idle_lock_minutes") or 0)
    if idle != 0:
        print("跳过：当前 idle_lock_minutes=%d，本回归只验证 0 的场景" % idle)
        return 0

    # 先解锁，保证观察窗口从一个干净状态开始
    api(api_base, "/api/privacy/unlock", token, "POST", {"credential": token})

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("缺少 playwright，请先 pip install playwright 并安装浏览器")
        return 2

    exe = args.browser
    if not exe:
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        ]
        exe = next((c for c in candidates if Path(c).exists()), "")
    if not exe or not Path(exe).exists():
        print("找不到 Chromium 浏览器：传 --browser 指定路径，或执行 playwright install chromium")
        return 2

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=exe)
        page = browser.new_page()
        try:
            page.goto(args.url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            deadline = time.time() + max(1, args.seconds)
            while time.time() < deadline:
                page.wait_for_timeout(5000)
                state = api(api_base, "/api/privacy/state", token)
                if state.get("locked"):
                    print("失败：配置 idle_lock_minutes=0，但页面在观察期内锁定了，原因=%s"
                          % state.get("reason", ""))
                    return 1
            print("通过：观察 %d 秒，idle_lock_minutes=0 未触发自动锁定" % args.seconds)
            return 0
        finally:
            browser.close()


if __name__ == "__main__":
    sys.exit(main())
