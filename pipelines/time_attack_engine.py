"""タイムアタック型 Step 2〜4 エンジン: 音声合成・尺同期・2段階ミキシング・統一UI＆2色ASS字幕レンダリング."""
from __future__ import annotations

import json
import math
import re
import shutil
import struct
import subprocess
import unicodedata
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from modules.config import load_settings, log, resolve_path, ytdlp_cmd
from modules.editor import ass_time, ffmpeg_bin, probe_duration
from pipelines.explainer_engine import (
    FPS,
    SAMPLE_RATE,
    VOICEVOX_PITCH,
    VOICEVOX_SPEAKER_ID,
    ass_fontsdir_opt,
    ensure_voicevox,
    vv_audio_query,
)


@dataclass
class TimeAttackRenderResult:
    output_mp4: Path
    setup_duration: float
    drop_duration: float
    total_duration: float
    setup_frames: int
    drop_frames: int
    total_frames: int
    atempo_applied: float
    audio_duration_raw: float
    audio_duration_synced: float
    bgm_used: Path
    ass_path: Path
    video_top_y: int
    video_bottom_y: int


# --- ナレーション分割 & 読み正規化 --------------------------------------------

_EN_KANA_MAP = {
    "lil wayne": "リルウェイン",
    "eminem": "エミネム",
    "drake": "ドレイク",
    "kanye west": "カニエウェスト",
    "kanye": "カニエ",
    "ice cube": "アイスキューブ",
    "snoop dogg": "スヌープドッグ",
    "kendrick lamar": "ケンドリックラマー",
    "50 cent": "フィフティセント",
    "tupac": "トゥーパック",
    "2pac": "トゥーパック",
    "jay-z": "ジェイジー",
    "tyler": "タイラー",
    "juice wrld": "ジュースワールド",
    "travis scott": "トラヴィススコット",
    "21 savage": "トゥエンティワンサヴェージ",
    "hiphop": "ヒップホップ",
    "hip hop": "ヒップホップ",
    "rap": "ラップ",
    "live": "ライブ",
    "youtube": "ユーチューブ",
}


def normalize_for_tts(text: str) -> str:
    """VOICEVOX 読み上げ用に中黒(・)や不要記号を除去・正規化する。"""
    # 全角英数字・記号等を先に正規化しつつ長音記号「ー」は維持
    s = unicodedata.normalize("NFKC", (text or "").replace("\r\n", "").replace("\n", "").strip())
    for en, kana in sorted(_EN_KANA_MAP.items(), key=lambda kv: len(kv[0]), reverse=True):
        s = re.sub(rf"(?<![A-Za-z0-9]){re.escape(en)}(?![A-Za-z0-9])", kana, s, flags=re.IGNORECASE)
    # 中黒（・/･）を除去して「リル・ウェイン」等の途中途切れを防ぐ
    s = re.sub(r"[・･]", "", s)
    # 括弧・引用符・三点リーダー・ダッシュ・チルダ・疑問/感嘆符・連続ドット・文末ピリオド等を除去
    s = re.sub(r"[「」『』（）()\[\]【】\"'“”‘’…‥―—〜~!?！？]", "", s)
    s = re.sub(r"\.{2,}", "", s)
    s = re.sub(r"(?<!\d)\.(?!\d)", "", s)
    s = re.sub(r"\s+", " ", s).strip(" 、。！？!?")
    return s or re.sub(r"[・･…「」『』\s]+", "", text or "").strip()


def split_narration_chunks(text: str, max_chars: int = 13) -> list[str]:
    """ナレーション本文を 2色ASS字幕用の短いフレーズ列へ分割する（末尾トリガー句を独立保持）。"""
    cleaned = (text or "").replace("\r\n", "\n").replace("\n", "").strip()
    if not cleaned:
        return []

    # 「。」「、」境界および末尾の「…その瞬間…」等を見やすく区切る
    parts = [p for p in re.split(r"(?<=[。、])", cleaned) if p.strip()]
    merged: list[str] = []
    buf = ""
    for p in parts:
        if buf and len(buf) + len(p) <= max_chars:
            buf += p
        else:
            if buf:
                merged.append(buf)
            buf = p
    if buf:
        merged.append(buf)

    final: list[str] = []
    for seg in merged:
        rest = seg
        while len(rest) > max_chars:
            target = len(rest) // 2 if len(rest) <= max_chars * 2 else max_chars
            cut = target
            for off in range(0, min(5, target)):
                for idx in (target - off, target + off):
                    if 2 <= idx <= max_chars and idx < len(rest) and rest[idx - 1] in (
                        "、", "。", "は", "が", "を", "に", "で", "と", "の", "て", "」", "）",
                    ):
                        cut = idx
                        break
                else:
                    continue
                break
            final.append(rest[:cut].strip())
            rest = rest[cut:].strip()
        if rest:
            final.append(rest)
    return final or [cleaned]


# --- 音声ユーティリティ ------------------------------------------------------


def _trim_trailing_silence_wav(wav_path: Path, threshold: int = 160, keep_tail_sec: float = 0.018) -> None:
    """語尾を削らずにWAV末尾の完全無音余白だけを安全にトリミングする。"""
    with wave.open(str(wav_path), "rb") as w:
        nch = w.getnchannels()
        sw = w.getsampwidth()
        sr = w.getframerate()
        frames = w.readframes(w.getnframes())
    if sw != 2 or not frames:
        return
    samples = struct.unpack(f"<{len(frames) // 2}h", frames)
    n_frames = len(samples) // nch
    last_voiced = -1
    for i in range(n_frames - 1, -1, -1):
        frame_peak = max(abs(samples[i * nch + c]) for c in range(nch))
        if frame_peak >= threshold:
            last_voiced = i
            break
    if last_voiced < 0:
        return
    keep_end = min(n_frames, last_voiced + 1 + int(round(keep_tail_sec * sr)))
    if keep_end >= n_frames:
        return
    trimmed = samples[: keep_end * nch]
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(nch)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(struct.pack(f"<{len(trimmed)}h", *trimmed))


