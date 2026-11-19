"""字幕の先行取得と Gemini による切り抜きプラン（フック・本編・強調語）抽出。"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from modules.config import fmt_ts, log, resolve_path, run, with_retry, ytdlp_cmd


class ClipPlan(BaseModel):
    """Gemini Structured Outputs のスキーマ（1クリップ分）。"""

    start_sec: float = Field(description="本編の開始秒")
    end_sec: float = Field(description="本編の終了秒（60〜150秒の長さ）")
    hook_start_sec: float = Field(description="クライマックス2秒間の開始秒（本編内の最も盛り上がる瞬間）")
    viral_score: int = Field(description="バズる可能性の自己評価スコア（1〜100）", ge=1, le=100)
    viral_reason: str = Field(description="この区間がバズる理由（フックの強さ・意外性・コメントを誘う要素など1文）")
    title: str = Field(description="日本語の動画タイトル（40字以内、末尾に #Shorts は付けない）")
    headline: str = Field(description="日本語の上部見出しバー用の短いキャッチ（最大16字）")
    bottom_comment: str = Field(description="動画下部に常時表示する一言ツッコミ・解説コメント（日本語、12〜24字、視聴者が共感・反応したくなる一言）")
    bgm_query: str = Field(description="登場するラッパー/人物の代表曲インストBGMの英語検索クエリ（例: 'Kanye West Flashing Lights instrumental'。ラップ歌唱自体がメインなら空文字''）")
    emphasis_words: list[str] = Field(description="日本語字幕で強調する語（本編を日本語訳したときに出てくる短い語、5〜12個）")
    description: str = Field(description="日本語の、この切り抜き固有の概要文（2〜3文、内容の要点と見どころ）")


class AnalysisResult(BaseModel):
    clips: list[ClipPlan]


# --- 字幕取得 -----------------------------------------------------------


def fetch_transcript(cfg: dict[str, Any], video_id: str) -> list[tuple[float, float, str]]:
    """yt-dlp で字幕（json3）のみ先行取得し (開始, 終了, テキスト) のリストを返す。"""
    out_dir = resolve_path(cfg["paths"]["work_dir"]) / "subs"
    out_dir.mkdir(parents=True, exist_ok=True)
    lang = cfg["whisper"]["language"]
    run(
        ytdlp_cmd(cfg)
        + [
            "--skip-download", "--write-subs", "--write-auto-subs",
            "--sub-langs", f"{lang},{lang}-orig", "--sub-format", "json3",
            "-o", str(out_dir / "%(id)s"),
            f"https://www.youtube.com/watch?v={video_id}",
        ],
        check=False,
    )
    files = sorted(out_dir.glob(f"{video_id}*.json3"))
    if not files:
        return []
    return parse_json3(files[0])


def parse_json3(path: Path) -> list[tuple[float, float, str]]:
    """json3 字幕をセグメントリストへ変換する。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    segs: list[tuple[float, float, str]] = []
    for ev in data.get("events", []):
        if "segs" not in ev:
            continue
        text = "".join(s.get("utf8", "") for s in ev["segs"]).replace("\n", " ").strip()
        if not text:
            continue
        start = ev.get("tStartMs", 0) / 1000
        segs.append((start, start + ev.get("dDurationMs", 0) / 1000, text))
    return segs


def transcribe_fallback(cfg: dict[str, Any], video_id: str) -> list[tuple[float, float, str]]:
    """字幕が無い場合のみ音声DL → faster-whisper で文字起こしする。"""
    from faster_whisper import WhisperModel

    d = resolve_path(cfg["paths"]["work_dir"]) / "audio"
    d.mkdir(parents=True, exist_ok=True)
    run(ytdlp_cmd(cfg) + ["-x", "--audio-format", "m4a", "-o", str(d / "%(id)s.%(ext)s"),
                          f"https://www.youtube.com/watch?v={video_id}"])
    w = cfg["whisper"]
    model = WhisperModel(w["model_size"], device=w.get("device", "auto"), compute_type=w["compute_type"])
    segments, _ = model.transcribe(str(next(d.glob(f"{video_id}.*"))), language=w["language"], vad_filter=True)
    return [(s.start, s.end, s.text.strip()) for s in segments if s.text.strip()]


