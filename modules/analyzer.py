"""字幕の先行取得と Gemini による切り抜きプラン（フック・本編・強調語）抽出。"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from modules.config import fmt_ts, log, resolve_path, run, with_retry, ytdlp_cmd


class ClipPlan(BaseModel):
    """Gemini Structured Outputs のスキーマ（1クリップ分）。"""

    start_sec: float = Field(description="本編の開始秒")
    end_sec: float = Field(description="本編の終了秒（1つの話題・インタビューが終わった瞬間に必ず切る。目標25〜48秒、最大55秒）")
    hook_segment_id: int | None = Field(
        default=None,
        description="クリップ開始から10秒以降で、質問や前置きを除外したラッパー本人の一番面白い・過激な発言（オチ・パンチライン、1.5〜3.5秒）のセグメントID",
    )
    hook_start_sec: float = Field(
        default=0.0,
        description="クライマックス1文の開始秒（hook_segment_id に対応するセグメントの開始秒）",
    )
    hook_end_sec: float | None = Field(
        default=None,
        description="クライマックス1文の終了秒（コード側で文境界にスナップ）",
    )
    viral_score: int = Field(description="バズる可能性の自己評価スコア（1〜100）", ge=1, le=100)
    viral_reason: str = Field(description="この区間がバズる理由（フックの強さ・意外性・コメントを誘う要素など1文）")
    story_setup: str = Field(
        default="",
        description="話のフリ・前提（冒頭で提示される主張・質問・状況）",
    )
    story_punchline: str = Field(
        default="",
        description="話の理由・オチ・結論（end_sec 直前で言い切られる具体的な答え。主張だけで終わる場合は不可）",
    )
    is_story_complete: bool = Field(
        default=True,
        description="この区間だけで『フリ→理由・オチ』が完結し、直後に『どういう意味？』等の回答が続いていないか",
    )
    background_research: str = Field(
        default="",
        description="このシーンの背景（番組名・年代・登場人物・元ネタの曲や事件など、調査結果に基づく1〜2文の要約）",
    )
    title_trigger: str = Field(
        default="",
        description="ステップ① 心理トリガー分類（例: '予想外の返しへの好奇心', '権威×シュールな笑い', '意外な一面への共感'）",
    )
    title_candidates: list[str] = Field(
        default_factory=list,
        description="ステップ② 異なる切り口で生成したタイトル候補（3〜5個）",
    )
    title_score_reason: str = Field(
        default="",
        description="ステップ③ 候補を自己採点し、ネタバレ・誇張・AI構文を除外して最終タイトルを選んだ理由（1文）",
    )
    title: str = Field(
        description="ステップ③で選んだ最良の日本語タイトル（自然な口語、誇張・ネタバレ・〇〇乱用なし、35字以内、#Shorts不要）"
    )
    headline: str = Field(default="", description="日本語の上部見出し（最大16字）")
    title_sub: str = Field(
        default="",
        description="上部2段タイトルの1行目（12字以内）。1段構成で十分自然な場合は空文字''にする",
    )
    title_main: str = Field(
        default="",
        description="上部タイトルのメイン行（2段時は12字以内、1段時は16字以内）",
    )
    bottom_comment: str = Field(
        default="",
        description="動画下部に5秒間だけ表示する補足注釈（「※」で始まる22文字以内の1行。不要なら空文字''）",
    )
    cta_text: str = Field(
        default="",
        description="動画ラスト3.5秒に表示する企画特化のコメント誘導（15文字以内の1行、具体的な固有名詞や対立軸を使った二択・意見募集。汎用的な『どっちが好き？』は禁止）",
    )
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
    """字幕が無い場合のみ 1_ネタ倉庫 の保存済みMP4（無ければ音声DL）→ faster-whisper で文字起こしする。"""
    from faster_whisper import WhisperModel
    from modules import watcher

    local_mp4 = watcher.find_local_source_mp4(cfg, video_id)
    if local_mp4 is not None:
        audio_src = local_mp4
    else:
        d = resolve_path(cfg["paths"]["work_dir"]) / "audio"
        d.mkdir(parents=True, exist_ok=True)
        run(ytdlp_cmd(cfg) + ["-x", "--audio-format", "m4a", "-o", str(d / "%(id)s.%(ext)s"),
                              f"https://www.youtube.com/watch?v={video_id}"])
        audio_src = next(d.glob(f"{video_id}.*"))
    w = cfg["whisper"]
    model = WhisperModel(w["model_size"], device=w.get("device", "auto"), compute_type=w["compute_type"])
    segments, _ = model.transcribe(str(audio_src), language=w["language"], vad_filter=True)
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
    """Gemini へ渡す [#ID 秒 時刻] テキスト形式へ整形（自動字幕の重複行は除去）。"""
    lines: list[str] = []
    last = ""
    for idx, (start, end, text) in enumerate(segs):
        if text == last:
            continue
        last = text
        lines.append(f"[#{idx} {start:.1f}s-{end:.1f}s {fmt_ts(start)}] {text}")
    return "\n".join(lines)


# --- Gemini 解析 --------------------------------------------------------

PROMPT = """あなたはYouTube Shortsで100万再生超えを連発する切り抜きディレクターです。
以下は動画「{title}」の字幕（[#セグメントID 開始秒-終了秒 時刻] 発話）です。
動画全体から「バズる（視聴維持率・リプレイ率・コメント率が跳ねる）ショート動画にできそうな区間」を重複なく見つかるだけ（最大{cand_n}本）すべてピックアップし、各候補に viral_score(1〜100) を付けてください。

バズる切り抜きの選定基準:
1. 冒頭の強さ: 最初の数秒で「えっ？」「どういうこと？」と手が止まる衝撃発言・結論・笑い・緊張感があるか。
2. 感情と議論性: 意外な本音、鋭い名言、爆笑、有名人の裏話など「コメント欄で語りたくなる・シェアしたくなる」要素があるか。
3. **1シーン完結の徹底（シーン跨ぎ＆途中切れ絶対禁止）**:
   - **コンピレーション・まとめ動画であっても、別のインタビュー・別番組・別場面を絶対に1秒も跨がないこと**。
   - **「主張やフリ」だけで切らず、必ず「なぜそうなのか（理由・具体例・オチ）」を言い切るまで end_sec を伸ばすこと**（直後にインタビュアーの `"What you mean?"` `"Why?"` 等の質問と本人の回答が続いているなら、その回答の終わりまで含める）。
   - 短尺（{min_s}〜20秒）は「1問1答のボケ・リアクション」だけで完結するものに限定し、理由説明が必要なトーク・意見系は **25〜{max_s}秒** で結論まで収めること。
   - 話題のオチが付いた直後の文末で end_sec を切ること。
4. 全体からの厳選: 前半だけでなく動画の後半までくまなく探し、本当に強いシーンだけを選ぶ。
{loop_rule}
6. ヒートマップ活用: 以下の『視聴者が実際に最もリプレイした時間帯』に該当または近接する話題は優先的に検討する。

【事前背景リサーチ結果（番組・人物・元ネタ）】
{background_context}

条件:
- 各本編は必ず {min_s}〜{max_s}秒に収める（1つの話題が終わった瞬間に必ず切る）。
- hook_segment_id は**クリップ開始から10秒以降**のセグメントの中から、**インタビュアーの質問や前置き、文の途中切れは除外し、ラッパー本人の一番面白い・過激な発言（発話が一区切りつくオチ・パンチライン、1.5秒〜3.5秒）**のセグメントID（字幕の #番号）を整数で指定する。あわせて hook_start_sec にそのセグメントの開始秒を入れる。（※20秒未満の超短尺はフック不要なら null でも可）
- **タイトル選定は必ず以下の3ステップで行うこと（1発で決め打ちしない）**:
  - **ステップ① 心理トリガーの分類 (`title_trigger`)**: このシーンで視聴者の手が止まる理由を分類する（例: 予想外の返しへの好奇心 / 権威×シュールな笑い / 意外な素顔）。
  - **ステップ② 複数パターンの生成 (`title_candidates`)**: 異なる切り口で **3〜5個** のタイトル候補を出す。
  - **ステップ③ 自己採点と選定 (`title_score_reason` → `title` / `title_sub` / `title_main`)**:
    - 減点対象: ①オチのセリフそのものをバラすネタバレ、②「〇〇」「完封」「〜の末路」「衝撃」「残酷すぎる」など動画の空気感とズレた誇張やAI構文、③「大物ラッパー」等の抽象表現（必ず具体的な人物名を入れる）。
    - お手本トーン: `'エミネムの意外なアドバイス'`、`'エミネムが一言だけで相手を黙らせた'` のように、**飾らない自然な口語で「結局どうなったの？」と結果が気になる表現**を最上位に選ぶ。
    - 上部表示: 1段で自然に決まるなら `title_sub=''`・`title_main=16字以内` にする。2段にする場合のみ `title_sub`・`title_main` とも12字以内で自然な区切りにする。`headline` には `title_main` を入れる。
- bottom_comment は動画冒頭に5秒間だけ表示する補足注釈。上記の背景リサーチを活かし、必ず「※」で始まる**22文字以内**の1行にする（例: '※2013年MTV授賞式での余興コント'）。不要なら空文字 ''。
- cta_text は動画のラスト3.5秒に表示するコメント誘導（15文字以内の1行）。「どっちが好き？」「どう思う？」のような汎用文言は禁止し、**エピソードの話題に直接ツッコめる具体的な質問**にする（自然な質問が作れない場合は空文字 ''）。
- bgm_query はその動画のメイン人物（ラッパー等）の代表曲インストの英語検索語（例: 'Kanye West Runaway instrumental'）。※フリースタイルや歌唱自体がメインの映像で別BGMが不要な場合は空文字 '' にする。
- 字幕の原文は英語。title / title_sub / title_main / headline / bottom_comment / cta_text / emphasis_words / description / viral_reason はすべて日本語で書く（emphasis_words は本編を日本語訳したときに出てくる語）。
- description は他クリップと重複しない、このクリップ固有の概要文。

動画全長: {dur:.0f}秒
視聴者リプレイ上位区間:
{heatmap}

字幕:
{transcript}
"""


def research_video_context(cfg: dict[str, Any], title: str, transcript_sample: str) -> str:
    """Google Search Grounding を使い、元動画の番組名・年代・登場人物・元ネタ背景を事前調査する（失敗時は空文字）。"""
    from google import genai
    from google.genai import types

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return ""
    try:
        client = genai.Client(api_key=api_key)
        prompt = (
            "以下の英語動画（海外ヒップホップ関連）について、Google検索を使って背景事実を簡潔に3〜5行の日本語で整理してください。\n"
            "調査項目: ①番組・イベント名と年代、②登場人物（インタビュアー含む）、③話題に出てくる事件・曲・スラングの背景。\n"
            f"動画タイトル: {title}\n"
            f"字幕抜粋:\n{transcript_sample[:2500]}"
        )
        res = client.models.generate_content(
            model=cfg["gemini"]["model"],
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[{"google_search": {}}],
                temperature=0.2,
            ),
        )
        return (res.text or "").strip()[:1200]
    except Exception as e:  # noqa: BLE001
        log.debug("背景リサーチをスキップ (%s): %s", title, e)
        return ""


