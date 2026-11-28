from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from db.database import connect, init_db
from modules import uploader
from modules.config import ffmpeg_bin, load_settings, log, resolve_path
from modules.editor import ass_time, probe_duration
from pipelines.explainer_engine import (
    FPS,
    SAMPLE_RATE,
    _build_ass_header,
    ass_fontsdir_opt,
    ensure_voicevox,
    extract_real_audio,
    gen_tts_part_uniform,
    mix_pcm_timeline,
)
from pipelines.run_explainer import (
    next_stock_number,
    register_explainer_clip,
    safe_filename_part,
)

JOB_DIR = ROOT_DIR / "work" / "juice_wrld_job"
ASSETS_DIR = JOB_DIR / "assets"
IMAGES_DIR = JOB_DIR / "images"
BUILD_DIR = JOB_DIR / "build"
FONT_KEI = ROOT_DIR / "fonts" / "keifont.ttf"


def _font(size: int) -> ImageFont.FreeTypeFont:
    if FONT_KEI.exists():
        return ImageFont.truetype(str(FONT_KEI), size)
    return ImageFont.truetype("C:/Windows/Fonts/meiryob.ttc", size)


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int, int],
    stroke_fill: tuple[int, int, int, int] = (0, 0, 0, 220),
    stroke_width: int = 4,
) -> None:
    draw.text(
        (cx, cy),
        text,
        font=font,
        fill=fill,
        anchor="mm",
        stroke_width=stroke_width,
        stroke_fill=stroke_fill,
    )


def _make_dark_blur_bg(src_rgb: Image.Image, blur_radius: int, shade_rgba: tuple[int, int, int, int]) -> Image.Image:
    """画像を9:16中央クロップしてブラー＆暗めオーバーレイを合成したRGBA背景を返す。"""
    sw, sh = src_rgb.size
    crop_w = int(sh * 9 / 16)
    if crop_w <= sw:
        left = max(0, (sw - crop_w) // 2)
        base = src_rgb.crop((left, 0, left + crop_w, sh)).resize((1080, 1920), Image.Resampling.LANCZOS)
    else:
        scaled = src_rgb.resize((1920, 1920), Image.Resampling.LANCZOS)
        base = scaled.crop((420, 0, 1500, 1920))
    blurred = base.filter(ImageFilter.GaussianBlur(radius=blur_radius)).convert("RGBA")
    shade = Image.new("RGBA", (1080, 1920), shade_rgba)
    return Image.alpha_composite(blurred, shade)


def _ease_out(t: float) -> float:
    x = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - x) ** 3


def _overshoot_scale(t: float, s0: float = 0.30, peak: float = 1.15) -> float:
    x = max(0.0, min(1.0, t))
    if x < 0.65:
        return s0 + (peak - s0) * _ease_out(x / 0.65)
    u = (x - 0.65) / 0.35
    smooth = u * u * (3.0 - 2.0 * u)
    return peak + (1.0 - peak) * smooth


def _pill_bounce_scale(t: float) -> float:
    x = max(0.0, min(1.0, t))
    if x < 0.55:
        return 0.45 + (1.14 - 0.45) * _ease_out(x / 0.55)
    if x < 0.80:
        u = (x - 0.55) / 0.25
        return 1.14 + (0.97 - 1.14) * u
    u = (x - 0.80) / 0.20
    return 0.97 + (1.00 - 0.97) * u


