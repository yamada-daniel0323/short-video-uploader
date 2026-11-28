"""YouTube Data API 投稿：クォータ制御・予約分散・固有概要欄生成。"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from modules.config import log, resolve_path

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]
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


def clip_type_label(clip_type: str | None) -> str:
    """clip_type ('single' / 'ranking' / 'explainer' / 'time_attack') を表示用ラベルへ変換する。"""
    return {"ranking": "TOP5", "explainer": "解説", "time_attack": "タイムアタック"}.get(clip_type or "single", "単発")


def build_description(cfg: dict[str, Any], clip: sqlite3.Row) -> str:
    """クリップ固有の概要欄（要約＋出典＋固有ハッシュタグ）。"""
    raw_emph = json.loads(clip["emphasis"]) if clip["emphasis"] else []
    emph = [
        str(w).strip().lstrip("#").replace(" ", "")
        for w in raw_emph
        if str(w).strip().lstrip("#").lower() != "shorts"
    ][:6]
    tags = " ".join(f"#{w}" for w in emph if w)
    start = int(clip["start_sec"])
    url = f"https://www.youtube.com/watch?v={clip['video_id']}&t={start}s"
    footer = cfg["upload"]["credit_footer"].format(source_url=url)
    return f"{clip['description'] or clip['title']}\n\n{footer}\n\n{tags} #Shorts".strip()


# --- API ---------------------------------------------------------------


def get_credentials(cfg: dict[str, Any], scopes: list[str] | None = None):
    """OAuth 認証済み Credentials を返す（初回やスコープ不足時はブラウザ認証）。"""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    req_scopes = scopes or SCOPES
    token = resolve_path(cfg["paths"]["token"])
    client_secret = resolve_path(cfg["paths"]["client_secret"])
    creds = Credentials.from_authorized_user_file(str(token), req_scopes) if token.exists() else None
    has_all_scopes = bool(creds and creds.has_scopes(req_scopes)) if creds else False

    if not creds or not creds.valid or not has_all_scopes:
        if creds and creds.expired and creds.refresh_token and has_all_scopes:
            creds.refresh(Request())
        else:
            if not client_secret.exists():
                raise FileNotFoundError(
                    f"Google OAuth クライアントシークレットが見つかりません: {client_secret}\n"
                    "Google Cloud Console で『デスクトップアプリ』の OAuth 2.0 クライアント ID を作成し、"
                    f"ダウンロードした JSON を {client_secret} に配置してください。"
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), req_scopes)
            creds = flow.run_local_server(port=0, prompt="select_account consent", access_type="offline")
        token.write_text(creds.to_json(), encoding="utf-8")
    return creds


def get_service(cfg: dict[str, Any]):
    """OAuth 認証済み YouTube Data API v3 サービスを返す。"""
    from googleapiclient.discovery import build

    return build("youtube", "v3", credentials=get_credentials(cfg))


def get_analytics_service(cfg: dict[str, Any]):
    """OAuth 認証済み YouTube Analytics API v2 サービスを返す。"""
    from googleapiclient.discovery import build

    return build("youtubeAnalytics", "v2", credentials=get_credentials(cfg))


def test_auth(cfg: dict[str, Any]) -> Path:
    """YouTube Data API / Analytics API の OAuth 認証を実行し、紐付くチャンネルを確認して token.json のパスを返す。"""
    youtube = get_service(cfg)
    ch_resp = youtube.channels().list(part="snippet", mine=True).execute()
    items = ch_resp.get("items") or []
    if not items:
        raise RuntimeError(
            "OAuth 認証は完了しましたが、選択された Google アカウントに YouTube チャンネルが見つかりません。\n"
            "YouTube Studio で『hiphopチャート』を管理しているメールアドレス（またはブランドアカウント）を選び直して、\n"
            "`Remove-Item token.json; python main.py auth` をやり直してください。"
        )
    ch_title = (items[0].get("snippet") or {}).get("title") or "Unknown"
    log.info("チャンネル認証OK: %s (ID: %s)", ch_title, items[0]["id"])
    return resolve_path(cfg["paths"]["token"])


def _norm_title_key(text: str) -> str:
    """タイトル比較用の正規化キー（#Shortsや記号・空白を除去）。"""
    t = re.sub(r"#shorts\b", "", text or "", flags=re.IGNORECASE)
    return re.sub(r"[\s　・/｜|\-_!！?？「」『』()（）&＆#＃]+", "", t).lower()


