# -*- coding: utf-8 -*-
"""用户 / 模型提供的正则的安全检查与样例测试。

标签规则会在扫描和整库重算时反复执行，一条慢正则（ReDoS）能把扫描拖死。
这里做三件事：
1. 长度、编译、明显的嵌套量词检查；
2. 用样例跑一遍，返回命中 / 分组 / 耗时；
3. 如果装了可选的 ``regex`` 模块，用它的 ``timeout`` 做硬超时；没装则只能
   依赖静态检查 + 短样例，至少把明显危险的正则挡在保存之前。
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Sequence

try:  # 可选依赖：支持 timeout=，未安装时降级到标准库 re
    import regex as _regex  # type: ignore
except Exception:  # noqa: BLE001
    _regex = None

MAX_PATTERN = 500
MAX_SAMPLE = 200
MAX_SAMPLES = 50
DEFAULT_TIMEOUT_MS = 200

#: 明显的嵌套量词：\((a+)+\)、\((a*)*\)、\((a|a)*\) 等
_NESTED_QUANT = re.compile(r"\([^()]*[+*][^()]*\)[+*]")
_ALT_QUANT = re.compile(r"\([^()]*\|[^()]*\)[+*]")


def _flags_value(flags: str) -> int:
    value = 0
    text = str(flags or "")
    if "i" in text:
        value |= re.IGNORECASE
    if "m" in text:
        value |= re.MULTILINE
    if "s" in text:
        value |= re.DOTALL
    if "x" in text:
        value |= re.VERBOSE
    return value


def check_pattern(pattern: str) -> Dict[str, Any]:
    """静态检查；返回 ``{ok, error, warnings}``。"""
    text = str(pattern or "")
    warnings: List[str] = []
    if not text.strip():
        return {"ok": False, "error": "正则不能为空", "warnings": []}
    if len(text) > MAX_PATTERN:
        return {"ok": False, "error": "正则过长（最多 %d 字符）" % MAX_PATTERN,
                "warnings": warnings}
    try:
        re.compile(text)
    except re.error as exc:
        return {"ok": False, "error": "正则无效：%s" % exc, "warnings": warnings}
    if _NESTED_QUANT.search(text):
        return {"ok": False,
                "error": "正则包含嵌套量词（如 (a+)+），可能触发 ReDoS；请拆开或改用更明确的边界",
                "warnings": warnings}
    if _ALT_QUANT.search(text):
        warnings.append("正则包含「分组 + 量词」结构，建议缩小量词范围并多测几个样例")
    return {"ok": True, "error": "", "warnings": warnings}


def test_pattern(pattern: str, samples: Sequence[str],
                 flags: str = "i", timeout_ms: int = DEFAULT_TIMEOUT_MS) -> Dict[str, Any]:
    """用样例测试正则；使用与标签规则相同的「搜索」语义（不是 fullmatch）。"""
    chk = check_pattern(pattern)
    if not chk["ok"]:
        return {"ok": False, "error": chk["error"], "warnings": chk["warnings"], "results": []}

    py_flags = _flags_value(flags)
    timeout = max(20, int(timeout_ms or DEFAULT_TIMEOUT_MS)) / 1000.0
    results: List[Dict[str, Any]] = []
    warnings = list(chk["warnings"])
    for raw in list(samples or [])[:MAX_SAMPLES]:
        sample = str(raw or "")
        if len(sample) > MAX_SAMPLE:
            sample = sample[:MAX_SAMPLE]
            warnings.append("样例过长，已截断到 %d 字符" % MAX_SAMPLE)
        started = time.perf_counter()
        item: Dict[str, Any] = {"sample": sample, "matched": False,
                                "groups": [], "ms": 0, "error": ""}
        try:
            if _regex is not None:
                m = _regex.search(pattern, sample, flags=int(py_flags), timeout=timeout)
            else:
                m = re.search(pattern, sample, py_flags)
            if m:
                item["matched"] = True
                item["groups"] = [g for g in (m.groups() or []) if g is not None][:8]
        except TimeoutError:
            item["error"] = "匹配超时（> %d ms）" % int(timeout * 1000)
            warnings.append("样例 %s 匹配超时，正则可能过慢" % sample[:40])
        except Exception as exc:  # noqa: BLE001
            item["error"] = str(exc)[:160]
        item["ms"] = int((time.perf_counter() - started) * 1000)
        if not item["error"] and item["ms"] > int(timeout * 1000):
            warnings.append("样例 %s 匹配耗时 %d ms，接近或超过阈值" % (sample[:40], item["ms"]))
        results.append(item)
    if not results:
        warnings.append("没有提供样例：无法验证命中与误命中")
    return {
        "ok": True,
        "error": "",
        "warnings": list(dict.fromkeys(warnings))[:8],
        "results": results,
        "engine": "regex" if _regex is not None else "re",
        "timeout_ms": int(timeout * 1000),
    }
