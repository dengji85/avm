import os
from typing import Any, Dict, List, Optional

from .db import connect, query_all, query_one


def _file_rows(conn):
    """本地实体文件行：纯在线虚拟记录（kind='online'）不参与重复/版本判定。"""
    sql = (
        "SELECT f.id, f.path, f.size, f.mtime, f.part, f.movie_id, f.quick_hash, "
        "m.code, m.title, m.resolution "
        "FROM movie_files f JOIN movies m ON m.id = f.movie_id "
        "WHERE f.missing = 0 AND COALESCE(f.kind,'local') <> 'online'"
    )
    return query_all(conn, sql)


def find_exact_duplicates(conn) -> List[Dict[str, Any]]:
    """按 (size, quick_hash) 归组，识别内容完全相同的文件（跨目录/跨命名）。"""
    groups: Dict[tuple, List[dict]] = {}
    for r in _file_rows(conn):
        if not r["quick_hash"]:
            continue  # 未计算指纹的无法判定
        groups.setdefault((r["size"], r["quick_hash"]), []).append(dict(r))
    return [
        {"kind": "exact", "size": sz, "hash": h, "files": files}
        for (sz, h), files in groups.items() if len(files) > 1
    ]


def _version_meta(path: str) -> Dict[str, Any]:
    """按文件名解析单个文件的版本属性（不读视频流）。

    这是「原版 vs LTX / 中字 / 无码 / 4K」对比的数据基础：同一部影片的多条
    movie_files 可能来自不同压制版本，影片级 resolution 无法区分。
    """
    from . import parser, tag_rules
    try:
        flags = parser.detect_flags(path)
        resolution = parser.detect_resolution(path)
        hits = tag_rules.match_paths([path], folder="")
        version_tags = [str(h.get("name") or "") for h in hits if h.get("name")]
    except Exception:
        flags, resolution, version_tags = {}, "", []
    has_ltx = any(t in ("LTX破解", "破解") for t in version_tags)
    has_unc = "无码" in version_tags or bool(flags.get("uncensored"))
    has_leak = "流出" in version_tags or bool(flags.get("leak"))
    labels = []
    if not (has_ltx or has_unc or has_leak):
        labels.append("original")
    if has_ltx:
        labels.append("ltx")
    if has_unc:
        labels.append("uncensored")
    if has_leak:
        labels.append("leak")
    if flags.get("subtitle"):
        labels.append("subtitle")
    if flags.get("hd4k") or resolution == "2160p":
        labels.append("4k")
    if flags.get("vr"):
        labels.append("vr")
    return {
        "resolution": resolution,
        "flags": flags,
        "version_tags": version_tags,
        "labels": labels,
        "is_original": not (has_ltx or has_unc or has_leak),
    }


def movie_versions(conn, movie_id: int) -> Dict[str, Any]:
    """单片版本对比：每个本地文件的清晰度、字幕、无码、LTX 与推荐保留项。"""
    movie = query_one(
        conn, "SELECT id, code, title FROM movies WHERE id = ?", (movie_id,))
    if not movie:
        return {}
    files = query_all(
        conn,
        "SELECT id, path, filename, size, part, missing, "
        "COALESCE(kind, 'local') AS kind FROM movie_files "
        "WHERE movie_id = ? ORDER BY missing ASC, part, filename",
        (movie_id,),
    )
    for f in files:
        if f.get("kind") == "online":
            continue
        f.update(_version_meta(str(f.get("path") or "")))
    local = [f for f in files if f.get("kind") != "online"]
    best = pick_best(local) if local else None
    return {
        "movie_id": int(movie["id"]),
        "code": movie.get("code") or "",
        "title": movie.get("title") or "",
        "files": files,
        "has_original": any(f.get("is_original") for f in local),
        "recommended_file_id": int(best["id"]) if best else 0,
    }


def find_version_groups(conn) -> List[Dict[str, Any]]:
    """按番号归组，识别同一作品的不同版本（不同分辨率/压制/字幕/分片）。

    若同番号下的多个文件其实是分卷（xxx_1/xxx_2 这类去序号后基础名相同），
    则标记 multi_part=True，整组不计入版本冗余、也不参与劣质/损坏误判。
    """
    by_movie: Dict[int, List[dict]] = {}
    for r in _file_rows(conn):
        by_movie.setdefault(r["movie_id"], []).append(dict(r))
    groups = []
    for mid, files in by_movie.items():
        if len(files) < 2:
            continue
        group_mp = _mark_multi_part(files)
        for f in files:
            f.update(_version_meta(str(f.get("path") or "")))
        best = pick_best(files)
        groups.append({"kind": "version", "movie_id": mid, "code": files[0]["code"],
                       "title": files[0]["title"], "files": files, "multi_part": group_mp,
                       "has_original": any(f.get("is_original") for f in files),
                       "recommended_file_id": int(best["id"]) if best else 0})
    return groups


