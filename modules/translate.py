"""英語セグメントを日本語字幕フレーズへ翻訳し、単語（フレーズ）単位のタイミングを割り当てる。"""
from __future__ import annotations

import os
from typing import Any

from pydantic import BaseModel, Field

from modules.config import log, with_retry


class TranslatedSegment(BaseModel):
    index: int = Field(description="入力セグメントの番号")
    phrases: list[str] = Field(description="日本語訳を、字幕として読みやすい短いフレーズ（2〜8字程度、文節単位）に分割したもの")


class TimedAnnotation(BaseModel):
    segment_index: int = Field(description="この注釈を表示する対象セグメントの index 番号")
    text: str = Field(description="「※」で始まる22文字以内の1行注釈（背景・スラング解説・固有名詞・モノマネ補足など）")
    duration_sec: float = Field(default=3.5, description="表示秒数（2.0〜5.0秒）")


class TranslationResult(BaseModel):
    context_summary: str = Field(
        default="",
        description="翻訳前に整理したクリップ全体のテーマ・話者関係（誰のどんな主張・ジョーク・オチか）の1文要約",
    )
    segments: list[TranslatedSegment]
    hook_segment_id: int | None = Field(
        default=None,
        description="[HOOK候補]（開始10秒以降・1.5〜3.5秒）の中で、質問や前置きを除いたラッパー本人の一番面白い・過激な発言（オチ・パンチライン）の index 番号",
    )
    title_sub: str = Field(
        default="",
        description="上部2段タイトル1行目：繋げて1文になる口語タイトルの前半（12文字以内）",
    )
    title_main: str = Field(
        default="",
        description="上部2段タイトル2行目：後半のパワーワード（12文字以内）",
    )
    annotation: str = Field(
        default="",
        description="動画冒頭の背景を補足する注釈（「※」で始まる22文字以内の1行。不要なら空文字''）",
    )
    annotations: list[TimedAnnotation] = Field(
        default_factory=list,
        description="動画内の難解なスラング・固有名詞・モノマネや無言リアクション等に合わせて出すタイムスタンプ付き注釈リスト（0〜4個、不要なら空配列）",
    )
    cta_text: str = Field(
        default="",
        description="クリップ内の具体的な固有名詞や対立軸を使ったコメント誘導（15文字以内の1行、汎用的な『どっちが好き？』は禁止）",
    )


class MissingTranslationResult(BaseModel):
    segments: list[TranslatedSegment]