def sync_channel_video_ids(
    youtube,
    con: sqlite3.Connection,
    cfg: dict[str, Any] | None = None,
    max_pages: int = 2,
) -> int:
    """OAuth 認証済み自分のチャンネル（mine=True）の投稿済み動画一覧を取得し、youtube_id 未設定のクリップを紐付ける。"""
    ch_resp = youtube.channels().list(part="contentDetails,snippet", mine=True).execute()
    items = ch_resp.get("items") or []
    if not items:
        raise RuntimeError(
            "認証中の Google アカウントに YouTube チャンネルが見つかりません（mine=True が0件）。\n"
            "『hiphopチャート』のオーナーアカウント／ブランドアカウントで `Remove-Item token.json; python main.py auth` を実行してください。"
        )
    ch_title = (items[0].get("snippet") or {}).get("title") or "Unknown"
    log.info("接続中 YouTube チャンネル (API認証): %s (ID: %s)", ch_title, items[0]["id"])
    uploads_pl = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]

    yt_videos: list[tuple[str, str, str]] = []
    page_token: str | None = None
    for _ in range(max_pages):
        pl_resp = youtube.playlistItems().list(
            part="snippet,contentDetails", playlistId=uploads_pl, maxResults=50, pageToken=page_token
        ).execute()
        for it in pl_resp.get("items") or []:
            sn = it.get("snippet") or {}
            cd = it.get("contentDetails") or {}
            vid = cd.get("videoId") or (sn.get("resourceId") or {}).get("videoId")
            title = sn.get("title") or ""
            pub_at = sn.get("publishedAt") or ""
            if vid and title:
                yt_videos.append((vid, title, pub_at))
        page_token = pl_resp.get("nextPageToken")
        if not page_token:
            break

    if not yt_videos:
        return 0

    existing_yt_ids = {
        r["youtube_id"]
        for r in con.execute("SELECT youtube_id FROM clips WHERE youtube_id IS NOT NULL")
    }
    unlinked = con.execute(
        "SELECT id, title, headline FROM clips WHERE youtube_id IS NULL AND status IN ('uploaded', 'edited')"
    ).fetchall()

    yt_by_key = {_norm_title_key(t): vid for vid, t, _ in yt_videos if vid not in existing_yt_ids}
    linked = 0
    for row in unlinked:
        cand_keys = [k for k in (_norm_title_key(row["title"]), _norm_title_key(row["headline"])) if k]
        matched_vid = None
        for key in cand_keys:
            matched_vid = yt_by_key.get(key)
            if matched_vid:
                break
        if not matched_vid:
            for key in cand_keys:
                for yt_key, vid in yt_by_key.items():
                    if len(yt_key) >= 6 and (key in yt_key or yt_key in key):
                        matched_vid = vid
                        break
                if matched_vid:
                    break
        if matched_vid and matched_vid not in existing_yt_ids:
            con.execute(
                "UPDATE clips SET youtube_id=?, status='uploaded', uploaded_at=COALESCE(uploaded_at, datetime('now')) WHERE id=?",
                (matched_vid, row["id"]),
            )
            existing_yt_ids.add(matched_vid)
            yt_by_key = {k: v for k, v in yt_by_key.items() if v != matched_vid}
            linked += 1
            log.info("チャンネル動画と自動紐付け: clip=%d → https://youtu.be/%s", row["id"], matched_vid)

    # DB内のどのクリップとも一致しなかったチャンネル上の公開動画もアナリティクス対象として自動登録
    for vid, title, pub_at in yt_videos:
        if vid in existing_yt_ids:
            continue
        clean_title = re.sub(r"\s*#shorts\b", "", title, flags=re.IGNORECASE).strip() or title
        v_key = f"yt:{vid}"
        con.execute(
            "INSERT OR IGNORE INTO videos(video_id, playlist_id, title, duration, status) VALUES (?, 'channel', ?, 60.0, 'analyzed')",
            (v_key, clean_title),
        )
        cur = con.execute(
            """INSERT INTO clips(
                   video_id, start_sec, end_sec, hook_start, hook_end,
                   title, headline, status, clip_type, youtube_id, uploaded_at
               ) VALUES (?, 0.0, 60.0, 0.0, 0.0, ?, ?, 'uploaded', 'single', ?, COALESCE(NULLIF(?, ''), datetime('now')))""",
            (v_key, clean_title, clean_title[:32], vid, pub_at),
        )
        existing_yt_ids.add(vid)
        linked += 1
        log.info("チャンネル未登録動画を新規取り込み: clip=%d → https://youtu.be/%s (%s)", cur.lastrowid, vid, clean_title)

    return linked


