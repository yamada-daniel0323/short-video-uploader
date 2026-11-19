"""YouTube Data API 投稿：クォータ制御・予約分散・固有概要欄生成。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from modules.config import log, resolve_path

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
PT = ZoneInfo("America/Los_Angeles")  # クォータは太平洋時間の0時にリセット


# --- クォータ ----------------------------------------------------------


def quota_day(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(PT).strftime("%Y-%m-%d")


def can_upload(cfg: dict[str, Any], con: sqlite3.Connection) -> bool:
    """今日の videos.insert が上限（1日最大 max_uploads_per_day 本）に達していないか。"""
    u = cfg["upload"]
    row = con.execute("SELECT units, uploads FROM quota_usage WHERE day=?", (quota_day(),)).fetchone()
    units, uploads = (row["units"], row["uploads"]) if row else (0, 0)
    return (uploads < u["max_uploads_per_day"]
            and units + u["insert_cost_units"] <= u["daily_quota_units"])


def record_upload(cfg: dict[str, Any], con: sqlite3.Connection) -> None:
    cost = cfg["upload"]["insert_cost_units"]
    con.execute(
        """INSERT INTO quota_usage(day, units, uploads) VALUES (?,?,1)
           ON CONFLICT(day) DO UPDATE SET units=units+?, uploads=uploads+1""",
        (quota_day(), cost, cost),
    )


# --- 予約枠 ------------------------------------------------------------


def taken_slots(con: sqlite3.Connection) -> set[str]:
    rows = con.execute("SELECT publish_at FROM clips WHERE publish_at IS NOT NULL "
                       "UNION SELECT publish_at FROM digests WHERE publish_at IS NOT NULL").fetchall()
    return {r[0] for r in rows}


def next_publish_slot(cfg: dict[str, Any], con: sqlite3.Connection, now: datetime | None = None,
                      min_day: datetime | None = None) -> datetime:
    """ピーク時間帯の空き枠のうち最も早いものをUTCで返す（1日 max_uploads_per_day 枠まで）。"""
    u = cfg["upload"]
    tz = ZoneInfo(u["timezone"])
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    earliest = max(now + timedelta(minutes=30), (min_day or now).astimezone(tz))
    taken = taken_slots(con)
    windows = sorted(u["post_windows"])[: u["max_uploads_per_day"]]
    day = earliest.date()
    for _ in range(365):
        for w in windows:
            hh, mm = map(int, w.split(":"))
            slot = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
            iso = slot.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if slot >= earliest and iso not in taken:
                return slot.astimezone(timezone.utc)
        day += timedelta(days=1)
    raise RuntimeError("空き投稿枠がありません")


# --- 概要欄 ------------------------------------------------------------


def build_description(cfg: dict[str, Any], clip: sqlite3.Row) -> str:
    """クリップ固有の概要欄（要約＋出典＋固有ハッシュタグ）。"""
    emph = json.loads(clip["emphasis"])[:3]
    tags = " ".join(f"#{w.replace(' ', '')}" for w in emph)
    start = int(clip["start_sec"])
    url = f"https://www.youtube.com/watch?v={clip['video_id']}&t={start}s"
    footer = cfg["upload"]["credit_footer"].format(source_url=url)
    return f"{clip['description'] or clip['title']}\n\n{footer}\n\n{tags} #Shorts".strip()


# --- API ---------------------------------------------------------------


def get_service(cfg: dict[str, Any]):
    """OAuth 認証済み YouTube サービスを返す（初回はブラウザ認証）。"""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    token = resolve_path(cfg["paths"]["token"])
    creds = Credentials.from_authorized_user_file(str(token), SCOPES) if token.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(resolve_path(cfg["paths"]["client_secret"])), SCOPES)
            creds = flow.run_local_server(port=0)
        token.write_text(creds.to_json(), encoding="utf-8")
    return build("youtube", "v3", credentials=creds)


def insert_video(youtube, cfg: dict[str, Any], path: Path, title: str, description: str,
                 publish_at: datetime, tags: list[str] | None = None) -> str:
    """videos.insert（1,600ユニット）。private + publishAt で予約公開にする。"""
    from googleapiclient.http import MediaFileUpload

    u = cfg["upload"]
    body = {
        "snippet": {"title": title[:100], "description": description[:5000],
                    "tags": tags or u["tags"], "categoryId": u["category_id"]},
        "status": {"privacyStatus": "private",
                   "publishAt": publish_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _status, resp = req.next_chunk()
    return resp["id"]


def upload_pending(cfg: dict[str, Any], con: sqlite3.Connection) -> None:
    """編集済みクリップを、1日上限内で予約投稿する。"""
    rows = con.execute("SELECT * FROM clips WHERE status='edited' ORDER BY id").fetchall()
    if not rows:
        return
    youtube = None
    for c in rows:
        if not can_upload(cfg, con):
            log.info("本日の投稿上限(クォータ)に達したため残りは翌日に持ち越します")
            break
        youtube = youtube or get_service(cfg)
        slot = next_publish_slot(cfg, con)
        try:
            yid = insert_video(youtube, cfg, Path(c["output_path"]), c["title"] + " #Shorts",
                               build_description(cfg, c), slot)
        except Exception as e:  # noqa: BLE001
            log.error("投稿失敗 clip=%s: %s", c["id"], e)
            con.execute("UPDATE clips SET error=? WHERE id=?", (str(e)[:500], c["id"]))
            con.commit()
            if "quotaExceeded" in str(e):
                break
            continue
        record_upload(cfg, con)
        con.execute("UPDATE clips SET status='uploaded', youtube_id=?, publish_at=?, uploaded_at=datetime('now'),"
                    " error=NULL WHERE id=?", (yid, slot.strftime("%Y-%m-%dT%H:%M:%SZ"), c["id"]))
        con.commit()
        log.info("予約投稿 clip=%s → %s (公開 %s)", c["id"], yid, slot.isoformat())
