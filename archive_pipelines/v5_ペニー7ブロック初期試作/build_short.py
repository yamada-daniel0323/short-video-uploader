import json
import shutil
import subprocess
import asyncio
import edge_tts
from pathlib import Path

BASE_WORK_DIR = Path("temp_capcut_kit")
BASE_WORK_DIR.mkdir(exist_ok=True)
OUT_ROOT = Path("capcut_kit")
OUT_ROOT.mkdir(exist_ok=True)

# CapCut・スマホ・Windows標準プレイヤーで最も軽くサクサク再生できるエンコード設定 (30fps / 1秒GOP / faststart / 約4~5MB)
VIDEO_ENCODE_ARGS = [
    "-c:v", "libx264", "-profile:v", "high", "-pix_fmt", "yuv420p",
    "-preset", "fast", "-crf", "23", "-maxrate", "3500k", "-bufsize", "7000k",
    "-r", "30", "-g", "30", "-sc_threshold", "0",
    "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
    "-movflags", "+faststart"
]


def download_source(url: str, out_path: Path):
    if out_path.exists():
        return
    for cand in [Path("temp_build/source.mp4"), Path("temp_capcut_base/source.mp4")]:
        if cand.exists():
            shutil.copy2(cand, out_path)
            return
    subprocess.run([
        "yt-dlp",
        "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]",
        "-o", str(out_path),
        url
    ], check=True)


def ensure_impact_se(se_path: Path):
    if se_path.exists():
        return
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "sine=frequency=105:duration=0.38",
        "-f", "lavfi", "-i", "anoisesrc=color=pink:duration=0.26",
        "-filter_complex",
        "[0:a]afade=t=out:st=0.04:d=0.34,volume=0.85[s];"
        "[1:a]lowpass=f=420,afade=t=out:st=0.02:d=0.24,volume=0.55[n];"
        "[s][n]amix=inputs=2:duration=first,volume=0.8[out]",
        "-map", "[out]", "-ar", "44100", "-ac", "2", str(se_path)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def get_duration(file_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(file_path)
    ]
    return float(subprocess.check_output(cmd).decode().strip())


def get_video_dimensions(file_path: Path) -> tuple[int, int]:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0", str(file_path)
    ]
    w, h = subprocess.check_output(cmd).decode().strip().split(",")
    return int(w), int(h)