def fetch_video_statistics(youtube, video_ids: list[str]) -> dict[str, dict[str, int]]:
    """YouTube Data API v3 (videos.list) で再生数・高評価数・コメント数を取得する。"""
    stats: dict[str, dict[str, int]] = {}
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        resp = youtube.videos().list(part="statistics", id=",".join(batch)).execute()
        for item in resp.get("items") or []:
            st = item.get("statistics") or {}
            stats[item["id"]] = {
                "views": int(st.get("viewCount") or 0),
                "likes": int(st.get("likeCount") or 0),
                "comments": int(st.get("commentCount") or 0),
            }
    return stats


def fetch_video_analytics(
    analytics,
    video_ids: list[str],
    days: int = 90,
) -> dict[str, dict[str, float | int]]:
    """YouTube Analytics API v2 で平均視聴時間・平均視聴維持率・登録者増減を取得する。"""
    if not video_ids:
        return {}
    end_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    start_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    result: dict[str, dict[str, float | int]] = {}
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        resp = analytics.reports().query(
            ids="channel==MINE",
            startDate=start_date,
            endDate=end_date,
            metrics="views,averageViewDuration,averageViewPercentage,subscribersGained",
            dimensions="video",
            filters=f"video=={','.join(batch)}",
        ).execute()
        for row in resp.get("rows") or []:
            vid, _views, avg_dur, avg_pct, subs = row
            result[str(vid)] = {
                "avg_view_sec": round(float(avg_dur), 1),
                "avg_view_pct": round(float(avg_pct), 1),
                "subscribers_gained": int(subs),
            }
    return result


