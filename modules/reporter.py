"""分析部：公開済み動画ごとの実績（再生数・高評価率・維持率・投稿時間帯・構成要素）を分析し REPORT.md を生成する。"""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from modules.config import log, resolve_path, with_retry


class ClipAnalysisItem(BaseModel):
    clip_id: int = Field(description="クリップID")
    verdict: str = Field(description="一言評価（例: '第2波バズ達成', '第1波テスト配信で停止', '初動インプレッション不足'）")
    cause_analysis: str = Field(description="なぜこの視聴回数・結果になったのかの具体的な原因分析（2〜4文、数値・時間帯・フック有無・タイトルを根拠にする）")
    next_action: str = Field(description="この動画や次の同系動画で取るべき具体的な改善アクション（1〜2文）")


class DetailedReportResult(BaseModel):
    overall_summary: str = Field(description="チャンネル全体の総評（3〜4文）")
    clip_analyses: list[ClipAnalysisItem]


def parse_iso8601_duration(dur: str | None) -> int | None:
    """YouTube API の ISO8601 尺（例: 'PT1M28S', 'PT55S'）を秒数に変換する。"""
    if not dur:
        return None
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", dur.strip())
    if not m:
        return None
    h, mins, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mins * 60 + s


def to_jst_info(iso_utc: str | None, now: datetime | None = None) -> tuple[str, int | None, float | None]:
    """UTC ISO8601 文字列から (JST表示文字列, JST時(0-23), 経過時間hours) を返す。"""
    if not iso_utc:
        return "-", None, None
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
    except ValueError:
        return iso_utc, None, None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    jst = dt.astimezone(ZoneInfo("Asia/Tokyo"))
    ref = now or datetime.now(timezone.utc)
    elapsed_h = round((ref - dt).total_seconds() / 3600.0, 1)
    return jst.strftime("%Y-%m-%d %H:%M JST"), jst.hour, elapsed_h


def classify_stage(views: int, privacy: str) -> str:
    """視聴回数と公開状態から Shorts アルゴリズム上の到達フェーズを判定する。"""
    if privacy != "public":
        return "公開待ち（予約/非公開）"
    if views >= 10000:
        return "🟢 バズ波到達（1万再生超）"
    if views >= 1000:
        return "🟡 第1波突破（1,000再生超）"
    if views >= 30:
        return "🟠 テスト配信で停止（50〜100再生帯）"
    return "🔴 初動インプレッション不足"


