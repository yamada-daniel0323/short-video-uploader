import json
import subprocess
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont

CAPCUT_DRAFT_ROOT = Path(r"C:\Users\RD\AppData\Local\CapCut\User Data\Projects\com.lveditor.draft")
PF_DIR = CAPCUT_DRAFT_ROOT / "Penny_Final_7Blocks"
TIMELINE_UUID = "17723C42-357E-4144-B9A5-C85BA6D62F1B"

OUT_DIR = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\capcut_kit_final")
AUDIO_DIR = OUT_DIR / "audio_stems"
SFX_6_DIR = AUDIO_DIR / "sfx_6types"
WORK_DIR = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\temp_final_7blocks")
WORK_DIR.mkdir(exist_ok=True)

CAPCUT_FONT_PATH = r"C:/Users/RD/AppData/Local/CapCut/User Data/Cache/effect/7532058832042790161/f4963ab6390c4e0d533662acad96c68f/font.ttf"
EMOJI_FONT_PATH = r"C:/Windows/Fonts/seguiemj.ttf"


def hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    if len(h) == 6:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (0, 0, 0)


def float_rgb_to_int(c: list) -> tuple[int, int, int]:
    return (
        int(round(max(0.0, min(1.0, c[0])) * 255)),
        int(round(max(0.0, min(1.0, c[1])) * 255)),
        int(round(max(0.0, min(1.0, c[2])) * 255)),
    )


def render_text_card(txt_mat: dict, clip_scale: float) -> Image.Image:
    """
    CapCutの text material (content JSON, styles ranges, stroke, background box) から
    透過PNGカード画像を生成する
    """
    content = json.loads(txt_mat["content"])
    text_str = content.get("text", "")
    styles = content.get("styles", [])

    base_size = styles[0].get("size", txt_mat.get("font_size", 10.0)) if styles else txt_mat.get("font_size", 10.0)
    px_size = int(round(base_size * clip_scale * 4.35))
    px_size = max(20, min(84, px_size))

    main_font = ImageFont.truetype(CAPCUT_FONT_PATH, px_size)
    emoji_font = ImageFont.truetype(EMOJI_FONT_PATH, px_size)

    # Map each character index to fill color & stroke width
    n = len(text_str)
    char_fill = [(255, 255, 255)] * n
    stroke_ratio = txt_mat.get("border_width", 0.08)

    for st in styles:
        r_start, r_end = st.get("range", [0, n])
        rgb_f = st.get("fill", {}).get("content", {}).get("solid", {}).get("color", [1.0, 1.0, 1.0])
        c_int = float_rgb_to_int(rgb_f)
        for idx in range(max(0, r_start), min(n, r_end)):
            char_fill[idx] = c_int
        if st.get("strokes"):
            stroke_ratio = st["strokes"][0].get("width", stroke_ratio)

    stroke_px = max(2, int(round(px_size * stroke_ratio * 1.15)))

    # Split lines while keeping character index mapping
    lines = []
    cur_line = []
    for idx, ch in enumerate(text_str):
        if ch == "\n":
            lines.append(cur_line)
            cur_line = []
        else:
            cur_line.append((ch, char_fill[idx]))
    lines.append(cur_line)

    dummy_img = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    dummy_draw = ImageDraw.Draw(dummy_img)

    line_metrics = []
    max_line_w = 0
    total_h = 0
    line_gap = int(round(px_size * 0.24))

    for l_chars in lines:
        lw = 0
        lh = px_size
        char_advances = []
        for ch, col in l_chars:
            f_use = emoji_font if ord(ch) > 0x1F000 else main_font
            bbox = dummy_draw.textbbox((0, 0), ch, font=f_use, stroke_width=stroke_px)
            cw = bbox[2] - bbox[0] - stroke_px
            adv = max(int(dummy_draw.textlength(ch, font=f_use)), cw)
            char_advances.append((ch, col, f_use, adv))
            lw += adv
        max_line_w = max(max_line_w, lw)
        line_metrics.append((lw, lh, char_advances))
        total_h += lh

    if len(lines) > 1:
        total_h += line_gap * (len(lines) - 1)

    pad_x = int(round(px_size * 0.48)) + stroke_px
    pad_y = int(round(px_size * 0.34)) + stroke_px
    card_w = max_line_w + pad_x * 2
    card_h = total_h + pad_y * 2

    card = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(card)

    bg_style = txt_mat.get("background_style", 0)
    bg_alpha = txt_mat.get("background_alpha", 0.0)
    is_tsukkomi = (txt_mat.get("custom_style_type") == "tsukkomi") or (txt_mat.get("background_color", "").lower() in ("#ffe600", "#ffd000", "#ff2a2a", "#1a0033"))
    if bg_style > 0 and bg_alpha > 0.01:
        bg_rgb = hex_to_rgb(txt_mat.get("background_color", "#000000"))
        bg_a = int(round(max(0.0, min(1.0, bg_alpha)) * 255))
        radius = int(round(min(card_w, card_h) * max(0.22, txt_mat.get("background_round_radius", 0.18))))
        if is_tsukkomi:
            # ツッコミ専用デザイン: 黄色座布団 + 赤と黒の二重コミック枠線
            draw.rounded_rectangle(
                [(1, 1), (card_w - 2, card_h - 2)],
                radius=radius,
                fill=(bg_rgb[0], bg_rgb[1], bg_rgb[2], bg_a),
                outline=(220, 20, 20, 255),
                width=6
            )
            draw.rounded_rectangle(
                [(6, 6), (card_w - 7, card_h - 7)],
                radius=max(4, radius - 4),
                outline=(0, 0, 0, 255),
                width=2
            )
        else:
            draw.rounded_rectangle(
                [(2, 2), (card_w - 3, card_h - 3)],
                radius=radius,
                fill=(bg_rgb[0], bg_rgb[1], bg_rgb[2], bg_a)
            )

    cur_y = pad_y
    for lw, lh, char_advances in line_metrics:
        cur_x = (card_w - lw) // 2
        for ch, col, f_use, adv in char_advances:
            draw.text(
                (cur_x, cur_y),
                ch,
                font=f_use,
                fill=(col[0], col[1], col[2], 255),
                stroke_width=stroke_px,
                stroke_fill=(0, 0, 0, 255)
            )
            cur_x += adv
        cur_y += lh + line_gap

    return card