def sync_video_stats(cfg: dict[str, Any], con: sqlite3.Connection) -> dict[str, int]:
    """OAuth 認証済み自分のチャンネルから投稿済み動画の再生数・維持率などのアナリティクスを取得して DB を更新する。"""
    youtube = get_service(cfg)
    linked = sync_channel_video_ids(youtube, con, cfg=cfg)
    con.commit()

    rows = con.execute(
        "SELECT id, youtube_id, title FROM clips WHERE youtube_id IS NOT NULL ORDER BY id"
    ).fetchall()
    if not rows:
        log.info("アナリティクス取得対象の動画（youtube_id 紐付け済み）がまだありません")
        return {"linked": linked, "updated": 0}

    yids = list(dict.fromkeys(r["youtube_id"] for r in rows if r["youtube_id"]))
    v_stats = fetch_video_statistics(youtube, yids)

    v_analytics: dict[str, dict[str, float | int]] = {}
    try:
        analytics = get_analytics_service(cfg)
        v_analytics = fetch_video_analytics(analytics, yids)
    except Exception as e:  # noqa: BLE001
        log.warning(
            "YouTube Analytics API の詳細指標取得をスキップしました（再生数等は取得済み）: %s",
            str(e)[:150],
        )

    updated = 0
    for r in rows:
        yid = r["youtube_id"]
        st = v_stats.get(yid, {})
        an = v_analytics.get(yid, {})
        if not st and not an:
            continue
        con.execute(
            """UPDATE clips
               SET views=?, likes=?, comments=?, avg_view_sec=?, avg_view_pct=?,
                   subscribers_gained=?, stats_updated_at=datetime('now')
               WHERE id=?""",
            (
                st.get("views", 0),
                st.get("likes", 0),
                st.get("comments", 0),
                an.get("avg_view_sec"),
                an.get("avg_view_pct"),
                an.get("subscribers_gained", 0),
                r["id"],
            ),
        )
        updated += 1
        pct_str = f", 維持率:{an['avg_view_pct']:.1f}%" if an.get("avg_view_pct") is not None else ""
        log.info(
            "統計更新 clip=%d (%s): 再生 %d / 高評価 %d / コメント %d%s",
            r["id"],
            r["title"],
            st.get("views", 0),
            st.get("likes", 0),
            st.get("comments", 0),
            pct_str,
        )
    con.commit()
    export_video_ledger(cfg, con)
    return {"linked": linked, "updated": updated}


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


def upload_pending(cfg: dict[str, Any], con: sqlite3.Connection, limit: int | None = None) -> None:
    """編集済みクリップを、1日上限内で予約投稿する（upload.enabled=false のときはスキップ）。"""
    if not cfg.get("upload", {}).get("enabled", True):
        log.info("自動投稿オフ(upload.enabled=false)のためアップロードはスキップします（完成動画は 2_未投稿ストック/ に保存済み）")
        export_video_ledger(cfg, con)
        return
    rows = con.execute("SELECT * FROM clips WHERE status='ready' ORDER BY id").fetchall()
    if limit is not None:
        rows = rows[:limit]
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
    export_video_ledger(cfg, con)


def get_status_dirs(cfg: dict[str, Any]) -> tuple[Path, Path, Path]:
    """(2_未投稿ストック, 3_公開済み, 4_ボツ置き場) の3フォルダパスを返し、フォルダを作成する。"""
    p = cfg.get("paths", {})
    draft_dir = resolve_path(p.get("output_dir", "2_未投稿ストック"))
    pub_dir = resolve_path(p.get("published_dir", "3_公開済み"))
    trash_dir = resolve_path(p.get("trash_dir", "4_ボツ置き場"))
    for d in (draft_dir, pub_dir, trash_dir):
        d.mkdir(parents=True, exist_ok=True)
    return draft_dir, pub_dir, trash_dir


