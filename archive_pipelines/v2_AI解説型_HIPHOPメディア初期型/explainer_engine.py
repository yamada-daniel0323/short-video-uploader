"""汎用・解説型ショート動画パイプラインエンジン（本番運用用）.

特徴:
  - 3ステップ先行タイムライン設計（ナレーション統一生成 → 動画付き音声挿入 → 背景同期配置）
  - VOICEVOX 青山龍星（統一スピード / silenceremove不使用で語尾ぶつ切り防止）
  - 48kHz PCM サンプル単位合成（FFmpeg amix による音ズレを物理的に排除）
  - ナレーション専用ポップアップ字幕（1フレーム目から視認可能な 85%→112%→100%）
  - 3種フォント・色分け（ナレーション / アーティスト発言 / 歌詞）
"""
from __future__ import annotations

import json
import math
import os
import shutil
import struct
import subprocess
import time
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from modules.config import load_settings, log, resolve_path
from modules.editor import ass_time, ffmpeg_bin, probe_duration

FPS = 30
SAMPLE_RATE = 48000
VOICEVOX_SPEAKER_ID = 13  # 青山龍星（ノーマル：重厚・低音ボイス）
VOICEVOX_SPEED = 1.18
VOICEVOX_PITCH = -0.02
GAP_FRAMES = 4  # ナレーション⇔動画付き音声の切り替え間合い（4f = 0.133s、ブツッ音防止）


@dataclass
class NarPart:
    speak: str
    disp: str
    src_key: str
    ss: float
    layout: str = "letterbox"
    overlay_png: Path | None = None
    red: bool = False
    style: str = "NarMid"
    pos: tuple[int, int] | None = None
    crop_bottom: int = 0
    image_path: Path | None = None
    se_type: str | None = None  # "boom" / "pop" / "whoosh" / "tick"
    speaker_x: float = 0.50
    speaker_y: float = 0.32


@dataclass
class NarGroup:
    parts: list[NarPart]
    is_hook: bool = False
    se_before: bool = False


@dataclass
class RealSpec:
    src_key: str
    ss: float
    dur: float
    lines: list[tuple[float, float, str, str]]
    is_music: bool = False
    layout: str = "letterbox"
    fade_out: float = 0.25
    crop_bottom: int = 0
    speaker_x: float = 0.50
    speaker_y: float = 0.32
    zoom_punchline: bool = True