def diagnose_clip(item: dict[str, Any]) -> tuple[list[str], list[str]]:
    """1本の動画データから (強み/伸びた要因, 弱み/改善すべき要因) を診断する。"""
    pros: list[str] = []
    cons: list[str] = []

    views = int(item.get("views") or 0)
    likes = int(item.get("likes") or 0)
    like_rate = (likes / views * 100.0) if views > 0 else 0.0
    avg_pct = item.get("avg_view_pct")
    hour_jst = item.get("hour_jst")
    elapsed_h = item.get("elapsed_h")
    dur_sec = item.get("dur_sec")
    has_hook = bool(item.get("has_hook"))
    yt_title = str(item.get("yt_title") or item.get("title") or "")
    db_title = str(item.get("title") or "")
    tags = item.get("tags") or []

    if views >= 10000:
        pros.append(f"バズ波到達（{views:,}再生）")
    elif views >= 1000:
        pros.append(f"初動テスト突破（{views:,}再生）")

    if views >= 100 and like_rate >= 1.0:
        pros.append(f"高評価率が高い（{like_rate:.2f}%）")
    elif views >= 500 and like_rate < 0.6:
        cons.append(f"再生数に対して高評価率が低め（{like_rate:.2f}%）")
    elif 30 <= views < 500 and likes == 0:
        cons.append("テスト配信中に高評価・コメントが0件（エンゲージメント不足）")

    if avg_pct is not None:
        if avg_pct >= 90.0:
            pros.append(f"視聴維持率が非常に高い（{avg_pct:.1f}%）")
        elif avg_pct < 65.0:
            cons.append(f"視聴維持率が低下（{avg_pct:.1f}%：冒頭離脱または中盤ダレ）")

    if has_hook:
        pros.append("冒頭フック先出しあり")
    else:
        cons.append("冒頭フック先出しなし（最初の1〜2秒の引きが弱い可能性）")

    if hour_jst is not None:
        if hour_jst in (7, 8, 12, 18, 19, 20, 21, 22, 23):
            pros.append(f"好時間帯に公開（{hour_jst:02d}時台）")
        elif 0 <= hour_jst <= 5:
            cons.append(f"深夜帯に公開（{hour_jst:02d}時台：日本の初動インプレッションが伸びにくい）")
        elif 13 <= hour_jst <= 16:
            cons.append(f"昼下がり帯に公開（{hour_jst:02d}時台：夕方〜夜帯に比べ初動が弱め）")

    if dur_sec is not None and dur_sec < 22:
        cons.append(f"尺が短い（{dur_sec}秒：文脈やオチの余韻が不足しやすい）")

    if db_title and yt_title and len(yt_title) < len(db_title) and db_title.endswith(yt_title):
        cons.append(f"YouTubeタイトル先頭欠け（『{yt_title}』← 正:『{db_title}』）")
    if yt_title.startswith("レイク"):
        cons.append("タイトル誤字（『ドレイク』の先頭『ド』が欠落）")
    if any(w in yt_title for w in ("大物ラッパー", "人気ラッパー", "あるラッパー")):
        cons.append("タイトルが抽象的（具体的なラッパー名を入れた方が検索・クリックが伸びる）")

    if not tags:
        cons.append("YouTubeタグ未設定（関連動画・検索の補助シグナルなし）")

    if elapsed_h is not None and 0 <= elapsed_h < 6 and item.get("privacy") == "public":
        cons.append(f"公開から日が浅い（約{elapsed_h:.1f}時間経過：初動判定中）")

    return pros, cons


def build_fallback_clip_analysis(it: dict[str, Any]) -> ClipAnalysisItem:
    """Gemini 未使用時やエラー時のルールベース個別診断を生成する。"""
    views = it["views"]
    stage = classify_stage(views, it["privacy"])
    pros = it["pros"]
    cons = it["cons"]
    parts = []
    if pros:
        parts.append("【プラス要因】" + "、".join(pros) + "。")
    if cons:
        parts.append("【マイナス要因】" + "、".join(cons) + "。")
    if not parts:
        parts.append("公開直後またはデータ収集中です。")
    action = (
        cons[0] + " の解消を優先してください。"
        if cons
        else "この時間帯・フック構成を継続してください。"
    )
    return ClipAnalysisItem(
        clip_id=it["id"],
        verdict=stage,
        cause_analysis=" ".join(parts),
        next_action=action,
    )


