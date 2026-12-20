# -*- coding: utf-8 -*-
"""日志与诊断：分类落盘、脱敏、自动清理、访问日志折叠、诊断包导出。

目录（固定 ``data/logs/``）：

* ``app/``    主服务：启动/关闭、接口、uvicorn 错误
* ``task/``   后台任务：扫描、刮削、翻译、海报、整理、目录监控、通知、订阅
* ``error/``  WARNING 及以上 + 异常堆栈（跨类别汇总，排错第一入口）
* ``access/`` HTTP 访问日志（高频轮询自动折叠，静态资源 / 健康检查不记）
* ``diag/``   导出的诊断包 zip（只留最近 3 份）

日志行格式：``2026-12-20 15:30:01 [INFO] avm.task.scan: 消息``；所有出口统一过
脱敏（令牌 / 密钥 / Webhook 凭据 → ``***``）。

写入入口：模块里用 ``logging.getLogger("avm.task.xxx")``（后台任务）或
``logging.getLogger("avm.app")``（主服务），不要在后台轮询里用 print。
周期检查「无变化」只写 ``logger.debug``，有变化 / 动作 / 失败才写 INFO 以上。
"""
from __future__ import annotations

import copy
import io
import json
import logging
import os
import platform
import re
import sys
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

CATEGORIES = ("app", "task", "error", "access")
DIAG_KEEP = 3
DIAG_LOG_DAYS = 3
DIAG_LOG_MAX_BYTES = 30 * 1024 * 1024

_FILE_RE = re.compile(r"^(app|task|error|access)-(\d{4}-\d{2}-\d{2})(?:\.(\d+))?\.log$")

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "level": "INFO",
    "keep_days": 14,
    "error_keep_days": 30,
    "access_keep_days": 3,
    "max_file_mb": 10,
    "max_total_mb": 200,
    "capture_access": True,
    "access_fold_sec": 60,
    "access_slow_ms": 1000,
}

