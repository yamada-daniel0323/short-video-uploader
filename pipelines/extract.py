"""② ネタ抽出（extract.py）：faster-whisper字幕化＋ファクト＆主役クリップ抽出."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from faster_whisper import WhisperModel

from modules import watcher
from modules.config import ffmpeg_bin, load_settings, log, resolve_path, ytdlp_cmd
from pipelines.common_gemini import call_gemini_json

EXTRACT_PROMPT_TEMPLATE = """あなたは海外HIPHOP解説YouTubeショートの構成作家です。
以下の【字幕データ】から、HIPHOPを全く知らない人でも一発で興味を持つ「1つの具体的な事件・異常行動・発言」を特定し、動画の主役となるクリップと周辺事実（ファクト）を抽出してください。
{source_title_line}
【抽出ルール】
1. 1動画＝1テーマ厳守。インタビュー内の無関係な別話題（別のアルバム遅延談や趣味の話など、主テーマのオチを弱める脱線エピソード）を混ぜて事実を水増ししないこと。
2. 経歴・生い立ち・アルバム売上・ヒット曲の羅列は抽出禁止。
3. 動画のハイライトになる「本人の肉声・行動クリップ（5〜10秒程度）」を1〜2箇所特定し、開始・終了秒数と自然な日本語訳を出すこと。
4. ファクト（facts）は5〜7個に絞り、必ず冒頭の異常行動・前提から「フックを回収する決定的なオチ（皮肉な結末・決定的証拠・本人の決め台詞）」までストーリーが1本に繋がる、抽象的な美談ではない**具体的な金額・職業・異常行動（例：元コック、5000ドルの貸し借り等）**・数字・場所・発言のみを客観的に箇条書きすること。
5. 「すごい」「伝説」「衝撃的」「ヤバい」などの感想・形容詞は一切書かないこと。
6. 専門用語（ビーフ、ディス等）が出る場合は、カッコ書きで初心者向けの平易な意味を添えること。

【字幕データ】
{whisper_transcript_with_timestamps}

以下のJSON形式のみで返答してください（clips内のlinesは字幕データの発話区間に合わせて1.5〜3.0秒単位で細かく分け、`ja`は必ず16文字以内の短い1行にすること）:
{{
  "artist": "アーティスト名（日本語表記）",
  "artist_en": "アーティスト名（英語表記）",
  "episode_title": "動画ファイルのタイトルに使える短い日本語タイトル（20〜30文字）",
  "speaker_x_ratio": 0.28,
  "clips": [
    {{
      "clip_id": "clip_1",
      "start_sec": 120.5,
      "end_sec": 128.8,
      "summary_ja": "このクリップで本人が何を言っているかの客観要約",
      "lines": [
        {{
          "rel_s": 0.0,
          "rel_e": 2.2,
          "en": "英語の発言そのまま",
          "ja": "16文字以内の自然な訳"
        }}
      ]
    }}
  ],
  "facts": [
    "具体的な事実1",
    "具体的な事実2"
  ]
}}
"""


def download_source_video(url: str, dst_mp4: Path) -> Path:
    """YouTube動画を720p以下mp4でダウンロードする（既存や1_ネタ倉庫ローカル素材があれば再利用）。"""
    if dst_mp4.exists() and dst_mp4.stat().st_size > 10_000:
        return dst_mp4
    cfg = load_settings()
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    m_vid = re.search(r"v=([A-Za-z0-9_-]{6,})", url)
    if m_vid:
        local_mp4 = watcher.find_local_source_mp4(cfg, m_vid.group(1))
        if local_mp4 is not None and local_mp4.exists() and local_mp4.stat().st_size > 10_000:
            log.info("1_ネタ倉庫のローカル素材を再利用: %s -> %s", local_mp4, dst_mp4)
            shutil.copy2(str(local_mp4), str(dst_mp4))
            return dst_mp4
    cmd = ytdlp_cmd(cfg) + [
        "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b",
        "--merge-output-format", "mp4",
        "--no-playlist",
        "-o", str(dst_mp4),
        url,
    ]
    log.info("元動画ダウンロード中: %s", url)
    subprocess.run(cmd, check=True)
    return dst_mp4


def transcribe_with_whisper(video_path: Path, work_dir: Path, model_size: str = "base") -> list[dict[str, Any]]:
    """動画を16kHzモノラルWAVへ変換し、faster-whisperでタイムスタンプ付きセグメントを抽出する。"""
    cache_json = work_dir / "whisper_segments.json"
    if cache_json.exists():
        return json.loads(cache_json.read_text(encoding="utf-8"))

    cfg = load_settings()
    ff = ffmpeg_bin(cfg)
    wav_16k = work_dir / "audio_16k.wav"
    subprocess.run([
        ff, "-y", "-v", "error", "-i", str(video_path),
        "-vn", "-ar", "16000", "-ac", "1", str(wav_16k),
    ], check=True)

    log.info("Whisper 文字起こし中 (%s)...", model_size)
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(wav_16k), language="en", word_timestamps=False)
    out: list[dict[str, Any]] = []
    for seg in segments:
        txt = (seg.text or "").strip()
        if not txt:
            continue
        out.append({
            "start": round(float(seg.start), 2),
            "end": round(float(seg.end), 2),
            "text": txt,
        })
    cache_json.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def format_transcript(segments: list[dict[str, Any]]) -> str:
    return "\n".join(f"[{s['start']:.2f} -> {s['end']:.2f}] {s['text']}" for s in segments)


def _fetch_source_title(url: str) -> str:
    try:
        cfg = load_settings()
        res = subprocess.run(
            ytdlp_cmd(cfg) + ["--get-title", "--no-playlist", url],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode == 0:
            return res.stdout.strip().splitlines()[0] if res.stdout.strip() else ""
    except Exception:
        pass
    return ""


def run_extract(url: str, job_dir: Path, model_size: str = "base") -> dict[str, Any]:
    job_dir.mkdir(parents=True, exist_ok=True)
    src_mp4 = download_source_video(url, job_dir / "source.mp4")
    segments = transcribe_with_whisper(src_mp4, job_dir, model_size=model_size)
    if not segments:
        raise RuntimeError("Whisper による字幕抽出結果が空でした")

    src_title = _fetch_source_title(url)
    title_line = f"元動画タイトル参考: {src_title}\n" if src_title else ""

    # 長尺動画でもコンテキストに収まるよう先頭〜最大600セグメントに制限
    tx_str = format_transcript(segments[:600])
    prompt = EXTRACT_PROMPT_TEMPLATE.format(
        source_title_line=title_line,
        whisper_transcript_with_timestamps=tx_str,
    )
    facts_data = call_gemini_json(prompt, prefer_pro=True)
    facts_data["source_url"] = url
    facts_data["source_mp4"] = str(src_mp4)

    out_json = job_dir / "facts.json"
    out_json.write_text(json.dumps(facts_data, ensure_ascii=False, indent=2), encoding="utf-8")
    return facts_data


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--job-dir", required=True)
    ap.add_argument("--whisper-model", default="base")
    args = ap.parse_args()
    res = run_extract(args.url, resolve_path(args.job_dir), model_size=args.whisper_model)
    print(json.dumps(res, ensure_ascii=False, indent=2))