def build_gemini_detailed_analyses(
    cfg: dict[str, Any],
    items: list[dict[str, Any]],
) -> DetailedReportResult | None:
    """Gemini Structured Outputs で公開動画1本ごとの個別原因分析と全体総評を生成する。"""
    if not os.environ.get("GEMINI_API_KEY") or not items:
        return None
    lines = []
    for it in items:
        lines.append(
            f"- clip_id={it['id']} | 公開状態={it['privacy']} | 到達フェーズ={classify_stage(it['views'], it['privacy'])} | "
            f"公開={it['jst_str']} (経過{it['elapsed_h']}h) | 尺={it['dur_sec']}s | "
            f"再生={it['views']:,} | 高評価={it['likes']} (率{it['like_rate']:.2f}%) | コメント={it['comments']} | "
            f"維持率={it['avg_view_pct'] if it['avg_view_pct'] is not None else '集計待ち'} | "
            f"冒頭フック先出し={it['has_hook']} | 上部2段='{it['title_sub']} / {it['title_main']}' | "
            f"YTタイトル='{it['yt_title']}' (DB原題='{it['title']}') | CTA='{it['cta_text']}' | タグ数={len(it.get('tags') or [])}"
        )
    prompt = (
        "あなたはYouTube Shorts（海外ヒップホップ切り抜きチャンネル『hiphopチャート』）専属のデータアナリストです。\n"
        "以下の各動画の実績データをもとに、**すべての動画（clip_idごと）** について以下を分析してください：\n"
        "1. `verdict`: 視聴回数と状態に応じた一言判定（例: 'バズ波到達（1.5万再生）', '第1波テスト配信で停止', '予約公開待ち'）\n"
        "2. `cause_analysis`: なぜその視聴回数・結果になったのかの具体的な原因分析（2〜4文）。\n"
        "   - 必ず実際の数値（再生数・高評価率・尺・公開時刻JST・フック有無・タイトルの具体性や誤字）を根拠にすること。\n"
        "   - `公開状態=private` の動画は「予約公開待ち」であり、ボツ扱いと誤認しないこと。\n"
        "3. `next_action`: その動画や次回以降の同系動画で取るべき具体的な改善アクション（1〜2文）。\n\n"
        "動画一覧:\n" + "\n".join(lines)
    )
    try:
        from google import genai
        from google.genai import types

        g = cfg["gemini"]
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        models = [g["model"], g.get("translate_model", "gemini-3.5-flash"), *g.get("fallback_models", ["gemini-3-flash-preview"])]
        for m in dict.fromkeys(models):
            try:
                res = with_retry(
                    lambda m=m: client.models.generate_content(
                        model=m,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=DetailedReportResult,
                            temperature=0.3,
                        ),
                    ),
                    tries=2,
                    base=2.0,
                )
                return res.parsed if res.parsed is not None else DetailedReportResult.model_validate_json(res.text)
            except Exception as e:  # noqa: BLE001
                log.debug("レポート生成モデル %s スキップ: %s", m, str(e)[:80])
        return None
    except Exception as e:  # noqa: BLE001
        log.debug("Gemini 詳細レポート生成をスキップ: %s", str(e)[:100])
        return None