def write_clip_post_txt(cfg: dict[str, Any], clip: sqlite3.Row, mp4_path: Path) -> Path:
    """動画ファイル(.mp4)のすぐ隣に、コピペ投稿用の `<動画名>_投稿文.txt` を生成する。"""
    from modules import script_gen

    txt_path = mp4_path.with_name(f"{mp4_path.stem}_投稿文.txt")
    thumb_path = mp4_path.with_name(f"{mp4_path.stem}_サムネ.jpg")
    keys = clip.keys() if hasattr(clip, "keys") else ()
    sub = clip["title_sub"] if ("title_sub" in keys and clip["title_sub"]) else ""
    main = (
        clip["title_main"]
        if ("title_main" in keys and clip["title_main"])
        else (clip["headline"] if "headline" in keys else "")
    )
    head = f"{sub} / {main}".strip(" /") or "-"
    cta = clip["cta_text"] if ("cta_text" in keys and clip["cta_text"]) else "-"
    ann = clip["bottom_comment"] if ("bottom_comment" in keys and clip["bottom_comment"]) else "-"
    score = clip["viral_score"] if "viral_score" in keys else 0
    ctype = clip_type_label(clip["clip_type"] if "clip_type" in keys else None)
    desc = build_description(cfg, clip)

    sdata = script_gen.load_clip_script(clip["script_path"]) if ("script_path" in keys and clip["script_path"]) else None
    tmeta = (sdata or {}).get("thumbnail") if isinstance(sdata, dict) else None
    thumb_lines: list[str] = []
    if thumb_path.exists() or isinstance(tmeta, dict):
        t_name = thumb_path.name if thumb_path.exists() else (tmeta.get("file_name") if isinstance(tmeta, dict) else "")
        if t_name:
            thumb_lines.append(f"画像ファイル: {t_name}")
        if isinstance(tmeta, dict):
            c_top = str(tmeta.get("catch_top") or "").strip()
            c_mid = str(tmeta.get("catch_mid") or "").strip()
            c_main = str(tmeta.get("catch_main") or "").strip()
            if any((c_top, c_mid, c_main)):
                thumb_lines.append(f"3段コピー: {' / '.join(x for x in (c_top, c_mid, c_main) if x)}")
            if tmeta.get("concept"):
                thumb_lines.append(f"狙い: {tmeta['concept']}")
    thumb_block = ("\n【サムネイル】\n" + "\n".join(thumb_lines) + "\n") if thumb_lines else ""

    content = (
        "【タイトル（コピペ用）】\n"
        f"{clip['title']} #Shorts\n\n"
        "【概要欄（コピペ用）】\n"
        f"{desc}\n"
        f"{thumb_block}\n"
        "----------------------------------------\n"
        f"[編集情報メモ]\n"
        f"種別: {ctype} / Clip ID: {clip['id']} / バズスコア: {score}\n"
        f"上部2段タイトル: {head}\n"
        f"冒頭注釈(5秒): {ann}\n"
        f"ラストCTA(3.5秒): {cta}\n"
    )
    txt_path.write_text(content, encoding="utf-8")
    return txt_path


def _move_with_post_txt(src_mp4: Path, dst_dir: Path) -> Path:
    """MP4ファイルとペアの `_投稿文.txt`・`_サムネ.jpg` を一緒に dst_dir へ移動する。"""
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_mp4 = dst_dir / src_mp4.name
    if src_mp4.resolve() != dst_mp4.resolve():
        shutil.move(str(src_mp4), str(dst_mp4))
    for suffix in ("_投稿文.txt", "_サムネ.jpg"):
        src_side = src_mp4.with_name(f"{src_mp4.stem}{suffix}")
        dst_side = dst_dir / src_side.name
        if src_side.exists() and src_side.resolve() != dst_side.resolve():
            shutil.move(str(src_side), str(dst_side))
    return dst_mp4


