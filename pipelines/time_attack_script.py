"""タイムアタック型 Step 1: ドロップ区間の先決め抽出 & 台本生成（Gemini Structured Outputs）."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from modules.config import ffmpeg_bin, load_settings, log, resolve_path, with_retry
from modules.editor import probe_duration
from pipelines.extract import format_transcript
from pipelines.script import NG_WORDS, UNNATURAL_PHRASES


# --- Structured Outputs スキーマ ---------------------------------------------


class HeaderTitle(BaseModel):
    line1_yellow: str = Field(description="上部固定タイトル1行目（黄色・10〜14文字、具体的な人物名や状況を端的に表現）")
    line2_red: str = Field(description="上部固定タイトル2行目（赤色・10〜14文字、強い引き・結論のフック）")


class ClipRange(BaseModel):
    start: float = Field(description="元動画の切り出し開始秒")
    end: float = Field(description="元動画の切り出し終了秒")


class DropClip(BaseModel):
    start: float = Field(description="最も盛り上がるドロップ区間の開始秒")
    end: float = Field(description="最も盛り上がるドロップ区間の終了秒（必ず start+5.0 〜 start+10.0 の範囲）")
    mute_caption_first_sec: float = Field(
        default=1.0,
        description="ドロップ開始から字幕を消して生音と映像に集中させる秒数（原則 1.0）",
    )


class TimeAttackTimeline(BaseModel):
    setup_clips: list[ClipRange] = Field(
        description="drop_clip の直前のフリ・状況説明として流す映像クリップ列（2〜4本、合計10〜18秒）"
    )
    drop_clip: DropClip = Field(description="最初に特定した最も盛り上がる5〜10秒のドロップ区間")


class NarrationPhase(BaseModel):
    text: str = Field(
        description="前半ナレーション本文（秒速5.5〜6文字、約55〜105文字。必ず『その瞬間…』『その結果…』等のトリガーで締める）"
    )
    chunks: list[str] = Field(
        description="textを意味の塊（文節・句境界、各8〜13文字・最終トリガー句は5〜14文字）に分割した字幕配列。全要素を結合するとtextと一致すること"
    )
    target_duration_sec: float = Field(
        description="前半ナレーションの目標秒数（10.0〜18.0）"
    )
    bgm_track: str = Field(default="tense_minimal_01.mp3", description="前半BGMトラック名")
    bgm_volume_db: float = Field(default=-18.0, description="前半BGM音量(dB)。原則 -18")


class DropCaption(BaseModel):
    offset_sec: float = Field(
        description="drop_clip 開始からの相対開始秒（必ず mute_caption_first_sec=1.0 以上）"
    )
    duration_sec: float = Field(description="字幕の表示秒数（1.0〜3.5秒）")
    text: str = Field(description="生音声の自然な日本語訳や短いツッコミ（14文字以内推奨）")


class TimeAttackScript(BaseModel):
    video_id: str = Field(description="元動画の video_id")
    source_credit: str = Field(description="元チャンネル名または出典名")
    header_title: HeaderTitle
    timeline: TimeAttackTimeline
    narration_phase: NarrationPhase
    drop_captions_yellow: list[DropCaption] = Field(
        description="ドロップ区間の黄文字翻訳・リアクション字幕リスト（offset_sec >= 1.0）"
    )
    has_embedded_subs: bool = Field(
        description="添付フレームや動画特性から元映像下部に英語等の焼き込み字幕がある場合は true、無ければ false"
    )


class TimeAttackMeta(BaseModel):
    artist: str = Field(description="登場する主役アーティスト名（日本語カタカナ）")
    artist_en: str = Field(description="登場する主役アーティスト名（英語表記）")
    youtube_title: str = Field(description="YouTube投稿用タイトル（35字以内・#Shorts不要・NGワード禁止）")
    description: str = Field(description="YouTube投稿用の概要欄テキスト（2〜4行・視聴者への問いかけ1行）")
    hashtags: list[str] = Field(description="固有名詞ハッシュタグ配列（5個前後、最後に#Shorts）")


# --- バリデーション定数・判定ロジック -----------------------------------------

TRIGGER_ENDINGS = (
    "その瞬間",
    "その結果",
    "その直後",
    "次の瞬間",
    "放った一言",
    "返した一言",
    "出た一言",
    "放った言葉",
    "返した言葉",
    "見せた行動",
    "起きた出来事",
    "起こった出来事",
    "起きた事態",
    "選んだ答え",
    "言い放ったのは",
    "口にしたのは",
    "飛び出したのは",
    "返したのは",
    "告げた言葉",
)

INTRO_FLUFF_PATTERNS = (
    "数多くの",
    "数々の",
    "ヒット曲を生み",
    "名曲を生み",
    "世界中を",
    "世界中で",
    "ヒップホップ界",
    "ラップ界",
    "音楽界",
    "グラミー賞",
    "長年にわたり",
    "一世を風靡",
    "伝説的",
    "カリスマ",
    "人気ラッパー",
    "大物ラッパー",
)

BAD_CHUNK_PREFIXES = (
    "きた",
    "れた",
    "された",
    "てきた",
    "ていく",
    "かと",
    "なの",
    "のかと",
    "という",
    "からの",
    "ていた",
)

TIME_ATTACK_PROMPT_TEMPLATE = """あなたはYouTubeショート専門の構成作家です。
従来の「最初から順番に要約する」方式ではなく、**【タイムアタック型（前半AIナレーション＋後半生音声ドロップ）】**の台本を作成してください。

