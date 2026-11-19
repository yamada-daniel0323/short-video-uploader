"""再生リスト監視：新着動画IDを取得してDBへ登録する。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from modules.config import log, run, ytdlp_cmd


def fetch_playlist_entries(cfg: dict[str, Any], playlist_id: str) -> list[dict[str, Any]]:
    """yt-dlp のフラット取得で再生リストの動画一覧を得る（APIクォータを消費しない）。"""
    url = f"https://www.youtube.com/playlist?list={playlist_id}"
    res = run(ytdlp_cmd(cfg) + ["--flat-playlist", "--dump-json", url])
    entries = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if line:
            entries.append(json.loads(line))
    return entries


def watch(cfg: dict[str, Any], con: sqlite3.Connection) -> list[str]:
    """新着動画を videos テーブルへ登録し、新規IDのリストを返す。"""
    new_ids: list[str] = []
    for pl in cfg["playlists"]:
        try:
            entries = fetch_playlist_entries(cfg, pl)
        except RuntimeError as e:
            log.error("再生リスト取得失敗 %s: %s", pl, e)
            continue
        for e in entries:
            vid = e.get("id")
            if not vid:
                continue
            cur = con.execute(
                "INSERT OR IGNORE INTO videos(video_id, playlist_id, title, duration) VALUES (?,?,?,?)",
                (vid, pl, e.get("title"), e.get("duration")),
            )
            if cur.rowcount:
                new_ids.append(vid)
    log.info("新着動画: %d 件", len(new_ids))
    return new_ids