def fetch_heatmap(cfg: dict[str, Any], video_id: str, top_k: int = 8) -> list[tuple[float, float, float]]:
    """YouTubeの『最も再生された部分(heatmap)』上位区間を取得する（失敗時は空）。"""
    try:
        res = run(ytdlp_cmd(cfg) + ["--skip-download", "--dump-json",
                                    f"https://www.youtube.com/watch?v={video_id}"], check=False)
        if res.returncode != 0 or not res.stdout.strip():
            return []
        hm = json.loads(res.stdout).get("heatmap") or []
        ranked = sorted(hm, key=lambda x: x.get("value", 0), reverse=True)[:top_k]
        return [(float(x["start_time"]), float(x["end_time"]), float(x["value"])) for x in ranked]
    except Exception:  # noqa: BLE001
        return []


def format_transcript(segs: list[tuple[float, float, str]]) -> str:
    """Gemini へ渡す [m:ss] テキスト形式へ整形（自動字幕の重複行は除去）。"""
    lines: list[str] = []
    last = ""
    for start, _end, text in segs:
        if text == last:
            continue
        last = text
        lines.append(f"[{start:.0f}s {fmt_ts(start)}] {text}")
    return "\n".join(lines)


# --- Gemini 解析 --------------------------------------------------------

PROMPT = """あなたはYouTube Shortsで100万再生超えを連発する切り抜きディレクターです。
以下は動画「{title}」の字幕（[秒 時刻] 発話）です。
動画全体から「バズる（視聴維持率・リプレイ率・コメント率が跳ねる）ショート動画にできそうな区間」を重複なく見つかるだけ（最大{cand_n}本）すべてピックアップし、各候補に viral_score(1〜100) を付けてください。

バズる切り抜きの選定基準:
1. 冒頭の強さ: 最初の2秒で「えっ？」「どういうこと？」と手が止まる衝撃発言・結論・笑い・緊張感があるか。
2. 感情と議論性: 意外な本音、鋭い名言、爆笑、有名人の裏話など「コメント欄で語りたくなる・シェアしたくなる」要素があるか。
3. 動画の性質に応じた臨機応変な構成:
   - 【1本の連続したトーク・インタビューの場合】冗長な挨拶は省き、1つの話題・エピソードが綺麗に完結する区間（目安40〜120秒）を選び、その話題に合ったタイトル・見出しを付ける。
   - 【短いクリップの寄せ集め・名言集・コンピレーションの場合】次のいずれかを選ぶ:
     (a) 特に強い1シーンだけ（20〜45秒）を単発で切り抜き、そのシーン専用のタイトル・見出しを付ける。
     (b) 複数の名場面を繋いで「〇〇発言集」「〇〇伝説シーンまとめ」のようなコンピレーション（60〜120秒）にする。この場合は**必ず区間全体を表すまとめタイトル・見出し**にし、最初の1シーンだけを指すタイトルは絶対に付けない。
4. 全体からの厳選: 前半だけでなく動画の後半までくまなく探し、本当に強いシーンだけを選ぶ。
{loop_rule}
6. ヒートマップ活用: 以下の『視聴者が実際に最もリプレイした時間帯』に該当または近接する話題は優先的に検討する。

条件:
- 各本編は必ず {min_s}〜{max_s}秒 に収める。
- hook_start_sec は本編内で最も盛り上がる（結論・驚き・笑い等）{hook}秒の開始位置（必ずセリフの文頭に合わせる）。
- headline は最大16字で、内容全体がひと目で伝わり続きが気になるキャッチ。
- bottom_comment は動画下部に表示する一言補足・ツッコミ（12〜24字、現在は非表示設定の場合あり）。
- bgm_query はその動画のメイン人物（ラッパー等）の代表曲インストの英語検索語（例: 'Kanye West Runaway instrumental'）。※フリースタイルや歌唱自体がメインの映像で別BGMが不要な場合は空文字 '' にする。
- 字幕の原文は英語。title / headline / bottom_comment / emphasis_words / description / viral_reason はすべて日本語で書く（emphasis_words は本編を日本語訳したときに出てくる語）。
- description は他クリップと重複しない、このクリップ固有の概要文。

動画全長: {dur:.0f}秒
視聴者リプレイ上位区間:
{heatmap}

字幕:
{transcript}
"""


