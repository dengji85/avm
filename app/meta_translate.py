# -*- coding: utf-8 -*-
"""元数据翻译：把影片标题 / 简介用 AI 译成目标语言，并缓存结果。

与 translate.py（字幕翻译）分工不同：
  * 字幕翻译读字幕原文、产出 SRT 文件；本模块只读 movies.title / movies.plot，
    译文写 movie_translations 表（按 movie_id + lang + field 各自缓存）。
  * 缓存用源文本 SHA1 校验：重新刮削改了标题或简介后旧译文自动失效，
    下次翻译会按新原文重译；同一原文不重复调用模型。
  * 文本已是目标语言时直接复用原文（不发请求），但仍记缓存，
    这样批量任务的「未翻译」范围下次不会再选中它。
  * 不写回 movies.title / movies.plot：原文不动，译文由详情页按语言读取。
"""
from __future__ import annotations

import hashlib
import time
from typing import Any, Dict, List, Optional

from . import ai_core, ai_prompts
from .ai_core import AIConfig, AiError, chat_json, register_prompt
from .config import load_config
from .db import db, query_all, query_one

# 与字幕翻译同一组目标语言；元数据多为日文 / 中文 / 英文，见 translate.TARGETS
TARGETS = ("zh-Hans", "zh-Hant", "en")
TARGET_NAMES = {"zh-Hans": "简体中文", "zh-Hant": "繁体中文", "en": "英文"}
FIELDS = ("title", "plot")
MAX_TITLE_CHARS = 300
MAX_PLOT_CHARS = 6000

# 繁体特征字（与 subqc.detect_lang 同口径）：只用于粗判「是否已是目标语言」
_TRAD_CHARS = "體臺灣與為這將會說話時對過還裡個們來東車馬龍門風電買賣開關題讓認識價錢頭長間"

register_prompt("meta.translate", "v1")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _src_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()


def _clean(text: Any, limit: int) -> str:
    return str(text or "").strip()[:limit]


def source_texts(movie: Dict[str, Any]) -> Dict[str, str]:
    """取要翻译的源文本（标题 / 简介）。标题为空时退回 original_title。"""
    return {
        "title": _clean(movie.get("title") or movie.get("original_title"), MAX_TITLE_CHARS),
        "plot": _clean(movie.get("plot"), MAX_PLOT_CHARS),
    }


def looks_like_target(text: str, target: str) -> bool:
    """保守判断文本是否已经是目标语言（只用于省掉无意义的调用）。"""
    s = str(text or "").strip()
    if not s:
        return True
    if target not in TARGETS:
        return False
    kana = sum(1 for c in s if "\u3040" <= c <= "\u30ff")
    han = sum(1 for c in s if "\u4e00" <= c <= "\u9fff")
    if kana > 0:
        return False
    if target == "zh-Hans":
        return han >= 4 and not any(c in _TRAD_CHARS for c in s)
    if target == "zh-Hant":
        return han >= 4 and any(c in _TRAD_CHARS for c in s)
    if target == "en":
        latin = sum(1 for c in s if c.isascii() and c.isalpha())
        return han == 0 and latin >= 2 and latin / max(1, len(s)) > 0.4
    return False


def cached_map(conn, movie_id: int) -> Dict[str, Dict[str, str]]:
    """详情页用：该片仍然对得上源文本的已存译文 {lang: {field: text}}。"""
    row = query_one(conn, "SELECT title, original_title, plot FROM movies WHERE id = ?",
                    (movie_id,))
    if not row:
        return {}
    src = source_texts(row)
    out: Dict[str, Dict[str, str]] = {}
    for r in query_all(
            conn,
            "SELECT lang, field, source_hash, text FROM movie_translations "
            "WHERE movie_id = ?", (movie_id,)):
        field = str(r.get("field") or "")
        raw = src.get(field) or ""
        if field not in FIELDS or not raw:
            continue
        if str(r.get("source_hash") or "") != _src_hash(raw):
            continue
        out.setdefault(str(r.get("lang") or ""), {})[field] = str(r.get("text") or "")
    return out