def pick_best(files: List[dict]) -> dict:
    """在同番号多版本里挑选推荐保留项：疑似原版优先，其次分辨率、字幕、体积。"""
    order = {"": 0, "480p": 1, "720p": 2, "1080p": 3, "1440p": 4, "2160p": 5}

    def score(f):
        return (1 if f.get("is_original") else 0,
                order.get(f.get("resolution") or "", 0),
                1 if "subtitle" in (f.get("labels") or []) else 0,
                f.get("size") or 0)

    return max(files, key=score)


def _down_prefixes() -> List[str]:
    """当前不可用的存储根前缀（外接盘 / NAS 掉线）。

    这些位置下的文件不做任何删除动作：`os.path.exists` 在盘没挂载时对所有文件
    都返回 False，若据此「清理失效记录」，拔一次盘就等于删库。
    """
    from . import roots as roots_mod
    from .config import roots_to_scan
    down = []
    for r in roots_to_scan():
        st = roots_mod.probe_root(r)
        if not st.usable:
            down.append(roots_mod.normalize_prefix(r))
    return down


def _delete_disk_file(path: str, cfg: Dict[str, Any], conn=None, file_row: Optional[dict] = None,
                      note: str = "dedupe") -> str:
    """删除单个磁盘文件。成功返回空串，失败返回中文原因。

    ``library.delete_to_recycle_bin`` 为真（默认）时移入**应用内回收站**
    （同盘 ``.avm_trash``，可在「最近删除」一键还原，见 ``app/trash.py``）；
    回收站移动失败时**不退回 os.remove**：清理劣质片可以重试，删错了不可恢复。
    """
    if not path:
        return "路径为空"
    if not os.path.exists(path):
        return ""  # 磁盘上本来就没有，记录可以直接清
    if conn is not None:
        from . import trash as trash_mod
        row = file_row or {}
        ok, reason = trash_mod.delete_file(
            conn, path, file_id=int(row.get("id") or 0),
            movie_id=int(row.get("movie_id") or 0), size=int(row.get("size") or 0),
            mode=note, cfg=cfg)
        return "" if ok else (reason or "删除失败")
    if bool((cfg.get("library") or {}).get("delete_to_recycle_bin", True)):
        try:
            from send2trash import send2trash
        except Exception:
            return "未安装 Send2Trash，无法移入回收站"
        try:
            send2trash(path)
            return ""
        except Exception:
            return "移入回收站失败（文件被占用或回收站不可用）"
    try:
        os.remove(path)
        return ""
    except OSError as exc:
        return "删除失败（%s）" % type(exc).__name__


def _group_targets(conn, kind: str, row: dict, target_ids: Optional[List[int]] = None) -> List[dict]:
    """算出「保留 row、移除同组其余文件」时要动的那些行。

    target_ids 非空时只取其中点名的文件（劣质片筛查点哪条清哪条），绝不扩散到
    同体积 / 同番号的其它文件。
    """
    if kind == "exact":
        sql = ("SELECT * FROM movie_files WHERE size = ? AND quick_hash = ? "
               "AND id <> ? AND missing = 0 AND COALESCE(kind,'local') <> 'online'")
        params: List[Any] = [row["size"], row["quick_hash"], row["id"]]
    else:  # version
        sql = ("SELECT * FROM movie_files WHERE movie_id = ? AND id <> ? AND missing = 0 "
               "AND COALESCE(kind,'local') <> 'online'")
        params = [row["movie_id"], row["id"]]
    if target_ids:
        sql += " AND id IN (%s)" % ",".join("?" * len(target_ids))
        params += [int(x) for x in target_ids]
    return query_all(conn, sql, tuple(params))