def call_gemini(cfg: dict[str, Any], title: str, duration: float, transcript: str,
                heatmap: list[tuple[float, float, float]] | None = None,
                background_context: str = "") -> AnalysisResult:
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
        background_context=background_context or "（事前調査なし・字幕とタイトルから文脈を読み取ること）",
    )
    models = [
        g["model"],
        g.get("translate_model", "gemini-3.5-flash"),
        *g.get("fallback_models", ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]),
    ]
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
            ), tries=2, base=2.0)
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


def is_question_or_noise(text: str) -> bool:
    """インタビュアーの質問文('?'終わり)や '[Applause]' 等の非発話ノイズかを判定する。"""
    t = text.strip()
    if not t or (t.startswith("[") and t.endswith("]")):
        return True
    return t.endswith("?")


def resolve_hook_segment(
    segs: list[tuple[float, float, str]] | None,
    hook_segment_id: int | None,
    hook_start_sec: float,
    start_sec: float,
    end_sec: float,
    min_dur: float = 1.5,
    max_dur: float = 3.5,
    min_offset: float = 10.0,
) -> tuple[float, float] | None:
    """セグメントID（または開始秒）から、クリップ開始 min_offset(10秒)以降の文境界 (start, end) を取得し、
    質問文('?')を除き長さが min_dur〜max_dur 秒の範囲内か検証する。条件を満たさない場合は None。
    """
    if not segs:
        return None
    earliest = start_sec + min_offset
    chosen: tuple[float, float, str] | None = None
    if hook_segment_id is not None and 0 <= hook_segment_id < len(segs):
        cand = segs[hook_segment_id]
        if not is_question_or_noise(cand[2]) and earliest <= cand[0] and cand[1] <= end_sec:
            chosen = cand
    if chosen is None:
        in_range = [
            s for s in segs
            if not is_question_or_noise(s[2]) and earliest <= s[0] and s[1] <= end_sec
            and (min_dur <= (s[1] - s[0]) <= max_dur)
        ]
        if not in_range:
            return None
        chosen = min(in_range, key=lambda s: abs(s[0] - max(hook_start_sec, earliest)))
    s_time, e_time, text = chosen
    dur = e_time - s_time
    if s_time < earliest or is_question_or_noise(text) or not (min_dur <= dur <= max_dur):
        return None
    return (s_time, e_time)