def call_gemini(cfg: dict[str, Any], title: str, duration: float, transcript: str,
                heatmap: list[tuple[float, float, float]] | None = None) -> AnalysisResult:
    """Structured Outputs で切り抜きプランを取得する。"""
    from google import genai
    from google.genai import types

    g = cfg["gemini"]
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    hm_text = "\n".join(f"- {s:.0f}s〜{e:.0f}s ({fmt_ts(s)}〜{fmt_ts(e)}, 注目度:{v:.2f})"
                        for s, e, v in (heatmap or [])) or "なし"
    loop_rule = (
        "5. 無限ループ構成: 動画は「後半(hook_start_sec〜end_sec)」の後に「前半(start_sec〜hook_start_sec)」を繋いで無限ループ再生する。"
        "そのため hook_start_sec は区間内の後半寄り（start_sec+15秒〜end_sec-10秒の間）で、文の頭からクライマックスが始まり、直前のセリフ（前半の終わり）から自然に繋がる切れ目を選ぶこと。"
        if cfg.get("editor", {}).get("loop_seamless", False)
        else "5. フック先出し構成: 冒頭に hook_start_sec から2秒間を先出しし、その後 start_sec〜end_sec を時系列で再生する。文の頭から始まる最も引きの強い位置を hook_start_sec に選ぶこと。"
    )
    prompt = PROMPT.format(
        title=title, cand_n=max(g["max_clips_per_video"] * 3, 10), min_s=g["min_clip_sec"],
        max_s=g["max_clip_sec"], hook=g["hook_sec"], dur=duration,
        heatmap=hm_text, transcript=transcript, loop_rule=loop_rule,
    )
    models = [g["model"], *g.get("fallback_models", ["gemini-3.1-flash-lite", "gemini-3-flash-preview"])]
    last_err: Exception | None = None
    for m in dict.fromkeys(models):
        try:
            res = with_retry(lambda m=m: client.models.generate_content(
                model=m,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=AnalysisResult,
                    temperature=0.4,
                ),
            ), tries=3, base=4.0)
            break
        except Exception as e:  # noqa: BLE001 - 高負荷(503)時は代替モデルへフォールバック
            log.warning("解析モデル %s 失敗(%s)、次を試行", m, str(e)[:60])
            last_err = e
    else:
        raise last_err  # type: ignore[misc]
    if res.parsed is not None:
        return res.parsed  # type: ignore[return-value]
    return AnalysisResult.model_validate_json(res.text)


def snap_hook_start(
    target: float,
    segs: list[tuple[float, float, str]] | None,
    min_t: float,
    max_t: float,
) -> float:
    """hook_start_sec を許容範囲内の字幕セグメント開始時刻（文頭）へスナップする。"""
    clamped = min(max(target, min_t), max_t)
    if not segs:
        return clamped
    candidates = [s for s, _e, text in segs if text.strip() and min_t <= s <= max_t]
    if not candidates:
        return clamped
    return min(candidates, key=lambda s: abs(s - clamped))


