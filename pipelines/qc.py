"""できたショート動画の品質管理（QC）チェックツール.

チェック項目:
  1. ファイル/ストリーム検査（解像度1080x1920, 映像/音声尺差, 再生時間）
  2. 音声品質検査（音量レベル, 長尺無音検出, merged_a.wavとの音ズレ相互相関）
  3. 台本/字幕/画像検査（禁止ワード, ナレーション数, 長文はみ出しリスク, ASS時刻整合性,
     インタビュー字幕カバー率, 代表曲歌詞同期, フック画像/彩度/枚数）
  4. 映像検査（黒画面フレーム検出）

使い方:
  python pipelines/qc.py <mp4_path> [--job-dir <dir>] [--json-out <path>]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from modules.config import ffmpeg_bin, load_settings, resolve_path
from pipelines.script import NG_WORDS, UNNATURAL_PHRASES


def ffprobe_json(path: Path) -> dict[str, Any]:
    res = subprocess.run([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path),
    ], capture_output=True, text=True, check=True)
    return json.loads(res.stdout)


def check_media_streams(mp4_path: Path) -> tuple[list[str], list[str], dict[str, Any]]:
    errors: list[str] = []
    warnings: list[str] = []
    meta: dict[str, Any] = {}

    if not mp4_path.exists():
        return [f"ファイルが存在しません: {mp4_path}"], warnings, meta
    size = mp4_path.stat().st_size
    meta["size_bytes"] = size
    if size < 500_000:
        errors.append(f"ファイルサイズが小さすぎます: {size} bytes")

    info = ffprobe_json(mp4_path)
    streams = info.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    if not v_stream:
        errors.append("映像ストリームがありません")
        return errors, warnings, meta
    if not a_stream:
        errors.append("音声ストリームがありません")

    w, h = int(v_stream.get("width", 0)), int(v_stream.get("height", 0))
    meta["width"], meta["height"] = w, h
    if (w, h) != (1080, 1920):
        errors.append(f"解像度が 1080x1920 ではありません: {w}x{h}")

    v_dur = float(v_stream.get("duration") or info.get("format", {}).get("duration") or 0.0)
    a_dur = float(a_stream.get("duration") or v_dur) if a_stream else 0.0
    meta["video_duration"] = round(v_dur, 4)
    meta["audio_duration"] = round(a_dur, 4)

    if a_stream and abs(v_dur - a_dur) > 0.15:
        errors.append(f"映像と音声の尺差が大きすぎます: v={v_dur:.3f}s, a={a_dur:.3f}s")
    if v_dur < 20.0 or v_dur > 75.0:
        warnings.append(f"動画尺が推奨範囲(20〜75s)外です: {v_dur:.2f}s")

    return errors, warnings, meta


def check_audio_quality(ff: str, mp4_path: Path, build_dir: Path | None) -> tuple[list[str], list[str], dict[str, Any]]:
    errors: list[str] = []
    warnings: list[str] = []
    meta: dict[str, Any] = {}

    with tempfile.TemporaryDirectory() as td:
        wav_p = Path(td) / "qc_audio.wav"
        subprocess.run([
            ff, "-y", "-v", "error", "-i", str(mp4_path), "-vn", "-ar", "48000", "-ac", "1", str(wav_p),
        ], check=True)
        with wave.open(str(wav_p), "rb") as w:
            sr = w.getframerate()
            n = w.getnframes()
            samples = struct.unpack(f"<{n}h", w.readframes(n))

    if not samples:
        return ["音声サンプルが空です"], warnings, meta

    peak = max(abs(x) for x in samples)
    meta["audio_peak_int16"] = peak
    if peak < 1500:
        errors.append(f"音声全体の音量が極端に小さいです (peak={peak})")

    # 1.5秒以上の連続無音区間を検出（BGMありの場合は閾値を低めに設定）
    step = sr // 20  # 50ms
    sil_runs: list[tuple[float, float]] = []
    in_sil = False
    sil_st = 0.0
    for i in range(0, len(samples), step):
        pk = max(abs(x) for x in samples[i:i + step])
        if pk < 120:
            if not in_sil:
                in_sil = True
                sil_st = i / sr
        else:
            if in_sil:
                dur = i / sr - sil_st
                if dur >= 1.5:
                    sil_runs.append((round(sil_st, 2), round(i / sr, 2)))
                in_sil = False
    meta["long_silences"] = sil_runs
    if sil_runs:
        warnings.append(f"1.5秒以上の無音区間があります: {sil_runs}")

    # build_dir に merged_a.wav がある場合は音ズレ相互相関チェック
    if build_dir and (build_dir / "merged_a.wav").exists():
        with wave.open(str(build_dir / "merged_a.wav"), "rb") as w1:
            s1 = struct.unpack(f"<{w1.getnframes() * 2}h", w1.readframes(w1.getnframes()))[::2]
        d1 = [s1[i] for i in range(0, len(s1), 48)]
        d2 = [samples[i] for i in range(0, len(samples), 48)]
        lags: dict[str, int] = {}
        total_sec = int(min(len(d1), len(d2)) // 1000)
        for st_s in range(0, max(1, total_sec - 5), 15):
            en_s = min(total_sec, st_s + 10)
            if en_s - st_s < 4:
                continue
            a = d1[st_s * 1000:en_s * 1000]
            best_lag, best_c = 0, -1e30
            for lag in range(-2000, 2001, 10):
                b_st = st_s * 1000 + lag
                if b_st < 0 or b_st + len(a) > len(d2):
                    continue
                c = sum(a[k] * d2[b_st + k] for k in range(0, len(a), 5))
                if c > best_c:
                    best_c, best_lag = c, lag
            lags[f"{st_s}-{en_s}s"] = best_lag
            if abs(best_lag) > 40:
                errors.append(f"音ズレ検出 ({st_s}-{en_s}s): lag={best_lag:+d}ms")
        meta["audio_sync_lags_ms"] = lags

    return errors, warnings, meta


def _norm_en_words(text: str) -> set[str]:
    """英語テキストから比較用の小文字単語集合（2文字以上）を抽出する."""
    cleaned = re.sub(r"['’`]", "", text.replace("\\N", " ").lower())
    return {w for w in re.findall(r"[a-z0-9]+", cleaned) if len(w) >= 2}


def _merge_intervals(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[tuple[float, float]] = [ordered[0]]
    for st, en in ordered[1:]:
        if st <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(merged[-1][1], en))
        else:
            merged.append((st, en))
    return merged


def _extract_whisper_text_for_range(mw_raw: Any, ss: float, dur: float) -> str:
    """music_whisper.json から [ss, ss+dur] 区間の書き起こし英語テキストを抽出する."""
    segs = mw_raw if isinstance(mw_raw, list) else (mw_raw.get("segments", []) if isinstance(mw_raw, dict) else [])
    en = ss + dur
    words_collected: list[str] = []
    segs_collected: list[str] = []
    for seg in segs:
        if not isinstance(seg, dict):
            continue
        wlist = seg.get("words")
        if isinstance(wlist, list) and wlist:
            for w in wlist:
                if not isinstance(w, dict):
                    continue
                ws = float(w.get("start", seg.get("start", 0.0)))
                we = float(w.get("end", seg.get("end", ws)))
                if max(ss - 0.25, ws) < min(en + 0.25, we):
                    wt = str(w.get("word") or w.get("text") or "").strip()
                    if wt:
                        words_collected.append(wt)
        else:
            s_st = float(seg.get("start", 0.0))
            s_en = float(seg.get("end", s_st))
            if max(ss, s_st) < min(en, s_en):
                st_txt = str(seg.get("text") or "").strip()
                if st_txt:
                    segs_collected.append(st_txt)
    if words_collected:
        return " ".join(words_collected)
    return " ".join(segs_collected)


def check_script_and_subs(job_dir: Path | None, video_dur: float) -> tuple[list[str], list[str], dict[str, Any]]:
    errors: list[str] = []
    warnings: list[str] = []
    meta: dict[str, Any] = {}
    if not job_dir:
        return errors, warnings, meta

    facts_p = job_dir / "facts.json"
    facts_data: dict[str, Any] | None = None
    if facts_p.exists():
        facts_data = json.loads(facts_p.read_text(encoding="utf-8"))
        facts_clip_gaps: list[dict[str, Any]] = []
        for fc in facts_data.get("clips", []):
            cdur = float(fc.get("end_sec", 0.0)) - float(fc.get("start_sec", 0.0))
            mx_e = max((float(ln.get("rel_e", 0.0)) for ln in (fc.get("lines") or [])), default=0.0)
            if cdur > 0:
                facts_clip_gaps.append({
                    "clip_id": fc.get("clip_id"),
                    "dur": round(cdur, 2),
                    "max_rel_e": round(mx_e, 2),
                    "gap": round(max(0.0, cdur - mx_e), 2),
                })
        if facts_clip_gaps:
            meta["facts_clip_gaps"] = facts_clip_gaps

    sc: dict[str, Any] | None = None
    script_p = job_dir / "script.json"
    has_video_clip_entry = False
    music_entries: list[dict[str, Any]] = []
    hook_expects_imgs = (False, False)
    if script_p.exists():
        sc = json.loads(script_p.read_text(encoding="utf-8"))
        timeline = sc.get("timeline", [])
        nars = [x for x in timeline if x.get("type") == "narration"]
        has_video_clip_entry = any(x.get("type") == "video_clip" for x in timeline)
        music_entries = [x for x in timeline if x.get("type") == "music_clip"]
        meta["narration_count"] = len(nars)
        if not (5 <= len(nars) <= 10):
            warnings.append(f"ナレーション数が推奨範囲(6〜9個)外です: {len(nars)}")

        all_texts = [str(sc.get("title", ""))]
        speak_texts_all: list[str] = []
        for n in nars:
            all_texts.append(str(n.get("disp_text", "")))
            sp_n = str(n.get("speak_text", ""))
            speak_texts_all.append(sp_n)
            for sub in (n.get("hook_parts") or []) + (n.get("chunks") or []):
                all_texts.append(str(sub.get("disp_text", "")))
                speak_texts_all.append(str(sub.get("speak_text", "")))
        joined = "\n".join(all_texts)
        joined_all = "\n".join(all_texts + speak_texts_all)
        found_ng = [w for w in NG_WORDS if w in joined]
        meta["ng_words_found"] = found_ng
        if found_ng:
            errors.append(f"禁止ワードが含まれています: {found_ng}")

        found_unnatural = [w for w in UNNATURAL_PHRASES if w in joined_all]
        meta["unnatural_phrases_found"] = found_unnatural
        if found_unnatural:
            errors.append(f"不自然な直訳表現・誤読ワードが含まれています: {found_unnatural}")

        dup_particles = re.findall(r"([ぁ-んァ-ン一-龥]+)(をを|がが(?!いしゃ|く|かり|い|わ|た|み|ね)|にに|へへ|でで)", joined_all)
        if dup_particles:
            warnings.append(f"連続助詞/文字重複の誤字・誤読疑いがあります: {[''.join(p) for p in dup_particles]}")

        for idx, n in enumerate(nars):
            sp = str(n.get("speak_text", ""))
            if re.search(r"\d{3,4}年", sp):
                warnings.append(f"nar[{idx}] speak_text に漢数字/ひらがな未変換の年号があります: {sp}")

        hook_entry = next((x for x in nars if x.get("is_hook")), nars[0] if nars else None)
        if hook_entry:
            hp = hook_entry.get("hook_parts") or []
            base_vq = str(hook_entry.get("visual_query") or "").strip()
            skip_markers = {"none", "self_video", "broll", "person_video", "main_video"}
            if isinstance(hp, list) and len(hp) == 3:
                vq1 = str(hp[1].get("visual_query") or base_vq).strip()
                vq2 = str(hp[2].get("visual_query") or base_vq).strip()
                hook_expects_imgs = (bool(vq1 and vq1.lower() not in skip_markers), bool(vq2 and vq2.lower() not in skip_markers))

    ass_p = job_dir / "build" / "subs.ass"
    if ass_p.exists():
        def to_sec(t: str) -> float:
            h, m, s = t.split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)

        over_lines: list[str] = []
        bad_timings: list[str] = []
        layout_issues: list[str] = []
        styles_seen: set[str] = set()
        ass_events: list[tuple[float, float, str, str]] = []

        for line in ass_p.read_text(encoding="utf-8").splitlines():
            if not line.startswith("Dialogue:"):
                continue
            parts = line.split(",", 9)
            st, en, style = to_sec(parts[1]), to_sec(parts[2]), parts[3]
            styles_seen.add(style)
            raw_text = parts[9]
            txt = re.sub(r"\{[^}]*\}", "", raw_text)
            ass_events.append((st, en, style, txt))

            # \move(x1,y1,x2,y2,...) または \pos(x,y) から表示位置を取得
            m_move = re.search(r"\\move\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", raw_text)
            m_pos = re.search(r"\\pos\(\s*(\d+)\s*,\s*(\d+)", raw_text)
            px, py = (int(m_move.group(3)), int(m_move.group(4))) if m_move else ((int(m_pos.group(1)), int(m_pos.group(2))) if m_pos else (None, None))

            if en <= st:
                bad_timings.append(f"{style}: {st:.2f}->{en:.2f}")
            if en > video_dur + 0.15:
                bad_timings.append(f"{style} exceeds dur: {en:.2f} > {video_dur:.2f}")

            if style == "NarMid":
                if "\\N" in txt:
                    layout_issues.append(f"NarMid に改行が含まれています: {txt}")
                if (px, py) != (540, 960):
                    layout_issues.append(f"NarMid の位置が動画中央(540,960)ではありません: {(px, py)}")
                if len(txt) > 16:
                    over_lines.append(f"{style}(16文字超): {txt}")
            elif style == "ArtJa":
                if (px, py) != (540, 1185):
                    layout_issues.append(f"ArtJa の位置が動画下部(540,1185)ではありません: {(px, py)}")
                for seg in txt.split("\\N"):
                    if len(seg) > 18:
                        over_lines.append(f"{style}(18文字超): {seg}")
            elif style == "LyricJa":
                for seg in txt.split("\\N"):
                    if len(seg) > 20:
                        over_lines.append(f"{style}: {seg}")
            elif style in ("ArtEn", "LyricEn"):
                for seg in txt.split("\\N"):
                    if len(seg) > 50:
                        over_lines.append(f"{style}: {seg}")

        missing_hook = [s for s in ("HookWhite", "HookYellow", "HookRed") if s not in styles_seen]
        meta["hook_styles_present"] = sorted(s for s in styles_seen if s.startswith("Hook"))
        if missing_hook:
            errors.append(f"冒頭3段フックのスタイルが不足しています: {missing_hook}")
        if bad_timings:
            errors.append(f"ASS字幕タイミング不備: {bad_timings[:5]}")
        if layout_issues:
            errors.append(f"レイアウト/配置基準違反: {layout_issues[:5]}")
        if over_lines:
            warnings.append(f"1行文字数超過(左右はみ出しリスク): {over_lines}")

        # インタビュー区間(ArtJa)の翻訳字幕カバー率チェック
        ordered_evs = sorted(ass_events, key=lambda x: (x[0], 0 if x[2] == "ArtJa" else 1))
        artja_gaps: list[dict[str, Any]] = []
        if has_video_clip_entry and "ArtJa" not in styles_seen:
            errors.append("video_clip が存在しますが翻訳字幕(ArtJa)が出力されていません")
        idx_ev = 0
        while idx_ev < len(ordered_evs):
            if ordered_evs[idx_ev][2] != "ArtJa":
                idx_ev += 1
                continue
            prev_end = max((ev[1] for ev in ordered_evs[:idx_ev]), default=0.0)
            grp_start_idx = idx_ev
            while idx_ev < len(ordered_evs) and ordered_evs[idx_ev][2] == "ArtJa":
                idx_ev += 1
            grp = ordered_evs[grp_start_idx:idx_ev]
            next_start = ordered_evs[idx_ev][0] if idx_ev < len(ordered_evs) else video_dur
            clip_eff_start = prev_end + 0.14 if grp_start_idx > 0 else 0.0
            clip_eff_end = max(clip_eff_start, next_start - 0.14)

            merged = _merge_intervals([(g[0], g[1]) for g in grp])
            # 先頭・内部・末尾の無字幕空白をチェック
            if merged[0][0] - clip_eff_start >= 1.0:
                gap = round(merged[0][0] - clip_eff_start, 2)
                artja_gaps.append({"start": round(clip_eff_start, 2), "end": round(merged[0][0], 2), "gap": gap})
            for k in range(len(merged) - 1):
                if merged[k + 1][0] - merged[k][1] >= 1.0:
                    gap = round(merged[k + 1][0] - merged[k][1], 2)
                    artja_gaps.append({"start": round(merged[k][1], 2), "end": round(merged[k + 1][0], 2), "gap": gap})
            if clip_eff_end - merged[-1][1] >= 1.0:
                gap = round(clip_eff_end - merged[-1][1], 2)
                artja_gaps.append({"start": round(merged[-1][1], 2), "end": round(clip_eff_end, 2), "gap": gap})

        meta["video_clip_sub_gaps"] = artja_gaps
        for g in artja_gaps:
            errors.append(f"インタビュー区間(ArtJa)に {g['gap']:.2f}秒 の無字幕空白があります ({g['start']:.2f}s->{g['end']:.2f}s)")

        if music_entries and ("LyricEn" not in styles_seen or "LyricJa" not in styles_seen):
            warnings.append("music_clip が存在しますが LyricEn/LyricJa 字幕が不足しています")

    # 代表曲(music_clip)の実音声と英語歌詞の整合性チェック
    mw_p = job_dir / "music_whisper.json"
    if music_entries and mw_p.exists():
        try:
            mw_raw = json.loads(mw_p.read_text(encoding="utf-8"))
        except Exception:
            mw_raw = None
        if mw_raw is not None:
            lyric_checks: list[dict[str, Any]] = []
            for m_idx, me in enumerate(music_entries):
                m_ss = float(me.get("ss", 0.0))
                m_dur = float(me.get("dur", 4.0))
                lyric_en = " ".join(str(ln.get("en", "")) for ln in (me.get("lines") or []))
                whisper_txt = _extract_whisper_text_for_range(mw_raw, m_ss, m_dur)
                l_words = _norm_en_words(lyric_en)
                w_words = _norm_en_words(whisper_txt)
                common = l_words & w_words
                ratio = round(len(common) / max(1, min(len(l_words), len(w_words))), 3) if (l_words and w_words) else 0.0
                lyric_checks.append({
                    "index": m_idx,
                    "ss": m_ss,
                    "dur": m_dur,
                    "overlap_ratio": ratio,
                    "common_words": sorted(common),
                    "whisper_text": whisper_txt,
                    "lyric_en": lyric_en,
                })
                if len(w_words) >= 3 and (not l_words or (ratio < 0.25 and len(common) < 2)):
                    errors.append(
                        f"代表曲(music_clip[{m_idx}])の実音声({whisper_txt[:60]})と英語歌詞字幕({lyric_en[:60]})が一致していません (overlap={ratio:.2f})"
                    )
                elif len(w_words) == 0 and len(l_words) >= 3:
                    warnings.append(f"代表曲(music_clip[{m_idx}] ss={m_ss:.1f}s)区間でボーカルが検出されませんでした")
            meta["music_lyric_sync"] = lyric_checks

    build_dir = job_dir / "build"
    if build_dir.exists():
        v_cuts = list(build_dir.glob("v_*.mp4"))
        meta["video_cut_count"] = len(v_cuts)
        if len(v_cuts) < 15:
            warnings.append(f"映像カット切り替え回数が少ないです(15カット未満): {len(v_cuts)}")

    img_dir = job_dir / "images"
    if img_dir.exists():
        low_sat_imgs: list[str] = []
        img_sats: dict[str, float] = {}
        for img_p in sorted(img_dir.glob("*.jpg")):
            try:
                with Image.open(img_p) as im:
                    sat = round(ImageStat.Stat(im.convert("HSV")).mean[1], 1)
                img_sats[img_p.name] = sat
                if sat < 38.0:
                    low_sat_imgs.append(f"{img_p.name}(sat={sat})")
            except Exception:
                pass
        broll_files = list(job_dir.glob("broll_*.mp4"))
        meta["image_saturations"] = img_sats
        meta["image_count"] = len(img_sats)
        meta["broll_count"] = len(broll_files)
        if low_sat_imgs:
            warnings.append(f"彩度が極端に低い(白黒・セピア調疑い)画像があります(基準38.0未満): {low_sat_imgs}")
        if sc is not None and not broll_files and len(img_sats) < 5:
            warnings.append(f"採用された静止画枚数が少なすぎます(5枚未満): {len(img_sats)}枚")

        missing_hooks: list[str] = []
        if not broll_files:
            for idx_h, exp in enumerate(hook_expects_imgs, start=1):
                hp = img_dir / f"hook_img_{idx_h}.jpg"
                if exp and (not hp.exists() or hp.stat().st_size <= 5000):
                    missing_hooks.append(hp.name)
        meta["missing_hook_images"] = missing_hooks
        if missing_hooks:
            warnings.append(f"フック用静止画が欠落しています: {missing_hooks}")
    elif sc is not None:
        warnings.append("images ディレクトリが存在しません")

    return errors, warnings, meta


def check_visual_frames(ff: str, mp4_path: Path, video_dur: float) -> tuple[list[str], list[str], dict[str, Any]]:
    errors: list[str] = []
    warnings: list[str] = []
    meta: dict[str, Any] = {}
    if video_dur <= 1.0:
        return errors, warnings, meta

    sample_times = [round(video_dur * r, 2) for r in (0.08, 0.25, 0.50, 0.75, 0.92)]
    dark_frames: list[float] = []
    with tempfile.TemporaryDirectory() as td:
        for t in sample_times:
            img_p = Path(td) / f"f_{t}.jpg"
            subprocess.run([
                ff, "-y", "-v", "error", "-ss", str(t), "-i", str(mp4_path), "-frames:v", "1", str(img_p),
            ], check=True)
            if img_p.exists():
                with Image.open(img_p) as im:
                    gray = im.convert("L")
                    mean_luma = ImageStat.Stat(gray).mean[0]
                    center_crop = gray.crop((0, int(im.height * 0.22), im.width, int(im.height * 0.62)))
                    center_luma = ImageStat.Stat(center_crop).mean[0]
                    if mean_luma < 8.0 or center_luma < 12.0:
                        dark_frames.append(t)
    meta["sampled_times"] = sample_times
    meta["dark_frames"] = dark_frames
    if dark_frames:
        warnings.append(f"極端に暗い(黒画面に近い)サンプルフレームがあります: {dark_frames}")
    return errors, warnings, meta


def run_qc(mp4_path: Path, job_dir: Path | None = None, json_out: Path | None = None) -> dict[str, Any]:
    cfg = load_settings()
    ff = ffmpeg_bin(cfg)

    all_errors: list[str] = []
    all_warnings: list[str] = []
    details: dict[str, Any] = {"file": str(mp4_path)}

    e1, w1, m1 = check_media_streams(mp4_path)
    all_errors += e1
    all_warnings += w1
    details["streams"] = m1

    if mp4_path.exists() and not e1:
        build_dir = (job_dir / "build") if job_dir else None
        e2, w2, m2 = check_audio_quality(ff, mp4_path, build_dir)
        all_errors += e2
        all_warnings += w2
        details["audio"] = m2

        e3, w3, m3 = check_script_and_subs(job_dir, m1.get("video_duration", 0.0))
        all_errors += e3
        all_warnings += w3
        details["script_subs"] = m3

        e4, w4, m4 = check_visual_frames(ff, mp4_path, m1.get("video_duration", 0.0))
        all_errors += e4
        all_warnings += w4
        details["visual"] = m4

    status = "FAIL" if all_errors else ("WARN" if all_warnings else "PASS")
    report = {
        "status": status,
        "errors": all_errors,
        "warnings": all_warnings,
        "details": details,
    }
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="生成動画の品質管理（QC）チェック")
    ap.add_argument("mp4", help="チェック対象のMP4ファイルパス")
    ap.add_argument("--job-dir", default=None, help="作業ディレクトリ（script.json / build/subs.ass 等の検査用）")
    ap.add_argument("--json-out", default=None, help="QCレポートJSONの保存先")
    args = ap.parse_args()

    mp4_p = resolve_path(args.mp4)
    jd = resolve_path(args.job_dir) if args.job_dir else None
    jo = resolve_path(args.json_out) if args.json_out else None
    rep = run_qc(mp4_p, job_dir=jd, json_out=jo)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    raise SystemExit(1 if rep["status"] == "FAIL" else 0)