def clamp_end_to_sentence(
    start_sec: float,
    end_sec: float,
    max_sec: float,
    min_sec: float,
    segs: list[tuple[float, float, str]] | None,
) -> float | None:
    """クリップ尺が max_sec (55秒) を超える場合、segs があれば start_sec + max_sec 以内の発話文境界で切る。
    segs が無い場合や、文境界で切った結果 min_sec 未満になる場合は None（除外）を返す。
    """
    limit_end = start_sec + max_sec
    if end_sec - start_sec <= max_sec:
        return end_sec
    if not segs:
        return None
    valid_ends = [
        e for s, e, t in segs
        if t.strip() and not (t.strip().startswith("[") and t.strip().endswith("]"))
        and s >= start_sec and start_sec + min_sec <= e <= limit_end
    ]
    if not valid_ends:
        return None
    return max(valid_ends)


def normalize_two_line_title(
    title_sub: str | None,
    title_main: str | None,
    headline: str | None,
    title: str | None = None,
    sub_max: int = 15,
    main_max: int = 12,
) -> tuple[str, str]:
    """上部タイトルを (title_sub[15字以内], title_main[12字以内]) の2段構成に正規化する（単語途中切れを防止）。"""
    sub = (title_sub or "").replace("\\N", " ").splitlines()[0].strip() if title_sub else ""
    main = (title_main or "").replace("\\N", " ").splitlines()[0].strip() if title_main else ""
    hl = (headline or "").replace("\\N", " ").splitlines()[0].strip() if headline else ""
    tl = (title or "").replace("\\N", " ").splitlines()[0].strip() if title else ""
    if not main:
        main = trim_at_boundary(hl, main_max) if hl else trim_at_boundary(tl, main_max)
    if title_sub is None and not sub and tl and tl != main:
        cand = tl.replace(main, "").strip(" ・/｜|-ー〜")
        sub = trim_at_boundary(cand, sub_max)
    effective_main_max = max(main_max, 16) if not sub else main_max
    return (trim_at_boundary(sub, sub_max), trim_at_boundary(main, effective_main_max))


