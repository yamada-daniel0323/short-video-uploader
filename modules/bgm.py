"""BGM 検索・取得（yt-dlp ytsearch によるキャッシュ付き音声取得）。"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from modules.config import log, resolve_path, run, ytdlp_cmd


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_")[:60] or "bgm"


def fetch_bgm(cfg: dict[str, Any], query: str) -> Path | None:
    """yt-dlp で BGM 音声を取得してキャッシュパスを返す。失敗時は None。"""
    if not query.strip():
        return None
    d = resolve_path(cfg["paths"]["work_dir"]) / "bgm"
    d.mkdir(parents=True, exist_ok=True)
    stem = _slug(query)
    existing = sorted(d.glob(f"{stem}.*"))
    if existing:
        return existing[0]
    try:
        run(ytdlp_cmd(cfg) + [
            "-x", "--audio-format", "m4a",
            "--match-filter", "duration < 600",
            "--no-playlist",
            "-o", str(d / f"{stem}.%(ext)s"),
            f"ytsearch1:{query}",
        ])
        found = sorted(d.glob(f"{stem}.*"))
        if found:
            log.info("BGM取得: %s → %s", query, found[0].name)
            return found[0]
    except Exception as e:  # noqa: BLE001 - BGM取得失敗でも動画編集は止めない
        log.warning("BGM取得失敗 (%s): %s", query, e)
    return None