【フォーマットの絶対構造】
1. **まずドロップ区間（`drop_clip`）を先決め抽出（言いかけ途中切れ厳禁）**:
   - 以下の文字起こしから、元動画の中で「最も盛り上がる5〜10秒」（決め台詞、爆笑のやり取り、ラップ、歓声、衝撃の告白・リアクション）を1箇所だけ選び、`drop_clip`（`5.0 <= end - start <= 10.0`）として確定させること。
   - **【重要】`drop_clip.end` は誰かのセリフの言いかけ（例：「You don't—」など）や相槌の途中で絶対に切らないこと。発言や笑い声が完全に言い終わった文末タイムスタンプを `end` にすること。**
2. **次にフリ映像（`setup_clips`）を逆算して抽出**:
   - `drop_clip` が最も映えるように、その直前（`end <= drop_clip.start`）から状況・背景・緊張感が伝わる映像区間を2〜4個（合計 10.0〜18.0 秒）逆算して `setup_clips` に設定すること（各クリップ最低 2.0 秒以上、昇順・重複なし）。
   - ※ `drop_clip` が動画の極めて冒頭（15秒未満）にあり直前だけでは足りない場合のみ、同動画内の文脈に合う別クリップを補って合計 10.0〜18.0 秒にする。
3. **前半ナレーション（`narration_phase.text` と `narration_phase.chunks`）**:
   - **【最重要：冒頭0〜3秒目の人物紹介・前置き完全禁止】**:
     - 「数多くのヒット曲を生み出し〜」「世界中を熱狂させた〜」「ヒップホップ界を代表する〜」「グラミー賞受賞の〜」などの人物紹介・経歴・実績の前置きは**一切禁止**。
     - **0秒目（最初のチャンク）から即座に具体的な質問・事件・行動の場面（フック）に入ること**（例：`「100万曲書いた？」` `司会者にそう聞かれた` `リル・ウェイン。` や `ライブ直前の楽屋で` `自分の歌詞を暗記する男。`）。
   - 秒速 5.5〜6.0 文字の高速ナレーション（**全体で必ず 70〜102文字／11〜17秒**）。65文字未満の短すぎる台本は禁止。
   - `target_duration_sec` はおおよそ `文字数 / 5.7`（11.0〜17.0の範囲）にすること。
   - VOICEVOX（青山龍星）がそのまま正しく発音できるよう、アーティスト名や固有名詞・英単語は自然なカタカナ表記にすること（例：Eminem→エミネム、Lil Wayne→リル・ウェイン、Drake→ドレイク）。
   - **【意味単位のチャンク分割 `chunks`】**:
     - `narration_phase.chunks` に、`text` を **8〜13文字（最終トリガー句のみ5〜14文字可）の意味の塊（文節・句境界）** に分割した配列を出力すること。
     - 句点「。」の直後で次の文を同じチャンクに混ぜず（例：`"リル・ウェイン。これまで"` は不可、`"リル・ウェイン。"` と別チャンクに分ける）、動詞や連体修飾の途中（例：`"熱狂させて" / "きたラッパーの"`）で絶対に切らないこと。全要素を結合すると `text` と一致させること。
   - **【絶対必須】文章の語尾は必ずトリガー（「…その瞬間」「…その結果」「…その直後」「…次の瞬間」「…放った一言がこれ」など）でピタッと締めること。**
   - オチの中身を前半ナレーションで先にネタバレしないこと（後半の `drop_clip` にとっておく）。