def generate_report(
    cfg: dict[str, Any],
    con: sqlite3.Connection,
    fetch_yt_details: bool = True,
    use_gemini: bool = False,
    out_path: Path | None = None,
) -> Path:
    """公開済み・予約済み動画のパフォーマンスを分析し、動画ごとの個別原因レポート付き REPORT.md を出力する。"""
    rows = con.execute(
        """SELECT id, video_id, status, viral_score, start_sec, end_sec, hook_start, hook_end,
                  title, headline, title_sub, title_main, bottom_comment, cta_text,
                  palette_idx, zoom_idx, youtube_id, publish_at, uploaded_at,
                  views, likes, comments, avg_view_sec, avg_view_pct, subscribers_gained
           FROM clips WHERE youtube_id IS NOT NULL OR status='uploaded'
           ORDER BY views DESC, id ASC"""
    ).fetchall()

    yt_meta: dict[str, dict[str, Any]] = {}
    if fetch_yt_details:
        yids = [r["youtube_id"] for r in rows if r["youtube_id"]]
        if yids:
            try:
                from modules.uploader import get_service

                yt = get_service(cfg)
                for i in range(0, len(yids), 50):
                    resp = yt.videos().list(
                        part="snippet,contentDetails,status,statistics",
                        id=",".join(yids[i : i + 50]),
                    ).execute()
                    for x in resp.get('items') or []:
                        yt_meta[x["id"]] = x
            except Exception as e:  # noqa: BLE001
                log.warning("YouTube詳細メタデータ取得スキップ（DB値で分析）: %s", str(e)[:120])

    now = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    for r in rows:
        yid = r["youtube_id"]
        xm = yt_meta.get(yid, {}) if yid else {}
        sn = xm.get("snippet") or {}
        st = xm.get("status") or {}
        cd = xm.get("contentDetails") or {}
        yst = xm.get("statistics") or {}

        privacy = st.get("privacyStatus") or ("private" if r["publish_at"] else "public")
        iso_time = st.get("publishAt") or sn.get("publishedAt") or r["publish_at"] or r["uploaded_at"]
        jst_str, hour_jst, elapsed_h = to_jst_info(iso_time, now=now)
        dur_sec = parse_iso8601_duration(cd.get("duration")) or int(round(r["end_sec"] - r["start_sec"]))
        views = int(yst.get("viewCount")) if "viewCount" in yst else int(r["views"] or 0)
        likes = int(yst.get("likeCount")) if "likeCount" in yst else int(r["likes"] or 0)
        comments = int(yst.get("commentCount")) if "commentCount" in yst else int(r["comments"] or 0)
        has_hook = abs(float(r["hook_end"]) - float(r["hook_start"])) >= 0.5

        item = {
            "id": int(r["id"]),
            "youtube_id": yid,
            "title": r["title"],
            "yt_title": sn.get("title") or r["title"],
            "title_sub": r["title_sub"] or "",
            "title_main": r["title_main"] or r["headline"] or "",
            "bottom_comment": r["bottom_comment"] or "-",
            "cta_text": r["cta_text"] or "-",
            "privacy": privacy,
            "jst_str": jst_str,
            "hour_jst": hour_jst,
            "elapsed_h": elapsed_h,
            "dur_sec": dur_sec,
            "views": views,
            "likes": likes,
            "comments": comments,
            "like_rate": (likes / views * 100.0) if views > 0 else 0.0,
            "avg_view_pct": r["avg_view_pct"],
            "avg_view_sec": r["avg_view_sec"],
            "has_hook": has_hook,
            "tags": sn.get("tags") or [],
            "viral_score": int(r["viral_score"] or 0),
        }
        pros, cons = diagnose_clip(item)
        item["pros"] = pros
        item["cons"] = cons
        items.append(item)

    public_items = sorted([it for it in items if it["privacy"] == "public"], key=lambda x: x["views"], reverse=True)
    scheduled_items = [it for it in items if it["privacy"] != "public"]

    ai_detail = build_gemini_detailed_analyses(cfg, items) if use_gemini else None
    ai_by_id = {c.clip_id: c for c in ai_detail.clip_analyses} if ai_detail else {}

    total_views = sum(it["views"] for it in public_items)
    total_likes = sum(it["likes"] for it in public_items)
    total_cmts = sum(it["comments"] for it in public_items)

    lines = [
        "# 📊 YouTube Shorts パフォーマンス分析レポート",
        "",
        f"- **生成日時**: {datetime.now(ZoneInfo('Asia/Tokyo')).strftime('%Y-%m-%d %H:%M JST')}",
        f"- **公開済み分析対象**: {len(public_items)} 本（累計再生 **{total_views:,}** 回 / 高評価 **{total_likes:,}** / コメント **{total_cmts:,}**）",
        f"- **予約・公開待ち**: {len(scheduled_items)} 本",
    ]
    if ai_detail and ai_detail.overall_summary:
        lines += ["", f"> **総評**: {ai_detail.overall_summary}"]

    lines += [
        "",
        "## 1. 公開済み動画の比較一覧（再生数順）",
        "",
        "| ID | YouTubeタイトル | 再生数 | 高評価 (率) | 維持率 | 尺 | 公開時刻 (JST) | フック | フェーズ |",
        "|---:|---|---:|---:|---:|---:|---|:---:|---|",
    ]

    for it in public_items:
        lr = f"{it['likes']:,} ({it['like_rate']:.2f}%)" if it["views"] > 0 else "0"
        pct = f"{it['avg_view_pct']:.1f}%" if it["avg_view_pct"] is not None else "集計待ち"
        hk = "あり" if it["has_hook"] else "なし"
        stage = classify_stage(it["views"], it["privacy"])
        lines.append(
            f"| {it['id']} | {it['yt_title']} | **{it['views']:,}** | {lr} | {pct} | {it['dur_sec']}s | {it['jst_str']} | {hk} | {stage} |"
        )
    if not public_items:
        lines.append("| - | 公開済み動画がまだありません | - | - | - | - | - | - | - |")

    # 2. 公開動画ごとの個別詳細カルテ
    lines += [
        "",
        "## 2. 公開動画ごとの個別レポート（なぜ伸びたか・なぜ伸びなかったか）",
        "",
    ]
    for it in public_items:
        an = ai_by_id.get(it["id"]) or build_fallback_clip_analysis(it)
        yt_url = f"https://www.youtube.com/shorts/{it['youtube_id']}" if it["youtube_id"] else "-"
        pct_str = f"{it['avg_view_pct']:.1f}% (平均 {it['avg_view_sec']:.1f}秒)" if it["avg_view_pct"] is not None and it["avg_view_sec"] is not None else "集計待ち（公開1〜2日後に反映）"
        head_2 = f"{it['title_sub']} / {it['title_main']}".strip(" /") or "-"
        lines += [
            f"### 🎬 ID {it['id']}: {it['yt_title']}（**{it['views']:,} 回再生**）",
            f"- **到達フェーズ**: {an.verdict}",
            f"- **URL**: {yt_url}",
            f"- **実績データ**: 再生 **{it['views']:,}** 回 / 高評価 **{it['likes']:,}** ({it['like_rate']:.2f}%) / コメント **{it['comments']:,}** / 維持率: {pct_str}",
            f"- **公開日時・尺**: `{it['jst_str']}` / 尺 `{it['dur_sec']}秒` / 冒頭フック先出し: `{'あり' if it['has_hook'] else 'なし'}` / タグ数: `{len(it['tags'])}`",
            f"- **上部見出し / CTA**: `{head_2}` / `{it['cta_text']}`",
            f"- **原因分析**: {an.cause_analysis}",
            f"- **改善アクション**: {an.next_action}",
            "",
        ]

    if scheduled_items:
        lines += [
            "## 3. 公開待ち（予約/非公開）動画の事前チェック",
            "",
        ]
        for s in scheduled_items:
            an = ai_by_id.get(s["id"]) or build_fallback_clip_analysis(s)
            lines += [
                f"### ⏳ ID {s['id']}: {s['yt_title']}（公開予定: `{s['jst_str']}`）",
                f"- **構成**: 尺 `{s['dur_sec']}秒` / 冒頭フック先出し: `{'あり' if s['has_hook'] else 'なし'}` / タグ数: `{len(s['tags'])}`",
                f"- **事前診断**: {an.cause_analysis}",
                f"- **公開前の推奨修正**: {an.next_action}",
                "",
            ]

    trashed_rows = con.execute(
        "SELECT id, title, trash_reason, video_id FROM clips WHERE status='trashed' ORDER BY id DESC"
    ).fetchall()
    if trashed_rows:
        lines += [
            "## 🗑️ ボツ動画とボツ理由（企画・編集の振り返り）",
            "",
            "| ID | タイトル | ボツ理由 | 元動画 |",
            "|---:|---|---|---|",
        ]
        for tr in trashed_rows:
            lines.append(f"| {tr['id']} | {tr['title']} | {tr['trash_reason'] or '理由未記録'} | `{tr['video_id']}` |")
        lines.append("")

    report_file = out_path or resolve_path(cfg.get("paths", {}).get("report", "REPORT.md"))
    report_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_file


