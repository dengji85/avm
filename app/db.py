# -*- coding: utf-8 -*-
"""SQLite 连接与表结构。"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, Optional

from .config import DB_PATH, ensure_dirs

_INIT_LOCK = threading.Lock()
_INITIALIZED = False

SCHEMA = """
PRAGMA journal_mode=WAL;
-- WAL 下 NORMAL 已能保证库不损坏，只在掉电时可能丢最后几次提交；
-- 换来的是每次提交不再强制 fsync，批量写入（扫描 / 标签 / 刮削）快很多。
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS movies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    key             TEXT    NOT NULL UNIQUE,   -- 唯一归并键：番号或无番号时的路径指纹
    code            TEXT    DEFAULT '',        -- 展示用番号
    code_norm       TEXT    DEFAULT '',        -- 智能检索归一番号：半角/小写/去分隔符
    has_code        INTEGER DEFAULT 0,
    code_rule       TEXT    DEFAULT '',        -- 命中的识别规则名
    title           TEXT    DEFAULT '',
    original_title  TEXT    DEFAULT '',
    plot            TEXT    DEFAULT '',
    release_date    TEXT    DEFAULT '',
    year            INTEGER,
    runtime         INTEGER DEFAULT 0,         -- 分钟
    studio_id       INTEGER REFERENCES studios(id) ON DELETE SET NULL,
    publisher_id    INTEGER REFERENCES studios(id) ON DELETE SET NULL,
    series_id       INTEGER REFERENCES series(id)  ON DELETE SET NULL,
    director        TEXT    DEFAULT '',
    rating          REAL    DEFAULT 0,
    favorite        INTEGER DEFAULT 0,
    watched         INTEGER DEFAULT 0,
    play_count      INTEGER DEFAULT 0,
    last_played     TEXT    DEFAULT '',
    cover           TEXT    DEFAULT '',        -- data/covers 下的相对文件名
    fanart          TEXT    DEFAULT '',
    cover_source    TEXT    DEFAULT '',
    subtitle        INTEGER DEFAULT 0,         -- 中文字幕
    uncensored      INTEGER DEFAULT 0,
    leak            INTEGER DEFAULT 0,
    hd4k            INTEGER DEFAULT 0,
    vr              INTEGER DEFAULT 0,
    resolution      TEXT    DEFAULT '',        -- 解析出的分辨率标签 1080p/2160p/...
    size            INTEGER DEFAULT 0,         -- 所有分片总字节数
    file_count      INTEGER DEFAULT 0,
    folder          TEXT    DEFAULT '',
    scraped_at      TEXT    DEFAULT '',
    scrape_source   TEXT    DEFAULT '',
    field_locks     TEXT    DEFAULT '{}',       -- 字段锁 JSON：{"title":1,...}，锁定后刮削不覆盖
    note            TEXT    DEFAULT '',
    -- 片头 / 片尾跳过点（秒）：播放器里一键标记，播放时自动跳过
    skip_intro      REAL    DEFAULT 0,
    skip_outro      REAL    DEFAULT 0,
    created_at      TEXT    DEFAULT (datetime('now','localtime')),
    updated_at      TEXT    DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS movie_files (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    movie_id  INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    path      TEXT    NOT NULL UNIQUE,
    filename  TEXT    DEFAULT '',
    ext       TEXT    DEFAULT '',
    size      INTEGER DEFAULT 0,
    mtime     REAL    DEFAULT 0,
    part      INTEGER DEFAULT 1,
    missing   INTEGER DEFAULT 0,
    missing_since TEXT  DEFAULT '',         -- 首次标记为「磁盘上已消失」的时间，用于宽限期清理
    quick_hash INTEGER DEFAULT 0            -- 内容指纹：size 与首尾采样哈希的 64 位摘要，用于精确去重
);

