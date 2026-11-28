import asyncio
import copy
import json
import shutil
import subprocess
import time
import uuid
import edge_tts
from pathlib import Path

WORK_DIR = Path("temp_final_7blocks")
WORK_DIR.mkdir(exist_ok=True)

CAPCUT_DRAFT_ROOT = Path(r"C:\Users\RD\AppData\Local\CapCut\User Data\Projects\com.lveditor.draft")
BACKUP_1126 = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\assets\1126_original_backup")
TIMELINE_UUID = "17723C42-357E-4144-B9A5-C85BA6D62F1B"

VIDEO_ENCODE_ARGS = [
    "-c:v", "libx264", "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p",
    "-preset", "fast", "-crf", "26", "-maxrate", "1600k", "-bufsize", "3200k",
    "-r", "30", "-g", "30", "-sc_threshold", "0",
    "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
    "-movflags", "+faststart"
]

COLOR_MAP = {
    "white": ([1.0, 1.0, 1.0], "#ffffff"),
    "yellow": ([1.0, 0.902, 0.0], "#ffe600"),
    "red": ([1.0, 0.165, 0.165], "#ff2a2a"),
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


def create_ass_subtitle(config: dict, telop_events: list, final_total_dur: float, ass_path: Path):
    # ルール3準拠: 白文字＋太い黒境界線＋不透明度65%黒背景帯＋キーワード黄色(#FFE600)/赤(#FF2A2A)＋0.1秒ポップアップ/0.15秒バウンスイン
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TopTitle1,Yu Gothic UI,62,&H00FFFFFF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,7,2,8,40,40,165,1
Style: TopTitle2,Yu Gothic UI,72,&H0000E6FF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,8,3,8,40,40,245,1
Style: MainPop,Yu Gothic UI,60,&H00FFFFFF,&H000000FF,&H59000000,&H59000000,-1,0,0,0,100,100,0,0,3,16,0,2,50,50,490,1
Style: EmphasisBounce,Yu Gothic UI,64,&H00FFFFFF,&H000000FF,&H59000000,&H59000000,-1,0,0,0,100,100,0,0,3,18,0,2,50,50,490,1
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
    for item in telop_events:
        style_name = "EmphasisBounce" if item["anim_type"] == "emphasis_bounce" else "MainPop"
        events.append(
            f"Dialogue: 3,{fmt_ass(item['start'])},{fmt_ass(item['end'])},{style_name},,0,0,0,,{item['ass_text']}"
        )

    ass_path.write_text(header + "\n".join(events), encoding="utf-8")


def build_rich_styles(text_str: str, highlights: list, font_path: str, font_res_id: str, font_size: float, default_color_key: str = "white", border_width: float = 0.09) -> list:
    """
    1つのテロップ内で通常文字は白(#FFFFFF)＋太黒縁、キーワード部分だけを黄色(#FFE600)または赤(#FF2A2A)に部分色変えするstyles配列を生成
    """
    n = len(text_str)
    char_colors = [default_color_key] * n
    for hl in highlights:
        w = hl["word"]
        c_key = hl["color"]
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
        style_entry = {
            "fill": {
                "content": {
                    "render_type": "solid",
                    "solid": {"color": rgb}
                }
            },
            "font": {
                "path": font_path,
                "id": font_res_id
            },
            "size": font_size,
            "useLetterColor": True,
            "range": [r_start, r_end]
        }
        if border_width > 0:
            style_entry["strokes"] = [
                {
                    "content": {
                        "render_type": "solid",
                        "solid": {"alpha": 1.0, "color": [0.0, 0.0, 0.0]}
                    },
                    "width": border_width
                }
            ]
        styles.append(style_entry)
    return styles


def build_text_material(
    base_text_tmpl: dict,
    text_str: str,
    highlights: list = None,
    font_size: float = 10.5,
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
    # 独立テキスト（1個動かしても他が連動しない）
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

    content_obj = {
        "text": text_str,
        "styles": styles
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


def register_new_capcut_project(config: dict, out_dir: Path):
    draft_name = config["project_name"]
    draft_id = "8A1F9C20-5E3B-4d1a-9C77-1E2F3A4B5C6D"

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
    # ① 通常テロップ用トラック（0.1秒ポップアップ対象・12枚）
    track_text_normal_pop = {"id": "95131300-BCEE-4d92-BFFC-D7229502C4EC", "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    # ② 強調・マイクロフック用トラック（0.15秒バウンスイン対象・2枚）
    track_text_emphasis_bounce = {"id": new_uuid_upper(), "type": "text", "flag": 0, "attribute": 0, "name": "", "is_default_name": True, "segments": []}
    # ③ 常時表示オーバーレイ用トラック（アニメーションなし・3トラック）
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

    for seg in config["segments"]:
        seg_dur_us = int(round((seg["src_end"] - seg["src_start"]) * 1_000_000))

        # 1. 映像セグメント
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

        # 2. ナレーション＋SE音声セグメント (ブロック 1・3・5・7)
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

        # 3. 元動画音声セグメント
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
        orig_seg["track_render_index"] = 7
        track_audio_orig["segments"].append(orig_seg)

        # 4. 1.2s〜3.2s分割・部分色変え・黒背景帯(65%不透明度/角丸15)テロップ配置
        for t_item in seg.get("telops", []):
            t_start_us = cursor_us + int(round(t_item["rel_start"] * 1_000_000))
            t_end_us = min(cursor_us + seg_dur_us, cursor_us + int(round(t_item["rel_end"] * 1_000_000)))
            t_dur_us = max(100_000, t_end_us - t_start_us)
            is_emphasis = (t_item.get("anim_type") == "emphasis_bounce")

            t_mat = build_text_material(
                base_txt_mat,
                t_item["text"],
                highlights=t_item.get("highlights", []),
                font_size=11.0 if is_emphasis else 10.5,
                default_color_key="white",
                bg_color="#000000",
                bg_alpha=0.65,
                bg_style=1,
                bg_round_radius=0.15,
                border_width=0.09,
                border_color="#000000"
            )
            if is_emphasis:
                add_text_segment(track_text_emphasis_bounce, t_mat, t_start_us, t_dur_us, 0.0, -0.25, 14050, 2)
            else:
                add_text_segment(track_text_normal_pop, t_mat, t_start_us, t_dur_us, 0.0, -0.28, 14000, 1)

        cursor_us += seg_dur_us

    # ③ 上部2段固定タイトル＆左下クレジット（アニメーションなし・0:00〜最後まで固定）
    top1_mat = build_text_material(
        base_txt_mat,
        config["top_title_line1"],
        highlights=[],
        font_size=11.0,
        default_color_key="white",
        bg_color="#000000",
        bg_alpha=0.65,
        bg_style=1,
        bg_round_radius=0.15,
        border_width=0.09
    )
    add_text_segment(track_text_top1, top1_mat, 0, cursor_us, 0.0, 0.74, 14100, 3)

    top2_mat = build_text_material(
        base_txt_mat,
        config["top_title_line2"],
        highlights=[{"word": config["top_title_line2"], "color": "yellow"}],
        font_size=12.0,
        default_color_key="yellow",
        bg_color="#000000",
        bg_alpha=0.65,
        bg_style=1,
        bg_round_radius=0.15,
        border_width=0.10
    )
    add_text_segment(track_text_top2, top2_mat, 0, cursor_us, 0.0, 0.61, 14200, 4)

    credit_mat = build_text_material(
        base_txt_mat,
        config["credit_text"],
        highlights=[],
        font_size=6.5,
        default_color_key="white",
        bg_color="#000000",
        bg_alpha=0.0,
        bg_style=0,
        bg_round_radius=0.0,
        border_width=0.06
    )
    add_text_segment(track_text_credit, credit_mat, 0, cursor_us, -0.52, -0.46, 14300, 5)

    dc["duration"] = cursor_us
    dc["tracks"] = [
        track_video,
        track_text_normal_pop,
        track_text_emphasis_bounce,
        track_text_top1,
        track_text_top2,
        track_text_credit,
        track_audio_nar,
        track_audio_orig,
    ]

    target_draft_dir = CAPCUT_DRAFT_ROOT / draft_name
    if target_draft_dir.exists():
        shutil.rmtree(target_draft_dir)
    shutil.copytree(tmpl_dir, target_draft_dir)

    locked_file = target_draft_dir / ".locked"
    if locked_file.exists():
        locked_file.unlink()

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

    local_proj_copy = out_dir / "capcut_project" / draft_name
    if local_proj_copy.exists():
        shutil.rmtree(local_proj_copy)
    local_proj_copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(target_draft_dir, local_proj_copy)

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
    print(f"CapCutプロジェクト更新完了: {draft_name} (テロップ14枚・部分色変え・黒背景帯65%適用済み)")


async def main():
    config = json.loads(Path("script_config_final.json").read_text(encoding="utf-8"))
    out_dir = Path(config["output_dir"])
    subs_dir = out_dir / "subtitles_capcut"
    subs_dir.mkdir(parents=True, exist_ok=True)

    merged_fx_mp4 = out_dir / config["output_base_video"]
    preview_sub_mp4 = out_dir / config["output_preview_video"]

    srt_all, srt_normal, srt_emphasis = [], [], []
    ass_telops = []
    cursor = 0.0

    for seg in config["segments"]:
        clip_dur = round(seg["src_end"] - seg["src_start"], 3)
        for t_item in seg.get("telops", []):
            t_start = cursor + t_item["rel_start"]
            t_end = min(cursor + clip_dur, cursor + t_item["rel_end"])
            entry = {
                "start": t_start,
                "end": t_end,
                "text": t_item["text"],
                "ass_text": t_item["ass_text"],
                "anim_type": t_item.get("anim_type", "normal_popup")
            }
            srt_all.append(entry)
            ass_telops.append(entry)
            if entry["anim_type"] == "emphasis_bounce":
                srt_emphasis.append(entry)
            else:
                srt_normal.append(entry)
        cursor += clip_dur

    write_srt(srt_all, subs_dir / "penny_final_all_subtitles.srt")
    write_srt(srt_normal, subs_dir / "penny_final_normal_popup_telops.srt")
    write_srt(srt_emphasis, subs_dir / "penny_final_emphasis_bounce_telops.srt")

    total_dur = get_duration(merged_fx_mp4)
    ass_path = WORK_DIR / "penny_final.ass"
    create_ass_subtitle(config, ass_telops, total_dur, ass_path)

    subprocess.run([
        "ffmpeg", "-y", "-i", str(merged_fx_mp4),
        "-vf", f"ass={ass_path.as_posix()}",
        *VIDEO_ENCODE_ARGS, str(preview_sub_mp4)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    register_new_capcut_project(config, out_dir)


if __name__ == "__main__":
    asyncio.run(main())