def parse_report_markdown_cards(md_text: str) -> tuple[str, dict[int, dict[str, str]]]:
    """REPORT.md から総評と clip_id ごとの (verdict, cause_analysis, next_action, yt_title, jst_str) を抽出する。"""
    summary_m = re.search(r"^>\s*\*\*総評\*\*:\s*(.+)$", md_text, flags=re.MULTILINE)
    summary = summary_m.group(1).strip() if summary_m else ""
    cards: dict[int, dict[str, str]] = {}
    blocks = re.split(r"(?=^###\s+(?:🎬|⏳)\s+ID\s+\d+:)", md_text, flags=re.MULTILINE)
    for b in blocks:
        hm = re.match(r"^###\s+(?:🎬|⏳)\s+ID\s+(\d+):\s*(.+?)(?:（.*）)?\s*$", b, flags=re.MULTILINE)
        if not hm:
            continue
        cid = int(hm.group(1))
        yt_title = hm.group(2).strip()
        verdict = (re.search(r"-\s*\*\*到達フェーズ\*\*:\s*(.+)", b) or [None, ""])[1].strip()
        cause = (re.search(r"-\s*\*\*(?:原因分析|事前診断)\*\*:\s*(.+)", b) or [None, ""])[1].strip()
        action = (re.search(r"-\s*\*\*(?:改善アクション|公開前の推奨修正)\*\*:\s*(.+)", b) or [None, ""])[1].strip()
        jst = (re.search(r"(?:公開日時・尺|公開予定):\s*`([^`]+)`", b) or [None, ""])[1].strip()
        cards[cid] = {
            "yt_title": yt_title,
            "verdict": verdict,
            "cause_analysis": cause,
            "next_action": action,
            "jst_str": jst,
        }
    return summary, cards


