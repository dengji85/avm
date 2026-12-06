# -*- coding: utf-8 -*-
"""文件名推导标签（与刮削元数据严格分开）。

为什么单独成模块：
  * 这是纯规则职责：输入文件名 / 目录名，输出「标签 + 置信度 + 证据」，
    不碰 HTTP、不碰刮削站点，便于单测与后续做成用户可编辑的规则；
  * 中文字幕（C/CH/CHS）、无码（U/UC）、流出（LEAK）、4K、VR、LTX 去码、
    国产厂牌这些信息只存在于文件名里，属于「文件事实推测」而非站点元数据，
    必须带来源和置信度，允许用户忽略。

规则优先级由 store.set_tag_links 统一处理：manual > scraper > filename > ai；
用户隐藏（suppressed）或锁定（locked）的标签不会被这里重新加回。
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .config import load_config
from .store import set_tag_links

# 内置规则。pattern 使用 re.IGNORECASE；token 边界避免把 latex 里的 ltx、
# 标题里的普通字母 C 误判成中文字幕。
# 文件名里的中文括号 / 全角括号统一成半角，让所有规则的边界写法都能命中
_NAME_TRANS = str.maketrans({
    "【": "[", "】": "]", "〔": "[", "〕": "]", "［": "[", "］": "]",
    "（": "(", "）": ")",
})

_RULES: Tuple[Dict[str, Any], ...] = (
    {
        "id": "sub_cn",
        "tag": "中文字幕",
        "group": "字幕",
        "confidence": 85,
        "scopes": ("filename",),
        # 与 parser 的标记识别保持同一套通行写法：-C / -CH / 171CH（紧贴数字）/ 中字
        "pattern": (
            r"(中文字幕|中字|简体|繁體|繁体|字幕|chinese\s*sub(?:title)?s?|\bsubbed\b|"
            r"[-_](?:c|ch|uc|chs|cht|sub)(?=[\s.\-_\]]|$)|"
            r"(?<=\d)(?:ch|chs|cht|chn|chi|chinese|c|uc|sub)(?=$|[\s._\-]))"
        ),
    },
    {
        "id": "uncen",
        "tag": "无码",
        "group": "版本来源",
        "confidence": 85,
        "scopes": ("filename",),
        "pattern": (
            r"(无码|無碼|無修正|无修正|uncensor(?:ed)?|uncen|"
            r"[-_](?:u|uc)(?=[\s.\-_\]]|$)|"
            r"(?<=\d)(?:unc|uc|u)(?=$|[\s._\-]))"
        ),
    },
    {
        # 泛化的「破解」：不含官方无码，也不等同于 LTX 去码；命中后单独标一个推测标签
        "id": "crack",
        "tag": "破解",
        "group": "版本来源",
        "confidence": 50,
        "scopes": ("filename",),
        "pattern": r"破解(?:版)?|decensor(?:ed)?",
    },
    {
        "id": "leak",
        "tag": "流出",
        "group": "版本来源",
        "confidence": 90,
        "scopes": ("filename",),
        "pattern": r"流出|泄漏|泄露|(?:^|[._\-\s\[\]()])(?:leak|leaked)(?=$|[._\-\s\[\]()])",
    },
    {
        "id": "uhd4k",
        "tag": "4K",
        "group": "画质",
        "confidence": 95,
        "scopes": ("filename",),
        "pattern": r"(?:^|[._\-\s\[\]()])(?:4k|2160p|uhd)(?=$|[._\-\s\[\]()])",
    },
    {
        "id": "vr",
        "tag": "VR",
        "group": "格式",
        "confidence": 90,
        "scopes": ("filename",),
        "pattern": r"(?:^|[._\-\s\[\]()])(?:vr|3dvr)(?=$|[._\-\s\[\]()])",
    },
    {
        # LTX-2 / LTX 2.3 被用于 AI 去马赛克；文件名里的 ltx / AI破解 / 去码
        # 只能说明「这个文件大概率是 AI 处理版」，不能冒充官方无码元数据。
        "id": "ltx_ai",
        "tag": "LTX破解",
        "group": "版本来源",
        "confidence": 55,
        "scopes": ("filename",),
        "pattern": (
            # 独立 LTX / LTX-2 / LTX 2.5 / LTX v2.3
            r"(?:^|[._\-\s\[\]()])ltx(?:[\s._-]*v?\d+(?:\.\d+)?)?"
            r"(?:[\s._-]*(?:破解|版|修复|修復|去[码馬]|decensor(?:ed)?))?"
            r"(?=$|[._\-\s\[\]()])"
            # 【LTX破解】/ LTX修复 / LTX去码 这类紧贴写法
            r"|ltx[\s._-]*(?:破解|版|修复|修復|去[码馬]|decensor(?:ed)?)"
            # Jasna 是常见的 LTX 去码工具，文件名里出现也可作为弱证据
            r"|(?:^|[._\-\s\[\]()])jasna(?=$|[._\-\s\[\]()])"
            r"|ai[\s._-]*(?:破解|去[码馬]|解码|解碼|修复|修復|去马赛克|去馬賽克|decensor(?:ed)?)"
            r"|(?:去除?|去)[\s._-]*(?:马赛克|馬賽克)"
            r"|decensor(?:ed)?"
        ),
    },
)

# 国产番号前缀：只在「前缀 + 数字」完整番号边界上匹配，避免 MDBK-346（BAZOOKA 的
# 日系番号）被误判成麻豆 MD。置信度压低，前端统一标为「推测」。
_BUILTIN_CODES: Tuple[Tuple[str, str, int], ...] = (
    ("MDUS", "麻豆传媒", 48), ("MDWP", "麻豆传媒", 48), ("MDTR", "麻豆传媒", 48),
    ("MDHT", "麻豆传媒", 48), ("MDVR", "麻豆传媒", 48), ("MDX", "麻豆传媒", 46),
    ("MDL", "麻豆传媒", 46), ("MDS", "麻豆传媒", 46), ("MD", "麻豆传媒", 44),
    ("91KCM", "91制片厂", 50), ("91XCM", "91制片厂", 48),
    ("91CM", "91制片厂", 48), ("91TV", "91制片厂", 44),
    ("SWAG", "SWAG", 55),
)

# 国产厂牌词表：文件名 / 目录命中即给厂牌标签，并附带「国产」标签。
# 准确度天然较低（用户可能只是把厂牌名放进了目录），所以置信度压低。
_BUILTIN_STUDIOS: Dict[str, str] = {
    "麻豆传媒": "麻豆传媒",
    "麻豆": "麻豆传媒",
    "madou": "麻豆传媒",
    "星空传媒": "星空传媒",
    "星空无限": "星空传媒",
    "天美传媒": "天美传媒",
    "蜜桃传媒": "蜜桃传媒",
    "果冻传媒": "果冻传媒",
    "精东影业": "精东影业",
    "皇家华人": "皇家华人",
    "乌鸦传媒": "乌鸦传媒",
    "大象传媒": "大象传媒",
    "玩偶姐姐": "玩偶姐姐",
    "扣扣传媒": "扣扣传媒",
    "扣扣": "扣扣传媒",
    "糖心vlog": "糖心Vlog",
    "糖心": "糖心Vlog",
    "星空無限": "星空传媒",
    "皇家華人": "皇家华人",
    "swag": "SWAG",
    "91制片厂": "91制片厂",
    "国产": "国产",
    "國產": "国产",
}


def _tags_cfg(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if cfg is None:
        cfg = load_config(refresh=True)
    value = cfg.get("tags") if isinstance(cfg, dict) else None
    return value if isinstance(value, dict) else {}


def _resolved_rules(tags_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把内置规则与用户覆盖合并，并编译正则。"""
    overrides = tags_cfg.get("rules")
    overrides = overrides if isinstance(overrides, dict) else {}
    result: List[Dict[str, Any]] = []
    for base in _RULES:
        rule = dict(base)
        patch = overrides.get(base["id"])
        if isinstance(patch, dict):
            for key in ("enabled", "tag", "confidence", "pattern", "group"):
                if key in patch:
                    rule[key] = patch[key]
        if not rule.get("enabled", True):
            continue
        try:
            rule["_re"] = re.compile(str(rule["pattern"]), re.IGNORECASE)
        except re.error:
            continue
        result.append(rule)
    return result