def validate_clips(
    cfg: dict[str, Any],
    plans: list[ClipPlan],
    duration: float,
    segs: list[tuple[float, float, str]] | None = None,
) -> list[ClipPlan]:
    """長さ・範囲・重複を検証し、viral_score の高い順に重複なく上位を採用する。"""
    g = cfg["gemini"]
    hook = g["hook_sec"]
    ok: list[ClipPlan] = []
    for p in sorted(plans, key=lambda x: x.viral_score, reverse=True):
        length = p.end_sec - p.start_sec
        if p.start_sec < 0 or (duration and p.end_sec > duration + 1):
            log.warning("範囲外クリップを除外: %s", p.title)
            continue
        if not (g["min_clip_sec"] - 2 <= length <= g["max_clip_sec"] + 2):
            log.warning("長さ不正(%.0fs)のクリップを除外: %s", length, p.title)
            continue
        if any(not (p.end_sec <= q.start_sec or p.start_sec >= q.end_sec) for q in ok):
            log.warning("重複クリップを除外: %s", p.title)
            continue
        # 冒頭付近がクライマックスなら無理に後半へ押し上げず、そのまま冒頭から再生する（seamless=False扱い）
        if p.hook_start_sec < p.start_sec + 5.0:
            p.hook_start_sec = max(p.start_sec, min(p.hook_start_sec, p.end_sec - max(hook, 5.0)))
        else:
            p.hook_start_sec = snap_hook_start(
                p.hook_start_sec, segs, p.start_sec + 5.0, p.end_sec - max(hook, 8.0)
            )
        p.headline = p.headline[:16]
        p.bottom_comment = p.bottom_comment[:24]
        ok.append(p)
    return sorted(ok, key=lambda x: x.start_sec)


def analyze_video(cfg: dict[str, Any], con: sqlite3.Connection, video_id: str) -> int:
    """1本の動画を解析してクリップを登録。登録数を返す。"""
    row = con.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone()
    segs = fetch_transcript(cfg, video_id) or transcribe_fallback(cfg, video_id)
    if not segs:
        raise RuntimeError("字幕/文字起こしが取得できません")
    duration = row["duration"] or segs[-1][1]
    heatmap = fetch_heatmap(cfg, video_id)
    result = call_gemini(cfg, row["title"] or video_id, duration, format_transcript(segs), heatmap)
    clips = validate_clips(cfg, result.clips, duration, segs=segs)
    for c in clips:
        log.info("採用候補 [score=%d] %s (%.0fs〜%.0fs): %s", c.viral_score, c.title, c.start_sec, c.end_sec, c.viral_reason)

    n_pal = len(cfg["palettes"])
    n_zoom = cfg["zoom_pattern_count"]
    # 全体のクリップ通し番号でテーマ色・ズームを自動ローテーション（量産型判定の回避）
    base = con.execute("SELECT COUNT(*) FROM clips").fetchone()[0]
    hook = cfg["gemini"]["hook_sec"]
    # viral_score 上位 max_clips_per_video 件を編集対象(planned)、残りの候補は目印(candidate)として保存
    top_ids = {id(c) for c in sorted(clips, key=lambda x: x.viral_score, reverse=True)[: cfg["gemini"]["max_clips_per_video"]]}
    for i, c in enumerate(clips):
        idx = base + i
        st = "planned" if id(c) in top_ids else "candidate"
        con.execute(
            """INSERT INTO clips(video_id,start_sec,end_sec,hook_start,hook_end,title,headline,
               emphasis,description,palette_idx,zoom_idx,status,viral_score,viral_reason,bottom_comment,bgm_query)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (video_id, c.start_sec, c.end_sec, c.hook_start_sec, c.hook_start_sec + hook, c.title,
             c.headline, json.dumps(c.emphasis_words, ensure_ascii=False), c.description,
             idx % n_pal, (idx * 3 + idx // n_zoom) % n_zoom, st, c.viral_score, c.viral_reason,
             c.bottom_comment, c.bgm_query),
        )
    con.execute("UPDATE videos SET status='analyzed' WHERE video_id=?", (video_id,))
    return len(clips)


def analyze_pending(cfg: dict[str, Any], con: sqlite3.Connection) -> None:
    """status='new' の動画をすべて解析する。"""
    for r in con.execute("SELECT video_id FROM videos WHERE status='new'").fetchall():
        vid = r["video_id"]
        try:
            n = analyze_video(cfg, con, vid)
            log.info("解析完了 %s: %d クリップ", vid, n)
        except Exception as e:  # noqa: BLE001 - 1本の失敗で全体を止めない
            log.error("解析失敗 %s: %s", vid, e)
            con.execute("UPDATE videos SET status='failed', error=? WHERE video_id=?", (str(e)[:500], vid))
        con.commit()
