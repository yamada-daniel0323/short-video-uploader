"""解説型パイプライン共通 Gemini JSON 呼び出しヘルパー."""
from __future__ import annotations

import json
import os
import re
from typing import Any

from modules.config import load_settings, log, with_retry


def call_gemini_json(prompt: str, prefer_pro: bool = False) -> Any:
    """Gemini API を呼び出して JSON レスポンスをパースして返す。"""
    from google import genai
    from google.genai import types

    cfg = load_settings()
    g = cfg.get("gemini", {})
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("環境変数 GEMINI_API_KEY が設定されていません")

    client = genai.Client(api_key=api_key)
    models = []
    if prefer_pro:
        models.append(g.get("translate_model", "gemini-2.5-flash"))
    models.append(g.get("model", "gemini-2.5-flash-lite"))
    for m in g.get("fallback_models", ["gemini-2.5-flash", "gemini-2.5-flash-lite"]):
        if m not in models:
            models.append(m)

    last_err: Exception | None = None
    for model_name in models:
        try:
            res = with_retry(
                lambda m=model_name: client.models.generate_content(
                    model=m,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.4,
                    ),
                ),
                tries=2,
                base=2.0,
            )
            text = (res.text or "").strip()
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
            return json.loads(text)
        except Exception as e:
            log.warning("Gemini 呼び出し失敗 (%s): %s", model_name, e)
            last_err = e
    raise RuntimeError(f"すべての Gemini モデルで失敗しました: {last_err}")