# ------------------------------------------------------------------ 脱敏
_REDACT_RULES = [
    # URL 查询参数里的凭据
    (re.compile(r"(?i)([?&](?:token|c|code|key|apikey|api_key|access_token|password|passwd|pwd|sig|signature)=)[^&\s\"'<>]+"),
     r"\1***"),
    # 请求头（兼容 "Authorization: Bearer xxx" 整体掩码）
    (re.compile(r"(?i)\b(X-Access-Token|X-API-Key|X-Auth-Token|Authorization)\s*[:=]\s*(?:Bearer\s+)?[^\s,;\"']+"),
     r"\1: ***"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{6,}"), "Bearer ***"),
    # JSON 风格字段
    (re.compile(r"(?i)(\"(?:access_token|token|api_key|apikey|password|passwd|secret|authorization|totp_secret|pin_hash|cookie)\"\s*:\s*\")[^\"]*"),
     r'\1***'),
    # 日志文本里的 key=value（token=xxx / password=xxx / api_key=xxx ...）
    (re.compile(r"(?i)\b(token|access_token|api_key|apikey|password|passwd|pwd|secret|sig|signature)\s*=\s*[^\s&\"',;]+"),
     r"\1=***"),
    # 环境变量 / 常见 token 形态
    (re.compile(r"(?i)\b(AVM_ACCESS_TOKEN\s*=\s*)\S+"), r"\1***"),
    (re.compile(r"(?i)\b(bot\d+:)[A-Za-z0-9_-]+"), r"\1***"),
    (re.compile(r"(?i)(/hook/)[A-Za-z0-9_\-]{8,}"), r"\1***"),
    # URL 里的 user:pass@
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1***@"),
]


def redact(text: str) -> str:
    """把文本里的令牌 / 密钥 / 凭据替换成 ``***``。"""
    if not text:
        return text
    for rx, repl in _REDACT_RULES:
        text = rx.sub(repl, text)
    return text


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"


def _cfg() -> Dict[str, Any]:
    raw: Dict[str, Any] = {}
    try:
        from .config import load_config
        raw = load_config().get("logs") or {}
    except Exception:
        raw = {}
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in out:
                out[k] = v
    return out


def logs_dir() -> Path:
    from .config import DATA_DIR
    return Path(DATA_DIR) / "logs"


def _cat_dir(cat: str) -> Path:
    return logs_dir() / cat


# ------------------------------------------------------------------ 写入器（按天 + 大小切分）
class _CategoryWriter:
    def __init__(self, category: str, max_bytes: int) -> None:
        self.category = category
        self.max_bytes = max(4096, int(max_bytes))
        self._lock = threading.RLock()
        self._date = ""
        self._fh = None
        self._size = 0
        self._path: Optional[Path] = None

    def _candidates(self, date: str) -> List[Path]:
        d = _cat_dir(self.category)
        if not d.is_dir():
            return []
        out: List[Tuple[int, Path]] = []
        try:
            for p in d.iterdir():
                m = _FILE_RE.match(p.name)
                if m and m.group(1) == self.category and m.group(2) == date:
                    out.append((int(m.group(3) or 0), p))
        except OSError:
            return []
        return [p for _, p in sorted(out)]

    def _open_base(self, date: str) -> None:
        d = _cat_dir(self.category)
        d.mkdir(parents=True, exist_ok=True)
        cands = self._candidates(date)
        chosen: Optional[Path] = None
        if cands:
            last = cands[-1]
            try:
                if last.stat().st_size < self.max_bytes:
                    chosen = last
            except OSError:
                pass
        if chosen is None:
            if not cands:
                chosen = d / ("%s-%s.log" % (self.category, date))
            else:
                idx = max(int(_FILE_RE.match(p.name).group(3) or 0) for p in cands) + 1
                chosen = d / ("%s-%s.%d.log" % (self.category, date, idx))
        self._fh = open(chosen, "a", encoding="utf-8", errors="replace")
        try:
            self._size = chosen.stat().st_size
        except OSError:
            self._size = 0
        self._path = chosen
        self._date = date

    def _open_next(self, date: str) -> None:
        d = _cat_dir(self.category)
        d.mkdir(parents=True, exist_ok=True)
        cands = self._candidates(date)
        if cands:
            idx = max(int(_FILE_RE.match(p.name).group(3) or 0) for p in cands) + 1
            chosen = d / ("%s-%s.%d.log" % (self.category, date, idx))
        else:
            chosen = d / ("%s-%s.log" % (self.category, date))
        self._fh = open(chosen, "a", encoding="utf-8", errors="replace")
        self._size = 0
        self._path = chosen
        self._date = date

    def _close(self) -> None:
        try:
            if self._fh is not None:
                self._fh.close()
        except Exception:
            pass
        self._fh = None

    def write(self, text: str, now: Optional[float] = None) -> None:
        if not text:
            return
        date = datetime.fromtimestamp(now if now is not None else time.time()).strftime("%Y-%m-%d")
        data = redact(text)
        with self._lock:
            try:
                if self._fh is None or self._date != date:
                    self._close()
                    self._open_base(date)
                b = data.encode("utf-8", "replace")
                if self._size > 0 and self._size + len(b) > self.max_bytes:
                    self._close()
                    self._open_next(date)
                self._fh.write(data)
                self._fh.flush()
                self._size += len(b)
            except Exception:
                pass

    def rotate(self) -> None:
        """主动切到新文件（清空日志 / 换日时用）。"""
        with self._lock:
            date = datetime.now().strftime("%Y-%m-%d")
            try:
                self._close()
                self._open_next(date)
            except Exception:
                pass

    def current_path(self) -> Optional[Path]:
        with self._lock:
            return self._path

    def close(self) -> None:
        with self._lock:
            self._close()


class _WriterStream(io.TextIOBase):
    """把散落的 print / 第三方输出也接进 app 日志（无控制台打包版用）。"""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, writer: _CategoryWriter) -> None:
        super().__init__()
        self._writer = writer

    def write(self, s: str) -> int:
        if not isinstance(s, str):
            s = str(s)
        self._writer.write(s)
        return len(s)

    def flush(self) -> None:
        pass

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise io.UnsupportedOperation("fileno")


class _CategoryHandler(logging.Handler):
    def __init__(self, writer: _CategoryWriter, formatter: logging.Formatter) -> None:
        super().__init__()
        self.writer = writer
        self.setFormatter(formatter)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.writer.write(msg + "\n", now=record.created)
        except Exception:
            self.handleError(record)


class _CategoryFilter(logging.Filter):
    def __init__(self, kind: str) -> None:
        super().__init__()
        self.kind = kind

    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name or ""
        is_task = name.startswith("avm.task")
        is_access = name.startswith("avm.access")
        if self.kind == "app":
            return not is_task and not is_access
        if self.kind == "task":
            return is_task
        if self.kind == "access":
            return is_access
        if self.kind == "error":
            return record.levelno >= logging.WARNING
        return True


