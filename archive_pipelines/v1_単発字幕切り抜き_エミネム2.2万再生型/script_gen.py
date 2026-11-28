"""制作台本（YAML）の生成・保存・読み込み・ストーリー完結チェック。"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from modules.config import fmt_ts, resolve_path

_FOLLOWUP_PATTERNS = (
    "what you mean",
    "what do you mean",
    "why",
    "how come",
    "for real",
    "really",
)


def has_trailing_followup_question(
    end_sec: float,
    segs: list[tuple[float, float, str]] | None,
    window_sec: float = 3.5,
) -> bool:
    """end_sec 直後にインタビュアーの深掘り質問（『どういう意味？』等）が続いていないかを検知する。"""
    if not segs:
        return False
    for s, _e, text in segs:
        if end_sec - 0.5 <= s <= end_sec + window_sec:
            clean = text.strip().lstrip(">").strip()
            low = clean.lower()
            if clean.endswith("?") or any(p in low for p in _FOLLOWUP_PATTERNS):
                return True
    return False


def snap_end_to_complete_sentence(
    start_sec: float,
    end_sec: float,
    segs: list[tuple[float, float, str]] | None,
    min_sec: float = 10.0,
    max_sec: float = 55.0,
) -> float:
    """end_sec を字幕の文境界に合わせ、次の発話の先頭0.数秒だけが中途半端に混入するのを防ぐ。"""
    if not segs:
        return end_sec
    in_clip = [
        (s, e, t.strip())
        for s, e, t in segs
        if t.strip() and e > start_sec and s < end_sec + 1.5 and (e - start_sec) <= max_sec
    ]
    if not in_clip:
        return end_sec
    # end_sec 付近をまたいでいるセグメントがある場合：
    # 半分以上が end_sec より後ろにはみ出しているなら除外（直前セグメントで切る）、
    # ほぼ言い終わっているならそのセグメントの終了時刻まで伸ばす
    best = None
    for s, e, t in in_clip:
        if e - start_sec < min_sec:
            continue
        if s < end_sec <= e:
            inside = end_sec - s
            outside = e - end_sec
            if outside <= 1.2 and inside >= outside:
                best = e
            else:
                # 直前の有効セグメントを探す
                prev = [pe for ps, pe, _pt in in_clip if pe <= s + 0.1 and pe - start_sec >= min_sec]
                if prev:
                    best = max(prev)
            break
    if best is not None:
        return round(best, 2)
    # end_sec の直前にある文末（.!?）またはセグメント終端へ合わせる
    cands = [e for _s, e, _t in in_clip if e <= end_sec + 0.5 and e - start_sec >= min_sec]
    return round(max(cands), 2) if cands else end_sec


def _safe_name(text: str, max_len: int = 40) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", text).strip(" ._")
    return (cleaned[:max_len].strip(" ._") or "clip")


def extract_dialogue_slice(
    segs: list[tuple[float, float, str]] | None,
    start_sec: float,
    end_sec: float,
) -> list[dict[str, Any]]:
    """区間内の字幕セグメントを台本用の対話リストへ整形する（自動字幕の重複行は除去）。"""
    if not segs:
        return []
    out: list[dict[str, Any]] = []
    last = ""
    for s, e, text in segs:
        t = text.strip()
        if not t or e <= start_sec or s >= end_sec or t == last:
            continue
        last = t
        out.append({
            "time": f"{fmt_ts(max(start_sec, s))}〜{fmt_ts(min(end_sec, e))}",
            "start_sec": round(s, 2),
            "end_sec": round(e, 2),
            "en": t,
            "ja": "",
            "annotation": "",
        })
    return out


def build_script_dict(
    *,
    video_id: str,
    source_title: str,
    clip_data: dict[str, Any],
    segs: list[tuple[float, float, str]] | None = None,
) -> dict[str, Any]:
    """解析結果・背景リサーチ・字幕から人間が読める台本辞書を構築する。"""
    start_s = float(clip_data["start_sec"])
    end_s = float(clip_data["end_sec"])
    return {
        "video_id": video_id,
        "source_title": source_title,
        "format": clip_data.get("clip_type", "single"),
        "viral_score": int(clip_data.get("viral_score", 0)),
        "background_research": clip_data.get("background_research") or "",
        "story_check": {
            "setup": clip_data.get("story_setup") or "",
            "punchline": clip_data.get("story_punchline") or "",
            "is_complete": bool(clip_data.get("is_story_complete", True)),
            "viral_reason": clip_data.get("viral_reason") or "",
        },
        "title_selection": {
            "trigger": clip_data.get("title_trigger") or "",
            "candidates": list(clip_data.get("title_candidates") or []),
            "score_reason": clip_data.get("title_score_reason") or "",
        },
        "title": clip_data["title"],
        "title_sub": clip_data.get("title_sub") or "",
        "title_main": clip_data.get("title_main") or "",
        "headline": clip_data.get("headline") or "",
        "bottom_comment": clip_data.get("bottom_comment") or "",
        "cta_text": clip_data.get("cta_text") or "",
        "bgm_query": clip_data.get("bgm_query") or "",
        "emphasis_words": list(clip_data.get("emphasis_words") or []),
        "description": clip_data.get("description") or "",
        "scenes": [
            {
                "part": 1,
                "start_sec": round(start_s, 2),
                "end_sec": round(end_s, 2),
                "duration_sec": round(max(0.0, end_s - start_s), 2),
                "hook_start_sec": round(float(clip_data.get("hook_start_sec", start_s)), 2),
                "hook_end_sec": round(float(clip_data.get("hook_end_sec") or clip_data.get("hook_start_sec", start_s)), 2),
            }
        ],
        "dialogue": extract_dialogue_slice(segs, start_s, end_s),
    }


def save_clip_script(cfg: dict[str, Any], clip_id: int, script_data: dict[str, Any]) -> Path:
    """台本辞書を scripts/<clip_id:03d>_<title>.yaml へ保存しパスを返す。"""
    sdir = resolve_path(cfg.get("paths", {}).get("scripts_dir", "scripts"))
    sdir.mkdir(parents=True, exist_ok=True)
    # 同じ clip_id の旧台本ファイルがあれば上書き整理
    for old in sdir.glob(f"{clip_id:03d}_*.yaml"):
        old.unlink(missing_ok=True)
    out = sdir / f"{clip_id:03d}_{_safe_name(str(script_data.get('title', 'clip')))}.yaml"
    body = yaml.safe_dump(script_data, allow_unicode=True, sort_keys=False, width=120)
    out.write_text(body, encoding="utf-8")
    return out


def load_clip_script(script_path: str | Path | None) -> dict[str, Any] | None:
    """台本YAMLを読み込む（存在しない・不正時は None）。"""
    if not script_path:
        return None
    p = Path(script_path)
    if not p.is_absolute():
        p = resolve_path(str(p))
    if not p.exists():
        return None
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def populate_script_translations(
    cfg: dict[str, Any],
    video_id: str,
    script_data: dict[str, Any],
    segs: list[tuple[float, float, str]] | None,
) -> dict[str, Any]:
    """台本生成段階で採用区間の音声(あれば)＋字幕から日本語訳と注釈を埋め込む。"""
    from modules import editor, translate, watcher
    from modules.config import ffmpeg_bin, log, run

    dialogue = script_data.get("dialogue") or []
    if not dialogue:
        return script_data

    clip_segs = [(float(d["start_sec"]), float(d["end_sec"]), str(d["en"])) for d in dialogue]
    audio_bytes: bytes | None = None
    local_mp4 = watcher.find_local_source_mp4(cfg, video_id)
    if local_mp4 is not None and script_data.get("scenes"):
        sc0 = script_data["scenes"][0]
        st_s, en_s = float(sc0["start_sec"]), float(sc0["end_sec"])
        tmp_mp3 = resolve_path(cfg["paths"]["work_dir"]) / f"script_{video_id}_{int(st_s)}.mp3"
        try:
            tmp_mp3.parent.mkdir(parents=True, exist_ok=True)
            run([
                ffmpeg_bin(cfg), "-y", "-ss", f"{st_s:.2f}", "-to", f"{en_s:.2f}",
                "-i", str(local_mp4), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(tmp_mp3),
            ], check=False)
            if tmp_mp3.exists() and 0 < tmp_mp3.stat().st_size <= 4_000_000:
                audio_bytes = tmp_mp3.read_bytes()
        except Exception as e:  # noqa: BLE001
            log.debug("台本用音声抽出をスキップ (%s): %s", video_id, e)
        finally:
            tmp_mp3.unlink(missing_ok=True)

    ctx = " / ".join(
        x for x in (
            script_data.get("title"),
            script_data.get("background_research"),
            (script_data.get("story_check") or {}).get("punchline"),
        ) if x
    )
    try:
        words, meta = translate.translate_segments_with_meta(
            cfg,
            clip_segs,
            list(script_data.get("emphasis_words") or []),
            title=str(script_data.get("title") or ""),
            context_summary=ctx,
            audio_bytes=audio_bytes,
        )
        ja_by_sid: dict[int, list[str]] = {}
        for _s, _e, phrase, sid in words:
            ja_by_sid.setdefault(sid, []).append(phrase)
        ann_by_sid = {int(a["seg_id"]): str(a["text"]) for a in (meta.get("annotations") or []) if "seg_id" in a}
        for idx, d in enumerate(dialogue):
            if idx in ja_by_sid:
                d["ja"] = "".join(ja_by_sid[idx])
            if idx in ann_by_sid:
                d["annotation"] = ann_by_sid[idx]
    except Exception as e:  # noqa: BLE001
        log.warning("台本段階の事前翻訳をスキップ (%s): %s", video_id, e)
    return script_data