def normalize_annotation(text: str | None, max_len: int = 22) -> str:
    """注釈ルールをコード側で強制: 『※』で始まる max_len 文字以内の1行。違反時は空文字（スキップ）。"""
    if not text:
        return ""
    lines = text.replace("\\N", " ").splitlines()
    line = lines[0].strip() if lines else ""
    if not line:
        return ""
    if not line.startswith("※"):
        line = "※" + line.lstrip("※*＊・ ")
    if len(line) > max_len or len(line) <= 1:
        return ""
    return line


def trim_at_boundary(text: str, max_len: int) -> str:
    """文字数上限を超える場合、単語の途中でぶつ切りにせず助詞・記号の境界で切る。"""
    t = text.strip()
    if len(t) <= max_len:
        return t
    # max_len 以内で助詞・読点・括弧閉じの直後があればそこで切る
    cut = t[:max_len]
    m = re.search(r"^(.{4,}?[！!？?」』】・、])", cut)
    if m:
        return m.group(1)
    # 末尾が不自然な助詞1文字や漢字1文字の途中切れなら除去
    return re.sub(r"[でをにがとはへもやの]$", "", cut)


def normalize_cta(text: str | None, max_len: int = 18, default: str = "") -> str:
    """コメント誘導(CTA)ルールをコード側で強制: max_len 文字以内の1行。"""
    lines = (text or "").replace("\\N", " ").splitlines()
    raw = lines[0].strip() if lines else ""
    if 0 < len(raw) <= max_len:
        return raw
    if len(raw) > max_len:
        # 括弧や余分な空白を詰めて収まるなら企画特化文言を優先維持
        compact = re.sub(r"[『』「」\s　]+", "", raw)
        if 0 < len(compact) <= max_len:
            return compact
        return trim_at_boundary(compact, max_len)
    fb_lines = (default or "").replace("\\N", " ").splitlines()
    fallback = fb_lines[0].strip() if fb_lines else ""
    return fallback[:max_len] if fallback else ""


