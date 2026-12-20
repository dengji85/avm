# -*- coding: utf-8 -*-
"""目录监控：盯住下载目录，一有新文件就自动触发增量扫描（下载完自动入库）。

设计取舍：
* **轮询而不是 watchdog**：不引入额外依赖，NAS / 网盘挂载目录上轮询也更可靠；
* 首次运行（没有状态文件）只建基线不触发，避免第一次打开就全量扫一遍；
* 快照落 ``data/watch_state.json``：关机期间下载完的文件，下次启动对比后仍会触发一次扫描；
* 触发扫描复用 ``api.SCAN`` 的状态与锁，和手动扫描 / 定时扫描互斥；
* ``library.watch_auto_scrape`` 打开时，扫描完成后顺带启动一次「补刮削」。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import DATA_DIR, load_config, video_exts

TRASH_DIR_NAME = ".avm_trash"
MAX_FILES = 20000

_lock = threading.Lock()
_status: Dict[str, Any] = {"last_check": 0, "files": 0, "pending": 0, "last_trigger": 0,
                           "last_trigger_files": 0, "running": False}


def _state_path() -> Path:
    return Path(DATA_DIR) / "watch_state.json"


def load_state() -> Optional[Dict[str, List[Any]]]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_state(snap: Dict[str, List[Any]]) -> None:
    try:
        Path(DATA_DIR).mkdir(parents=True, exist_ok=True)
        _state_path().write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def snapshot(dirs: List[str], exts: List[str], ignore_suffixes=(),
             ignore_keywords=(), ignore_dirs=()) -> Dict[str, List[Any]]:
    """扫一遍监控目录：{路径: [mtime, size]}。

    跳过回收站目录、下载器临时文件、命中 ignore_keywords 的文件名与 ignore_dirs 的目录。
    """
    ignores = tuple(str(s).lower() for s in (ignore_suffixes or ()))
    kws = tuple(str(s).lower() for s in (ignore_keywords or ()) if str(s).strip())
    dir_ignores = {str(s).lower() for s in (ignore_dirs or ()) if str(s).strip()}
    out: Dict[str, List[Any]] = {}
    for root in dirs:
        if not root or not os.path.isdir(root):
            continue
        stack = [root]
        while stack and len(out) < MAX_FILES:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                low_dir = entry.name.lower()
                                if low_dir == TRASH_DIR_NAME or low_dir in dir_ignores:
                                    continue
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                low = entry.name.lower()
                                if ignores and low.endswith(ignores):
                                    continue
                                if kws and any(k in low for k in kws):
                                    continue
                                ext = Path(entry.name).suffix.lower().lstrip(".")
                                if ext not in exts:
                                    continue
                                st = entry.stat()
                                out[entry.path] = [int(st.st_mtime), int(st.st_size)]
                        except OSError:
                            continue
            except OSError:
                continue
    return out


def _trigger_scan(auto_scrape: bool, dirs: Optional[List[str]] = None) -> bool:
    """触发一次增量扫描（与手动扫描共享 SCAN 锁）。下载目录不在媒体库路径下也会一并扫。"""
    from . import scanner
    from .api import SCAN
    if SCAN.running:
        return False
    if not SCAN.start():
        return False

    def _run() -> None:
        try:
            scanner.run_scan(progress_cb=SCAN.update, incremental=True, auto_cleanup=True,
                             extra_roots=list(dirs or []))
            SCAN.finish("目录监控：自动扫描完成")
        except Exception as e:  # noqa: BLE001
            SCAN.error(str(e))
            SCAN.finish("目录监控：自动扫描失败：" + str(e))
        if auto_scrape:
            try:
                from . import scraper
                scraper.start_scrape_async(None, "missing")
            except Exception:  # noqa: BLE001 刮削起不来不影响入库
                pass

    threading.Thread(target=_run, daemon=True).start()
    return True


def status() -> Dict[str, Any]:
    with _lock:
        return dict(_status)


def _loop() -> None:
    state = load_state()          # 上次快照（None = 首次运行，只建基线）
    while True:
        try:
            cfg = load_config()
            lib = cfg.get("library") or {}
            if not lib.get("watch_enabled"):
                time.sleep(10)
                continue
            interval = max(3, int(lib.get("watch_interval_sec") or 15))
            dirs = [str(d) for d in (lib.get("watch_dirs") or []) if str(d).strip()]
            if not dirs:
                time.sleep(interval)
                continue
            exts = {e.lower().lstrip(".") for e in video_exts(cfg)}
            snap = snapshot(dirs, exts, lib.get("ignore_suffixes") or (),
                            lib.get("ignore_keywords") or (), lib.get("ignore_dirs") or ())
            with _lock:
                _status["last_check"] = int(time.time())
                _status["files"] = len(snap)
            if state is None:
                state = snap
                save_state(state)
            else:
                changed = [p for p, v in snap.items() if state.get(p) != v]
                with _lock:
                    _status["pending"] = len(changed)
                if changed:
                    if _trigger_scan(bool(lib.get("watch_auto_scrape")), dirs):
                        with _lock:
                            _status["last_trigger"] = int(time.time())
                            _status["last_trigger_files"] = len(changed)
                        state = snap
                        save_state(state)
                    # 没触发成功（已有扫描在跑）：保留旧基线，下一轮再比
                else:
                    state = snap
                    save_state(state)
            time.sleep(interval)
        except Exception:  # noqa: BLE001 监控线程不能死
            time.sleep(15)


def start() -> None:
    """启动目录监控线程（main.py 启动钩子调用）。"""
    with _lock:
        if _status.get("running"):
            return
        _status["running"] = True
    threading.Thread(target=_loop, name="dir-watch", daemon=True).start()