def title_map(conn, rows: List[Dict[str, Any]], lang: str) -> Dict[int, str]:
    """列表 / 卡片用：返回 {movie_id: 译文标题}（仅匹配当前源文本且与原文不同）。

    rows 需要含 id / title / original_title；一次查询批量取，避免每张卡片各查一次。
    """
    if not lang or lang not in TARGETS or not rows:
        return {}
    ids = [int(r["id"]) for r in rows if r.get("id") is not None]
    if not ids:
        return {}
    ph = ",".join("?" for _ in ids)
    hits = query_all(
        conn,
        "SELECT movie_id, source_hash, text FROM movie_translations "
        "WHERE lang = ? AND field = 'title' AND movie_id IN (%s)" % ph,
        (lang, *ids))
    by_id: Dict[int, List[Dict[str, Any]]] = {}
    for r in hits:
        by_id[int(r["movie_id"])] = r
    out: Dict[int, str] = {}
    for r in rows:
        mid = int(r["id"])
        hit = by_id.get(mid)
        if not hit:
            continue
        src = source_texts({"title": r.get("title") or "",
                            "original_title": r.get("original_title") or ""})["title"]
        text = str(hit.get("text") or "")
        if not src or not text or text == src:
            continue
        if str(hit.get("source_hash") or "") != _src_hash(src):
            continue
        out[mid] = text
    return out


def stale_ids(conn, rows: List[Dict[str, Any]], target: str) -> List[int]:
    """批量任务「原文已变更 / 过期」范围：任一非空字段还缺当前源文本对应的译文。

    与 no_translation 的区别：改了标题或简介后旧缓存仍在表里，但源文本哈希对不上，
    no_translation 的 NOT EXISTS 不会选中它；这里按字段逐个比对哈希，选出需要重译的片。
    """
    if target not in TARGETS or not rows:
        return []
    ids = [int(r["id"]) for r in rows if r.get("id") is not None]
    if not ids:
        return []
    ph = ",".join("?" for _ in ids)
    hits = query_all(
        conn,
        "SELECT movie_id, field, source_hash FROM movie_translations "
        "WHERE lang = ? AND movie_id IN (%s)" % ph, (target, *ids))
    cache = {(int(r["movie_id"]), str(r["field"] or "")): str(r["source_hash"] or "")
             for r in hits}
    out: List[int] = []
    for r in rows:
        mid = int(r["id"])
        src = source_texts(r)
        stale = False
        for f in FIELDS:
            raw = src.get(f) or ""
            if raw and cache.get((mid, f)) != _src_hash(raw):
                stale = True
                break
        if stale:
            out.append(mid)
    return out


def _save(conn, movie_id: int, lang: str, field: str, source_hash: str,
          source_text: str, text: str, model: str) -> None:
    conn.execute(
        "INSERT INTO movie_translations(movie_id, lang, field, source_hash, source_text, "
        "text, model, updated_at) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(movie_id, lang, field) DO UPDATE SET "
        "source_hash=excluded.source_hash, source_text=excluded.source_text, "
        "text=excluded.text, model=excluded.model, updated_at=excluded.updated_at",
        (movie_id, lang, field, source_hash, source_text, text, model, _now()))


def _ask_model(c: AIConfig, target: str, need: List[str], src: Dict[str, str],
               cfg: Dict[str, Any], use_cache: bool = True) -> Dict[str, str]:
    """一次调用同时翻译需要翻的字段；返回 {field: 译文}（无效字段略去）。"""
    parts: List[str] = []
    if "title" in need:
        parts.append("标题：%s" % src["title"])
    if "plot" in need:
        parts.append("简介：%s" % src["plot"])
    sys_text = ai_prompts.render("meta.translate", cfg,
                                 target=TARGET_NAMES.get(target, target))
    messages = [{"role": "system", "content": sys_text},
                {"role": "user", "content": "\n".join(parts)}]
    # 译文长度与原文同量级：给 1.8 倍余量；被截断时 ai_core 还会自动提高重试
    max_tokens = max(300, min(8000, int(sum(len(p) for p in parts) * 1.8) + 300))
    data = chat_json(c, messages, max_tokens=max_tokens,
                     purpose="meta.translate", use_cache=use_cache)
    if not isinstance(data, dict):
        raise AiError("模型返回的不是 JSON 对象")
    out: Dict[str, str] = {}
    for f in need:
        val = str(data.get(f) or "").strip()
        if not val or ai_core.looks_like_refusal(val):
            continue
        out[f] = val
    return out


