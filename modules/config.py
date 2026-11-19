"""設定読み込み・共通ユーティリティ。"""
from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("pipeline")


def load_dotenv() -> None:
    """ROOT/.env の KEY=VALUE を環境変数へ読み込む（既存の環境変数を優先）。"""
    import os

    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def load_settings(path: Path | None = None) -> dict[str, Any]:
    """settings.yaml を読み込む。"""
    load_dotenv()
    p = path or ROOT / "config" / "settings.yaml"
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f)


def resolve_path(value: str) -> Path:
    """ROOT 基準でパスを解決する。"""
    p = Path(value)
    return p if p.is_absolute() else ROOT / p


def ffmpeg_bin(cfg: dict[str, Any]) -> str:
    """ffmpeg 実行ファイルのパスを返す（ディレクトリ指定にも対応）。"""
    v = cfg["paths"].get("ffmpeg", "ffmpeg")
    p = Path(v)
    if p.is_dir():
        return str(p / "ffmpeg")
    return v


def run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """外部コマンドを実行（出力は文字列で取得）。"""
    log.debug("run: %s", " ".join(cmd))
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and res.returncode != 0:
        raise RuntimeError(f"コマンド失敗({res.returncode}): {' '.join(cmd[:4])}...\n{res.stderr[-2000:]}")
    return res


def ytdlp_cmd(cfg: dict[str, Any]) -> list[str]:
    """yt-dlp 呼び出しの共通プレフィックス。"""
    ff = ffmpeg_bin(cfg)
    base = [sys.executable, "-m", "yt_dlp", "--no-warnings"]
    if ff != "ffmpeg":
        base += ["--ffmpeg-location", ff]
    return base


def with_retry(fn, tries: int = 6, base: float = 5.0):
    """503/429 など一時的エラーを指数バックオフで再試行する。"""
    import time

    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            transient = any(k in msg for k in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "500"))
            if not transient or i == tries - 1:
                raise
            wait = base * 2 ** i
            log.warning("一時エラー、%.0f秒後に再試行(%d/%d)", wait, i + 1, tries)
            time.sleep(wait)


def fmt_ts(sec: float) -> str:
    """秒 → m:ss / h:mm:ss（チャプター用）。"""
    s = int(sec)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