def _synthesize_ta_chunk(
    ff: str,
    speak_text: str,
    out_wav: Path,
    *,
    speed_scale: float,
    is_last: bool,
) -> float:
    """VOICEVOXでタイムアタック用チャンクWAVを合成する。"""
    tts_text = normalize_for_tts(speak_text)
    query = vv_audio_query(tts_text)
    query["speedScale"] = speed_scale
    query["pitchScale"] = VOICEVOX_PITCH
    query["intonationScale"] = 1.12
    query["prePhonemeLength"] = 0.01
    query["postPhonemeLength"] = 0.0 if is_last else 0.02

    raw_wav = out_wav.with_name(out_wav.stem + "_raw.wav")
    import urllib.request

    s_url = f"http://127.0.0.1:50021/synthesis?speaker={VOICEVOX_SPEAKER_ID}"
    s_req = urllib.request.Request(
        s_url,
        method="POST",
        data=json.dumps(query).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(s_req, timeout=30) as r:
        raw_wav.write_bytes(r.read())

    _trim_trailing_silence_wav(raw_wav, threshold=160, keep_tail_sec=0.012 if is_last else 0.020)
    raw_dur = probe_duration(ff, raw_wav)
    fade_out_st = max(0.0, raw_dur - 0.008)
    subprocess.run(
        [
            ff, "-y", "-v", "error", "-i", str(raw_wav),
            "-af", (
                "equalizer=f=120:t=q:w=1.2:g=3.0,"
                "acompressor=threshold=-16dB:ratio=2.8:attack=5:release=60,"
                f"afade=t=in:st=0:d=0.006,afade=t=out:st={fade_out_st:.4f}:d=0.008"
            ),
            "-ar", str(SAMPLE_RATE), "-ac", "2", str(out_wav),
        ],
        check=True,
    )
    return probe_duration(ff, out_wav)


def resolve_ta_bgm(cfg: dict[str, Any], bgm_track_name: str) -> Path:
    """指定された BGM トラックを解決する（未存在時は取得または既存ダークビートから生成）。"""
    bgm_dir = resolve_path(cfg["paths"]["work_dir"]) / "bgm"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    cand = bgm_dir / bgm_track_name
    if cand.exists() and cand.stat().st_size > 10_000:
        return cand
    direct = resolve_path(bgm_track_name)
    if direct.exists() and direct.stat().st_size > 10_000:
        return direct

    ff = ffmpeg_bin(cfg)
    # 1. yt-dlp で緊迫・ミニマルなビートを検索し mp3 として保存
    try:
        stem = cand.stem
        out_tpl = str(bgm_dir / f"{stem}.%(ext)s")
        subprocess.run(
            ytdlp_cmd(cfg) + [
                "-x", "--audio-format", "mp3",
                "--match-filter", "duration < 600",
                "--no-playlist",
                "-o", out_tpl,
                "ytsearch1:tense minimal dark trap hip hop instrumental beat",
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
        if cand.exists() and cand.stat().st_size > 10_000:
            log.info("タイムアタック用BGMを取得保存しました: %s", cand.name)
            return cand
    except Exception as e:
        log.warning("タイムアタックBGMのYouTube取得をスキップ (%s): %s", bgm_track_name, e)

    # 2. 既存 work/bgm のインストゥルメンタルから変換生成
    existing = sorted(
        p for p in bgm_dir.glob("*.*")
        if p.suffix.lower() in (".m4a", ".mp3", ".wav") and p.stat().st_size > 20_000
    )
    if existing:
        picked = next(
            (p for p in existing if any(k in p.stem.lower() for k in ("grahams", "power", "crying", "21_savage", "drake"))),
            existing[0],
        )
        subprocess.run(
            [ff, "-y", "-v", "error", "-i", str(picked), "-vn", "-t", "60", "-ar", str(SAMPLE_RATE), "-ac", "2", "-b:a", "192k", str(cand)],
            check=True,
        )
        log.info("既存BGMからタイムアタックBGMを生成しました: %s -> %s", picked.name, cand.name)
        return cand

    # 3. 最終フォールバック: FFmpeg でミニマル緊張パルスを生成
    subprocess.run(
        [
            ff, "-y", "-v", "error", "-f", "lavfi",
            "-i", "aevalsrc=0.35*sin(2*PI*55*t)*exp(-4*mod(t\\,0.5))+0.12*sin(2*PI*110*t)*exp(-12*mod(t\\,0.25)):d=30:s=48000",
            "-ar", str(SAMPLE_RATE), "-ac", "2", "-b:a", "192k", str(cand),
        ],
        check=True,
    )
    return cand


def _measure_loudnorm_stats(ff: str, wav_path: Path, target_i: float = -14.0, target_tp: float = -1.0, target_lra: float = 7.0) -> dict[str, str] | None:
    """loudnorm 第1パスで入力音声のラウドネス統計値を計測する。"""
    proc = subprocess.run(
        [
            ff, "-hide_banner", "-i", str(wav_path),
            "-af", f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:print_format=json",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", proc.stderr, re.DOTALL)
    if not m:
        return None
    try:
        stats = json.loads(m.group(0))
        if any(str(stats.get(k, "")).lower() in ("-inf", "inf", "nan", "") for k in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")):
            return None
        return {k: str(stats[k]) for k in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}
    except Exception:
        return None


def _normalize_audio_with_loudnorm(
    ff: str,
    src_wav: Path,
    dst_wav: Path,
    *,
    target_i: float = -14.0,
    target_tp: float = -1.0,
    target_lra: float = 7.0,
    extra_af: str = "",
) -> None:
    """2パス loudnorm（不可時は1パス）で体感音量を 0dB 基準（-14 LUFS）に揃える。"""
    stats = _measure_loudnorm_stats(ff, src_wav, target_i=target_i, target_tp=target_tp, target_lra=target_lra)
    if stats is not None:
        ln = (
            f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:"
            f"measured_I={stats['input_i']}:measured_TP={stats['input_tp']}:"
            f"measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}:"
            f"offset={stats['target_offset']}:linear=true"
        )
    else:
        ln = f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}"
    af = f"{ln},{extra_af}" if extra_af else ln
    subprocess.run(
        [ff, "-y", "-v", "error", "-i", str(src_wav), "-af", af, "-ar", str(SAMPLE_RATE), "-ac", "2", str(dst_wav)],
        check=True,
    )


def _probe_video_dimensions(ff: str, src_mp4: Path) -> tuple[int, int, float]:
    """元動画の幅・高さ・長さを取得する。"""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-show_entries", "format=duration", "-of", "json", str(src_mp4)],
        capture_output=True, text=True, check=True,
    )
    info = json.loads(proc.stdout)
    st = (info.get("streams") or [{}])[0]
    w = int(st.get("width") or 1280)
    h = int(st.get("height") or 720)
    dur = float((info.get("format") or {}).get("duration") or probe_duration(ff, src_mp4))
    return w, h, dur


def _compute_canvas_geometry(src_w: int, src_h: int) -> tuple[int, int, int, int, int]:
    """1080x1920黒背景中央へ収めるリサイズサイズと上下左右境界 (fg_w, fg_h, left_x, top_y, bottom_y) を計算する。"""
    max_w, max_h = 1080, 1120
    scale = min(max_w / max(1, src_w), max_h / max(1, src_h))
    fg_w = max(2, (int(round(src_w * scale)) // 2) * 2)
    fg_h = max(2, (int(round(src_h * scale)) // 2) * 2)
    left_x = (1080 - fg_w) // 2
    top_y = (1920 - fg_h) // 2
    bottom_y = top_y + fg_h
    return fg_w, fg_h, left_x, top_y, bottom_y


def _allocate_setup_frames(setup_clips: list[dict[str, Any]], total_frames: int) -> list[int]:
    """setup_clips の各要素へ、合計が厳密に total_frames となるようフレーム数を比例配分する。"""
    durs = [max(0.5, float(c["end"]) - float(c["start"])) for c in setup_clips]
    sum_d = sum(durs)
    frames = [max(1, int(round(total_frames * d / sum_d))) for d in durs]
    diff = total_frames - sum(frames)
    if diff != 0:
        # 一番長いクリップ（または最後のクリップ）で端数吸収
        target_idx = max(range(len(frames)), key=lambda i: frames[i])
        frames[target_idx] = max(1, frames[target_idx] + diff)
    # 万が一合計が合わなければ調整
    while sum(frames) != total_frames:
        step = 1 if sum(frames) < total_frames else -1
        for i in range(len(frames) - 1, -1, -1):
            if frames[i] + step >= 1:
                frames[i] += step
                break
    return frames


def _render_ta_video_segment(
    ff: str,
    src_mp4: Path,
    ss: float,
    orig_dur: float,
    n_frames: int,
    out_mp4: Path,
    *,
    fg_w: int,
    fg_h: int,
    has_embedded_subs: bool,
    blur_cfg: dict[str, Any],
    src_total_dur: float,
) -> None:
    """元動画区間を 1080x1920（上下黒帯＋必要時下部boxblur）で厳密 n_frames 分レンダリングする。"""
    need_dur = n_frames / FPS
    vf_parts: list[str] = []

    # 切り出し範囲が足りない場合のみ滑らかリタイム、足りる場合は等速(1.0x)で自然尺を厳密フレーム切り出し
    read_dur = need_dur + 0.3
    if orig_dur >= need_dur - 0.02 and ss + need_dur <= src_total_dur + 0.05:
        pts_expr = "setpts=PTS-STARTPTS,"
    elif orig_dur < need_dur and ss + need_dur <= src_total_dur - 0.05 and (need_dur - orig_dur) <= 1.2:
        pts_expr = "setpts=PTS-STARTPTS,"
    else:
        speed_factor = max(0.75, min(1.35, need_dur / max(0.3, orig_dur)))
        pts_expr = f"setpts={speed_factor:.6f}*(PTS-STARTPTS),"
        read_dur = orig_dur + 0.2

    vf_parts.append(f"{pts_expr}scale={fg_w}:{fg_h},setsar=1")
    core_vf = ",".join(vf_parts)

    if has_embedded_subs:
        y_ratio = float(blur_cfg.get("y_ratio", 0.74))
        h_ratio = float(blur_cfg.get("h_ratio", 0.24))
        crop_y = max(0, (int(round(fg_h * y_ratio)) // 2) * 2)
        crop_h = max(16, min(fg_h - crop_y, (int(round(fg_h * h_ratio)) // 2) * 2))
        max_r = max(2, min(fg_w, crop_h) // 4 - 1)
        luma_r = max(1, min(int(blur_cfg.get("luma_radius", 16)), max_r))
        luma_p = int(blur_cfg.get("luma_power", 4))
        filter_str = (
            f"[0:v]{core_vf}[fg];"
            "[fg]split[fg_base][fg_sub];"
            f"[fg_sub]crop={fg_w}:{crop_h}:0:{crop_y},boxblur={luma_r}:{luma_p}[sub_blur];"
            f"[fg_base][sub_blur]overlay=0:{crop_y},"
            f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,fps={FPS},format=yuv420p[v]"
        )
    else:
        filter_str = (
            f"[0:v]{core_vf},pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,fps={FPS},format=yuv420p[v]"
        )

    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-ss", f"{max(0.0, ss):.3f}", "-t", f"{max(0.5, read_dur):.3f}",
            "-i", str(src_mp4),
            "-an", "-filter_complex", filter_str, "-map", "[v]",
            "-r", str(FPS), "-frames:v", str(n_frames),
            "-video_track_timescale", "90000",
            "-c:v", "libx264", "-preset", "fast", "-crf", "19",
            str(out_mp4),
        ],
        check=True,
    )


def _escape_ass(text: str) -> str:
    return (text or "").replace("{", "｛").replace("}", "｝").replace("\r\n", " ").replace("\n", "\\N")


def _build_ta_ass(
    *,
    source_credit: str,
    header_l1: str,
    header_l2: str,
    narrator_events: list[tuple[float, float, str]],
    drop_events: list[tuple[float, float, str]],
    total_duration: float,
    left_x: int,
    top_y: int,
    bottom_y: int,
) -> str:
    """統一UI（上部2行タイトル・左下引用元）と2色ASS字幕（Narrator白 / Original黄）を生成する。"""
    # 上部黒帯内にバランスよく2行固定タイトルを配置
    y1 = max(160, min(top_y - 290, 360))
    y2 = y1 + 106
    if y2 > top_y - 40:
        y2 = max(y1 + 92, top_y - 50)
        y1 = y2 - 96

    # 中央映像下端のすぐ下に2色字幕、中央映像の内側左下に引用元を配置
    sub_y = min(1480, max(bottom_y + 115, 1365))
    sub_margin_v = max(360, 1920 - sub_y)
    credit_x = left_x + 26
    credit_y = bottom_y - 16

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "WrapStyle: 2",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        # 上部1行目（黄色・極太ゴシック）
        "Style: HeaderYellow,Keifont,78,&H0000E6FF,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,10,3,8,30,30,200,1",
        # 上部2行目（赤色・極太ゴシック）
        "Style: HeaderRed,Keifont,78,&H002222FF,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,10,3,8,30,30,310,1",
        # 中央映像左下クレジット（白文字・小サイズ）
        "Style: Credit,Keifont,28,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,1,1,20,20,20,1",
        # 2色ASS字幕: Setup用 (白文字＋黒縁取り)
        f"Style: Narrator,Keifont,62,&H00FFFFFF,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,8,3,2,50,50,{sub_margin_v},1",
        # 2色ASS字幕: Drop用 (黄文字＋黒縁取り)
        f"Style: Original,Keifont,64,&H0000E6FF,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,8,3,2,50,50,{sub_margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    t0 = ass_time(0.0)
    t_end = ass_time(total_duration)

    def _title_scale(t: str) -> str:
        n = len(t)
        if n >= 14:
            return r"\fscx84\fscy84"
        if n >= 12:
            return r"\fscx92\fscy92"
        return ""

    if header_l1:
        lines.append(
            f"Dialogue: 2,{t0},{t_end},HeaderYellow,,0,0,0,,{{\\pos(540,{y1}){_title_scale(header_l1)}}}{_escape_ass(header_l1)}"
        )
    if header_l2:
        lines.append(
            f"Dialogue: 2,{t0},{t_end},HeaderRed,,0,0,0,,{{\\pos(540,{y2}){_title_scale(header_l2)}}}{_escape_ass(header_l2)}"
        )

    credit_txt = f"引用元：{source_credit}" if source_credit else "引用元：YouTube"
    lines.append(
        f"Dialogue: 2,{t0},{t_end},Credit,,0,0,0,,{{\\pos({credit_x},{credit_y})}}{_escape_ass(credit_txt)}"
    )

    for st, en, txt in narrator_events:
        if en <= st:
            continue
        lines.append(
            f"Dialogue: 1,{ass_time(st)},{ass_time(en)},Narrator,,0,0,0,,{_escape_ass(txt)}"
        )

    for st, en, txt in drop_events:
        if en <= st:
            continue
        lines.append(
            f"Dialogue: 1,{ass_time(st)},{ass_time(en)},Original,,0,0,0,,{_escape_ass(txt)}"
        )

    return "\n".join(lines) + "\n"


def render_time_attack_video(
    *,
    script_data: dict[str, Any],
    source_mp4: Path,
    build_dir: Path,
    out_mp4: Path,
    cfg: dict[str, Any] | None = None,
) -> TimeAttackRenderResult:
    """Step 2〜4: TTS合成・尺同期・2段階オーディオミックス・統一UI＆2色ASS字幕レンダリングを実行する。"""
    cfg = cfg or load_settings()
    ta_cfg = cfg.get("time_attack") or {}
    ff = ffmpeg_bin(cfg)

    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    timeline = script_data["timeline"]
    setup_clips = timeline["setup_clips"]
    drop_clip = timeline["drop_clip"]
    nar_phase = script_data["narration_phase"]
    nar_text = str(nar_phase["text"]).strip()

    # ------------------------------------------------------------------
    # Step 2: 音声合成 & 尺ズレの完全同期
    # ------------------------------------------------------------------
    raw_chunks = nar_phase.get("chunks")
    if isinstance(raw_chunks, list) and any(str(c).strip() for c in raw_chunks):
        chunks: list[str] = []
        for rc in raw_chunks:
            c_str = str(rc or "").replace("\r\n", "").replace("\n", "").strip()
            if not c_str:
                continue
            if len(c_str) > 15:
                chunks.extend(split_narration_chunks(c_str, max_chars=13))
            else:
                chunks.append(c_str)
    else:
        chunks = split_narration_chunks(nar_text, max_chars=13)
    tts_speed = float(ta_cfg.get("tts_speed_scale", 1.02))
    atempo_min = float(ta_cfg.get("atempo_min", 1.05))
    atempo_max = float(ta_cfg.get("atempo_max", 1.15))
    setup_min = float(ta_cfg.get("setup_min_sec", 10.0))
    setup_max = float(ta_cfg.get("setup_max_sec", 18.0))

    vv_proc = ensure_voicevox()
    chunk_wavs: list[Path] = []
    chunk_durs_raw: list[float] = []
    try:
        for i, ch in enumerate(chunks):
            cw = build_dir / f"tts_chunk_{i:02d}.wav"
            d = _synthesize_ta_chunk(
                ff, ch, cw, speed_scale=tts_speed, is_last=(i == len(chunks) - 1)
            )
            chunk_wavs.append(cw)
            chunk_durs_raw.append(d)
    finally:
        if vv_proc is not None:
            vv_proc.terminate()

    # チャンクをシームレス結合して narration_raw.wav を作成
    nar_raw_wav = build_dir / "narration_raw.wav"
    if len(chunk_wavs) == 1:
        shutil.copy2(chunk_wavs[0], nar_raw_wav)
    else:
        cmd_concat = [ff, "-y", "-v", "error"]
        for cw in chunk_wavs:
            cmd_concat.extend(["-i", str(cw)])
        fc = "".join(f"[{i}:a]" for i in range(len(chunk_wavs))) + f"concat=n={len(chunk_wavs)}:v=0:a=1[a]"
        cmd_concat.extend(["-filter_complex", fc, "-map", "[a]", "-ar", str(SAMPLE_RATE), "-ac", "2", str(nar_raw_wav)])
        subprocess.run(cmd_concat, check=True)

    raw_audio_dur = probe_duration(ff, nar_raw_wav)

    # 目標尺と atempo=1.05〜1.15 を用いた速度調整
    orig_setup_sum = sum(max(0.5, float(c["end"]) - float(c["start"])) for c in setup_clips)
    target_dur = float(nar_phase.get("target_duration_sec") or orig_setup_sum or 12.0)
    target_dur = max(setup_min, min(setup_max, target_dur))
    ideal_tempo = raw_audio_dur / max(1.0, target_dur)
    applied_tempo = max(atempo_min, min(atempo_max, ideal_tempo))
    # Setup 最短尺 (10.0s) を割らないよう安全調整（既に短めの場合は無理に加速して 10s 未満に縮めない）
    if raw_audio_dur / applied_tempo < setup_min:
        applied_tempo = max(0.92, min(atempo_min, raw_audio_dur / setup_min))
    # 1.15倍でも setup_max (18s) を大きく超える場合のみ追加の安全圧縮を許可
    if raw_audio_dur / applied_tempo > setup_max + 0.5:
        applied_tempo = min(1.40, raw_audio_dur / setup_max)

    nar_tempo_wav = build_dir / "narration_tempo.wav"
    subprocess.run(
        [
            ff, "-y", "-v", "error", "-i", str(nar_raw_wav),
            "-af", f"atempo={applied_tempo:.6f}",
            "-ar", str(SAMPLE_RATE), "-ac", "2", str(nar_tempo_wav),
        ],
        check=True,
    )
    nar_norm_wav = build_dir / "narration_synced.wav"
    _normalize_audio_with_loudnorm(ff, nar_tempo_wav, nar_norm_wav, target_i=-14.0, target_tp=-1.0, target_lra=7.0)
    synced_audio_dur = probe_duration(ff, nar_norm_wav)

    # Setup 総フレーム数・秒数を実測音声長に完全同期させる（1フレームのズレも許さない）
    setup_frames = max(1, int(round(synced_audio_dur * FPS)))
    setup_duration = setup_frames / FPS

    # 厳密に setup_duration に合うよう終端を極短フェードまたはパッドで確定
    nar_exact_wav = build_dir / "narration_exact.wav"
    fade_out_st = max(0.0, setup_duration - 0.008)
    subprocess.run(
        [
            ff, "-y", "-v", "error", "-i", str(nar_norm_wav),
            "-af", f"apad=whole_dur={setup_duration:.6f},atrim=0:{setup_duration:.6f},asetpts=PTS-STARTPTS,afade=t=out:st={fade_out_st:.6f}:d=0.008",
            "-ar", str(SAMPLE_RATE), "-ac", "2", str(nar_exact_wav),
        ],
        check=True,
    )

    # Setup 字幕イベント時刻を実測・同期尺へ厳密スケーリング
    narrator_events: list[tuple[float, float, str]] = []
    raw_sum = max(0.01, sum(chunk_durs_raw))
    acc = 0.0
    for idx, (ch_txt, raw_d) in enumerate(zip(chunks, chunk_durs_raw)):
        st_t = setup_duration * (acc / raw_sum)
        acc += raw_d
        en_t = setup_duration if idx == len(chunks) - 1 else setup_duration * (acc / raw_sum)
        narrator_events.append((round(st_t, 3), round(en_t, 3), ch_txt))

    # Drop 区間フレーム数・秒数確定（0秒カット）
    drop_st = float(drop_clip["start"])
    drop_en = float(drop_clip["end"])
    drop_frames = max(1, int(round((drop_en - drop_st) * FPS)))
    drop_duration = drop_frames / FPS
    total_frames = setup_frames + drop_frames
    total_duration = total_frames / FPS

    # ------------------------------------------------------------------
    # Step 3: 2段階オーディオミキシング（FFmpeg）
    # ------------------------------------------------------------------
    bgm_track_name = str(nar_phase.get("bgm_track") or ta_cfg.get("bgm_track", "tense_minimal_01.mp3"))
    bgm_volume_db = float(nar_phase.get("bgm_volume_db") if nar_phase.get("bgm_volume_db") is not None else ta_cfg.get("bgm_volume_db", -18.0))
    bgm_src = resolve_ta_bgm(cfg, bgm_track_name)

    # 前半BGMを一度基準化 (-14 LUFS) してから bgm_volume_db (-18dB) 下げて Setup 尺で即カット
    bgm_loop_raw = build_dir / "bgm_loop_raw.wav"
    subprocess.run(
        [
            ff, "-y", "-v", "error", "-stream_loop", "-1", "-i", str(bgm_src),
            "-t", f"{setup_duration:.6f}", "-ar", str(SAMPLE_RATE), "-ac", "2", str(bgm_loop_raw),
        ],
        check=True,
    )
    bgm_setup_wav = build_dir / "bgm_setup.wav"
    bgm_fade_st = max(0.0, setup_duration - 0.012)
    _normalize_audio_with_loudnorm(
        ff, bgm_loop_raw, bgm_setup_wav,
        target_i=-14.0, target_tp=-1.0, target_lra=7.0,
        extra_af=f"volume={bgm_volume_db:.2f}dB,afade=t=in:st=0:d=0.02,afade=t=out:st={bgm_fade_st:.6f}:d=0.012,atrim=0:{setup_duration:.6f},asetpts=PTS-STARTPTS",
    )

    setup_audio_wav = build_dir / "setup_audio.wav"
    mute_src_setup = bool(ta_cfg.get("mute_source_in_setup", True))
    if mute_src_setup:
        subprocess.run(
            [
                ff, "-y", "-v", "error",
                "-i", str(nar_exact_wav), "-i", str(bgm_setup_wav),
                "-filter_complex", (
                    f"[0:a][1:a]amix=inputs=2:duration=first:normalize=0,"
                    f"atrim=0:{setup_duration:.6f},asetpts=PTS-STARTPTS,apad=whole_dur={setup_duration:.6f}[a]"
                ),
                "-map", "[a]", "-ar", str(SAMPLE_RATE), "-ac", "2", str(setup_audio_wav),
            ],
            check=True,
        )
    else:
        src_db = float(ta_cfg.get("setup_source_audio_db", -25.0))
        setup_clip_frames = _allocate_setup_frames(setup_clips, setup_frames)
        src_a_parts: list[Path] = []
        for idx, (clip, cf) in enumerate(zip(setup_clips, setup_clip_frames)):
            c_dur = cf / FPS
            sp = build_dir / f"src_setup_a_{idx:02d}.wav"
            subprocess.run(
                [
                    ff, "-y", "-v", "error", "-ss", f"{float(clip['start']):.3f}", "-t", f"{c_dur:.6f}",
                    "-i", str(source_mp4), "-vn",
                    "-af", f"volume={src_db:.2f}dB,apad=whole_dur={c_dur:.6f},atrim=0:{c_dur:.6f}",
                    "-ar", str(SAMPLE_RATE), "-ac", "2", str(sp),
                ],
                check=True,
            )
            src_a_parts.append(sp)
        src_setup_merged = build_dir / "src_setup_merged.wav"
        if len(src_a_parts) == 1:
            shutil.copy2(src_a_parts[0], src_setup_merged)
        else:
            cmd_sa = [ff, "-y", "-v", "error"]
            for sp in src_a_parts:
                cmd_sa.extend(["-i", str(sp)])
            fc_sa = "".join(f"[{i}:a]" for i in range(len(src_a_parts))) + f"concat=n={len(src_a_parts)}:v=0:a=1[a]"
            cmd_sa.extend(["-filter_complex", fc_sa, "-map", "[a]", "-ar", str(SAMPLE_RATE), "-ac", "2", str(src_setup_merged)])
            subprocess.run(cmd_sa, check=True)
        subprocess.run(
            [
                ff, "-y", "-v", "error",
                "-i", str(nar_exact_wav), "-i", str(bgm_setup_wav), "-i", str(src_setup_merged),
                "-filter_complex", (
                    f"[0:a][1:a][2:a]amix=inputs=3:duration=first:normalize=0,"
                    f"atrim=0:{setup_duration:.6f},asetpts=PTS-STARTPTS,apad=whole_dur={setup_duration:.6f}[a]"
                ),
                "-map", "[a]", "-ar", str(SAMPLE_RATE), "-ac", "2", str(setup_audio_wav),
            ],
            check=True,
        )

    # Drop 区間生音声抽出 & loudnorm 正規化（0dB基準 = -14 LUFS、余韻ゼロ 0秒カット）
    drop_raw_wav = build_dir / "drop_raw.wav"
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-ss", f"{drop_st:.3f}", "-t", f"{drop_duration:.6f}",
            "-i", str(source_mp4), "-vn",
            "-af", f"apad=whole_dur={drop_duration:.6f},atrim=0:{drop_duration:.6f},asetpts=PTS-STARTPTS",
            "-ar", str(SAMPLE_RATE), "-ac", "2", str(drop_raw_wav),
        ],
        check=True,
    )
    drop_audio_wav = build_dir / "drop_audio.wav"
    _normalize_audio_with_loudnorm(
        ff, drop_raw_wav, drop_audio_wav,
        target_i=-14.0, target_tp=-1.0, target_lra=7.0,
        extra_af=f"afade=t=in:st=0:d=0.010,atrim=0:{drop_duration:.6f},asetpts=PTS-STARTPTS",
    )

    master_audio_wav = build_dir / "master_audio.wav"
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-i", str(setup_audio_wav), "-i", str(drop_audio_wav),
            "-filter_complex", (
                f"[0:a][1:a]concat=n=2:v=0:a=1,"
                f"apad=whole_dur={total_duration:.6f},atrim=0:{total_duration:.6f},asetpts=PTS-STARTPTS[a]"
            ),
            "-map", "[a]", "-ar", str(SAMPLE_RATE), "-ac", "2", str(master_audio_wav),
        ],
        check=True,
    )

    # ------------------------------------------------------------------
    # Step 4: 統一UI & 2色ASS字幕レンダリング
    # ------------------------------------------------------------------
    src_w, src_h, src_total_dur = _probe_video_dimensions(ff, source_mp4)
    fg_w, fg_h, left_x, top_y, bottom_y = _compute_canvas_geometry(src_w, src_h)
    has_embedded_subs = bool(script_data.get("has_embedded_subs", False))
    blur_cfg = ta_cfg.get("blur_sub_region") or {}

    setup_clip_frames = _allocate_setup_frames(setup_clips, setup_frames)
    v_parts: list[Path] = []
    for idx, (clip, cf) in enumerate(zip(setup_clips, setup_clip_frames)):
        vp = build_dir / f"v_setup_{idx:02d}.mp4"
        c_st = float(clip["start"])
        c_en = float(clip["end"])
        _render_ta_video_segment(
            ff, source_mp4, c_st, max(0.5, c_en - c_st), cf, vp,
            fg_w=fg_w, fg_h=fg_h,
            has_embedded_subs=has_embedded_subs,
            blur_cfg=blur_cfg,
            src_total_dur=src_total_dur,
        )
        v_parts.append(vp)

    vp_drop = build_dir / "v_drop.mp4"
    _render_ta_video_segment(
        ff, source_mp4, drop_st, drop_duration, drop_frames, vp_drop,
        fg_w=fg_w, fg_h=fg_h,
        has_embedded_subs=has_embedded_subs,
        blur_cfg=blur_cfg,
        src_total_dur=src_total_dur,
    )
    v_parts.append(vp_drop)

    v_list = build_dir / "v_list.txt"
    v_list.write_text("\n".join(f"file '{p.name}'" for p in v_parts), encoding="utf-8")
    merged_v = build_dir / "merged_v.mp4"
    subprocess.run(
        [ff, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(v_list), "-c", "copy", str(merged_v)],
        check=True, cwd=build_dir,
    )

    # Drop字幕（mute_caption_first_sec = 1.0秒間は必ず無字幕）
    mute_first = max(
        float(ta_cfg.get("mute_caption_first_sec", 1.0)),
        float(drop_clip.get("mute_caption_first_sec", 1.0)),
    )
    drop_events: list[tuple[float, float, str]] = []
    min_abs_start = setup_duration + mute_first
    for cap in script_data.get("drop_captions_yellow") or []:
        txt = str(cap.get("text") or "").strip()
        if not txt:
            continue
        rel_off = max(mute_first, float(cap.get("offset_sec", mute_first)))
        cdur = max(0.4, float(cap.get("duration_sec", 2.0)))
        abs_st = max(min_abs_start, setup_duration + rel_off)
        abs_en = min(total_duration, abs_st + cdur)
        if abs_en > abs_st + 0.2:
            drop_events.append((round(abs_st, 3), round(abs_en, 3), txt))

    ht = script_data.get("header_title") or {}
    ass_text = _build_ta_ass(
        source_credit=str(script_data.get("source_credit") or "YouTube"),
        header_l1=str(ht.get("line1_yellow") or ""),
        header_l2=str(ht.get("line2_red") or ""),
        narrator_events=narrator_events,
        drop_events=drop_events,
        total_duration=total_duration,
        left_x=left_x,
        top_y=top_y,
        bottom_y=bottom_y,
    )
    ass_path = build_dir / "subs.ass"
    ass_path.write_text(ass_text, encoding="utf-8")

    flt = f"[0:v]subtitles=subs.ass:{ass_fontsdir_opt()},fps={FPS},format=yuv420p[v]"
    (build_dir / "flt.txt").write_text(flt, encoding="utf-8")
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-i", str(merged_v), "-i", str(master_audio_wav),
            "-filter_complex_script", "flt.txt",
            "-map", "[v]", "-map", "1:a",
            "-frames:v", str(total_frames),
            "-t", f"{total_duration:.6f}",
            "-c:v", "libx264", "-preset", "medium", "-crf", "19",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            str(out_mp4),
        ],
        check=True,
        cwd=build_dir,
    )
    log.info(
        "タイムアタック型動画生成完了: %s (Setup=%.2fs [%df] / Drop=%.2fs [%df] / Total=%.2fs, atempo=%.2f)",
        out_mp4, setup_duration, setup_frames, drop_duration, drop_frames, total_duration, applied_tempo,
    )
    return TimeAttackRenderResult(
        output_mp4=out_mp4,
        setup_duration=setup_duration,
        drop_duration=drop_duration,
        total_duration=total_duration,
        setup_frames=setup_frames,
        drop_frames=drop_frames,
        total_frames=total_frames,
        atempo_applied=applied_tempo,
        audio_duration_raw=raw_audio_dur,
        audio_duration_synced=synced_audio_dur,
        bgm_used=bgm_src,
        ass_path=ass_path,
        video_top_y=top_y,
        video_bottom_y=bottom_y,
    )


# --- Step 4 補助: Whisper 単語タイムスタンプ + 波形ポーズによる Drop 終端スナップ ---


def extract_drop_word_timestamps(
    ff: str,
    source_mp4: Path,
    search_start: float,
    search_end: float,
    work_dir: Path,
    model_size: str = "base",
) -> list[dict[str, Any]]:
    """drop_clip 周辺区間を faster-whisper (word_timestamps=True) で解析し、絶対時刻付きの単語列を返す。"""
    cache_path = work_dir / "drop_words.json"
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and abs(float(cached.get("search_start", -1.0)) - search_start) <= 0.1
                and abs(float(cached.get("search_end", -1.0)) - search_end) <= 0.1
                and isinstance(cached.get("words"), list)
            ):
                return cached["words"]
        except Exception:
            pass

    dur = max(1.0, search_end - search_start)
    wav_16k = work_dir / "drop_probe_16k.wav"
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-ss", f"{max(0.0, search_start):.3f}", "-t", f"{dur:.3f}",
            "-i", str(source_mp4),
            "-vn", "-ar", "16000", "-ac", "1", str(wav_16k),
        ],
        check=True,
    )

    from faster_whisper import WhisperModel

    log.info("Drop区間単語タイムスタンプ解析中 (%.2f〜%.2fs, model=%s)...", search_start, search_end, model_size)
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(wav_16k), language="en", word_timestamps=True)
    words: list[dict[str, Any]] = []
    for seg in segments:
        for w in getattr(seg, "words", None) or []:
            wt = (w.word or "").strip()
            if not wt:
                continue
            words.append({
                "start": round(search_start + float(w.start), 3),
                "end": round(search_start + float(w.end), 3),
                "word": wt,
            })

    work_dir.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {"search_start": round(search_start, 3), "search_end": round(search_end, 3), "words": words},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return words


def snap_drop_bounds_from_words(
    words: list[dict[str, Any]],
    orig_start: float,
    orig_end: float,
    *,
    min_dur: float = 5.0,
    max_dur: float = 10.0,
) -> tuple[float, float]:
    """単語タイムスタンプから言いかけ・途中切れを排除し、文・発話完結単位の (start, end) へスナップする。"""
    if not words:
        return round(orig_start, 2), round(orig_end, 2)

    sorted_w = sorted(words, key=lambda x: float(x["start"]))
    # 文・ポーズ境界で発話ユニットへグルーピング
    units: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    for idx, w in enumerate(sorted_w):
        if cur:
            prev = cur[-1]
            gap = float(w["start"]) - float(prev["end"])
            prev_txt = str(prev["word"]).strip()
            sentence_ended = prev_txt.endswith((".", "?", "!")) and not prev_txt.endswith("...")
            if gap >= 0.42 or sentence_ended:
                u_txt = " ".join(str(x["word"]).strip() for x in cur)
                last_tok = str(cur[-1]["word"]).strip()
                is_complete = last_tok.endswith((".", "?", "!")) or (gap >= 0.42 and not last_tok.endswith(("—", "-")))
                units.append({
                    "start": float(cur[0]["start"]),
                    "end": float(cur[-1]["end"]),
                    "text": u_txt,
                    "complete": is_complete,
                    "word_count": len(cur),
                })
                cur = []
        cur.append(w)
    if cur:
        u_txt = " ".join(str(x["word"]).strip() for x in cur)
        last_tok = str(cur[-1]["word"]).strip()
        is_complete = last_tok.endswith((".", "?", "!")) or (len(cur) >= 2 and not last_tok.endswith(("—", "-", "...")))
        units.append({
            "start": float(cur[0]["start"]),
            "end": float(cur[-1]["end"]),
            "text": u_txt,
            "complete": is_complete,
            "word_count": len(cur),
        })

    if not units:
        return round(orig_start, 2), round(orig_end, 2)

    # 開始点の精密化：orig_start 近傍（-0.8s 〜 +1.2s）で発話ユニットの先頭へ合わせる
    start_cands = [u["start"] for u in units if orig_start - 0.8 <= u["start"] <= orig_start + 1.2]
    if start_cands:
        best_u_start = min(start_cands, key=lambda s: abs(s - orig_start))
        new_start = max(0.0, best_u_start - 0.08)
    else:
        new_start = max(0.0, orig_start)

    # 終了点候補：min_dur〜max_dur の範囲に収まる完結ユニット末尾を探す
    min_end = new_start + min_dur
    max_end = new_start + max_dur
    complete_ends = [
        u for u in units
        if u["complete"] and min_end <= u["end"] <= max_end
    ]

    # orig_end 付近で言いかけ（orig_end 直前1.4s以内に始まってまだ完結していないユニット、または文末以外で単語を跨ぐ状態）か判定
    if complete_ends:
        # まず orig_end より後ろ（+1.8s以内）でちょうど文が完結する候補と、orig_end 以下の直近完結候補を比較
        after_cands = [u for u in complete_ends if orig_end <= u["end"] <= orig_end + 1.8]
        before_cands = [u for u in complete_ends if u["end"] <= orig_end]

        # orig_end の直前（<=1.4s）に始まった別ユニットが orig_end を跨いでいるか / 短く途切れている場合
        trailing_incomplete = any(
            (not u["complete"]) and (orig_end - 1.4 <= u["start"] < orig_end) and (u["end"] >= orig_end - 0.15)
            for u in units
        )
        # または orig_end が既存の単語/文を途中で切っている（orig_end < u["end"] - 0.15 かつ u["start"] < orig_end）
        mid_cut_unit = next(
            (u for u in complete_ends if u["start"] < orig_end - 0.15 < u["end"] - 0.15),
            None,
        )

        if mid_cut_unit is not None:
            # 言いかけた文が +1.8s 以内に完結しているなら、その文末まで伸ばす（ただし短い相槌 "You don't..." が途中でなく別の主文なら完結点へ）
            chosen_end = mid_cut_unit["end"]
        elif trailing_incomplete and before_cands:
            # 末尾に言いかけ発話（例："You don't—"）が乗っている場合は手前の完結ユニット終端で切る
            chosen_end = before_cands[-1]["end"]
        elif after_cands and (not before_cands or (after_cands[0]["end"] - orig_end) <= 0.85):
            chosen_end = after_cands[0]["end"]
        elif before_cands:
            chosen_end = before_cands[-1]["end"]
        else:
            chosen_end = min(complete_ends, key=lambda u: abs(u["end"] - orig_end))["end"]
    else:
        # 完結ラベルが範囲内に無い場合は単語境界で最寄りの単語終端へ
        word_ends = [float(w["end"]) for w in sorted_w if min_end <= float(w["end"]) <= max_end]
        chosen_end = min(word_ends, key=lambda e: abs(e - orig_end)) if word_ends else orig_end

    # 終端が極端にギリギリにならないよう微小マージン (+0.08s)、max_end 以内にクランプ
    new_end = min(max_end, max(min_end, chosen_end + 0.08))
    return round(new_start, 2), round(new_end, 2)


def find_acoustic_pause_end(
    ff: str,
    source_mp4: Path,
    target_end: float,
    *,
    min_end: float,
    max_end: float,
) -> float:
    """音声波形の20ms RMSエネルギー走査により、語尾の余韻が落ち着いた自然なポーズ点で終端を微調整する。"""
    probe_st = max(0.0, target_end - 0.12)
    probe_en = min(max_end + 0.20, target_end + 0.35)
    probe_dur = probe_en - probe_st
    if probe_dur <= 0.08 or not source_mp4.exists():
        return round(min(max_end, max(min_end, target_end)), 2)

    try:
        proc = subprocess.run(
            [
                ff, "-v", "error",
                "-ss", f"{probe_st:.3f}", "-t", f"{probe_dur:.3f}",
                "-i", str(source_mp4),
                "-vn", "-ar", "16000", "-ac", "1", "-f", "s16le", "-",
            ],
            capture_output=True,
            timeout=10,
        )
        raw = proc.stdout
        if proc.returncode != 0 or len(raw) < 640:
            return round(min(max_end, max(min_end, target_end)), 2)
        samples = struct.unpack(f"<{len(raw) // 2}h", raw[: (len(raw) // 2) * 2])
        win = 320  # 20ms at 16kHz
        rms_list: list[tuple[float, float]] = []
        for i in range(0, len(samples) - win + 1, win):
            seg = samples[i : i + win]
            rms = math.sqrt(sum(s * s for s in seg) / win)
            t_abs = probe_st + (i + win) / 16000.0
            rms_list.append((t_abs, rms))
        if not rms_list:
            return round(min(max_end, max(min_end, target_end)), 2)

        peak_rms = max(r for _, r in rms_list)
        if peak_rms < 150.0:
            return round(min(max_end, max(min_end, target_end)), 2)

        # target_end - 0.04s 以降でエネルギーが極小になった最初のポーズ点を探す
        thresh = max(140.0, peak_rms * 0.14)
        for t_abs, rms in rms_list:
            if t_abs >= target_end - 0.04 and rms <= thresh:
                snapped = min(max_end, max(min_end, t_abs + 0.03))
                return round(snapped, 2)
        # 笑い声等で下がり切らない場合は target_end 以降のエネルギー極小点を選ぶ
        cands = [(t_abs, rms) for t_abs, rms in rms_list if target_end - 0.04 <= t_abs <= max_end]
        if cands:
            best_t, _ = min(cands, key=lambda x: x[1])
            return round(min(max_end, max(min_end, best_t)), 2)
    except Exception:
        pass
    return round(min(max_end, max(min_end, target_end)), 2)


def refine_drop_clip_bounds(
    cfg: dict[str, Any],
    source_mp4: Path,
    drop_start: float,
    drop_end: float,
    work_dir: Path,
    *,
    min_dur: float = 5.0,
    max_dur: float = 10.0,
    whisper_model: str = "base",
) -> tuple[float, float]:
    """Whisper 単語タイムスタンプ＋音声波形ポーズ検出で drop_clip の開始・終了を精密スナップする。"""
    if not source_mp4.exists():
        return round(drop_start, 2), round(drop_end, 2)
    ff = ffmpeg_bin(cfg)
    src_dur = probe_duration(ff, source_mp4)
    search_start = max(0.0, drop_start - 1.2)
    search_end = min(src_dur, drop_end + 3.0) if src_dur > 0 else drop_end + 3.0

    try:
        words = extract_drop_word_timestamps(
            ff, source_mp4, search_start, search_end, work_dir, model_size=whisper_model
        )
        snapped_st, snapped_en = snap_drop_bounds_from_words(
            words, drop_start, drop_end, min_dur=min_dur, max_dur=max_dur
        )
        max_allowed_end = min(src_dur, snapped_st + max_dur) if src_dur > 0 else (snapped_st + max_dur)
        final_en = find_acoustic_pause_end(
            ff,
            source_mp4,
            snapped_en,
            min_end=snapped_st + min_dur,
            max_end=max_allowed_end,
        )
        log.info(
            "Drop境界精密スナップ: [%.2f..%.2f] -> [%.2f..%.2f]",
            drop_start, drop_end, snapped_st, final_en,
        )
        return snapped_st, final_en
    except Exception as e:
        log.warning("Drop境界精密スナップをスキップ: %s", e)
        return round(drop_start, 2), round(drop_end, 2)

