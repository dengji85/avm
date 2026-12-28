# -*- coding: utf-8 -*-
"""刮削数据源体检：一键测试 / 单源测试，逐源给出通道、耗时与可操作原因。

设计要点：
* **不写库、不改配置**：只做探测；可带 ``override`` 用设置页尚未保存的表单值测试；
* **并发 + 短超时**：各源并行测（最多 4 个），单源超时上限 12s、不重试，
  一键测试不会因为某个源挂掉拖到分钟级；
* **通道可解释**：每个源返回 ``channel``（mirror/direct/proxy/local）、
   ``attempts``（镜像失败 → 原站成功的过程）与 HTTP 状态；
* **测试番号自适应**：普通番号不适用于 FC2DB / AV-Wiki 时自动换用它们的
  ``test_code``（结果里 ``auto_code=true`` 标记）；能收录该番号的源仍严格按它测；
* **结论归一**：ok / blocked / neterr / miss / skipped / disabled / parse_err，
  前端按 ``hint_key`` 展示四语言建议文案。
"""
from __future__ import annotations

import copy
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from . import images, providers, store
from .config import _deep_merge, load_config
from .db import db, query_one
from .providers.base import NetBlocked, NetError

DEFAULT_TEST_CODE = "SSIS-001"
TEST_TIMEOUT_CAP = 12          # 单个源的测试超时上限（秒）
TEST_MAX_WORKERS = 4           # 并发测试的源数量上限
_COOKIE_SOURCES = {"javbus", "javdb", "avwiki"}
_LOCAL_SOURCES = {"local_nfo", "metatube"}