PROMPT = """あなたはYouTube Shorts向けのヒップホップ・海外カルチャー専門の字幕翻訳ディレクターです。
以下は英語動画（動画タイトル:「{title}」）の切り抜きクリップです。
日本の視聴者が聞いて一瞬で理解でき、話者の熱量・ユーモア・皮肉がそのまま伝わる口語日本語字幕にしてください。

【クリップ全体の背景・テーマ・話者コンテキスト】
- 動画タイトル: {title}
- クリップ概要・背景: {context_summary}
- クリップ全体の英語文字起こし全文（ストーリー全体の流れとオチを把握してから各行を訳すこと）:
{full_transcript}

【翻訳方針（音声優先・文脈整合性・ヒップホップ文脈の徹底）】
1. **添付音声の優先と文字起こし誤認識の補正**:
   - 音声が添付されている場合は、**必ず音声を直接聴き取って**自動文字起こしの誤認識（スラング・下ネタ・固有名詞・早口の聞き間違い）を補正したうえで翻訳すること。
   - 下ネタ・過激発言・ジョーク・皮肉を勝手に無難な言葉へ言い換えず、話者のニュアンス・笑いどころをそのまま自然な口語日本語に訳すこと。
2. **全体文脈の一貫性と逆転訳の防止（セルフチェック必須）**:
   - 1行ずつ切り離して直訳せず、上記の「文字起こし全文」と音声から話者の主張・オチを把握したうえで、ストーリー全体の論理が通るように翻訳すること。
   - 言い淀みや途中で切れた文（例: `"I don't want him to retire... I just want to"`）は、直前・直後の文脈に合わせて「俺はただアルバムを出したいだけなんだ」「彼には続けてほしいだけさ」のように話者の本来の意図に沿って補完すること。
   - **【出力前セルフチェック】** 出力前に必ず全セグメントの日本語を通しで読み返し、「直前・直後のセリフと意味が逆転していないか」「肯定・否定が反転していないか」をチェックし、矛盾があれば必ず補正すること。
3. **ヒップホップ固有名詞・スラング・皮肉の自然な意訳**:
   - アーティスト名（Kanye West→カニエ、50 Cent→50セント、Eminem→エミネム、Jay-Z→ジェイ・Z、Kendrick Lamar→ケンドリック、Mike Tyson→タイソン、David Letterman→レターマン等）やアルバム名（『Graduation』等）は日本で定着している表記にする。
   - スラング・イディオム・ラップ用語・皮肉・ジョーク・挑発（例: "no cap"→「マジで」、"dope"→「ヤバい／最高」、"outsell"→「売上で勝つ」、"talk trash"→「煽る」等）は、会話のノリと意図が伝わる自然な口語日本語に意訳する。
   - インタビュアー（聞き手）とアーティスト本人の口調を明確に区別し、本人のキャラ（自信家・皮肉屋・ぶっきらぼう等）を保つ。
4. **フォーマットと全行出力の厳守**:
   - 【翻訳抜け厳禁】入力されたすべての index (0 〜 {max_idx}) について、1つも飛ばさず必ず1個以上の日本語フレーズを出力すること。
   - 各 index にはその番号の英語発話に対応する訳だけを入れ、前後のセグメントのセリフを混ぜない。
   - 各セグメントの訳を、文節単位の短いフレーズ（2〜8字程度）の配列に分割して返す。フレーズを連結すると1つの自然な訳文になり、原文の発話時間に収まる長さにすること。
   - 次の強調語は、該当箇所の訳でこの表記のまま独立したフレーズ（または語として連続した形）で使うこと: {emphasis}

【メタデータ生成ルール（フック・注釈強化）】
- hook_segment_id: 以下の [HOOK候補]（クリップ開始10秒以降かつ長さ1.5〜3.5秒のセグメント: {hook_candidates}）の中から、**インタビュアーの質問や前置き、文の途中でぶつ切りになる箇所は除外し、ラッパー本人の一番面白い・過激な発言（発話が一区切りつくオチ・パンチライン）**の index 番号を1つ選ぶこと（候補がない場合は null）。
- 上部2段タイトル（「大物ラッパー」等の抽象表現や「〇〇」の安易な伏せ字は禁止。**必ず具体的な人物名を入れた直感的な口語2段割り**にすること）:
  - お手本1: title_sub='エミネムが家を' / title_main='追い出された日の話'
  - お手本2: title_sub='カニエ×50セント' / title_main='売上対決の結末'
  - ルール: 上下どちらも同じ大きなフォント(86pt)で1行ずつ表示するため、**`title_sub`（1行目）も `title_main`（2行目）も必ず12文字以内**にし、繋げて読むと1つの口語タイトルになるようにすること。
- annotation: 動画冒頭の背景を補足する注釈を「※」で始まる22文字以内の1行で入れる（不要なら空文字 ''）。
- annotations: 動画の長さや内容に応じて、**難解なスラング・元ネタ・固有名詞・モノマネや無言のリアクション（間）**など、視聴者が「どういう意味？」となりそうな箇所に合わせて **0〜4個** のタイムスタンプ付き注釈（`segment_index`, `text`[※から始まる22字以内], `duration_sec`[2.0〜5.0]）を生成する。不要なら空配列 `[]`。
- cta_text（15文字以内）: 「どっちが好き？」「どう思う？」のような汎用文言は禁止。**エピソードの話題に直接ツッコめる具体的な質問**にすること（自然な質問が作れない場合は空文字 ''）。

【翻訳対象セグメント】
{body}
"""