4. **上部固定タイトル（`header_title`）と `drop_clip` の回収整合性**:
   - `line1_yellow`: 黄色表示・**10〜14文字**（具体的な人物名と状況）
   - `line2_red`: 赤色表示・**10〜14文字**（好奇心を煽る強い引き）
   - 「〇〇」伏せ字は禁止。
   - **【タイトルとの整合性必須】タイトルで疑問（例：「〜の理由」「なぜ〜」「〜の真相」）を提示した場合は、`drop_clip` の生音声の中で必ずその理由・答えまで発言されていること。もし `drop_clip` 内の音声が本人の返答・リアクションだけで理由説明まで含まない場合は、①理由の発言まで含む区間（10秒以内）を `drop_clip` に選び直すか、②タイトルを「〜と言われた時の返答」「衝撃の一言を放つ」等の事実ベースにすること。**
5. **後半の黄文字翻訳字幕（`drop_captions_yellow`）**:
   - `drop_clip` で流れる元動画の生音声（`drop_clip.start` 〜 `drop_clip.end` 内の発話）を、テンポの良い短い日本語訳やツッコミ（1ブロック14文字以内推奨）にする。
   - **【演出ルール】`drop_clip` 開始直後の `mute_caption_first_sec`（1.0秒間）はあえて無字幕にして映像と生音に集中させるため、すべての `offset_sec` は必ず `1.0` 以上にし、`offset_sec + duration_sec <= (drop_clip.end - drop_clip.start)` に収めること。**
6. **焼き込み字幕の有無（`has_embedded_subs`）**:
   - 添付した元動画フレームの下部に、あらかじめ英語などの焼き込み字幕が表示されている場合は `true`、表示されていなければ `false` にすること。
7. **禁止ワード・AI臭表現の完全排除**:
   - 以下のワードをタイトル・ナレーション・ドロップ字幕に1文字も含めないこと:
     {ng_words_str}

【元動画メタ情報】
- video_id: {video_id}
- 元動画タイトル: {source_title}
- 元チャンネル名 (source_credit 候補): {source_credit}
- 元動画全体の長さ: {video_duration:.2f} 秒
- bgm_track 指定値: {bgm_track}
- bgm_volume_db 指定値: {bgm_volume_db}

