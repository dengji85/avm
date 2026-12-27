# -*- coding: utf-8 -*-
"""统计月报：把某个月的入库 / 观看 / 偏好数据渲染成自包含 HTML 报告。

报告不依赖前端、不引用外部 CSS / JS / 图片（封面以 data URI 内嵌），
下载后可离线打开、直接打印或另存 PDF。只在请求时生成，不落盘缓存。
"""
from __future__ import annotations

import base64
import calendar
import datetime as _dt
import html
import io
from typing import Any, Dict, List

from . import images
from .db import query_all, query_one


def _bounds(month: str) -> tuple[str, _dt.date, _dt.date]:
    raw = str(month or "").strip()
    if raw:
        try:
            y_s, m_s = raw.split("-", 1)
            y, m = int(y_s), int(m_s)
            if not (2000 <= y <= 2100 and 1 <= m <= 12):
                raise ValueError
        except ValueError:
            raise ValueError("月份格式应为 YYYY-MM")
    else:
        today = _dt.date.today()
        y, m = today.year, today.month
    start = _dt.date(y, m, 1)
    end = _dt.date(y + (1 if m == 12 else 0), 1 if m == 12 else m + 1, 1)
    return "%04d-%02d" % (y, m), start, end


def _prev_months(end_date: _dt.date, n: int) -> List[tuple[str, _dt.date, _dt.date]]:
    out = []
    y, m = end_date.year, end_date.month
    for _ in range(n):
        m -= 1
        if m == 0:
            m = 12
            y -= 1
        s = _dt.date(y, m, 1)
        e = _dt.date(y + (1 if m == 12 else 0), 1 if m == 12 else m + 1, 1)
        out.append(("%04d-%02d" % (y, m), s, e))
    out.reverse()
    return out


