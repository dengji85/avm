# -*- coding: utf-8 -*-
"""可被 AI 助手读写的配置白名单。

不是整份 ``config.json`` 都能交给模型：访问令牌、TOTP、Emby / MetaTube /
字幕源密钥、代理凭据都必须排除。这里只登记「用户常用、语义清楚、改错可恢复」
的键，并提供读取、校验与 diff 能力。

新增可配置项时：
* 只把真正需要助手代改的键加进来；
* 密钥类一律不加，或在 ``SECRET_PATHS`` 中显式拒绝；
* 路径必须真实存在于 ``config.DEFAULT_CONFIG``，否则会误导模型。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Tuple

#: 明确禁止读写的密钥 / 凭据路径（只用于给出更准确的中文错误）
SECRET_PATHS = {
    "server.access_token",
    "server.totp_secret",
    "server.totp_recovery",
    "privacy.pin_hash",
    "emby.api_key",
    "metatube.token",
    "ai.api_key",
    "ai.models",
    "subtitles.opensubtitles_key",
    "subtitles.assrt_token",
    "subtitles.custom_sources",
    "network.proxy",
    "scraper.proxy",
    "scraper.javbus.cookie",
    "scraper.javdb.cookie",
    "scraper.avwiki.cookie",
    "scraper.http_json.headers",
    "scraper.http_html.headers",
}


def _f(path: str, label: str, description: str, type_: str = "str",
       *, enum: Iterable[str] = (), min_: int | float | None = None,
       max_: int | float | None = None, restart: bool = False) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "path": path,
        "label": label,
        "description": description,
        "type": type_,
        "requires_restart": bool(restart),
    }
    if enum:
        item["enum"] = list(enum)
    if min_ is not None:
        item["min"] = min_
    if max_ is not None:
        item["max"] = max_
    return item


#: 白名单。路径 -> 元信息。只放标量 / 简单列表；整体替换的块（tags.rules、
#: extra_studios、stream.strm_extra_headers 等）不在其中，交给专用工具。
FIELDS: Dict[str, Dict[str, Any]] = {f["path"]: f for f in [
    # ---------------- AI ----------------
    _f("ai.enabled", "启用 AI", "AI 增强总开关；关闭后助手仍可做本地检索与统计", "bool"),
    _f("ai.model", "默认模型", "单模型模式下使用的模型名；模型池启用时以默认模型为准", "str"),
    _f("ai.base_url", "模型接口地址", "兼容 OpenAI 协议的接口地址，例如本地 Ollama 或云端中转", "str"),
    _f("ai.temperature", "模型温度", "越低越稳定，越高越发散；建议 0.2–0.8", "number", min_=0, max_=2),
    _f("ai.timeout", "模型超时", "单次模型请求的读超时（秒）", "int", min_=5, max_=600),
    _f("ai.max_retries", "模型重试次数", "网络错误 / 429 / 5xx 的退避重试次数", "int", min_=0, max_=5),
    _f("ai.job_concurrency", "批量任务并发", "AI 批量任务的默认并发线程数", "int", min_=1, max_=8),
    _f("ai.budget_chars_per_run", "批量字符预算", "单批 prompt 字符上限，0 表示不限制", "int", min_=0),
    _f("ai.prefer_original_sub", "优先原文字幕", "剧情理解优先原文轨，机翻中文字幕仅作对照", "bool"),
    _f("ai.insights", "允许问库解读", "允许把聚合统计摘要发给云端模型做自然语言解读", "bool"),
    _f("ai.insights_actress", "解读包含女优名", "聚合摘要中是否允许出现女优名", "bool"),

    # ---------------- 文件名标签 ----------------
    _f("tags.derive_enabled", "文件名标签", "扫描 / 回填时是否根据文件名推导标签", "bool"),
    _f("tags.min_confidence", "最低置信度", "低于该值的文件名标签不入库（0–100）", "int", min_=0, max_=100),

    # ---------------- 订阅 ----------------
    _f("subscription.enabled", "启用订阅", "订阅扫描总开关", "bool"),
    _f("subscription.scan_mode", "定时方式", "interval 按间隔分钟跑，cron 按 5 段表达式跑", "enum",
       enum=("interval", "cron")),
    _f("subscription.scan_cron", "Cron 表达式", "5 段表达式：分 时 日 月 周，例如 0 8 * * *", "str"),
    _f("subscription.scan_interval_minutes", "扫描间隔", "interval 模式下的扫描间隔（分钟）", "int", min_=5, max_=10080),
    _f("subscription.scan_jitter_minutes", "扫描抖动", "在间隔上增加的随机抖动（分钟），避免整点集中请求", "int", min_=0, max_=1440),
    _f("subscription.catch_up_on_start", "启动补扫", "关机 / 休眠错过计划时间后，启动时补扫一次", "bool"),
    _f("subscription.auto_probe", "自动探测资源", "扫描结束后自动探测在线资源", "bool"),
    _f("subscription.auto_probe_delay_seconds", "探测延迟", "扫描结束后延迟多少秒再探测（秒）", "int", min_=0, max_=3600),
    _f("subscription.max_items_per_target", "单目标条数", "单目标单轮最多处理条数", "int", min_=1, max_=5000),
    _f("subscription.max_pages_per_target", "单目标翻页", "单目标单轮最多翻页数", "int", min_=1, max_=100),
    _f("subscription.archive_read_days", "已读归档天数", "已读超过多少天自动归档，0 表示不自动归档", "int", min_=0, max_=3650),
    _f("subscription.known_streak_stop", "增量停止条数", "连续命中多少条已知番号就停止翻页", "int", min_=1, max_=500),
    _f("subscription.unknown_date_policy", "缺日期策略", "keep 保留提醒，exclude 直接过滤", "enum",
       enum=("keep", "exclude")),
    _f("subscription.probe_ttl_days", "探测结论有效期", "在线资源结论多少天后过期重探", "int", min_=1, max_=365),

    # ---------------- 刮削 ----------------
    _f("scraper.enabled", "启用刮削", "刮削总开关", "bool"),
    _f("scraper.timeout", "刮削超时", "单次数据源请求超时（秒）", "int", min_=3, max_=300),
    _f("scraper.workers", "刮削并发", "并发抓取数据源的线程数，建议 2–8", "int", min_=1, max_=16),
    _f("scraper.delay_ms", "刮削间隔", "每条请求之间的间隔（毫秒），避免把数据源打挂", "int", min_=0, max_=10000),
    _f("scraper.overwrite", "覆盖人工编辑", "刮削是否覆盖已有的人工编辑结果", "bool"),
    _f("scraper.javbus.enabled", "JavBus", "是否启用 JavBus 刮削源", "bool"),
    _f("scraper.javdb.enabled", "JavDB", "是否启用 JavDB 刮削源", "bool"),
    _f("scraper.avwiki.enabled", "AV-Wiki", "是否启用 AV-Wiki（素人）刮削源", "bool"),
    _f("scraper.fc2db.enabled", "FC2DB", "是否启用 FC2DB 刮削源", "bool"),
    _f("scraper.http_json.enabled", "自定义 JSON 源", "是否启用自定义 JSON 接口刮削源", "bool"),
    _f("scraper.http_html.enabled", "自定义网页源", "是否启用自定义网页规则刮削源", "bool"),

    # ---------------- 封面 / 海报 ----------------
    _f("cover.auto_local", "自动本地封面", "扫描时自动嗅探同目录下的本地封面图", "bool"),
    _f("cover.auto_extract", "自动抽帧占位", "仍无封面时从视频抽帧兜底", "bool"),
    _f("cover.download", "允许下载封面", "允许从元数据源返回的 URL 下载封面", "bool"),
    _f("cover.placeholder", "占位封面", "没有封面时用番号生成占位图", "bool"),

    # ---------------- 播放 / 在线来源 ----------------
    _f("stream.auto_remux", "自动重封装", "浏览器播放失败时自动用 ffmpeg 重封装为 MP4 再试", "bool"),
    _f("stream.remux_cache_mb", "重封装缓存上限", "重封装缓存目录大小上限 MB，0 表示不限制", "int", min_=0),
    _f("stream.strm_proxy", "STRM 走服务端代理", "网络串流是否经本服务中转；源站有防盗链时打开", "bool"),
    _f("stream.hls_direct", "HLS 浏览器直连", "HLS 交给浏览器直连原始 m3u8，不经过服务端代理", "bool"),
    _f("stream.auto_renew", "自动续期", "播放前等待同步换新地址，并在后台巡检过期来源", "bool"),
    _f("stream.auto_renew_interval", "续期间隔", "后台巡检间隔（分钟），<=0 关闭", "int", min_=0, max_=1440),

    # ---------------- NFO 导出 ----------------
    _f("nfo_export.enabled", "启用 NFO 导出", "把刮削结果落盘供 Emby / Jellyfin / Kodi 识别", "bool"),
    _f("nfo_export.write_nfo", "写出 NFO", "是否写出 .nfo 文件", "bool"),
    _f("nfo_export.write_cover", "写出封面", "是否写出封面图", "bool"),
    _f("nfo_export.write_fanart", "写出背景图", "是否写出 fanart", "bool"),
    _f("nfo_export.image_naming", "图片命名", "numbered 使用视频名，plain 使用 poster.jpg", "enum",
       enum=("numbered", "plain")),
    _f("nfo_export.nfo_naming", "NFO 命名", "match-video 跟随视频名，movie 使用 movie.nfo", "enum",
       enum=("match-video", "movie")),
    _f("nfo_export.on_conflict", "冲突处理", "skip 跳过，merge 只补空字段，overwrite 整份重写", "enum",
       enum=("skip", "merge", "overwrite")),
    _f("nfo_export.backup", "冲突备份", "覆盖时是否备份为 .nfo.bak", "bool"),
    _f("nfo_export.rating_field", "评分字段", "5 星评分写到 userrating / rating / both", "enum",
       enum=("userrating", "rating", "both")),
    _f("nfo_export.title_mode", "标题口径", "default / without_code / code_only / custom", "enum",
       enum=("default", "without_code", "code_only", "custom")),
    _f("nfo_export.title_template", "标题模板", "custom 模式使用，支持 {code} {title} {actress} 等占位符", "str"),
    _f("nfo_export.notify_emby", "通知 Emby 刷新", "落盘后是否让 Emby 刷新媒体库（需 emby.enabled）", "bool"),

    # ---------------- 字幕 ----------------
    _f("subtitles.enabled", "启用在线字幕", "在线字幕搜索总开关", "bool"),
    _f("subtitles.timeout", "字幕源超时", "单个字幕源请求超时（秒）", "int", min_=3, max_=120),
    _f("subtitles.delay_ms", "字幕源间隔", "每个源的请求间隔（毫秒）", "int", min_=0, max_=10000),
    _f("subtitles.max_candidates", "候选上限", "单部影片最多展示多少条候选", "int", min_=1, max_=100),
    _f("subtitles.search_timeout", "搜索总时限", "一次搜索的总时限（秒），慢源到点放弃", "int", min_=3, max_=120),
    _f("subtitles.cache_ttl", "搜索缓存", "搜索结果短缓存（秒），0 表示关闭", "int", min_=0, max_=86400),

    # ---------------- 界面 / 媒体 ----------------
    _f("ui.page_size", "列表每页数量", "影片列表默认每页数量", "int", min_=12, max_=200),
    _f("ui.default_sort", "默认排序", "影片列表默认排序字段", "str"),
    _f("media.poster_strategy", "竖版海报策略", "face 智能定位 / right 右侧 / center 居中 / fit 整图", "enum",
       enum=("face", "right", "center", "fit")),
    _f("media.poster_dmm", "DMM 官方海报", "是否向 DMM 抓官方竖版海报", "bool"),
    _f("media.avatar_download", "下载头像", "是否从刮削源下载并落盘头像", "bool"),
    _f("media.fanart_download", "下载背景图", "是否从刮削源下载并落盘 fanart", "bool"),
]}


def is_secret(path: str) -> bool:
    p = str(path or "").strip()
    return p in SECRET_PATHS or any(p.startswith(s + ".") for s in SECRET_PATHS)


def _get_value(cfg: Dict[str, Any], path: str) -> Tuple[Any, bool]:
    cur: Any = cfg
    for part in str(path or "").split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None, False
        cur = cur[part]
    return cur, True


def get_value(cfg: Dict[str, Any], path: str) -> Any:
    return _get_value(cfg, path)[0]


def value_exists(cfg: Dict[str, Any], path: str) -> bool:
    return bool(_get_value(cfg, path)[1])


def set_value(cfg: Dict[str, Any], path: str, value: Any) -> None:
    parts = [p for p in str(path or "").split(".") if p]
    if not parts:
        return
    cur = cfg
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def delete_value(cfg: Dict[str, Any], path: str) -> None:
    parts = [p for p in str(path or "").split(".") if p]
    if not parts:
        return
    cur = cfg
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            return
        cur = nxt
    cur.pop(parts[-1], None)


def _short(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= 160 else value[:160] + "…"
    if isinstance(value, list):
        return value[:8] + (["…"] if len(value) > 8 else [])
    if isinstance(value, dict):
        keys = list(value.keys())
        return {"keys": keys[:8], "count": len(keys)} if len(keys) > 8 else value
    return value


def _item(path: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    meta = dict(FIELDS[path])
    value, exists = _get_value(cfg, path)
    meta["current"] = _short(value) if exists else None
    meta["exists"] = bool(exists)
    meta["secret"] = is_secret(path)
    return meta


def search(cfg: Dict[str, Any], query: str = "", section: str = "",
           limit: int = 20) -> List[Dict[str, Any]]:
    q = str(query or "").strip().lower()
    sec = str(section or "").strip().strip(".")
    out: List[Tuple[int, Dict[str, Any]]] = []
    for path, meta in FIELDS.items():
        if sec and not (path == sec or path.startswith(sec + ".")):
            continue
        text = " ".join([path, str(meta.get("label") or ""), str(meta.get("description") or "")]).lower()
        score = 0
        if q:
            if q == path.lower():
                score = 100
            elif q in str(meta.get("label") or "").lower():
                score = 80
            elif q in path.lower():
                score = 60
            elif q in text:
                score = 30
            else:
                continue
        else:
            score = 1
        out.append((score, _item(path, cfg)))
    out.sort(key=lambda x: (-x[0], x[1]["path"]))
    return [item for _, item in out[:max(1, min(50, int(limit or 20)))]]


def read(cfg: Dict[str, Any], paths: Iterable[str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for raw in list(paths or [])[:50]:
        path = str(raw or "").strip()
        if not path:
            continue
        if is_secret(path):
            raise ValueError("设置项 %s 包含密钥，不能在助手里读取或修改" % path)
        if path not in FIELDS:
            raise ValueError("不支持读取设置项 %s；先调用 settings_search 查可用键" % path)
        out.append(_item(path, cfg))
    if not out:
        raise ValueError("paths 为空")
    return out


def _check_value(path: str, value: Any, meta: Dict[str, Any]) -> Any:
    typ = meta.get("type") or "str"
    if typ == "bool":
        if not isinstance(value, bool):
            raise ValueError("%s 需要 true / false" % path)
        return value
    if typ == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("%s 需要整数" % path)
        lo, hi = meta.get("min"), meta.get("max")
        if lo is not None and value < lo:
            raise ValueError("%s 不能小于 %s" % (path, lo))
        if hi is not None and value > hi:
            raise ValueError("%s 不能大于 %s" % (path, hi))
        return value
    if typ == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("%s 需要数字" % path)
        lo, hi = meta.get("min"), meta.get("max")
        if lo is not None and float(value) < float(lo):
            raise ValueError("%s 不能小于 %s" % (path, lo))
        if hi is not None and float(value) > float(hi):
            raise ValueError("%s 不能大于 %s" % (path, hi))
        return float(value)
    if typ == "enum":
        val = str(value or "").strip()
        allowed = meta.get("enum") or []
        if val not in allowed:
            raise ValueError("%s 只能是 %s" % (path, " / ".join(allowed)))
        return val
    if typ == "list":
        if not isinstance(value, list):
            raise ValueError("%s 需要数组" % path)
        return value[:50]
    if not isinstance(value, str):
        raise ValueError("%s 需要字符串" % path)
    val = value.strip()
    if len(val) > 500:
        raise ValueError("%s 过长（最多 500 字符）" % path)
    if path == "subscription.scan_cron":
        from .cron import CronError, parse as parse_cron
        try:
            parse_cron(val)
        except CronError as exc:
            raise ValueError("Cron 表达式无效：%s" % exc)
    if path == "ai.base_url" and val and not (val.startswith("http://") or val.startswith("https://")):
        raise ValueError("模型接口地址需要以 http:// 或 https:// 开头")
    return val


def _flatten_patch(patch: Any, prefix: str = "") -> List[Tuple[str, Any]]:
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是对象")
    out: List[Tuple[str, Any]] = []
    for key, value in patch.items():
        path = "%s.%s" % (prefix, key) if prefix else str(key)
        if path in FIELDS:
            out.append((path, value))
        elif isinstance(value, dict):
            out.extend(_flatten_patch(value, path))
        else:
            if is_secret(path):
                raise ValueError("设置项 %s 包含密钥，不能在助手里修改" % path)
            raise ValueError("不支持修改设置项 %s；先调用 settings_search 查可用键" % path)
    return out


def validate_patch(patch: Dict[str, Any]) -> List[Tuple[str, Any]]:
    items = _flatten_patch(patch)
    if not items:
        raise ValueError("patch 为空")
    out: List[Tuple[str, Any]] = []
    for path, value in items:
        if is_secret(path):
            raise ValueError("设置项 %s 包含密钥，不能在助手里修改" % path)
        meta = FIELDS[path]
        out.append((path, _check_value(path, value, meta)))
    return out


def plan(cfg: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    items = validate_patch(patch)
    diff: List[Dict[str, Any]] = []
    warnings: List[str] = []
    requires_restart = False
    for path, value in items:
        meta = FIELDS[path]
        before, existed = _get_value(cfg, path)
        if existed and before == value:
            continue
        item = {
            "path": path,
            "label": meta.get("label") or path,
            "type": meta.get("type") or "str",
            "before": before,
            "after": value,
            "existed_before": bool(existed),
        }
        diff.append(item)
        if meta.get("requires_restart"):
            requires_restart = True
        if path.startswith("ai.insights"):
            warnings.append("该设置影响问库摘要是否发送给云端模型，请确认隐私边界")
        if path == "scraper.overwrite" and value:
            warnings.append("打开后会覆盖已有的人工编辑结果，请确认")
        if path == "nfo_export.on_conflict" and value == "overwrite":
            warnings.append("NFO 冲突时会整份重写（保留 .nfo.bak 备份），请确认")
    if not diff:
        raise ValueError("没有检测到变化：当前值已经与目标值一致")
    if requires_restart:
        warnings.append("该修改可能需要重启后端才能生效")
    warnings = list(dict.fromkeys(warnings))
    return {
        "patch": patch,
        "diff": diff,
        "warnings": warnings,
        "requires_restart": requires_restart,
        "risk": "medium" if (requires_restart or warnings) else "low",
    }



