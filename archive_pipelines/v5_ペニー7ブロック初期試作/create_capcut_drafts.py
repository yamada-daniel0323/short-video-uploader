import copy
import json
import shutil
import time
import uuid
import subprocess
from pathlib import Path

CAPCUT_DRAFT_ROOT = Path(r"C:\Users\RD\AppData\Local\CapCut\User Data\Projects\com.lveditor.draft")
TEMPLATE_DRAFT_DIR = CAPCUT_DRAFT_ROOT / "1126"
KIT_ROOT = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\capcut_kit")
BACKUP_1126 = KIT_ROOT / "1126_original_backup"
LOCAL_PROJECTS_BACKUP = KIT_ROOT / "capcut_projects"
LOCAL_PROJECTS_BACKUP.mkdir(parents=True, exist_ok=True)

TIMELINE_UUID = "17723C42-357E-4144-B9A5-C85BA6D62F1B"


def new_uuid_upper() -> str:
    u = str(uuid.uuid4()).upper()
    parts = u.split("-")
    parts[2] = parts[2].lower()
    return "-".join(parts)


def get_duration_us(file_path: Path) -> int:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(file_path)
    ]
    sec = float(subprocess.check_output(cmd).decode().strip())
    return int(round(sec * 1_000_000))


def recompress_ultra_light(in_mp4: Path):
    """動画を約4〜6MBの超軽量・高互換H.264(30fps, yuv420p, faststart)に変換"""
    if in_mp4.stat().st_size < 10 * 1024 * 1024:
        return
    tmp_mp4 = in_mp4.with_suffix(".light.mp4")
    subprocess.run([
        "ffmpeg", "-y", "-i", str(in_mp4),
        "-c:v", "libx264", "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p",
        "-preset", "fast", "-crf", "27", "-maxrate", "1400k", "-bufsize", "2800k",
        "-r", "30", "-g", "30",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart",
        str(tmp_mp4)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.move(str(tmp_mp4), str(in_mp4))


def build_text_material(
    base_text_tmpl: dict,
    text_str: str,
    font_size: float = 10.0,
    text_rgb: list = [0.0, 0.0, 0.0],
    text_hex: str = "#000000",
    bg_color: str = "#ffffff",
    bg_alpha: float = 1.0,
    bg_style: int = 1,
    border_width: float = 0.08,
    border_color: str = "#000000"
) -> dict:
    mat = copy.deepcopy(base_text_tmpl)
    mat_id = new_uuid_upper()
    mat["id"] = mat_id
    mat["recognize_task_id"] = ""
    mat["recognize_text"] = text_str
    # "subtitle" ではなく独立した "text" にし、group_id を空にすることで1個動かした時に他のテロップが連動して動くのを防ぐ
    mat["type"] = "text"
    mat["add_type"] = 0
    mat["group_id"] = ""
    mat["font_size"] = font_size
    mat["text_color"] = text_hex
    mat["background_color"] = bg_color
    mat["background_alpha"] = bg_alpha
    mat["background_style"] = bg_style
    mat["border_width"] = border_width
    mat["border_color"] = border_color
    mat["words"] = {"start_time": [], "end_time": [], "text": []}
    mat["current_words"] = {"start_time": [], "end_time": [], "text": []}

    font_path = mat["font_path"]
    font_res_id = mat["font_resource_id"]
    char_len = len(text_str)

    content_obj = {
        "text": text_str,
        "styles": [
            {
                "fill": {
                    "content": {
                        "render_type": "solid",
                        "solid": {"color": text_rgb}
                    }
                },
                "font": {
                    "path": font_path,
                    "id": font_res_id
                },
                "size": font_size,
                "useLetterColor": True,
                "range": [0, char_len]
            }
        ]
    }
    base_content_obj = {
        "styles": [
            {
                "fill": {
                    "alpha": 1.0,
                    "content": {
                        "render_type": "solid",
                        "solid": {"alpha": 1.0, "color": [1.0, 1.0, 1.0]}
                    }
                },
                "font": {
                    "id": "",
                    "path": "C:/Users/RD/AppData/Local/CapCut/Apps/9.8.0.4213/Resources/Font/SystemFont/en.ttf"
                },
                "range": [0, char_len],
                "size": font_size
            }
        ],
        "text": text_str
    }
    mat["content"] = json.dumps(content_obj, ensure_ascii=False, separators=(",", ":"))
    mat["base_content"] = json.dumps(base_content_obj, ensure_ascii=False, separators=(",", ":"))
    return mat


def format_capcut_path(p: Path) -> str:
    s = p.resolve().as_posix()
    if len(s) >= 2 and s[1] == ":":
        s = s[0].lower() + s[1:]
    return s


def create_draft_for_pattern(
    draft_name: str,
    draft_id: str,
    pattern_key: str,
    pattern_cfg: dict,
    global_cfg: dict,
    tmpl_dir: Path,
    use_root_media_paths: bool = False
) -> dict:
    tmpl_dc = json.loads((tmpl_dir / "draft_content.json").read_text(encoding="utf-8"))
    tmpl_dm = json.loads((tmpl_dir / "draft_meta_info.json").read_text(encoding="utf-8"))
    tmpl_dv = json.loads((tmpl_dir / "draft_virtual_store.json").read_text(encoding="utf-8"))

    p_dir = KIT_ROOT / pattern_key
    audio_dir = p_dir / "audio_stems"

    if use_root_media_paths:
        full_vid_mp4 = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\capcut_base_penny_freestyle.mp4")
        full_nar_wav = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\track_narration.wav")
        full_orig_wav = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\track_original.wav")
    else:
        full_vid_mp4 = p_dir / "capcut_base_with_zoom.mp4"
        full_nar_wav = audio_dir / "track_full_narration_only.wav"
        full_orig_wav = audio_dir / "track_full_original_100pct.wav"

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

    # Keep the exact IDs registered by CapCut in 1126 so key_value.json & draft.extra match 100%!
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

    # IMPORTANT: In CapCut 9.8, dc["id"] MUST remain the TIMELINE_UUID ("17723C42-357E-4144-B9A5-C85BA6D62F1B"),
    # dc["name"] MUST remain "", and dc["update_time"] MUST remain 0 to match Timelines/project.json!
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
    track_text_sub = {"id": "95131300-BCEE-4d92-BFFC-D7229502C4EC", "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_text_nar = {"id": new_uuid_upper(), "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_text_top1 = {"id": new_uuid_upper(), "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_text_top2 = {"id": new_uuid_upper(), "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_text_credit = {"id": new_uuid_upper(), "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_audio_nar = {"id": "71598AE0-7D2D-4652-B4AF-0EE45CB0337F", "type": "audio", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    track_audio_orig = {"id": "8D7B50E3-E4C8-4446-9F9D-0F371ECA5B59", "type": "audio", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}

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

    def add_text_segment(track_obj: dict, text_mat: dict, start_us: int, dur_us: int, x_pos: float, y_pos: float, render_idx: int, track_r_idx: int):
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
        tseg["render_index"] = render_idx
        tseg["track_render_index"] = track_r_idx
        track_obj["segments"].append(tseg)

    cursor_us = 0

    for seg in pattern_cfg["segments"]:
        seg_dur_us = int(round((seg["src_end"] - seg["src_start"]) * 1_000_000))

        # 1. Video segment (split at ①~⑥ boundaries)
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

        # 2. Narration segment (①, ③, ⑤)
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
            n_seg["track_render_index"] = 5
            track_audio_nar["segments"].append(n_seg)

        # 3. Original audio segment (0.12 during narration, 1.0 during original main)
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
        orig_vol = 0.12 if seg["role"] == "narration" else 1.0
        orig_seg["volume"] = orig_vol
        orig_seg["last_nonzero_volume"] = 1.0
        orig_seg["track_render_index"] = 6
        track_audio_orig["segments"].append(orig_seg)

        # 4. Texts (ナレ用テロップと翻訳字幕を別トラック＆完全独立テキストとして配置)
        if seg.get("center_telop"):
            t_mat = build_text_material(
                base_txt_mat,
                seg["center_telop"],
                font_size=10.5,
                text_rgb=[0.0, 0.0, 0.0],
                text_hex="#000000",
                bg_color="#ffff00",
                bg_alpha=1.0,
                bg_style=1,
                border_width=0.08
            )
            add_text_segment(track_text_nar, t_mat, cursor_us, seg_dur_us, 0.0, -0.15, 14050, 2)

        for sub in seg.get("subtitles", []):
            s_start_us = cursor_us + int(round(sub["rel_start"] * 1_000_000))
            s_end_us = min(cursor_us + seg_dur_us, cursor_us + int(round(sub["rel_end"] * 1_000_000)))
            s_dur_us = max(100_000, s_end_us - s_start_us)
            t_mat = build_text_material(
                base_txt_mat,
                sub["text"],
                font_size=10.0,
                text_rgb=[0.0, 0.0, 0.0],
                text_hex="#000000",
                bg_color="#ffffff",
                bg_alpha=1.0,
                bg_style=1,
                border_width=0.08
            )
            add_text_segment(track_text_sub, t_mat, s_start_us, s_dur_us, 0.0, -0.32, 14000, 1)

        cursor_us += seg_dur_us

    top1_mat = build_text_material(
        base_txt_mat,
        global_cfg["top_title_line1"],
        font_size=11.0,
        text_rgb=[1.0, 1.0, 1.0],
        text_hex="#ffffff",
        bg_color="#000000",
        bg_alpha=0.75,
        bg_style=1,
        border_width=0.08
    )
    add_text_segment(track_text_top1, top1_mat, 0, cursor_us, 0.0, 0.74, 14100, 3)

    top2_mat = build_text_material(
        base_txt_mat,
        global_cfg["top_title_line2"],
        font_size=12.0,
        text_rgb=[1.0, 1.0, 0.0],
        text_hex="#ffff00",
        bg_color="#000000",
        bg_alpha=0.75,
        bg_style=1,
        border_width=0.08
    )
    add_text_segment(track_text_top2, top2_mat, 0, cursor_us, 0.0, 0.61, 14200, 4)

    credit_mat = build_text_material(
        base_txt_mat,
        global_cfg["credit_text"],
        font_size=6.5,
        text_rgb=[1.0, 1.0, 1.0],
        text_hex="#ffffff",
        bg_color="#000000",
        bg_alpha=0.0,
        bg_style=0,
        border_width=0.06
    )
    add_text_segment(track_text_credit, credit_mat, 0, cursor_us, -0.52, -0.46, 14300, 5)

    dc["duration"] = cursor_us
    dc["tracks"] = [
        track_video,
        track_text_sub,
        track_text_nar,
        track_text_top1,
        track_text_top2,
        track_text_credit,
        track_audio_nar,
        track_audio_orig,
    ]

    target_draft_dir = CAPCUT_DRAFT_ROOT / draft_name
    if target_draft_dir != tmpl_dir:
        if target_draft_dir.exists():
            shutil.rmtree(target_draft_dir)
        shutil.copytree(tmpl_dir, target_draft_dir)

    locked_file = target_draft_dir / ".locked"
    if locked_file.exists():
        locked_file.unlink()

    # Update draft_meta_info.json
    dm = copy.deepcopy(tmpl_dm)
    dm["draft_id"] = draft_id
    dm["draft_name"] = draft_name
    dm["draft_fold_path"] = target_draft_dir.as_posix()
    dm["draft_root_path"] = str(CAPCUT_DRAFT_ROOT)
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

    # CRITICAL FIX: CapCut 9.8 reads from BOTH root AND Timelines/<TIMELINE_UUID>/draft_content.json!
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

    local_copy = LOCAL_PROJECTS_BACKUP / draft_name
    if local_copy.exists():
        shutil.rmtree(local_copy)
    shutil.copytree(target_draft_dir, local_copy)

    return {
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
        "tm_draft_create": dm["tm_draft_create"],
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": cursor_us
    }


def main():
    # 1. Backup original 1126 once
    if not BACKUP_1126.exists():
        shutil.copytree(TEMPLATE_DRAFT_DIR, BACKUP_1126)

    # 2. Compress main MP4 files to ~4.5 - 5.5 MB so they open instantaneously in any player / IDE / CapCut
    mp4s_to_compress = [
        KIT_ROOT / "pattern_A_strict_32s/capcut_base_clean.mp4",
        KIT_ROOT / "pattern_A_strict_32s/capcut_base_with_zoom.mp4",
        KIT_ROOT / "pattern_A_strict_32s/preview_completed_with_subs.mp4",
        KIT_ROOT / "pattern_B_natural_dialog/capcut_base_clean.mp4",
        KIT_ROOT / "pattern_B_natural_dialog/capcut_base_with_zoom.mp4",
        KIT_ROOT / "pattern_B_natural_dialog/preview_completed_with_subs.mp4",
    ]
    for mp4 in mp4s_to_compress:
        if mp4.exists():
            recompress_ultra_light(mp4)
            print(f"軽量化完了: {mp4.relative_to(KIT_ROOT)} -> {mp4.stat().st_size / (1024*1024):.2f} MB")

    # Sync root files with ultra-light Pattern B
    p_b = KIT_ROOT / "pattern_B_natural_dialog"
    shutil.copy2(p_b / "capcut_base_with_zoom.mp4", Path("capcut_base_penny_freestyle.mp4"))
    shutil.copy2(p_b / "audio_stems/track_full_narration_only.wav", Path("track_narration.wav"))
    shutil.copy2(p_b / "audio_stems/track_full_original_100pct.wav", Path("track_original.wav"))
    shutil.copy2(p_b / "preview_completed_with_subs.mp4", Path("output_penny_freestyle_v3.mp4"))

    # 3. Generate CapCut projects (including updating 1126 itself + Penny_B + Penny_A) with Timelines/<UUID> synced!
    config = json.loads(Path("script_config.json").read_text(encoding="utf-8"))

    # Remove old Japanese-named folders if present
    for old_jp in ["Penny_B_34s_セリフ完走版", "Penny_A_32s_台本厳守版"]:
        old_p = CAPCUT_DRAFT_ROOT / old_jp
        if old_p.exists():
            shutil.rmtree(old_p)

    entries = []
    # Update 1126 directly (keeps original draft_id 0C8912F1-FB00-4c87-942A-3AFB574038C9 and root paths)
    e_1126 = create_draft_for_pattern(
        "1126",
        "0C8912F1-FB00-4c87-942A-3AFB574038C9",
        "pattern_B_natural_dialog",
        config["patterns"]["pattern_B_natural_dialog"],
        config,
        BACKUP_1126,
        use_root_media_paths=True
    )
    entries.append(e_1126)

    e_b = create_draft_for_pattern(
        "Penny_B_34s",
        "257CFA47-2D11-47b9-B5B9-B67DE56786DF",
        "pattern_B_natural_dialog",
        config["patterns"]["pattern_B_natural_dialog"],
        config,
        BACKUP_1126,
        use_root_media_paths=True
    )
    entries.append(e_b)

    e_a = create_draft_for_pattern(
        "Penny_A_32s",
        "4FC038B3-DEFB-4e0d-B982-7069030D0A7D",
        "pattern_A_strict_32s",
        config["patterns"]["pattern_A_strict_32s"],
        config,
        BACKUP_1126,
        use_root_media_paths=False
    )
    entries.append(e_a)

    root_meta_path = CAPCUT_DRAFT_ROOT / "root_meta_info.json"
    root_meta = json.loads(root_meta_path.read_text(encoding="utf-8"))
    root_meta["all_draft_store"] = entries
    root_meta["draft_ids"] = len(entries)
    root_meta_path.write_text(json.dumps(root_meta, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("全CapCutプロジェクト（1126 / Penny_B / Penny_A）のTimelines同期＆軽量化更新完了")


if __name__ == "__main__":
    main()