async def generate_tts(text: str, voice: str, speed: str, target_max_dur: float, fit_to_seg: bool, raw_mp3: Path, clean_wav: Path):
    communicate = edge_tts.Communicate(text, voice=voice, rate=speed)
    await communicate.save(str(raw_mp3))
    tmp_wav = raw_mp3.with_suffix(".tmp.wav")
    cmd = [
        "ffmpeg", "-y", "-i", str(raw_mp3),
        "-af", "silenceremove=start_periods=1:start_duration=0.03:start_threshold=-45dB:stop_periods=-1:stop_duration=0.08:stop_threshold=-45dB,afade=t=in:st=0:d=0.02,areverse,afade=t=in:st=0:d=0.02,areverse,loudnorm=I=-14:TP=-1.5:LRA=11",
        "-ar", "44100", "-ac", "2", str(tmp_wav)
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    dur = get_duration(tmp_wav)
    max_allowed = target_max_dur - 0.10
    if fit_to_seg and dur > max_allowed and max_allowed > 0.5:
        ratio = min(1.35, max(1.01, dur / max_allowed))
        subprocess.run([
            "ffmpeg", "-y", "-i", str(tmp_wav),
            "-af", f"atempo={ratio:.4f},afade=t=out:st={max_allowed-0.03:.3f}:d=0.03",
            "-ar", "44100", "-ac", "2", str(clean_wav)
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        shutil.copy2(tmp_wav, clean_wav)


def fmt_srt_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    ms = int(round((sec - int(sec)) * 1000))
    if ms >= 1000:
        s += 1
        ms -= 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(entries: list, srt_path: Path):
    blocks = []
    for idx, item in enumerate(entries, start=1):
        blocks.append(
            f"{idx}\n{fmt_srt_time(item['start'])} --> {fmt_srt_time(item['end'])}\n{item['text']}\n"
        )
    srt_path.write_text("\n".join(blocks), encoding="utf-8-sig")


def create_ass_subtitle(config: dict, narration_events: list, sub_events: list, final_total_dur: float, ass_path: Path):
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TopTitle1,Yu Gothic UI,62,&H00FFFFFF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,6,2,8,40,40,165,1
Style: TopTitle2,Yu Gothic UI,72,&H0000FFFF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,7,3,8,40,40,245,1
Style: NarTelop,Yu Gothic UI,58,&H00FFFFFF,&H000000FF,&HB4000000,&HB4000000,-1,0,0,0,100,100,0,0,3,16,0,8,50,50,455,1
Style: TransSub,Yu Gothic UI,54,&H00FFFFFF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,6,3,2,50,50,470,1
Style: Credit,Yu Gothic UI,28,&H99FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,1,40,40,440,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    def fmt_ass(sec: float) -> str:
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = sec % 60
        return f"{h}:{m:02d}:{s:05.2f}"

    events = [
        f"Dialogue: 2,0:00:00.00,{fmt_ass(final_total_dur)},TopTitle1,,0,0,0,,{config['top_title_line1']}",
        f"Dialogue: 2,0:00:00.00,{fmt_ass(final_total_dur)},TopTitle2,,0,0,0,,{config['top_title_line2']}",
        f"Dialogue: 1,0:00:00.00,{fmt_ass(final_total_dur)},Credit,,0,0,0,,{config['credit_text']}"
    ]
    for item in narration_events:
        events.append(
            f"Dialogue: 3,{fmt_ass(item['start'])},{fmt_ass(item['end'])},NarTelop,,0,0,0,,{item['ass_text']}"
        )
    for item in sub_events:
        events.append(
            f"Dialogue: 3,{fmt_ass(item['start'])},{fmt_ass(item['end'])},TransSub,,0,0,0,,{item['ass_text']}"
        )

    ass_path.write_text(header + "\n".join(events), encoding="utf-8")


async def build_pattern(pattern_key: str, pattern_cfg: dict, global_cfg: dict, src_mp4: Path, se_wav: Path, is_vertical_src: bool):
    p_work = BASE_WORK_DIR / pattern_key
    p_work.mkdir(exist_ok=True)

    p_out = OUT_ROOT / pattern_key
    clips_clean_dir = p_out / "clips_clean"
    clips_fx_dir = p_out / "clips_with_zoom"
    audio_dir = p_out / "audio_stems"
    subs_dir = p_out / "subtitles_capcut"
    for d in [p_out, clips_clean_dir, clips_fx_dir, audio_dir, subs_dir]:
        d.mkdir(parents=True, exist_ok=True)

    concat_clean_v, concat_fx_v = [], []
    concat_mix_a, concat_nar_a, concat_orig_a, concat_se_a = [], [], [], []
    srt_all, srt_narration, srt_translation = [], [], []
    ass_narration, ass_translation = [], []

    cursor = 0.0

    # 元動画が既に9:16縦動画(1080x1920)なら不要なboxblurを省いてフル画面＆超軽量化
    if is_vertical_src:
        base_layout_filter = "[0:v]scale=1080:1920,fps=30"
    else:
        base_layout_filter = (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=25:5[bg];"
            "[0:v]scale=1080:-2[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,fps=30"
        )

    for seg in pattern_cfg["segments"]:
        sname = seg["name"]
        clip_dur = round(seg["src_end"] - seg["src_start"], 3)
        frames = int(round(clip_dur * 30))

        seg_nar_wav = audio_dir / f"{sname}_narration.wav"
        seg_orig_wav = p_work / f"{sname}_orig.wav"
        seg_se_wav = p_work / f"{sname}_se.wav"
        seg_mix_wav = p_work / f"{sname}_mix.wav"

        # 1. 元動画音声 (100%)
        subprocess.run([
            "ffmpeg", "-y", "-ss", str(seg["src_start"]), "-t", str(clip_dur),
            "-i", str(src_mp4), "-vn",
            "-af", f"afade=t=in:st=0:d=0.015,apad=whole_dur={clip_dur}",
            "-t", str(clip_dur), "-ar", "44100", "-ac", "2", str(seg_orig_wav)
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 2. ナレーション音声
        if seg["role"] == "narration" and seg.get("narration"):
            raw_mp3 = p_work / f"{sname}_raw.mp3"
            clean_tts = p_work / f"{sname}_tts_clean.wav"
            await generate_tts(
                seg["narration"],
                global_cfg["tts_voice"],
                pattern_cfg["tts_speed"],
                clip_dur,
                pattern_cfg["fit_tts_to_segment"],
                raw_mp3,
                clean_tts
            )
            subprocess.run([
                "ffmpeg", "-y", "-i", str(clean_tts),
                "-af", f"apad=whole_dur={clip_dur}", "-t", str(clip_dur),
                "-ar", "44100", "-ac", "2", str(seg_nar_wav)
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.run([
                "ffmpeg", "-y", "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={clip_dur}",
                "-t", str(clip_dur), "-ar", "44100", "-ac", "2", str(seg_nar_wav)
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 3. SE音声
        if seg.get("play_se"):
            subprocess.run([
                "ffmpeg", "-y", "-i", str(se_wav),
                "-af", f"apad=whole_dur={clip_dur}", "-t", str(clip_dur),
                "-ar", "44100", "-ac", "2", str(seg_se_wav)
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.run([
                "ffmpeg", "-y", "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={clip_dur}",
                "-t", str(clip_dur), "-ar", "44100", "-ac", "2", str(seg_se_wav)
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 4. 自動ダッキング済みミックス音声
        orig_vol = "0.12" if seg["role"] == "narration" else "1.0"
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(seg_orig_wav), "-i", str(seg_nar_wav), "-i", str(seg_se_wav),
            "-filter_complex",
            f"[0:a]volume={orig_vol}[oa];[1:a]volume=1.0[na];[2:a]volume=1.0[sa];"
            f"[oa][na][sa]amix=inputs=3:duration=first:dropout_transition=0.02:normalize=0[aout]",
            "-map", "[aout]", "-t", str(clip_dur), "-ar", "44100", "-ac", "2", str(seg_mix_wav)
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 5. 軽量30fps映像クリップ出力
        clean_mp4 = clips_clean_dir / f"{sname}.mp4"
        fx_mp4 = clips_fx_dir / f"{sname}.mp4"

        vf_clean = f"{base_layout_filter}[vout]"
        subprocess.run([
            "ffmpeg", "-y",
            "-ss", str(seg["src_start"]), "-t", str(clip_dur), "-i", str(src_mp4),
            "-i", str(seg_mix_wav),
            "-filter_complex", vf_clean,
            "-map", "[vout]", "-map", "1:a",
            *VIDEO_ENCODE_ARGS,
            "-t", str(clip_dur), str(clean_mp4)
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        ztype = seg.get("zoom_type", "none")
        if ztype == "in":
            zoom_expr = f",zoompan=z='1+0.12*(on/{frames})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x1920:fps=30"
        elif ztype == "snap_zoom":
            zoom_expr = ",scale=1274:2266,crop=1080:1920"
        elif ztype == "cut_zoom_climax":
            burst_frame = int(round(6.6 * 30))
            zoom_expr = f",zoompan=z='if(lt(on,{burst_frame}),1.0,1.12)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x1920:fps=30"
        else:
            zoom_expr = ""

        if zoom_expr:
            vf_fx = f"{base_layout_filter}{zoom_expr}[vout]"
            subprocess.run([
                "ffmpeg", "-y",
                "-ss", str(seg["src_start"]), "-t", str(clip_dur), "-i", str(src_mp4),
                "-i", str(seg_mix_wav),
                "-filter_complex", vf_fx,
                "-map", "[vout]", "-map", "1:a",
                *VIDEO_ENCODE_ARGS,
                "-t", str(clip_dur), str(fx_mp4)
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            shutil.copy2(clean_mp4, fx_mp4)

        actual_dur = clip_dur

        if seg.get("center_telop"):
            entry = {
                "start": cursor,
                "end": cursor + actual_dur,
                "text": seg["center_telop"],
                "ass_text": seg["ass_telop"]
            }
            srt_all.append(entry)
            srt_narration.append(entry)
            ass_narration.append(entry)

        for sub in seg.get("subtitles", []):
            s_start = cursor + sub["rel_start"]
            s_end = min(cursor + actual_dur, cursor + sub["rel_end"])
            entry = {
                "start": s_start,
                "end": s_end,
                "text": sub["text"],
                "ass_text": sub["ass_text"]
            }
            srt_all.append(entry)
            srt_translation.append(entry)
            ass_translation.append(entry)

        concat_clean_v.append(f"file '{clean_mp4.resolve()}'")
        concat_fx_v.append(f"file '{fx_mp4.resolve()}'")
        concat_mix_a.append(f"file '{seg_mix_wav.resolve()}'")
        concat_nar_a.append(f"file '{seg_nar_wav.resolve()}'")
        concat_orig_a.append(f"file '{seg_orig_wav.resolve()}'")
        concat_se_a.append(f"file '{seg_se_wav.resolve()}'")

        cursor += actual_dur

    # 6. 結合動画は concat 後に1回クリーンにエンコードしてタイムスタンプ不連続をゼロにする
    merged_clean_mp4 = p_out / "capcut_base_clean.mp4"
    merged_fx_mp4 = p_out / "capcut_base_with_zoom.mp4"
    preview_sub_mp4 = p_out / "preview_completed_with_subs.mp4"

    for items, out_path in [
        (concat_mix_a, audio_dir / "track_full_mixed_ducked.wav"),
        (concat_nar_a, audio_dir / "track_full_narration_only.wav"),
        (concat_orig_a, audio_dir / "track_full_original_100pct.wav"),
        (concat_se_a, audio_dir / "track_full_se_only.wav"),
    ]:
        list_txt = p_work / f"list_{out_path.stem}.txt"
        list_txt.write_text("\n".join(items), encoding="utf-8")
        subprocess.run([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_txt),
            "-c", "copy", str(out_path)
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    for items, out_path in [
        (concat_clean_v, merged_clean_mp4),
        (concat_fx_v, merged_fx_mp4),
    ]:
        list_txt = p_work / f"list_{out_path.stem}.txt"
        list_txt.write_text("\n".join(items), encoding="utf-8")
        subprocess.run([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_txt),
            *VIDEO_ENCODE_ARGS, str(out_path)
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    write_srt(srt_all, subs_dir / "capcut_all_subtitles.srt")
    write_srt(srt_narration, subs_dir / "capcut_narration_telops.srt")
    write_srt(srt_translation, subs_dir / "capcut_english_translations.srt")

    total_dur = get_duration(merged_fx_mp4)
    ass_path = p_work / "preview.ass"
    create_ass_subtitle(global_cfg, ass_narration, ass_translation, total_dur, ass_path)

    subprocess.run([
        "ffmpeg", "-y", "-i", str(merged_fx_mp4),
        "-vf", f"ass={ass_path.as_posix()}",
        *VIDEO_ENCODE_ARGS, str(preview_sub_mp4)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    size_mb = preview_sub_mp4.stat().st_size / (1024 * 1024)
    print(f"=== {pattern_key} 完了 (総尺: {total_dur:.2f}秒 / サイズ: {size_mb:.2f}MB) ===")


async def main():
    config = json.loads(Path("script_config.json").read_text(encoding="utf-8"))
    src_mp4 = BASE_WORK_DIR / "source.mp4"
    se_wav = OUT_ROOT / "se_impact_single.wav"
    download_source(config["source_url"], src_mp4)
    ensure_impact_se(se_wav)

    w, h = get_video_dimensions(src_mp4)
    is_vertical_src = (h > w)
    print(f"元動画解像度: {w}x{h} (縦動画フル画面モード: {is_vertical_src})")

    for p_key, p_cfg in config["patterns"].items():
        await build_pattern(p_key, p_cfg, config, src_mp4, se_wav, is_vertical_src)

    # ルート直下の旧ファイルも軽量版で更新しておく（既存1126プロジェクト等から参照されているため）
    p_b = OUT_ROOT / "pattern_B_natural_dialog"
    shutil.copy2(p_b / "capcut_base_with_zoom.mp4", Path("capcut_base_penny_freestyle.mp4"))
    shutil.copy2(p_b / "audio_stems/track_full_narration_only.wav", Path("track_narration.wav"))
    shutil.copy2(p_b / "audio_stems/track_full_original_100pct.wav", Path("track_original.wav"))
    shutil.copy2(p_b / "preview_completed_with_subs.mp4", Path("output_penny_freestyle_v3.mp4"))


if __name__ == "__main__":
    asyncio.run(main())
