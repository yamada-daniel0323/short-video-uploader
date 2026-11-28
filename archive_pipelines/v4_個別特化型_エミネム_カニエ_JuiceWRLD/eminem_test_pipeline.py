"""`eminem台本` 専用テストパイプライン（連文一括VOICEVOX＋3ステップ先行タイムライン版）。

手順:
  1. 連続するナレーションはグループ単位で一括VOICEVOX合成し（ぶつ切り防止・語尾余韻保持）、
     モーラ時間情報から各テロップの正確な切替時刻を算出してタイムラインに先行配置
  2. ナレーション間のスロットに、前後の間合い（ブツッ音防止の無音＋フェード）を空けて動画付き音声を挿入
  3. 映像がない箇所（ナレーション区間）へ、テロップ切り替えと1フレーム単位で同期した背景映像を配置

使い方:
  python pipelines/eminem_test_pipeline.py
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

from PIL import Image, ImageDraw, ImageFont, ImageFilter

from modules.config import load_settings, log, resolve_path, ytdlp_cmd
from modules.editor import ass_time, ffmpeg_bin, probe_duration

FPS = 30
SAMPLE_RATE = 48000
VOICEVOX_SPEAKER_ID = 13  # 青山龍星（ノーマル：重厚・低音ボイス）
VOICEVOX_SPEED = 1.18     # 全ナレーション統一スピード
VOICEVOX_PITCH = -0.02
FONT_PATH = str(resolve_path("fonts/keifont.ttf"))
GAP_FRAMES = 4            # ナレーション⇔動画付き音声の切り替え間合い（4f = 0.133s、ブツッ音防止）

YT_SOURCES: list[tuple[str, str, int, int]] = [
    ("real_slim_shady", "eJO5HU_7_1w", 0, 90),
    ("without_me", "YVkUvmDQ3HY", 0, 90),
    ("forgot_about_dre", "QFcv5Ma8u8k", 40, 120),
    ("lose_yourself", "xFYQQPAOz7Y", 0, 90),
    ("obama_detroit", "AZoyYqHvLVk", 0, 55),
    ("graveyard_trailer", "vOJD-6vQpXU", 0, 27),
    ("superbowl", "aZgopZMc8pA", 0, 60),
    ("fifty_eminem", "gKDdmRJBcrU", 0, 60),
]


@dataclass
class NarPart:
    speak: str
    disp: str
    src_key: str
    ss: float
    layout: str = "letterbox"
    ov_album: bool = False
    red: bool = False
    style: str = "NarMid"
    pos: tuple[int, int] | None = None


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


def ensure_sources(cfg: dict[str, Any], assets_dir: Path) -> dict[str, Path]:
    assets_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}
    for name, vid, ss, en in YT_SOURCES:
        dst = assets_dir / f"{name}.mp4"
        if dst.exists() and dst.stat().st_size > 10_000:
            out[name] = dst
            continue
        url = f"https://www.youtube.com/watch?v={vid}"
        cmd = ytdlp_cmd(cfg) + [
            "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b",
            "--merge-output-format", "mp4",
            "--download-sections", f"*{ss}-{en}",
            "--no-playlist",
            "-o", str(dst),
            url,
        ]
        log.info("素材DL中: %s (%s)", name, vid)
        subprocess.run(cmd, check=True)
        out[name] = dst
    return out


def make_album_card_overlay(out_png: Path) -> None:
    """『The Marshall Mathers LP』公式風ジャケット＋紫ネオン発光枠。"""
    im = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    glow = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    x1, y1, x2, y2 = 240, 520, 840, 1040
    gd.rectangle([x1 - 14, y1 - 14, x2 + 14, y2 + 14], outline=(190, 60, 255, 255), width=28)
    glow = glow.filter(ImageFilter.GaussianBlur(18))
    im.alpha_composite(glow)
    d = ImageDraw.Draw(im)
    d.rectangle([x1, y1, x2, y2], fill=(28, 28, 34, 245), outline=(220, 130, 255, 255), width=6)
    f_big = ImageFont.truetype(FONT_PATH, 46)
    f_sm = ImageFont.truetype(FONT_PATH, 28)
    d.text((x1 + 45, y1 + 180), "THE MARSHALL", font=f_big, fill=(240, 240, 245, 255))
    d.text((x1 + 70, y1 + 245), "MATHERS LP", font=f_big, fill=(220, 140, 255, 255))
    d.text((x1 + 185, y1 + 330), "EMINEM (2000)", font=f_sm, fill=(170, 175, 190, 255))
    im.save(out_png)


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
    """1パートずつ同一スピードでVOICEVOX合成し、語尾を削らず（silenceremove不使用）正確な秒数を返す。"""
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

    # 語尾を削らず音質補正＋先頭/末尾のマイクロフェードのみでブツッ音とぶつ切りを防止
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
    """確定済みタイムライン時刻に従って全WAVをサンプル単位（誤差0サンプル・amixズレ回避）で合成する。"""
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


def render_v_seg(
    ff: str, src: Path, ss: float, n_frames: int, dst: Path,
    layout: str = "letterbox", overlay_png: Path | None = None, red_tint: bool = False,
) -> None:
    """厳密に n_frames 分（30fps）の動画セグメントを生成する。"""
    dur = n_frames / FPS
    if layout == "letterbox":
        vf = (
            "split[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=26,eq=brightness=-0.22[b];"
            "[fg]scale=1080:-2[f];"
            "[b][f]overlay=(W-w)/2:(H-h)/2"
        )
    elif layout == "full_clear":
        vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
    else:
        vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=10,eq=brightness=-0.06"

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


def build_timeline_items() -> list[NarGroup | RealSpec]:
    """『eminem台本』のナレーショングループと動画付き音声の並びを定義する。"""
    return [
        # 1. 冒頭3行フック（内容と直結するタイトルへ変更）
        NarGroup([
            NarPart("だいとうりょうにも、", "大統領にも", "real_slim_shady", 42.0, "full_clear", style="HookWhite", pos=(540, 800)),
            NarPart("みとめられた、", "認められた", "superbowl", 15.0, "full_clear", style="HookYellow", pos=(540, 950)),
            NarPart("でんせつの、はくじんラッパー。", "伝説の白人ラッパー", "superbowl", 25.0, "full_clear", style="HookWhite", pos=(540, 1100)),
        ], is_hook=True),

        # 2. 導入（エミネム本人映像で統一）
        NarGroup([
            NarPart("せんきゅうひゃくきゅうじゅうねんだいまつ、", "1990年代末", "real_slim_shady", 12.0),
            NarPart("いっせいをふうびした、", "一世を風靡した", "superbowl", 24.0, red=True),
            NarPart("エミネム。", "Eminem", "real_slim_shady", 42.0),
        ], se_before=True),

        # 3. 動画付き音声①：50 Cent インタビュー（9.64s通し）
        RealSpec("fifty_eminem", 8.64, 9.64, [
            (0.0, 2.10, "The one Grammy I have is for Crack a Bottle.", "俺が獲った唯一のグラミー賞も"),
            (2.10, 5.04, "I couldn't even have that without him.", "彼がいなきゃ絶対に獲れなかった"),
            (5.04, 9.64, "That's why I have so much value for him.", "キャリアだけじゃなく人生で尊敬してる"),
        ], is_music=False, fade_out=0.25),

        # 4. 展開
        NarGroup([
            NarPart("このことばどおり、エミネムは、", "この言葉通り、エミネムは", "without_me", 25.0),
            NarPart("ザ・マーシャル・マザーズ・エルピーを、だいヒットさせ、", "『The Marshall Mathers LP』を\\N大ヒットさせ", "without_me", 45.0, ov_album=True),
            NarPart("とうじのトッププロデューサー、ドクター・ドレーとも、きょうえん。", "ドクター・ドレーとも共演", "forgot_about_dre", 47.0),
        ], se_before=True),

        # 5. 動画付き音声②：『Forgot About Dre』（way? 終わり 50.90s で余分なくカット）
        RealSpec("forgot_about_dre", 47.40, 3.50, [
            (0.0, 1.85, "So what do you say to somebody you hate?", "嫌いな奴に何て言ってやる？"),
            (1.85, 3.50, "Or anyone tryna bring trouble your way?", "邪魔してくる連中には？"),
        ], is_music=True, fade_out=0.12),

        # 6. 『Lose Yourself』紹介 → 動画付き音声③
        NarGroup([
            NarPart("にせんにねんには、ルーズ・ユアセルフが、だいヒット。", "2002年には\\N『Lose Yourself』が大ヒット", "lose_yourself", 40.0),
        ]),
        RealSpec("lose_yourself", 52.80, 6.80, [
            (0.0, 3.70, "His palms are sweaty, knees weak, arms are heavy", "手のひらは汗ばみ 膝は震え 腕は重い"),
            (3.70, 6.80, "There's vomit on his sweater already, mom's spaghetti", "セーターには吐瀉物 ママのスパゲッティ"),
        ], is_music=True, fade_out=0.25),

        # 7. 成長・問いかけ
        NarGroup([
            NarPart("ヒップホップのわくをこえ、", "ヒップホップの枠を超え", "superbowl", 32.0),
            NarPart("せかいをだいひょうする、アーティストへとせいちょうしました。", "世界を代表する\\Nアーティストへと成長", "superbowl", 36.0),
            NarPart("ではみなさん、いまのエミネムを、しっているでしょうか。", "では皆さん、今のエミネムを\\N知っているでしょうか", "graveyard_trailer", 3.0),
        ]),

        # 8. 動画付き音声④：オバマ元大統領 集会ラップ
        RealSpec("obama_detroit", 17.0, 7.0, [
            (0.0, 3.5, "Now I notice my palms are sweaty,", "今気づいた 手のひらが汗ばみ"),
            (3.5, 7.0, "knees weak, arms are heavy.", "膝は震え 腕は重い"),
        ], is_music=True, fade_out=0.30),

        # 9. 結び
        NarGroup([
            NarPart("まさかのほんにんこうにんで、だいとうりょうまでラップ！", "まさかの本人公認で\\N大統領までラップ！", "obama_detroit", 25.0),
            NarPart("かこのかげきなべつじんかくを、みずからほうむりさり、", "過去の過激な別人格を\\N自ら葬り去り", "graveyard_trailer", 10.0),
            NarPart("かいがいではもう、スリムシェイディは、", "海外ではもう\\Nスリム・シェイディは", "graveyard_trailer", 16.0),
            NarPart("しんだことになって、はなしがすすめられています。", "死んだことになって\\N話が進められています", "graveyard_trailer", 21.0),
        ]),
    ]


def run_eminem_test_pipeline(out_filename: str = "069_大統領にも認められた伝説の白人ラッパー_エミネム.mp4") -> Path:
    cfg = load_settings()
    ff = ffmpeg_bin(cfg)
    work_dir = resolve_path("work/eminem_pipeline")
    assets_dir = work_dir / "assets"
    build_dir = work_dir / "build"
    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)

    vv_proc = ensure_voicevox()
    try:
        return _run_pipeline_body(cfg, ff, assets_dir, build_dir, out_filename=out_filename)
    finally:
        if vv_proc is not None:
            vv_proc.terminate()


def _run_pipeline_body(
    cfg: dict[str, Any], ff: str, assets_dir: Path, build_dir: Path,
    out_filename: str = "069_大統領にも認められた伝説の白人ラッパー_エミネム.mp4",
) -> Path:
    srcs = ensure_sources(cfg, assets_dir)
    bgm_m4a = resolve_path("work/bgm/Hip_Hop_Rap_Instrumental_Crying_Over_You_christophermorrow_N.m4a")

    album_png = build_dir / "album.png"
    make_album_card_overlay(album_png)

    se_whoosh = build_dir / "whoosh.wav"
    subprocess.run([
        ff, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.14",
        "-af", "afade=t=in:st=0:d=0.01,afade=t=out:st=0.03:d=0.11,volume=0.35", "-ar", str(SAMPLE_RATE), "-ac", "2", str(se_whoosh),
    ], check=True)

    items = build_timeline_items()

    # =========================================================================
    # STEP 1: 全ナレーションをパート単位・同一スピードで先行生成（ズレ0保証）
    # =========================================================================
    nar_parts_data: dict[tuple[int, int], tuple[Path, int]] = {}
    for idx, item in enumerate(items):
        if isinstance(item, NarGroup):
            for p_i, part in enumerate(item.parts):
                wav_p = build_dir / f"nar_{idx:03d}_{p_i:02d}.wav"
                dur_s = gen_tts_part_uniform(ff, part.speak, wav_p)
                n_frames = max(1, math.ceil(dur_s * FPS))
                nar_parts_data[(idx, p_i)] = (wav_p, n_frames)

    # =========================================================================
    # STEP 2: タイムライン構築（ナレーション間に間合いを取って動画付き音声を挿入）
    # =========================================================================
    audio_placements: list[tuple[float, Path]] = []
    # 映像・テロップ切替用の平坦化ブロックリスト
    # (start_frame, end_frame, kind, payload)
    v_blocks: list[tuple[int, int, str, Any]] = []
    se_times: list[float] = []
    cur_frame = 0

    for idx, item in enumerate(items):
        if idx > 0:
            cur_frame += GAP_FRAMES

        if isinstance(item, NarGroup):
            if item.se_before:
                se_times.append(cur_frame / FPS)
            for p_i, part in enumerate(item.parts):
                wav_p, n_frames = nar_parts_data[(idx, p_i)]
                p_st_f = cur_frame
                p_en_f = cur_frame + n_frames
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

    # =========================================================================
    # STEP 3: 背景映像の配置＆ASS字幕生成（テロップ切替と1フレーム単位で完全同期）
    # =========================================================================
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

        # real 映像は曲/発話終了(en_f)でぴったり終わらせ、直後の間合い(GAP_FRAMES)は次シーン映像へ渡す
        v_start_f = prev_en_f if (kind != "real" and prev_kind == "real") else st_f
        v_end_f = en_f if (kind == "real" and next_kind is not None) else next_st_f
        v_frames = v_end_f - v_start_f
        vp = build_dir / f"v_{b_i:03d}.mp4"

        if kind == "real":
            assert isinstance(payload, RealSpec)
            render_v_seg(ff, srcs[payload.src_key], payload.ss, v_frames, vp, layout=payload.layout)
            v_parts.append(vp)
            base_t = st_f / FPS
            for rel_s, rel_e, en_txt, ja_txt in payload.lines:
                style_en = "LyricEn" if payload.is_music else "ArtEn"
                style_ja = "LyricJa" if payload.is_music else "ArtJa"
                py_en = 1320 if payload.is_music else 1325
                if en_txt:
                    sub_events.append((base_t + rel_s, base_t + rel_e, style_en, en_txt, (540, py_en)))
                if ja_txt:
                    sub_events.append((base_t + rel_s, base_t + rel_e, style_ja, ja_txt, (540, 1405)))
        else:
            assert isinstance(payload, NarPart)
            ov = album_png if payload.ov_album else None
            render_v_seg(ff, srcs[payload.src_key], payload.ss, v_frames, vp, layout=payload.layout, overlay_png=ov, red_tint=payload.red)
            v_parts.append(vp)
            if kind == "nar_hook":
                sub_events.append((st_f / FPS, hook_end_frame / FPS, payload.style, payload.disp, payload.pos))
            else:
                sub_events.append((st_f / FPS, next_st_f / FPS, payload.style, payload.disp, payload.pos))

    v_list = build_dir / "v_list.txt"
    v_list.write_text("\n".join(f"file '{p.name}'" for p in v_parts), encoding="utf-8")
    merged_v = build_dir / "merged_v.mp4"
    subprocess.run([ff, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(v_list), "-c", "copy", str(merged_v)], check=True, cwd=build_dir)

    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: HookWhite,Keifont,76,&H00FFFFFF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,1,0,1,9,3,5,40,40,0,1",
        "Style: HookYellow,Keifont,102,&H0000E6FF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,1,0,1,10,3,5,40,40,0,1",
        "Style: NarMid,Keifont,68,&H00FFFFFF,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,9,3,5,40,40,0,1",
        "Style: ArtEn,Meiryo,32,&H00E8ECF2,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,0,0,1,5,2,5,50,50,0,1",
        "Style: ArtJa,Meiryo,48,&H00FFD27A,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,7,2,5,40,40,0,1",
        "Style: LyricEn,Arial,34,&H00F0F4FA,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,0,0,1,5,2,5,50,50,0,1",
        "Style: LyricJa,Yu Mincho,52,&H004CE6FF,&H000000FF,&H00000000,&HAA000000,-1,0,0,0,100,100,1,0,1,8,3,5,40,40,0,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for st, en, style, txt, pos in sub_events:
        px, py = pos if pos else (540, 1400)
        if style in ("HookWhite", "HookYellow", "NarMid"):
            # 1フレーム目から視認できる85%サイズで出現し、55msで112%へ弾むポップアップ演出
            anim = (
                rf"\move({px},{py + 14},{px},{py},0,65)"
                r"\fscx85\fscy85\t(0,55,0.6,\fscx112\fscy112)\t(55,115,\fscx100\fscy100)"
            )
        else:
            # アーティスト発言・歌詞は読みやすさ重視でシンプルに表示
            anim = rf"\fad(60,40)\pos({px},{py})"
        ass_lines.append(f"Dialogue: 0,{ass_time(st)},{ass_time(en)},{style},,0,0,0,,{{{anim}}}{txt}")
    (build_dir / "subs.ass").write_text("\n".join(ass_lines) + "\n", encoding="utf-8")

    # BGM・SE・主音声をすべてPython PCM合成に統一（FFmpeg amix による1.7秒音ズレを完全防止）
    bgm_wav = build_dir / "bgm_48k.wav"
    subprocess.run([
        ff, "-y", "-v", "error", "-stream_loop", "-1", "-i", str(bgm_m4a),
        "-t", f"{total_dur:.6f}", "-ar", str(SAMPLE_RATE), "-ac", "2", str(bgm_wav),
    ], check=True)
    master_placements: list[tuple[float, Path, float] | tuple[float, Path]] = [
        (0.0, merged_a, 1.2),
        (0.0, bgm_wav, 0.055),
    ]
    for st_t in se_times:
        master_placements.append((st_t, se_whoosh, 1.0))
    master_a = build_dir / "master_a.wav"
    mix_pcm_timeline(master_placements, total_dur, master_a)

    out_mp4 = resolve_path(f"2_未投稿ストック/{out_filename}")
    flt = (
        "[0:v]subtitles=subs.ass:fontsdir='C\\:/Users/RD/dev/short-video-uploader/fonts',format=yuv420p[v];"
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
    log.info("パイプライン生成完了: %s (%.2fs)", out_mp4, total_dur)
    return out_mp4


if __name__ == "__main__":
    run_eminem_test_pipeline()