def resolve_group_checked(conn, kind: str, keep_file_id: int, delete_files: bool = False,
                          confirm_drop_original: bool = False,
                          target_ids: Optional[List[int]] = None) -> Dict[str, Any]:
    """带原版保护的版本清理。

    组内存在疑似原版、而用户选择保留的不是原版时，默认不执行，返回
    ``requires_confirm``，由前端明确告知「删除后只剩 LTX/去码版」。
    """
    row = query_one(conn,
                    "SELECT f.* FROM movie_files f WHERE f.id = ?",
                    (keep_file_id,))
    if not row:
        return {"ok": False, "reason": "not_found", "message": "文件不存在"}
    if kind == "version":
        others = _group_targets(conn, kind, row, target_ids)
        keep_meta = _version_meta(str(row["path"]))
        originals = [o for o in others
                     if _version_meta(str(o["path"])).get("is_original")]
        if originals and not keep_meta.get("is_original") and not confirm_drop_original:
            return {
                "ok": False,
                "requires_confirm": True,
                "reason": "drop_original",
                "keep_file_id": keep_file_id,
                "original_files": [{"id": o["id"], "path": o["path"]} for o in originals],
                "message": "组内存在疑似原版；继续会删除原版，只保留当前版本",
            }
    res = resolve_group(conn, kind, keep_file_id, delete_files, target_ids)
    if res.get("reason"):
        return {"ok": False, "reason": res["reason"], "message": res.get("message") or "",
                "removed": 0, "failed": []}
    return {"ok": True, "removed": res["removed"], "failed": res["failed"],
            "message": res.get("message") or ""}


def resolve_group(conn, kind: str, keep_file_id: int, delete_files: bool = False,
                  target_ids: Optional[List[int]] = None) -> Dict[str, Any]:
    """保留 keep_file_id 对应文件，移除同组其余文件（标记 missing，或删除磁盘文件）。

    ``kind='exact'`` 必须带有效内容指纹：``quick_hash=0`` 说明扫描时没算指纹，
    此时「同体积」根本不代表「同内容」，据此删文件会把正常在库影片删掉，直接拒绝。
    返回 ``{"removed", "failed", "reason", "message"}``；删除失败的文件保留原记录。
    """
    row = query_one(conn,
                    "SELECT f.* FROM movie_files f WHERE f.id = ?",
                    (keep_file_id,))
    if not row:
        return {"removed": 0, "failed": [], "reason": "not_found", "message": "文件不存在"}
    if kind == "exact":
        if not row["quick_hash"]:
            return {"removed": 0, "failed": [], "reason": "no_quick_hash",
                    "message": "该文件没有内容指纹，无法判定为完全重复；"
                               "请先用计算指纹的方式重新扫描后再清理"}
        if int(row["missing"] or 0):
            return {"removed": 0, "failed": [], "reason": "keep_missing",
                    "message": "要保留的文件记录已标记缺失，不能作为去重依据"}
    from . import roots as roots_mod
    from .config import load_config
    others = _group_targets(conn, kind, row, target_ids)
    cfg = load_config()
    down = _down_prefixes() if delete_files else []
    removed, failed = 0, []
    for o in others:
        path = str(o["path"] or "")
        if delete_files:
            if down and roots_mod.under_any(path, down):
                failed.append({"id": o["id"], "path": path,
                               "reason": "存储位置当前不可用，已保留记录"})
                continue
            reason = _delete_disk_file(path, cfg, conn=conn, file_row=o, note="dedupe")
            if reason:
                failed.append({"id": o["id"], "path": path, "reason": reason})
                continue
        # 记下首次缺失时间：否则 prune_missing 会当成「刚发现」一直跳过，
        # 去重清理掉的记录永远留库（宽限期到了也不会被自动清理）。
        conn.execute(
            "UPDATE movie_files SET missing = 1, "
            "missing_since = COALESCE(NULLIF(missing_since, ''), datetime('now','localtime')) "
            "WHERE id = ?", (o["id"],))
        removed += 1
    conn.commit()
    return {"removed": removed, "failed": failed, "reason": "",
            "message": ("有 %d 个文件删除失败，记录已保留" % len(failed)) if failed else ""}