def validate_clips(
    cfg: dict[str, Any],
    plans: list[ClipPlan],
    duration: float,
    segs: list[tuple[float, float, str]] | None = None,
) -> list[ClipPlan]:
    """長さ・範囲・重複を検証し、viral_score の高い順に重複なく上位を採用する。最大尺55秒を強制する。"""
    g = cfg["gemini"]
    hook = g["hook_sec"]
    hook_min = float(g.get("hook_min_sec", 1.5))
    hook_max = float(g.get("hook_max_sec", 3.5))
    hook_offset = float(g.get("hook_min_offset_sec", 10.0))
    min_sec = float(g.get("min_clip_sec", 20))
    max_sec = min(float(g.get("max_clip_sec", 55)), 55.0)
    ed = cfg.get("editor", {})
    cta_max = int(ed.get("cta_max_chars", 15))
    sub_max = int(ed.get("title_sub_max_chars", 14))
    main_max = int(ed.get("title_main_max_chars", 10))
    ok: list[ClipPlan] = []
    for p in sorted(plans, key=lambda x: x.viral_score, reverse=True):
        if not getattr(p, "is_story_complete", True):
            log.warning("ストーリー未完結クリップを除外: %s", p.title)
            continue
        if p.start_sec < 0 or (duration and p.end_sec > duration + 1):
            log.warning("範囲外クリップを除外: %s", p.title)
            continue
        length = p.end_sec - p.start_sec
        if length < min_sec - 2:
            log.warning("短すぎる(%.0fs)クリップを除外: %s", length, p.title)
            continue
        if length > max_sec:
            clamped_end = clamp_end_to_sentence(p.start_sec, p.end_sec, max_sec, min_sec, segs)
            if clamped_end is None:
                log.warning("最大尺(%.0fs)超過(%.0fs)のクリップを除外: %s", max_sec, length, p.title)
                continue
            log.info("最大尺(%.0fs)超過のため文境界へ切り詰め: %.1fs → %.1fs (%s)", max_sec, p.end_sec, clamped_end, p.title)
            p.end_sec = clamped_end
        if any(not (p.end_sec <= q.start_sec or p.start_sec >= q.end_sec) for q in ok):
            log.warning("重複クリップを除外: %s", p.title)
            continue
        # フックはクリップ開始から hook_offset (10秒) 以降の文頭にスナップ
        p.hook_start_sec = snap_hook_start(
            max(p.hook_start_sec, p.start_sec + hook_offset),
            segs,
            p.start_sec + hook_offset,
            max(p.start_sec + hook_offset, p.end_sec - max(hook, 3.5)),
        )
        # hook_segment_id またはスナップ後の hook_start_sec から 10秒以降の文境界(1.5〜3.5秒)を解決
        bounds = resolve_hook_segment(
            segs, p.hook_segment_id, p.hook_start_sec, p.start_sec, p.end_sec,
            min_dur=hook_min, max_dur=hook_max, min_offset=hook_offset,
        )
        if bounds is not None:
            p.hook_start_sec, p.hook_end_sec = bounds
        else:
            p.hook_end_sec = None
        p.title_sub, p.title_main = normalize_two_line_title(
            p.title_sub, p.title_main, p.headline, p.title, sub_max=sub_max, main_max=main_max
        )
        p.headline = (p.headline or p.title_main or p.title)[:16]
        p.bottom_comment = normalize_annotation(p.bottom_comment, max_len=22)
        p.cta_text = normalize_cta(p.cta_text, max_len=cta_max)
        from modules.script_gen import has_trailing_followup_question, snap_end_to_complete_sentence

        p.end_sec = snap_end_to_complete_sentence(p.start_sec, p.end_sec, segs, min_sec=min_sec - 2, max_sec=max_sec)
        if has_trailing_followup_question(p.end_sec, segs):
            log.warning("終了直後に深掘り質問が続く可能性あり（要台本確認）: %s (end=%.1fs)", p.title, p.end_sec)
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
    formatted_tx = format_transcript(segs)
    bg_ctx = research_video_context(cfg, row["title"] or video_id, formatted_tx)
    result = call_gemini(cfg, row["title"] or video_id, duration, formatted_tx, heatmap, background_context=bg_ctx)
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
    from modules.script_gen import build_script_dict, populate_script_translations, save_clip_script

    for i, c in enumerate(clips):
        idx = base + i
        st = "planned" if id(c) in top_ids else "candidate"
        hook_end = c.hook_end_sec if c.hook_end_sec is not None else c.hook_start_sec
        reason_text = f"{c.viral_reason} / 背景: {c.background_research}" if c.background_research else c.viral_reason
        cur = con.execute(
            """INSERT INTO clips(video_id,start_sec,end_sec,hook_start,hook_end,title,headline,title_sub,title_main,
               emphasis,description,palette_idx,zoom_idx,status,viral_score,viral_reason,bottom_comment,cta_text,bgm_query,clip_type)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'single')""",
            (video_id, c.start_sec, c.end_sec, c.hook_start_sec, hook_end, c.title,
             c.headline, c.title_sub, c.title_main, json.dumps(c.emphasis_words, ensure_ascii=False), c.description,
             idx % n_pal, (idx * 3 + idx // n_zoom) % n_zoom, st, c.viral_score, reason_text,
             c.bottom_comment, c.cta_text, c.bgm_query),
        )
        clip_id = cur.lastrowid
        if clip_id is not None:
            script_data = build_script_dict(
                video_id=video_id,
                source_title=row["title"] or video_id,
                clip_data={**c.model_dump(), "clip_type": "single"},
                segs=segs,
            )
            script_data = populate_script_translations(cfg, video_id, script_data, segs)
            spath = save_clip_script(cfg, int(clip_id), script_data)
            con.execute("UPDATE clips SET script_path=? WHERE id=?", (str(spath), clip_id))
    con.execute("UPDATE videos SET status='analyzed' WHERE video_id=?", (video_id,))
    con.commit()
    try:
        from modules import watcher

        watcher.write_source_markdown(cfg, con, video_id)
        watcher.export_sources_index(cfg, con)
    except Exception as e:  # noqa: BLE001
        log.debug("ネタ詳細MD更新スキップ (%s): %s", video_id, e)
    return len(clips)


def promote_top_candidates(cfg: dict[str, Any], con: sqlite3.Connection) -> list[int]:
    """planned が不足している際、高スコア(viral_score >= auto_promote_min_score)の candidate を自動昇格する。"""
    acfg = cfg.get("automation", {})
    if not acfg.get("auto_promote_candidates", True):
        return []
    min_planned = int(cfg.get("discovery", {}).get("min_planned_clips", 4))
    current_planned = con.execute("SELECT COUNT(*) FROM clips WHERE status='planned'").fetchone()[0]
    need = max(0, min_planned - current_planned)
    if need == 0:
        return []
    min_score = int(acfg.get("auto_promote_min_score", 88))
    rows = con.execute(
        "SELECT id, title, viral_score FROM clips WHERE status='candidate' AND viral_score>=? "
        "ORDER BY viral_score DESC, id ASC LIMIT ?",
        (min_score, need),
    ).fetchall()
    promoted: list[int] = []
    for r in rows:
        con.execute("UPDATE clips SET status='planned' WHERE id=?", (r["id"],))
        promoted.append(int(r["id"]))
        log.info("高スコア候補を編集対象へ自動昇格: clip=%d [score=%d] %s", r["id"], r["viral_score"], r["title"])
    return promoted


def analyze_pending(cfg: dict[str, Any], con: sqlite3.Connection) -> None:
    """status='new' の動画をすべて解析し、不足時は高スコア candidate も自動昇格する。"""
    for r in con.execute("SELECT video_id FROM videos WHERE status='new'").fetchall():
        vid = r["video_id"]
        try:
            n = analyze_video(cfg, con, vid)
            log.info("解析完了 %s: %d クリップ", vid, n)
        except Exception as e:  # noqa: BLE001 - 1本の失敗で全体を止めない
            log.error("解析失敗 %s: %s", vid, e)
            con.execute("UPDATE videos SET status='failed', error=? WHERE video_id=?", (str(e)[:500], vid))
        con.commit()
    promote_top_candidates(cfg, con)
    con.commit()