def ensure_voicevox() -> subprocess.Popen[bytes] | None:
    """VOICEVOX Engine (127.0.0.1:50021) が未起動なら自動起動する。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:50021/speakers", timeout=2):
            return None
    except Exception:
        exe = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/VOICEVOX/vv-engine/run.exe"
        if not exe.exists():
            raise FileNotFoundError(f"VOICEVOX エンジンが見つかりません: {exe}")
        log.info("VOICEVOX エンジンを起動中...")
        proc = subprocess.Popen(
            [str(exe), "--host", "127.0.0.1", "--port", "50021"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(40):
            time.sleep(1)
            try:
                with urllib.request.urlopen("http://127.0.0.1:50021/speakers", timeout=2):
                    log.info("VOICEVOX エンジン起動完了")
                    return proc
            except Exception:
                pass
        proc.terminate()
        raise TimeoutError("VOICEVOX エンジンの起動がタイムアウトしました")


def vv_audio_query(text: str) -> dict[str, Any]:
    q_url = f"http://127.0.0.1:50021/audio_query?text={urllib.parse.quote(text)}&speaker={VOICEVOX_SPEAKER_ID}"
    req = urllib.request.Request(q_url, method="POST", data=b"")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def gen_tts_part_uniform(ff: str, speak_text: str, out_wav: Path) -> float:
    """1パートずつ同一スピードでVOICEVOX合成し、語尾を削らず正確な秒数を返す。"""
    query = vv_audio_query(speak_text)
    query["speedScale"] = VOICEVOX_SPEED
    query["pitchScale"] = VOICEVOX_PITCH
    query["intonationScale"] = 1.12
    query["prePhonemeLength"] = 0.01
    query["postPhonemeLength"] = 0.05

    raw_wav = out_wav.with_name(out_wav.stem + "_raw.wav")
    s_url = f"http://127.0.0.1:50021/synthesis?speaker={VOICEVOX_SPEAKER_ID}"
    s_req = urllib.request.Request(
        s_url, method="POST",
        data=json.dumps(query).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(s_req, timeout=30) as r:
        raw_wav.write_bytes(r.read())

    raw_dur = probe_duration(ff, raw_wav)
    fade_out_st = max(0.0, raw_dur - 0.012)
    subprocess.run([
        ff, "-y", "-v", "error", "-i", str(raw_wav),
        "-af", (
            "equalizer=f=120:t=q:w=1.2:g=3.0,"
            "acompressor=threshold=-16dB:ratio=2.8:attack=5:release=60,"
            f"afade=t=in:st=0:d=0.008,afade=t=out:st={fade_out_st:.4f}:d=0.012"
        ),
        "-ar", str(SAMPLE_RATE), "-ac", "2", str(out_wav),
    ], check=True)
    return probe_duration(ff, out_wav)


def extract_real_audio(ff: str, src: Path, ss: float, dur: float, out_wav: Path, fade_out: float) -> None:
    """動画付き音声を指定長で抽出し、先頭40msフェードイン＋末尾フェードアウトでブツッ音を防止する。"""
    fade_st = max(0.0, dur - fade_out)
    subprocess.run([
        ff, "-y", "-v", "error", "-ss", f"{ss:.2f}", "-t", f"{dur:.6f}", "-i", str(src),
        "-vn",
        "-af", (
            "volume=1.30,"
            "afade=t=in:st=0:d=0.04,"
            f"afade=t=out:st={fade_st:.4f}:d={fade_out:.4f},"
            f"apad=whole_dur={dur:.6f}"
        ),
        "-t", f"{dur:.6f}", "-ar", str(SAMPLE_RATE), "-ac", "2", str(out_wav),
    ], check=True)


def mix_pcm_timeline(placements: list[tuple[float, Path, float] | tuple[float, Path]], total_dur: float, out_wav: Path) -> None:
    """確定済みタイムライン時刻に従って全WAVをサンプル単位（誤差0サンプル）で合成する。"""
    total_samples = round(total_dur * SAMPLE_RATE)
    buf = [0] * (total_samples * 2)
    for item in placements:
        if len(item) == 3:
            start_t, wav_path, gain = item
        else:
            start_t, wav_path = item
            gain = 1.0
        offset = round(start_t * SAMPLE_RATE) * 2
        with wave.open(str(wav_path), "rb") as w:
            assert w.getframerate() == SAMPLE_RATE and w.getnchannels() == 2
            frames = w.readframes(w.getnframes())
        samples = struct.unpack(f"<{len(frames) // 2}h", frames)
        limit = min(len(samples), len(buf) - offset)
        for i in range(max(0, limit)):
            v = buf[offset + i] + round(samples[i] * gain)
            if v > 32767:
                v = 32767
            elif v < -32768:
                v = -32768
            buf[offset + i] = v
    with wave.open(str(out_wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(struct.pack(f"<{len(buf)}h", *buf))


def duck_bgm_wav(bgm_wav: Path, mute_ranges: list[tuple[float, float]], fade_sec: float = 0.15) -> None:
    """人気曲など楽曲クリップ(is_music=True)再生中に全体BGMが重ならないよう該当区間を滑らかにミュートする。"""
    if not mute_ranges:
        return
    with wave.open(str(bgm_wav), "rb") as w:
        assert w.getframerate() == SAMPLE_RATE and w.getnchannels() == 2
        frames = w.readframes(w.getnframes())
    samples = list(struct.unpack(f"<{len(frames) // 2}h", frames))
    n_frames = len(samples) // 2
    gains = [1.0] * n_frames
    fade_samples = max(1, round(fade_sec * SAMPLE_RATE))

    for st_s, en_s in mute_ranges:
        s_idx = max(0, round(st_s * SAMPLE_RATE))
        e_idx = min(n_frames, round(en_s * SAMPLE_RATE))
        in_start = max(0, s_idx - fade_samples)
        out_end = min(n_frames, e_idx + fade_samples)
        for i in range(in_start, s_idx):
            g = 1.0 - (i - in_start) / max(1, s_idx - in_start)
            if g < gains[i]:
                gains[i] = g
        for i in range(s_idx, e_idx):
            gains[i] = 0.0
        for i in range(e_idx, out_end):
            g = (i - e_idx) / max(1, out_end - e_idx)
            if g < gains[i]:
                gains[i] = g

    for i in range(n_frames):
        g = gains[i]
        if g < 1.0:
            samples[i * 2] = round(samples[i * 2] * g)
            samples[i * 2 + 1] = round(samples[i * 2 + 1] * g)

    with wave.open(str(bgm_wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def render_v_seg(
    ff: str, src: Path, ss: float, n_frames: int, dst: Path,
    layout: str = "letterbox", overlay_png: Path | None = None,
    red_tint: bool = False, crop_bottom: int = 0, image_path: Path | None = None,
    speaker_x: float = 0.50, speaker_y: float = 0.32,
) -> None:
    """厳密に n_frames 分（30fps）の動画セグメントを生成する。"""
    dur = n_frames / FPS
    if image_path is not None:
        # 静止画入力時は上下ブラー背景を使わず、9:16 画面いっぱいにズームイン表示する
        vf = (
            f"scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
            f"zoompan=z='min(zoom+0.0018,1.15)':d={n_frames + 5}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps=30,"
            "setsar=1"
        )
        subprocess.run([
            ff, "-y", "-v", "error", "-i", str(image_path),
            "-an", "-vf", vf, "-r", str(FPS), "-frames:v", str(n_frames),
            "-c:v", "libx264", "-preset", "fast", "-crf", "20", str(dst),
        ], check=True)
        return

    pre = f"crop=iw:ih-{crop_bottom}:0:0," if crop_bottom > 0 else ""
    if layout == "letterbox":
        vf = (
            f"{pre}split[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=26,eq=brightness=-0.22[b];"
            "[fg]scale=1080:-2[f];"
            "[b][f]overlay=(W-w)/2:(H-h)/2"
        )
    elif layout == "letterbox_zoom":
        vf = (
            f"{pre}crop=trunc(iw*0.60/2)*2:trunc(ih*0.60/2)*2:"
            f"clip(iw*{speaker_x:.3f}-ow/2\\,0\\,iw-ow):clip(ih*{speaker_y:.3f}-oh*0.42\\,0\\,ih-oh),"
            "split[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=26,eq=brightness=-0.22[b];"
            "[fg]scale=1080:-2[f];"
            "[b][f]overlay=(W-w)/2:(H-h)/2"
        )
    elif layout == "full_zoom":
        vf = (
            f"{pre}crop=min(iw\\,trunc(ih*9/16/2)*2):ih:clip(iw*{speaker_x:.3f}-ow/2\\,0\\,iw-ow):0,"
            "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
        )
    elif layout == "full_clear":
        vf = f"{pre}scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
    else:
        vf = f"{pre}scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=10,eq=brightness=-0.06"

    if red_tint:
        vf += ",colorbalance=rs=0.28:gs=-0.12:bs=-0.12"
    vf += f",fps={FPS},setsar=1"

    if overlay_png is not None:
        flt = f"[0:v]{vf}[bg];[bg][1:v]overlay=0:0:format=auto:eof_action=repeat[v]"
        subprocess.run([
            ff, "-y", "-v", "error", "-ss", f"{ss:.2f}", "-t", f"{dur + 0.5:.3f}", "-i", str(src),
            "-loop", "1", "-i", str(overlay_png), "-an", "-filter_complex", flt, "-map", "[v]",
            "-r", str(FPS), "-frames:v", str(n_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "20", str(dst),
        ], check=True)
    else:
        subprocess.run([
            ff, "-y", "-v", "error", "-ss", f"{ss:.2f}", "-t", f"{dur + 0.5:.3f}", "-i", str(src),
            "-an", "-vf", vf, "-r", str(FPS), "-frames:v", str(n_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "20", str(dst),
        ], check=True)


def _build_ass_header() -> list[str]:
    """解説型ショート動画およびサムネイル用の共通ASSヘッダー・スタイル定義を返す。"""
    return [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: HookWhite,Keifont,82,&H00FFFFFF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,1,0,1,10,3,5,40,40,0,1",
        "Style: HookYellow,Keifont,98,&H0000E6FF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,1,0,1,11,4,5,40,40,0,1",
        "Style: HookRed,Keifont,98,&H001818F5,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,1,0,1,11,4,5,40,40,0,1",
        "Style: NarMid,Keifont,60,&H00FFFFFF,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,9,3,5,40,40,0,1",
        "Style: ArtEn,Meiryo,32,&H00E8ECF2,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,0,0,1,5,2,5,50,50,0,1",
        "Style: ArtJa,Keifont,48,&H00FFFFFF,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,7,3,5,40,40,0,1",
        "Style: LyricEn,Arial,34,&H00F0F4FA,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,0,0,1,5,2,5,50,50,0,1",
        "Style: LyricJa,Yu Mincho,52,&H004CE6FF,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,8,3,5,40,40,0,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]


def ass_fontsdir_opt() -> str:
    """FFmpeg subtitles フィルタ用の fontsdir オプション文字列を返す。"""
    fdir = str(resolve_path("fonts")).replace("\\", "/").replace(":", "\\:")
    return f"fontsdir='{fdir}'"


def render_explainer_video(
    items: list[NarGroup | RealSpec],
    srcs: dict[str, Path],
    bgm_m4a: Path,
    build_dir: Path,
    out_mp4: Path,
) -> Path:
    """解説型タイムライン一式を3ステップ方式でレンダリングし、out_mp4 へ書き出す。"""
    cfg = load_settings()
    ff = ffmpeg_bin(cfg)
    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    se_specs: dict[str, tuple[str, str]] = {
        "whoosh": (
            "anoisesrc=color=pink:duration=0.18",
            "bandpass=f=950:w=1300,afade=t=in:st=0:d=0.04,afade=t=out:st=0.05:d=0.13,volume=0.38",
        ),
        "pop": (
            "aevalsrc=sin(2*PI*(420+900*t)*t):d=0.08:s=48000",
            "afade=t=in:st=0:d=0.008,afade=t=out:st=0.02:d=0.06,volume=0.34",
        ),
        "boom": (
            "aevalsrc=0.7*sin(2*PI*(115-55*t)*t)+0.3*sin(2*PI*(60-20*t)*t):d=0.30:s=48000",
            "afade=t=in:st=0:d=0.008,afade=t=out:st=0.05:d=0.25,volume=0.58",
        ),
        "tick": (
            "aevalsrc=sin(2*PI*1350*t)*exp(-45*t):d=0.05:s=48000",
            "afade=t=in:st=0:d=0.003,afade=t=out:st=0.015:d=0.035,volume=0.32",
        ),
        "chime": (
            "aevalsrc=0.5*sin(2*PI*880*t)*exp(-12*t)+0.5*sin(2*PI*1320*max(0\\,t-0.045))*exp(-12*max(0\\,t-0.045)):d=0.22:s=48000",
            "afade=t=in:st=0:d=0.008,afade=t=out:st=0.06:d=0.16,volume=0.26",
        ),
        "shutter": (
            "anoisesrc=color=white:duration=0.06",
            "highpass=f=1800,lowpass=f=6500,afade=t=in:st=0:d=0.003,afade=t=out:st=0.015:d=0.045,volume=0.30",
        ),
        "slam": (
            "aevalsrc=0.6*sin(2*PI*(180-80*t)*t)*exp(-14*t)+0.4*sin(2*PI*320*t)*exp(-25*t):d=0.16:s=48000",
            "afade=t=in:st=0:d=0.006,afade=t=out:st=0.03:d=0.13,volume=0.45",
        ),
    }
    se_map: dict[str, Path] = {}
    for se_name, (src_expr, af_expr) in se_specs.items():
        se_p = build_dir / f"{se_name}.wav"
        subprocess.run([
            ff, "-y", "-v", "error", "-f", "lavfi", "-i", src_expr,
            "-af", af_expr, "-ar", str(SAMPLE_RATE), "-ac", "2", str(se_p),
        ], check=True)
        se_map[se_name] = se_p

    vv_proc = ensure_voicevox()
    try:
        # STEP 1: ナレーション先行生成
        nar_parts_data: dict[tuple[int, int], tuple[Path, int]] = {}
        for idx, item in enumerate(items):
            if isinstance(item, NarGroup):
                for p_i, part in enumerate(item.parts):
                    wav_p = build_dir / f"nar_{idx:03d}_{p_i:02d}.wav"
                    dur_s = gen_tts_part_uniform(ff, part.speak, wav_p)
                    n_frames = max(1, math.ceil(dur_s * FPS))
                    nar_parts_data[(idx, p_i)] = (wav_p, n_frames)

        # STEP 2: タイムライン配置＆実音声抽出
        audio_placements: list[tuple[float, Path, float] | tuple[float, Path]] = []
        v_blocks: list[tuple[int, int, str, Any]] = []
        se_events: list[tuple[float, str]] = []
        cur_frame = 0

        for idx, item in enumerate(items):
            if idx > 0:
                cur_frame += GAP_FRAMES

            if isinstance(item, NarGroup):
                if item.se_before:
                    se_events.append((cur_frame / FPS, "whoosh"))
                for p_i, part in enumerate(item.parts):
                    wav_p, n_frames = nar_parts_data[(idx, p_i)]
                    p_st_f = cur_frame
                    p_en_f = cur_frame + n_frames
                    if part.se_type in se_map:
                        se_events.append((p_st_f / FPS, part.se_type))
                    audio_placements.append((p_st_f / FPS, wav_p))
                    v_blocks.append((p_st_f, p_en_f, "nar_hook" if item.is_hook else "nar", part))
                    cur_frame = p_en_f
            else:
                n_frames = max(1, round(item.dur * FPS))
                dur = n_frames / FPS
                real_wav = build_dir / f"real_{idx:03d}.wav"
                extract_real_audio(ff, srcs[item.src_key], item.ss, dur, real_wav, item.fade_out)
                st_f = cur_frame
                en_f = cur_frame + n_frames
                audio_placements.append((st_f / FPS, real_wav))
                v_blocks.append((st_f, en_f, "real", item))
                cur_frame = en_f

        total_frames = cur_frame + GAP_FRAMES
        total_dur = total_frames / FPS
        merged_a = build_dir / "merged_a.wav"
        mix_pcm_timeline(audio_placements, total_dur, merged_a)

        # STEP 3: 背景映像配置＆ASS字幕生成
        v_parts: list[Path] = []
        sub_events: list[tuple[float, float, str, str, tuple[int, int] | None]] = []
        hook_end_frame = 0
        for b_i, (st_f, en_f, kind, payload) in enumerate(v_blocks):
            if kind == "nar_hook":
                hook_end_frame = v_blocks[b_i + 1][0] if b_i + 1 < len(v_blocks) else total_frames

        for b_i, (st_f, en_f, kind, payload) in enumerate(v_blocks):
            prev_kind = v_blocks[b_i - 1][2] if b_i > 0 else None
            prev_en_f = v_blocks[b_i - 1][1] if b_i > 0 else 0
            next_st_f = v_blocks[b_i + 1][0] if b_i + 1 < len(v_blocks) else total_frames
            next_kind = v_blocks[b_i + 1][2] if b_i + 1 < len(v_blocks) else None

            v_start_f = prev_en_f if (kind != "real" and prev_kind == "real") else st_f
            v_end_f = en_f if (kind == "real" and next_kind is not None) else next_st_f
            v_frames = v_end_f - v_start_f
            vp = build_dir / f"v_{b_i:03d}.mp4"

            if kind == "real":
                assert isinstance(payload, RealSpec)
                if payload.zoom_punchline and v_frames >= 90:
                    # 本人クリップ前半を全体引き画(letterbox)、後半を話者ズーム(letterbox_zoom)でマルチカム切替
                    f1 = v_frames // 2
                    f2 = v_frames - f1
                    vp_a = build_dir / f"v_{b_i:03d}_a.mp4"
                    vp_b = build_dir / f"v_{b_i:03d}_b.mp4"
                    render_v_seg(ff, srcs[payload.src_key], payload.ss, f1, vp_a,
                                 layout=payload.layout, crop_bottom=payload.crop_bottom,
                                 speaker_x=payload.speaker_x, speaker_y=payload.speaker_y)
                    render_v_seg(ff, srcs[payload.src_key], payload.ss + f1 / FPS, f2, vp_b,
                                 layout="letterbox_zoom", crop_bottom=payload.crop_bottom,
                                 speaker_x=payload.speaker_x, speaker_y=payload.speaker_y)
                    v_parts.extend([vp_a, vp_b])
                else:
                    render_v_seg(ff, srcs[payload.src_key], payload.ss, v_frames, vp,
                                 layout=payload.layout, crop_bottom=payload.crop_bottom,
                                 speaker_x=payload.speaker_x, speaker_y=payload.speaker_y)
                    v_parts.append(vp)
                base_t = st_f / FPS
                for rel_s, rel_e, en_txt, ja_txt in payload.lines:
                    if payload.is_music:
                        if en_txt:
                            sub_events.append((base_t + rel_s, base_t + rel_e, "LyricEn", en_txt, (540, 1320)))
                        if ja_txt:
                            sub_events.append((base_t + rel_s, base_t + rel_e, "LyricJa", ja_txt, (540, 1405)))
                    else:
                        # インタビュー等の翻訳テロップは動画素材の下端内側付近に日本語のみ配置
                        if ja_txt:
                            sub_events.append((base_t + rel_s, base_t + rel_e, "ArtJa", ja_txt, (540, 1185)))
            else:
                assert isinstance(payload, NarPart)
                render_v_seg(ff, srcs[payload.src_key], payload.ss, v_frames, vp,
                             layout=payload.layout, overlay_png=payload.overlay_png,
                             red_tint=payload.red, crop_bottom=payload.crop_bottom,
                             image_path=payload.image_path,
                             speaker_x=payload.speaker_x, speaker_y=payload.speaker_y)
                v_parts.append(vp)
                if kind == "nar_hook":
                    sub_events.append((st_f / FPS, hook_end_frame / FPS, payload.style, payload.disp, payload.pos))
                else:
                    sub_events.append((st_f / FPS, next_st_f / FPS, payload.style, payload.disp, payload.pos))

        v_list = build_dir / "v_list.txt"
        v_list.write_text("\n".join(f"file '{p.name}'" for p in v_parts), encoding="utf-8")
        merged_v = build_dir / "merged_v.mp4"
        subprocess.run([ff, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(v_list), "-c", "copy", str(merged_v)], check=True, cwd=build_dir)

        ass_lines = _build_ass_header()
        for st, en, style, txt, pos in sub_events:
            px, py = pos if pos else (540, 960)
            if style in ("HookWhite", "HookYellow", "HookRed", "NarMid"):
                anim = (
                    rf"\move({px},{py + 12},{px},{py},0,55)"
                    r"\fscx82\fscy82\t(0,50,0.6,\fscx110\fscy110)\t(50,105,\fscx100\fscy100)"
                )
            else:
                anim = rf"\fad(60,40)\pos({px},{py})"
            ass_lines.append(f"Dialogue: 0,{ass_time(st)},{ass_time(en)},{style},,0,0,0,,{{{anim}}}{txt}")
        (build_dir / "subs.ass").write_text("\n".join(ass_lines) + "\n", encoding="utf-8")

        mute_ranges = [
            (st_f / FPS, en_f / FPS)
            for st_f, en_f, kind, payload in v_blocks
            if kind == "real" and isinstance(payload, RealSpec) and payload.is_music
        ]
        bgm_wav = build_dir / "bgm_48k.wav"
        subprocess.run([
            ff, "-y", "-v", "error", "-stream_loop", "-1", "-i", str(bgm_m4a),
            "-t", f"{total_dur:.6f}", "-ar", str(SAMPLE_RATE), "-ac", "2", str(bgm_wav),
        ], check=True)
        duck_bgm_wav(bgm_wav, mute_ranges)
        master_placements: list[tuple[float, Path, float] | tuple[float, Path]] = [
            (0.0, merged_a, 1.2),
            (0.0, bgm_wav, 0.085),
        ]
        for st_t, se_kind in se_events:
            master_placements.append((st_t, se_map[se_kind], 1.0))
        master_a = build_dir / "master_a.wav"
        mix_pcm_timeline(master_placements, total_dur, master_a)

        flt = (
            f"[0:v]subtitles=subs.ass:{ass_fontsdir_opt()},format=yuv420p[v];"
            f"[1:a]afade=t=in:st=0:d=0.03,afade=t=out:st={max(0, total_dur - 0.1):.2f}:d=0.1[a]"
        )
        (build_dir / "flt.txt").write_text(flt, encoding="utf-8")
        subprocess.run([
            ff, "-y", "-v", "error", "-i", str(merged_v), "-i", str(master_a),
            "-filter_complex_script", "flt.txt",
            "-map", "[v]", "-map", "[a]",
            "-t", f"{total_dur:.6f}",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(out_mp4),
        ], check=True, cwd=build_dir)
        log.info("解説型動画生成完了: %s (%.2fs)", out_mp4, total_dur)
        return out_mp4
    finally:
        if vv_proc is not None:
            vv_proc.terminate()