def sync_status_folders(cfg: dict[str, Any], con: sqlite3.Connection) -> dict[str, list[int]]:
    """エクスプローラー上のフォルダ移動（2_未投稿ストック / 3_公開済み / 4_ボツ置き場）とDB状態を双方向同期する。"""
    draft_dir, pub_dir, trash_dir = get_status_dirs(cfg)
    dir_to_status = {
        draft_dir.resolve(): "edited",
        pub_dir.resolve(): "uploaded",
        trash_dir.resolve(): "trashed",
    }
    status_to_dir = {
        "edited": draft_dir,
        "uploaded": pub_dir,
        "trashed": trash_dir,
    }
    changed: dict[str, list[int]] = {"uploaded": [], "edited": [], "trashed": [], "migrated": []}
    rows = con.execute(
        """SELECT c.id, c.video_id, c.clip_type, c.status, c.viral_score, c.start_sec, c.end_sec,
                  c.title, c.title_sub, c.title_main, c.headline, c.bottom_comment, c.cta_text,
                  c.description, c.emphasis, c.output_path, c.script_path, c.youtube_id, c.publish_at, c.uploaded_at
           FROM clips c WHERE c.output_path IS NOT NULL ORDER BY c.id ASC"""
    ).fetchall()

    for r in rows:
        cid = int(r["id"])
        rec_path = resolve_path(r["output_path"])
        fname = rec_path.name
        st = r["status"]

        if not rec_path.exists():
            # ユーザーがエクスプローラーで別フォルダへドラッグ＆ドロップ移動した場合を検知
            found_mp4: Path | None = None
            found_status: str | None = None
            for folder, folder_st in ((pub_dir, "uploaded"), (trash_dir, "trashed"), (draft_dir, "edited")):
                cand = folder / fname
                if cand.exists():
                    found_mp4 = cand
                    found_status = folder_st
                    break
            if found_mp4 is None or found_status is None:
                continue
            # 元のフォルダに _投稿文.txt・_サムネ.jpg が取り残されていれば新しいフォルダへ一緒に移動
            for suffix in ("_投稿文.txt", "_サムネ.jpg"):
                old_side = rec_path.with_name(f"{rec_path.stem}{suffix}")
                new_side = found_mp4.with_name(f"{found_mp4.stem}{suffix}")
                if old_side.exists() and old_side.resolve() != new_side.resolve():
                    shutil.move(str(old_side), str(new_side))
            if found_status == "uploaded":
                con.execute(
                    "UPDATE clips SET status='uploaded', output_path=?, uploaded_at=COALESCE(uploaded_at, datetime('now')) WHERE id=?",
                    (str(found_mp4), cid),
                )
            else:
                con.execute(
                    "UPDATE clips SET status=?, output_path=? WHERE id=?",
                    (found_status, str(found_mp4), cid),
                )
            if st != found_status and found_status in changed:
                changed[found_status].append(cid)
                log.info("フォルダ移動を検知してステータス同期: clip=%d (%s → %s) [%s]", cid, st, found_status, fname)
            write_clip_post_txt(cfg, r, found_mp4)
        else:
            # 記録されたパスにファイルが存在する場合: DBのstatusに対応するフォルダへ整理・移動（旧output/からの移行やCLI変更後）
            target_dir = status_to_dir.get(st)
            if target_dir is None:
                continue
            if rec_path.parent.resolve() != target_dir.resolve():
                new_mp4 = _move_with_post_txt(rec_path, target_dir)
                con.execute("UPDATE clips SET output_path=? WHERE id=?", (str(new_mp4), cid))
                changed["migrated"].append(cid)
                rec_path = new_mp4
            write_clip_post_txt(cfg, r, rec_path)

    con.commit()
    return changed


def update_clip_publish_state(
    con: sqlite3.Connection,
    target: str,
    published: bool = True,
    state: str | None = None,
    reason: str | None = None,
) -> list[int]:
    """clip_id またはファイル名（部分一致可）を指定して『公開(uploaded)』『下書き(edited)』『ボツ(trashed)』に更新する。"""
    t = target.strip()
    new_st = state if state is not None else ("uploaded" if published else "edited")
    updated: list[int] = []
    if t.isdigit():
        rows = con.execute("SELECT id FROM clips WHERE id=?", (int(t),)).fetchall()
    else:
        name = Path(t).name
        rows = con.execute(
            "SELECT id FROM clips WHERE output_path LIKE ? OR title LIKE ?",
            (f"%{name}%", f"%{Path(name).stem}%"),
        ).fetchall()
    for r in rows:
        cid = int(r["id"])
        if new_st == "uploaded":
            con.execute(
                "UPDATE clips SET status='uploaded', uploaded_at=COALESCE(uploaded_at, datetime('now')) WHERE id=?",
                (cid,),
            )
        elif new_st == "trashed":
            clean_reason = (reason or "").strip() or None
            con.execute(
                "UPDATE clips SET status='trashed', trash_reason=COALESCE(?, trash_reason) WHERE id=?",
                (clean_reason, cid),
            )
        elif new_st == "ready":
            con.execute(
                "UPDATE clips SET status='ready', uploaded_at=NULL, trash_reason=NULL WHERE id=?",
                (cid,),
            )
        else:
            con.execute(
                "UPDATE clips SET status='edited', uploaded_at=NULL, trash_reason=NULL WHERE id=?",
                (cid,),
            )
        updated.append(cid)
    return updated