def _q(conn, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    try:
        return [dict(r) for r in query_all(conn, sql, params)]
    except Exception:
        return []


def _fmt_dur(seconds: Any) -> str:
    try:
        sec = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        sec = 0
    if sec <= 0:
        return "0 分钟"
    h, rem = divmod(sec, 3600)
    m = rem // 60
    if h and m:
        return "%d 小时 %d 分钟" % (h, m)
    if h:
        return "%d 小时" % h
    return "%d 分钟" % m


def _fmt_size(n: Any) -> str:
    try:
        size = float(n or 0)
    except (TypeError, ValueError):
        size = 0.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return ("%.1f %s" % (size, unit)) if unit != "B" else ("%d B" % int(size))
        size /= 1024
    return "0 B"


def _cover_uri(cover: str) -> str:
    """把封面缩成小 JPEG 并以 data URI 内嵌；没有图返回空串。"""
    try:
        p = images.cover_path(cover) or images.poster_path(cover)
        if p is None:
            return ""
        from PIL import Image
        with Image.open(p) as im:
            im = im.convert("RGB")
            im.thumbnail((140, 200))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=72)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _e(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _bars(rows: List[Dict[str, Any]], label_key: str, val_key: str, fmt) -> str:
    if not rows:
        return '<p class="muted">这个月还没有数据</p>'
    top = max(float(r.get(val_key) or 0) for r in rows) or 1.0
    out = []
    for r in rows:
        val = float(r.get(val_key) or 0)
        pct = max(2.0, min(100.0, val / top * 100.0))
        out.append(
            '<div class="bar-row"><span class="bar-label">%s</span>'
            '<span class="bar-track"><i style="width:%.1f%%"></i></span>'
            '<span class="bar-val">%s</span></div>'
            % (_e(r.get(label_key) or "—"), pct, _e(fmt(val))))
    return "".join(out)


def _movie_card(m: Dict[str, Any], sub: str = "") -> str:
    uri = _cover_uri(str(m.get("cover") or ""))
    img = ('<img src="%s" alt="">' % uri) if uri else '<span class="ph">🎬</span>'
    code = _e(m.get("code") or "")
    title = _e(m.get("title") or "")
    extra = ('<span class="m-sub">%s</span>' % _e(sub)) if sub else ""
    return (
        '<div class="m-card"><div class="m-cover">%s</div>'
        '<div class="m-body"><b>%s</b><span class="m-title">%s</span>%s</div></div>'
        % (img, code, title, extra))


_CSS = """
*{box-sizing:border-box}
body{margin:0;padding:28px;background:#f4f5f7;color:#1f2329;
 font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1040px;margin:0 auto}
header{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;
 padding-bottom:16px;border-bottom:1px solid #d9dde3;margin-bottom:22px}
header h1{margin:0;font-size:26px;letter-spacing:.5px}
header .meta{color:#6b7280;font-size:12px;text-align:right}
section{background:#fff;border:1px solid #e1e5ea;border-radius:12px;padding:18px 20px;margin-bottom:16px}
h2{margin:0 0 12px;font-size:16px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.kpi{background:#fff;border:1px solid #e1e5ea;border-radius:12px;padding:14px 16px}
.kpi span{display:block;font-size:12px;color:#6b7280}
.kpi b{display:block;margin-top:4px;font-size:22px;letter-spacing:.3px}
.muted{color:#6b7280;font-size:12px}
.m-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}
.m-card{border:1px solid #e5e7eb;border-radius:10px;overflow:hidden;background:#fafbfc}
.m-cover{aspect-ratio:16/10;background:#eef0f3;display:grid;place-items:center}
.m-cover img{width:100%;height:100%;object-fit:cover;display:block}
.m-cover .ph{font-size:22px;opacity:.45}
.m-body{padding:8px 10px 10px;display:flex;flex-direction:column;gap:3px}
.m-body b{font-size:13px;color:#111827}
.m-title{font-size:12px;color:#4b5563;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.m-sub{font-size:11px;color:#2563eb}
.bar-row{display:flex;align-items:center;gap:10px;margin:6px 0}
.bar-label{width:150px;flex:none;font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar-track{flex:1;height:8px;background:#eef0f3;border-radius:4px;overflow:hidden}
.bar-track i{display:block;height:100%;background:#3b82f6;border-radius:4px}
.bar-val{width:94px;flex:none;text-align:right;font-size:12px;color:#4b5563;font-variant-numeric:tabular-nums}
.trend{width:100%;border-collapse:collapse;font-size:12px}
.trend th,.trend td{padding:6px 8px;border-bottom:1px solid #eef0f3;text-align:left}
.trend td.num,.trend th.num{text-align:right;font-variant-numeric:tabular-nums}
.two{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media(max-width:760px){.two{grid-template-columns:1fr}body{padding:14px}}
@media print{body{background:#fff;padding:0}section,.kpi{break-inside:avoid}}
"""


def build(conn, month: str = "") -> Dict[str, Any]:
    mon, start, end = _bounds(month)
    s, e = start.isoformat(), end.isoformat()
    y, m = start.year, start.month

    added_rows = _q(
        conn,
        "SELECT COUNT(*) AS n, COALESCE(AVG(CASE WHEN rating > 0 THEN rating END), 0) AS avg_rating "
        "FROM movies WHERE COALESCE(archived_at,'') = '' AND created_at >= ? AND created_at < ?",
        (s, e))
    added = int((added_rows[0] if added_rows else {}).get("n") or 0)
    avg_rating = float((added_rows[0] if added_rows else {}).get("avg_rating") or 0)

    ws_rows = _q(
        conn,
        "SELECT COALESCE(SUM(watched_sec), 0) AS sec, COUNT(*) AS sessions, "
        "COUNT(DISTINCT movie_id) AS movies, "
        "COUNT(DISTINCT CASE WHEN finished = 1 THEN movie_id END) AS finished "
        "FROM watch_sessions WHERE started_at >= ? AND started_at < ?", (s, e))
    ws = ws_rows[0] if ws_rows else {}
    watch_sec = float(ws.get("sec") or 0)
    watch_sessions = int(ws.get("sessions") or 0)
    watch_movies = int(ws.get("movies") or 0)
    watch_finished = int(ws.get("finished") or 0)

    mk_rows = _q(conn, "SELECT COUNT(*) AS n FROM movie_markers "
                       "WHERE created_at >= ? AND created_at < ?", (s, e))
    markers = int((mk_rows[0] if mk_rows else {}).get("n") or 0)

    lib_rows = _q(
        conn,
        "SELECT COUNT(*) AS movies, COALESCE(SUM(size), 0) AS size, "
        "COALESCE(SUM(watched), 0) AS watched, COALESCE(SUM(favorite), 0) AS fav "
        "FROM movies WHERE COALESCE(archived_at,'') = ''")
    lib = lib_rows[0] if lib_rows else {}

    new_movies = _q(
        conn,
        "SELECT id, code, title, cover, release_date, rating FROM movies "
        "WHERE COALESCE(archived_at,'') = '' AND created_at >= ? AND created_at < ? "
        "ORDER BY created_at DESC, id DESC LIMIT 12", (s, e))

    top_watched = _q(
        conn,
        "SELECT m.id, m.code, m.title, m.cover, SUM(ws.watched_sec) AS sec, "
        "COUNT(*) AS sessions FROM watch_sessions ws JOIN movies m ON m.id = ws.movie_id "
        "WHERE ws.started_at >= ? AND ws.started_at < ? "
        "GROUP BY ws.movie_id ORDER BY sec DESC, m.id LIMIT 10", (s, e))

    top_actress = _q(
        conn,
        "SELECT a.name, SUM(ws.watched_sec) AS sec, COUNT(DISTINCT ws.movie_id) AS n "
        "FROM watch_sessions ws JOIN movie_actress ma ON ma.movie_id = ws.movie_id "
        "JOIN actresses a ON a.id = ma.actress_id "
        "WHERE ws.started_at >= ? AND ws.started_at < ? "
        "GROUP BY a.id ORDER BY sec DESC, a.name LIMIT 10", (s, e))

    top_genre = _q(
        conn,
        "SELECT g.name, SUM(ws.watched_sec) AS sec, COUNT(DISTINCT ws.movie_id) AS n "
        "FROM watch_sessions ws JOIN movie_genre mg ON mg.movie_id = ws.movie_id "
        "JOIN genres g ON g.id = mg.genre_id "
        "WHERE ws.started_at >= ? AND ws.started_at < ? "
        "GROUP BY g.id ORDER BY sec DESC, g.name LIMIT 10", (s, e))

    top_studio = _q(
        conn,
        "SELECT st.name, COUNT(*) AS n FROM movies mv "
        "JOIN studios st ON st.id = COALESCE(mv.studio_id, mv.publisher_id) "
        "WHERE COALESCE(mv.archived_at,'') = '' AND mv.created_at >= ? AND mv.created_at < ? "
        "GROUP BY st.id ORDER BY n DESC, st.name LIMIT 8", (s, e))

    # 近 6 个月趋势（含本月）
    months = _prev_months(end, 6)
    trend_ids = [x[0] for x in months]
    placeholders = ",".join("?" * len(trend_ids))
    added_by = {str(r["ym"]): int(r.get("n") or 0) for r in _q(
        conn, "SELECT substr(created_at,1,7) AS ym, COUNT(*) AS n FROM movies "
              "WHERE COALESCE(archived_at,'') = '' AND substr(created_at,1,7) IN (%s) "
              "GROUP BY ym" % placeholders, tuple(trend_ids))}
    sec_by = {str(r["ym"]): float(r.get("sec") or 0) for r in _q(
        conn, "SELECT substr(started_at,1,7) AS ym, COALESCE(SUM(watched_sec),0) AS sec "
              "FROM watch_sessions WHERE substr(started_at,1,7) IN (%s) GROUP BY ym"
              % placeholders, tuple(trend_ids))}
    trend = [{"month": ym, "added": added_by.get(ym, 0), "sec": sec_by.get(ym, 0.0)}
             for ym in trend_ids]

    new_cards = "".join(
        _movie_card(m, "评分 %.1f" % float(m.get("rating") or 0)
                    if float(m.get("rating") or 0) > 0 else "")
        for m in new_movies) or '<p class="muted">这个月没有新增影片</p>'
    watch_cards = "".join(
        _movie_card(m, "%s · %d 次" % (_fmt_dur(m.get("sec")), int(m.get("sessions") or 0)))
        for m in top_watched) or '<p class="muted">这个月没有观看记录</p>'

    trend_rows = "".join(
        "<tr><td>%s</td><td class=\"num\">%d</td><td class=\"num\">%s</td><td class=\"num\">%d</td></tr>"
        % (_e(t["month"]), int(t["added"]), _e(_fmt_dur(t["sec"])),
           int(round(t["sec"] / 60.0)))
        for t in trend)

    generated = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    title = "片匣 AVM · %d 年 %d 月月报" % (y, m)
    body = """
<div class="wrap">
<header>
  <div><h1>%s</h1><div class="muted">本地片库月度小结 · 共 %s 部影片</div></div>
  <div class="meta">生成时间 %s<br>片匣 AVM 统计月报</div>
</header>
<div class="kpis">
  <div class="kpi"><span>本月新增</span><b>%d 部</b></div>
  <div class="kpi"><span>本月观看时长</span><b>%s</b></div>
  <div class="kpi"><span>看过影片</span><b>%d 部</b></div>
  <div class="kpi"><span>看完</span><b>%d 部</b></div>
  <div class="kpi"><span>本月新标记</span><b>%d 个</b></div>
  <div class="kpi"><span>本月新增平均评分</span><b>%s</b></div>
</div>

<section>
  <h2>本月新增影片</h2>
  <div class="m-grid">%s</div>
</section>

<section>
  <h2>本月观看排行</h2>
  <div class="m-grid">%s</div>
</section>

<div class="two">
  <section>
    <h2>本月常看女优</h2>
    %s
  </section>
  <section>
    <h2>本月常看类型</h2>
    %s
  </section>
</div>

<section>
  <h2>本月新增厂牌</h2>
  %s
</section>

<section>
  <h2>近 6 个月趋势</h2>
  <table class="trend">
    <thead><tr><th>月份</th><th class="num">新增影片</th><th class="num">观看时长</th><th class="num">观看分钟</th></tr></thead>
    <tbody>%s</tbody>
  </table>
</section>

<section>
  <h2>片库总览</h2>
  <div class="kpis">
    <div class="kpi"><span>影片总数</span><b>%d 部</b></div>
    <div class="kpi"><span>总容量</span><b>%s</b></div>
    <div class="kpi"><span>已看</span><b>%d 部</b></div>
    <div class="kpi"><span>收藏</span><b>%d 部</b></div>
  </div>
</section>
</div>
""" % (
        _e(title), _e(lib.get("movies") or 0), _e(generated),
        added, _e(_fmt_dur(watch_sec)), watch_movies, watch_finished, markers,
        (_e("%.1f" % avg_rating) if avg_rating > 0 else "—"),
        new_cards, watch_cards,
        _bars(top_actress, "name", "sec", _fmt_dur),
        _bars(top_genre, "name", "sec", _fmt_dur),
        _bars(top_studio, "name", "n", lambda v: "%d 部" % int(v)),
        trend_rows or '<tr><td colspan="4" class="muted">暂无数据</td></tr>',
        int(lib.get("movies") or 0), _e(_fmt_size(lib.get("size"))),
        int(lib.get("watched") or 0), int(lib.get("fav") or 0),
    )
    doc = (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>%s</title><style>%s</style></head><body>%s</body></html>"
        % (_e(title), _CSS, body))
    return {
        "ok": True, "month": mon, "title": title,
        "filename": "avm-monthly-%s.html" % mon, "html": doc,
        "summary": {
            "added": added, "avg_rating": round(avg_rating, 2),
            "watch_sec": round(watch_sec, 1), "watch_sessions": watch_sessions,
            "watch_movies": watch_movies, "watch_finished": watch_finished,
            "markers": markers,
            "library_movies": int(lib.get("movies") or 0),
        },
    }
