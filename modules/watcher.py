"""再生リスト監視 ＋ 海外ヒップホップ人気動画・最新ニュース自動発掘（Auto-Discovery）。"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from modules.config import fmt_ts, log, resolve_path, run, with_retry, ytdlp_cmd

# MV・音源のみ・インストなど「トーク／切り抜き向きではない動画」を除外する正規表現
NON_TALK_RE = re.compile(
    r"\b("
    r"official\s+(music\s+)?video|official\s+audio|lyric\s+video|official\s+lyric|"
    r"visualizer|full\s+album|type\s+beat|instrumental|karaoke|audio\s+only|"
    r"live\s+performance\s+vevo|\(audio\)|\[official\s+audio\]|\[official\s+video\]"
    r")\b",
    re.IGNORECASE,
)

# 日本の海外ヒップホップ切り抜きで特に引きが強いアーティスト・番組キーワード
HIPHOP_ARTIST_KEYWORDS: tuple[str, ...] = (
    "eminem", "kanye", "ye", "kendrick", "drake", "50 cent", "snoop", "tyson",
    "tupac", "2pac", "biggie", "notorious b.i.g", "jay-z", "jay z", "nas",
    "lil wayne", "nicki minaj", "travis scott", "future", "21 savage", "metro boomin",
    "j. cole", "j cole", "tyler, the creator", "tyler the creator", "ice cube",
    "dr. dre", "dr dre", "diddy", "rick ross", "gucci mane", "chief keef",
    "playboi carti", "juice wrld", "xxxtentacion", "post malone", "mac miller",
    "method man", "redman", "busta rhymes", "akon", "t-pain", "ludacris", "nelly",
    "t.i.", "cam'ron", "mase", "fat joe", "ja rule", "the game", "meek mill",
    "lil baby", "gunna", "young thug", "kodak black", "nba youngboy", "lil durk",
    "central cee", "ice spice", "cardi b", "megan thee stallion", "doja cat",
    "asap rocky", "a$ap rocky", "kid cudi", "mgk", "machine gun kelly", "soulja boy",
    "charlamagne", "dj vlad", "vladtv", "breakfast club", "hot 97", "drink champs",
    "shannon sharpe", "club shay shay", "letterman", "big boy",
)

# ショート動画でバズりやすいシチュエーション・フック語
BUZZ_SITUATION_KEYWORDS: tuple[str, ...] = (
    "interview", "beef", "diss", "story", "funny", "hilarious", "wild", "crazy",
    "moment", "freestyle", "expose", "truth", "respond", "react", "walked out",
    "walks out", "fight", "argument", "heated", "shocking", "secret", "regret",
    "advice", "top 10", "arrest", "court", "prison", "jail", "million", "billion",
    "grammy", "oscar", "unfiltered", " chaotic", "savage", "roast", "clown",
)


class SelectedVideoItem(BaseModel):
    video_id: str = Field(description="選抜したYouTube動画の video_id")
    reason: str = Field(description="日本のYouTube Shorts（海外ヒップホップ切り抜き）でバズると判断した理由（1文）")


class DiscoverySelectionResult(BaseModel):
    selected: list[SelectedVideoItem]


def parse_dump_json_lines(stdout: str, default_source: str = "") -> list[dict[str, Any]]:
    """yt-dlp --dump-json の標準出力（複数行JSON）をパースする。"""
    entries: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if default_source and "_source_tag" not in item:
            item["_source_tag"] = default_source
        entries.append(item)
    return entries


def fetch_playlist_entries(cfg: dict[str, Any], playlist_id: str) -> list[dict[str, Any]]:
    """yt-dlp のフラット取得で再生リストの動画一覧を得る（APIクォータを消費しない）。"""
    url = f"https://www.youtube.com/playlist?list={playlist_id}"
    res = run(ytdlp_cmd(cfg) + ["--flat-playlist", "--dump-json", url])
    return parse_dump_json_lines(res.stdout, default_source=playlist_id)


def fetch_channel_recent_entries(cfg: dict[str, Any], channel_url: str, limit: int = 8) -> list[dict[str, Any]]:
    """ヒップホップ系メディア/チャンネルの直近動画一覧をフラット取得する。"""
    res = run(
        ytdlp_cmd(cfg) + ["--flat-playlist", "--playlist-end", str(limit), "--dump-json", channel_url],
        check=False,
    )
    if res.returncode != 0:
        log.warning("チャンネル取得スキップ (%s): %s", channel_url, res.stderr.strip()[:120])
        return []
    entries = parse_dump_json_lines(res.stdout, default_source="discover:news")
    for e in entries:
        e["_source_kind"] = "news"
    return entries


def fetch_search_entries(
    cfg: dict[str, Any],
    query: str,
    limit: int = 8,
    source_kind: str = "popular",
) -> list[dict[str, Any]]:
    """YouTube検索（ytsearchN:query）で候補動画一覧をフラット取得する。"""
    res = run(
        ytdlp_cmd(cfg) + ["--flat-playlist", "--dump-json", f"ytsearch{limit}:{query}"],
        check=False,
    )
    if res.returncode != 0:
        log.warning("検索取得スキップ (%s): %s", query, res.stderr.strip()[:120])
        return []
    entries = parse_dump_json_lines(res.stdout, default_source=f"discover:{source_kind}")
    for e in entries:
        e["_source_kind"] = source_kind
        e["_query"] = query
    return entries


def is_eligible_candidate(
    entry: dict[str, Any],
    cfg: dict[str, Any],
    existing_ids: set[str] | None = None,
) -> bool:
    """切り抜き元動画として適格か（未登録・トーク/インタビュー系・尺・再生数）を判定する。"""
    vid = entry.get("id")
    title = (entry.get("title") or "").strip()
    if not vid or not title or len(vid) != 11:
        return False
    if existing_ids and vid in existing_ids:
        return False
    if NON_TALK_RE.search(title):
        return False
    if entry.get("live_status") in ("is_live", "is_upcoming"):
        return False

    dcfg = cfg.get("discovery", {})
    min_dur = float(dcfg.get("min_duration_sec", 120))
    max_dur = float(dcfg.get("max_duration_sec", 3600))
    dur = entry.get("duration")
    if dur is None or not (min_dur <= float(dur) <= max_dur):
        return False

    kind = entry.get("_source_kind", "popular")
    min_views = (
        int(dcfg.get("min_view_count_news", 15000))
        if kind == "news"
        else int(dcfg.get("min_view_count_popular", 100000))
    )
    views = int(entry.get("view_count") or 0)
    if views < min_views:
        return False
    return True


def score_candidate_heuristic(entry: dict[str, Any]) -> float:
    """再生数・アーティスト名・バズシチュエーション語・尺から切り抜き適性スコアを算出する。"""
    title = (entry.get("title") or "").lower()
    desc = (entry.get("description") or "").lower()
    channel = (entry.get("channel") or entry.get("uploader") or entry.get("playlist_uploader") or "").lower()
    text = f"{title} {desc} {channel}"

    views = max(int(entry.get("view_count") or 0), 1)
    # 対数スケール（10万再生=50pt, 100万再生=60pt, 1000万再生=70pt）
    score = math.log10(views) * 10.0

    # アーティスト一致ボーナス
    artist_hits = sum(1 for kw in HIPHOP_ARTIST_KEYWORDS if kw in text)
    score += min(artist_hits * 8.0, 24.0)

    # ゴシップ・ビーフ・爆笑・衝撃などのシチュエーション一致ボーナス
    sit_hits = sum(1 for kw in BUZZ_SITUATION_KEYWORDS if kw in title)
    score += min(sit_hits * 7.0, 28.0)

    # 3分〜25分（180s〜1500s）は話題が凝縮されていて切り抜き効率が最高
    dur = float(entry.get("duration") or 0)
    if 180 <= dur <= 1500:
        score += 8.0

    # 最新ニュース・トレンド枠は鮮度ボーナスを加算して人気枠とバランスよく混ぜる
    if entry.get("_source_kind") == "news":
        score += 10.0

    return round(score, 2)


def select_candidates_with_gemini(
    cfg: dict[str, Any],
    candidates: list[dict[str, Any]],
    max_pick: int,
) -> list[dict[str, Any]]:
    """ヒューリスティック上位候補の中から、Gemini で日本のショートで最もバズる元動画を選抜する。"""
    ranked = sorted(candidates, key=score_candidate_heuristic, reverse=True)
    if len(ranked) <= max_pick:
        return ranked
    dcfg = cfg.get("discovery", {})
    if not dcfg.get("use_gemini_selector", True) or not os.environ.get("GEMINI_API_KEY"):
        return ranked[:max_pick]

    pool = ranked[: min(len(ranked), max(max_pick * 6, 18))]
    by_id = {c["id"]: c for c in pool}
    lines = []
    for idx, c in enumerate(pool, 1):
        kind_label = "最新ニュース/新着" if c.get("_source_kind") == "news" else "鉄板人気/レジェンド"
        ch = c.get("channel") or c.get("uploader") or c.get("playlist_uploader") or "Unknown"
        views = int(c.get("view_count") or 0)
        dur = int(c.get("duration") or 0)
        lines.append(
            f"{idx}. id={c['id']} [{kind_label}] title=\"{c.get('title')}\" "
            f"(channel={ch}, views={views:,}, duration={dur}s, pre_score={score_candidate_heuristic(c)})"
        )

    prompt = (
        "あなたは海外ヒップホップ専門のYouTube Shorts切り抜きプロデューサーです。\n"
        f"以下の候補動画リストから、日本の視聴者向けに日本語字幕付きショート動画にした際、最もバズる（再生数・コメント・視聴維持率が跳ねる）元動画を最大 {max_pick} 本選んでください。\n\n"
        "選抜基準:\n"
        "1. 知名度の高いラッパー（Eminem, Kanye West, Kendrick Lamar, Drake, 50 Cent, Snoop Dogg, Mike Tyson, Tupac等）の衝撃エピソード・爆笑トーク・ビーフ裏話・放送事故・伝説の瞬間。\n"
        "2. 海外ヒップホップの最新トレンド・話題のインタビュー（[最新ニュース/新着]）と、再生数が証明された[鉄板人気/レジェンド]をバランスよく含めること。\n"
        "3. トークやインタビューがメインで、30〜55秒の強い切り抜きが複数本作れそうな動画を優先する。\n\n"
        "候補リスト:\n" + "\n".join(lines)
    )
    try:
        from google import genai
        from google.genai import types

        g = cfg["gemini"]
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        models = [g["model"], g.get("translate_model", "gemini-3.5-flash"), *g.get("fallback_models", ["gemini-3-flash-preview"])]
        res = None
        last_err: Exception | None = None
        for m in dict.fromkeys(models):
            try:
                res = with_retry(
                    lambda m=m: client.models.generate_content(
                        model=m,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=DiscoverySelectionResult,
                            temperature=0.3,
                        ),
                    ),
                    tries=2,
                    base=2.0,
                )
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
        if res is None:
            raise last_err  # type: ignore[misc]
        parsed: DiscoverySelectionResult = (
            res.parsed if res.parsed is not None else DiscoverySelectionResult.model_validate_json(res.text)
        )
        chosen: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in parsed.selected:
            if item.video_id in by_id and item.video_id not in seen:
                cand = by_id[item.video_id]
                cand["_select_reason"] = item.reason
                chosen.append(cand)
                seen.add(item.video_id)
                if len(chosen) >= max_pick:
                    break
        # 足りない分はヒューリスティック上位で補完
        for c in ranked:
            if len(chosen) >= max_pick:
                break
            if c["id"] not in seen:
                chosen.append(c)
                seen.add(c["id"])
        return chosen
    except Exception as e:  # noqa: BLE001
        log.warning("Gemini ネタ選抜フォールバック（ヒューリスティック上位を採用）: %s", str(e)[:120])
        return ranked[:max_pick]


def pick_rotated_slice(items: list[str], count: int, offset: int) -> list[str]:
    """リストから offset 基準で count 件をローテーション取得する。"""
    if not items or count <= 0:
        return []
    n = len(items)
    take = min(count, n)
    return [items[(offset + i) % n] for i in range(take)]


def safe_source_name(text: str, max_len: int = 45) -> str:
    """フォルダ名・ファイル名に使える安全な文字列に変換する。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (text or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._ ")
    return (cleaned[:max_len].rstrip("._ ") or "video")


def get_sources_root(cfg: dict[str, Any]) -> Path:
    """ネタ保存用ルートフォルダ（デフォルト: sources/）を返す。"""
    root = resolve_path(cfg.get("paths", {}).get("sources_dir", "sources"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_source_bundle_dir(cfg: dict[str, Any], video_id: str, title: str | None = None) -> Path:
    """1本の元動画に対応するネタ保存サブフォルダ（sources/<video_id>_<title>/）を返す。"""
    root = get_sources_root(cfg)
    existing = sorted([d for d in root.glob(f"{video_id}*") if d.is_dir()])
    if existing:
        return existing[0]
    folder_name = f"{video_id}_{safe_source_name(title or video_id)}"
    bundle_dir = root / folder_name
    bundle_dir.mkdir(parents=True, exist_ok=True)
    return bundle_dir


def find_local_source_mp4(cfg: dict[str, Any], video_id: str) -> Path | None:
    """sources/<video_id>_*/ 内に保存済みの元動画 .mp4 があればそのパスを返す。"""
    root = get_sources_root(cfg)
    for d in sorted(root.glob(f"{video_id}*")):
        if not d.is_dir():
            continue
        for mp4 in sorted(d.glob("*.mp4")):
            if mp4.stat().st_size > 1024:
                return mp4
    return None


def download_source_mp4(cfg: dict[str, Any], video_id: str, bundle_dir: Path) -> Path | None:
    """元動画の .mp4 本体をネタフォルダへダウンロード保存する（既存ならスキップ）。"""
    existing = find_local_source_mp4(cfg, video_id)
    if existing is not None:
        return existing
    bundle_dir.mkdir(parents=True, exist_ok=True)
    target = bundle_dir / f"{bundle_dir.name}.mp4"
    url = f"https://www.youtube.com/watch?v={video_id}"
    log.info("元動画(.mp4)をネタフォルダへ保存中: %s → %s", video_id, target.relative_to(resolve_path(".")))
    res = run(
        ytdlp_cmd(cfg)
        + [
            "--retries", "3",
            "--fragment-retries", "3",
            "-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
            "--merge-output-format", "mp4",
            "-o", str(bundle_dir / f"{bundle_dir.name}.%(ext)s"),
            url,
        ],
        check=False,
    )
    found = find_local_source_mp4(cfg, video_id)
    if res.returncode != 0 or found is None:
        log.warning("元動画(.mp4)の保存失敗 (%s): %s", video_id, (res.stderr or "")[-200:].strip())
        return None
    log.info("元動画(.mp4)保存完了: %s (%.1f MB)", found.name, found.stat().st_size / (1024 * 1024))
    return found


def write_source_markdown(
    cfg: dict[str, Any],
    con: sqlite3.Connection,
    video_id: str,
    meta: dict[str, Any] | None = None,
) -> Path:
    """元動画のネタ詳細 .md ファイルを生成・更新する（解析後の切り抜き候補一覧も含む）。"""
    row = con.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone()
    title = (meta or {}).get("title") or (row["title"] if row else None) or video_id
    bundle_dir = get_source_bundle_dir(cfg, video_id, title)
    meta_json_path = bundle_dir / "meta.json"

    saved_meta: dict[str, Any] = {}
    if meta_json_path.exists():
        try:
            saved_meta = json.loads(meta_json_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            saved_meta = {}
    if meta:
        for k, v in meta.items():
            if v is not None:
                saved_meta[k] = v
        meta_json_path.write_text(json.dumps(saved_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    dur = (row["duration"] if row and row["duration"] else None) or saved_meta.get("duration")
    playlist_id = (row["playlist_id"] if row else None) or saved_meta.get("_source_tag") or "-"
    status = row["status"] if row else "new"
    channel = (
        saved_meta.get("channel")
        or saved_meta.get("uploader")
        or saved_meta.get("playlist_uploader")
        or "-"
    )
    views = saved_meta.get("view_count")
    views_str = f"{int(views):,} 回" if views is not None else "-"
    reason = saved_meta.get("_select_reason") or (
        f"ヒューリスティックスコア: {score_candidate_heuristic(saved_meta)}" if saved_meta else "-"
    )
    query = saved_meta.get("_query") or "-"
    mp4_file = find_local_source_mp4(cfg, video_id)
    mp4_str = f"`{mp4_file.name}` ({mp4_file.stat().st_size / (1024 * 1024):.1f} MB)" if mp4_file else "未ダウンロード"
    dur_str = f"{int(dur)}秒 ({fmt_ts(float(dur))})" if dur else "-"

    clips = con.execute(
        "SELECT * FROM clips WHERE video_id=? ORDER BY viral_score DESC, start_sec ASC",
        (video_id,),
    ).fetchall()

    lines = [
        f"# 🎧 ネタ詳細: {title}",
        "",
        "## 📌 元動画情報",
        f"- **video_id**: `{video_id}`",
        f"- **YouTube URL**: https://www.youtube.com/watch?v={video_id}",
        f"- **チャンネル**: {channel}",
        f"- **再生数**: {views_str}",
        f"- **動画尺**: {dur_str}",
        f"- **収集枠 / 経路**: `{playlist_id}`" + (f" (検索語: `{query}`)" if query != "-" else ""),
        f"- **選抜理由 / スコア**: {reason}",
        f"- **現在の解析ステータス**: `{status}`",
        f"- **保存済み元動画ファイル**: {mp4_str}",
        "",
    ]

    if saved_meta.get("description"):
        lines += [
            "## 📝 元動画概要（抜粋）",
            f"> {str(saved_meta['description']).strip()}",
            "",
        ]

    lines += [
        f"## ✂️ 抽出された切り抜き企画・候補: {len(clips)} 本",
        "",
    ]
    if not clips:
        lines.append("※まだ字幕解析（`python main.py analyze` または `python main.py run`）が実行されていません。")
    else:
        lines += [
            "| Clip ID | 状態 | スコア | 切り抜き区間 | タイトル | 上部2段見出し | CTA |",
            "|---:|:---:|---:|---|---|---|---|",
        ]
        for c in clips:
            sub = c["title_sub"] or ""
            main = c["title_main"] or c["headline"] or ""
            head_2 = f"{sub} / {main}".strip(" /")
            sec_range = f"{c['start_sec']:.0f}s〜{c['end_sec']:.0f}s ({fmt_ts(c['start_sec'])}〜{fmt_ts(c['end_sec'])})"
            lines.append(
                f"| {c['id']} | `{c['status']}` | **{c['viral_score']}** | {sec_range} | {c['title']} | {head_2} | {c['cta_text'] or '-'} |"
            )
        lines.append("")
        for c in clips:
            sub = c["title_sub"] or ""
            main = c["title_main"] or c["headline"] or ""
            lines += [
                f"### Clip #{c['id']}: {c['title']} (`{c['status']}` / Score: {c['viral_score']})",
                f"- **区間**: `{c['start_sec']:.1f}s 〜 {c['end_sec']:.1f}s` (元動画リンク: https://www.youtube.com/watch?v={video_id}&t={int(c['start_sec'])}s)",
                f"- **上部2段タイトル**: `{sub}` / `{main}`",
                f"- **冒頭注釈 (5秒)**: `{c['bottom_comment'] or 'なし'}`",
                f"- **ラストCTA (3.5秒)**: `{c['cta_text'] or 'なし'}`",
                f"- **BGM検索クエリ**: `{c['bgm_query'] or 'なし'}`",
                f"- **バズ理由**: {c['viral_reason'] or '-'}",
                f"- **概要文**: {c['description'] or '-'}",
                "",
            ]

    md_path = bundle_dir / f"{bundle_dir.name}.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return md_path


def export_sources_index(cfg: dict[str, Any], con: sqlite3.Connection) -> Path:
    """sources/README.md に保存済みネタフォルダ一覧を作成する。"""
    root = get_sources_root(cfg)
    videos = con.execute(
        "SELECT video_id, playlist_id, title, duration, status, created_at FROM videos ORDER BY created_at DESC, rowid DESC"
    ).fetchall()
    lines = [
        "# 📂 収集済みネタ（元動画 .mp4 ＋ ネタ詳細 .md）一覧",
        "",
        "各サブフォルダ内に **元動画ファイル (`.mp4`)** と **ネタ詳細・切り抜き企画シート (`.md`)** がセットで保存されています。",
        "",
        "| video_id | 状態 | 入手枠 | 元動画タイトル | 尺 | 元動画MP4 | 切り抜き候補数 | フォルダ |",
        "|---|---|---|---|---:|:---:|---:|---|",
    ]
    for v in videos:
        vid = v["video_id"]
        bdir = get_source_bundle_dir(cfg, vid, v["title"])
        mp4 = find_local_source_mp4(cfg, vid)
        mp4_badge = f"✅ ({mp4.stat().st_size / (1024 * 1024):.0f}MB)" if mp4 else "⏳ 未DL"
        clip_cnt = con.execute("SELECT COUNT(*) FROM clips WHERE video_id=?", (vid,)).fetchone()[0]
        dur_str = f"{int(v['duration'])}s" if v["duration"] else "-"
        md_name = f"{bdir.name}.md"
        lines.append(
            f"| `{vid}` | `{v['status']}` | `{v['playlist_id']}` | {v['title'] or vid} | {dur_str} | {mp4_badge} | {clip_cnt} 本 | [{bdir.name}](./{bdir.name}/{md_name}) |"
        )
    idx_path = root / "README.md"
    idx_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return idx_path


def save_source_bundle(
    cfg: dict[str, Any],
    con: sqlite3.Connection,
    video_id: str,
    meta: dict[str, Any] | None = None,
    download_video: bool = True,
) -> Path:
    """ネタフォルダ (sources/<video_id>_<title>/) を作成し、元動画 .mp4 と ネタ詳細 .md をセットで保存する。"""
    row = con.execute("SELECT title FROM videos WHERE video_id=?", (video_id,)).fetchone()
    title = (meta or {}).get("title") or (row["title"] if row else None) or video_id
    bundle_dir = get_source_bundle_dir(cfg, video_id, title)
    if download_video and cfg.get("discovery", {}).get("download_source_mp4", True):
        download_source_mp4(cfg, video_id, bundle_dir)
    md_path = write_source_markdown(cfg, con, video_id, meta=meta)
    export_sources_index(cfg, con)
    return md_path


def discover_hiphop_videos(
    cfg: dict[str, Any],
    con: sqlite3.Connection,
    force: bool = False,
) -> list[str]:
    """海外ヒップホップの人気動画＆最新ニュースを自動収集し、厳選した新規動画を videos テーブル＆ sources/ へ保存する。"""
    dcfg = cfg.get("discovery", {})
    if not force and not dcfg.get("enabled", False):
        return []

    min_planned = int(dcfg.get("min_planned_clips", 4))
    new_video_cnt = con.execute("SELECT COUNT(*) FROM videos WHERE status='new'").fetchone()[0]
    planned_clip_cnt = con.execute("SELECT COUNT(*) FROM clips WHERE status='planned'").fetchone()[0]
    estimated_stock = planned_clip_cnt + new_video_cnt * int(cfg["gemini"].get("max_clips_per_video", 3))
    if not force and estimated_stock >= min_planned:
        log.info(
            "自動発掘スキップ: 編集予定ストックが十分にあります (planned=%d, 未解析動画=%d)",
            planned_clip_cnt,
            new_video_cnt,
        )
        return []

    existing_ids = {r[0] for r in con.execute("SELECT video_id FROM videos").fetchall()}
    total_videos = len(existing_ids)

    channels = list(dcfg.get("channels") or [])
    news_queries = list(dcfg.get("news_queries") or [])
    popular_queries = list(dcfg.get("popular_queries") or [])

    ch_per_run = int(dcfg.get("channels_per_run", 3))
    q_per_run = int(dcfg.get("queries_per_run", 4))
    ch_limit = int(dcfg.get("channel_fetch_limit", 8))
    s_limit = int(dcfg.get("search_fetch_limit", 8))

    # 実行ごとに巡回先がローテーションされるよう現在の登録動画数をオフセットにする
    target_channels = pick_rotated_slice(channels, ch_per_run, offset=total_videos)
    n_news_q = max(1, q_per_run // 2) if news_queries else 0
    n_pop_q = max(1, q_per_run - n_news_q) if popular_queries else 0
    target_news_q = pick_rotated_slice(news_queries, n_news_q, offset=total_videos)
    target_pop_q = pick_rotated_slice(popular_queries, n_pop_q, offset=total_videos * 2)

    log.info(
        "海外ヒップホップ自動ネタ収集を開始: チャンネル=%d件, 最新トレンド検索=%d件, 人気鉄板検索=%d件",
        len(target_channels),
        len(target_news_q),
        len(target_pop_q),
    )

    raw_entries: list[dict[str, Any]] = []
    for ch_url in target_channels:
        raw_entries.extend(fetch_channel_recent_entries(cfg, ch_url, limit=ch_limit))
    for q in target_news_q:
        raw_entries.extend(fetch_search_entries(cfg, q, limit=s_limit, source_kind="news"))
    for q in target_pop_q:
        raw_entries.extend(fetch_search_entries(cfg, q, limit=s_limit, source_kind="popular"))

    # 重複除外＆適格フィルタ
    candidates_by_id: dict[str, dict[str, Any]] = {}
    for e in raw_entries:
        vid = e.get("id")
        if vid and vid not in candidates_by_id and is_eligible_candidate(e, cfg, existing_ids):
            candidates_by_id[vid] = e

    candidates = list(candidates_by_id.values())
    if not candidates:
        log.info("自動発掘: 条件を満たす新規候補が見つかりませんでした")
        return []

    max_new = int(dcfg.get("max_new_videos_per_run", 3))
    selected = select_candidates_with_gemini(cfg, candidates, max_pick=max_new)

    added_ids: list[str] = []
    for c in selected:
        vid = c["id"]
        src_tag = c.get("_source_tag") or f"discover:{c.get('_source_kind', 'popular')}"
        title = c.get("title") or vid
        dur = c.get("duration")
        cur = con.execute(
            "INSERT OR IGNORE INTO videos(video_id, playlist_id, title, duration) VALUES (?,?,?,?)",
            (vid, src_tag, title, dur),
        )
        if cur.rowcount:
            added_ids.append(vid)
            views = int(c.get("view_count") or 0)
            reason = c.get("_select_reason") or f"score={score_candidate_heuristic(c)}"
            log.info("ネタ自動登録 [%s] %s (再生数:%s, 尺:%ss) - %s", vid, title, f"{views:,}", dur, reason)
            con.commit()
            save_source_bundle(cfg, con, vid, meta=c, download_video=True)

    return added_ids


def extract_video_id(url_or_id: str) -> str:
    """YouTube URL または 11文字の video_id から video_id を抽出する。"""
    s = url_or_id.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", s)
    if m:
        return m.group(1)
    raise ValueError(f"有効な YouTube URL または video_id ではありません: {url_or_id}")


def add_video_manual(cfg: dict[str, Any], con: sqlite3.Connection, url_or_id: str) -> str:
    """単発の YouTube URL または video_id をメタデータ取得して videos テーブル＆ sources/ へ追加する。"""
    vid = extract_video_id(url_or_id)
    res = run(
        ytdlp_cmd(cfg) + ["--skip-download", "--dump-json", f"https://www.youtube.com/watch?v={vid}"],
        check=False,
    )
    title, dur, info = vid, None, {}
    if res.returncode == 0 and res.stdout.strip():
        info = json.loads(res.stdout.splitlines()[0])
        title = info.get("title") or vid
        dur = info.get("duration")
    con.execute(
        "INSERT OR IGNORE INTO videos(video_id, playlist_id, title, duration) VALUES (?,?,?,?)",
        (vid, "manual", title, dur),
    )
    con.commit()
    save_source_bundle(cfg, con, vid, meta=info, download_video=True)
    log.info("動画を追加しました: [%s] %s", vid, title)
    return vid


def watch(cfg: dict[str, Any], con: sqlite3.Connection, force_discover: bool = False) -> list[str]:
    """再生リストの新着確認 ＋ 海外ヒップホップ自動発掘を行い、新規 video_id のリストを返す。"""
    new_ids: list[str] = []
    for pl in (cfg.get("playlists") or []):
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
                con.commit()
                save_source_bundle(cfg, con, vid, meta=e, download_video=True)

    discovered = discover_hiphop_videos(cfg, con, force=force_discover)
    new_ids.extend(discovered)
    log.info("新着動画合計: %d 件 (再生リスト=%d, 自動発掘=%d)", len(new_ids), len(new_ids) - len(discovered), len(discovered))
    return new_ids