def translate_movie(movie_id: int, target: str = "zh-Hans", *,
                    fields: Optional[List[str]] = None, force: bool = False,
                    cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """翻译一部影片的标题 / 简介并写入缓存，返回逐字段结果。

    force=True 跳过已有译文缓存重新调用模型（包括自动判定的同语言；原文为空仍跳过）。
    所有字段都没有可翻译内容时不会报错；需要调用模型但 AI 未启用时抛 ValueError，
    模型调用失败 / 返回不可用时抛 AiError。
    """
    target = str(target or "zh-Hans").strip()
    if target not in TARGETS:
        raise ValueError("不支持的目标语言：%s（可用：%s）" % (target, "/".join(TARGETS)))
    want = [f for f in (fields or FIELDS) if f in FIELDS] or list(FIELDS)
    cfg = cfg if cfg is not None else load_config(refresh=True)
    c = AIConfig.from_config(cfg)

    out: Dict[str, Dict[str, Any]] = {}
    hashes: Dict[str, str] = {}
    same_lang: List[str] = []
    need: List[str] = []

    with db() as conn:
        row = query_one(conn, "SELECT id, title, original_title, plot FROM movies WHERE id = ?",
                        (movie_id,))
        if not row:
            raise ValueError("影片不存在")
        src = source_texts(row)
        for f in want:
            raw = src.get(f) or ""
            hashes[f] = _src_hash(raw)
            if not raw:
                out[f] = {"text": "", "source": raw, "cached": False, "skipped": True,
                          "reason": "empty", "model": ""}
                continue
            if not force:
                hit = query_one(
                    conn,
                    "SELECT text, model FROM movie_translations "
                    "WHERE movie_id = ? AND lang = ? AND field = ? AND source_hash = ?",
                    (movie_id, target, f, hashes[f]))
                if hit is not None:
                    out[f] = {"text": str(hit.get("text") or ""), "source": raw,
                              "cached": True, "skipped": False, "reason": "",
                              "model": str(hit.get("model") or "")}
                    continue
            if looks_like_target(raw, target) and not force:
                # 已是目标语言：复用原文并记缓存，批量范围下次不再选中它；
                # force=True 时即使已是目标语言也真正调用模型（给出更通顺的译文）
                same_lang.append(f)
                out[f] = {"text": raw, "source": raw, "cached": True, "skipped": True,
                          "reason": "same_lang", "model": ""}
                continue
            need.append(f)

    # 已是目标语言的字段：复用原文并记缓存（短写入，不占着连接等模型）
    if same_lang:
        with db() as conn:
            for f in same_lang:
                _save(conn, movie_id, target, f, hashes[f], src[f], src[f], "")

    sent = 0
    model = ""
    if need:
        if not ai_core.is_available(cfg):
            raise ValueError("AI 未启用：请先在 设置 → AI 中配置接口与模型")
        model = c.model
        sent = sum(len(src[f]) for f in need)
        try:
            # force 重新翻译要真正再调用一次模型：绕过 ai_core 的短时缓存
            got = _ask_model(c, target, need, src, cfg, use_cache=not force)
        except AiError as e:
            raise AiError("元数据翻译失败：%s" % e) from e
        with db() as conn:
            for f in need:
                text = str(got.get(f) or "")
                if not text:
                    out[f] = {"text": "", "source": src[f], "cached": False,
                              "skipped": False, "reason": "", "model": "",
                              "error": "模型未返回该字段译文"}
                    continue
                _save(conn, movie_id, target, f, hashes[f], src[f], text, model)
                out[f] = {"text": text, "source": src[f], "cached": False,
                          "skipped": False, "reason": "", "model": model,
                          "error": ""}
        if not any(str(out.get(f, {}).get("text") or "") for f in need):
            raise AiError("模型没有返回可用的译文（可能触发内容过滤），可换一个模型或调整提示词")

    translated = sum(
        1 for f in want
        if out.get(f, {}).get("text")
        and not out[f].get("cached") and not out[f].get("skipped"))
    return {"target": target, "fields": out, "chars": sent,
            "translated": translated, "model": model}