def resolve_files(conn, file_ids: List[int], delete_files: bool = False) -> Dict[str, Any]:
    """按明确的目标文件 ID 清理：只动用户点名的那几条记录。

    劣质片筛查（广告样片 / 低码率 / 损坏缺失）点「清理」走这里，语义是「删掉
    这一条」，不做任何同体积 / 同番号推断，因此不可能牵连同组的正常文件。
    磁盘文件按 ``delete_to_recycle_bin`` 走回收站；删除失败时保留数据库记录并
    返回失败明细，不静默吞掉 OSError。
    """
    ids = sorted({int(x) for x in (file_ids or []) if int(x) > 0})
    if not ids:
        return {"ok": False, "removed": 0, "failed": [], "message": "没有指定要清理的文件"}
    from . import roots as roots_mod
    from . import store
    from .config import load_config
    cfg = load_config()
    down = _down_prefixes() if delete_files else []
    removed, failed = 0, []
    for fid in ids:
        row = query_one(conn, "SELECT * FROM movie_files WHERE id = ?", (fid,))
        if not row:
            continue
        path = str(row["path"] or "")
        if delete_files:
            if down and roots_mod.under_any(path, down):
                failed.append({"id": fid, "path": path,
                               "reason": "存储位置当前不可用，已保留记录"})
                continue
            reason = _delete_disk_file(path, cfg, conn=conn, file_row=row, note="quality")
            if reason:
                failed.append({"id": fid, "path": path, "reason": reason})
                continue
        conn.execute("DELETE FROM movie_files WHERE id = ?", (fid,))
        removed += 1
    if removed:
        store.delete_empty_movies(conn)  # 文件记录清空后连带清掉空影片
    conn.commit()
    return {"ok": not failed, "removed": removed, "failed": failed,
            "message": ("有 %d 个文件删除失败，记录已保留" % len(failed)) if failed else ""}


def scan(conn) -> Dict[str, Any]:
    """一次性返回精确重复组 + 版本组，供前端展示。"""
    exact = find_exact_duplicates(conn)
    version = find_version_groups(conn)
    exact_files = sum(len(g["files"]) - 1 for g in exact)
    # 分卷组（multi_part）是合法多文件，不计入版本冗余
    version_files = sum(len(g["files"]) - 1 for g in version if not g.get("multi_part"))
    return {
        "exact": exact,
        "version": version,
        "exact_groups": len(exact),
        "version_groups": len(version),
        "exact_redundant": exact_files,
        "version_redundant": version_files,
    }


# ------------------------------------------------------------------ 劣质片智能筛查
#
# 纯启发式，不解析视频流：基于文件名标记、分辨率档位、相对体积、同番号多版本比较。
# 资深收藏者常见痛点：片头广告/推销样片、压得过于模糊的低码率片、
# 同番号重复下载的劣质版本、损坏/不完整的坏档。

# 广告 / 推销 / 预览样片 文件名特征（匹配 basename，不分大小写）
_AD_KEYWORDS = (
    r"sample", r"trailer", r"preview", r"advert", r"广告", r"预告", r"宣传",
    r"片段", r"\bshort\b", r"teaser", r"demo", r"nip", r"\\bpr\b",
    r"promo", r"\\bcm\b", r"fans? ?meet", r"メイキング", r"making",
)
import re as _re
_AD_RE = _re.compile("|".join(f"(?:{p})" for p in _AD_KEYWORDS), _re.I)

# 分卷/分片识别：同一影片被切成多段保存，文件名形如
#   xxx_1 / xxx_2          （下划线 + 序号）
#   xxx-cd1 / xxx-CD2      （cd/part/disk/vol + 序号）
#   xxx.part3 / xxx.part03 （part + 序号）
#   xxx (1).mp4 / (2)      （括号序号）
#   xxx-a / xxx-b          （字母序号）
# 这类多文件是「合法分卷」，不应算作同番号重复版本，也不应被当成劣质/损坏误删。
# 仅当组内多个文件去掉末尾序号后缀后「基础名相同」且序号不同，才判定为分卷。

# 各种分段序号后缀（匹配末尾，区分大小写由调用处统一 lower）
_PART_PATTERNS = [
    r"[-_.\s]?\((\d+)\)",          # (1) / (01)
    r"[-_.\s]?\[(\d+)\]",          # [2]
    r"[-_.\s]?(?:cd|part|disk|vol|dvd)[-_.\s]?(\d+)",  # cd1 / part03 / disk 2
    r"[-_.\s]([a-z])\b",           # -a / _b（单字母分卷，需前置分隔符避免误吞番号末位）
    r"[-_.\s](\d+)$",              # 末尾纯数字序号：_1 / -2 / 空格3（必须锚定行尾）
]
_PART_RES = [_re.compile(p, _re.I) for p in _PART_PATTERNS]