RETRY_PROMPT = """以下の欠落した英語字幕セグメントを、クリップ全体の文脈を踏まえて自然な話し言葉の日本語フレーズ（2〜8字程度の配列）に翻訳してください。
【絶対条件】
1. 指定された対象 index ({target_indices}) は1つも漏らさず、すべて空でない phrases を返してください。
2. 直前・直後のセリフと肯定・否定や意味が逆転しないよう整合性を保ってください。

動画タイトル: {title}
クリップ概要: {context_summary}
{retry_body}
"""


def eligible_hook_indices(
    segs: list[tuple[float, float, str]],
    min_offset: float = 10.0,
    min_dur: float = 1.5,
    max_dur: float = 3.5,
) -> list[int]:
    """クリップ開始から min_offset(10秒)以降、質問文('?'や直後が'?'の前フリ文)や途中切れ文以外、
    かつ長さが min_dur〜max_dur(1.5〜3.5秒) の自然な終端を持つセグメント index 一覧を返す。
    """
    from modules.analyzer import is_question_or_noise

    incomplete_tails = (" to", " and", " but", " or", " the", " a", " an", " that", " if", " so", " because", " pretty")
    out: list[int] = []
    for i, (s, e, t) in enumerate(segs):
        dur = e - s
        clean_t = t.strip()
        if is_question_or_noise(clean_t) or s < min_offset or not (min_dur <= dur <= max_dur):
            continue
        # 文の途中でぶつ切りになっているセグメント（末尾がカンマや接続詞・不定詞 to 等で終わるもの）はフックから除外
        low = clean_t.rstrip(".,!?;:").lower()
        if clean_t.endswith(",") or any(low.endswith(tail) for tail in incomplete_tails):
            continue
        # 直後のセグメント(1.0秒以内)が疑問文('?')で終わる場合はインタビュアーの質問前フリとみなして除外
        if i + 1 < len(segs) and (segs[i + 1][0] - e <= 1.0) and segs[i + 1][2].strip().endswith("?"):
            continue
        out.append(i)
    return out


def find_missing_indices(chunk_len: int, by_idx: dict[int, list[str]]) -> list[int]:
    """翻訳結果が空（または未返却）のセグメント index リストを返す。"""
    missing: list[int] = []
    for i in range(chunk_len):
        phrases = [p.strip() for p in by_idx.get(i, []) if p and p.strip()]
        if not phrases:
            missing.append(i)
    return missing