def build_base_timeline_video(dc: dict, out_raw_vid: Path):
    """Track 0 の7つの映像セグメントを結合して 27.50s のベース映像を作成する"""
    vid_map = {v["id"]: v for v in dc["materials"]["videos"]}
    seg_files = []
    for idx, s in enumerate(dc["tracks"][0]["segments"]):
        v = vid_map[s["material_id"]]
        src_path = Path(v["path"])
        s_start = s["source_timerange"]["start"] / 1e6
        s_dur = s["source_timerange"]["duration"] / 1e6
        seg_out = WORK_DIR / f"export_vseg_{idx:02d}.mp4"
        subprocess.run([
            "ffmpeg", "-y",
            "-ss", f"{s_start:.4f}", "-t", f"{s_dur:.4f}",
            "-i", str(src_path),
            "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
            "-r", "30", "-pix_fmt", "yuv420p",
            str(seg_out)
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        seg_files.append(f"file '{seg_out.resolve()}'")

    list_txt = WORK_DIR / "export_vconcat.txt"
    list_txt.write_text("\n".join(seg_files), encoding="utf-8")
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_txt),
        "-c", "copy", str(out_raw_vid)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def mix_audio_tracks(dc: dict, total_dur: float, use_6types_se: bool, out_wav: Path):
    """
    Track 8 (ナレーション), Track 9 (元動画音声), Track 10 (効果音) をミックスして 27.50s のWAVを生成する
    """
    aud_map = {a["id"]: a for a in dc["materials"]["audios"]}
    fade_map = {f["id"]: f for f in dc["materials"].get("audio_fades", [])}

    inputs = ["-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={total_dur:.4f}"]
    filter_parts = []
    mix_labels = ["[0:a]"]
    input_idx = 1

    # Tracks 8 & 9 (and Track 10 if use_6types_se is False)
    track_indices = [8, 9] if use_6types_se else [8, 9, 10]
    for tidx in track_indices:
        if tidx >= len(dc["tracks"]):
            continue
        for s in dc["tracks"][tidx]["segments"]:
            a = aud_map[s["material_id"]]
            apath = Path(a["path"])
            if not apath.exists():
                continue
            t_start = s["target_timerange"]["start"] / 1e6
            t_dur = s["target_timerange"]["duration"] / 1e6
            s_start = s["source_timerange"]["start"] / 1e6
            vol = s.get("volume", 1.0)
            if vol <= 0.002:
                continue

            fade_out_s = 0.0
            for r in s.get("extra_material_refs", []):
                if r in fade_map:
                    fade_out_s = fade_map[r].get("fade_out_duration", 0) / 1e6

            inputs.extend(["-ss", f"{s_start:.4f}", "-t", f"{t_dur:.4f}", "-i", str(apath)])
            delay_ms = int(round(t_start * 1000))
            af_chain = f"[{input_idx}:a]aresample=44100,aformat=channel_layouts=stereo,volume={vol:.4f}"
            if fade_out_s > 0.01 and t_dur > fade_out_s:
                af_chain += f",afade=t=out:st={t_dur - fade_out_s:.4f}:d={fade_out_s:.4f}"
            af_chain += f",adelay={delay_ms}|{delay_ms}[a{input_idx}]"
            filter_parts.append(af_chain)
            mix_labels.append(f"[a{input_idx}]")
            input_idx += 1

    if use_6types_se:
        # 6種類の効果音 (シュッ / ドンッ！ / ブブー / ポヨン / ズーン・ガーン / ポッ) を追加
        se_events = [
            (0.00,  SFX_6_DIR / "01_whoosh_transition.wav",   0.85),
            (1.50,  SFX_6_DIR / "06_bubble_ui_pop.wav",       0.80),
            (3.00,  SFX_6_DIR / "01_whoosh_transition.wav",   0.70),
            (5.00,  SFX_6_DIR / "06_bubble_ui_pop.wav",       0.75),
            (7.00,  SFX_6_DIR / "01_whoosh_transition.wav",   0.80),
            (8.20,  SFX_6_DIR / "05_dramatic_shock_gahn.wav", 0.85),
            (9.50,  SFX_6_DIR / "04_cartoon_boing_comic.wav", 0.75),
            (12.77, SFX_6_DIR / "03_error_wrong_buzzer.wav",  0.65),
            (14.20, SFX_6_DIR / "02_impact_boom_drop.wav",    1.00),
            (15.70, SFX_6_DIR / "06_bubble_ui_pop.wav",       0.75),
            (17.90, SFX_6_DIR / "06_bubble_ui_pop.wav",       0.75),
            (20.50, SFX_6_DIR / "02_impact_boom_drop.wav",    1.00),
            (23.30, SFX_6_DIR / "01_whoosh_transition.wav",   0.80),
            (25.20, SFX_6_DIR / "06_bubble_ui_pop.wav",       0.80),
            (27.17, SFX_6_DIR / "06_bubble_ui_pop.wav",       0.80),
        ]
        for t_start, sfx_path, vol in se_events:
            if not sfx_path.exists():
                continue
            inputs.extend(["-i", str(sfx_path)])
            delay_ms = int(round(t_start * 1000))
            af_chain = f"[{input_idx}:a]aresample=44100,aformat=channel_layouts=stereo,volume={vol:.4f},adelay={delay_ms}|{delay_ms}[a{input_idx}]"
            filter_parts.append(af_chain)
            mix_labels.append(f"[a{input_idx}]")
            input_idx += 1

    amix_str = "".join(mix_labels) + f"amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0.005:normalize=0[aout]"
    filter_parts.append(amix_str)
    filter_complex = ";".join(filter_parts)

    subprocess.run([
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "[aout]",
        "-t", f"{total_dur:.4f}",
        "-ar", "44100", "-ac", "2",
        str(out_wav)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def render_composited_video(dc: dict, raw_vid_mp4: Path, audio_wav: Path, out_mp4: Path):
    """
    1. Track 1 & 2 の 11箇所の矩形ぼかしマスク (長方形マスク)
    2. Track 3, 4, 5, 6, 7 の全テロップ (企業フォント・部分色変え・黒/白背景帯・0.1sポップアップ / 0.15sバウンスイン)
    をフレーム単位で忠実に合成してMP4に出力する
    """
    total_dur = dc["duration"] / 1e6
    fps = 30
    total_frames = int(round(total_dur * fps))

    eff_map = {e["id"]: e for e in dc["materials"].get("video_effects", [])}
    txt_map = {t["id"]: t for t in dc["materials"]["texts"]}

    # Pre-parse blur mask effects from Tracks 1 & 2
    blur_events = []
    for tidx in [1, 2]:
        for s in dc["tracks"][tidx]["segments"]:
            st = s["target_timerange"]["start"] / 1e6
            en = st + (s["target_timerange"]["duration"] / 1e6)
            e = eff_map.get(s["material_id"], {})
            if e.get("effect_mask"):
                cfg = e["effect_mask"][0]["config"]
                cx = 540.0 + cfg["centerX"] * 540.0
                cy = 960.0 - cfg["centerY"] * 960.0
                w = cfg["width"] * 1080.0
                h = cfg["height"] * 1920.0
                x1 = max(0, int(round(cx - w / 2)))
                y1 = max(0, int(round(cy - h / 2)))
                x2 = min(1080, int(round(cx + w / 2)))
                y2 = min(1920, int(round(cy + h / 2)))
                if x2 > x1 and y2 > y1:
                    blur_events.append((st, en, x1, y1, x2, y2))

    # Pre-render text cards for Tracks 3, 4, 5, 6, 7
    text_events = []
    for tidx in [3, 4, 5, 6, 7]:
        for s in dc["tracks"][tidx]["segments"]:
            st = s["target_timerange"]["start"] / 1e6
            en = st + (s["target_timerange"]["duration"] / 1e6)
            t_mat = txt_map[s["material_id"]]
            scale_val = s["clip"]["scale"]["x"]
            tx = s["clip"]["transform"]["x"]
            ty = s["clip"]["transform"]["y"]
            card_img = render_text_card(t_mat, scale_val)
            px_cx = int(round(540.0 + tx * 540.0))
            px_cy = int(round(960.0 - ty * 960.0))
            # Track 3 = normal_popup (0.1s), Track 4 = emphasis_bounce (0.15s), Track 5/6/7 = static
            anim_mode = "popup" if tidx == 3 else ("bounce" if tidx == 4 else "static")
            text_events.append((st, en, px_cx, px_cy, card_img, anim_mode))

    # Decode raw_vid_mp4 frames via FFmpeg pipe and encode composited frames to out_mp4
    dec_proc = subprocess.Popen([
        "ffmpeg", "-v", "error", "-i", str(raw_vid_mp4),
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"
    ], stdout=subprocess.PIPE)

    enc_proc = subprocess.Popen([
        "ffmpeg", "-y", "-v", "error",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-s", "1080x1920", "-pix_fmt", "rgb24", "-r", "30", "-i", "-",
        "-i", str(audio_wav),
        "-c:v", "libx264", "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p",
        "-preset", "fast", "-crf", "22", "-maxrate", "2500k", "-bufsize", "5000k",
        "-r", "30", "-g", "30",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart",
        "-t", f"{total_dur:.4f}",
        str(out_mp4)
    ], stdin=subprocess.PIPE)

    frame_bytes = 1080 * 1920 * 3
    for f_idx in range(total_frames):
        raw = dec_proc.stdout.read(frame_bytes)
        if not raw or len(raw) < frame_bytes:
            break
        t_sec = f_idx / 30.0
        img = Image.frombytes("RGB", (1080, 1920), raw)

        # 1. Apply active rectangular blur masks
        for st, en, x1, y1, x2, y2 in blur_events:
            if st <= t_sec < en:
                crop = img.crop((x1, y1, x2, y2)).filter(ImageFilter.GaussianBlur(radius=16))
                img.paste(crop, (x1, y1))

        # 2. Apply active text cards
        rgba_img = None
        for st, en, cx, cy, card_img, anim_mode in text_events:
            if st <= t_sec < en:
                if rgba_img is None:
                    rgba_img = img.convert("RGBA")
                elapsed = t_sec - st
                cur_card = card_img
                if anim_mode == "popup" and elapsed < 0.10:
                    # 0.1秒ポップアップ (75% -> 100%)
                    p = elapsed / 0.10
                    sc = 0.75 + 0.25 * p
                    nw = max(1, int(round(card_img.width * sc)))
                    nh = max(1, int(round(card_img.height * sc)))
                    cur_card = card_img.resize((nw, nh), Image.Resampling.BILINEAR)
                elif anim_mode == "bounce" and elapsed < 0.16:
                    # 0.16秒バウンスイン (60% -> 116% -> 100%)
                    if elapsed < 0.09:
                        sc = 0.60 + (1.16 - 0.60) * (elapsed / 0.09)
                    else:
                        sc = 1.16 - (1.16 - 1.00) * ((elapsed - 0.09) / 0.07)
                    nw = max(1, int(round(card_img.width * sc)))
                    nh = max(1, int(round(card_img.height * sc)))
                    cur_card = card_img.resize((nw, nh), Image.Resampling.BILINEAR)

                px = cx - cur_card.width // 2
                py = cy - cur_card.height // 2
                # Keep inside horizontal screen bounds
                px = max(16, min(1080 - cur_card.width - 16, px))
                py = max(16, min(1920 - cur_card.height - 16, py))
                rgba_img.alpha_composite(cur_card, (px, py))

        if rgba_img is not None:
            img = rgba_img.convert("RGB")

        enc_proc.stdin.write(img.tobytes())

    enc_proc.stdin.close()
    dec_proc.stdout.close()
    dec_proc.wait()
    enc_proc.wait()


def main():
    tl_p = PF_DIR / "Timelines" / TIMELINE_UUID / "draft_content.json"
    dc = json.loads(tl_p.read_text(encoding="utf-8"))
    total_dur = dc["duration"] / 1e6

    raw_vid_mp4 = WORK_DIR / "export_raw_base_27_5s.mp4"
    print("1. 編集済み映像トラック(27.50s)の切り出し・結合中...")
    build_base_timeline_video(dc, raw_vid_mp4)

    # Version 1: 現在のCapCutファイル内の効果音(Track 10)をそのまま使ったMP4
    wav_v1 = WORK_DIR / "export_audio_capcut_se.wav"
    mp4_v1 = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\penny_final_completed_capcut.mp4")
    print("2. CapCut内効果音版の音声ミックス＆映像レンダリング中...")
    mix_audio_tracks(dc, total_dur, use_6types_se=False, out_wav=wav_v1)
    render_composited_video(dc, raw_vid_mp4, wav_v1, mp4_v1)
    print(f"完了(1): {mp4_v1.name} ({mp4_v1.stat().st_size / (1024*1024):.2f} MB)")

    # Version 2: ご指定の6種類の効果音(シュッ/ドンッ/ブブー/ポヨン/ガーン/ポッ)を使ったMP4
    wav_v2 = WORK_DIR / "export_audio_6types_se.wav"
    mp4_v2 = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\penny_final_completed_6types_se.mp4")
    print("3. 6種効果音版の音声ミックス＆映像レンダリング中...")
    mix_audio_tracks(dc, total_dur, use_6types_se=True, out_wav=wav_v2)
    render_composited_video(dc, raw_vid_mp4, wav_v2, mp4_v2)
    print(f"完了(2): {mp4_v2.name} ({mp4_v2.stat().st_size / (1024*1024):.2f} MB)")


if __name__ == "__main__":
    main()
