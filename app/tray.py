# -*- coding: utf-8 -*-
"""桌面集成：Windows 系统托盘图标与开机自启（其它平台 / 容器 / 源码运行自动跳过）。

打包版（frozen exe，``--windowed`` 无控制台）里托盘是唯一的常驻入口：

* 右键菜单：打开片匣（带一次性登录短链，免登录页）/ 打开数据目录 / 退出；
* 托盘固定启用，不提供关闭开关 —— 无控制台模式下关掉托盘就没有可见的退出入口了；
* 开机自启写 ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run``，
  值为 ``"exe" --no-browser``：开机静默进托盘，不弹浏览器。
"""
from __future__ import annotations

import os
import sys
import threading
import webbrowser

from .config import DATA_DIR, IN_CONTAINER, WEB_DIR, load_config, update_config

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "AVM"

_ACTIVE = False


def tray_supported() -> bool:
    """托盘只在打包版（frozen）Windows 桌面环境启用；源码运行保留控制台。"""
    return sys.platform == "win32" and not IN_CONTAINER and bool(getattr(sys, "frozen", False))


def active() -> bool:
    """托盘图标循环是否真的启动成功（供 /api/server/desktop 验证）。"""
    return bool(_ACTIVE)


def autostart_supported() -> bool:
    return sys.platform == "win32" and not IN_CONTAINER and bool(getattr(sys, "frozen", False))


def autostart_command() -> str:
    """开机自启的命令行：无控制台构建下静默进托盘，不自动打开浏览器。"""
    return '"%s" --no-browser' % sys.executable


def autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, RUN_VALUE)
        return True
    except Exception:
        return False


def set_autostart(enabled: bool) -> bool:
    """开 / 关开机自启（仅打包版）。返回是否生效。"""
    if not autostart_supported():
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, RUN_VALUE)
                except FileNotFoundError:
                    pass
        update_config({"ui": {"auto_start": bool(enabled)}})
        return True
    except Exception:
        return False


def _make_icon():
    """兜底图标：没有 favicon.ico 时画一个简单的 64x64 图标。"""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (64, 64), (17, 24, 39))
    d = ImageDraw.Draw(img)
    d.rectangle([10, 14, 54, 50], outline=(79, 140, 255), width=4)
    d.rectangle([10, 14, 54, 24], fill=(79, 140, 255))
    d.ellipse([27, 29, 37, 39], fill=(240, 244, 255))
    return img


def _load_icon():
    """优先用网页端的 favicon.ico（多尺寸 ico，和 exe 图标一致）。"""
    try:
        from PIL import Image
        p = WEB_DIR / "favicon.ico"
        if p.is_file():
            im = Image.open(p)
            return im.convert("RGBA")
    except Exception:
        pass
    return _make_icon()


def open_ui(url: str) -> None:
    """用默认浏览器打开界面；本机也要令牌，优先带一次性登录短链（5 分钟、用一次失效）。"""
    target = url
    try:
        if bool((load_config().get("server") or {}).get("token_required", True)):
            from . import auth
            target = "%s?c=%s" % (url, auth.new_login_link())
    except Exception:
        target = url
    try:
        webbrowser.open(target)
    except Exception:
        pass


def quit_app(code: int = 0) -> None:
    """统一退出入口：托盘菜单与网页「退出服务」共用。"""
    try:
        from . import metatube
        metatube.shutdown()
    except Exception:
        pass
    os._exit(code)


def _open_data_dir() -> None:
    try:
        os.startfile(str(DATA_DIR))  # noqa: S606 - Windows only
    except Exception:
        try:
            webbrowser.open(DATA_DIR.as_uri())
        except Exception:
            pass


def _run_tray(url: str) -> None:
    global _ACTIVE
    try:
        import pystray
    except Exception:
        return

    def _open(icon, item):
        open_ui(url)

    def _data(icon, item):
        _open_data_dir()

    def _quit(icon, item):
        try:
            icon.stop()
        except Exception:
            pass
        quit_app()

    def _setup(icon):
        global _ACTIVE
        try:
            icon.visible = True
            _ACTIVE = True
        except Exception:
            pass

    try:
        icon = pystray.Icon(
            "avm", _load_icon(), "片匣 AVM",
            pystray.Menu(
                pystray.MenuItem("打开片匣", _open, default=True),
                pystray.MenuItem("打开数据目录", _data),
                pystray.MenuItem("退出", _quit),
            ),
        )
        icon.run(setup=_setup)
    except Exception:
        pass
    finally:
        _ACTIVE = False


def start(url: str) -> bool:
    """启动托盘图标（后台线程）。非打包版 / 非 Windows / 容器返回 False。"""
    if not tray_supported():
        return False
    threading.Thread(target=_run_tray, args=(url,), name="tray", daemon=True).start()
    return True
