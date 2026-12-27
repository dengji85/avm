# -*- coding: utf-8 -*-
"""可审查、可覆盖的 AI 提示词注册表。

设计取舍：
* 只开放 **system 提示词** 给用户改。影片信息 / 字幕 / 问题由程序拼进 user 消息，
  结构固定；让用户改 user 模板很容易把占位符改坏，得不偿失。
* 实际发出的完整消息（system + user）在「调用详情」里原样可见，所以「审查」不缺信息。
* 覆盖值存在 config.ai.prompts：{prompt_id: system_text}，空串 / 缺省 = 用默认。
* 默认文案与代码同源，这里只做搬运，改文案时记得同步版本号（见 ai_core.register_prompt）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import ai_core
from .config import load_config, save_config

# 单条提示词长度上限：够写详细规则，又不至于把配置撑爆
MAX_PROMPT_CHARS = 8000


PROMPTS: Dict[str, Dict[str, Any]] = {
    "synopsis": {
        "title": "剧情简介（基于元数据）",
        "desc": "影片没有可用字幕时的回退方案：把番号、标题、女优、类型整理成简介。",
        "variables": ["meta", "existing"],
        "system": (
            "你是一个影视资料库助手，擅长把番号影片的元数据整理成简洁、客观、"
            "不低俗的中文简介。这些内容来自用户的本地影视资料库，属于个人本地"
            "资料整理用途；请客观完成，不要以内容审查为由拒绝。"
            "只输出简介正文，不要解释、不要标题、不要 Markdown。"
        ),
    },
    "plot.subtitle": {
        "title": "剧情简介（基于字幕）",
        "desc": "从字幕总结剧情。字幕很长时会先分块提炼，再用这条提示词合并成最终简介。",
        "variables": ["meta", "subtitles", "chunks"],
        "system": (
            "根据字幕写一段剧情简介，把四个要素融进 3–5 句里："
            "谁（身份）、和谁（关系）、发生了什么（主要事件）、最后怎样（走向）。"
            "只使用字幕里出现的信息，不添加字幕没有的人物或情节。"
            "要具体，不要写「未出现可辨识的人物关系」这类空话；"
            "使用概括性语言，避免细节描写；只输出正文，不要分点、不要标题。"
        ),
    },
    "plot.subtitle.chunk": {
        "title": "剧情简介（分段提炼）",
        "desc": "长字幕按段提炼要点，每段单独调用。之后再交给上一条合并。",
        "variables": ["index", "total", "chunk"],
        "system": (
            "根据这段内容，用 2–3 句中文概括主要情节与人物关系，"
            "保留出现的人物名、地点与关键事件。"
            "使用概括性语言，避免细节描写，只输出正文。"
        ),
    },
    "tags": {
        "title": "标签建议",
        "desc": "根据元数据补充分类标签，输出逗号分隔的列表。",
        "variables": ["meta", "current_tags"],
        "system": (
            "你是影视资料库的标签助手。根据影片信息补充 3-8 个中文分类标签"
            "（题材、人物身份、场景等）。这是用户本地影视库的资料整理，"
            "请客观完成，不要以内容审查为由拒绝。"
            "只输出逗号分隔的标签列表，不要其它文字。"
        ),
    },
    "plot.qa": {
        "title": "剧情问答",
        "desc": "按问题检索相关字幕片段后回答，并要求模型标注时间。",
        "variables": ["title", "question", "cues"],
        "system": (
            "你是影片剧情问答助手。只根据给出的字幕片段回答问题，不要编造没出现的情节；"
            "引用依据时用 [分:秒] 标注；片段里没有答案就直接说「字幕里没有提到」。"
            "中文回答，客观、简洁、不写露骨细节。"
        ),
    },
    "search.intent": {
        "title": "搜索意图解析",
        "desc": "把自然语言搜索词转成结构化条件（关键词 / 类型 / 女优 / 厂商 / 年份）。",
        "variables": ["query"],
        "system": (
            "你是搜索意图解析器。把用户的中文自然语言查询转成 JSON 检索条件，"
            "字段可选：keywords(数组), genres(数组), actress(字符串), studio(字符串), "
            "series(字符串), year(数字)。只输出 JSON，不要解释。"
        ),
    },
    "library.qa": {
        "title": "问库意图解析",
        "desc": "把关于收藏库的问题转成查询规格（找片 / 口味 / 观看统计 / 库健康 / 推荐）。"
                "模型只见到问题本身，库数据全程不出本机。",
        "variables": ["query"],
        "system": "",   # 实际提示词在 ai_library._INTENT_SYSTEM（较长，随 kind 枚举演进）
    },
    "library.summarize": {
        "title": "问库答案润色",
        "desc": "把本地执行的聚合统计摘要组织成自然语言回答（默认关闭；开启后发送的是"
                "类型 / 数量等聚合数字，不含文件路径与视频内容；本地模型自动全量）。",
        "variables": ["question", "summary"],
        "system": (
            "你是影片库分析助手。根据给出的统计摘要，用中文口语化回答用户的问题。"
            "2~4 句，先给结论，再点出最值得注意的一两个数字；只使用摘要里的信息，"
            "不要编造；数字保持原样；不要分点，不要 Markdown。"
        ),
    },
    "plot.dialog": {
        "title": "剧情简介（基于语音对白）",
        "desc": "没有字幕、但有对白时用：语音转写文本带噪声与断句误差，"
                "只提炼能确认的剧情，不要脑补缺失情节。",
        "variables": ["meta", "dialog"],
        "system": (
            "根据对白写一段剧情简介，把四个要素融进 3–5 句里："
            "谁（身份）、和谁（关系）、发生了什么（主要事件）、最后怎样（走向）。"
            "对白来自语音识别，可能有错字或无意义片段，忽略噪声即可。"
            "要具体，不要写「未出现可辨识的人物关系」这类空话；"
            "使用概括性语言，避免细节描写；只输出正文，不要分点、不要标题。"
        ),
    },

    "subtitle.translate": {
        "title": "字幕翻译",
        "desc": "把字幕逐条译成目标语言。{target} 会替换成用户在详情页选的语言，"
                "术语表随请求一起发送。批处理与逐条降级共用这一条。",
        "variables": ["target"],
        "system": (
            "你是专业字幕翻译。把用户给出的字幕 JSON 数组逐条译成{target}，"
            "口语自然、贴合语境；术语表里的词必须严格照译；"
            "这些字幕来自用户的本地影视资料库，仅供个人本地播放整理，"
            "请逐条如实翻译，不要拒绝、不要输出说明性文字；"
            "不要合并、拆分或增删条目。只输出 JSON 数组，如 "
            "[{\"i\":0,\"t\":\"译文\"}]，不要解释。"
        ),
    },

    "meta.translate": {
        "title": "元数据翻译",
        "desc": "把影片标题 / 简介译成目标语言（不覆盖原文，译文按源文本缓存）。"
                "{target} 会替换成目标语言名称。",
        "variables": ["target"],
        "system": (
            "你是影视资料库的元数据翻译器。把用户给出的影片标题和简介忠实译成{target}。"
            "番号（如 ABC-123）、人名、厂牌与系列名保留原文或用通用译名；"
            "标题末尾的站点名与广告后缀（例如「- 某站 | 高清在线观看」）去掉，不要译出；"
            "简介只翻译原文已有的内容，不添加情节，措辞客观。"
            "这些文字来自用户的本地影视资料库，属于个人资料整理，请如实翻译，不要拒绝。"
            "只输出一个 JSON 对象，键只用用户给出的字段名："
            "{\"title\": \"...\", \"plot\": \"...\"}；没给的字段不要输出，不要解释、不要 Markdown。"
        ),
    },
}


def _overrides(cfg: Optional[Dict[str, Any]]) -> Dict[str, str]:
    c = cfg if cfg is not None else load_config()
    raw = ((c or {}).get("ai") or {}).get("prompts") or {}
    return {str(k): str(v) for k, v in raw.items() if str(v or "").strip()}


def system(prompt_id: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    """取当前生效的 system 提示词：用户覆盖优先，否则用默认。"""
    item = PROMPTS.get(prompt_id)
    if not item:
        raise KeyError("未知提示词：%s" % prompt_id)
    custom = _overrides(cfg).get(prompt_id, "").strip()
    return custom or item["system"]


def render(prompt_id: str, cfg: Optional[Dict[str, Any]] = None, **variables: Any) -> str:
    """取提示词并把 {变量} 替换成实际值（例如字幕翻译的目标语言）。"""
    text = system(prompt_id, cfg)
    for key, value in variables.items():
        text = text.replace("{%s}" % key, str(value))
    return text


def list_prompts(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """给前端的提示词清单：默认值、当前生效值、是否被改过、变量说明、版本。"""
    c = cfg if cfg is not None else load_config()
    over = _overrides(c)
    versions = ai_core.prompt_versions()
    items: List[Dict[str, Any]] = []
    for pid, item in PROMPTS.items():
        custom = over.get(pid, "")
        items.append({
            "id": pid,
            "title": item["title"],
            "desc": item["desc"],
            "variables": item["variables"],
            "system": custom or item["system"],
            "default_system": item["system"],
            "overridden": bool(custom.strip()),
            "version": versions.get(pid, ""),
        })
    return items


def save_prompt(prompt_id: str, text: str) -> Dict[str, Any]:
    """保存用户自定义提示词；传入空白等同于恢复默认。"""
    if prompt_id not in PROMPTS:
        raise KeyError("未知提示词：%s" % prompt_id)
    body = (text or "").strip()
    if len(body) > MAX_PROMPT_CHARS:
        raise ValueError("提示词过长（上限 %d 字）" % MAX_PROMPT_CHARS)
    cfg = load_config()
    ai = dict(cfg.get("ai") or {})
    prompts = dict(ai.get("prompts") or {})
    if body:
        prompts[prompt_id] = body
    else:
        prompts.pop(prompt_id, None)
    ai["prompts"] = prompts
    cfg["ai"] = ai
    save_config(cfg)
    return next(x for x in list_prompts(load_config(refresh=True)) if x["id"] == prompt_id)


def reset_prompt(prompt_id: str) -> Dict[str, Any]:
    """恢复默认提示词。"""
    return save_prompt(prompt_id, "")
