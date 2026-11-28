"""① ネタ探し（scout.py）：監視チャンネルから解説向け1エピソードを選定する。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from modules.config import load_settings, log, resolve_path, ytdlp_cmd
from pipelines.common_gemini import call_gemini_json

DEFAULT_SCOUT_CHANNELS = [
    "https://www.youtube.com/@vladtv/videos",
    "https://www.youtube.com/@BreakfastClubPower1051FM/videos",
    "https://www.youtube.com/@Complex/videos",
    "https://www.youtube.com/@BigBoyTV/videos",
    "https://www.youtube.com/@ClubShayShay/videos",
    "https://www.youtube.com/@Genius/videos",
]

SCOUT_PROMPT_TEMPLATE = """あなたは海外HIPHOP解説YouTubeショートのプロデューサーです。
以下の【動画候補リスト】から、「HIPHOPを知らない日本の視聴者でも思わず手を止める強い1エピソード」になりそうな動画を1〜3本選んでください。

【選定基準】
・具体的な事件、異常な行動、金額、予想外のギャップがタイトルから読み取れること。
・本人の肉声クリップを主役にできること（インタビュー・裏話・検証系）。

【即除外する条件】
・銃撃、殺人、薬物、性的スキャンダルなどYouTubeの制限（NSFW）に引っかかる話題。
・単なる新曲MV、アルバムレビュー、ランキング、雑談。
・以下の【過去に使用済みのテーマ】と被っている話題。

【過去に使用済みのテーマ】
{used_angles_list}

【動画候補リスト】
{video_candidates_json}

以下のJSON形式のみで返答してください:
{{
  "selected": [
    {{
      "video_id": "動画ID",
      "url": "YouTube URL",
      "title": "元タイトル",
      "artist": "主なアーティスト名（英語）",
      "angle_ja": "日本語の1行エピソード切り口",
      "reason": "選定理由"
    }}
  ]
}}
"""


def collect_used_angles(used_file: Path) -> list[str]:
    """過去に使用済みのテーマ（履歴JSON＋出力系フォルダのファイル名）を集める。"""
    angles: list[str] = []
    if used_file.exists():
        try:
            data = json.loads(used_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                angles.extend(str(x) for x in data)
        except Exception:
            pass
    cfg = load_settings()
    for key in ("output_dir", "published_dir", "trash_dir"):
        d = resolve_path(cfg["paths"][key])
        if d.exists():
            for p in d.glob("*.mp4"):
                angles.append(p.stem)
    return sorted(set(angles))


def record_used_angle(angle_label: str, used_file: Path | None = None) -> None:
    p = used_file or resolve_path("work/explainer_used.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    cur: list[str] = []
    if p.exists():
        try:
            cur = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            cur = []
    if angle_label not in cur:
        cur.append(angle_label)
    p.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_channel_candidates(channels: list[str] | None = None, per_channel: int = 12) -> list[dict[str, Any]]:
    """yt-dlp --flat-playlist で各チャンネルの直近動画リストを取得する。"""
    cfg = load_settings()
    ch_list = channels or DEFAULT_SCOUT_CHANNELS
    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for ch in ch_list:
        cmd = ytdlp_cmd(cfg) + [
            "--flat-playlist", "--dump-json",
            "--playlist-end", str(per_channel),
            ch,
        ]
        log.info("チャンネル候補取得中: %s", ch)
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode != 0:
            log.warning("取得失敗 (%s): %s", ch, res.stderr[-400:])
            continue
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            vid = obj.get("id")
            dur = obj.get("duration") or 0
            title = obj.get("title") or ""
            if not vid or vid in seen_ids or not title:
                continue
            if resolve_path(f"work/explainer_jobs/{vid}/qc_report.json").exists():
                continue
            # 90秒未満のショートや60分超の極端な長尺は除外
            if dur and (dur < 90 or dur > 3600):
                continue
            seen_ids.add(vid)
            candidates.append({
                "video_id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": title,
                "duration_sec": dur,
                "view_count": obj.get("view_count"),
                "channel": ch,
            })
    return candidates


def run_scout(
    channels: list[str] | None = None,
    per_channel: int = 12,
    out_json: Path | None = None,
) -> dict[str, Any]:
    used_angles = collect_used_angles(resolve_path("work/explainer_used.json"))
    candidates = fetch_channel_candidates(channels=channels, per_channel=per_channel)
    if not candidates:
        raise RuntimeError("動画候補を取得できませんでした")

    prompt = SCOUT_PROMPT_TEMPLATE.format(
        used_angles_list="\n".join(f"- {a}" for a in used_angles) or "(なし)",
        video_candidates_json=json.dumps(candidates, ensure_ascii=False, indent=2),
    )
    result = call_gemini_json(prompt, prefer_pro=False)
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--per-channel", type=int, default=10)
    ap.add_argument("--out", type=str, default="work/explainer_scout.json")
    args = ap.parse_args()
    res = run_scout(per_channel=args.per_channel, out_json=resolve_path(args.out))
    print(json.dumps(res, ensure_ascii=False, indent=2))