# ------------------------------------------------------------------ 初始化
_LOCK = threading.RLock()
_READY = False
_WRITERS: Dict[str, _CategoryWriter] = {}
_CONSOLE: Optional[logging.Handler] = None
_MAINT_STARTED = False
_HOOKS_INSTALLED = False


def _install_excepthooks() -> None:
    global _HOOKS_INSTALLED
    if _HOOKS_INSTALLED:
        return
    _HOOKS_INSTALLED = True
    try:
        orig_sys = sys.excepthook

        def _sys_hook(exc_type, exc, tb):
            try:
                logging.getLogger("avm.app").error("未捕获异常", exc_info=(exc_type, exc, tb))
            except Exception:
                pass
            try:
                orig_sys(exc_type, exc, tb)
            except Exception:
                pass

        sys.excepthook = _sys_hook
    except Exception:
        pass
    try:
        def _thread_hook(args):
            try:
                tname = getattr(getattr(args, "thread", None), "name", "?")
                logging.getLogger("avm.app").error(
                    "线程未捕获异常（%s）" % tname,
                    exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
                )
            except Exception:
                pass

        threading.excepthook = _thread_hook
    except Exception:
        pass


def setup(force: bool = False) -> bool:
    """初始化分类日志（幂等）。启动最早期调用；失败不抛异常、不影响主服务。"""
    global _READY, _CONSOLE
    with _LOCK:
        if _READY and not force:
            return True
        try:
            cfg = _cfg()
            enabled = bool(cfg.get("enabled", True))
            level_name = str(cfg.get("level") or "INFO").upper()
            level = getattr(logging, level_name, logging.INFO)
            max_bytes = int(float(cfg.get("max_file_mb") or 10) * 1024 * 1024)
            fmt = _RedactingFormatter(_FORMAT, datefmt=_DATEFMT)

            # 先关掉旧 writer（force 重建时）
            for w in _WRITERS.values():
                try:
                    w.close()
                except Exception:
                    pass
            _WRITERS.clear()

            file_handlers: Dict[str, logging.Handler] = {}
            if enabled:
                for cat in CATEGORIES:
                    w = _CategoryWriter(cat, max_bytes)
                    _WRITERS[cat] = w
                    h = _CategoryHandler(w, fmt)
                    h.addFilter(_CategoryFilter(cat))
                    file_handlers[cat] = h

            # ---- avm 命名空间（模块用 avm.app / avm.task.xxx / avm.access）
            avm = logging.getLogger("avm")
            avm.handlers[:] = []
            avm.propagate = False
            avm.setLevel(level)
            for h in file_handlers.values():
                avm.addHandler(h)

            # ---- uvicorn：错误 / 启动信息进 app + error；access 由中间件接管
            uv = logging.getLogger("uvicorn")
            uv.handlers[:] = []
            uv.propagate = False
            uv.setLevel(logging.INFO)
            for k in ("app", "error"):
                if k in file_handlers:
                    uv.addHandler(file_handlers[k])
            uve = logging.getLogger("uvicorn.error")
            uve.handlers[:] = []
            uve.propagate = True
            uacc = logging.getLogger("uvicorn.access")
            uacc.handlers[:] = []
            uacc.propagate = False
            uacc.setLevel(logging.CRITICAL + 1)
            uacc.disabled = True

            # ---- 根 logger：接住第三方库的 WARNING+
            root = logging.getLogger()
            root.handlers[:] = []
            root.setLevel(logging.WARNING)
            for k in ("app", "error"):
                if k in file_handlers:
                    root.addHandler(file_handlers[k])

            # ---- 控制台（源码 / Docker）：windowed 打包版没有控制台，改接进 app 日志
            windowed = bool(getattr(desktop_mode_module(), "WINDOWED", False))
            _CONSOLE = None
            if not windowed:
                con = logging.StreamHandler(sys.stderr)
                con.setFormatter(fmt)
                con.setLevel(level)
                _CONSOLE = con
                avm.addHandler(con)
                uv.addHandler(con)
                root.addHandler(con)
            else:
                app_writer = _WRITERS.get("app")
                stream = _WriterStream(app_writer) if app_writer is not None else open(os.devnull, "w", encoding="utf-8")
                sys.stdout = stream
                sys.stderr = stream
                if sys.stdin is None:
                    try:
                        sys.stdin = open(os.devnull, "r", encoding="utf-8")
                    except Exception:
                        sys.stdin = None

            _READY = True
            _install_excepthooks()
            if enabled:
                try:
                    prune()
                except Exception:
                    pass
                _start_maintenance()
            return True
        except Exception:
            _READY = False
            return False