def _split_part(stem_name: str):
    """把文件名主干拆成 (基础名, 序号)。无序号返回 (原名, None)。

    序号可以是数字或单字母（a/b/c…）。基础名会去掉末尾残留的分隔符
    （_ - . 空格），避免 'ABC-123_' 这类尾巴。

    重要防误判：番号本身形如 ABC-123（字母+数字），其末尾数字 123 也会被
    '[-_.\s](\d+)$' 命中。若拆分后基础名里已不含任何数字（如 ABC），说明命中的
    其实是番号末位而非分卷序号，此时回退为「无序号」，避免把番号末位当成分段。
    """
    s = (stem_name or "").strip()
    if not s:
        return ("", None)
    for rx in _PART_RES:
        m = rx.search(s)
        if m:
            num = m.group(1)
            base = s[: m.start()].rstrip("_-. ")
            if num.isdigit() and not any(ch.isdigit() for ch in base):
                # 拆分后基础名无数字 → 命中的是番号末位，不是分卷
                return (s, None)
            key = num.lower() if num.isalpha() else int(num)
            return (base, key)
    return (s, None)


def _mark_multi_part(files: List[dict]) -> bool:
    """就地给 files 标注 multi_part。返回整组是否全部为分卷。

    规则：按「去序号后的基础名」聚合，若某基础名下出现 ≥2 个不同序号，
    则这些文件属于同一影片的分卷集合（明显分段，不算重复版本）。

    额外保护：当组内所有文件基础名都相同、但只有一个（或零个）带序号时，
    视为「同一基础名的不同文件」而非分卷——避免把 'ABC-123.mp4' 与
    'ABC-123-CD1.mp4' 这种「整片 + 单分卷」误判为分卷而漏报真实重复。
    """
    bases: Dict[str, set] = {}
    has_part = False
    for f in files:
        stem = os.path.splitext(f.get("filename") or "")[0]
        base, num = _split_part(stem)
        f["_base"] = base
        if num is not None:
            has_part = True
            bases.setdefault(base, set()).add(num)
    mp_ids = set()
    for base, nums in bases.items():
        if len(nums) >= 2:  # 同一基础名、多个不同序号 → 分卷
            for f in files:
                if f.get("_base") == base:
                    mp_ids.add(f["id"])
    for f in files:
        f["multi_part"] = f["id"] in mp_ids
    return bool(mp_ids) and len(mp_ids) == len(files) and has_part

# 分辨率档位 → 权重（用于跨档位质量比较）
_RES_ORDER = {"": 0, "480p": 1, "720p": 2, "1080p": 3, "1440p": 4, "2160p": 5}

# 同番号多版本里，一个版本体积低于「组内最大体积」的比例阈值，低于则判为劣质
_VERSION_SIZE_RATIO = 0.6
# 同分辨率档位下，体积低于该档位中位数的比例阈值，判为低码率/压制过度
_LOW_BITRATE_RATIO = 0.55


def _movie_rows(conn):
    """取出用于质量评估的影片与文件信息。

    纯在线影片的虚拟记录（kind='online'）没有体积与真实路径，不参与版本冗余 /
    低码率 / 广告片判定；否则「本地 + 在线」的双源影片会被误判成多版本。
    """
    sql = (
        "SELECT m.id AS mid, m.code, m.title, m.resolution, m.size AS msize, "
        "m.subtitle, m.uncensored, m.file_count, "
        "f.id AS fid, f.path, f.filename, f.size AS fsize, f.missing, f.quick_hash "
        "FROM movies m JOIN movie_files f ON f.movie_id = m.id "
        "WHERE f.missing = 0 AND COALESCE(f.kind,'local') <> 'online'"
    )
    return query_all(conn, sql)


def find_ad_files(conn) -> List[Dict[str, Any]]:
    """文件名含广告/推销/预览特征的文件（样片、预告、宣传片段）。"""
    out = []
    for r in _movie_rows(conn):
        fn = r["filename"] or ""
        if _AD_RE.search(fn):
            out.append({
                "movie_id": r["mid"], "file_id": r["fid"], "code": r["code"],
                "title": r["title"], "path": r["path"], "size": r["fsize"] or 0,
                "resolution": r["resolution"] or "",
            })
    return out