【文字起こしデータ（タイムスタンプ付き）】
{transcript_text}
"""


def find_ng_words_in_time_attack(data: dict[str, Any]) -> list[str]:
    """タイムアタック台本内の禁止ワード・不自然フレーズを検出する。"""
    texts: list[str] = []
    ht = data.get("header_title") or {}
    if isinstance(ht, dict):
        texts.append(str(ht.get("line1_yellow", "")))
        texts.append(str(ht.get("line2_red", "")))
    np_obj = data.get("narration_phase") or {}
    if isinstance(np_obj, dict):
        texts.append(str(np_obj.get("text", "")))
    for cap in data.get("drop_captions_yellow") or []:
        if isinstance(cap, dict):
            texts.append(str(cap.get("text", "")))
    joined = "\n".join(texts)
    found: list[str] = []
    for w in NG_WORDS + UNNATURAL_PHRASES:
        if w in joined:
            found.append(w)
    return found


def has_valid_trigger_ending(text: str) -> bool:
    """前半ナレーションの語尾がトリガー表現で締められているか判定する。"""
    cleaned = re.sub(r"[。、！!？?\s…\.．・「」『』]+$", "", (text or "").strip())
    if not cleaned:
        return False
    return any(cleaned.endswith(trig) for trig in TRIGGER_ENDINGS)


def _sample_video_frames(ff: str, src_mp4: Path, dur: float) -> list[bytes]:
    """has_embedded_subs 判定用に元動画から最大3枚の代表フレームをJPEGで取得する。"""
    if not src_mp4.exists() or dur <= 1.0:
        return []
    out: list[bytes] = []
    for ratio in (0.25, 0.55, 0.80):
        ts = max(0.5, min(dur - 0.5, dur * ratio))
        try:
            proc = subprocess.run(
                [
                    ff, "-v", "error", "-ss", f"{ts:.2f}", "-i", str(src_mp4),
                    "-frames:v", "1", "-vf", "scale=480:-2",
                    "-f", "image2pipe", "-vcodec", "mjpeg", "-",
                ],
                capture_output=True,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout:
                out.append(proc.stdout)
        except Exception:
            pass
    return out


def has_intro_fluff(text: str, chunks: list[str] | None = None) -> str | None:
    """冒頭0〜3秒目に抽象的な人物紹介・前置きが含まれている場合、検出フレーズを返す。"""
    head = ("".join((chunks or [])[:2]) or (text or ""))[:32]
    for pat in INTRO_FLUFF_PATTERNS:
        if pat in head:
            return pat
    return None


def _extract_transcript_range_text(segments: list[dict[str, Any]] | None, start: float, end: float) -> str:
    if not segments:
        return ""
    return " ".join(
        str(s.get("text") or "").strip()
        for s in segments
        if float(s.get("end", 0.0)) > start + 0.15 and float(s.get("start", 0.0)) < end - 0.15
    ).strip()


def check_title_drop_consistency(
    header_title: dict[str, Any],
    drop_captions: list[dict[str, Any]],
    d_st: float,
    d_en: float,
    segments: list[dict[str, Any]] | None = None,
) -> str | None:
    """タイトルで疑問（理由/なぜ/真相等）を立てているのに drop_clip 内で答えが回収されていない不整合を検出する。"""
    title_full = f"{header_title.get('line1_yellow', '')} {header_title.get('line2_red', '')}"
    asks_reason = any(k in title_full for k in ("理由", "なぜ", "真相", "わけ", "ワケ", "秘密"))
    if not asks_reason:
        return None

    cap_txt = " ".join(str(c.get("text") or "") for c in drop_captions)
    drop_en = _extract_transcript_range_text(segments, d_st, d_en).lower()
    after_en = _extract_transcript_range_text(segments, d_en, d_en + 4.5).lower()

    reason_markers_ja = ("から", "ため", "なぜなら", "だけ", "そのまま", "感情", "感じ", "嫌", "好き", "だから", "ってこと", "ルール", "習慣")
    reason_markers_en = ("because", "just ", "feeling", "that's why", "since", "so i ", "reason", "felt")

    has_reason_ja = any(m in cap_txt for m in reason_markers_ja)
    has_reason_en = any(m in drop_en for m in reason_markers_en) if drop_en else True

    # 直後4.5秒に「理由の核心（例：becauseの後に続く具体的説明 "I just..."）」があり、現区間では説明前に切れている場合も不整合と判定
    if after_en and any(m in after_en for m in ("i just", "that's why", "because ")) and not any(m in drop_en for m in ("i just", "feeling", "that's why")):
        return (
            f"タイトルに『{title_full.strip()}』と疑問がありますが、drop_clip({d_st:.1f}〜{d_en:.1f}s)の直後に理由の本論が続いています。"
            "理由の発言完結まで drop_clip を延ばすか、タイトルを『〜と言われた時の返答』等の事実ベースに修正してください。"
        )
    if not has_reason_ja and not has_reason_en:
        return (
            f"タイトル『{title_full.strip()}』の疑問に対する理由・答えが drop_clip の生音声/訳に含まれていません。"
            "答えを含む区間へ調整するか、タイトルを事実ベースに変更してください。"
        )
    return None


def validate_and_normalize_time_attack_script(
    raw: dict[str, Any],
    *,
    video_id: str,
    source_credit: str,
    video_duration: float,
    ta_cfg: dict[str, Any],
    segments: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """台本JSONの境界値クランプ・必須値補完を行い、リトライが必要な重大違反リストを返す。"""
    errors: list[str] = []
    data = json.loads(json.dumps(raw, ensure_ascii=False))

    data["video_id"] = video_id
    if not str(data.get("source_credit") or "").strip():
        data["source_credit"] = source_credit or "YouTube"

    setup_min = float(ta_cfg.get("setup_min_sec", 10.0))
    setup_max = float(ta_cfg.get("setup_max_sec", 18.0))
    drop_min = float(ta_cfg.get("drop_min_sec", 5.0))
    drop_max = float(ta_cfg.get("drop_max_sec", 10.0))
    mute_first_default = float(ta_cfg.get("mute_caption_first_sec", 1.0))
    bgm_track_default = str(ta_cfg.get("bgm_track", "tense_minimal_01.mp3"))
    bgm_db_default = float(ta_cfg.get("bgm_volume_db", -18))

    # NGワード検査
    ng = find_ng_words_in_time_attack(data)
    if ng:
        errors.append(f"禁止ワード検出: {ng}")

    # タイトル検査
    ht = data.setdefault("header_title", {})
    l1 = str(ht.get("line1_yellow") or "").replace("\n", "").strip()
    l2 = str(ht.get("line2_red") or "").replace("\n", "").strip()
    if len(l1) < 6 or len(l2) < 6:
        errors.append(f"header_title が短すぎます (l1={len(l1)}, l2={len(l2)})")
    if len(l1) > 16:
        l1 = l1[:14]
    if len(l2) > 16:
        l2 = l2[:14]
    ht["line1_yellow"] = l1
    ht["line2_red"] = l2

    # ナレーション・意味単位チャンク検査
    np_obj = data.setdefault("narration_phase", {})
    raw_chunks = np_obj.get("chunks")
    clean_chunks: list[str] = []
    if isinstance(raw_chunks, list):
        for rc in raw_chunks:
            cs = str(rc or "").replace("\r\n", "").replace("\n", "").strip()
            if cs:
                clean_chunks.append(cs)

    nar_text = str(np_obj.get("text") or "").replace("\n", "").strip()
    if clean_chunks:
        for idx_c, cs in enumerate(clean_chunks):
            if len(cs) > 15:
                errors.append(f"chunks[{idx_c}] '{cs}' が15文字を超えています（8〜13文字の意味単位にしてください）")
                break
            if "。" in cs[:-1]:
                errors.append(f"chunks[{idx_c}] '{cs}' の途中に句点「。」があります。句点ごとに別チャンクへ分割してください")
                break
            if idx_c > 0 and any(cs.startswith(pfx) for pfx in BAD_CHUNK_PREFIXES):
                errors.append(f"chunks[{idx_c}] '{cs}' が文節の途中から始まっています。意味の塊ごとに分割してください")
                break
        if not nar_text or len("".join(clean_chunks)) >= 40:
            nar_text = "".join(clean_chunks)
    else:
        errors.append("narration_phase.chunks が空です。8〜13文字の意味単位配列を出力してください")

    np_obj["chunks"] = clean_chunks
    if len(nar_text) < 64:
        errors.append(f"narration_phase.text が短すぎます ({len(nar_text)}文字)。10〜18秒（約70〜100文字）の尺を確保してください")
    elif len(nar_text) > 125:
        errors.append(f"narration_phase.text が長すぎます ({len(nar_text)}文字)")
    if not has_valid_trigger_ending(nar_text):
        errors.append("narration_phase.text の語尾がトリガー表現（「その瞬間…」「その結果…」等）で終わっていません")
    fluff = has_intro_fluff(nar_text, clean_chunks)
    if fluff:
        errors.append(f"冒頭に人物紹介・前置き表現（「{fluff}」）が含まれています。0秒目から具体的なフックに入ってください")

    np_obj["text"] = nar_text
    cps_mid = (float(ta_cfg.get("chars_per_sec_min", 5.5)) + float(ta_cfg.get("chars_per_sec_max", 6.0))) / 2.0
    est_dur = round(max(setup_min, min(setup_max, len(nar_text) / max(4.0, cps_mid))), 2)
    t_dur = float(np_obj.get("target_duration_sec") or est_dur)
    np_obj["target_duration_sec"] = round(max(setup_min, min(setup_max, t_dur)), 2)
    np_obj["bgm_track"] = str(np_obj.get("bgm_track") or bgm_track_default).strip() or bgm_track_default
    if np_obj.get("bgm_volume_db") is None:
        np_obj["bgm_volume_db"] = bgm_db_default
    else:
        np_obj["bgm_volume_db"] = float(np_obj["bgm_volume_db"])

    # タイムライン境界検査・クランプ
    tl = data.setdefault("timeline", {})
    dc = tl.setdefault("drop_clip", {})
    d_st = max(0.0, float(dc.get("start", 0.0)))
    d_en = min(video_duration, float(dc.get("end", d_st + 7.0))) if video_duration > 0 else float(dc.get("end", d_st + 7.0))
    d_dur = d_en - d_st
    if d_dur < drop_min:
        if video_duration > 0 and d_st + drop_min <= video_duration:
            d_en = d_st + drop_min
        elif video_duration > drop_min:
            d_st = max(0.0, d_en - drop_min)
        else:
            errors.append(f"drop_clip の尺が短すぎます ({d_dur:.2f}s)")
    elif d_dur > drop_max:
        d_en = d_st + drop_max
    d_dur = round(max(1.0, d_en - d_st), 2)
    mute_first = max(mute_first_default, float(dc.get("mute_caption_first_sec") if dc.get("mute_caption_first_sec") is not None else mute_first_default))
    dc["start"] = round(d_st, 2)
    dc["end"] = round(d_st + d_dur, 2)
    dc["mute_caption_first_sec"] = round(mute_first, 2)

    raw_setups = tl.get("setup_clips") or []
    clean_setups: list[dict[str, float]] = []
    for c in raw_setups:
        if not isinstance(c, dict):
            continue
        cs = max(0.0, float(c.get("start", 0.0)))
        ce = min(video_duration, float(c.get("end", cs + 4.0))) if video_duration > 0 else float(c.get("end", cs + 4.0))
        if ce - cs >= 1.0:
            clean_setups.append({"start": round(cs, 2), "end": round(ce, 2)})
    if not clean_setups:
        # フォールバック: drop_clip の直前から切り出し
        fb_en = max(1.0, d_st - 0.5) if d_st >= setup_min + 0.5 else min(video_duration, setup_min)
        fb_st = max(0.0, fb_en - min(12.0, fb_en))
        if fb_en - fb_st >= 2.0:
            clean_setups = [{"start": round(fb_st, 2), "end": round(fb_en, 2)}]
        else:
            errors.append("setup_clips が空です")
    tl["setup_clips"] = clean_setups

    # drop_captions_yellow のオフセット保証（mute_caption_first_sec 以降に限定）
    caps_out: list[dict[str, Any]] = []
    for cap in data.get("drop_captions_yellow") or []:
        if not isinstance(cap, dict):
            continue
        txt = str(cap.get("text") or "").replace("\n", " ").strip()
        if not txt:
            continue
        off = max(mute_first, float(cap.get("offset_sec", mute_first)))
        cdur = max(0.4, float(cap.get("duration_sec", 2.0)))
        if off >= d_dur - 0.25:
            continue
        if off + cdur > d_dur:
            cdur = max(0.4, round(d_dur - off, 2))
        caps_out.append({
            "offset_sec": round(off, 2),
            "duration_sec": round(cdur, 2),
            "text": txt,
        })
    caps_out.sort(key=lambda x: x["offset_sec"])
    for i in range(1, len(caps_out)):
        prev = caps_out[i - 1]
        cur = caps_out[i]
        if cur["offset_sec"] < prev["offset_sec"] + prev["duration_sec"]:
            prev["duration_sec"] = round(max(0.35, cur["offset_sec"] - prev["offset_sec"]), 2)
    data["drop_captions_yellow"] = caps_out

    # タイトル疑問と drop_clip 音声回収の整合性検査
    consistency_err = check_title_drop_consistency(ht, caps_out, dc["start"], dc["end"], segments=segments)
    if consistency_err:
        errors.append(consistency_err)

    data["has_embedded_subs"] = bool(data.get("has_embedded_subs", False))
    return data, errors


def run_time_attack_script(
    *,
    video_id: str,
    source_mp4: Path,
    segments: list[dict[str, Any]],
    source_title: str = "",
    source_credit: str = "",
    job_dir: Path,
    cfg: dict[str, Any] | None = None,
    max_retries: int = 2,
) -> dict[str, Any]:
    """Gemini Structured Outputs でタイムアタック型 script.json を生成・検証・保存する。"""
    from google import genai
    from google.genai import types

    cfg = cfg or load_settings()
    ta_cfg = cfg.get("time_attack") or {}
    g = cfg.get("gemini") or {}
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("環境変数 GEMINI_API_KEY が設定されていません")

    ff = ffmpeg_bin(cfg)
    video_duration = probe_duration(ff, source_mp4) if source_mp4.exists() else 0.0
    frames = _sample_video_frames(ff, source_mp4, video_duration)

    tx_str = format_transcript(segments[:700])
    ng_str = "・".join(f"「{w}」" for w in NG_WORDS + UNNATURAL_PHRASES)
    base_prompt = TIME_ATTACK_PROMPT_TEMPLATE.format(
        ng_words_str=ng_str,
        video_id=video_id,
        source_title=source_title or video_id,
        source_credit=source_credit or "YouTube",
        video_duration=video_duration,
        bgm_track=str(ta_cfg.get("bgm_track", "tense_minimal_01.mp3")),
        bgm_volume_db=float(ta_cfg.get("bgm_volume_db", -18)),
        transcript_text=tx_str,
    )

    client = genai.Client(api_key=api_key)
    models = list(
        dict.fromkeys([
            g.get("translate_model", "gemini-3.5-flash"),
            g.get("model", "gemini-3.5-flash-lite"),
            *g.get("fallback_models", ["gemini-3.1-flash-lite", "gemini-3-flash-preview", "gemini-2.5-flash", "gemini-2.5-flash-lite"]),
        ])
    )

    prompt_text = base_prompt
    best_data: dict[str, Any] = {}
    last_errors: list[str] = []

    for attempt in range(max_retries + 1):
        contents: list[Any] = [prompt_text]
        for idx, jpg_bytes in enumerate(frames):
            contents.append(f"[元動画サンプルフレーム {idx + 1}]")
            contents.append(types.Part.from_bytes(data=jpg_bytes, mime_type="image/jpeg"))

        parsed_obj: TimeAttackScript | None = None
        last_err: Exception | None = None
        for model_name in models:
            try:
                res = with_retry(
                    lambda m=model_name: client.models.generate_content(
                        model=m,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=TimeAttackScript,
                            temperature=0.35,
                        ),
                    ),
                    tries=2,
                    base=2.0,
                )
                if res.parsed is not None:
                    parsed_obj = res.parsed  # type: ignore[assignment]
                else:
                    raw_txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", (res.text or "").strip())
                    parsed_obj = TimeAttackScript.model_validate_json(raw_txt)
                break
            except Exception as e:
                log.warning("TimeAttack台本生成失敗 (%s): %s", model_name, e)
                last_err = e

        if parsed_obj is None:
            raise RuntimeError(f"すべての Gemini モデルでタイムアタック台本生成に失敗しました: {last_err}")

        raw_dict = parsed_obj.model_dump()
        norm_data, errs = validate_and_normalize_time_attack_script(
            raw_dict,
            video_id=video_id,
            source_credit=source_credit,
            video_duration=video_duration,
            ta_cfg=ta_cfg,
            segments=segments,
        )
        best_data = norm_data
        last_errors = errs
        if not errs:
            break
        log.warning("TimeAttack台本検証リトライ (%d/%d): %s", attempt + 1, max_retries + 1, errs)
        prompt_text = (
            base_prompt
            + "\n\n【前回出力の修正指示】以下の制約違反が見つかりました。すべて必ず修正して出力してください:\n- "
            + "\n- ".join(errs)
            + "\n※ 特に冒頭前置き禁止・タイトルとの整合性・chunksの意味単位分割・語尾トリガー厳守・NGワード完全排除を守ってください。"
        )

    if last_errors:
        log.warning("リトライ上限到達のため最終補正を適用します: %s", last_errors)
        # トリガー語尾だけは確実に満たすよう安全補正
        nt = str(best_data["narration_phase"]["text"]).strip()
        if not has_valid_trigger_ending(nt):
            nt = re.sub(r"[。、…\.]+$", "", nt) + "。その瞬間…"
            best_data["narration_phase"]["text"] = nt
            chunks_cur = best_data["narration_phase"].get("chunks") or []
            if isinstance(chunks_cur, list) and chunks_cur:
                chunks_cur[-1] = re.sub(r"[。、…\.]+$", "", str(chunks_cur[-1])) + "。その瞬間…"
                best_data["narration_phase"]["chunks"] = chunks_cur

    # ④ Drop終了点の精度向上: Whisper 単語タイムスタンプ + 音声波形ポーズによる精密スナップ
    if source_mp4.exists():
        from pipelines.time_attack_engine import refine_drop_clip_bounds

        dc = best_data["timeline"]["drop_clip"]
        old_st, old_en = float(dc["start"]), float(dc["end"])
        new_st, new_en = refine_drop_clip_bounds(
            cfg,
            source_mp4,
            old_st,
            old_en,
            job_dir,
            min_dur=float(ta_cfg.get("drop_min_sec", 5.0)),
            max_dur=float(ta_cfg.get("drop_max_sec", 10.0)),
            whisper_model=str(ta_cfg.get("whisper_model", "base")),
        )
        dc["start"] = new_st
        dc["end"] = new_en
        # setup_clips が new_st と被らないよう微調整
        for sc in best_data["timeline"]["setup_clips"]:
            if sc["start"] < new_st < sc["end"] and new_st - sc["start"] >= 1.5:
                sc["end"] = round(new_st, 2)
        # drop_captions_yellow の offset_sec / duration_sec を新しい drop_clip 範囲に同期（重複・切捨て発話残りを防止）
        delta_st = new_st - old_st
        new_dur = max(1.0, new_en - new_st)
        mute_first = float(dc.get("mute_caption_first_sec", 1.0))
        synced_caps: list[dict[str, Any]] = []
        for cap in best_data.get("drop_captions_yellow") or []:
            raw_off = float(cap["offset_sec"]) - delta_st
            orig_cdur = float(cap["duration_sec"])
            if raw_off + orig_cdur <= 0.35:
                # 開始点スナップで完全に切り落とされた冒頭セリフは除外
                continue
            off = max(mute_first, round(raw_off, 2))
            if off >= new_dur - 0.25:
                continue
            cdur = min(orig_cdur, round(new_dur - off, 2))
            if cdur >= 0.4:
                synced_caps.append({
                    "offset_sec": off,
                    "duration_sec": round(cdur, 2),
                    "text": cap["text"],
                })
        synced_caps.sort(key=lambda x: x["offset_sec"])
        dedup_caps: list[dict[str, Any]] = []
        for cur in synced_caps:
            if dedup_caps:
                prev = dedup_caps[-1]
                prev_end = prev["offset_sec"] + prev["duration_sec"]
                if cur["offset_sec"] < prev_end:
                    # 重なりがある場合は前字幕を短縮するか、後字幕開始を後ろへシフト
                    if cur["offset_sec"] - prev["offset_sec"] >= 0.6:
                        prev["duration_sec"] = round(cur["offset_sec"] - prev["offset_sec"], 2)
                    else:
                        cur["offset_sec"] = round(prev_end + 0.05, 2)
                        cur["duration_sec"] = round(min(cur["duration_sec"], new_dur - cur["offset_sec"]), 2)
            if cur["offset_sec"] < new_dur - 0.25 and cur["duration_sec"] >= 0.4:
                dedup_caps.append(cur)
        best_data["drop_captions_yellow"] = dedup_caps

    job_dir.mkdir(parents=True, exist_ok=True)
    out_json = job_dir / "script.json"
    out_json.write_text(json.dumps(best_data, ensure_ascii=False, indent=2), encoding="utf-8")
    return best_data


def generate_time_attack_meta(
    script_data: dict[str, Any],
    *,
    source_title: str = "",
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """DB登録・YouTube投稿文・台帳表示用のメタデータ（アーティスト名・概要欄・タグ）を生成する。"""
    from google import genai
    from google.genai import types

    cfg = cfg or load_settings()
    g = cfg.get("gemini") or {}
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    ht = script_data.get("header_title") or {}
    fallback_title = f"{ht.get('line1_yellow', '')} {ht.get('line2_red', '')}".strip() or source_title or script_data.get("video_id", "")

    if not api_key:
        return {
            "artist": "HIPHOP",
            "artist_en": "HIPHOP",
            "youtube_title": fallback_title[:35],
            "description": str(script_data.get("narration_phase", {}).get("text") or fallback_title),
            "hashtags": ["#HIPHOP", "#Shorts"],
        }

    client = genai.Client(api_key=api_key)
    models = list(
        dict.fromkeys([
            g.get("model", "gemini-3.5-flash-lite"),
            g.get("translate_model", "gemini-3.5-flash"),
            *g.get("fallback_models", ["gemini-3.1-flash-lite", "gemini-3-flash-preview", "gemini-2.5-flash"]),
        ])
    )
    prompt = (
        "以下のタイムアタック型HIPHOPショート動画台本から、YouTube投稿用のメタ情報を作成してください。\n"
        "禁止ワード（「ヤバい」「ヤバすぎる」「衝撃の」「驚愕の」「伝説」「まさに」「実は」「一体」「果たして」等）は一切使わないこと。\n"
        f"元動画タイトル: {source_title}\n"
        f"出典チャンネル: {script_data.get('source_credit', '')}\n"
        f"ヘッダー1行目: {ht.get('line1_yellow', '')}\n"
        f"ヘッダー2行目: {ht.get('line2_red', '')}\n"
        f"前半ナレーション: {script_data.get('narration_phase', {}).get('text', '')}\n"
        f"後半生音声訳: {json.dumps(script_data.get('drop_captions_yellow', []), ensure_ascii=False)}\n"
    )
    for m in models:
        try:
            res = with_retry(
                lambda m=m: client.models.generate_content(
                    model=m,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=TimeAttackMeta,
                        temperature=0.3,
                    ),
                ),
                tries=2,
                base=2.0,
            )
            obj = res.parsed if res.parsed is not None else TimeAttackMeta.model_validate_json(
                re.sub(r"^```(?:json)?\s*|\s*```$", "", (res.text or "").strip())
            )
            return obj.model_dump()
        except Exception as e:
            log.warning("TimeAttackメタ生成失敗 (%s): %s", m, e)

    return {
        "artist": "HIPHOP",
        "artist_en": "HIPHOP",
        "youtube_title": fallback_title[:35],
        "description": str(script_data.get("narration_phase", {}).get("text") or fallback_title),
        "hashtags": ["#HIPHOP", "#Shorts"],
    }
