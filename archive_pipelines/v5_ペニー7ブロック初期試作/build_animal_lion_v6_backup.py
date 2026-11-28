import asyncio
import copy
import json
import shutil
import subprocess
import time
import uuid
import edge_tts
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

WORK_DIR = Path("animal_lion_reunion")
WORK_DIR.mkdir(exist_ok=True)

CAPCUT_DRAFT_ROOT = Path(r"C:\Users\RD\AppData\Local\CapCut\User Data\Projects\com.lveditor.draft")
BACKUP_1126 = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\assets\1126_original_backup")
TIMELINE_UUID = "17723C42-357E-4144-B9A5-C85BA6D62F1B"

SFX_CLEAN_DIR = Path("assets/sfx")
CAPCUT_FONT_PATH = r"C:/Users/RD/AppData/Local/CapCut/User Data/Cache/effect/7532058832042790161/f4963ab6390c4e0d533662acad96c68f/font.ttf"
EMOJI_FONT_PATH = r"C:/Windows/Fonts/seguiemj.ttf"

VIDEO_ENCODE_ARGS = [
    "-c:v", "libx264", "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
    "-preset", "fast", "-crf", "20", "-maxrate", "3500k", "-bufsize", "7000k",
    "-r", "30", "-g", "30", "-sc_threshold", "0",
    "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
    "-movflags", "+faststart"
]

COLOR_MAP = {
    "white": ([1.0, 1.0, 1.0], "#ffffff"),
    "yellow": ([1.0, 0.902, 0.0], "#ffe600"),
    "red": ([1.0, 0.0, 0.0], "#ff0000"),
    "red_bright": ([1.0, 0.165, 0.165], "#ff2a2a"),
}


def new_uuid_upper() -> str:
    u = str(uuid.uuid4()).upper()
    parts = u.split("-")
    parts[2] = parts[2].lower()
    return "-".join(parts)


def get_duration(file_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(file_path)
    ]
    return float(subprocess.check_output(cmd).decode().strip())


def get_duration_us(file_path: Path) -> int:
    return int(round(get_duration(file_path) * 1_000_000))