def _paste_scaled_rgba(
    dst: Image.Image,
    sprite: Image.Image,
    cx: int,
    cy: int,
    scale: float,
    alpha_mul: float = 1.0,
) -> None:
    """透明RGBAスプライトを中心座標(cx, cy)基準でスケール・フェード合成する。"""
    if scale <= 0.01 or alpha_mul <= 0.01:
        return
    nw = max(1, int(round(sprite.width * scale)))
    nh = max(1, int(round(sprite.height * scale)))
    resized = sprite if (nw == sprite.width and nh == sprite.height) else sprite.resize((nw, nh), Image.Resampling.BILINEAR)
    if alpha_mul < 0.999:
        r, g, b, a = resized.split()
        a = a.point(lambda p: int(p * alpha_mul))
        resized = Image.merge("RGBA", (r, g, b, a))
    dst.paste(resized, (cx - nw // 2, cy - nh // 2), resized)


def _make_card_sprite(cw: int, ch: int, fill_rgba: tuple[int, int, int, int], outline_rgba: tuple[int, int, int, int]) -> Image.Image:
    """角丸カード土台スプライト（余白20px込み）を作成する。"""
    spr = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    ImageDraw.Draw(spr).rounded_rectangle(
        (20, 20, cw - 20, ch - 20),
        radius=36,
        fill=fill_rgba,
        outline=outline_rgba,
        width=6,
    )
    return spr


def _make_pill_with_mask(pw: int, ph: int, text: str, font_size: int) -> tuple[Image.Image, Image.Image]:
    """黄色強調ピルバナーと光沢マスク用グレースケール画像を生成する。"""
    pill = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    pl_d = ImageDraw.Draw(pill)
    pl_d.rounded_rectangle((15, 15, pw - 15, ph - 15), radius=28, fill=(255, 206, 48, 255))
    _draw_centered_text(pl_d, pw // 2, ph // 2, text, _font(font_size), (18, 18, 22, 255), stroke_fill=(255, 240, 180, 200), stroke_width=0)
    mask = Image.new("L", (pw, ph), 0)
    ImageDraw.Draw(mask).rounded_rectangle((15, 15, pw - 15, ph - 15), radius=28, fill=255)
    return pill, mask


def _apply_diagonal_shine(pill_base: Image.Image, pill_mask: Image.Image, progress: float) -> Image.Image:
    """ピルバナー内部に左→右へ走る斜めの白光沢ハイライトを合成する。"""
    if not (0.0 <= progress <= 1.0):
        return pill_base
    pw, ph = pill_base.size
    sx = int(-160 + progress * (pw + 300))
    shine = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    poly = [(sx, 0), (sx + 95, 0), (sx + 35, ph), (sx - 60, ph)]
    ImageDraw.Draw(shine).polygon(poly, fill=(255, 255, 255, 130))
    clipped = Image.composite(shine, Image.new("RGBA", (pw, ph), (0, 0, 0, 0)), pill_mask)
    return Image.alpha_composite(pill_base, clipped)


def _draw_flash_ring(
    draw: ImageDraw.ImageDraw,
    rect: tuple[int, int, int, int],
    progress: float,
) -> None:
    """バナー登場時に外へ広がる白〜ゴールドのフラッシュリングを描画する。"""
    if not (0.0 <= progress <= 1.0):
        return
    exp = int(round(44 * _ease_out(progress)))
    fa = int(round(230 * (1.0 - progress)))
    if fa > 2:
        x0, y0, x1, y1 = rect
        draw.rounded_rectangle(
            (x0 - exp, y0 - exp // 2, x1 + exp, y1 + exp // 2),
            radius=28 + exp // 3,
            outline=(255, 248, 200, fa),
            width=6,
        )


def _render_frames_to_mp4(ff: str, frames: int, out_mp4: Path, label: str, make_frame: Any) -> None:
    """各フレーム生成コールバックからRGB生データをffmpegへパイプ渡ししてMP4を書き出す。"""
    proc = subprocess.Popen(
        [
            ff, "-y", "-v", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1080x1920", "-r", str(FPS),
            "-i", "pipe:0",
            "-frames:v", str(frames),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p", "-an",
            str(out_mp4),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        for f in range(frames):
            proc.stdin.write(make_frame(f).convert("RGB").tobytes())
        proc.stdin.close()
        ret = proc.wait()
        if ret != 0:
            raise subprocess.CalledProcessError(ret, f"ffmpeg {label}")
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        raise


def build_drfl_card(out_png: Path, cover_path: Path) -> None:
    """『Death Race for Love』ジャケットを映える縦型ステージに配置。"""
    cover = Image.open(cover_path).convert("RGB")
    canvas = _make_dark_blur_bg(cover, blur_radius=32, shade_rgba=(10, 6, 8, 175))
    draw = ImageDraw.Draw(canvas)
    art_size = 780
    art_x = (1080 - art_size) // 2
    art_y = 330
    draw.rounded_rectangle(
        (art_x - 10, art_y - 10, art_x + art_size + 10, art_y + art_size + 10),
        radius=20,
        fill=(240, 88, 34, 150),
    )
    art_resized = cover.resize((art_size, art_size), Image.Resampling.LANCZOS)
    canvas.paste(art_resized, (art_x, art_y))
    canvas.convert("RGB").save(out_png, format="PNG")


def _make_calendar_sprite(active_cells: int) -> Image.Image:
    """日付マスが順に点灯するカレンダーアイコンスプライトを生成する。"""
    spr = Image.new("RGBA", (190, 176), (0, 0, 0, 0))
    d = ImageDraw.Draw(spr)
    cx, cy, cw, ch = 20, 26, 150, 136
    d.rounded_rectangle((cx, cy, cx + cw, cy + ch), radius=18, outline=(255, 220, 100, 255), width=6, fill=(28, 34, 52, 255))
    d.rounded_rectangle((cx, cy, cx + cw, cy + 42), radius=14, fill=(235, 72, 66, 255))
    d.line((cx + 42, cy - 12, cx + 42, cy + 16), fill=(255, 255, 255, 255), width=7)
    d.line((cx + 108, cy - 12, cx + 108, cy + 16), fill=(255, 255, 255, 255), width=7)
    idx = 0
    for r in range(2):
        for c in range(3):
            gx = cx + 28 + c * 38
            gy = cy + 62 + r * 30
            col = (255, 212, 58, 255) if idx < active_cells else (180, 192, 215, 175)
            d.rounded_rectangle((gx, gy, gx + 20, gy + 16), radius=3, fill=col)
            idx += 1
    return spr


def _make_clock_sprite(frame_idx: int) -> Image.Image:
    """フレーム進行に合わせて長針・短針が回転する時計アイコンスプライトを生成する。"""
    spr = Image.new("RGBA", (170, 170), (0, 0, 0, 0))
    d = ImageDraw.Draw(spr)
    cx, cy, cr = 85, 85, 68
    d.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), fill=(28, 34, 52, 255), outline=(255, 220, 100, 255), width=6)
    ang_h = -math.pi / 2 + frame_idx * 0.08
    ang_m = -math.pi / 2 + frame_idx * 0.36
    d.line((cx, cy, cx + int(round(32 * math.cos(ang_h))), cy + int(round(32 * math.sin(ang_h)))), fill=(255, 255, 255, 255), width=7)
    d.line((cx, cy, cx + int(round(46 * math.cos(ang_m))), cy + int(round(46 * math.sin(ang_m)))), fill=(255, 204, 64, 255), width=6)
    d.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill=(255, 204, 64, 255))
    return spr


def render_animated_duration_video(ff: str, frames: int, out_mp4: Path) -> None:
    """0:07–0:08: カレンダー点灯・時計回転＋『数ヶ月〜1年以上』バウンス＆シャインアニメ動画を生成する。"""
    bg_jpg = BUILD_DIR / "_dur_bg.jpg"
    subprocess.run(
        [
            ff, "-y", "-v", "error", "-ss", "124.5",
            "-i", str(ASSETS_DIR / "studio_vlog.mp4"),
            "-frames:v", "1", "-q:v", "2", str(bg_jpg),
        ],
        check=True,
    )
    bg_canvas = _make_dark_blur_bg(Image.open(bg_jpg).convert("RGB"), blur_radius=18, shade_rgba=(8, 10, 18, 175))
    card_base = _make_card_sprite(930, 690, (18, 22, 34, 232), (255, 204, 64, 240))

    hdr_spr = Image.new("RGBA", (660, 80), (0, 0, 0, 0))
    _draw_centered_text(ImageDraw.Draw(hdr_spr), 330, 40, "一般的なアルバム制作期間", _font(42), (195, 208, 230, 255), stroke_width=3)

    cap_spr = Image.new("RGBA", (800, 70), (0, 0, 0, 0))
    _draw_centered_text(ImageDraw.Draw(cap_spr), 400, 35, "作詞・推敲・録り直しを何度も反復", _font(38), (235, 240, 248, 240), stroke_width=3)

    pw, ph = 820, 176
    pill_base, pill_mask = _make_pill_with_mask(pw, ph, "数ヶ月〜1年以上", font_size=86)

    def _frame(f: int) -> Image.Image:
        frame = bg_canvas.copy()
        card_p = _ease_out((f + 1) / 8.0) if f < 8 else 1.0
        _paste_scaled_rgba(frame, card_base, 540, 685, 0.80 + 0.20 * card_p, alpha_mul=card_p)

        ov = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
        ov_d = ImageDraw.Draw(ov)

        if f >= 3:
            cal_p = min(1.0, (f - 3) / 11.0)
            active = min(6, max(0, (f - 6) // 3))
            _paste_scaled_rgba(ov, _make_calendar_sprite(active), 430, 488, _overshoot_scale(cal_p), alpha_mul=min(1.0, cal_p * 2.5))
            hp = _ease_out((f - 3) / 8.0)
            _paste_scaled_rgba(ov, hdr_spr, 540, 625 - int(round(16 * (1.0 - hp))), 1.0, alpha_mul=hp)

        if f >= 4:
            clk_p = min(1.0, (f - 4) / 11.0)
            _paste_scaled_rgba(ov, _make_clock_sprite(f), 650, 488, _overshoot_scale(clk_p), alpha_mul=min(1.0, clk_p * 2.5))

        if f >= 8:
            if f <= 22:
                pp = (f - 8) / 14.0
                dy = int(round(75 * (1.0 - _ease_out(min(1.0, pp / 0.65)))))
                pscale = _pill_bounce_scale(pp)
                palpha = min(1.0, pp * 3.0)
                cur_pill = pill_base
            else:
                dy = 0
                pscale = 1.0 + 0.025 * math.sin((f - 22) * 2.0 * math.pi / 16.0)
                palpha = 1.0
                sweep_t = ((f - 22) % 24) / 20.0
                cur_pill = _apply_diagonal_shine(pill_base, pill_mask, sweep_t)
            _paste_scaled_rgba(ov, cur_pill, 540, 765 + dy, pscale, alpha_mul=palpha)

        if 10 <= f <= 20:
            _draw_flash_ring(ov_d, (145, 692, 935, 838), (f - 10) / 10.0)

        if f >= 12:
            cp = _ease_out((f - 12) / 8.0)
            _paste_scaled_rgba(ov, cap_spr, 540, 918, 1.0, alpha_mul=cp)

        return Image.alpha_composite(frame, ov)

    _render_frames_to_mp4(ff, frames, out_mp4, "animated_duration", _frame)


def render_animated_billboard_video(
    ff: str,
    cover_path: Path,
    frames: int,
    out_mp4: Path,
) -> None:
    """ビルボードチャート1位＋『ほぼ全曲一発録り』の登場＆シャインアニメーション動画を生成する。"""
    cover = Image.open(cover_path).convert("RGB")
    bg_canvas = _make_dark_blur_bg(cover, blur_radius=36, shade_rgba=(8, 10, 16, 192))
    card_base = _make_card_sprite(950, 815, (14, 18, 28, 240), (255, 200, 54, 245))

    hdr_spr = Image.new("RGBA", (620, 100), (0, 0, 0, 0))
    _draw_centered_text(ImageDraw.Draw(hdr_spr), 310, 50, "BILLBOARD 200 CHART", _font(40), (220, 230, 245, 255), stroke_width=4)

    num_spr = Image.new("RGBA", (360, 240), (0, 0, 0, 0))
    _draw_centered_text(ImageDraw.Draw(num_spr), 180, 120, "#1", _font(175), (255, 215, 55, 255), stroke_fill=(45, 20, 0, 240), stroke_width=10)

    badge_spr = Image.new("RGBA", (450, 130), (0, 0, 0, 0))
    bd_d = ImageDraw.Draw(badge_spr)
    bd_d.rounded_rectangle((15, 15, 435, 115), radius=24, fill=(224, 42, 42, 255), outline=(255, 224, 96, 255), width=4)
    _draw_centered_text(bd_d, 225, 65, "全米1位 獲得", _font(58), (255, 255, 255, 255), stroke_width=5)

    cap_spr = Image.new("RGBA", (860, 60), (0, 0, 0, 0))
    _draw_centered_text(ImageDraw.Draw(cap_spr), 430, 30, "DEATH RACE FOR LOVE (2019) — RECORDED IN 4 DAYS", _font(26), (200, 210, 225, 220), stroke_width=2)

    pw, ph = 820, 160
    pill_base, pill_mask = _make_pill_with_mask(pw, ph, "ほぼ全曲一発録り", font_size=72)
    bars = [110, 155, 205, 255, 340]
    bx0, by_base = 670, 735

    def _frame(f: int) -> Image.Image:
        frame = bg_canvas.copy()
        card_p = _ease_out((f + 1) / 10.0) if f < 10 else 1.0
        _paste_scaled_rgba(frame, card_base, 540, 687, 0.80 + 0.20 * card_p, alpha_mul=card_p)

        ov = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
        ov_d = ImageDraw.Draw(ov)

        for i, bh in enumerate(bars):
            bf = f - (4 + i * 2)
            if bf > 0:
                cur_h = max(8, int(round(bh * _ease_out(bf / 8.0))))
                x = bx0 + i * 52
                col = (255, 210, 62, 230) if i == len(bars) - 1 else (90, 110, 150, 165)
                ov_d.rounded_rectangle((x, by_base - cur_h, x + 36, by_base), radius=6, fill=col)

        if f >= 4:
            hp = _ease_out((f - 4) / 8.0)
            _paste_scaled_rgba(ov, hdr_spr, 410, 395 + int(round(16 * (1.0 - hp))), 1.0, alpha_mul=hp)
        if f >= 6:
            np = min(1.0, (f - 6) / 14.0)
            _paste_scaled_rgba(ov, num_spr, 395, 555, _overshoot_scale(np), alpha_mul=min(1.0, np * 2.5))
        if f >= 10:
            bp = min(1.0, (f - 10) / 14.0)
            _paste_scaled_rgba(ov, badge_spr, 355, 745, _overshoot_scale(bp), alpha_mul=min(1.0, bp * 2.5))

        if f >= 14:
            if f <= 30:
                pp = (f - 14) / 16.0
                dy = int(round(90 * (1.0 - _ease_out(min(1.0, pp / 0.65)))))
                pscale = _pill_bounce_scale(pp)
                palpha = min(1.0, pp * 3.0)
                cur_pill = pill_base
            else:
                dy = 0
                pscale = 1.0 + 0.025 * math.sin((f - 30) * 2.0 * math.pi / 18.0)
                palpha = 1.0
                sweep_t = ((f - 30) % 28) / 24.0
                cur_pill = _apply_diagonal_shine(pill_base, pill_mask, sweep_t)
            _paste_scaled_rgba(ov, cur_pill, 540, 910 + dy, pscale, alpha_mul=palpha)

        if 16 <= f <= 26:
            _draw_flash_ring(ov_d, (145, 845, 935, 975), (f - 16) / 10.0)

        if f >= 18:
            cp = _ease_out((f - 18) / 8.0)
            _paste_scaled_rgba(ov, cap_spr, 540, 1028, 1.0, alpha_mul=cp)

        return Image.alpha_composite(frame, ov)

    _render_frames_to_mp4(ff, frames, out_mp4, "animated_billboard", _frame)


def gen_tts_paced(
    ff: str,
    speak_text: str,
    tempo: float,
    raw_wav: Path,
    out_wav: Path,
    pad_pre: float = 0.0,
    pad_post: float = 0.0,
) -> float:
    """VOICEVOX音声を生成し、tempo調整＋前後微余白を付けてフレーム単位に揃える。"""
    gen_tts_part_uniform(ff, speak_text, raw_wav)
    afilters: list[str] = []
    if abs(tempo - 1.0) > 1e-3:
        afilters.append(f"atempo={tempo:.3f}")
    if pad_pre > 0.0:
        ms = int(round(pad_pre * 1000))
        afilters.append(f"adelay={ms}|{ms}")
    if pad_post > 0.0:
        afilters.append(f"apad=pad_dur={pad_post:.3f}")
    af_str = ",".join(afilters) if afilters else "anull"
    subprocess.run(
        [
            ff, "-y", "-v", "error", "-i", str(raw_wav),
            "-af", af_str,
            "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(out_wav),
        ],
        check=True,
    )
    return probe_duration(ff, out_wav)


def build_sfx_map(ff: str) -> dict[str, Path]:
    """アニメ登場・場面転換用の効果音6種を合成して返す。"""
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
        se_p = BUILD_DIR / f"_sfx_{se_name}.wav"
        subprocess.run(
            [
                ff, "-y", "-v", "error", "-f", "lavfi", "-i", src_expr,
                "-af", af_expr, "-ar", str(SAMPLE_RATE), "-ac", "2", str(se_p),
            ],
            check=True,
        )
        se_map[se_name] = se_p
    return se_map


def build_two_stage_bgm(
    ff: str,
    inst_src: Path,
    tension_start: float,
    drop_sec: float,
    total_dur: float,
    out_wav: Path,
) -> None:
    """著作権対策のためベースBGM＋終盤一部（約4.85秒）のみJuice WRLD楽曲のハイブリッドBGMをナレーション裏に生成する。"""
    del tension_start, drop_sec  # 互換シグネチャ維持
    base_bgm = ROOT_DIR / "work" / "bgm" / "Hip_Hop_Rap_Instrumental_Crying_Over_You_christophermorrow_N.m4a"
    if not base_bgm.exists():
        base_bgm = inst_src

    juice_dur = min(4.85, max(3.5, total_dur * 0.175))
    juice_start = max(0.0, total_dur - juice_dur)
    crossfade_sec = 0.35
    base_dur = min(total_dur, juice_start + crossfade_sec)
    base_fade_out_st = max(0.0, juice_start - 0.10)

    base_wav = out_wav.parent / "_bgm_base.wav"
    juice_wav = out_wav.parent / "_bgm_juice_part.wav"

    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-ss", "0.0", "-t", f"{base_dur:.3f}", "-i", str(base_bgm),
            "-af", (
                f"volume=0.055,"
                f"afade=t=in:st=0:d=0.15,"
                f"afade=t=out:st={base_fade_out_st:.3f}:d={crossfade_sec + 0.10:.3f}"
            ),
            "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(base_wav),
        ],
        check=True,
    )

    juice_fade_out_st = max(0.0, juice_dur - 0.03)
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-ss", "4.0", "-t", f"{juice_dur * 1.05:.3f}", "-i", str(inst_src),
            "-af", (
                f"aresample={SAMPLE_RATE},"
                f"asetrate={SAMPLE_RATE}*1.02,"
                f"aresample={SAMPLE_RATE},"
                f"atrim=0:{juice_dur:.3f},asetpts=PTS-STARTPTS,"
                f"volume=0.052,"
                f"afade=t=in:st=0:d={crossfade_sec:.3f},"
                f"afade=t=out:st={juice_fade_out_st:.3f}:d=0.03"
            ),
            "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(juice_wav),
        ],
        check=True,
    )

    mix_pcm_timeline([(0.0, base_wav, 1.0), (juice_start, juice_wav, 1.0)], total_dur, out_wav)


def _render_single_visual(
    ff: str,
    spec: dict[str, Any],
    frames: int,
    out_mp4: Path,
) -> None:
    dur = frames / FPS
    kind = spec["kind"]
    if kind == "animated_duration":
        render_animated_duration_video(ff, frames, out_mp4)
        return
    if kind == "animated_billboard":
        render_animated_billboard_video(ff, Path(spec["cover"]), frames, out_mp4)
        return
    if kind == "image":
        src = Path(spec["src"])
        z_end = float(spec.get("zoom_end", 1.045))
        vf = (
            f"scale=2160:3840:flags=lanczos,"
            f"zoompan=z='1+{(z_end - 1.0):.4f}*on/{max(1, frames)}':"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps={FPS},"
            f"format=yuv420p,setsar=1"
        )
        subprocess.run(
            [
                ff, "-y", "-v", "error",
                "-i", str(src),
                "-frames:v", str(frames), "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-an",
                str(out_mp4),
            ],
            check=True,
        )
        return

    src = Path(spec["src"])
    ss = float(spec["ss"])
    pts_mult = float(spec.get("pts_mult", 1.0))
    need_src_dur = dur / pts_mult + 0.6

    # カスタムクロップ（筆記アップやSOLRロゴ回避など）か標準9:16クロップ
    crop_top_ratio = float(spec.get("crop_top_ratio", 1.0))
    if "custom_crop" in spec:
        crop_filter = str(spec["custom_crop"])
    elif crop_top_ratio < 0.99:
        # 画面下部ウォーターマークを除外しつつ9:16縦長へ切り抜き
        x_ratio = float(spec.get("x_ratio", 0.50))
        crop_filter = (
            f"crop=iw:trunc(ih*{crop_top_ratio:.3f}/2)*2:0:0,"
            f"crop=min(iw\\,trunc(ih*9/16/2)*2):ih:clip(iw*{x_ratio:.3f}-ow/2\\,0\\,iw-ow):0"
        )
    else:
        x_ratio = float(spec.get("x_ratio", 0.50))
        crop_filter = f"crop=min(iw\\,trunc(ih*9/16/2)*2):ih:clip(iw*{x_ratio:.3f}-ow/2\\,0\\,iw-ow):0"

    zoom_fac = float(spec.get("zoom", 1.0))
    eq_raw = str(spec.get("eq", "contrast=1.05:saturation=1.08:brightness=-0.01")).strip()
    eq_str = eq_raw if eq_raw.startswith("eq=") else f"eq={eq_raw}"
    parts = [
        f"setpts={pts_mult:.3f}*(PTS-STARTPTS)",
        crop_filter,
    ]
    if zoom_fac > 1.001:
        sw = int(round(1080 * zoom_fac))
        sh = int(round(1920 * zoom_fac))
        parts.append(f"scale={sw}:{sh}:force_original_aspect_ratio=increase:flags=lanczos")
        parts.append("crop=1080:1920:(iw-1080)/2:(ih-1920)/2")
    else:
        parts.append("scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos")
        parts.append("crop=1080:1920")
    parts.extend([eq_str, f"fps={FPS}", "format=yuv420p", "setsar=1"])

    vf = ",".join(parts)
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-ss", f"{ss:.3f}", "-t", f"{need_src_dur:.3f}", "-i", str(src),
            "-frames:v", str(frames), "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-an",
            str(out_mp4),
        ],
        check=True,
    )


