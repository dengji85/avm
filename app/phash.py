# -*- coding: utf-8 -*-
"""封面感知哈希（pHash）：找出封面相同或高度相似的影片。

用途：同一部片子换番号 / 泄漏版 / 合集条目导致多条影片记录时，标题、番号都
对不上，但封面图往往相同或只差裁切/水印。这里用 32×32 灰度图做二维 DCT，
取低频 8×8（去直流）与中位数比较得到 64 位指纹，按汉明距离归组给人工确认。

只做候选提示，不自动合并或删除任何记录；指纹按影片缓存到 ``movie_phash``，
封面路径变了才重算。图片处理失败不影响主流程，返回空指纹跳过。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from .config import COVER_DIR
from .db import query_all

DEFAULT_THRESHOLD = 10      # 64 位里允许不同的位数（越小越严格）
_SIZE = 32
_LOW = 8
_COS = [[math.cos((2 * x + 1) * u * math.pi / (2 * _SIZE)) for x in range(_SIZE)]
        for u in range(_LOW)]
_COS_T = [[_COS[u][y] for u in range(_LOW)] for y in range(_SIZE)]


def _resample_fallback():
    from PIL import Image
    try:
        return Image.Resampling.LANCZOS
    except AttributeError:  # 旧版 Pillow
        return Image.LANCZOS


def compute_phash(path: Any) -> str:
    """计算单张图片的 64 位 pHash（16 位十六进制字符串）；失败返回空串。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            g = im.convert("L").resize((_SIZE, _SIZE), _resample_fallback())
            px = list(g.getdata())
    except Exception:
        return ""
    if len(px) < _SIZE * _SIZE:
        return ""
    # 行方向先做低频 DCT：temp[u][y] = sum_x cos[u][x] * px[y][x]
    temp: List[List[float]] = []
    for u in range(_LOW):
        cu = _COS[u]
        row = []
        for y in range(_SIZE):
            base = y * _SIZE
            row.append(sum(cu[x] * px[base + x] for x in range(_SIZE)))
        temp.append(row)
    # 列方向再做低频 DCT：得到 8×8 系数，去掉 DC 后取中位数二值化
    vals: List[float] = []
    for v in range(_LOW):
        cv = _COS[v]
        for u in range(_LOW):
            tu = temp[u]
            vals.append(sum(cv[y] * tu[y] for y in range(_SIZE)))
    body = vals[1:]
    if not body:
        return ""
    med = sorted(body)[len(body) // 2]
    bits = 0
    for v in body:
        bits = (bits << 1) | (1 if v > med else 0)
    return "%016x" % bits


def hamming(a: str, b: str) -> int:
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count()
    except (TypeError, ValueError):
        return 64


def _cover_file(cover: str, movie_id: int) -> Optional[Any]:
    """优先原封面，其次竖版海报；都没有返回 None。"""
    from . import images
    p = images.cover_path(cover)
    if p is not None:
        return p
    p = images.poster_path(cover)
    if p is not None:
        return p
    return None


def ensure_hashes(conn, force: bool = False) -> Dict[str, int]:
    """为未缓存 / 封面已变更 / 强制刷新的影片计算 pHash，返回统计。"""
    rows = query_all(
        conn,
        "SELECT id, cover FROM movies WHERE COALESCE(archived_at,'') = ''")
    cached = {int(r["movie_id"]): r for r in query_all(
        conn, "SELECT movie_id, cover, phash FROM movie_phash")}
    out = {"total": len(rows), "computed": 0, "cached": 0, "missing": 0, "failed": 0}
    for r in rows:
        mid = int(r["id"])
        cover = str(r.get("cover") or "")
        old = cached.get(mid)
        if (not force and old and str(old.get("cover") or "") == cover
                and old.get("phash")):
            out["cached"] += 1
            continue
        if not cover:
            out["missing"] += 1
            conn.execute("DELETE FROM movie_phash WHERE movie_id = ?", (mid,))
            continue
        path = _cover_file(cover, mid)
        if path is None:
            out["missing"] += 1
            continue
        # 竖版海报换了但原封面没换时，指纹可能变；统一在 force 时重算
        digest = compute_phash(path)
        if not digest:
            out["failed"] += 1
            continue
        conn.execute(
            "INSERT INTO movie_phash(movie_id, cover, phash, updated_at) "
            "VALUES(?,?,?,datetime('now','localtime')) "
            "ON CONFLICT(movie_id) DO UPDATE SET cover=excluded.cover, "
            "phash=excluded.phash, updated_at=excluded.updated_at",
            (mid, cover, digest))
        out["computed"] += 1
    # 清理已删除影片 / 已归档影片的残留缓存
    conn.execute(
        "DELETE FROM movie_phash WHERE movie_id NOT IN "
        "(SELECT id FROM movies WHERE COALESCE(archived_at,'') = '')")
    return out


def find_similar(conn, threshold: int = DEFAULT_THRESHOLD) -> Dict[str, Any]:
    """按汉明距离对已有指纹归组（并查集），返回至少 2 部影片的相似组。"""
    try:
        thr = max(0, min(32, int(threshold)))
    except (TypeError, ValueError):
        thr = DEFAULT_THRESHOLD
    rows = query_all(
        conn,
        "SELECT m.id, m.code, m.title, m.cover, m.rating, m.size, m.release_date, "
        "p.phash FROM movies m JOIN movie_phash p ON p.movie_id = m.id "
        "WHERE COALESCE(m.archived_at,'') = '' AND COALESCE(p.phash,'') <> '' "
        "ORDER BY m.id")
    n = len(rows)
    by_id = {int(r["id"]): r for r in rows}
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        a, b = find(i), find(j)
        if a != b:
            parent[b] = a

    ints = []
    for r in rows:
        try:
            ints.append(int(str(r.get("phash") or "0"), 16))
        except ValueError:
            ints.append(0)
    for i in range(n):
        hi = ints[i]
        if not hi:
            continue
        for j in range(i + 1, n):
            hj = ints[j]
            if not hj:
                continue
            if (hi ^ hj).bit_count() <= thr:
                union(i, j)

    buckets: Dict[int, List[int]] = {}
    for i in range(n):
        buckets.setdefault(find(i), []).append(i)
    groups: List[Dict[str, Any]] = []
    for idxs in buckets.values():
        if len(idxs) < 2:
            continue
        items = []
        dists = []
        for i in idxs:
            r = by_id[int(rows[i]["id"])]
            items.append({
                "id": int(r["id"]), "code": r.get("code") or "",
                "title": r.get("title") or "", "cover": r.get("cover") or "",
                "rating": float(r.get("rating") or 0),
                "size": int(r.get("size") or 0),
                "release_date": r.get("release_date") or "",
            })
            for j in idxs:
                if j > i:
                    dists.append(hamming(rows[i].get("phash") or "",
                                         rows[j].get("phash") or ""))
        items.sort(key=lambda x: x["id"])
        groups.append({
            "key": "phash:" + ",".join(str(x["id"]) for x in items),
            "distance": max(dists) if dists else 0,
            "items": items,
        })
    groups.sort(key=lambda g: (g["distance"], -len(g["items"])))
    return {"groups": groups, "count": len(groups), "hashed": n, "threshold": thr}


def scan(conn, threshold: int = DEFAULT_THRESHOLD, force: bool = False) -> Dict[str, Any]:
    stats = ensure_hashes(conn, force=force)
    res = find_similar(conn, threshold=threshold)
    return {"ok": True, **stats, **res}