def desktop_mode_module():
    from . import desktop_mode
    return desktop_mode


def current_level() -> str:
    try:
        return logging.getLevelName(logging.getLogger("avm").getEffectiveLevel())
    except Exception:
        return "INFO"


def set_level(level: str) -> str:
    """运行时切换日志级别（仅本次运行生效，重启回到配置值）。"""
    lv = str(level or "").strip().upper()
    if lv not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ValueError("不支持的日志级别")
    lg = logging.getLogger("avm")
    lg.setLevel(getattr(logging, lv))
    if _CONSOLE is not None:
        try:
            _CONSOLE.setLevel(getattr(logging, lv))
        except Exception:
            pass
    return lv


# ------------------------------------------------------------------ 访问日志折叠
_SKIP_PREFIXES = (
    "/assets/", "/icons/", "/favicon", "/logo", "/manifest", "/sw.js", "/robots.txt",
    "/api/health",
)
_FOLD_LOCK = threading.Lock()
_FOLD: Dict[Tuple[str, str, int], Dict[str, float]] = {}
_ACCESS_LOGGER = logging.getLogger("avm.access")


def _is_quiet_path(path: str) -> bool:
    if path in ("/", "/index.html"):
        return False
    return any(path.startswith(p) for p in _SKIP_PREFIXES)


def _access_line(method: str, path: str, status: int, ms: float) -> str:
    return "%s %s %s %dms" % (method, path, status, int(round(ms)))


def log_access(method: str, path: str, status: int, ms: float) -> None:
    """记一条访问日志。

    * 静态资源 / 健康检查直接忽略；
    * 正常 GET 按 ``(方法, 路径, 状态码)`` 在 ``access_fold_sec`` 窗口内折叠：
      窗口首条立即记，窗口结束补一条汇总（``×N（60s 内轮询已折叠）``）；
    * 4xx 立即记（INFO），5xx 立即记（WARNING，同时进 error 日志）；
    * 慢请求（>= access_slow_ms）每次都记。
    """
    try:
        if not _READY:
            return
        cfg = _cfg()
        if not cfg.get("capture_access", True):
            return
        method = (method or "GET").upper()
        path = path or "/"
        if _is_quiet_path(path):
            return
        status = int(status or 0)
        try:
            ms_f = float(ms or 0.0)
        except Exception:
            ms_f = 0.0
        slow_ms = int(cfg.get("access_slow_ms") or 1000)
        fold_sec = max(1, int(cfg.get("access_fold_sec") or 60))
        line = _access_line(method, path, status, ms_f)
        foldable = method == "GET" and 200 <= status < 400 and (slow_ms <= 0 or ms_f < slow_ms)
        if not foldable:
            lvl = logging.WARNING if status >= 500 else logging.INFO
            extra = "（慢请求）" if (slow_ms > 0 and ms_f >= slow_ms) else ""
            _ACCESS_LOGGER.log(lvl, line + extra)
            return
        now = time.time()
        key = (method, path, status)
        summary = None
        emit = None
        with _FOLD_LOCK:
            st = _FOLD.get(key)
            if st is None or now - st["start"] >= fold_sec:
                if st is not None and st["count"] > 1:
                    summary = "%s %s %s ×%d（%ds 内轮询已折叠）" % (
                        method, path, status, int(st["count"]), fold_sec)
                _FOLD[key] = {"start": now, "count": 1, "last": now}
                emit = line
            else:
                st["count"] += 1
                st["last"] = now
        if summary:
            _ACCESS_LOGGER.info(summary)
        if emit:
            _ACCESS_LOGGER.info(emit)
    except Exception:
        pass


