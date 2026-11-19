"""週次総集編：10〜15分の16:9動画を自動結合し、チャプター付きで予約投稿する。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from modules.config import ffmpeg_bin, fmt_ts, log, resolve_path, run
from modules.editor import probe_duration
from modules.uploader import build_description, can_upload, get_service, insert_video, next_publish_slot, record_upload


def select_clips(items: list[tuple[int, float]], min_sec: float, max_sec: float) -> list[int]:
    """(clip_id, 秒数) の列から合計が min〜max に収まるよう古い順に選ぶ。収まらなければ空。"""
    chosen: list[int] = []
    total = 0.0
    for cid, dur in items:
        if total + dur > max_sec:
            continue
        chosen.append(cid)
        total += dur
        if total >= min_sec:
            break
    return chosen if total >= min_sec else []


def build_chapters(titles_durations: list[tuple[str, float]]) -> str:
    """チャプター行（YouTube は 0:00 開始・3個以上・各10秒以上が必要）。"""
    lines, t = [], 0.0
    for title, dur in titles_durations:
        lines.append(f"{fmt_ts(t)} {title}")
        t += dur
    return "\n".join(lines)


def build_digest(cfg: dict[str, Any], con: sqlite3.Connection, now: datetime | None = None) -> int | None:
    """直近の投稿済みクリップから総集編を作成し digests に登録。作成した id を返す。"""
    d = cfg["digest"]
    tz = ZoneInfo(cfg["upload"]["timezone"])
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    iso = now.isocalendar()
    week_key = f"{iso[0]}-W{iso[1]:02d}"
    if con.execute("SELECT 1 FROM digests WHERE week_key=?", (week_key,)).fetchone():
        log.info("今週(%s)の総集編は作成済み", week_key)
        return None

    since = (now - timedelta(days=d["lookback_days"])).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    rows = [r for r in con.execute(
        "SELECT * FROM clips WHERE status='uploaded' AND raw_path IS NOT NULL AND uploaded_at>=? ORDER BY id",
        (since,)).fetchall() if Path(r["raw_path"]).exists()]
    ff = ffmpeg_bin(cfg)
    durs = {r["id"]: probe_duration(ff, Path(r["raw_path"])) for r in rows}
    ids = select_clips([(r["id"], durs[r["id"]]) for r in rows], d["target_min_sec"], d["target_max_sec"])
    if not ids:
        log.info("総集編に必要な尺(%ss)が不足しています", d["target_min_sec"])
        return None
    by_id = {r["id"]: r for r in rows}

    wd = resolve_path(cfg["paths"]["work_dir"]) / "digest" / week_key
    wd.mkdir(parents=True, exist_ok=True)
    listfile = wd / "list.txt"
    listfile.write_text("\n".join(f"file '{Path(by_id[i]['raw_path']).as_posix()}'" for i in ids), encoding="utf-8")
    out = wd / "digest.mp4"
    # 素材は editor.cut_silence で同一仕様(1920x1080/30fps/AAC)に正規化済みなので無劣化結合できる
    run([ff, "-y", "-f", "concat", "-safe", "0", "-i", str(listfile), "-c", "copy", "-movflags", "+faststart", str(out)])

    chapters = build_chapters([(by_id[i]["title"], durs[i]) for i in ids])
    sources = "\n".join(f"・{by_id[i]['title']}: https://youtu.be/{by_id[i]['youtube_id']}" for i in ids)
    desc = (f"今週の切り抜きハイライト総集編（{week_key}）\n\n【チャプター】\n{chapters}\n\n"
            f"【各ショート動画】\n{sources}\n\n※元動画の一部を編集して紹介しています。")
    cur = con.execute("INSERT INTO digests(week_key, clip_ids, output_path, description) VALUES (?,?,?,?)",
                      (week_key, json.dumps(ids), str(out), desc))
    return cur.lastrowid


def publish_digests(cfg: dict[str, Any], con: sqlite3.Connection) -> None:
    """作成済みの総集編を予約投稿する（クォータ上限は Shorts と共有）。"""
    for r in con.execute("SELECT * FROM digests WHERE status='planned'").fetchall():
        if not can_upload(cfg, con):
            log.info("クォータ上限のため総集編投稿は持ち越し")
            return
        tz = ZoneInfo(cfg["upload"]["timezone"])
        # 公開は設定した曜日以降の空き枠
        now = datetime.now(tz)
        add = (cfg["digest"]["publish_weekday"] - now.weekday()) % 7
        slot = next_publish_slot(cfg, con, min_day=(now + timedelta(days=add)).replace(hour=0, minute=0))
        title = f"【週間まとめ】今週のハイライト総集編 {r['week_key']}"
        try:
            yid = insert_video(get_service(cfg), cfg, Path(r["output_path"]), title, r["description"], slot,
                               tags=["総集編", "切り抜き"])
        except Exception as e:  # noqa: BLE001
            log.error("総集編投稿失敗: %s", e)
            continue
        record_upload(cfg, con)
        con.execute("UPDATE digests SET status='uploaded', youtube_id=?, publish_at=? WHERE id=?",
                    (yid, slot.strftime("%Y-%m-%dT%H:%M:%SZ"), r["id"]))
        con.commit()
        log.info("総集編を予約投稿: %s", yid)


def run_digest(cfg: dict[str, Any], con: sqlite3.Connection) -> None:
    if not cfg["digest"]["enabled"]:
        return
    build_digest(cfg, con)
    con.commit()
    publish_digests(cfg, con)