def render_timeline_video(
    ff: str,
    beats: list[dict[str, Any]],
    out_video_only: Path,
) -> None:
    """各ビートの映像セグメント（単一または2カット分割）を生成して厳密フレーム長で結合する。"""
    seg_files: list[Path] = []
    seg_idx = 0
    for b in beats:
        total_f = int(b["frames"])
        visuals = b["visuals"]
        if len(visuals) == 1:
            p = BUILD_DIR / f"_vseg_{seg_idx:02d}.mp4"
            _render_single_visual(ff, visuals[0], total_f, p)
            seg_files.append(p)
            seg_idx += 1
        else:
            f0 = int(round(total_f * float(visuals[0].get("share", 0.48))))
            f1 = total_f - f0
            for vspec, vf_cnt in ((visuals[0], f0), (visuals[1], f1)):
                p = BUILD_DIR / f"_vseg_{seg_idx:02d}.mp4"
                _render_single_visual(ff, vspec, vf_cnt, p)
                seg_files.append(p)
                seg_idx += 1

    concat_txt = BUILD_DIR / "_concat.txt"
    concat_txt.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in seg_files) + "\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-c", "copy", str(out_video_only),
        ],
        check=True,
    )


def write_ass(beats: list[dict[str, Any]], subs_ass: Path) -> None:
    """白文字・黄色文字・0:19無テロップ区間を含むASS字幕ファイルを書き出す。"""
    header = _build_ass_header()
    yellow_style = (
        "Style: YellowMid,Keifont,60,&H0000E6FF,&H000000FF,&H00000000,"
        "&HAA000000,-1,0,0,0,100,100,1,0,1,9,3,5,40,40,0,1"
    )
    lines: list[str] = []
    for ln in header:
        if ln == "[Events]":
            lines.append(yellow_style)
        lines.append(ln)

    for b in beats:
        disp = str(b.get("disp_text") or "").strip()
        if not disp:
            # 0:19 ラップ没入カットなどテロップを消す区間
            continue
        style = str(b.get("style") or "NarMid")
        prefix = str(b.get("ass_override") or r"{\pos(540,1245)}")
        st = ass_time(float(b["start_sec"]))
        ed = ass_time(float(b["end_sec"]))
        lines.append(f"Dialogue: 0,{st},{ed},{style},,0,0,0,,{prefix}{disp}")

    subs_ass.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> Path:
    os.chdir(ROOT_DIR)
    cfg = load_settings()
    ff = ffmpeg_bin(cfg)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)

    # 1. 高解像度ジャケットステージ画像生成
    drfl_card = BUILD_DIR / "card_drfl.png"
    build_drfl_card(drfl_card, IMAGES_DIR / "drfl_cover.jpg")

    # 2. VOICEVOX 起動 & ナレーション／実声オーディオ生成
    vv_proc = ensure_voicevox()
    try:
        beat_specs: list[dict[str, Any]] = [
            {
                "id": "00_hook",
                "audio_type": "tts",
                "speak": "ジュースワールドが、たった4日で全米1位を獲った",
                "tempo": 1.18,
                "disp_text": "Juice WRLDが\\N{\\c&H0000E6FF&\\fs72}たった4日で全米1位{\\c&H00FFFFFF&\\fs64}を獲った",
                "style": "NarMid",
                "ass_override": r"{\pos(540,1240)\fs64}",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "fire_booth_intro.mp4",
                        "ss": 41.2,
                        "x_ratio": 0.45,
                        "zoom": 1.03,
                    }
                ],
            },
            {
                "id": "01_interview",
                "audio_type": "real",
                "src": ASSETS_DIR / "interview_bc.mp4",
                "ss": 13.68,
                "dur": 2.30,
                "fade_out": 0.08,
                "real_gain": 1.15,
                "disp_text": "「本当にありえないスピードだった」",
                "style": "YellowMid",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "interview_bc.mp4",
                        "ss": 13.68,
                        "x_ratio": 0.45,
                        "zoom": 1.12,
                    }
                ],
            },
            {
                "id": "03_abnormal",
                "audio_type": "tts",
                "speak": "異常な方法。",
                "tempo": 1.06,
                "pad_pre": 0.12,
                "pad_post": 0.22,
                "disp_text": "異常な方法。",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "studio_vlog.mp4",
                        "ss": 92.8,
                        "x_ratio": 0.52,
                        "zoom": 1.04,
                        "eq": "contrast=1.12:saturation=1.14:brightness=0.04:gamma=1.20",
                    }
                ],
            },
            {
                "id": "05_normal_album",
                "audio_type": "tts",
                "speak": "通常、アルバム制作には",
                "tempo": 1.14,
                "disp_text": "通常、アルバム制作には",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "notebook_write.mp4",
                        "ss": 2.5,
                        "x_ratio": 0.52,
                        "zoom": 1.05,
                        "share": 0.48,
                    },
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "nick_mira.mp4",
                        "ss": 8.5,
                        "x_ratio": 0.36,
                        "zoom": 1.12,
                        "eq": "contrast=1.08:saturation=0.90:brightness=-0.04",
                    },
                ],
            },
            {
                "id": "07_months_years",
                "audio_type": "tts",
                "speak": "数ヶ月から1年以上かかり、",
                "tempo": 1.14,
                "disp_text": "数ヶ月から1年以上かかり",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "animated_duration",
                    }
                ],
            },
            {
                "id": "09_rewrites",
                "audio_type": "tts",
                "speak": "何度も歌詞を書き直すのが当たり前です。",
                "tempo": 1.15,
                "disp_text": "何度も歌詞を書き直すのが\\N当たり前です。",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "notebook_write.mp4",
                        "ss": 9.5,
                        "custom_crop": "crop=trunc(iw*0.42/2)*2:trunc(ih*0.75/2)*2:iw*0.30:ih*0.18",
                        "share": 0.45,
                    },
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "studio_vlog.mp4",
                        "ss": 124.2,
                        "x_ratio": 0.58,
                        "zoom": 1.06,
                        "eq": "contrast=1.10:saturation=1.14:brightness=0.04:gamma=1.18",
                    },
                ],
            },
            {
                "id": "12_empty_hands",
                "audio_type": "tts",
                "speak": "しかし彼は、紙もペンも一切使わず、",
                "tempo": 1.16,
                "disp_text": "しかし彼は紙もペンも一切使わず",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "studio_vlog.mp4",
                        "ss": 49.2,
                        "x_ratio": 0.50,
                        "zoom": 1.05,
                        "eq": "contrast=1.10:saturation=1.14:brightness=0.04:gamma=1.18",
                    }
                ],
            },
            {
                "id": "14_beat_to_mic",
                "audio_type": "tts",
                "speak": "ブースでビートを流した瞬間に、マイクへ向かいました。",
                "tempo": 1.15,
                "disp_text": "ブースでビートを流した瞬間に\\Nマイクへ向かいました。",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "nick_mira.mp4",
                        "ss": 69.5,
                        "x_ratio": 0.40,
                        "zoom": 1.06,
                        "share": 0.44,
                    },
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "studio_vlog.mp4",
                        "ss": 157.5,
                        "x_ratio": 0.50,
                        "zoom": 1.08,
                        "eq": "contrast=1.10:saturation=1.14:brightness=0.04:gamma=1.18",
                    },
                ],
            },
            {
                "id": "17_method_disclosure",
                "audio_type": "tts",
                "speak": "紙もペンも使わず、即興で歌い始める。",
                "tempo": 1.16,
                "disp_text": "紙もペンも使わず\\N{\\c&H0000E6FF&}即興で歌い始める{\\c&H00FFFFFF&}",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "fire_booth.mp4",
                        "ss": 16.8,
                        "x_ratio": 0.48,
                        "zoom": 1.00,
                    }
                ],
            },
            {
                "id": "20_drfl_cover",
                "audio_type": "tts",
                "speak": "そのまま頭の中だけで",
                "tempo": 1.14,
                "pad_post": 0.08,
                "disp_text": "そのまま頭の中だけで",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "studio_vlog.mp4",
                        "ss": 171.7,
                        "x_ratio": 0.36,
                        "zoom": 1.05,
                        "eq": "contrast=1.12:saturation=1.15:brightness=0.05:gamma=1.24",
                    },
                ],
            },
            {
                "id": "21_billboard_onetake",
                "audio_type": "tts",
                "speak": "即興ラップを始め、ほぼ全曲一発録りで、",
                "tempo": 1.16,
                "disp_text": "即興ラップを始め\\Nほぼ全曲一発録りで",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "animated_billboard",
                        "cover": IMAGES_DIR / "drfl_cover.jpg",
                    }
                ],
            },
            {
                "id": "24_live_finale",
                "audio_type": "tts",
                "speak": "デス・レース・フォー・ラブを、完成させました。",
                "tempo": 1.20,
                "disp_text": "『Death Race for Love』を\\N完成させました。",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "image",
                        "src": drfl_card,
                        "zoom_end": 1.05,
                        "share": 0.50,
                    },
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "live_alt.mp4",
                        "ss": 19.4,
                        "x_ratio": 0.38,
                        "pts_mult": 1.35,
                        "zoom": 1.04,
                        "eq": "contrast=1.08:saturation=1.14:brightness=-0.01",
                    },
                ],
            },
            {
                "id": "26_result_proof",
                "audio_type": "tts",
                "speak": "ほぼ一発録りで、全米チャート1位を獲得。",
                "tempo": 1.18,
                "pad_pre": 0.0,
                "pad_post": 0.0,
                "disp_text": "ほぼ一発録りで\\N{\\c&H0000E6FF&}全米チャート1位{\\c&H00FFFFFF&}を獲得",
                "style": "NarMid",
                "visuals": [
                    {
                        "kind": "video",
                        "src": ASSETS_DIR / "live_robbery.mp4",
                        "ss": 40.0,
                        "x_ratio": 0.49,
                        "crop_top_ratio": 0.78,
                        "pts_mult": 1.65,
                        "zoom": 1.05,
                        "eq": "contrast=1.08:saturation=1.15:brightness=-0.01",
                    }
                ],
            },
        ]

        audio_placements: list[tuple[float, Path, float]] = []
        cur_frame = 0
        tension_start = 13.0
        drop_sec = 18.0

        for idx, b in enumerate(beat_specs):
            bid = b["id"]
            if b["audio_type"] == "tts":
                raw_wav = BUILD_DIR / f"_raw_{bid}.wav"
                wav_p = BUILD_DIR / f"_seg_{bid}.wav"
                dur_s = gen_tts_paced(
                    ff,
                    b["speak"],
                    float(b.get("tempo", 1.15)),
                    raw_wav,
                    wav_p,
                    pad_pre=float(b.get("pad_pre", 0.0)),
                    pad_post=float(b.get("pad_post", 0.0)),
                )
                frames = max(12, round(dur_s * FPS))
                audio_placements.append((cur_frame / FPS, wav_p, 1.0))
            elif b["audio_type"] == "real":
                wav_p = BUILD_DIR / f"_seg_{bid}.wav"
                req_dur = float(b["dur"])
                frames = max(12, round(req_dur * FPS))
                exact_dur = frames / FPS
                extract_real_audio(
                    ff,
                    Path(b["src"]),
                    float(b["ss"]),
                    exact_dur,
                    wav_p,
                    fade_out=float(b.get("fade_out", 0.06)),
                )
                audio_placements.append((cur_frame / FPS, wav_p, float(b.get("real_gain", 1.2))))
            else:
                frames = max(10, round(float(b["dur"]) * FPS))

            start_s = cur_frame / FPS
            end_s = (cur_frame + frames) / FPS
            if bid == "14_beat_to_mic":
                tension_start = start_s
            if bid == "19_rap_no_sub":
                drop_sec = start_s

            b["frames"] = frames
            b["start_sec"] = start_s
            b["end_sec"] = end_s
            cur_frame += frames
            msg = f"[{idx:02d}] {bid:<20} {start_s:5.2f}s -> {end_s:5.2f}s ({end_s - start_s:.2f}s, {frames}f)"
            print(msg, flush=True)
            log.info("%s", msg)

        # 余韻ゼロで動画終了
        total_dur = cur_frame / FPS
        summary = f"TOTAL_DUR={total_dur:.2f}s ({cur_frame} frames) tension={tension_start:.2f}s drop={drop_sec:.2f}s"
        print(summary, flush=True)
        log.info("%s", summary)

        # 3. 控えめ一定BGM ＋ 厳選6種の効果音（アニメ・転換同期）＋ 音声タイムライン合成
        bgm_wav = BUILD_DIR / "bgm_2stage.wav"
        build_two_stage_bgm(ff, ASSETS_DIR / "robbery_inst.m4a", tension_start, drop_sec, total_dur, bgm_wav)

        sfx_map = build_sfx_map(ff)
        sfx_placements: list[tuple[float, Path, float]] = []
        starts_by_id = {b["id"]: float(b["start_sec"]) for b in beat_specs}
        sfx_cue_table: list[tuple[str, float, str, float]] = [
            ("00_hook", 0.0, "boom", 0.75),
            ("03_abnormal", 0.0, "slam", 0.75),
            ("07_months_years", 0.0, "pop", 0.85),
            ("07_months_years", 10.0 / FPS, "whoosh", 0.55),
            ("12_empty_hands", 0.0, "whoosh", 0.75),
            ("14_beat_to_mic", 0.0, "shutter", 0.75),
            ("17_method_disclosure", 0.0, "pop", 0.75),
            ("21_billboard_onetake", 6.0 / FPS, "chime", 0.85),
            ("21_billboard_onetake", 14.0 / FPS, "slam", 0.80),
            ("21_billboard_onetake", 14.0 / FPS, "pop", 0.75),
            ("21_billboard_onetake", 32.0 / FPS, "whoosh", 0.55),
            ("24_live_finale", 0.0, "boom", 0.65),
            ("26_result_proof", 0.0, "chime", 0.80),
        ]
        for bid, offset_s, sfx_name, gain in sfx_cue_table:
            if bid in starts_by_id and sfx_name in sfx_map:
                sfx_placements.append((starts_by_id[bid] + offset_s, sfx_map[sfx_name], gain))

        all_audio = [(0.0, bgm_wav, 1.0), *audio_placements, *sfx_placements]
        final_wav = BUILD_DIR / "final_audio.wav"
        mix_pcm_timeline(all_audio, total_dur, final_wav)

        # 4. 映像連結＆ASS字幕焼込み＆音声mux
        video_only = BUILD_DIR / "video_only.mp4"
        render_timeline_video(ff, beat_specs, video_only)

        subs_ass = BUILD_DIR / "subs.ass"
        write_ass(beat_specs, subs_ass)

        output_dir = resolve_path(cfg["paths"]["output_dir"])
        output_dir.mkdir(parents=True, exist_ok=True)
        clip_title = "Juice WRLDがたった4日で全米1位を獲った異常な方法"
        existing_mp4 = next(iter(sorted(output_dir.glob(f"*_{safe_filename_part(clip_title)}_*.mp4"))), None)
        if existing_mp4 is not None:
            out_mp4 = existing_mp4
        else:
            num = next_stock_number(output_dir, cfg=cfg)
            out_mp4 = output_dir / f"{num:03d}_{safe_filename_part(clip_title)}_{safe_filename_part('Juice WRLD', max_len=16)}.mp4"

        f_opts = ass_fontsdir_opt()
        vf_sub = f"subtitles=subs.ass:{f_opts}"
        subprocess.run(
            [
                ff, "-y", "-v", "error",
                "-i", str(video_only), "-i", str(final_wav),
                "-vf", vf_sub,
                "-af", "alimiter=limit=0.89:attack=3:release=50",
                "-c:v", "libx264", "-preset", "medium", "-crf", "16", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", str(SAMPLE_RATE),
                "-t", f"{total_dur:.3f}",
                "-movflags", "+faststart",
                str(out_mp4),
            ],
            check=True,
            cwd=BUILD_DIR,
        )

        # 5. DB登録・サムネイル・_投稿文.txt・台本YAML・VIDEOS.md 生成
        video_id = "jw_drfl_4days"
        facts_data: dict[str, Any] = {
            "video_id": video_id,
            "episode_title": clip_title,
            "artist": "ジュース・ワールド",
            "artist_en": "Juice WRLD",
            "source_mp4": str(ASSETS_DIR / "fire_booth.mp4"),
            "speaker_x_ratio": 0.38,
            "facts": [
                "Juice WRLDは『Death Race for Love』をわずか約4日間のスタジオセッションで完成させたと語っている。",
                "紙やペンに歌詞を書かず、ビートを聴いて即興フリースタイル（オフ・ザ・ドーム）でほぼ全曲を一発録りし、Billboard 200全米1位を獲得した。",
            ],
            "clips": [],
        }
        timeline_meta: list[dict[str, Any]] = []
        for idx, b in enumerate(beat_specs):
            raw_txt = str(b.get("disp_text") or "").strip()
            plain_txt = re.sub(r"\{[^}]*\}", "", raw_txt).strip()
            timeline_meta.append(
                {
                    "type": "narration" if b["audio_type"] == "tts" else "video_clip",
                    "disp_text": plain_txt or "（ラップ没入カット）",
                    "is_hook": idx == 0,
                }
            )
        script_data: dict[str, Any] = {
            "title": clip_title,
            "description": (
                "わずか4日・紙もペンもなし。\n"
                "ビートが流れた瞬間に頭の中だけで即興ラップを紡ぎ、全米1位『Death Race for Love』を生んだJuice WRLDの衝撃制作秘話。"
            ),
            "bgm_query": "Crying Over You (Base BGM) + Juice WRLD - Robbery Instrumental (一部4.8秒のみ)",
            "hashtags": ["JuiceWRLD", "ジュースワールド", "DeathRaceForLove", "HIPHOP", "洋楽"],
            "thumbnail": {
                "catch_top": "Juice WRLDが",
                "catch_mid": "たった4日で全米1位",
                "catch_main": "紙もペンもゼロ",
                "sec": 18.0,
                "concept": "赤く照らされたブース内でBeatsヘッドホンを着けマイクに向かうJuice WRLDのアップ＋3段強調文字",
            },
            "timeline": timeline_meta,
        }
        (JOB_DIR / "facts.json").write_text(json.dumps(facts_data, ensure_ascii=False, indent=2), encoding="utf-8")
        (JOB_DIR / "script.json").write_text(json.dumps(script_data, ensure_ascii=False, indent=2), encoding="utf-8")

        db_path = resolve_path(cfg["paths"]["db"])
        init_db(db_path)
        with connect(db_path) as con:
            clip_id = register_explainer_clip(
                cfg,
                con,
                video_id=video_id,
                facts_data=facts_data,
                script_data=script_data,
                output_path=out_mp4,
                job_dir=JOB_DIR,
            )
            con.commit()
            uploader.export_video_ledger(cfg, con)

        final_dur = probe_duration(ff, out_mp4)
        print(f"OUT_MP4={out_mp4} (clip_id={clip_id}, dur={final_dur:.2f}s)", flush=True)
        log.info("生成・登録完了: clip_id=%d, out=%s (%.2fs)", clip_id, out_mp4, final_dur)
        return out_mp4
    finally:
        if vv_proc is not None:
            try:
                vv_proc.terminate()
            except Exception:
                pass


if __name__ == "__main__":
    main()