def export_video_ledger(cfg: dict[str, Any], con: sqlite3.Connection, ledger_path: Path | None = None) -> Path:
    """フォルダ状態を同期した上で、DBの全クリップを『公開済み』『下書き』『未編集』『ボツ』に分けて VIDEOS.md へ書き出す。"""
    if ledger_path is None:
        sync_status_folders(cfg, con)
    out_file = ledger_path or resolve_path(cfg.get("paths", {}).get("ledger", "VIDEOS.md"))
    rows = con.execute(
        """SELECT c.id, c.video_id, c.clip_type, c.status, c.viral_score, c.start_sec, c.end_sec,
                  c.title, c.title_sub, c.title_main, c.headline, c.bottom_comment, c.cta_text,
                  c.description, c.emphasis, c.output_path, c.youtube_id, c.publish_at, c.uploaded_at,
                  c.views, c.likes, c.comments, c.avg_view_sec, c.avg_view_pct,
                  c.subscribers_gained, c.stats_updated_at, c.trash_reason
           FROM clips c ORDER BY c.id ASC"""
    ).fetchall()
    videos_rows = con.execute(
        "SELECT video_id, playlist_id, title, duration, status FROM videos ORDER BY created_at DESC, rowid DESC"
    ).fetchall()

    published_rows = [r for r in rows if r["status"] == "uploaded"]
    draft_rows = [r for r in rows if r["status"] == "edited"]
    planned_rows = [r for r in rows if r["status"] in ("planned", "candidate", "failed")]
    trashed_rows = [r for r in rows if r["status"] == "trashed"]

    def _fname(p: str | None) -> str:
        return Path(p).name if p else "-"

    def _head(r: sqlite3.Row) -> str:
        sub = r["title_sub"] or ""
        main = r["title_main"] or r["headline"] or ""
        return f"{sub} / {main}".strip(" /") or "-"

    lines = [
        "# 動画管理台帳（ステータス別フォルダ連動）",
        "",
        "## 📂 フォルダ構成（エクスプローラーでファイルを移動するだけで自動連動します）",
        "- **`1_ネタ倉庫/`** : 自動収集された海外ヒップホップ元動画 (`.mp4`) ＋ 切り抜き企画シート (`.md`)",
        "- **`2_未投稿ストック/`** : 完成したショート動画 (`.mp4`) ＋ コピペ用 `_投稿文.txt`",
        "- **`3_公開済み/`** : YouTubeに投稿し終わった動画（`2_未投稿ストック/` からここへ移動するだけで公開済みに更新）",
        "- **`4_ボツ置き場/`** : イマイチだった動画（`2_未投稿ストック/` からここへ移動するだけでボツ扱い＆再生成防止）",
        "",
        "基本コマンド:",
        "- 自動ネタ収集〜解析〜動画生成まで一括実行: `python main.py run`",
        "- 投稿済み動画のアナリティクス取得（再生数・維持率）: `python main.py stats`",
        "- フォルダ移動の反映＆台帳を最新化する: `python main.py status`",
        "- コマンドで公開済みに移動する: `python main.py status --publish <IDまたはファイル名>`",
        "- コマンドで未投稿に戻す: `python main.py status --draft <IDまたはファイル名>`",
        "- コマンドでボツ置き場へ移動する: `python main.py status --trash <IDまたはファイル名>`",
        "",
        f"## 🟢 公開済み（Uploaded / Published）: {len(published_rows)} 本 [`3_公開済み/`]",
        "",
        "| ID | 種別 | ファイル名 | タイトル | 再生数 | 維持率 | 高評価 | コメント | YouTube | 公開/記録日時 |",
        "|---:|:---:|---|---|---:|---:|---:|---:|---|---|",
    ]
    for r in published_rows:
        ctype = clip_type_label(r["clip_type"])
        up_at = r["publish_at"] or r["uploaded_at"] or "手動公開済"
        views = f"{int(r['views']):,}" if r["views"] else "-"
        pct = f"{float(r['avg_view_pct']):.1f}%" if r["avg_view_pct"] is not None else "-"
        likes = f"{int(r['likes']):,}" if r["likes"] else "-"
        cmts = f"{int(r['comments']):,}" if r["comments"] else "-"
        yt_link = f"[{r['youtube_id']}](https://youtube.com/shorts/{r['youtube_id']})" if r["youtube_id"] else "-"
        lines.append(
            f"| {r['id']} | {ctype} | `{_fname(r['output_path'])}` | {r['title']} | {views} | {pct} | {likes} | {cmts} | {yt_link} | {up_at} |"
        )
    if not published_rows:
        lines.append("| - | - | なし | - | - | - | - | - | - | - |")

    lines += [
        "",
        f"## 📝 下書き（完成・未公開 / Draft）: {len(draft_rows)} 本 [`2_未投稿ストック/`]",
        "",
        "| ID | 種別 | ファイル名 | タイトル | 上部見出し | スコア | 元動画 |",
        "|---:|:---:|---|---|---|---:|---|",
    ]
    for r in draft_rows:
        ctype = clip_type_label(r["clip_type"])
        lines.append(
            f"| {r['id']} | {ctype} | `{_fname(r['output_path'])}` | {r['title']} | {_head(r)} | {r['viral_score']} | `{r['video_id']}` |"
        )
    if not draft_rows:
        lines.append("| - | - | なし | - | - | - | - |")
    else:
        lines += [
            "",
            "<details>",
            "<summary>📋 手動投稿用コピペ素材（各動画隣の `_投稿文.txt` と同じ内容）を開く</summary>",
            "",
        ]
        for r in draft_rows:
            desc_text = build_description(cfg, r)
            lines += [
                f"### ID {r['id']}: `{_fname(r['output_path'])}`",
                f"- **タイトル**: `{r['title']} #Shorts`",
                f"- **上部2段見出し**: `{_head(r)}` / **CTA**: `{r['cta_text'] or '-'}`",
                "- **概要欄**:",
                "```text",
                desc_text,
                "```",
                "",
            ]
        lines.append("</details>")

    lines += [
        "",
        f"## ⏳ 未編集（作成予定・候補）: {len(planned_rows)} 本",
        "",
        "| ID | 状態 | タイトル | 区間 | スコア | 元動画 |",
        "|---:|:---:|---|---|---:|---|",
    ]
    for r in planned_rows:
        lines.append(
            f"| {r['id']} | `{r['status']}` | {r['title']} | {r['start_sec']:.0f}s〜{r['end_sec']:.0f}s | {r['viral_score']} | `{r['video_id']}` |"
        )
    if not planned_rows:
        lines.append("| - | - | なし | - | - | - |")

    if trashed_rows:
        lines += [
            "",
            f"## 🗑️ ボツ置き場（[`4_ボツ置き場/`]）: {len(trashed_rows)} 本",
            "",
            "| ID | ファイル名 | タイトル | ボツ理由 | 元動画 |",
            "|---:|---|---|---|---|",
        ]
        for r in trashed_rows:
            reason = r["trash_reason"] or "-"
            lines.append(f"| {r['id']} | `{_fname(r['output_path'])}` | {r['title']} | {reason} | `{r['video_id']}` |")

    if videos_rows:
        lines += [
            "",
            f"## 🎧 収集済み元動画ソース一覧（[`1_ネタ倉庫/`]）: {len(videos_rows)} 本",
            "",
            "| video_id | 状態 | 入手経路 | 元動画タイトル | 尺 |",
            "|---|---|---|---|---:|",
        ]
        for v in videos_rows:
            dur_s = f"{int(v['duration'])}s" if v["duration"] else "-"
            lines.append(
                f"| `{v['video_id']}` | `{v['status']}` | `{v['playlist_id']}` | {v['title'] or '-'} | {dur_s} |"
            )

    out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_file