CREATE TABLE IF NOT EXISTS actresses (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL UNIQUE,
    alias    TEXT DEFAULT '',
    avatar   TEXT DEFAULT '',
    birthday TEXT DEFAULT '',
    birthplace TEXT DEFAULT '',
    hobby    TEXT DEFAULT '',
    note     TEXT DEFAULT '',
    favorite INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS genres  (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS studios (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS series  (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    source TEXT DEFAULT '',
    kind TEXT DEFAULT '',
    color TEXT DEFAULT '',
    text_color TEXT DEFAULT '',
    style TEXT DEFAULT '',
    description TEXT DEFAULT '',
    group_name TEXT DEFAULT '',
    parent_id INTEGER DEFAULT NULL,
    sort INTEGER DEFAULT 0,
    hidden INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS movie_actress (
    movie_id   INTEGER NOT NULL REFERENCES movies(id)    ON DELETE CASCADE,
    actress_id INTEGER NOT NULL REFERENCES actresses(id) ON DELETE CASCADE,
    PRIMARY KEY (movie_id, actress_id)
);
CREATE TABLE IF NOT EXISTS movie_genre (
    movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    genre_id INTEGER NOT NULL REFERENCES genres(id) ON DELETE CASCADE,
    PRIMARY KEY (movie_id, genre_id)
);
CREATE TABLE IF NOT EXISTS movie_tag (
    movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags(id)   ON DELETE CASCADE,
    origin TEXT DEFAULT '',
    origins TEXT DEFAULT '',
    confidence INTEGER DEFAULT 0,
    evidence TEXT DEFAULT '',
    locked INTEGER DEFAULT 0,
    suppressed INTEGER DEFAULT 0,
    updated_at TEXT DEFAULT '',
    PRIMARY KEY (movie_id, tag_id)
);

CREATE TABLE IF NOT EXISTS scan_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT,
    ended_at   TEXT,
    added      INTEGER DEFAULT 0,
    updated    INTEGER DEFAULT 0,
    removed    INTEGER DEFAULT 0,
    scanned    INTEGER DEFAULT 0,
    message    TEXT DEFAULT ''
);

-- 刮削逐文件执行日志：记录每个文件/番号的刮削结果，便于查询与定位失败原因
CREATE TABLE IF NOT EXISTS scrape_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,                       -- 刮削任务标识（与 jobs 快照 key 对应）
    started_at TEXT DEFAULT (datetime('now','localtime')),
    file_path  TEXT DEFAULT '',
    code       TEXT DEFAULT '',                     -- 解析出的番号
    provider   TEXT DEFAULT '',                     -- 使用的刮削源
    status     TEXT DEFAULT 'ok',                   -- ok | miss | error
    reason     TEXT DEFAULT '',                     -- 失败/未命中原因（人类可读总结）
    elapsed_ms INTEGER DEFAULT 0,                   -- 单文件耗时（毫秒）
    movie_id   INTEGER,                             -- 命中后写入的影片 id（可选）
    detail     TEXT DEFAULT ''                      -- 逐源明细 JSON：[{provider,status,reason,elapsed_ms}]
);

CREATE INDEX IF NOT EXISTS idx_sl_task    ON scrape_logs(task_id);
CREATE INDEX IF NOT EXISTS idx_sl_status  ON scrape_logs(status);
CREATE INDEX IF NOT EXISTS idx_sl_code    ON scrape_logs(code);
CREATE INDEX IF NOT EXISTS idx_sl_started ON scrape_logs(started_at);

-- 刮削「跳过名单」：沉淀已知稳定失败的影片，下次刮削自动跳过，避免反复重试浪费时间。
-- 与 scrape_logs 的区别：logs 是历史流水，skip 是当前生效的「黑名单」。
-- auto=1 表示由系统根据日志自动加入；auto=0 表示用户手动锁定（更不应被自动移除）。
CREATE TABLE IF NOT EXISTS scrape_skip (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    movie_id   INTEGER NOT NULL UNIQUE,
    code       TEXT DEFAULT '',
    reason     TEXT DEFAULT '',
    kind       TEXT DEFAULT 'miss',        -- miss | error：失败性质
    count      INTEGER DEFAULT 1,          -- 连续失败次数
    auto       INTEGER DEFAULT 1,          -- 1=系统自动加入 0=用户手动
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_ss_movie   ON scrape_skip(movie_id);
CREATE INDEX IF NOT EXISTS idx_ss_code    ON scrape_skip(code);

CREATE INDEX IF NOT EXISTS idx_movies_code    ON movies(code);
CREATE INDEX IF NOT EXISTS idx_movies_year    ON movies(year);
CREATE INDEX IF NOT EXISTS idx_movies_studio  ON movies(studio_id);
CREATE INDEX IF NOT EXISTS idx_movies_series  ON movies(series_id);
CREATE INDEX IF NOT EXISTS idx_movies_created ON movies(created_at);
CREATE INDEX IF NOT EXISTS idx_files_movie    ON movie_files(movie_id);
CREATE INDEX IF NOT EXISTS idx_files_size     ON movie_files(size);
CREATE INDEX IF NOT EXISTS idx_ma_actress     ON movie_actress(actress_id);
CREATE INDEX IF NOT EXISTS idx_mg_genre       ON movie_genre(genre_id);

-- 精彩时刻：一部片可有多段区间，播放器画在进度条上、点一下跳到起点。
-- 与 movies.skip_intro / skip_outro 并存：那两个是「整片级」的单点跳过，这里是可以
-- 任意多的收藏片段（kind=marker 普通标记 / favorite 收藏）。
CREATE TABLE IF NOT EXISTS movie_markers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    movie_id   INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    start_sec  REAL    NOT NULL DEFAULT 0,
    end_sec    REAL    NOT NULL DEFAULT 0,
    label      TEXT    DEFAULT '',
    kind       TEXT    DEFAULT 'marker',
    color      TEXT    DEFAULT '',
    sort       INTEGER DEFAULT 0,
    is_primary INTEGER DEFAULT 0,           -- 唯一主标记：进度条加亮、详情页置顶 ★
    thumb      TEXT    DEFAULT '',          -- 缩略图相对名 marker/<movie_id>/<id>.jpg
    preview    TEXT    DEFAULT '',          -- 预览短片相对名 marker/<movie_id>/<id>.mp4
    created_at TEXT    DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_markers_movie ON movie_markers(movie_id, start_sec);

CREATE TABLE IF NOT EXISTS watch_progress (
    movie_id   INTEGER PRIMARY KEY REFERENCES movies(id) ON DELETE CASCADE,
    position   REAL DEFAULT 0,
    duration   REAL DEFAULT 0,
    finished   INTEGER DEFAULT 0,
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS collections (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    cover_movie_id INTEGER,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS collection_items (
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    movie_id   INTEGER NOT NULL REFERENCES movies(id)    ON DELETE CASCADE,
    position   INTEGER DEFAULT 0,
    PRIMARY KEY (collection_id, movie_id)
);

CREATE INDEX IF NOT EXISTS idx_wp_updated ON watch_progress(updated_at);
CREATE INDEX IF NOT EXISTS idx_ci_coll    ON collection_items(collection_id);

CREATE TABLE IF NOT EXISTS collection_playhead (
    collection_id INTEGER PRIMARY KEY REFERENCES collections(id) ON DELETE CASCADE,
    movie_id      INTEGER NOT NULL REFERENCES movies(id)        ON DELETE CASCADE,
    updated_at    TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS watch_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    movie_id   INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    started_at TEXT DEFAULT (datetime('now','localtime')),
    ended_at   TEXT,
    start_pos  REAL DEFAULT 0,
    end_pos    REAL DEFAULT 0,
    watched_sec REAL DEFAULT 0,
    finished   INTEGER DEFAULT 0,
    method     TEXT DEFAULT 'external',
    segments   TEXT
);

CREATE INDEX IF NOT EXISTS idx_ws_movie ON watch_sessions(movie_id);

-- 详情页「AI 剧情问答」历史：保留每次提问与依据，便于回看
CREATE TABLE IF NOT EXISTS ai_qa (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    movie_id   INTEGER NOT NULL,
    question   TEXT DEFAULT '',
    answer     TEXT DEFAULT '',
    refs       TEXT DEFAULT '',
    source     TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_aiqa_movie ON ai_qa(movie_id, id);

-- 影片被清理前的历史快照：与 movies 解耦，删片后仍能统计「看过多少」。
-- 清理动作的顺序必须是「先写快照 → 再删影片」，否则观看历史不可重建。
CREATE TABLE IF NOT EXISTS history_archive (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    code           TEXT DEFAULT '',
    title          TEXT DEFAULT '',
    cover          TEXT DEFAULT '',
    runtime        INTEGER DEFAULT 0,
    play_count     INTEGER DEFAULT 0,
    watched_sec    REAL DEFAULT 0,
    finished       INTEGER DEFAULT 0,
    progress       REAL DEFAULT 0,
    rating         REAL DEFAULT 0,
    favorite       INTEGER DEFAULT 0,
    genres_json    TEXT DEFAULT '',
    actresses_json TEXT DEFAULT '',
    files_json     TEXT DEFAULT '',   -- 原文件路径与大小，日后找回有据可查
    reason         TEXT DEFAULT '',   -- file_deleted / user_purge
    archived_at    TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_ha_code ON history_archive(code);

-- 存储根状态：外接盘 / NAS 掉线时的保护依据。
-- 只有状态 ok 的根才允许把文件判为「缺失」并进入清理，其余根的记录原样保留。
CREATE TABLE IF NOT EXISTS storage_roots (
    path       TEXT PRIMARY KEY,
    state      TEXT DEFAULT 'ok',      -- ok / offline / suspicious
    reason     TEXT DEFAULT '',
    entries    INTEGER DEFAULT 0,
    checked_at TEXT DEFAULT '',
    last_ok_at TEXT DEFAULT ''         -- 最近一次可用的时间，UI 用来提示「上次可用」
);
"""


def init_db() -> None:
    global _INITIALIZED
    with _INIT_LOCK:
        if _INITIALIZED:
            return
        ensure_dirs()
        conn = sqlite3.connect(DB_PATH, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")  # 写前日志，提升并发读写吞吐
            conn.executescript(SCHEMA)
            conn.commit()
            # 兼容旧库的增量迁移（新字段）
            _migrate(conn)
        finally:
            conn.close()
        _INITIALIZED = True


def _migrate(conn: sqlite3.Connection) -> None:
    """为新版本新增的列做 ALTER 迁移，保证老库可平滑升级。"""
    movie_cols = {r[1] for r in conn.execute("PRAGMA table_info(movies)").fetchall()}
    # 评分口径统一为 0–5（界面是 5 星制）：历史刮削数据是 0–10，折半一次即可；
    # 幂等——折半后不会再有 >5 的值，重复执行无影响。
    try:
        conn.execute("UPDATE movies SET rating = ROUND(rating / 2.0, 1) WHERE rating > 5")
    except Exception:
        pass
    if "code_norm" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN code_norm TEXT DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_movies_codenorm ON movies(code_norm)")
        # 存量番号归一化：用 Python 的 _smart_code（半角/小写/去分隔符/全角转半角）全部重算，
        # 避免依赖 SQLite 的 LOWER，保证 code_norm 一律小写，大小写搜索都能命中。
        from store import _smart_code
        for code, mid in conn.execute("SELECT code, id FROM movies WHERE code <> ''"):
            conn.execute("UPDATE movies SET code_norm = ? WHERE id = ?", (_smart_code(code), mid))
    if "resolution" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN resolution TEXT DEFAULT ''")
    if "watchlist" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN watchlist INTEGER DEFAULT 0")
    if "fanart_source" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN fanart_source TEXT DEFAULT ''")
    # 内嵌字幕（真实存在于文件里的字幕轨，区别于元数据标注的 subtitle）
    if "embed_sub" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN embed_sub INTEGER DEFAULT 0")
    if "embed_sub_zh" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN embed_sub_zh INTEGER DEFAULT 0")
    if "embed_sub_zh_kind" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN embed_sub_zh_kind TEXT DEFAULT ''")
    if "embed_sub_langs" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN embed_sub_langs TEXT DEFAULT ''")
    # 字段锁：用户认为某字段已经是对的，后续刮削（含强制刮削）一律不覆盖。
    # 存 JSON 而不是逐字段布尔列，新增可锁字段时无需再迁移。
    if "field_locks" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN field_locks TEXT DEFAULT '{}'")
    # 简介来源：'' = 抓取/人工，ai-subtitle = 基于字幕生成，ai-meta = 基于元数据生成
    if "plot_source" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN plot_source TEXT DEFAULT ''")
    if "ai_plot_at" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN ai_plot_at TEXT DEFAULT ''")
    # AI 建议标签（JSON 数组）：只存影片上的待定建议，不进标签库——「转正」时才写正式标签关联
    if "tags_ai" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN tags_ai TEXT DEFAULT ''")
    # 片头/片尾跳过点（秒）：详情页播放器里一键标记，播放时自动跳过
    # 归档：保留影片记录与观看历史，但从浏览/检索/待办里隐藏（可随时恢复）。
    # 与「删除」的区别是 data 还在，只是不再出现在正常视图里。
    if "archived_at" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN archived_at TEXT DEFAULT ''")
    if "archive_reason" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN archive_reason TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_movies_archived ON movies(archived_at)")
    if "skip_intro" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN skip_intro REAL DEFAULT 0")
    if "skip_outro" not in movie_cols:
        conn.execute("ALTER TABLE movies ADD COLUMN skip_outro REAL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_movies_embedzh ON movies(embed_sub_zh)")
    # 标签来源：'' = 人工 / 未知，'ai' = AI 建议转正时创建，'scraper' = 刮削创建
    tag_cols = {r[1] for r in conn.execute("PRAGMA table_info(tags)").fetchall()}
    if "source" not in tag_cols:
        conn.execute("ALTER TABLE tags ADD COLUMN source TEXT DEFAULT ''")
    # 标签分类与外观：kind = meta（刮削元数据）/ topic（旧版标题话题）/ custom（人工）
    # / derived（文件名推导）/ ai，空值表示历史未分类。颜色 / 样式由用户自定义，
    # 空值走前端按 kind 的默认外观。
    for _col, _ddl in (
        ("kind", "TEXT DEFAULT ''"),
        ("color", "TEXT DEFAULT ''"),
        ("text_color", "TEXT DEFAULT ''"),
        ("style", "TEXT DEFAULT ''"),
        ("description", "TEXT DEFAULT ''"),
        ("group_name", "TEXT DEFAULT ''"),
        ("parent_id", "INTEGER DEFAULT NULL"),
        ("sort", "INTEGER DEFAULT 0"),
        ("hidden", "INTEGER DEFAULT 0"),
    ):
        if _col not in tag_cols:
            conn.execute(f"ALTER TABLE tags ADD COLUMN {_col} {_ddl}")
    # 历史来源尽量归位；source='' 的历史标签无法可靠区分人工/刮削，保留未分类。
    conn.execute("UPDATE tags SET kind = 'ai' WHERE (kind IS NULL OR kind = '') AND source = 'ai'")
    conn.execute("UPDATE tags SET kind = 'meta' WHERE (kind IS NULL OR kind = '') AND source = 'scraper'")
    # 影片-标签关联的溯源：origin 记录最初/最强来源，confidence 用于文件名推导，
    # evidence 保存匹配证据，locked 表示用户确认过，suppressed 表示用户主动隐藏（自动流程不得再添加）。
    mt_cols = {r[1] for r in conn.execute("PRAGMA table_info(movie_tag)").fetchall()}
    for _col, _ddl in (
        ("origin", "TEXT DEFAULT ''"),
        ("origins", "TEXT DEFAULT ''"),
        ("confidence", "INTEGER DEFAULT 0"),
        ("evidence", "TEXT DEFAULT ''"),
        ("locked", "INTEGER DEFAULT 0"),
        ("suppressed", "INTEGER DEFAULT 0"),
        ("updated_at", "TEXT DEFAULT ''"),
    ):
        if _col not in mt_cols:
            conn.execute(f"ALTER TABLE movie_tag ADD COLUMN {_col} {_ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_movie_tag_tag ON movie_tag(tag_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tags_kind ON tags(kind)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tags_group ON tags(group_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tags_parent ON tags(parent_id)")
    # 标签合并快照：合并前记录涉及的标签行与影片关联，供「撤销」原样恢复。
    # 只保留最近若干次；快照是 JSON，不影响正常查询。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS tag_merge_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "created_at TEXT DEFAULT (datetime('now','localtime')), "
        "summary TEXT DEFAULT '{}', snapshot TEXT DEFAULT '{}')")
    # AI 标签转正记录：每次批量/单条转正记一行，供「撤销」只移除 AI 来源而不伤人工标签。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ai_tag_promotions ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "op_id TEXT NOT NULL, "
        "movie_id INTEGER NOT NULL, "
        "tag_id INTEGER NOT NULL, "
        "tag_name TEXT DEFAULT '', "
        "created_tag INTEGER DEFAULT 0, "
        "previous_tags_ai TEXT DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_tag_op ON ai_tag_promotions(op_id, id)")
    # 一次性迁移：旧版 avwiki 把标题话题 / 化名写进 tags（source 为空），
    # 它们不是官方元数据，归到 topic（标题话题），避免和 JavBus 类型或手动标签混淆。
    # 只处理「全部关联都是无置信度的 scraper 来源」的历史标签：这是旧版初始化留下的
    # 精确特征，不会误伤用户手动改成 meta 的标签。必须放在 movie_tag 列补齐之后执行。
    # 用 user_version 做幂等标记。
    if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
        conn.execute(
            "UPDATE tags SET kind = 'topic' "
            "WHERE kind = 'meta' AND COALESCE(source, '') = '' "
            "  AND EXISTS(SELECT 1 FROM movie_tag mt WHERE mt.tag_id = tags.id) "
            "  AND NOT EXISTS(SELECT 1 FROM movie_tag mt WHERE mt.tag_id = tags.id "
            "                 AND (COALESCE(mt.origin, '') <> 'scraper' "
            "                      OR COALESCE(mt.confidence, 0) <> 0 "
            "                      OR COALESCE(mt.evidence, '') <> ''))")
        conn.execute("PRAGMA user_version = 1")
    file_cols = {r[1] for r in conn.execute("PRAGMA table_info(movie_files)").fetchall()}
    if "quick_hash" not in file_cols:
        conn.execute("ALTER TABLE movie_files ADD COLUMN quick_hash INTEGER DEFAULT 0")
    if "missing_since" not in file_cols:
        conn.execute("ALTER TABLE movie_files ADD COLUMN missing_since TEXT DEFAULT ''")
    if "strm_url" not in file_cols:
        # .strm（网络串流）文件里那一行目标地址；普通文件为空
        conn.execute("ALTER TABLE movie_files ADD COLUMN strm_url TEXT DEFAULT ''")
    if "sub_tracks" not in file_cols:
        # 内嵌字幕轨探测结果（JSON：轨列表 + 语言 + 是否中文）
        conn.execute("ALTER TABLE movie_files ADD COLUMN sub_tracks TEXT DEFAULT ''")
    if "sub_probe_at" not in file_cols:
        # 上次探测时间；为空表示尚未探测（扫描时会补测）
        conn.execute("ALTER TABLE movie_files ADD COLUMN sub_probe_at TEXT DEFAULT ''")
    # 依赖新列的索引统一在迁移阶段补齐（此时列已存在），避免旧库 executescript 时报错
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_hash ON movie_files(quick_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_movies_res ON movies(resolution)")
    # 新增的发现/片单相关表（已完成库也能平滑升级）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS watch_progress ("
        "movie_id INTEGER PRIMARY KEY REFERENCES movies(id) ON DELETE CASCADE, "
        "position REAL DEFAULT 0, duration REAL DEFAULT 0, finished INTEGER DEFAULT 0, "
        "updated_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS collections ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
        "cover_movie_id INTEGER, created_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS collection_items ("
        "collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE, "
        "movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE, "
        "position INTEGER DEFAULT 0, PRIMARY KEY (collection_id, movie_id))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wp_updated ON watch_progress(updated_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ci_coll    ON collection_items(collection_id)")
    # AI 任务队列（批量剧情分析 / 字幕翻译）：可取消、带预算，见 app/ai_jobs.py
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ai_jobs ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "movie_id INTEGER NOT NULL, kind TEXT DEFAULT '', payload TEXT DEFAULT '', "
        "status TEXT DEFAULT 'queued', error TEXT DEFAULT '', "
        "result_path TEXT DEFAULT '', chars INTEGER DEFAULT 0, model TEXT DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')), "
        "updated_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_aijobs_status ON ai_jobs(status, id)")
    # AI 批量任务批次：一次提交 = 一个批次，逐片任务挂在它下面（见 app/ai_jobs.py）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ai_batches ("
        "id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT '', params TEXT DEFAULT '{}', "
        "total INTEGER DEFAULT 0, done INTEGER DEFAULT 0, "
        "failed INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, chars INTEGER DEFAULT 0, "
        "status TEXT DEFAULT 'queued', message TEXT DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')), "
        "started_at TEXT DEFAULT '', ended_at TEXT DEFAULT '')")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_aibatch_created ON ai_batches(created_at)")
    # 翻译术语表：女优名 / 系列名 / 番号固定译法，避免每部片译法漂移
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ai_glossary ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "term TEXT NOT NULL, translation TEXT NOT NULL, kind TEXT DEFAULT 'term', "
        "lang TEXT DEFAULT '')")
    # AI 助手的待确认变更 / 审计：设置、标签规则、订阅规则等草稿先落这里，
    # 用户在界面上点「应用」才执行；撤销与过期都靠这张表追溯。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ai_actions ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "created_at TEXT DEFAULT (datetime('now','localtime')), "
        "expires_at TEXT DEFAULT '', "
        "kind TEXT NOT NULL DEFAULT '', title TEXT DEFAULT '', reason TEXT DEFAULT '', "
        "patch_json TEXT DEFAULT '{}', before_json TEXT DEFAULT '{}', "
        "diff_json TEXT DEFAULT '[]', meta_json TEXT DEFAULT '{}', "
        "result_json TEXT DEFAULT '{}', warnings_json TEXT DEFAULT '[]', risk TEXT DEFAULT 'low', "
        "requires_restart INTEGER DEFAULT 0, status TEXT DEFAULT 'pending', "
        "nonce TEXT DEFAULT '', session_id TEXT DEFAULT '', "
        "applied_at TEXT DEFAULT '', reverted_at TEXT DEFAULT '', error TEXT DEFAULT '')")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_aiactions_status ON ai_actions(status, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_aiactions_created ON ai_actions(created_at)")
    # 观看历史 / 分段记录（A+B 档）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS watch_sessions ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE, "
        "started_at TEXT DEFAULT (datetime('now','localtime')), ended_at TEXT, "
        "start_pos REAL DEFAULT 0, end_pos REAL DEFAULT 0, watched_sec REAL DEFAULT 0, "
        "finished INTEGER DEFAULT 0, method TEXT DEFAULT 'external', segments TEXT)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ws_movie ON watch_sessions(movie_id)")
    # 关注女优 / 智能清单 / 预览图墙
    actress_cols = {r[1] for r in conn.execute("PRAGMA table_info(actresses)").fetchall()}
    if "followed" not in actress_cols:
        conn.execute("ALTER TABLE actresses ADD COLUMN followed INTEGER DEFAULT 0")
    if "height" not in actress_cols:
        conn.execute("ALTER TABLE actresses ADD COLUMN height TEXT DEFAULT ''")
    if "bust" not in actress_cols:
        conn.execute("ALTER TABLE actresses ADD COLUMN bust TEXT DEFAULT ''")
    if "waist" not in actress_cols:
        conn.execute("ALTER TABLE actresses ADD COLUMN waist TEXT DEFAULT ''")
    if "hip" not in actress_cols:
        conn.execute("ALTER TABLE actresses ADD COLUMN hip TEXT DEFAULT ''")
    if "cup" not in actress_cols:
        conn.execute("ALTER TABLE actresses ADD COLUMN cup TEXT DEFAULT ''")
    if "birthplace" not in actress_cols:
        conn.execute("ALTER TABLE actresses ADD COLUMN birthplace TEXT DEFAULT ''")
    if "hobby" not in actress_cols:
        conn.execute("ALTER TABLE actresses ADD COLUMN hobby TEXT DEFAULT ''")
    if "profile" not in actress_cols:
        conn.execute("ALTER TABLE actresses ADD COLUMN profile TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_act_follow ON actresses(followed)")
    coll_cols = {r[1] for r in conn.execute("PRAGMA table_info(collections)").fetchall()}
    if "kind" not in coll_cols:
        conn.execute("ALTER TABLE collections ADD COLUMN kind TEXT DEFAULT 'manual'")
    if "rule" not in coll_cols:
        conn.execute("ALTER TABLE collections ADD COLUMN rule TEXT DEFAULT ''")
    if "system_key" not in coll_cols:
        conn.execute("ALTER TABLE collections ADD COLUMN system_key TEXT DEFAULT ''")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS movie_previews ("
        "movie_id INTEGER PRIMARY KEY REFERENCES movies(id) ON DELETE CASCADE, "
        "paths TEXT DEFAULT '', quality TEXT DEFAULT 'smart', "
        "created_at TEXT DEFAULT (datetime('now','localtime')))")
    # 老库平滑升级：movie_previews 补 quality 列（记录生成时的密度档位，用于按需懒刷新）
    pv_cols = {r[1] for r in conn.execute("PRAGMA table_info(movie_previews)").fetchall()}
    if "quality" not in pv_cols:
        conn.execute("ALTER TABLE movie_previews ADD COLUMN quality TEXT DEFAULT 'smart'")
    # 字幕文件登记：扫描发现或字幕包匹配对齐后写入，供前端展示与播放器自动加载
    conn.execute(
        "CREATE TABLE IF NOT EXISTS movie_subtitles ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE, "
        "file_path TEXT NOT NULL, filename TEXT NOT NULL, "
        "lang TEXT DEFAULT '', source TEXT DEFAULT 'matched', "
        "created_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_movie ON movie_subtitles(movie_id)")
    # 在线字幕匹配：老库补来源 / 质检分 / 原始地址 / 字幕时长（幂等，可重复执行）
    sub_cols = {r[1] for r in conn.execute("PRAGMA table_info(movie_subtitles)").fetchall()}
    for col, ddl in (("provider", "TEXT DEFAULT ''"),
                     ("score", "INTEGER DEFAULT 0"),
                     ("origin_url", "TEXT DEFAULT ''"),
                     ("sub_duration_ms", "INTEGER DEFAULT 0")):
        if col not in sub_cols:
            conn.execute("ALTER TABLE movie_subtitles ADD COLUMN %s %s" % (col, ddl))
    # 字幕校准：与字幕文件本身正交的元数据（可手动保存，也可来自自动建议）。
    # 独立表而非往 movie_subtitles 塞列：便于按 part 复用、保留校准方法与置信度。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subtitle_sync ("
        "sub_id INTEGER PRIMARY KEY REFERENCES movie_subtitles(id) ON DELETE CASCADE, "
        "part INTEGER DEFAULT 0, "
        "offset_ms INTEGER DEFAULT 0, scale REAL DEFAULT 1.0, "
        "anchor_sec REAL DEFAULT 0, pos_y INTEGER DEFAULT 0, "
        "method TEXT DEFAULT '', confidence REAL DEFAULT 0, "
        "updated_at TEXT DEFAULT (datetime('now','localtime')))")
    # 刮削日志逐源明细：老库补 detail 列
    log_cols = {r[1] for r in conn.execute("PRAGMA table_info(scrape_logs)").fetchall()}
    if "detail" not in log_cols:
        conn.execute("ALTER TABLE scrape_logs ADD COLUMN detail TEXT DEFAULT ''")
    # AI 批量任务改造成「批次」模型：老库补列 + 补建批次表
    job_cols = {r[1] for r in conn.execute("PRAGMA table_info(ai_jobs)").fetchall()}
    for col, ddl in (("batch_id", "TEXT DEFAULT ''"),
                     ("started_at", "TEXT DEFAULT ''"),
                     ("ended_at", "TEXT DEFAULT ''"),
                     ("duration_ms", "INTEGER DEFAULT 0")):
        if col not in job_cols:
            conn.execute("ALTER TABLE ai_jobs ADD COLUMN %s %s" % (col, ddl))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_aijobs_batch ON ai_jobs(batch_id, status)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ai_batches ("
        "id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT '', params TEXT DEFAULT '{}', "
        "total INTEGER DEFAULT 0, done INTEGER DEFAULT 0, "
        "failed INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, chars INTEGER DEFAULT 0, "
        "status TEXT DEFAULT 'queued', message TEXT DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')), "
        "started_at TEXT DEFAULT '', ended_at TEXT DEFAULT '')")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_aibatch_created ON ai_batches(created_at)")
    # 术语表按目标语言隔离：lang='' / 'any' 为通用，其他值为指定语言（如 zh-Hant）
    gl_cols = {r[1] for r in conn.execute("PRAGMA table_info(ai_glossary)").fetchall()}
    if "lang" not in gl_cols:
        conn.execute("ALTER TABLE ai_glossary ADD COLUMN lang TEXT DEFAULT ''")
    # 广告片内容检测结果（每片一行，重跑覆盖）：分数 / 等级 / 各段文字条比例 / 证据拼版
    #   level: clean / suspect / likely；ignored=1 表示人工判定「不是广告，别再报」
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ad_checks ("
        "movie_id INTEGER PRIMARY KEY REFERENCES movies(id) ON DELETE CASCADE, "
        "file_id INTEGER DEFAULT 0, path TEXT DEFAULT '', "
        "score REAL DEFAULT 0, level TEXT DEFAULT '', "
        "duration REAL DEFAULT 0, runtime_sec REAL DEFAULT 0, "
        "head_hi REAL DEFAULT 0, body_hi REAL DEFAULT 0, tail_hi REAL DEFAULT 0, "
        "signals TEXT DEFAULT '{}', sheet TEXT DEFAULT '', "
        "ignored INTEGER DEFAULT 0, "
        "checked_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_adcheck_level ON ad_checks(level, score)")
    # 浏览器接入 / 在线资源：作品 ← 多来源 + 外部 ID + 别名（全部幂等，可重复执行）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS movie_sources ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE, "
        "kind TEXT NOT NULL DEFAULT 'page', "
        "site TEXT NOT NULL DEFAULT '', site_id TEXT NOT NULL DEFAULT '', "
        "page_url TEXT NOT NULL DEFAULT '', url_canonical TEXT NOT NULL DEFAULT '', "
        "play_url TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', "
        "is_primary INTEGER DEFAULT 0, priority INTEGER DEFAULT 0, "
        "available INTEGER DEFAULT 1, status TEXT NOT NULL DEFAULT 'valid', "
        "confidence REAL DEFAULT 0, evidence TEXT NOT NULL DEFAULT '', "
        "fetched_at TEXT NOT NULL DEFAULT '', expires_at TEXT NOT NULL DEFAULT '', "
        "last_checked TEXT NOT NULL DEFAULT '', refresh_from TEXT NOT NULL DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')), "
        "updated_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ms_url ON movie_sources(url_canonical) "
                 "WHERE url_canonical <> ''")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ms_site ON movie_sources(site, site_id) "
                 "WHERE site <> '' AND site_id <> ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ms_movie ON movie_sources(movie_id)")
    # 智能出站：按主机记住「直连 / 走代理」，能直连的站点不必白绕一圈代理
    conn.execute(
        "CREATE TABLE IF NOT EXISTS host_egress ("
        "host TEXT PRIMARY KEY, mode TEXT NOT NULL DEFAULT '', "
        "latency_ms INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', "
        "checked_ts INTEGER NOT NULL DEFAULT 0)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS movie_external_ids ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE, "
        "site TEXT NOT NULL DEFAULT '', site_id TEXT NOT NULL DEFAULT '', "
        "endpoint TEXT NOT NULL DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_mei_site ON movie_external_ids(site, site_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mei_movie ON movie_external_ids(movie_id)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS movie_aliases ("
        "alias TEXT PRIMARY KEY, alias_kind TEXT NOT NULL DEFAULT '', "
        "movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE, "
        "created_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mal_movie ON movie_aliases(movie_id)")
    # 二期来源治理：用户固定主源标记 + 验证结果说明（老库幂等补列）
    ms_cols = {r[1] for r in conn.execute("PRAGMA table_info(movie_sources)").fetchall()}
    for col, ddl in (("pinned", "INTEGER NOT NULL DEFAULT 0"),
                     ("check_note", "TEXT NOT NULL DEFAULT ''"),
                     # 播放时实际生效的请求头（JSON：Referer / Origin）。
                     # 有的 CDN 校验的是「播放器所在跳板域」而不是影片页，
                     # 靠全局设置填不出来，只能随来源一起记住。
                     ("play_headers", "TEXT NOT NULL DEFAULT ''"),
                     # 清晰度与字幕判定（来源选择排序用）。清晰度 0 = 未知；
                     # 字幕是「判定结果 + 依据」两列，不做单布尔，便于解释：
                     #   sub_zh: zh / none / unknown
                     #   sub_evidence: hls_track / site_label / none / ''
                     ("media_width", "INTEGER NOT NULL DEFAULT 0"),
                     ("media_height", "INTEGER NOT NULL DEFAULT 0"),
                     ("media_bandwidth", "INTEGER NOT NULL DEFAULT 0"),
                     ("media_source", "TEXT NOT NULL DEFAULT ''"),
                     ("media_probe_note", "TEXT NOT NULL DEFAULT ''"),
                     ("media_probe_at", "TEXT NOT NULL DEFAULT ''"),
                     ("sub_zh", "TEXT NOT NULL DEFAULT 'unknown'"),
                     ("sub_evidence", "TEXT NOT NULL DEFAULT ''"),
                     ("sub_langs", "TEXT NOT NULL DEFAULT ''")):
        if col not in ms_cols:
            conn.execute("ALTER TABLE movie_sources ADD COLUMN %s %s" % (col, ddl))
    # 老库补列：虚拟在线文件标记、观看会话的来源 / 设备 / 去重键
    mf_cols = {r[1] for r in conn.execute("PRAGMA table_info(movie_files)").fetchall()}
    if "kind" not in mf_cols:
        conn.execute("ALTER TABLE movie_files ADD COLUMN kind TEXT NOT NULL DEFAULT 'local'")
    # 自愈：虚拟在线记录曾被「同片多版本」去重误标缺失，重启时恢复为可用
    conn.execute("UPDATE movie_files SET missing = 0, missing_since = '' "
                 "WHERE kind = 'online' AND COALESCE(missing,0) = 1")
    ws_cols = {r[1] for r in conn.execute("PRAGMA table_info(watch_sessions)").fetchall()}
    for col, ddl in (("source_ref", "TEXT NOT NULL DEFAULT ''"),
                     ("device_id", "TEXT NOT NULL DEFAULT ''"),
                     ("dedupe_key", "TEXT NOT NULL DEFAULT ''")):
        if col not in ws_cols:
            conn.execute("ALTER TABLE watch_sessions ADD COLUMN %s %s" % (col, ddl))
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ws_dedupe ON watch_sessions(dedupe_key) "
                 "WHERE dedupe_key <> ''")
    # 精彩时刻增强：老库补「主标记 / 缩略图」列。标签关联表与索引在 SCHEMA 里建（IF NOT EXISTS），
    # 这里再兜一次；部分唯一索引保证一影片只有一个主标记，重复执行无副作用。
    marker_cols = {r[1] for r in conn.execute("PRAGMA table_info(movie_markers)").fetchall()}
    for col, ddl in (("is_primary", "INTEGER DEFAULT 0"),
                     ("thumb", "TEXT DEFAULT ''"),
                     ("preview", "TEXT DEFAULT ''")):
        if col not in marker_cols:
            conn.execute("ALTER TABLE movie_markers ADD COLUMN %s %s" % (col, ddl))
    conn.execute("CREATE TABLE IF NOT EXISTS movie_marker_tag ("
                 "marker_id INTEGER NOT NULL REFERENCES movie_markers(id) ON DELETE CASCADE, "
                 "tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE, "
                 "PRIMARY KEY (marker_id, tag_id))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_marker_tag ON movie_marker_tag(tag_id)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_markers_primary "
                 "ON movie_markers(movie_id) WHERE is_primary = 1")
    # 订阅（女优 / 系列）新片提醒：目标 / 发现 / 归属 / 规则 四张表。
    # 设计见 docs/订阅新片提醒设计.md 第 5 节；全部幂等，可重复执行。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subscription_targets ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "kind TEXT NOT NULL DEFAULT 'actress', "
        "name TEXT NOT NULL DEFAULT '', "
        "site TEXT NOT NULL DEFAULT '', "
        "site_id TEXT NOT NULL DEFAULT '', "
        "page_url TEXT NOT NULL DEFAULT '', "
        "cover TEXT NOT NULL DEFAULT '', "
        "enabled INTEGER NOT NULL DEFAULT 1, "
        "baseline_at TEXT NOT NULL DEFAULT '', "
        "baseline_code TEXT NOT NULL DEFAULT '', "
        "last_scan_at TEXT NOT NULL DEFAULT '', "
        "last_status TEXT NOT NULL DEFAULT '', "
        "etag TEXT NOT NULL DEFAULT '', "
        "last_modified TEXT NOT NULL DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_target_site "
                 "ON subscription_targets(kind, site, site_id) WHERE site_id <> ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_target_kind "
                 "ON subscription_targets(kind, enabled)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subscription_findings ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "code TEXT NOT NULL DEFAULT '', "
        "code_norm TEXT NOT NULL DEFAULT '', "
        "title TEXT NOT NULL DEFAULT '', "
        "release_date TEXT NOT NULL DEFAULT '', "
        "cover TEXT NOT NULL DEFAULT '', "
        "page_url TEXT NOT NULL DEFAULT '', "
        "site TEXT NOT NULL DEFAULT '', "
        "site_id TEXT NOT NULL DEFAULT '', "
        "meta_json TEXT NOT NULL DEFAULT '', "
        "status TEXT NOT NULL DEFAULT 'new', "
        "first_seen_at TEXT DEFAULT (datetime('now','localtime')), "
        "read_at TEXT NOT NULL DEFAULT '', "
        "ignored_at TEXT NOT NULL DEFAULT '')")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_finding_code "
                 "ON subscription_findings(code_norm)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_finding_date "
                 "ON subscription_findings(release_date DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_finding_seen "
                 "ON subscription_findings(first_seen_at DESC)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subscription_finding_targets ("
        "finding_id INTEGER NOT NULL REFERENCES subscription_findings(id) ON DELETE CASCADE, "
        "target_id INTEGER NOT NULL REFERENCES subscription_targets(id) ON DELETE CASCADE, "
        "first_seen_at TEXT DEFAULT (datetime('now','localtime')), "
        "PRIMARY KEY (finding_id, target_id))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_ft_target "
                 "ON subscription_finding_targets(target_id)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subscription_rules ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "target_id INTEGER REFERENCES subscription_targets(id) ON DELETE CASCADE, "
        "rule_type TEXT NOT NULL, "
        "op TEXT NOT NULL DEFAULT 'exclude', "
        "value TEXT NOT NULL DEFAULT '', "
        "enabled INTEGER NOT NULL DEFAULT 1, "
        "created_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_rule_target "
                 "ON subscription_rules(target_id)")
    # 订阅域的轻量键值（当前只存「新片列表上次查看时间」，用于顶部徽章清零）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subscription_state ("
        "key TEXT PRIMARY KEY, "
        "value TEXT NOT NULL DEFAULT '')")
    # 在线资源探测结果：'' 未探测 / ok 有作品页 / none 站点明确没有
    sf_cols = {r[1] for r in conn.execute("PRAGMA table_info(subscription_findings)").fetchall()}
    for col in ("probe_site", "probe_status", "probe_kind", "probe_at"):
        if col not in sf_cols:
            conn.execute("ALTER TABLE subscription_findings ADD COLUMN %s "
                         "TEXT NOT NULL DEFAULT ''" % col)
    # 二次确认：同一条发现在不同轮扫描里被反复看到才算「确认」，压掉站点偶发脏数据。
    # 存量数据默认 2（视为已确认），只有新进来的才从 1 开始等下一轮。
    if "confirm_count" not in sf_cols:
        conn.execute("ALTER TABLE subscription_findings ADD COLUMN confirm_count "
                     "INTEGER NOT NULL DEFAULT 2")
    # 系列别名：系列名换写法（●○～、全角半角）时，记住「名字 → 站内系列页」的对应，
    # 下次直接命中，不用再走切词搜索。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subscription_series_alias ("
        "site TEXT NOT NULL DEFAULT '', "
        "name_norm TEXT NOT NULL DEFAULT '', "
        "site_id TEXT NOT NULL DEFAULT '', "
        "page_url TEXT NOT NULL DEFAULT '', "
        "updated_at TEXT DEFAULT (datetime('now','localtime')), "
        "PRIMARY KEY (site, name_norm))")
    # 老数据的探测结论只可能来自资料站（当时只探 JavBus 这类直达资料页），补成 meta，
    # 让「有在线资源 / 仅有资料页」的区分对历史记录也成立。
    conn.execute("UPDATE subscription_findings SET probe_kind = 'meta' "
                 "WHERE probe_status = 'ok' AND probe_kind = ''")
    # 现在探测只问在线观看站（123av / Jable）：资料页结论（meta）不再有意义，
    # 清空后按新规则重探。幂等——新结果不会再写 meta。
    conn.execute("UPDATE subscription_findings SET probe_site = '', probe_status = '', "
                 "probe_kind = '', probe_at = '' WHERE probe_kind = 'meta'")
    # 最近删除（应用内回收站）：去重 / 劣质片清理删掉的文件可一键还原（app/trash.py）。
    # mode: app = 移入同盘 .avm_trash 可应用内恢复；system = 移入系统回收站；permanent = 永久删除。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS deleted_files ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "movie_id INTEGER DEFAULT 0, file_id INTEGER DEFAULT 0, "
        "code TEXT DEFAULT '', title TEXT DEFAULT '', "
        "path TEXT NOT NULL DEFAULT '', trash_path TEXT NOT NULL DEFAULT '', "
        "size INTEGER DEFAULT 0, mode TEXT NOT NULL DEFAULT 'app', note TEXT DEFAULT '', "
        "file_json TEXT DEFAULT '', "
        "deleted_at TEXT DEFAULT (datetime('now','localtime')), "
        "restored_at TEXT DEFAULT '')")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_deleted_at ON deleted_files(deleted_at DESC)")
    # 整理记录（Web 整理页）：一次整理一行，可撤销（把 move 移回去并改回库中路径）。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS organize_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "mode TEXT DEFAULT 'move', root TEXT DEFAULT '', template TEXT DEFAULT '', "
        "items_json TEXT DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')), "
        "undone_at TEXT DEFAULT '')")
    # 全量哈希与坏片巡检：full_hash 是整文件 SHA256（区别于首尾采样的 quick_hash）
    file_cols = {r[1] for r in conn.execute("PRAGMA table_info(movie_files)")}
    for col, typ in (("full_hash", "TEXT DEFAULT ''"), ("hash_state", "TEXT DEFAULT ''"),
                     ("hash_at", "TEXT DEFAULT ''"), ("probe_state", "TEXT DEFAULT ''"),
                     ("probe_note", "TEXT DEFAULT ''"), ("probe_at", "TEXT DEFAULT ''")):
        if col not in file_cols:
            conn.execute("ALTER TABLE movie_files ADD COLUMN %s %s" % (col, typ))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_movie_files_full_hash ON movie_files(full_hash)")
    # 坏片 / 静默损坏问题（按 file_id + kind 唯一，可标记已处理）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS integrity_issues ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "file_id INTEGER DEFAULT 0, movie_id INTEGER DEFAULT 0, "
        "path TEXT DEFAULT '', kind TEXT DEFAULT '', detail TEXT DEFAULT '', "
        "size INTEGER DEFAULT 0, detected_at TEXT DEFAULT (datetime('now','localtime')), "
        "resolved_at TEXT DEFAULT '', UNIQUE(file_id, kind))")
    # 完全同内容副本整合批次（支持撤销：硬链接复原独立副本 / 从回收站还原删除）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS integrity_batches ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "action TEXT DEFAULT 'hardlink', items_json TEXT DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')), "
        "undone_at TEXT DEFAULT '')")
    # 冷归档（把实体文件迁到冷盘，库内保留可搜元数据与封面；与 archived_at 的空壳归档语义不同）
    movie_cols = {r[1] for r in conn.execute("PRAGMA table_info(movies)")}
    for col in ("cold_at", "cold_root", "cold_origin"):
        if col not in movie_cols:
            conn.execute("ALTER TABLE movies ADD COLUMN %s TEXT DEFAULT ''" % col)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_movies_cold_at ON movies(cold_at)")
    # 冷归档 / 回迁批次：一次操作一行，items_json 记录文件迁移细节以支持撤销
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cold_batches ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "action TEXT DEFAULT 'archive', mode TEXT DEFAULT 'move', "
        "items_json TEXT DEFAULT '', note TEXT DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')), "
        "undone_at TEXT DEFAULT '')")
    # 容量快照：定时记录馆藏体积与空闲空间，供容量趋势展示
    conn.execute(
        "CREATE TABLE IF NOT EXISTS capacity_snapshots ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "captured_at TEXT DEFAULT (datetime('now','localtime')), "
        "total_bytes INTEGER DEFAULT 0, media_bytes INTEGER DEFAULT 0, "
        "cold_bytes INTEGER DEFAULT 0, free_bytes INTEGER DEFAULT 0, "
        "detail_json TEXT DEFAULT '')")
    # 元数据翻译缓存：标题 / 简介按「影片 + 语言 + 字段」各存一条，source_hash 是
    # 翻译时的源文本 SHA1；重新刮削改了标题或简介后旧译文自动失效（见 meta_translate.py）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS movie_translations ("
        "movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE, "
        "lang TEXT NOT NULL, field TEXT NOT NULL, "
        "source_hash TEXT NOT NULL DEFAULT '', source_text TEXT NOT NULL DEFAULT '', "
        "text TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', "
        "updated_at TEXT NOT NULL DEFAULT '', "
        "PRIMARY KEY (movie_id, lang, field))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_movie_translations_lang "
                 "ON movie_translations(lang, field)")
    # 屏蔽 / 黑名单规则：按演员 / 标签 / 关键词 / 正则排除影片（见 app/blacklist.py）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS blacklist_rules ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL DEFAULT 'keyword', "
        "pattern TEXT NOT NULL DEFAULT '', note TEXT DEFAULT '', "
        "enabled INTEGER DEFAULT 1, "
        "created_at TEXT DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_blacklist_enabled ON blacklist_rules(enabled)")
    # 历史重复影片合并记录（可撤销）：source_json 存被并影片整行与关系快照，moved_json 存迁走的明细 id
    conn.execute(
        "CREATE TABLE IF NOT EXISTS movie_merge_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, source_id INTEGER NOT NULL, "
        "target_id INTEGER NOT NULL, source_json TEXT DEFAULT '', "
        "moved_json TEXT DEFAULT '', "
        "created_at TEXT DEFAULT (datetime('now','localtime')), undone_at TEXT DEFAULT '')")
    # 封面感知哈希（pHash）缓存：按影片存当前 cover 的 64 位指纹，供跨片查重
    conn.execute(
        "CREATE TABLE IF NOT EXISTS movie_phash ("
        "movie_id INTEGER PRIMARY KEY, cover TEXT NOT NULL DEFAULT '', "
        "phash TEXT NOT NULL DEFAULT '', "
        "updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_movie_phash_hash ON movie_phash(phash)")
    conn.commit()


def connect() -> sqlite3.Connection:
    init_db()
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    # synchronous 是「每连接」设置，不会随建库脚本持久化，必须每条连接都设置
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    """事务上下文：正常结束提交，异常回滚。"""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def query_all(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def query_one(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> Optional[dict]:
    row = conn.execute(sql, tuple(params)).fetchone()
    return dict(row) if row else None


def scalar(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = (), default: Any = 0) -> Any:
    row = conn.execute(sql, tuple(params)).fetchone()
    if row is None or row[0] is None:
        return default
    return row[0]
