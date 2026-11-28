"""SQLite によるステータス管理と初期化。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    video_id    TEXT PRIMARY KEY,
    playlist_id TEXT NOT NULL,
    title       TEXT,
    duration    REAL,
    status      TEXT NOT NULL DEFAULT 'new',   -- new / analyzed / failed / skipped
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS clips (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id     TEXT NOT NULL REFERENCES videos(video_id),
    start_sec    REAL NOT NULL,
    end_sec      REAL NOT NULL,
    hook_start   REAL NOT NULL,
    hook_end     REAL NOT NULL,
    title        TEXT NOT NULL,
    headline     TEXT NOT NULL,
    title_sub    TEXT,
    title_main   TEXT,
    emphasis     TEXT NOT NULL DEFAULT '[]',   -- JSON 配列
    description  TEXT,
    palette_idx  INTEGER NOT NULL DEFAULT 0,
    zoom_idx     INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'planned', -- candidate / planned / edited / uploaded / failed
    viral_score  INTEGER NOT NULL DEFAULT 0,
    viral_reason TEXT,
    bottom_comment TEXT,
    cta_text     TEXT,
    bgm_query    TEXT,
    clip_type    TEXT NOT NULL DEFAULT 'single', -- single / ranking / explainer
    error        TEXT,
    raw_path     TEXT,                         -- 16:9 無音カット済み素材（総集編用）
    output_path  TEXT,                         -- 縦型完成動画
    youtube_id   TEXT,
    publish_at   TEXT,                         -- UTC ISO8601
    uploaded_at  TEXT,
    views        INTEGER NOT NULL DEFAULT 0,
    likes        INTEGER NOT NULL DEFAULT 0,
    comments     INTEGER NOT NULL DEFAULT 0,
    avg_view_sec REAL,
    avg_view_pct REAL,
    subscribers_gained INTEGER NOT NULL DEFAULT 0,
    stats_updated_at TEXT,
    trash_reason TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS digests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    week_key    TEXT NOT NULL UNIQUE,          -- 例: 2026-W47
    clip_ids    TEXT NOT NULL,
    output_path TEXT,
    description TEXT,
    status      TEXT NOT NULL DEFAULT 'planned',
    youtube_id  TEXT,
    publish_at  TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS quota_usage (
    day   TEXT PRIMARY KEY,                    -- 太平洋時間の日付
    units INTEGER NOT NULL DEFAULT 0,
    uploads INTEGER NOT NULL DEFAULT 0
);
"""


def init_db(path: Path) -> None:
    """DB とテーブルを作成する。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as con:
        con.executescript(SCHEMA)
        cols = {r[1] for r in con.execute("PRAGMA table_info(clips)").fetchall()}
        if "viral_score" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN viral_score INTEGER NOT NULL DEFAULT 0")
        if "viral_reason" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN viral_reason TEXT")
        if "bottom_comment" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN bottom_comment TEXT")
        if "cta_text" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN cta_text TEXT")
        if "bgm_query" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN bgm_query TEXT")
        if "clip_type" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN clip_type TEXT NOT NULL DEFAULT 'single'")
        if "title_sub" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN title_sub TEXT")
        if "title_main" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN title_main TEXT")
        if "views" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN views INTEGER NOT NULL DEFAULT 0")
        if "likes" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN likes INTEGER NOT NULL DEFAULT 0")
        if "comments" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN comments INTEGER NOT NULL DEFAULT 0")
        if "avg_view_sec" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN avg_view_sec REAL")
        if "avg_view_pct" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN avg_view_pct REAL")
        if "subscribers_gained" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN subscribers_gained INTEGER NOT NULL DEFAULT 0")
        if "stats_updated_at" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN stats_updated_at TEXT")
        if "trash_reason" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN trash_reason TEXT")
        if "script_path" not in cols:
            con.execute("ALTER TABLE clips ADD COLUMN script_path TEXT")


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    """コミット/クローズ付きの接続コンテキスト。"""
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    finally:
        con.close()


if __name__ == "__main__":
    from modules.config import load_settings, resolve_path

    init_db(resolve_path(load_settings()["paths"]["db"]))
    print("DB を初期化しました")