def flush_access_folds() -> int:
    """把已过期的折叠窗口落成汇总行。返回清理的窗口数。"""
    try:
        if not _READY:
            return 0
        fold_sec = max(1, int(_cfg().get("access_fold_sec") or 60))
        now = time.time()
        expired: List[Tuple[Tuple[str, str, int], int]] = []
        with _FOLD_LOCK:
            for key, st in list(_FOLD.items()):
                if now - st["start"] >= fold_sec:
                    expired.append((key, int(st["count"])))
                    _FOLD.pop(key, None)
        for (method, path, status), count in expired:
            if count > 1:
                _ACCESS_LOGGER.info("%s %s %s ×%d（%ds 内轮询已折叠）" % (
                    method, path, status, count, fold_sec))
        return len(expired)
    except Exception:
        return 0


class AccessLogMiddleware:
    """ASGI 访问日志中间件（取代 uvicorn 默认 access log，带耗时与轮询折叠）。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        holder = {"status": 500}

        async def _send(message):
            if message.get("type") == "http.response.start":
                holder["status"] = int(message.get("status") or 0)
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            ms = (time.perf_counter() - start) * 1000.0
            try:
                log_access(scope.get("method") or "GET", scope.get("path") or "/", holder["status"], ms)
            except Exception:
                pass


# ------------------------------------------------------------------ 清理
def _open_paths() -> set:
    out = set()
    for w in _WRITERS.values():
        p = w.current_path()
        if p is not None:
            try:
                out.add(str(p.resolve()))
            except Exception:
                pass
    return out


def _max_total_bytes(cfg: Dict[str, Any]) -> int:
    try:
        return int(float(cfg.get("max_total_mb") or 200) * 1024 * 1024)
    except Exception:
        return 200 * 1024 * 1024


def prune(now: Optional[float] = None) -> Dict[str, int]:
    """按保留天数与总量上限删除旧日志。返回 {deleted, freed}。"""
    cfg = _cfg()
    base = logs_dir()
    ts = now if now is not None else time.time()
    today = datetime.fromtimestamp(ts).date()
    keep = {
        "app": int(cfg.get("keep_days") or 14),
        "task": int(cfg.get("keep_days") or 14),
        "error": int(cfg.get("error_keep_days") or 30),
        "access": int(cfg.get("access_keep_days") or 3),
    }
    protected = _open_paths()
    deleted = 0
    freed = 0
    alive: List[Tuple[float, int, Path, str]] = []
    for cat in CATEGORIES:
        d = base / cat
        if not d.is_dir():
            continue
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for p in entries:
            if not p.is_file():
                continue
            m = _FILE_RE.match(p.name)
            if not m or m.group(1) != cat:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            try:
                fdate = datetime.strptime(m.group(2), "%Y-%m-%d").date()
                age_days = (today - fdate).days
            except Exception:
                age_days = int((ts - st.st_mtime) // 86400)
            try:
                rp = str(p.resolve())
            except Exception:
                rp = str(p)
            if age_days > keep.get(cat, 14) and rp not in protected:
                try:
                    p.unlink()
                    deleted += 1
                    freed += st.st_size
                    continue
                except OSError:
                    pass
            alive.append((st.st_mtime, st.st_size, p, rp))

    max_total = _max_total_bytes(cfg)
    total = sum(x[1] for x in alive)
    if max_total > 0 and total > max_total:
        target = int(max_total * 0.8)
        for _mtime, size, p, rp in sorted(alive, key=lambda x: x[0]):
            if total <= target:
                break
            if rp in protected:
                continue
            try:
                p.unlink()
                deleted += 1
                freed += size
                total -= size
            except OSError:
                pass

    # 诊断包只留最近 DIAG_KEEP 份
    dd = base / "diag"
    if dd.is_dir():
        try:
            zips = sorted((p for p in dd.iterdir() if p.is_file() and p.suffix == ".zip"),
                          key=lambda p: p.stat().st_mtime, reverse=True)
            for old in zips[DIAG_KEEP:]:
                try:
                    old.unlink()
                    deleted += 1
                except OSError:
                    pass
        except OSError:
            pass
    return {"deleted": deleted, "freed": freed}


def clear_logs() -> Dict[str, int]:
    """清空历史日志：当前文件轮转后删除其余全部（含诊断包）。"""
    deleted = 0
    freed = 0
    for w in list(_WRITERS.values()):
        try:
            w.rotate()
        except Exception:
            pass
    protected = _open_paths()
    base = logs_dir()
    for cat in CATEGORIES:
        d = base / cat
        if not d.is_dir():
            continue
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for p in entries:
            if not p.is_file() or not _FILE_RE.match(p.name):
                continue
            try:
                rp = str(p.resolve())
            except Exception:
                rp = str(p)
            if rp in protected:
                continue
            try:
                st = p.stat()
                p.unlink()
                deleted += 1
                freed += st.st_size
            except OSError:
                pass
    dd = base / "diag"
    if dd.is_dir():
        try:
            for p in dd.iterdir():
                if p.is_file() and p.suffix == ".zip":
                    try:
                        st = p.stat()
                        p.unlink()
                        deleted += 1
                        freed += st.st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return {"deleted": deleted, "freed": freed}


def _start_maintenance() -> None:
    global _MAINT_STARTED
    if _MAINT_STARTED:
        return
    _MAINT_STARTED = True

    def _loop() -> None:
        last_prune = time.time()
        while True:
            try:
                time.sleep(15)
                flush_access_folds()
                if time.time() - last_prune >= 3600:
                    prune()
                    last_prune = time.time()
            except Exception:
                try:
                    time.sleep(30)
                except Exception:
                    return

    try:
        threading.Thread(target=_loop, name="log-maint", daemon=True).start()
    except Exception:
        pass


# ------------------------------------------------------------------ 查询 / 读取
def list_files(category: str = "") -> List[Dict[str, Any]]:
    base = logs_dir()
    cats = [category] if category in CATEGORIES else list(CATEGORIES)
    out: List[Dict[str, Any]] = []
    for cat in cats:
        d = base / cat
        if not d.is_dir():
            continue
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for p in entries:
            m = _FILE_RE.match(p.name)
            if not p.is_file() or not m or m.group(1) != cat:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({
                "file": "%s/%s" % (cat, p.name),
                "name": p.name,
                "category": cat,
                "size": st.st_size,
                "mtime": st.st_mtime,
            })
    out.sort(key=lambda x: (x["mtime"], x["file"]), reverse=True)
    return out


def _resolve(name: str) -> Path:
    name = (name or "").replace("\\", "/").strip()
    parts = [x for x in name.split("/") if x]
    if len(parts) == 2:
        cat, fn = parts
    elif len(parts) == 1:
        cat, fn = "", parts[0]
    else:
        raise ValueError("非法文件名")
    m = _FILE_RE.match(fn)
    if not m:
        raise ValueError("非法文件名")
    if cat and cat != m.group(1):
        raise ValueError("非法文件名")
    cat = m.group(1)
    d = _cat_dir(cat).resolve()
    p = (d / fn).resolve()
    if p.parent != d:
        raise ValueError("非法路径")
    if not p.is_file():
        raise FileNotFoundError(fn)
    return p


def tail_file(name: str, lines: int = 300, max_bytes: int = 256 * 1024) -> Dict[str, Any]:
    p = _resolve(name)
    try:
        lines = int(lines or 300)
    except Exception:
        lines = 300
    lines = max(1, min(lines, 5000))
    size = p.stat().st_size
    with open(p, "rb") as f:
        start = max(0, size - max(1, int(max_bytes)))
        f.seek(start)
        raw = f.read()
    truncated = start > 0
    if truncated:
        nl = raw.find(b"\n")
        if nl >= 0:
            raw = raw[nl + 1:]
    text = raw.decode("utf-8", "replace")
    all_lines = text.splitlines()
    if len(all_lines) > lines:
        all_lines = all_lines[-lines:]
        truncated = True
    return {
        "file": "%s/%s" % (p.parent.name, p.name),
        "name": p.name,
        "category": p.parent.name,
        "size": size,
        "truncated": truncated,
        "text": "\n".join(all_lines),
    }


def summary() -> Dict[str, Any]:
    cfg = _cfg()
    files = list_files()
    return {
        "dir": str(logs_dir()),
        "total_bytes": sum(int(f.get("size") or 0) for f in files),
        "file_count": len(files),
        "enabled": bool(cfg.get("enabled", True)),
        "level": current_level(),
        "keep_days": int(cfg.get("keep_days") or 14),
        "error_keep_days": int(cfg.get("error_keep_days") or 30),
        "access_keep_days": int(cfg.get("access_keep_days") or 3),
        "max_total_mb": int(float(cfg.get("max_total_mb") or 200)),
        "max_file_mb": int(float(cfg.get("max_file_mb") or 10)),
        "capture_access": bool(cfg.get("capture_access", True)),
        "categories": list(CATEGORIES),
    }


# ------------------------------------------------------------------ 诊断包
_SECRET_KEYS = {
    "access_token", "token", "secret", "password", "passwd", "pwd",
    "api_key", "apikey", "pin_hash", "totp_secret", "totp_recovery",
    "cookie", "cookies", "authorization", "client_secret", "key", "credentials",
    "webhook_secret",
}


def _is_secret_key(key: str) -> bool:
    kl = str(key or "").lower()
    if kl in ("token_required", "token_env_locked"):
        return False
    if kl in _SECRET_KEYS:
        return True
    return kl.endswith(("_token", "_secret", "_password", "_passwd", "_api_key", "_apikey", "_cookie"))


def _mask_url(u: str) -> str:
    try:
        sp = urlsplit(u)
        if not sp.scheme or not sp.netloc:
            return redact(u)
        host = sp.hostname or ""
        if ":" in host and not host.startswith("["):
            host = "[%s]" % host
        netloc = host + ((":%d" % sp.port) if sp.port else "")
        if "@" in sp.netloc:
            netloc = "***@" + netloc
        path = "/***" if (sp.path and sp.path != "/") else sp.path
        query = "***" if sp.query else ""
        return urlunsplit((sp.scheme, netloc, path, query, ""))
    except Exception:
        return redact(u)


def sanitize_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """诊断包用的脱敏配置：密钥字段掩码、URL 凭据掩码、字符串过脱敏规则。"""
    def _walk(obj: Any, key: str = "") -> Any:
        if isinstance(obj, dict):
            out: Dict[str, Any] = {}
            for k, v in obj.items():
                kl = str(k).lower()
                if _is_secret_key(k):
                    if isinstance(v, (dict, list)):
                        out[k] = "***"
                    elif v in (None, "", False, 0):
                        out[k] = v
                    else:
                        out[k] = "***"
                elif kl in ("url", "webhook", "endpoint") and isinstance(v, str) and v:
                    out[k] = _mask_url(v)
                else:
                    out[k] = _walk(v, kl)
            return out
        if isinstance(obj, list):
            return [_walk(x, key) for x in obj]
        if isinstance(obj, str):
            return redact(obj)
        return obj

    try:
        return _walk(copy.deepcopy(cfg))
    except Exception:
        return {}


def redact_paths_text(text: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    """隐去本机路径：已配置的媒体库目录 → ``<PATH>``，其余盘符 / UNC 路径 → ``<PATH>``。"""
    if not text:
        return text
    if cfg is None:
        try:
            from .config import load_config
            cfg = load_config(refresh=True)
        except Exception:
            cfg = {}
    paths = set()
    try:
        lib = cfg.get("library") or {}
        for p in (lib.get("paths") or []):
            if isinstance(p, str) and p.strip():
                paths.add(p.strip().rstrip("\\/"))
        media = cfg.get("media") or {}
        for k in ("cover_dir", "avatar_dir", "fanart_dir"):
            v = media.get(k)
            if isinstance(v, str) and v.strip():
                paths.add(v.strip().rstrip("\\/"))
    except Exception:
        pass
    for p in sorted(paths, key=len, reverse=True):
        if p:
            try:
                # 连同根目录之后的整段路径一起替换，避免只藏盘符根、子目录/番号仍暴露
                text = re.sub(re.escape(p) + r"[^\s\"'<>|,;)\]]*", "<PATH>", text, flags=re.IGNORECASE)
            except Exception:
                pass
    text = re.sub(r"[A-Za-z]:\\[^\s\"'<>|,;)\]]+", "<PATH>", text)
    text = re.sub(r"\\\\[^\s\"'<>|,;)\]]+", "<PATH>", text)
    return text


def _redact_cfg_paths(obj: Any, cfg: Dict[str, Any]) -> Any:
    if isinstance(obj, dict):
        return {k: _redact_cfg_paths(v, cfg) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_cfg_paths(x, cfg) for x in obj]
    if isinstance(obj, str):
        return redact_paths_text(obj, cfg)
    return obj


def _collect_info(cfg_raw: Dict[str, Any], redact_paths: bool = False) -> Dict[str, Any]:
    from . import __version__
    info: Dict[str, Any] = {
        "version": __version__,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "frozen": bool(getattr(sys, "frozen", False)),
        "container": False,
        "data_dir": str(logs_dir().parent),
        "logs_dir": str(logs_dir()),
        "log_level": current_level(),
        "argv": list(sys.argv[1:]),
    }
    try:
        from .config import IN_CONTAINER
        info["container"] = bool(IN_CONTAINER)
    except Exception:
        pass
    try:
        from . import ext_components
        st = ext_components.status()
        comps = []
        for c in (st.get("components") or []):
            item = {"id": c.get("id") or "", "state": c.get("state") or "", "version": c.get("version") or ""}
            if not redact_paths and c.get("path"):
                item["path"] = c.get("path")
            comps.append(item)
        info["components"] = comps
    except Exception as exc:
        info["components_error"] = str(exc)[:200]
    try:
        from .db import connect
        conn = connect()
        try:
            info["movie_count"] = conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0]
            info["db_user_version"] = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:
        info["db_error"] = str(exc)[:200]
    try:
        server = cfg_raw.get("server") or {}
        info["server"] = {
            "host": server.get("host"),
            "port": server.get("port"),
            "token_required": bool(server.get("token_required", True)),
            "session_persist": bool(server.get("session_persist")),
        }
    except Exception:
        pass
    if redact_paths:
        info = _redact_cfg_paths(info, cfg_raw)
    return info


def _diag_zip_bytes(cfg_raw: Dict[str, Any], redact_paths: bool, include_access: bool) -> Tuple[str, bytes]:
    from . import __version__
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    fname = "avm-diagnostics-%s-%s.zip" % (__version__, stamp)
    info = _collect_info(cfg_raw, redact_paths=redact_paths)
    safe_cfg = sanitize_config(cfg_raw)
    if redact_paths:
        safe_cfg = _redact_cfg_paths(safe_cfg, cfg_raw)

    cutoff = time.time() - DIAG_LOG_DAYS * 86400
    files = list_files()
    picked: List[Dict[str, Any]] = []
    total = 0
    for f in files:
        if f["category"] == "access" and not include_access:
            continue
        if f["mtime"] < cutoff:
            continue
        if total + int(f["size"]) > DIAG_LOG_MAX_BYTES:
            continue
        picked.append(f)
        total += int(f["size"])
    if not picked:
        picked = files[:3]

    readme = (
        "片匣 AVM 诊断包\n"
        "================\n"
        "包含：\n"
        "  info.json             版本 / 系统 / 组件 / 数据库概况\n"
        "  config.sanitized.json 配置（令牌、密钥、Webhook 凭据已掩码）\n"
        "  logs/                 最近 %d 天的运行日志（分类：app / task / error%s）\n\n"
        "日志已自动隐藏访问令牌、API Key、密码等凭据；如勾选了「隐去本机路径」，"
        "媒体库路径已替换为 <PATH>。\n"
        "反馈问题时请附上整个 zip 文件。\n"
    ) % (DIAG_LOG_DAYS, " / access" if include_access else "")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", readme)
        zf.writestr("info.json", json.dumps(info, ensure_ascii=False, indent=2))
        zf.writestr("config.sanitized.json", json.dumps(safe_cfg, ensure_ascii=False, indent=2))
        for f in picked:
            try:
                p = _resolve(f["file"])
                raw = p.read_bytes()
                if redact_paths:
                    raw = redact_paths_text(raw.decode("utf-8", "replace"), cfg_raw).encode("utf-8")
                zf.writestr("logs/%s/%s" % (f["category"], f["name"]), raw)
            except Exception:
                continue
    data = buf.getvalue()

    # 留一份在 data/logs/diag/（只保留最近 DIAG_KEEP 份）
    try:
        dd = logs_dir() / "diag"
        dd.mkdir(parents=True, exist_ok=True)
        (dd / fname).write_bytes(data)
        try:
            prune()
        except Exception:
            pass
    except Exception:
        pass
    return fname, data


def build_diagnostics(redact_paths: bool = False, include_access: bool = False) -> Tuple[str, bytes]:
    """生成诊断包 zip，返回 (文件名, 字节内容)。"""
    try:
        from .config import load_config
        cfg_raw = load_config(refresh=True)
    except Exception:
        cfg_raw = {}
    try:
        return _diag_zip_bytes(cfg_raw, bool(redact_paths), bool(include_access))
    except Exception:
        # 极端情况下也返回一个最小 zip，避免接口 500
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        fname = "avm-diagnostics-%s.zip" % stamp
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("README.txt", "诊断包生成时出现异常，请直接提供 data/logs 目录下的日志文件。\n")
        return fname, buf.getvalue()