def _add_hit(hits: Dict[str, Dict[str, Any]], name: str, confidence: int,
             group: str, rule_id: str, evidence: str, min_confidence: int) -> None:
    name = (name or "").strip()
    if not name or int(confidence) < int(min_confidence):
        return
    cur = hits.get(name)
    if cur is None or int(confidence) > int(cur["confidence"]):
        hits[name] = {
            "name": name,
            "confidence": int(confidence),
            "group": group,
            "rule_id": rule_id,
            "evidence": evidence,
        }
    elif evidence and evidence not in str(cur.get("evidence") or ""):
        cur["evidence"] = (str(cur["evidence"]) + "；" + evidence).strip("；")


def describe_rules(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """返回内置规则及用户覆盖后的生效值，供设置页编辑。"""
    tags_cfg = _tags_cfg(cfg)
    overrides = tags_cfg.get("rules")
    overrides = overrides if isinstance(overrides, dict) else {}
    out: List[Dict[str, Any]] = []
    for base in _RULES:
        patch = overrides.get(base["id"])
        patch = patch if isinstance(patch, dict) else {}
        out.append({
            "id": base["id"],
            "tag": str(patch.get("tag") or base.get("tag") or ""),
            "group": str(patch.get("group") or base.get("group") or ""),
            "scopes": list(base.get("scopes") or ("filename",)),
            "default_confidence": int(base.get("confidence") or 0),
            "confidence": int(patch.get("confidence", base.get("confidence") or 0)),
            "enabled": bool(patch.get("enabled", base.get("enabled", True))),
            # 正则可以按规则覆盖；设置页的「高级」与测试工具都要看到当前生效值
            "default_tag": str(base.get("tag") or ""),
            "default_group": str(base.get("group") or ""),
            "default_pattern": str(base.get("pattern") or ""),
            "pattern": str(patch.get("pattern") or base.get("pattern") or ""),
        })
    return out


def match_paths(paths: Sequence[str], folder: str = "",
                cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """根据文件名 / 目录名生成标签候选，返回带置信度与证据的列表。"""
    tags_cfg = _tags_cfg(cfg)
    if not bool(tags_cfg.get("derive_enabled", True)):
        return []
    try:
        min_confidence = int(tags_cfg.get("min_confidence", 0) or 0)
    except (TypeError, ValueError):
        min_confidence = 0

    rules = _resolved_rules(tags_cfg)
    hits: Dict[str, Dict[str, Any]] = {}
    filenames = [os.path.basename(str(p)) for p in paths or [] if str(p or "").strip()]
    normalized = [name.translate(_NAME_TRANS) for name in filenames]
    for filename, clean_name in zip(filenames, normalized):
        for rule in rules:
            scopes = rule.get("scopes") or ("filename",)
            if "filename" in scopes and rule["_re"].search(clean_name):
                _add_hit(hits, str(rule["tag"]), int(rule.get("confidence", 0)),
                         str(rule.get("group") or ""), str(rule["id"]),
                         filename, min_confidence)

    # 国产厂牌：文件名优先级高于目录，命中后附带「国产」
    studios = dict(_BUILTIN_STUDIOS)
    extra = tags_cfg.get("extra_studios")
    if isinstance(extra, dict):
        for token, tag in extra.items():
            if str(token or "").strip() and str(tag or "").strip():
                studios[str(token)] = str(tag)
    folder_l = str(folder or "").lower()
    for filename, clean_name in zip(filenames, normalized):
        filename_l = clean_name.lower()
        for token, tag in studios.items():
            token_l = token.lower()
            if token_l and token_l in filename_l:
                _add_hit(hits, tag, 45, "厂牌", "studio", filename, min_confidence)
                _add_hit(hits, "国产", 40, "产地", "studio", filename, min_confidence)
            elif token_l and folder_l and token_l in folder_l:
                _add_hit(hits, tag, 35, "厂牌", "studio", "目录：" + str(folder),
                         min_confidence)
                _add_hit(hits, "国产", 32, "产地", "studio", "目录：" + str(folder),
                         min_confidence)

    # 国产番号前缀：MD-0047 / MDX-0123 / SWAG-123 / 91CM-123 …
    code_map: Dict[str, Tuple[str, int]] = {
        prefix: (tag, confidence) for prefix, tag, confidence in _BUILTIN_CODES
    }
    extra_codes = tags_cfg.get("extra_codes")
    if isinstance(extra_codes, dict):
        for prefix, tag in extra_codes.items():
            if str(prefix or "").strip() and str(tag or "").strip():
                # 自定义前缀无法判断可靠度，统一用较低置信度
                code_map[str(prefix).strip()] = (str(tag).strip(), 35)
    code_rules = []
    for prefix, (tag, confidence) in sorted(
            code_map.items(), key=lambda x: len(x[0]), reverse=True):
        pattern = re.compile(
            rf"(?:^|[._\-\s\[\]()]){re.escape(prefix)}(?:[-_. ]?\d{{2,6}})"
            rf"(?=$|[._\-\s\[\]()])", re.IGNORECASE)
        code_rules.append((pattern, tag, confidence))
    for filename, clean_name in zip(filenames, normalized):
        for pattern, tag, confidence in code_rules:
            if not pattern.search(clean_name):
                continue
            _add_hit(hits, tag, confidence, "厂牌", "studio_code",
                     filename, min_confidence)
            _add_hit(hits, "国产", max(30, confidence - 5), "产地",
                     "studio_code", filename, min_confidence)
    # 目录名里带番号也作为弱证据（低于文件名一档）
    folder_clean = (str(folder or "").replace("\\", " ").replace("/", " ")
                    .translate(_NAME_TRANS))
    if folder_clean:
        for pattern, tag, confidence in code_rules:
            if not pattern.search(folder_clean):
                continue
            conf = max(30, confidence - 12)
            _add_hit(hits, tag, conf, "厂牌", "studio_code",
                     "目录：" + str(folder), min_confidence)
            _add_hit(hits, "国产", max(30, conf - 5), "产地",
                     "studio_code", "目录：" + str(folder), min_confidence)

    # 已经识别出 LTX 去码时，不再重复挂一个泛化的「破解」
    if "LTX破解" in hits and "破解" in hits:
        hits.pop("破解", None)

    return sorted(hits.values(), key=lambda x: (-int(x["confidence"]), x["name"]))


def apply_for_movie(conn, movie_id: int, paths: Optional[Iterable[str]] = None,
                    folder: Optional[str] = None,
                    cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """重算单部影片的文件名标签；只替换 origin='filename' 的关联。

    人工 / 刮削 / AI 标签以及用户抑制、锁定状态都由 set_tag_links 保护。
    """
    if paths is None:
        rows = conn.execute(
            "SELECT path FROM movie_files WHERE movie_id = ? AND COALESCE(missing, 0) = 0",
            (movie_id,),
        ).fetchall()
        paths = [r["path"] for r in rows]
    if folder is None:
        row = conn.execute("SELECT folder FROM movies WHERE id = ?", (movie_id,)).fetchone()
        folder = str(row["folder"] or "") if row else ""

    hits = match_paths(list(paths), folder=folder or "", cfg=cfg)
    # 先清掉旧的推导标签（被用户锁定/隐藏的记录会保留），再写入本次命中
    set_tag_links(conn, movie_id, [], origin="filename", replace_origin=True)
    for hit in hits:
        set_tag_links(
            conn, movie_id, [hit["name"]], origin="filename",
            confidence=int(hit["confidence"]),
            evidence=str(hit.get("evidence") or ""),
            replace_origin=False,
        )
    return hits