def collect_report_cards(cfg: dict[str, Any], con: sqlite3.Connection) -> dict[str, Any]:
    """UI STEP3 表示用の構造化分析データを返す（REPORT.md のAI分析文もマージ）。"""
    rep_path = resolve_path(cfg.get("paths", {}).get("report", "REPORT.md"))
    md_text = rep_path.read_text(encoding="utf-8") if rep_path.exists() else ""
    overall_summary, parsed_cards = parse_report_markdown_cards(md_text)

    rows = con.execute(
        """SELECT id, video_id, status, viral_score, start_sec, end_sec, hook_start, hook_end,
                  title, headline, title_sub, title_main, cta_text, youtube_id, publish_at, uploaded_at,
                  views, likes, comments, avg_view_sec, avg_view_pct
           FROM clips WHERE youtube_id IS NOT NULL OR status='uploaded'
           ORDER BY views DESC, id ASC"""
    ).fetchall()

    now = datetime.now(timezone.utc)
    cards: list[dict[str, Any]] = []
    for r in rows:
        cid = int(r["id"])
        p = parsed_cards.get(cid, {})
        views = int(r["views"] or 0)
        likes = int(r["likes"] or 0)
        comments = int(r["comments"] or 0)
        privacy = "private" if r["publish_at"] and not r["views"] else "public"
        iso_time = r["publish_at"] or r["uploaded_at"]
        jst_str, hour_jst, elapsed_h = to_jst_info(iso_time, now=now)
        if p.get("jst_str"):
            jst_str = p["jst_str"]
        dur_sec = int(round(float(r["end_sec"]) - float(r["start_sec"])))
        has_hook = abs(float(r["hook_end"]) - float(r["hook_start"])) >= 0.5
        item = {
            "id": cid,
            "youtube_id": r["youtube_id"] or "",
            "title": r["title"],
            "yt_title": p.get("yt_title") or r["title"],
            "privacy": privacy,
            "jst_str": jst_str,
            "hour_jst": hour_jst,
            "elapsed_h": elapsed_h,
            "dur_sec": dur_sec,
            "views": views,
            "likes": likes,
            "comments": comments,
            "like_rate": round(likes / views * 100.0, 2) if views > 0 else 0.0,
            "avg_view_pct": r["avg_view_pct"],
            "avg_view_sec": r["avg_view_sec"],
            "has_hook": has_hook,
            "tags": [],
        }
        pros, cons = diagnose_clip(item)
        item["pros"] = pros
        item["cons"] = cons
        fb = build_fallback_clip_analysis(item)
        item["verdict"] = p.get("verdict") or fb.verdict
        item["cause_analysis"] = p.get("cause_analysis") or fb.cause_analysis
        item["next_action"] = p.get("next_action") or fb.next_action
        item["stage"] = classify_stage(views, privacy)
        cards.append(item)

    return {
        "overall_summary": overall_summary,
        "cards": cards,
        "report_md": md_text,
    }