def translate_segments_with_meta(
    cfg: dict[str, Any],
    segs: list[tuple[float, float, str]],
    emphasis: list[str],
    title: str = "",
    batch: int = 60,
    retry_fn: Any = None,
    context_summary: str = "",
    audio_bytes: bytes | None = None,
    audio_mime: str = "audio/mp3",
) -> tuple[list[tuple[float, float, str, int]], dict[str, Any]]:
    """(開始,終了,英語) → ((開始,終了,日本語フレーズ,セグメントID) の列, メタ情報 dict)。
    音声バイト列(audio_bytes)が渡された場合は音声も同時にモデルへ入力し、Whisperの誤認識を補正する。
    """
    from google import genai
    from google.genai import types
    from modules.analyzer import normalize_annotation, normalize_cta, normalize_two_line_title

    if not segs:
        return [], {"hook_segment_id": None, "annotation": "", "annotations": [], "cta_text": "", "title_sub": "", "title_main": ""}
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"]) if retry_fn is None else None
    out: list[tuple[float, float, str, int]] = []
    meta: dict[str, Any] = {"hook_segment_id": None, "annotation": "", "annotations": [], "cta_text": "", "title_sub": "", "title_main": ""}
    g = cfg["gemini"]
    ed = cfg.get("editor", {})
    model = g.get("translate_model", g["model"])
    fallback = g["model"]
    cta_max = int(ed.get("cta_max_chars", 15))
    sub_max = int(ed.get("title_sub_max_chars", 12))
    main_max = int(ed.get("title_main_max_chars", 12))
    hook_min = float(g.get("hook_min_sec", 1.5))
    hook_max = float(g.get("hook_max_sec", 3.5))
    hook_offset = float(g.get("hook_min_offset_sec", 10.0))

    full_transcript = "\n".join(f"[{s:.1f}s-{e:.1f}s] {t}" for s, e, t in segs)
    ctx_text = (context_summary or title or "ヒップホップ・インタビュー切り抜き").strip()
    audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=audio_mime) if audio_bytes else None

    for off in range(0, len(segs), batch):
        chunk = segs[off:off + batch]
        hook_cands = eligible_hook_indices(chunk, min_offset=hook_offset if off == 0 else 0.0,
                                           min_dur=hook_min, max_dur=hook_max)
        cand_set = set(hook_cands)
        body = "\n".join(
            f"{i} ({s:.2f}s-{e:.2f}s, {e - s:.2f}s){' [HOOK候補]' if i in cand_set else ''}: {t}"
            for i, (s, e, t) in enumerate(chunk)
        )
        cand_str = ", ".join(str(i) for i in hook_cands) if hook_cands else "なし(null)"

        def _build_contents(prompt_text: str) -> Any:
            return [audio_part, prompt_text] if audio_part is not None else prompt_text

        def _call(m: str):
            assert client is not None
            prompt_text = PROMPT.format(
                title=title or "不明",
                context_summary=ctx_text,
                full_transcript=full_transcript,
                emphasis="、".join(emphasis) or "なし",
                max_idx=len(chunk) - 1,
                hook_candidates=cand_str,
                body=body,
            )
            return client.models.generate_content(
                model=m,
                contents=_build_contents(prompt_text),
                config=types.GenerateContentConfig(response_mime_type="application/json",
                                                   response_schema=TranslationResult, temperature=0.2),
            )

        if retry_fn is not None:
            parsed = retry_fn("initial", chunk, list(range(len(chunk))))
        else:
            try:
                res = with_retry(lambda: _call(model), tries=3, base=4.0)
            except Exception:  # noqa: BLE001 - 高負荷(503)時は標準モデルへフォールバック
                if model == fallback:
                    raise
                log.warning("翻訳モデル %s が高負荷のため %s へフォールバック", model, fallback)
                res = with_retry(lambda: _call(fallback), tries=4, base=4.0)
            parsed = res.parsed or TranslationResult.model_validate_json(res.text)

        if off == 0:
            hid = parsed.hook_segment_id
            if hid is not None and hid in cand_set:
                meta["hook_segment_id"] = off + hid
            elif hid is not None and 0 <= hid < len(chunk) and chunk[hid][0] >= hook_offset and hook_cands:
                nearest = min(hook_cands, key=lambda c_idx: abs(c_idx - hid))
                log.info("hook_segment_id=%s を直近の有効HOOK候補 #%d へスナップ", hid, nearest)
                meta["hook_segment_id"] = off + nearest
            elif hid is not None:
                log.info("Geminiが選んだhook_segment_id=%s は開始10秒以降/1.5〜3.5秒の候補外のため無効化", hid)
            tsub, tmain = normalize_two_line_title(
                getattr(parsed, "title_sub", ""), getattr(parsed, "title_main", ""), "", title,
                sub_max=sub_max, main_max=main_max,
            )
            meta["title_sub"] = tsub
            meta["title_main"] = tmain
            meta["annotation"] = normalize_annotation(parsed.annotation, max_len=22)
            meta["cta_text"] = normalize_cta(parsed.cta_text, max_len=cta_max)

        for ta in (getattr(parsed, "annotations", None) or []):
            norm_t = normalize_annotation(ta.text, max_len=22)
            if norm_t and 0 <= ta.segment_index < len(chunk):
                meta["annotations"].append({
                    "seg_id": off + ta.segment_index,
                    "text": norm_t,
                    "duration_sec": max(2.0, min(5.0, float(ta.duration_sec or 3.5))),
                })

        by_idx: dict[int, list[str]] = {
            s.index: [p.strip() for p in s.phrases if p and p.strip()]
            for s in parsed.segments
        }

        # 翻訳欠落の検知と自動再翻訳（最大2回リトライ）
        missing = find_missing_indices(len(chunk), by_idx)
        for attempt in range(1, 3):
            if not missing:
                break
            log.warning("翻訳欠落を検知(%d件: %s)、自動再翻訳を実行(%d/2)", len(missing), missing, attempt)
            lines = []
            for mi in missing:
                prev_t = chunk[mi - 1][2] if mi > 0 else "(先頭)"
                next_t = chunk[mi + 1][2] if mi + 1 < len(chunk) else "(末尾)"
                st, en, cur_t = chunk[mi]
                lines.append(f"- index={mi} ({st:.2f}s-{en:.2f}s): \"{cur_t}\" [前: \"{prev_t}\" / 後: \"{next_t}\"]")
            retry_body = "\n".join(lines)
            t_idx_str = ", ".join(str(x) for x in missing)

            if retry_fn is not None:
                r_parsed = retry_fn(f"retry_{attempt}", chunk, list(missing))
            else:
                def _call_retry(m: str):
                    assert client is not None
                    retry_prompt_text = RETRY_PROMPT.format(
                        title=title or "不明",
                        context_summary=ctx_text,
                        target_indices=t_idx_str,
                        retry_body=retry_body,
                    )
                    return client.models.generate_content(
                        model=m,
                        contents=_build_contents(retry_prompt_text),
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=MissingTranslationResult,
                            temperature=0.2,
                        ),
                    )
                try:
                    r_res = with_retry(lambda: _call_retry(model), tries=2, base=3.0)
                except Exception:  # noqa: BLE001
                    r_res = with_retry(lambda: _call_retry(fallback), tries=3, base=3.0)
                r_parsed = r_res.parsed or MissingTranslationResult.model_validate_json(r_res.text)

            for s in r_parsed.segments:
                cleaned = [p.strip() for p in s.phrases if p and p.strip()]
                if cleaned:
                    by_idx[s.index] = cleaned
            missing = find_missing_indices(len(chunk), by_idx)

        if missing:
            missing_texts = [f"#{off + i}({chunk[i][0]:.1f}s-{chunk[i][1]:.1f}s): {chunk[i][2]}" for i in missing]
            raise RuntimeError(f"再翻訳後も字幕の翻訳欠落が解消されませんでした: {'; '.join(missing_texts)}")

        for i, (st, en, _t) in enumerate(chunk):
            phrases = by_idx[i]
            seg_id = off + i
            out.extend((s, e, p, seg_id) for s, e, p in allocate_times(st, en, phrases))
    return out, meta


def translate_segments(cfg: dict[str, Any], segs: list[tuple[float, float, str]], emphasis: list[str],
                       title: str = "", batch: int = 60) -> list[tuple[float, float, str, int]]:
    """(開始,終了,英語) → (開始,終了,日本語フレーズ,セグメントID) のトークン列。時間はセグメント内を文字数で按分。"""
    words, _meta = translate_segments_with_meta(cfg, segs, emphasis, title=title, batch=batch)
    return words


def allocate_times(start: float, end: float, phrases: list[str]) -> list[tuple[float, float, str]]:
    """フレーズの文字数比でセグメント時間を按分する。"""
    total = sum(len(p) for p in phrases) or 1
    t = start
    res = []
    for p in phrases:
        d = (end - start) * len(p) / total
        res.append((t, t + d, p))
        t += d
    return res