def run(payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """执行一次数据源体检，返回兼容旧 /scraper/test 的结果。"""
    payload = payload or {}
    base_cfg = load_config(refresh=True)
    override = payload.get("override") or {}
    cfg = _deep_merge(base_cfg, override) if isinstance(override, dict) and override else copy.deepcopy(base_cfg)

    only_raw = payload.get("providers") or payload.get("only")
    only: List[str] = []
    if isinstance(only_raw, str):
        only = [x.strip() for x in only_raw.split(",") if x.strip()]
    elif isinstance(only_raw, (list, tuple)):
        only = [str(x).strip() for x in only_raw if str(x).strip()]
    only = [x for x in only if x in providers.REGISTRY]

    names = _ordered_names(cfg, only)
    explicit_code = str(payload.get("code") or "").strip()
    code, code_source, main_movie = _pick_main_code(explicit_code)
    if not code:
        return {
            "ok": False, "code": None, "code_source": "", "reason": "库里没有可用番号，请在「测试番号」框填一个真实番号",
            "results": [], "summary": _summary([]), "cover_ok": False, "cover_url": None,
        }

    t_cfg = copy.deepcopy(cfg)
    t_scfg = t_cfg.setdefault("scraper", {})
    try:
        t_scfg["timeout"] = min(max(1, int(t_scfg.get("timeout") or 20)), TEST_TIMEOUT_CAP)
    except (TypeError, ValueError):
        t_scfg["timeout"] = TEST_TIMEOUT_CAP
    t_scfg["retries"] = 1
    # 显式指定单源（每行「测试」按钮）时，即使该源当前未启用也强制测一次，
    # 方便启用前先确认可用性；一键全测仍把未启用源标成 disabled、不发请求。
    force_enabled = bool(only)

    jobs = [(name, providers.REGISTRY[name]) for name in names]

    def _job(item):
        name, cls = item
        return _test_one(name, cls, cfg, t_cfg, explicit_code, code, main_movie, force_enabled)

    t0 = time.monotonic()
    if len(jobs) <= 1:
        results = [_job(x) for x in jobs]
    else:
        with ThreadPoolExecutor(max_workers=min(TEST_MAX_WORKERS, len(jobs)),
                                thread_name_prefix="avm-srctest") as pool:
            results = list(pool.map(_job, jobs))
    total_ms = int((time.monotonic() - t0) * 1000)

    cover_ok = False
    first_cover: Optional[str] = None
    for r in results:
        if r.get("ok") and r.get("fields", {}).get("cover"):
            first_cover = str(r["fields"]["cover"])
            break
    if first_cover and payload.get("check_cover", True):
        try:
            data = images.download(first_cover, cfg)
            cover_ok = bool(data)
        except Exception:
            cover_ok = False

    success = any(r.get("ok") for r in results)
    return {
        "ok": success,
        "code": code,
        "code_source": code_source,
        "explicit_code": bool(explicit_code),
        "elapsed_ms": total_ms,
        "cover_ok": cover_ok,
        "cover_url": first_cover,
        "summary": _summary(results),
        "results": results,
    }


# ------------------------------------------------------------------ 内部工具
def _ordered_names(cfg: Dict[str, Any], only: List[str]) -> List[str]:
    if only:
        return only
    order = list((cfg.get("scraper") or {}).get("order") or [])
    names: List[str] = []
    for n in order:
        if n in providers.REGISTRY and n not in names:
            names.append(n)
    for n in providers.REGISTRY:
        if n not in names:
            names.append(n)
    return names


def _pick_main_code(explicit: str):
    """返回 (测试番号, 来源, 影片对象)。空库时用通用示例番号，保证一键测试可用。"""
    if explicit:
        return explicit, "custom", _load_movie(explicit)
    with db() as conn:
        row = query_one(
            conn,
            "SELECT code, title FROM movies WHERE has_code=1 AND code != '' "
            "ORDER BY id LIMIT 1",
        )
    if row:
        return row["code"], "library", _load_movie(row["code"])
    return DEFAULT_TEST_CODE, "sample", _load_movie(DEFAULT_TEST_CODE)


def _load_movie(code: str) -> Dict[str, Any]:
    """按番号取影片（有真实影片记录时带 files 供 local_nfo 测试），否则给最小对象。"""
    code = str(code or "").strip()
    if not code:
        return {}
    try:
        with db() as conn:
            row = query_one(conn, "SELECT id FROM movies WHERE code=? LIMIT 1", (code,))
            if row:
                det = store.movie_detail(conn, int(row["id"]))
                if det:
                    return det
    except Exception:
        pass
    return {"code": code, "title": code, "key": code}


def _provider_enabled(name: str, cfg: Dict[str, Any]) -> bool:
    cls = providers.REGISTRY.get(name)
    if not cls:
        return False
    try:
        return bool(cls(copy.deepcopy(cfg)).enabled())
    except Exception:
        return False


def _empty_result(name: str, cls) -> Dict[str, Any]:
    return {
        "provider": name,
        "label": getattr(cls, "label", name),
        "ok": False,
        "status": "",
        "skipped": False,
        "code": "",
        "auto_code": False,
        "elapsed_ms": 0,
        "channel": "",
        "host": "",
        "http_status": 0,
        "attempts": [],
        "reason": "",
        "hint_key": "",
        "fields": {},
    }


def _host_of(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _attempt_view(a: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "via": str(a.get("via") or ""),
        "route": str(a.get("route") or ""),
        "status": int(a.get("status") or 0),
        "elapsed_ms": int(a.get("elapsed_ms") or 0),
        "host": _host_of(a.get("url") or ""),
        "error": str(a.get("error") or ""),
    }


def _looks_blocked(text: str) -> bool:
    low = (text or "").lower()
    keys = ("cloudflare", "人机验证", "driver-verify", "age verification", "loader",
            "正在验证", "cf_clearance", "challenge-platform", "turnstile",
            "年齢確認", "年龄确认", "验证页", "拦截")
    return any(k in low for k in keys)


def _looks_neterr(text: str, status: int) -> bool:
    if status >= 500:
        return True
    low = (text or "").lower()
    # 不单独把「代理」当网络错误关键词：403 文案里的「换代理」会把它误判成网络层失败
    keys = ("timeout", "timed out", "连接失败", "超时", "proxyerror", "代理连接失败",
            "代理不通", "代理未启动", "ssl", "connection", "网络", "unreachable", "拒绝连接")
    return any(k in low for k in keys)


def _test_one(name: str, cls, cfg: Dict[str, Any], t_cfg: Dict[str, Any],
              explicit_code: str, main_code: str, main_movie: Dict[str, Any],
              force_enabled: bool) -> Dict[str, Any]:
    res = _empty_result(name, cls)
    try:
        was_enabled = _provider_enabled(name, cfg)
        if not force_enabled and not was_enabled:
            res.update({
                "status": "disabled", "skipped": True, "reason": "未启用",
                "hint_key": "disabled", "code": explicit_code or main_code,
            })
            return res

        # 为每个任务复制一份配置：avwiki/javbus 在请求期间会临时改 timeout，
        # 多线程共用一个 scfg 会互相踩踏。
        pcfg = copy.deepcopy(t_cfg)
        if force_enabled:
            sc = pcfg.setdefault("scraper", {})
            opts = sc.setdefault(name, {})
            if isinstance(opts, dict):
                opts["enabled"] = True
            if name == "metatube":
                mt = pcfg.setdefault("metatube", {})
                if isinstance(mt, dict):
                    mt["enabled"] = True
        try:
            p = cls(pcfg)
            # 体检只验证「能否按番号取到元数据」，不额外抓女优档案（CDP 多页往返会拖慢测试）
            if name == "avwiki" and isinstance(getattr(p, "options", None), dict):
                p.options = {**p.options, "auto_actress_profile": False}
        except Exception as exc:
            res.update({
                "status": "parse_err", "reason": f"数据源初始化失败：{exc}",
                "hint_key": "parse", "code": explicit_code or main_code,
            })
            return res

        if force_enabled and not p.enabled():
            res.update({
                "status": "skipped", "skipped": True,
                "reason": "未启用或缺少必要配置（如自定义源未填地址 / MetaTube 服务未就绪）",
                "hint_key": "not_configured", "code": explicit_code or main_code,
            })
            return res

        # 测试番号：能处理该番号的源严格照用；不适用范围（如普通番号对
        # FC2DB / AV-Wiki）时自动换用本源适配的 test_code，这样带默认番号
        # 一键测试也能真正测到每个源；结果里 auto_code 标记已换号。
        test_code = explicit_code or main_code
        movie = main_movie if test_code == main_code else _load_movie(test_code)
        auto_code = False
        native_code = str(getattr(p, "test_code", "") or "")
        if native_code and native_code != test_code:
            try:
                fits = p.can_handle(movie)
            except Exception:
                fits = True
            if not fits:
                test_code = native_code
                # 测试番号可能命中库里已有影片（带 files 才能测 local_nfo）
                movie = _load_movie(test_code)
                auto_code = True
        res["code"] = test_code
        res["auto_code"] = auto_code

        try:
            if not p.can_handle(movie):
                kind_label = "/".join([k for k in (getattr(p, "handles", ()) or ())] or ["-"])
                res.update({
                    "status": "skipped", "skipped": True,
                    "reason": "该番号类型不在本源收录范围（实际刮削会自动跳过，非故障）",
                    "hint_key": "kind_skip",
                    "detail": f"handles={kind_label} code={test_code}",
                })
                return res
        except Exception:
            pass

        p.last_error = ""
        p.last_diag = {}
        exc: Optional[BaseException] = None
        meta: Optional[Dict[str, Any]] = None
        t0 = time.monotonic()
        try:
            meta = p.fetch(movie)
        except BaseException as e:  # noqa: BLE001 - 单源异常必须被隔离
            exc = e
        elapsed = int((time.monotonic() - t0) * 1000)

        diag = getattr(p, "last_diag", {}) or {}
        if not isinstance(diag, dict):
            diag = {}
        attempts = [_attempt_view(a) for a in (diag.get("attempts") or [])
                    if isinstance(a, dict)]
        route = str(diag.get("route") or "")
        via = str(diag.get("via") or "")
        channel = ""
        if name in _LOCAL_SOURCES:
            channel = "local"
        elif via == "mirror":
            channel = "mirror"
        elif route == "direct":
            channel = "direct"
        elif route == "proxy":
            channel = "proxy"
        res.update({
            "elapsed_ms": elapsed,
            "channel": channel,
            "route": route,
            "host": _host_of(diag.get("url") or ""),
            "http_status": int(diag.get("status") or 0),
            "attempts": attempts,
        })

        raw = str(getattr(p, "last_error", "") or "").strip()
        if meta:
            res.update({
                "ok": True, "status": "ok", "hint_key": "ok",
                "fields": {k: v for k, v in meta.items() if k != "source"},
                "reason": "",
            })
            return res

        if name == "local_nfo":
            # 本地源不联网；没找到 NFO 属正常结果，不当作失败
            res.update({
                "status": "skipped", "skipped": True,
                "reason": raw or "影片目录下没有同名 NFO / JSON",
                "hint_key": "local",
            })
            return res

        http_status = int(diag.get("status") or 0)
        status = "miss"
        if isinstance(exc, NetBlocked):
            status = "blocked"
        elif isinstance(exc, NetError):
            # 带 401/403/451 的 NetError 也是站点拒绝（反爬 / 缺 Cookie），不是网络故障
            if _looks_blocked(raw or str(exc)) or http_status in (401, 403, 451):
                status = "blocked"
            else:
                status = "neterr"
        elif exc is not None:
            status = "parse_err"
        elif _looks_blocked(raw) or http_status in (401, 403, 451):
            # 401/403/451 优先于关键词判断，避免失败原因里的「换代理」等措辞被误判
            status = "blocked"
        elif _looks_neterr(raw, http_status):
            status = "neterr"
        elif http_status >= 400:
            # 其余 4xx / 404 归未命中
            status = "miss"

        if status == "blocked":
            reason = raw or (str(exc) if exc else "被反爬 / 人机验证页拦截")
            hint_key = "blocked_cookie" if name in _COOKIE_SOURCES else "blocked_rate"
        elif status == "neterr":
            reason = raw or (str(exc) if exc else "网络请求失败（超时 / 连接失败 / 代理异常）")
            hint_key = ("neterr_proxy" if channel == "proxy"
                        else "neterr_direct" if channel in ("direct", "mirror")
                        else "neterr")
        elif status == "parse_err":
            reason = raw or (str(exc) if exc else "解析失败")
            hint_key = "parse"
        else:
            reason = raw or "源站可访问，但未返回匹配的元数据"
            hint_key = "miss"
        res.update({"status": status, "reason": reason[:400], "hint_key": hint_key})
        return res
    except Exception as exc:  # 兜底：单个源的测试代码出错不能炸掉整次一键测试
        res.update({
            "status": "parse_err", "reason": f"测试异常：{exc}"[:400],
            "hint_key": "parse", "code": res.get("code") or explicit_code or main_code,
        })
        return res


def _summary(results: List[Dict[str, Any]]) -> Dict[str, int]:
    keys = ("ok", "blocked", "neterr", "miss", "skipped", "disabled", "parse_err")
    out = {k: 0 for k in keys}
    for r in results:
        k = str(r.get("status") or "")
        if k in out:
            out[k] += 1
    out["total"] = len(results)
    return out
