"""英語セグメントを日本語字幕フレーズへ翻訳し、単語（フレーズ）単位のタイミングを割り当てる。"""
from __future__ import annotations

import os
from typing import Any

from pydantic import BaseModel, Field

from modules.config import log, with_retry


class TranslatedSegment(BaseModel):
    index: int = Field(description="入力セグメントの番号")
    phrases: list[str] = Field(description="日本語訳を、字幕として読みやすい短いフレーズ（2〜8字程度、文節単位）に分割したもの")


class TranslationResult(BaseModel):
    segments: list[TranslatedSegment]


PROMPT = """あなたはYouTube Shorts向けの字幕翻訳者です。以下は英語動画（動画タイトル:「{title}」）の字幕セグメントです。
日本の視聴者が聞いて自然に感じる、話し言葉の日本語字幕にしてください。

翻訳方針:
- 直訳しない。話者の意図・ニュアンス・ユーモア・皮肉を汲み取り、日本語として自然な言い回しに意訳する。
- スラング・イディオム・ラップ/ヒップホップ用語・婉曲表現は、文字どおりではなく意味とノリが伝わる日本語にする
  （例: "no cap"→「マジで」、"dope"→「ヤバい／最高」、"I'm gonna be under your bed"→「ベッドの下に潜んでやる」のように文脈で解釈）。
- 話者のキャラ（口調・年齢感・ぶっきらぼうさ等）を保つ。ですます調に統一せず、会話のテンポを優先する。
- 相づちや "uh" "you know" 等のフィラーは省略してよい。ただし笑いのためのタメや間は残す。
- 前後の文脈を踏まえて自然な日本語にするが、各 index にはその番号の英語発話に対応する訳だけを入れ、前後のセグメントのセリフを混ぜない（例: 「第10位」のセグメントに次のセリフを含めない）。
- 固有名詞は日本で一般的な表記にする。
- 各セグメントの訳を、文節単位の短いフレーズ（2〜8字程度）の配列に分割して返す。フレーズを連結すると1つの自然な訳文になること。
  フレーズの途中で意味が切れないようにし、1セグメントあたりの合計は原文の発話時間に収まる長さにする。
- 次の強調語は、該当箇所の訳でこの表記のまま独立したフレーズ（または語として連続した形）で使うこと: {emphasis}
- 入力と同じ index を返し、すべてのセグメントを出力する。

{body}
"""


def translate_segments(cfg: dict[str, Any], segs: list[tuple[float, float, str]], emphasis: list[str],
                       title: str = "", batch: int = 60) -> list[tuple[float, float, str, int]]:
    """(開始,終了,英語) → (開始,終了,日本語フレーズ,セグメントID) のトークン列。時間はセグメント内を文字数で按分。"""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    out: list[tuple[float, float, str, int]] = []
    model = cfg["gemini"].get("translate_model", cfg["gemini"]["model"])
    fallback = cfg["gemini"]["model"]
    for off in range(0, len(segs), batch):
        chunk = segs[off:off + batch]
        body = "\n".join(f"{i}: {t}" for i, (_s, _e, t) in enumerate(chunk))
        def _call(m: str):
            return client.models.generate_content(
                model=m,
                contents=PROMPT.format(title=title or "不明", emphasis="、".join(emphasis) or "なし", body=body),
                config=types.GenerateContentConfig(response_mime_type="application/json",
                                                   response_schema=TranslationResult, temperature=0.2),
            )
        try:
            res = with_retry(lambda: _call(model), tries=3, base=4.0)
        except Exception:  # noqa: BLE001 - 高負荷(503)時は標準モデルへフォールバック
            if model == fallback:
                raise
            log.warning("翻訳モデル %s が高負荷のため %s へフォールバック", model, fallback)
            res = with_retry(lambda: _call(fallback), tries=4, base=4.0)
        parsed = res.parsed or TranslationResult.model_validate_json(res.text)
        by_idx = {s.index: s.phrases for s in parsed.segments}
        for i, (st, en, _t) in enumerate(chunk):
            phrases = [p for p in by_idx.get(i, []) if p.strip()]
            if not phrases:
                log.warning("翻訳欠落セグメント: %s", _t)
                continue
            seg_id = off + i
            out.extend((s, e, p, seg_id) for s, e, p in allocate_times(st, en, phrases))
    return out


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