def find_low_bitrate(conn) -> List[Dict[str, Any]]:
    """同分辨率档位内体积明显偏小的片（低码率 / 压制过度）。

    仅在分辨率已知（非空）时比较：分辨率未知无法公平评估码率，避免误报。
    """
    by_res: Dict[str, List[dict]] = {}
    for r in _movie_rows(conn):
        res = (r["resolution"] or "").strip()
        if not res or res not in _RES_ORDER or res == "":
            continue  # 跳过未知分辨率
        by_res.setdefault(res, []).append({
            "movie_id": r["mid"], "file_id": r["fid"], "code": r["code"],
            "title": r["title"], "path": r["path"], "size": r["fsize"] or 0,
            "resolution": res,
        })
    out = []
    for res, items in by_res.items():
        if len(items) < 5:
            continue  # 同档位样本太少，避免误判
        sizes = sorted(x["size"] for x in items if x["size"] > 0)
        if not sizes:
            continue
        median = sizes[len(sizes) // 2]
        for it in items:
            if it["size"] > 0 and it["size"] < median * _LOW_BITRATE_RATIO:
                out.append(it)
    return out


def find_version_losers(conn) -> List[Dict[str, Any]]:
    """同番号多版本里，体积明显低于同组最优版的劣质版本（可由 dedupe.pick_best 选出保留项）。"""
    out = []
    for g in find_version_groups(conn):
        files = g["files"]
        if len(files) < 2:
            continue
        if g.get("multi_part"):  # 分卷：单卷体积小是正常的，不判劣质
            continue
        best = pick_best(files)
        best_size = best.get("size") or 0
        if best_size <= 0:
            continue
        for f in files:
            if f["id"] == best["id"]:
                continue
            sz = f.get("size") or 0
            if sz > 0 and sz < best_size * _VERSION_SIZE_RATIO:
                out.append({
                    "movie_id": g["movie_id"], "file_id": f["id"],
                    "code": g["code"], "title": g["title"],
                    "path": f["path"], "size": sz,
                    "resolution": f.get("resolution") or "",
                    "keep_file_id": best["id"], "keep_size": best_size,
                })
    return out


def find_broken(conn) -> List[Dict[str, Any]]:
    """疑似损坏/不完整的片：分片标记为缺失，或同番号多版本里体积异常小（< 最优版 30%）。"""
    out = []
    # 1) 数据库标记为 missing 的文件（磁盘已消失但 movie 仍在）
    miss = query_all(conn,
                     "SELECT f.id AS fid, f.path, f.size, f.movie_id AS mid, "
                     "m.code, m.title FROM movie_files f "
                     "JOIN movies m ON m.id = f.movie_id WHERE f.missing = 1")
    for r in miss:
        out.append({
            "movie_id": r["mid"], "file_id": r["fid"], "code": r["code"],
            "title": r["title"], "path": r["path"], "size": r["size"] or 0,
            "resolution": "", "reason": "磁盘文件缺失",
        })
    # 2) 同番号多版本里体积极小的（损坏/不完整坏档）
    for g in find_version_groups(conn):
        files = g["files"]
        if len(files) < 2:
            continue
        if g.get("multi_part"):  # 分卷：单卷体积小是正常的，不判损坏
            continue
        best = pick_best(files)
        best_size = best.get("size") or 0
        if best_size <= 0:
            continue
        for f in files:
            if f["id"] == best["id"]:
                continue
            sz = f.get("size") or 0
            if 0 < sz < best_size * 0.3:
                out.append({
                    "movie_id": g["movie_id"], "file_id": f["id"],
                    "code": g["code"], "title": g["title"],
                    "path": f["path"], "size": sz,
                    "resolution": f.get("resolution") or "",
                    "reason": "体积远小于同番号最优版，疑似损坏/不完整",
                    "keep_file_id": best["id"], "keep_size": best_size,
                })
    return out


def scan_quality(conn) -> Dict[str, Any]:
    """返回四类劣质片筛查结果。"""
    ad = find_ad_files(conn)
    low = find_low_bitrate(conn)
    ver = find_version_losers(conn)
    broken = find_broken(conn)
    # 去重计数：同一 file_id 可能被多类命中（如既是广告片又是低码率）
    seen = set()
    flagged = 0
    for it in (*ad, *low, *ver, *broken):
        if it["file_id"] not in seen:
            seen.add(it["file_id"])
            flagged += 1
    return {
        "ad": ad, "low_bitrate": low, "version_loser": ver, "broken": broken,
        "counts": {
            "ad": len(ad), "low_bitrate": len(low),
            "version_loser": len(ver), "broken": len(broken),
            "total_flagged": flagged,
        },
    }

