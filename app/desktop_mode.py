# -*- coding: utf-8 -*-
"""打包版无控制台运行模式（Windows 桌面版）的辅助。

打包版用 ``--windowed`` 构建：双击 exe 不弹黑框，托盘图标 + 浏览器是唯一入口。
日志落盘（分类、脱敏、清理、诊断包）统一在 ``app/logs.py``，这里只保留：

* **windowed 判定**：读自身 exe 的 PE 头（GUI 子系统），不能只看 ``sys.stdout is None``
  —— 被调度器 / 脚本以重定向方式拉起时 stdout 仍是个文件句柄，但 exe 仍无控制台；
* **子进程不闪黑框**：windowed 进程没有控制台可继承，ffmpeg / ffprobe 等控制台子进程
  会各自弹一个黑框。统一给 ``subprocess.Popen`` 注入 ``CREATE_NO_WINDOW``；
* **启动失败可见**：双击后起不来（端口占用、数据目录不可写等）时弹系统提示框
  并指向日志目录，避免「双击没反应」。

源码运行（``python run.py``）与控制台构建不走这里，保持原样。
"""
from __future__ import annotations

import os
import sys

# 在 import 时判定一次（logs.setup 之后 sys.stdout 会被替换成日志流）。
def _exe_is_windowed() -> bool:
    """读自身 exe 的 PE 头：子系统为 GUI(2) 即 --windowed 构建。"""
    try:
        import struct
        with open(sys.executable, "rb") as f:
            head = f.read(8192)
        if head[:2] != b"MZ":
            return False
        pe = struct.unpack_from("<I", head, 0x3C)[0]
        if pe + 24 + 70 > len(head):
            return False
        return struct.unpack_from("<H", head, pe + 24 + 68)[0] == 2  # IMAGE_SUBSYSTEM_WINDOWS_GUI
    except Exception:
        return False


WINDOWED = bool(getattr(sys, "frozen", False)) and (sys.stdout is None or _exe_is_windowed())

_PATCHED = False


def suppress_child_consoles() -> bool:
    """windowed 模式下让所有子进程带 CREATE_NO_WINDOW，避免 ffmpeg 等闪黑框。

    只改 ``subprocess.Popen.__init__``（``subprocess.run/call/check_output`` 最终都走它），
    幂等；非 windowed 模式直接跳过。
    """
    global _PATCHED
    if _PATCHED or os.name != "nt" or not WINDOWED:
        return False
    import subprocess

    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    orig_init = subprocess.Popen.__init__

    def _patched_init(self, *args, **kwargs):
        try:
            flags = int(kwargs.get("creationflags") or 0)
        except Exception:
            flags = 0
        kwargs["creationflags"] = flags | no_window
        return orig_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _patched_init
    _PATCHED = True
    return True


def report_fatal(message: str) -> None:
    """windowed 打包版致命错误提示：写日志 + 系统弹窗（指明日志目录）。"""
    text = str(message or "").strip()
    try:
        print(text)
    except Exception:
        pass
    if not WINDOWED or os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        body = text[-1200:] if len(text) > 1200 else text
        try:
            from . import logs
            log_dir = str(logs.logs_dir())
        except Exception:
            log_dir = "data/logs"
        fn = ctypes.windll.user32.MessageBoxW
        fn.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
        fn.restype = ctypes.c_int
        fn(None, "%s\n\n日志目录：%s" % (body, log_dir), "片匣 AVM", 0x10)  # MB_ICONERROR
    except Exception:
        pass