async def generate_narration_clip(
    text: str,
    voice: str,
    seg_dur: float,
    raw_mp3: Path,
    out_wav: Path
):
    # 完全等倍(+0%)の自然速度で生成し、文中の促音(小さい「っ」)や読点の間を一切削らない
    communicate = edge_tts.Communicate(text, voice=voice, rate="+0%")
    await communicate.save(str(raw_mp3))

    subprocess.run([
        "ffmpeg", "-y", "-i", str(raw_mp3),
        "-af", (
            "silenceremove=start_periods=1:start_duration=0.02:start_threshold=-45dB,"
            "afade=t=in:st=0:d=0.015,"
            f"loudnorm=I=-15:TP=-2.0:LRA=11,apad=whole_dur={seg_dur}"
        ),
        "-t", str(seg_dur), "-ar", "44100", "-ac", "2", str(out_wav)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def prepare_clean_sfx(sfx_out_dir: Path):
    """
    電子音ノイズの原因だった数式合成(ブブー/ガーン/ホワイトノイズ)を廃止し、
    クリアな実録音系3種（① ソフトWhoosh / ② 重低音Boom / ③ クリアPop）のみを適切な音量・フェード付きで用意する
    """
    sfx_out_dir.mkdir(parents=True, exist_ok=True)
    f_whoosh = sfx_out_dir / "clean_01_whoosh.wav"
    f_boom = sfx_out_dir / "clean_02_boom.wav"
    f_pop = sfx_out_dir / "clean_03_pop.wav"

    subprocess.run([
        "ffmpeg", "-y", "-i", str(SFX_CLEAN_DIR / "_sfx_whoosh.wav"),
        "-af", "lowpass=f=4500,afade=t=in:st=0:d=0.015,afade=t=out:st=0.12:d=0.06,volume=0.45,apad=whole_dur=0.40",
        "-t", "0.40", "-ar", "44100", "-ac", "2", str(f_whoosh)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    subprocess.run([
        "ffmpeg", "-y", "-i", str(SFX_CLEAN_DIR / "_sfx_boom.wav"),
        "-af", "lowpass=f=1200,afade=t=in:st=0:d=0.01,afade=t=out:st=0.20:d=0.10,volume=0.55,apad=whole_dur=0.45",
        "-t", "0.45", "-ar", "44100", "-ac", "2", str(f_boom)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    subprocess.run([
        "ffmpeg", "-y", "-i", str(SFX_CLEAN_DIR / "_sfx_pop.wav"),
        "-af", "afade=t=in:st=0:d=0.005,afade=t=out:st=0.05:d=0.03,volume=0.45,apad=whole_dur=0.35",
        "-t", "0.35", "-ar", "44100", "-ac", "2", str(f_pop)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return f_whoosh, f_boom, f_pop


def build_vertical_segment(src_mp4: Path, src_clips: list, seg_audio_wav: Path, out_mp4: Path):
    """
    1つのfilter_complex内で正確にtrimして繋ぐことで、concatのPTS不連続やフラッシュフレーム混入をゼロにする。
    さらに zoom (1.28〜1.38) と pan_x (-0.15〜+0.15) で横動画の被写体を大きく中央に捉える。
    """
    vf_parts = []
    v_labels = []
    total_dur = 0.0

    for idx, sc in enumerate(src_clips):
        st = sc["start"]
        en = sc["end"]
        du = round(en - st, 3)
        total_dur += du
        z = sc.get("zoom", 1.30)
        pan_x = sc.get("pan_x", 0.0)
        fg_h = int(round(1150 * z))
        fg_h += (fg_h % 2)
        fg_w = int(round(fg_h * 1920 / 1080))
        fg_w += (fg_w % 2)
        max_shift = max(0, (fg_w - 1080) // 2)
        crop_x = int(round((fg_w - 1080) / 2 + pan_x * fg_w))
        crop_x = max(0, min(fg_w - 1080, crop_x))

        vf_parts.append(
            f"[0:v]trim=start={st:.3f}:end={en:.3f},setpts=PTS-STARTPTS,fps=30,split=2[bg_in_{idx}][fg_in_{idx}];"
            f"[bg_in_{idx}]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:3,eq=brightness=-0.22[bg_{idx}];"
            f"[fg_in_{idx}]scale={fg_w}:{fg_h},crop=1080:{min(1920, fg_h)}:{crop_x}:0[fg_{idx}];"
            f"[bg_{idx}][fg_{idx}]overlay=(W-w)/2:(H-h)/2+30[v_{idx}]"
        )
        v_labels.append(f"[v_{idx}]")

    if len(v_labels) == 1:
        vf_full = vf_parts[0].replace("[v_0]", "[vout]")
    else:
        vf_full = ";".join(vf_parts) + ";" + "".join(v_labels) + f"concat=n={len(v_labels)}:v=1:a=0[vout]"

    subprocess.run([
        "ffmpeg", "-y",
        "-i", str(src_mp4),
        "-i", str(seg_audio_wav),
        "-filter_complex", vf_full,
        "-map", "[vout]", "-map", "1:a",
        "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-r", "30", "-g", "30", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
        "-t", f"{total_dur:.3f}", str(out_mp4)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def extract_clean_original_audio(src_mp4: Path, src_clips: list, out_wav: Path):
    """
    各カットの境界に25msのフェードイン・フェードアウトをかけてブツ切りクリックノイズを完全に防ぐ。
    audio_start が指定されている場合は元動画の迫力ある生音声区間（ディーンの叫び声やライオンの唸り声）を割り当てる。
    """
    af_parts = []
    a_labels = []
    total_dur = 0.0

    for idx, sc in enumerate(src_clips):
        st = sc["start"]
        en = sc["end"]
        du = round(en - st, 3)
        total_dur += du
        a_st = sc.get("audio_start", st)

        if sc.get("pad_with_clip_audio") and "audio_end" in sc:
            a_en1 = sc["audio_end"]
            du1 = round(a_en1 - a_st, 3)
            du2 = max(0.05, round(du - du1, 3))
            st2 = st + du1
            en2 = st + du
            fo1 = max(0.01, du1 - 0.03)
            fo2 = max(0.01, du2 - 0.03)
            af_parts.append(
                f"[0:a]atrim=start={a_st:.3f}:end={a_en1:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.025,afade=t=out:st={fo1:.3f}:d=0.025[ap1_{idx}];"
                f"[0:a]atrim=start={st2:.3f}:end={en2:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.025,afade=t=out:st={fo2:.3f}:d=0.025[ap2_{idx}];"
                f"[ap1_{idx}][ap2_{idx}]concat=n=2:v=0:a=1[a_{idx}]"
            )
        else:
            a_en = a_st + du
            fade_out_st = max(0.01, du - 0.03)
            af_parts.append(
                f"[0:a]atrim=start={a_st:.3f}:end={a_en:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.025,afade=t=out:st={fade_out_st:.3f}:d=0.025[a_{idx}]"
            )
        a_labels.append(f"[a_{idx}]")

    if len(a_labels) == 1:
        af_full = af_parts[0].replace("[a_0]", "[aout]")
    else:
        af_full = ";".join(af_parts) + ";" + "".join(a_labels) + f"concat=n={len(a_labels)}:v=0:a=1[aout]"

    subprocess.run([
        "ffmpeg", "-y", "-i", str(src_mp4),
        "-filter_complex", f"{af_full};[aout]apad=whole_dur={total_dur:.3f}[afinal]",
        "-map", "[afinal]", "-t", f"{total_dur:.3f}", "-ar", "44100", "-ac", "2", str(out_wav)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def build_rich_styles(text_str: str, highlights: list, font_path: str, font_res_id: str, font_size: float, default_color_key: str = "white", border_width: float = 0.09) -> list:
    n = len(text_str)
    char_colors = [default_color_key] * n
    for hl in highlights:
        w = hl["word"]
        c_key = hl["color"]
        if c_key == "red":
            c_key = "red_bright"
        start_idx = text_str.find(w)
        if start_idx != -1:
            for i in range(start_idx, start_idx + len(w)):
                char_colors[i] = c_key

    ranges = []
    if n > 0:
        cur_c = char_colors[0]
        cur_s = 0
        for i in range(1, n):
            if char_colors[i] != cur_c:
                ranges.append((cur_s, i, cur_c))
                cur_s = i
                cur_c = char_colors[i]
        ranges.append((cur_s, n, cur_c))

    styles = []
    for r_start, r_end, c_key in ranges:
        rgb, _ = COLOR_MAP.get(c_key, COLOR_MAP["white"])
        styles.append({
            "fill": {"content": {"render_type": "solid", "solid": {"color": rgb}}},
            "font": {"path": font_path, "id": font_res_id},
            "size": font_size,
            "useLetterColor": True,
            "range": [r_start, r_end],
            "strokes": [{"content": {"render_type": "solid", "solid": {"alpha": 1.0, "color": [0.0, 0.0, 0.0]}}, "width": border_width, "mode": 0}]
        })
    return styles


def build_text_material(
    base_text_tmpl: dict,
    text_str: str,
    highlights: list = None,
    font_size: float = 13.75,
    default_color_key: str = "white",
    bg_color: str = "#000000",
    bg_alpha: float = 0.65,
    bg_style: int = 1,
    bg_round_radius: float = 0.15,
    border_width: float = 0.09,
    border_color: str = "#000000"
) -> dict:
    highlights = highlights or []
    _, default_hex = COLOR_MAP.get(default_color_key, COLOR_MAP["white"])

    mat = copy.deepcopy(base_text_tmpl)
    mat_id = new_uuid_upper()
    mat["id"] = mat_id
    mat["recognize_task_id"] = ""
    mat["recognize_text"] = text_str
    mat["type"] = "text"
    mat["add_type"] = 0
    mat["group_id"] = ""
    mat["font_size"] = font_size
    mat["text_color"] = default_hex
    mat["background_color"] = bg_color
    mat["background_alpha"] = bg_alpha
    mat["background_style"] = bg_style
    mat["background_round_radius"] = bg_round_radius
    mat["border_width"] = border_width
    mat["border_color"] = border_color
    mat["use_effect_default_color"] = False
    mat["is_rich_text"] = len(highlights) > 0
    mat["words"] = {"start_time": [], "end_time": [], "text": []}
    mat["current_words"] = {"start_time": [], "end_time": [], "text": []}

    font_path = mat["font_path"]
    font_res_id = mat["font_resource_id"]
    char_len = len(text_str)

    styles = build_rich_styles(text_str, highlights, font_path, font_res_id, font_size, default_color_key, border_width)
    mat["content"] = json.dumps({"text": text_str, "styles": styles}, ensure_ascii=False, separators=(",", ":"))
    mat["base_content"] = json.dumps({
        "styles": [{
            "fill": {"alpha": 1.0, "content": {"render_type": "solid", "solid": {"alpha": 1.0, "color": [1.0, 1.0, 1.0]}}},
            "font": {"id": "", "path": "C:/Users/RD/AppData/Local/CapCut/Apps/9.8.0.4213/Resources/Font/SystemFont/en.ttf"},
            "range": [0, char_len],
            "size": font_size
        }],
        "text": text_str
    }, ensure_ascii=False, separators=(",", ":"))
    return mat


def format_capcut_path(p: Path) -> str:
    s = p.resolve().as_posix()
    if len(s) >= 2 and s[1] == ":":
        s = s[0].lower() + s[1:]
    return s


def register_capcut_project(config: dict, out_dir: Path) -> Path:
    draft_name = config["project_name"]
    draft_id = "9B2E8D11-6F4C-4e2b-8A99-3D4E5F6A7B8C"

    tmpl_dir = BACKUP_1126 if BACKUP_1126.exists() else (CAPCUT_DRAFT_ROOT / "1126")
    tmpl_dc = json.loads((tmpl_dir / "draft_content.json").read_text(encoding="utf-8"))
    tmpl_dm = json.loads((tmpl_dir / "draft_meta_info.json").read_text(encoding="utf-8"))
    tmpl_dv = json.loads((tmpl_dir / "draft_virtual_store.json").read_text(encoding="utf-8"))

    full_vid_mp4 = (out_dir / config["output_base_video"]).resolve()
    full_nar_wav = (out_dir / "audio_stems" / config["output_narration_wav"]).resolve()
    full_orig_wav = (out_dir / "audio_stems" / config["output_original_wav"]).resolve()

    vid_path_str = format_capcut_path(full_vid_mp4)
    nar_path_str = format_capcut_path(full_nar_wav)
    orig_path_str = format_capcut_path(full_orig_wav)

    vid_dur_us = get_duration_us(full_vid_mp4)
    nar_dur_us = get_duration_us(full_nar_wav)
    orig_dur_us = get_duration_us(full_orig_wav)

    base_vid_seg = copy.deepcopy(tmpl_dc["tracks"][0]["segments"][0])
    base_txt_seg = copy.deepcopy(tmpl_dc["tracks"][1]["segments"][0])
    base_aud_seg = copy.deepcopy(tmpl_dc["tracks"][2]["segments"][0])

    base_vid_mat = copy.deepcopy(tmpl_dc["materials"]["videos"][0])
    base_aud_mat = copy.deepcopy(tmpl_dc["materials"]["audios"][0])
    base_txt_mat = copy.deepcopy(tmpl_dc["materials"]["texts"][0])

    VID_LOCAL_ID = "0afb05f1-7b6b-4fb1-84be-b454e3100d11"
    VID_UNIQUE_ID = "98265dafa5a40984e89d6646905faf66"

    NAR_LOCAL_ID = "84b7b9ef-86b8-40bf-bc16-c61287323190"
    NAR_UNIQUE_ID = "018630f7e9fe5f29d4037d0dc64d51c3"
    NAR_MUSIC_ID = "f83dfcf9-56e8-4c08-8829-05113ef839e4"

    ORIG_LOCAL_ID = "d1390fb0-c620-456c-a97c-5791f5102e32"
    ORIG_UNIQUE_ID = "42ebd1303a46fa3b26eb66685f54dca2"
    ORIG_MUSIC_ID = "d152137c-8049-4954-9266-5d642f10bda3"

    dc = copy.deepcopy(tmpl_dc)
    now_us = int(time.time() * 1_000_000)

    dc["id"] = TIMELINE_UUID
    dc["name"] = ""
    dc["update_time"] = 0
    dc["fps"] = 30.0
    if "config" in dc and isinstance(dc["config"], dict):
        dc["config"]["subtitle_sync"] = False
        dc["config"]["lyrics_sync"] = False
        dc["config"]["subtitle_taskinfo"] = []
        dc["config"]["subtitle_recognition_id"] = ""

    for k, v in dc["materials"].items():
        if isinstance(v, list):
            dc["materials"][k] = []

    track_video = {"id": "15A1FD9A-7634-42ad-B4F3-7C55EC09679C", "type": "video", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_text_normal_pop = {"id": "95131300-BCEE-4d92-BFFC-D7229502C4EC", "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_text_emphasis_bounce = {"id": new_uuid_upper(), "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_text_top2 = {"id": new_uuid_upper(), "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_text_top1 = {"id": new_uuid_upper(), "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_text_credit = {"id": new_uuid_upper(), "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_audio_nar = {"id": "71598AE0-7D2D-4652-B4AF-0EE45CB0337F", "type": "audio", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_audio_orig = {"id": "8D7B50E3-E4C8-4446-9F9D-0F371ECA5B59", "type": "audio", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_audio_se = {"id": new_uuid_upper(), "type": "audio", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}

    all_segment_uuids = []

    def add_video_extra_refs() -> list:
        spd_id = new_uuid_upper()
        ph_id = new_uuid_upper()
        cv_id = new_uuid_upper()
        scm_id = new_uuid_upper()
        mc_id = new_uuid_upper()
        vs_id = new_uuid_upper()
        dc["materials"]["speeds"].append({"id": spd_id, "type": "speed", "mode": 0, "speed": 1.0, "curve_speed": None})
        dc["materials"]["placeholder_infos"].append({"id": ph_id, "type": "placeholder_info", "meta_type": "none", "res_path": "", "res_text": "", "error_path": "", "error_text": ""})
        dc["materials"]["canvases"].append({"id": cv_id, "type": "canvas_color", "color": "", "blur": 0.0, "image": "", "album_image": "", "image_id": "", "image_name": "", "source_platform": 0, "team_id": ""})
        dc["materials"]["sound_channel_mappings"].append({"id": scm_id, "type": "", "audio_channel_mapping": 0, "is_config_open": False})
        dc["materials"]["material_colors"].append({"id": mc_id, "is_color_clip": False, "is_gradient": False, "solid_color": "", "gradient_colors": [], "gradient_percents": [], "gradient_angle": 90.0, "width": 0.0, "height": 0.0})
        dc["materials"]["vocal_separations"].append({"id": vs_id, "type": "vocal_separation", "choice": 0, "removed_sounds": [], "time_range": None, "production_path": "", "final_algorithm": "", "enter_from": ""})
        return [spd_id, ph_id, cv_id, scm_id, mc_id, vs_id]

    def add_audio_extra_refs() -> list:
        spd_id = new_uuid_upper()
        ph_id = new_uuid_upper()
        bt_id = new_uuid_upper()
        scm_id = new_uuid_upper()
        vs_id = new_uuid_upper()
        dc["materials"]["speeds"].append({"id": spd_id, "type": "speed", "mode": 0, "speed": 1.0, "curve_speed": None})
        dc["materials"]["placeholder_infos"].append({"id": ph_id, "type": "placeholder_info", "meta_type": "none", "res_path": "", "res_text": "", "error_path": "", "error_text": ""})
        dc["materials"]["beats"].append({"id": bt_id, "type": "beats", "enable_ai_beats": False, "gear": 404, "gear_count": 0, "mode": 404, "user_beats": [], "user_delete_ai_beats": None, "ai_beats": {"melody_url": "", "melody_path": "", "beats_url": "", "beats_path": "", "melody_percents": [0.0], "beat_speed_infos": []}})
        dc["materials"]["sound_channel_mappings"].append({"id": scm_id, "type": "", "audio_channel_mapping": 0, "is_config_open": False})
        dc["materials"]["vocal_separations"].append({"id": vs_id, "type": "vocal_separation", "choice": 0, "removed_sounds": [], "time_range": None, "production_path": "", "final_algorithm": "", "enter_from": ""})
        return [spd_id, ph_id, bt_id, scm_id, vs_id]

    def add_text_segment(track_obj: dict, text_mat: dict, start_us: int, dur_us: int, x_pos: float, y_pos: float, scale_val: float, render_idx: int, track_r_idx: int):
        dc["materials"]["texts"].append(text_mat)
        anim_id = new_uuid_upper()
        dc["materials"]["material_animations"].append({
            "id": anim_id,
            "type": "sticker_animation",
            "animations": [],
            "multi_language_current": "none"
        })
        tseg = copy.deepcopy(base_txt_seg)
        tseg["id"] = new_uuid_upper()
        all_segment_uuids.append(tseg["id"])
        tseg["material_id"] = text_mat["id"]
        tseg["extra_material_refs"] = [anim_id]
        tseg["target_timerange"] = {"start": start_us, "duration": dur_us}
        tseg["clip"]["transform"]["x"] = x_pos
        tseg["clip"]["transform"]["y"] = y_pos
        tseg["clip"]["scale"]["x"] = scale_val
        tseg["clip"]["scale"]["y"] = scale_val
        tseg["uniform_scale"]["value"] = scale_val
        tseg["render_index"] = render_idx
        tseg["track_render_index"] = track_r_idx
        track_obj["segments"].append(tseg)

    cursor_us = 0

    for seg in config["segments"]:
        clip_dur_s = sum(round(sc["end"] - sc["start"], 3) for sc in seg["src_clips"])
        seg_dur_us = int(round(clip_dur_s * 1_000_000))

        v_mat = copy.deepcopy(base_vid_mat)
        v_mat_id = new_uuid_upper()
        v_mat["id"] = v_mat_id
        v_mat["unique_id"] = VID_UNIQUE_ID
        v_mat["duration"] = vid_dur_us
        v_mat["path"] = vid_path_str
        v_mat["material_name"] = full_vid_mp4.name
        v_mat["local_material_id"] = VID_LOCAL_ID
        dc["materials"]["videos"].append(v_mat)

        v_seg = copy.deepcopy(base_vid_seg)
        v_seg["id"] = new_uuid_upper()
        all_segment_uuids.append(v_seg["id"])
        v_seg["material_id"] = v_mat_id
        v_seg["extra_material_refs"] = add_video_extra_refs()
        v_seg["source_timerange"] = {"start": cursor_us, "duration": seg_dur_us}
        v_seg["target_timerange"] = {"start": cursor_us, "duration": seg_dur_us}
        v_seg["volume"] = 0.0010000000474974513
        v_seg["last_nonzero_volume"] = 0.0010000000474974513
        v_seg["track_render_index"] = 0
        track_video["segments"].append(v_seg)

        if seg["role"] == "narration" and seg.get("narration"):
            n_mat = copy.deepcopy(base_aud_mat)
            n_mat_id = new_uuid_upper()
            n_mat["id"] = n_mat_id
            n_mat["unique_id"] = NAR_UNIQUE_ID
            n_mat["name"] = full_nar_wav.name
            n_mat["duration"] = nar_dur_us
            n_mat["path"] = nar_path_str
            n_mat["music_id"] = NAR_MUSIC_ID
            n_mat["local_material_id"] = NAR_LOCAL_ID
            dc["materials"]["audios"].append(n_mat)

            n_seg = copy.deepcopy(base_aud_seg)
            n_seg["id"] = new_uuid_upper()
            all_segment_uuids.append(n_seg["id"])
            n_seg["material_id"] = n_mat_id
            n_seg["extra_material_refs"] = add_audio_extra_refs()
            n_seg["source_timerange"] = {"start": cursor_us, "duration": seg_dur_us}
            n_seg["target_timerange"] = {"start": cursor_us, "duration": seg_dur_us}
            n_seg["volume"] = 1.0
            n_seg["last_nonzero_volume"] = 1.0
            n_seg["track_render_index"] = 6
            track_audio_nar["segments"].append(n_seg)

        o_mat = copy.deepcopy(base_aud_mat)
        o_mat_id = new_uuid_upper()
        o_mat["id"] = o_mat_id
        o_mat["unique_id"] = ORIG_UNIQUE_ID
        o_mat["name"] = full_orig_wav.name
        o_mat["duration"] = orig_dur_us
        o_mat["path"] = orig_path_str
        o_mat["music_id"] = ORIG_MUSIC_ID
        o_mat["local_material_id"] = ORIG_LOCAL_ID
        dc["materials"]["audios"].append(o_mat)

        orig_seg = copy.deepcopy(base_aud_seg)
        orig_seg["id"] = new_uuid_upper()
        all_segment_uuids.append(orig_seg["id"])
        orig_seg["material_id"] = o_mat_id
        orig_seg["extra_material_refs"] = add_audio_extra_refs()
        orig_seg["source_timerange"] = {"start": cursor_us, "duration": seg_dur_us}
        orig_seg["target_timerange"] = {"start": cursor_us, "duration": seg_dur_us}
        orig_vol = 0.12 if seg["role"] == "narration" else 0.85
        orig_seg["volume"] = orig_vol
        orig_seg["last_nonzero_volume"] = 1.0
        orig_seg["track_render_index"] = 7
        track_audio_orig["segments"].append(orig_seg)

        for t_item in seg.get("telops", []):
            t_start_us = cursor_us + int(round(t_item["rel_start"] * 1_000_000))
            t_end_us = min(cursor_us + seg_dur_us, cursor_us + int(round(t_item["rel_end"] * 1_000_000)))
            t_dur_us = max(100_000, t_end_us - t_start_us)
            style_type = t_item.get("style_type", "narration")
            is_tsukkomi = (style_type == "tsukkomi")
            is_emphasis = is_tsukkomi or (t_item.get("anim_type") == "emphasis_bounce")

            if is_tsukkomi:
                # ツッコミ専用デザイン: 背景なし(座布団なし) + 小さめサイズ + 画面の端(右上/左上)にさりげなく配置
                t_mat = build_text_material(
                    base_txt_mat,
                    t_item["text"],
                    highlights=t_item.get("highlights", []),
                    font_size=8.6,
                    default_color_key="yellow",
                    bg_color="#000000",
                    bg_alpha=0.0,
                    bg_style=0,
                    bg_round_radius=0.0,
                    border_width=0.10,
                    border_color="#000000"
                )
                t_mat["custom_style_type"] = "tsukkomi"
                y_pos = t_item.get("y_pos", 0.44)
                x_pos = t_item.get("x_pos", 0.32)
                add_text_segment(track_text_normal_pop, t_mat, t_start_us, t_dur_us, x_pos, y_pos, 1.0, 14050, 2)
            else:
                # ナレーション・状況説明テロップ: 背景なし(座布団なし) + 太黒縁でくっきり視認 + 下部定位置
                t_mat = build_text_material(
                    base_txt_mat,
                    t_item["text"],
                    highlights=t_item.get("highlights", []),
                    font_size=13.75,
                    default_color_key="white",
                    bg_color="#000000",
                    bg_alpha=0.0,
                    bg_style=0,
                    bg_round_radius=0.0,
                    border_width=0.11,
                    border_color="#000000"
                )
                t_mat["custom_style_type"] = "narration"
                y_pos = t_item.get("y_pos", -0.35)
                x_pos = t_item.get("x_pos", 0.0)
                if is_emphasis:
                    add_text_segment(track_text_emphasis_bounce, t_mat, t_start_us, t_dur_us, x_pos, y_pos, 1.0, 14050, 2)
                else:
                    add_text_segment(track_text_normal_pop, t_mat, t_start_us, t_dur_us, x_pos, y_pos, 1.0, 14000, 1)

        cursor_us += seg_dur_us

    top2_mat = build_text_material(
        base_txt_mat,
        config["top_title_line2"],
        highlights=[{"word": config["top_title_line2"], "color": "yellow"}],
        font_size=12.0,
        default_color_key="yellow",
        bg_color="#ffffff",
        bg_alpha=1.0,
        bg_style=1,
        bg_round_radius=0.15,
        border_width=0.10
    )
    add_text_segment(track_text_top2, top2_mat, 0, cursor_us, 0.0, 0.69, 1.22, 14100, 3)

    top1_mat = build_text_material(
        base_txt_mat,
        config["top_title_line1"],
        highlights=[{"word": config["top_title_line1"], "color": "red"}],
        font_size=11.0,
        default_color_key="red",
        bg_color="#ffffff",
        bg_alpha=1.0,
        bg_style=1,
        bg_round_radius=0.15,
        border_width=0.09
    )
    add_text_segment(track_text_top1, top1_mat, 0, cursor_us, 0.0, 0.83, 1.25, 14200, 4)

    credit_mat = build_text_material(
        base_txt_mat,
        config["credit_text"],
        highlights=[],
        font_size=6.5,
        default_color_key="white",
        bg_color="#ffffff",
        bg_alpha=0.0,
        bg_style=0,
        bg_round_radius=0.0,
        border_width=0.06
    )
    add_text_segment(track_text_credit, credit_mat, 0, cursor_us, -0.58, -0.53, 1.0, 14300, 5)

    # CapCut内蔵の「人気上昇中」純正効果音ライブラリ
    CAPCUT_SFX_LIB = {
        "bashi": {
            "name": "ばしっ！",
            "category_name": "人気上昇中",
            "path": "C:/Users/RD/AppData/Local/CapCut/User Data/Cache/music/5d314042dab3e57070eed0503a06cce2.mp3",
            "effect_id": "6817553157707532289",
            "duration": 533333
        },
        "pon": {
            "name": "ポンッ",
            "category_name": "人気上昇中",
            "path": "C:/Users/RD/AppData/Local/CapCut/User Data/Cache/music/39ce749547bd197e7a90e49b85c03c0b.mp3",
            "effect_id": "6839355405370394626",
            "duration": 300000
        },
        "kachi": {
            "name": "カチッ_マウス_クリック_02",
            "category_name": "人気上昇中",
            "path": "C:/Users/RD/AppData/Local/CapCut/User Data/Cache/music/33f11a55221681b3fefec3346290169e.mp3",
            "effect_id": "6873506883139799041",
            "duration": 866666
        },
        "magic": {
            "name": "魔法を見せる",
            "category_name": "人気上昇中",
            "path": "C:/Users/RD/AppData/Local/CapCut/User Data/Cache/music/229f88e6452098f686f43df9309b1acc.mp3",
            "effect_id": "6995835233664763905",
            "duration": 2033333
        },
        "shutter": {
            "name": "シャッター",
            "category_name": "人気上昇中",
            "path": "C:/Users/RD/AppData/Local/CapCut/User Data/Cache/music/3b8252bc86b827d05da7b1e0cf347aa6.mp3",
            "effect_id": "6988031765432502274",
            "duration": 500000
        },
        "mouth_pon": {
            "name": "ポン！（口を手で叩いて鳴らす音）",
            "category_name": "人気上昇中",
            "path": "C:/Users/RD/AppData/Local/CapCut/User Data/Cache/music/6238aa6c3491fbc9af81e0e8afcb5931.mp3",
            "effect_id": "6906958162219010050",
            "duration": 366666
        }
    }

    # CapCut内の人気効果音を場面転換・ツッコミ・ハイライトに合わせて配置
    se_events = [
        (0.00,  "bashi",     0.55),  # 0.00s: 冒頭ライオン飛びかかりフック (ばしっ！)
        (1.10,  "pon",       0.65),  # 1.10s: ツッコミ『※勢いエグすぎるｗ』 (ポンッ)
        (3.40,  "mouth_pon", 0.65),  # 3.40s: ツッコミ『※完全に大型犬の歓迎ｗ』 (ポン！)
        (5.10,  "kachi",     0.60),  # 5.10s: ブロック2 背後から巨大オスライオン (カチッ)
        (6.75,  "shutter",   0.55),  # 6.75s: ツッコミ『※ラスボス登場の貫禄…』 (シャッター)
        (10.80, "bashi",     0.60),  # 10.80s: 『次の瞬間』オスライオン立ち上がり (ばしっ！)
        (12.20, "magic",     0.55),  # 12.20s: クライマックス全力ハグ開始 (魔法を見せる)
        (12.60, "pon",       0.65),  # 12.60s: ツッコミ『※ギャップ激しすぎやろｗ』 (ポンッ)
        (16.70, "mouth_pon", 0.65),  # 16.70s: ブロック5 巨大な猫パート開始 (ポン！)
        (19.30, "pon",       0.65),  # 19.30s: ツッコミ『※野生の威厳どこいった』 (ポンッ)
        (21.55, "magic",     0.50),  # 21.55s: エンディング『これには本人も満面の笑みで』 (魔法を見せる)
        (24.15, "pon",       0.60),  # 24.15s: ツッコミ『※ハーレム状態で羨ましい…』 (ポンッ)
    ]

    for t_start_s, sfx_key, vol in se_events:
        sfx_info = CAPCUT_SFX_LIB[sfx_key]
        dur_us = sfx_info["duration"]
        se_mat = copy.deepcopy(base_aud_mat)
        se_mat_id = new_uuid_upper()
        se_mat["id"] = se_mat_id
        se_mat["unique_id"] = ""
        se_mat["type"] = "sound"
        se_mat["name"] = sfx_info["name"]
        se_mat["duration"] = dur_us
        se_mat["path"] = sfx_info["path"]
        se_mat["category_name"] = sfx_info["category_name"]
        se_mat["category_id"] = "7313822177583794946"
        se_mat["effect_id"] = sfx_info["effect_id"]
        se_mat["music_id"] = ""
        se_mat["local_material_id"] = ""
        se_mat["app_id"] = 1775
        se_mat["check_flag"] = 1
        dc["materials"]["audios"].append(se_mat)

        se_seg = copy.deepcopy(base_aud_seg)
        se_seg["id"] = new_uuid_upper()
        all_segment_uuids.append(se_seg["id"])
        se_seg["material_id"] = se_mat_id
        se_seg["extra_material_refs"] = add_audio_extra_refs()
        se_seg["source_timerange"] = {"start": 0, "duration": dur_us}
        se_seg["target_timerange"] = {"start": int(round(t_start_s * 1_000_000)), "duration": dur_us}
        se_seg["volume"] = vol
        se_seg["last_nonzero_volume"] = 1.0
        se_seg["track_render_index"] = 8
        track_audio_se["segments"].append(se_seg)

    dc["duration"] = cursor_us
    dc["tracks"] = [
        track_video,
        track_text_normal_pop,
        track_text_emphasis_bounce,
        track_text_top2,
        track_text_top1,
        track_text_credit,
        track_audio_nar,
        track_audio_orig,
        track_audio_se,
    ]

    target_draft_dir = CAPCUT_DRAFT_ROOT / draft_name
    if not target_draft_dir.exists():
        shutil.copytree(tmpl_dir, target_draft_dir)
    else:
        for item in tmpl_dir.iterdir():
            if item.name == ".locked":
                continue
            dst = target_draft_dir / item.name
            try:
                if item.is_dir():
                    shutil.copytree(item, dst, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, dst)
            except PermissionError:
                pass

    locked_file = target_draft_dir / ".locked"
    if locked_file.exists():
        try:
            locked_file.unlink()
        except PermissionError:
            pass

    dm = copy.deepcopy(tmpl_dm)
    dm["draft_id"] = draft_id
    dm["draft_name"] = draft_name
    dm["draft_fold_path"] = target_draft_dir.as_posix()
    dm["draft_root_path"] = str(CAPCUT_DRAFT_ROOT)
    dm["tm_draft_create"] = now_us
    dm["tm_draft_modified"] = now_us
    dm["tm_duration"] = cursor_us

    for item in dm["draft_materials"][0]["value"]:
        if item["id"] == VID_LOCAL_ID:
            item["file_Path"] = vid_path_str
            item["extra_info"] = full_vid_mp4.name
            item["duration"] = vid_dur_us
            item["roughcut_time_range"]["duration"] = vid_dur_us
        elif item["id"] == NAR_LOCAL_ID:
            item["file_Path"] = nar_path_str
            item["extra_info"] = full_nar_wav.name
            item["duration"] = nar_dur_us
            item["roughcut_time_range"]["duration"] = nar_dur_us
        elif item["id"] == ORIG_LOCAL_ID:
            item["file_Path"] = orig_path_str
            item["extra_info"] = full_orig_wav.name
            item["duration"] = orig_dur_us
            item["roughcut_time_range"]["duration"] = orig_dur_us

    dc_json_str = json.dumps(dc, ensure_ascii=False, separators=(",", ":"))
    timeline_sub_dir = target_draft_dir / "Timelines" / TIMELINE_UUID
    timeline_sub_dir.mkdir(parents=True, exist_ok=True)

    for folder in [target_draft_dir, timeline_sub_dir]:
        (folder / "draft_content.json").write_text(dc_json_str, encoding="utf-8")
        (folder / "draft_content.json.bak").write_text(dc_json_str, encoding="utf-8")
        (folder / "template-2.tmp").write_text(dc_json_str, encoding="utf-8")

        id_map_path = folder / "common_attachment" / "attachment_id_mapping.json"
        id_map_path.parent.mkdir(parents=True, exist_ok=True)
        id_map_obj = {
            "id_mapping": {
                "mapping": [
                    {"short_id": str(1001 + idx), "uuid": u}
                    for idx, u in enumerate(all_segment_uuids)
                ]
            }
        }
        id_map_path.write_text(json.dumps(id_map_obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    (target_draft_dir / "draft_meta_info.json").write_text(json.dumps(dm, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (target_draft_dir / "draft_virtual_store.json").write_text(json.dumps(tmpl_dv, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    subprocess.run([
        "ffmpeg", "-y", "-ss", "0.5", "-i", str(full_vid_mp4),
        "-frames:v", "1", "-q:v", "2", str(target_draft_dir / "draft_cover.jpg")
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.copy2(target_draft_dir / "draft_cover.jpg", timeline_sub_dir / "draft_cover.jpg")

    new_entry = {
        "cloud_draft_cover": False,
        "cloud_draft_sync": False,
        "draft_cloud_last_action_download": False,
        "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_cover": f"{target_draft_dir.as_posix()}\\draft_cover.jpg",
        "draft_fold_path": target_draft_dir.as_posix(),
        "draft_id": draft_id,
        "draft_is_ai_shorts": False,
        "draft_is_cloud_temp_draft": False,
        "draft_is_infinite_canvas_draft": False,
        "draft_is_invisible": False,
        "draft_is_pippit_draft": False,
        "draft_is_web_article_video": False,
        "draft_json_file": f"{target_draft_dir.as_posix()}\\draft_content.json",
        "draft_name": draft_name,
        "draft_new_version": "",
        "draft_root_path": str(CAPCUT_DRAFT_ROOT),
        "draft_timeline_materials_size": 0,
        "draft_type": "",
        "draft_web_article_video_enter_from": "",
        "pippit_avatar_url": "",
        "pippit_extra_info": "",
        "pippit_id": "",
        "pippit_user_name": "",
        "streaming_edit_draft_ready": True,
        "tm_draft_cloud_completed": "",
        "tm_draft_cloud_entry_id": -1,
        "tm_draft_cloud_modified": 0,
        "tm_draft_cloud_parent_entry_id": -1,
        "tm_draft_cloud_space_id": -1,
        "tm_draft_cloud_user_id": -1,
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": cursor_us
    }

    root_meta_path = CAPCUT_DRAFT_ROOT / "root_meta_info.json"
    root_meta = json.loads(root_meta_path.read_text(encoding="utf-8"))
    existing = [e for e in root_meta.get("all_draft_store", []) if e.get("draft_name") != draft_name]
    root_meta["all_draft_store"] = [new_entry] + existing
    root_meta["draft_ids"] = len(root_meta["all_draft_store"])
    root_meta_path.write_text(json.dumps(root_meta, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"新規CapCutプロジェクト登録完了: {draft_name}")
    return target_draft_dir


def render_direct_mp4_from_draft(draft_dir: Path, out_mp4: Path):
    """音割れ防止リミッター(alimiter)と高画質CRF20で完成MP4を書き出す"""
    from export_capcut_to_mp4 import render_text_card

    tl_p = draft_dir / "Timelines" / TIMELINE_UUID / "draft_content.json"
    dc = json.loads(tl_p.read_text(encoding="utf-8"))
    total_dur = dc["duration"] / 1e6
    fps = 30
    total_frames = int(round(total_dur * fps))

    vid_map = {v["id"]: v for v in dc["materials"]["videos"]}
    aud_map = {a["id"]: a for a in dc["materials"]["audios"]}
    txt_map = {t["id"]: t for t in dc["materials"]["texts"]}

    base_vid_path = Path(vid_map[dc["tracks"][0]["segments"][0]["material_id"]]["path"])

    mixed_wav = WORK_DIR / "lion_export_mixed_clean.wav"
    inputs = ["-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={total_dur:.4f}"]
    filter_parts = []
    mix_labels = ["[0:a]"]
    input_idx = 1

    for tidx in [6, 7, 8]:
        for s in dc["tracks"][tidx]["segments"]:
            a = aud_map[s["material_id"]]
            apath = Path(a["path"])
            t_start = s["target_timerange"]["start"] / 1e6
            t_dur = s["target_timerange"]["duration"] / 1e6
            s_start = s["source_timerange"]["start"] / 1e6
            vol = s.get("volume", 1.0)
            inputs.extend(["-ss", f"{s_start:.4f}", "-t", f"{t_dur:.4f}", "-i", str(apath)])
            delay_ms = int(round(t_start * 1000))
            filter_parts.append(
                f"[{input_idx}:a]aresample=44100,aformat=channel_layouts=stereo,volume={vol:.4f},"
                f"afade=t=in:st=0:d=0.015,adelay={delay_ms}|{delay_ms}[a{input_idx}]"
            )
            mix_labels.append(f"[a{input_idx}]")
            input_idx += 1

    # alimiter=limit=0.85 で0.0dB音割れ・クリッピングノイズを100%防止
    filter_parts.append(
        "".join(mix_labels)
        + f"amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0.01:normalize=0,"
        + "alimiter=limit=0.85:attack=5:release=50[aout]"
    )
    subprocess.run([
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(filter_parts),
        "-map", "[aout]", "-t", f"{total_dur:.4f}", "-ar", "44100", "-ac", "2", str(mixed_wav)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    text_events = []
    for tidx in [1, 2, 3, 4, 5]:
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
            anim_mode = "popup" if tidx == 1 else ("bounce" if tidx == 2 else "static")
            text_events.append((st, en, px_cx, px_cy, card_img, anim_mode))

    dec_proc = subprocess.Popen([
        "ffmpeg", "-v", "error", "-i", str(base_vid_path),
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"
    ], stdout=subprocess.PIPE)

    enc_proc = subprocess.Popen([
        "ffmpeg", "-y", "-v", "error",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-s", "1080x1920", "-pix_fmt", "rgb24", "-r", "30", "-i", "-",
        "-i", str(mixed_wav),
        *VIDEO_ENCODE_ARGS,
        "-t", f"{total_dur:.4f}",
        str(out_mp4)
    ], stdin=subprocess.PIPE)

    frame_bytes = 1080 * 1920 * 3
    for f_idx in range(total_frames):
        raw = dec_proc.stdout.read(frame_bytes)
        if not raw or len(raw) < frame_bytes:
            break
        t_sec = f_idx / 30.0
        img = Image.frombytes("RGB", (1080, 1920), raw).convert("RGBA")

        for st, en, cx, cy, card_img, anim_mode in text_events:
            if st <= t_sec < en:
                elapsed = t_sec - st
                cur_card = card_img
                if anim_mode == "popup" and elapsed < 0.10:
                    sc = 0.75 + 0.25 * (elapsed / 0.10)
                    cur_card = card_img.resize((max(1, int(card_img.width * sc)), max(1, int(card_img.height * sc))), Image.Resampling.BILINEAR)
                elif anim_mode == "bounce" and elapsed < 0.16:
                    sc = (0.60 + 0.56 * (elapsed / 0.09)) if elapsed < 0.09 else (1.16 - 0.16 * ((elapsed - 0.09) / 0.07))
                    cur_card = card_img.resize((max(1, int(card_img.width * sc)), max(1, int(card_img.height * sc))), Image.Resampling.BILINEAR)

                px = max(16, min(1080 - cur_card.width - 16, cx - cur_card.width // 2))
                py = max(16, min(1920 - cur_card.height - 16, cy - cur_card.height // 2))
                img.alpha_composite(cur_card, (px, py))

        enc_proc.stdin.write(img.convert("RGB").tobytes())

    enc_proc.stdin.close()
    dec_proc.stdout.close()
    dec_proc.wait()
    enc_proc.wait()


async def main():
    config = json.loads(Path("script_config_animal_lion.json").read_text(encoding="utf-8"))
    out_dir = Path(config["output_dir"])
    clips_fx_dir = out_dir / "clips_with_zoom"
    audio_dir = out_dir / "audio_stems"
    for d in [out_dir, clips_fx_dir, audio_dir]:
        d.mkdir(parents=True, exist_ok=True)

    f_whoosh, f_boom, f_pop = prepare_clean_sfx(audio_dir / "sfx_clean")

    src_mp4 = WORK_DIR / "source.mp4"
    concat_fx_v = []
    concat_nar_a, concat_orig_a = [], []
    cursor = 0.0

    for seg in config["segments"]:
        sname = seg["name"]
        clip_dur = sum(round(sc["end"] - sc["start"], 3) for sc in seg["src_clips"])

        seg_nar_wav = audio_dir / f"{sname}_narration.wav"
        seg_orig_wav = WORK_DIR / f"{sname}_orig.wav"
        seg_mix_wav = WORK_DIR / f"{sname}_mix.wav"

        # 1. Clean original audio with 25ms boundary fades (zero click noise)
        extract_clean_original_audio(src_mp4, seg["src_clips"], seg_orig_wav)

        # 2. Narration audio (+0% normal speed)
        if seg["role"] == "narration" and seg.get("narration"):
            raw_mp3 = WORK_DIR / f"{sname}_raw.mp3"
            await generate_narration_clip(
                seg["narration"],
                config["tts_voice"],
                clip_dur,
                raw_mp3,
                seg_nar_wav
            )
        else:
            subprocess.run([
                "ffmpeg", "-y", "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={clip_dur}",
                "-t", str(clip_dur), "-ar", "44100", "-ac", "2", str(seg_nar_wav)
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 3. Mix for segment video
        orig_vol = "0.12" if seg["role"] == "narration" else "0.85"
        subprocess.run([
            "ffmpeg", "-y", "-i", str(seg_orig_wav), "-i", str(seg_nar_wav),
            "-filter_complex",
            f"[0:a]volume={orig_vol}[oa];[1:a]volume=1.0[na];"
            f"[oa][na]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.88[aout]",
            "-map", "[aout]", "-t", str(clip_dur), "-ar", "44100", "-ac", "2", str(seg_mix_wav)
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 4. Build vertical video segment (exact trim inside single filtergraph -> zero flash frames)
        fx_mp4 = clips_fx_dir / f"{sname}.mp4"
        build_vertical_segment(src_mp4, seg["src_clips"], seg_mix_wav, fx_mp4)

        concat_fx_v.append(f"file '{fx_mp4.resolve()}'")
        concat_nar_a.append(f"file '{seg_nar_wav.resolve()}'")
        concat_orig_a.append(f"file '{seg_orig_wav.resolve()}'")
        print(f"Block {seg['id']} ({cursor:.2f}s - {cursor+clip_dur:.2f}s | {clip_dur:.2f}s): {sname}")
        cursor += clip_dur

    merged_fx_mp4 = out_dir / config["output_base_video"]
    full_orig_wav = audio_dir / config["output_original_wav"]
    full_nar_wav = audio_dir / config["output_narration_wav"]

    v_list = WORK_DIR / "list_v_fx.txt"
    v_list.write_text("\n".join(concat_fx_v), encoding="utf-8")
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(v_list),
        "-c", "copy", str(merged_fx_mp4)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    o_list = WORK_DIR / "list_a_orig.txt"
    o_list.write_text("\n".join(concat_orig_a), encoding="utf-8")
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(o_list),
        "-c", "copy", str(full_orig_wav)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    n_list = WORK_DIR / "list_a_nar.txt"
    n_list.write_text("\n".join(concat_nar_a), encoding="utf-8")
    tmp_nar_only = WORK_DIR / "nar_only_clean.wav"
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(n_list),
        "-c", "copy", str(tmp_nar_only)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Append 3 clean SFX slots at 31.0s (Whoosh), 32.0s (Boom), 33.0s (Pop)
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=34.0",
        "-i", str(tmp_nar_only),
        "-i", str(f_whoosh),
        "-i", str(f_boom),
        "-i", str(f_pop),
        "-filter_complex",
        "[1:a]adelay=0|0[n];"
        "[2:a]adelay=31000|31000[fx1];"
        "[3:a]adelay=32000|32000[fx2];"
        "[4:a]adelay=33000|33000[fx3];"
        "[0:a][n][fx1][fx2][fx3]amix=inputs=5:duration=first:dropout_transition=0.005:normalize=0[out]",
        "-map", "[out]", "-t", "34.0", "-ar", "44100", "-ac", "2", str(full_nar_wav)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    draft_dir = register_capcut_project(config, out_dir)

    completed_mp4 = Path(config["output_completed_mp4"])
    print("完成MP4動画を直接書き出し中...")
    render_direct_mp4_from_draft(draft_dir, completed_mp4)
    print(f"=== 完成MP4書き出し完了: {completed_mp4.resolve()} ({completed_mp4.stat().st_size / (1024*1024):.2f} MB) ===")


if __name__ == "__main__":
    asyncio.run(main())
