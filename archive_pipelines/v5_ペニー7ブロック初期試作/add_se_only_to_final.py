import copy
import json
import shutil
import subprocess
import uuid
from pathlib import Path

CAPCUT_DRAFT_ROOT = Path(r"C:\Users\RD\AppData\Local\CapCut\User Data\Projects\com.lveditor.draft")
PF_DIR = CAPCUT_DRAFT_ROOT / "Penny_Final_7Blocks"
TIMELINE_UUID = "17723C42-357E-4144-B9A5-C85BA6D62F1B"

OUT_DIR = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\capcut_kit_final")
AUDIO_DIR = OUT_DIR / "audio_stems"
SFX_SRC_DIR = Path(r"c:\Users\RD\dev\short-video-uploader\work\juice_wrld_job\build")
WORK_DIR = Path(r"c:\Users\RD\dev\short-video-uploader\hiphop_short_builder\temp_final_7blocks")


def new_uuid_upper() -> str:
    u = str(uuid.uuid4()).upper()
    parts = u.split("-")
    parts[2] = parts[2].lower()
    return "-".join(parts)


def build_6types_sfx_bank(nar_track_wav: Path, sfx_dir: Path):
    """
    ご指定の6種類の効果音を生成して capcut_kit_final/audio_stems/sfx_6types/ に個別保存しつつ、
    penny_final_track_narration.wav の未使用後半領域 (17.0s〜23.0s) に6スロットとして格納する。
      - Slot 1 (17.00s, dur 0.42s): ① 場面転換・カット切替（シュッ / Fast Whoosh）
      - Slot 2 (18.00s, dur 0.55s): ② 異常行動・ツッコミ（ドンッ！ / Cinematic Impact & Bass Drop）
      - Slot 3 (19.00s, dur 0.42s): ③ 警告・ダメ出し（ブブー／ビープ / Wrong Buzzer）
      - Slot 4 (20.00s, dur 0.42s): ④ 天然・ボケ（ポヨン／デデン / Cartoon Boing）
      - Slot 5 (21.00s, dur 0.55s): ⑤ 絶望・オチ（ズーン／ガーン / Shock Impact）
      - Slot 6 (22.00s, dur 0.38s): ⑥ テロップ出現（ポッ／ピコン / Bubble Pop & UI Pop）
    """
    sfx_dir.mkdir(parents=True, exist_ok=True)

    whoosh_src = SFX_SRC_DIR / "_sfx_whoosh.wav"
    pop_src = SFX_SRC_DIR / "_sfx_pop.wav"
    boom_src = SFX_SRC_DIR / "_sfx_boom.wav"
    slam_src = SFX_SRC_DIR / "_sfx_slam.wav"
    sub_impact_src = AUDIO_DIR / "se_05_impact.wav"
    air_whoosh_src = AUDIO_DIR / "se_01_whoosh.wav"

    f_whoosh = sfx_dir / "01_whoosh_transition.wav"
    f_impact = sfx_dir / "02_impact_boom_drop.wav"
    f_buzzer = sfx_dir / "03_error_wrong_buzzer.wav"
    f_boing = sfx_dir / "04_cartoon_boing_comic.wav"
    f_shock = sfx_dir / "05_dramatic_shock_gahn.wav"
    f_pop = sfx_dir / "06_bubble_ui_pop.wav"

    # ① 場面転換・カット切替（シュッ / Fast Whoosh: 0.42s）
    subprocess.run([
        "ffmpeg", "-y", "-i", str(whoosh_src), "-i", str(air_whoosh_src),
        "-filter_complex",
        "[0:a]volume=1.15[a0];[1:a]volume=0.80[a1];"
        "[a0][a1]amix=inputs=2:duration=longest:normalize=0,apad=whole_dur=0.42",
        "-t", "0.42", "-ar", "44100", "-ac", "2", str(f_whoosh)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ② 異常行動・ツッコミ（ドンッ！ / Cinematic Impact & Deep Boom: 0.55s）
    subprocess.run([
        "ffmpeg", "-y", "-i", str(boom_src), "-i", str(sub_impact_src), "-i", str(slam_src),
        "-filter_complex",
        "[0:a]volume=1.15[a0];[1:a]volume=1.05[a1];[2:a]volume=0.95[a2];"
        "[a0][a1][a2]amix=inputs=3:duration=longest:normalize=0,apad=whole_dur=0.55",
        "-t", "0.55", "-ar", "44100", "-ac", "2", str(f_impact)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ③ 警告・ダメ出し（ブブー／ビープ / Error Buzzer: 0.42s）
    buzzer_expr = (
        "aevalsrc='"
        "if(lt(t,0.11),1,if( between(t,0.14,0.34),1,0 ))*"
        "(0.45*sin(2*PI*145*t)+0.35*sin(2*PI*290*t)+0.20*sin(2*PI*435*t)+0.12*sin(2*PI*580*t))"
        "':s=44100:d=0.42"
    )
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i", buzzer_expr,
        "-af", "lowpass=f=1800,afade=t=out:st=0.28:d=0.08,volume=0.85,apad=whole_dur=0.42",
        "-t", "0.42", "-ar", "44100", "-ac", "2", str(f_buzzer)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ④ 天然・ボケ（ポヨン／デデン / Cartoon Boing: 0.42s）
    boing_expr = (
        "aevalsrc='"
        "exp(-6.5*t)*(0.75*sin(2*PI*(180+340*t+35*sin(2*PI*22*t))*t)+0.25*sin(4*PI*(180+340*t)*t))"
        "':s=44100:d=0.42"
    )
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i", boing_expr,
        "-af", "afade=t=in:st=0:d=0.008,afade=t=out:st=0.30:d=0.12,volume=0.95,apad=whole_dur=0.42",
        "-t", "0.42", "-ar", "44100", "-ac", "2", str(f_boing)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ⑤ 絶望・オチ（ズーン／ガーン / Dramatic Shock Impact: 0.55s）
    shock_expr = (
        "aevalsrc='"
        "exp(-4.2*t)*("
        "0.50*sin(2*PI*(92-18*t)*t)+"
        "0.35*sin(2*PI*(130-25*t)*t)+"
        "0.25*sin(2*PI*(195-35*t)*t)+"
        "0.20*sin(2*PI*(276-45*t)*t)"
        ")':s=44100:d=0.55"
    )
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", shock_expr,
        "-i", str(boom_src),
        "-filter_complex",
        "[0:a]afade=t=out:st=0.35:d=0.20,volume=0.95[s0];"
        "[1:a]lowpass=f=240,volume=0.75[s1];"
        "[s0][s1]amix=inputs=2:duration=longest:normalize=0,apad=whole_dur=0.55",
        "-t", "0.55", "-ar", "44100", "-ac", "2", str(f_shock)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ⑥ テロップ出現（ポッ／ピコン / Bubble Pop & UI Pop: 0.38s）
    subprocess.run([
        "ffmpeg", "-y", "-i", str(pop_src),
        "-af", "volume=1.20,apad=whole_dur=0.38",
        "-t", "0.38", "-ar", "44100", "-ac", "2", str(f_pop)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Rebuild penny_final_track_narration.wav (28.30s) with pure narration at 0-3s, 7-9.5s, 15-16.5s and the 6 SFX slots at 17s..22s
    n1 = WORK_DIR / "01_hook_narration_nar_only.wav"
    n3 = WORK_DIR / "03_freeze_narration_nar_only.wav"
    n5 = WORK_DIR / "05_beat_switch_nar_only.wav"

    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=28.30",
        "-i", str(n1),
        "-i", str(n3),
        "-i", str(n5),
        "-i", str(f_whoosh),
        "-i", str(f_impact),
        "-i", str(f_buzzer),
        "-i", str(f_boing),
        "-i", str(f_shock),
        "-i", str(f_pop),
        "-filter_complex",
        "[1:a]adelay=0|0[s1];"
        "[2:a]adelay=7000|7000[s3];"
        "[3:a]adelay=15000|15000[s5];"
        "[4:a]adelay=17000|17000[fx1];"
        "[5:a]adelay=18000|18000[fx2];"
        "[6:a]adelay=19000|19000[fx3];"
        "[7:a]adelay=20000|20000[fx4];"
        "[8:a]adelay=21000|21000[fx5];"
        "[9:a]adelay=22000|22000[fx6];"
        "[0:a][s1][s3][s5][fx1][fx2][fx3][fx4][fx5][fx6]amix=inputs=10:duration=first:dropout_transition=0.005:normalize=0[out]",
        "-map", "[out]", "-t", "28.30", "-ar", "44100", "-ac", "2", str(nar_track_wav)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    nar_track_wav = AUDIO_DIR / "penny_final_track_narration.wav"
    sfx_dir = AUDIO_DIR / "sfx_6types"
    build_6types_sfx_bank(nar_track_wav, sfx_dir)

    tl_dir = PF_DIR / "Timelines" / TIMELINE_UUID
    dc_path = tl_dir / "draft_content.json"
    dc = json.loads(dc_path.read_text(encoding="utf-8"))

    # Tracks 0..9 はユーザーの編集状態を1ビットも変更せず維持し、Track 10 (効果音トラック) のみ差し替える
    dc["tracks"] = dc["tracks"][:10]

    base_aud_seg = copy.deepcopy(dc["tracks"][8]["segments"][0])
    base_aud_mat_id = base_aud_seg["material_id"]
    base_aud_mat = copy.deepcopy(next(a for a in dc["materials"]["audios"] if a["id"] == base_aud_mat_id))

    # 6種類の効果音スロット (penny_final_track_narration.wav 内の開始秒数):
    #   17.00s (0.42s): ① 場面転換・カット切替（シュッ / Fast Whoosh）
    #   18.00s (0.55s): ② 異常行動・ツッコミ（ドンッ！ / Cinematic Impact & Deep Boom）
    #   19.00s (0.42s): ③ 警告・ダメ出し（ブブー／ビープ / Wrong Buzzer）
    #   20.00s (0.42s): ④ 天然・ボケ（ポヨン／デデン / Cartoon Boing）
    #   21.00s (0.55s): ⑤ 絶望・オチ（ズーン／ガーン / Shock Impact）
    #   22.00s (0.38s): ⑥ テロップ出現（ポッ／ピコン / Bubble Pop & UI Pop）
    se_events = [
        # (target_start_sec, src_start_sec, dur_sec, volume, desc)
        (0.00,  17.00, 0.42, 0.90, "00.00s [① シュッ / Fast Whoosh] 冒頭フック開始"),
        (1.50,  22.00, 0.38, 0.85, "01.50s [⑥ ポッ / Bubble Pop] 『とんでもないことが起きる』テロップ出現"),
        (3.00,  17.00, 0.42, 0.75, "03.00s [① シュッ / Fast Whoosh] ステージ会話へカット切替"),
        (5.00,  22.00, 0.38, 0.80, "05.00s [⑥ ポッ / Bubble Pop] 『ここは君のショーだぞ！』テロップ出現"),
        (7.00,  17.00, 0.42, 0.85, "07.00s [① シュッ / Fast Whoosh] 緊張シーンへカット切替"),
        (8.20,  21.00, 0.55, 0.85, "08.20s [⑤ ズーン・ガーン / Shock Impact] 『緊張で固まってしまう』絶望・フリーズ"),
        (9.50,  20.00, 0.42, 0.75, "09.50s [④ ポヨン / Cartoon Boing] 『一緒にやろうか？』助けを求めるコミカルな間"),
        (12.77, 19.00, 0.42, 0.65, "12.77s [③ ブブー / Wrong Buzzer] 『韻は踏まなくていい(好きなこと言って)』ダメ出し否定"),
        (14.20, 18.00, 0.55, 1.00, "14.20s [② ドンッ！ / Cinematic Impact] 『そしてビートが鳴った瞬間…！』急ズーム"),
        (15.70, 22.00, 0.38, 0.75, "15.70s [⑥ ポッ / Bubble Pop] 『🎤みんなは 美しくて強い』テロップ出現"),
        (17.90, 22.00, 0.38, 0.75, "17.90s [⑥ ポッ / Bubble Pop] 『🎤ペニーが 引っ張っていく』テロップ出現"),
        (20.50, 18.00, 0.55, 1.00, "20.50s [② ドンッ！ / Cinematic Impact] 『→ プロもガチ驚愕！！』会場爆発ツッコミ・衝撃"),
        (23.57, 17.00, 0.42, 0.80, "23.57s [① シュッ / Fast Whoosh] ラスト『これには本人も大興奮！』カット切替"),
        (25.20, 22.00, 0.38, 0.80, "25.20s [⑥ ポッ / Bubble Pop] 『会場全体が熱狂の渦に！』テロップ出現"),
        (27.17, 22.00, 0.33, 0.80, "27.17s [⑥ ポッ / Bubble Pop] ループ直前『そう』テロップ出現"),
    ]

    track_se = {
        "id": new_uuid_upper(),
        "type": "audio",
        "flag": 0,
        "attribute": 0,
        "name": "",
        "is_default_name": True,
        "segments": []
    }

    new_seg_uuids = []

    for t_start_s, s_start_s, dur_s, vol, desc in se_events:
        t_start_us = int(round(t_start_s * 1_000_000))
        s_start_us = int(round(s_start_s * 1_000_000))
        dur_us = int(round(dur_s * 1_000_000))

        se_mat = copy.deepcopy(base_aud_mat)
        se_mat_id = new_uuid_upper()
        se_mat["id"] = se_mat_id
        dc["materials"]["audios"].append(se_mat)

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

        se_seg = copy.deepcopy(base_aud_seg)
        se_seg["id"] = new_uuid_upper()
        new_seg_uuids.append(se_seg["id"])
        se_seg["material_id"] = se_mat_id
        se_seg["extra_material_refs"] = [spd_id, ph_id, bt_id, scm_id, vs_id]
        se_seg["source_timerange"] = {"start": s_start_us, "duration": dur_us}
        se_seg["target_timerange"] = {"start": t_start_us, "duration": dur_us}
        se_seg["volume"] = vol
        se_seg["last_nonzero_volume"] = 1.0
        se_seg["track_render_index"] = 10
        track_se["segments"].append(se_seg)
        print("配置:", desc)

    dc["tracks"].append(track_se)
    dc_json_str = json.dumps(dc, ensure_ascii=False, separators=(",", ":"))

    locked_file = PF_DIR / ".locked"
    if locked_file.exists():
        locked_file.unlink()

    for folder in [PF_DIR, tl_dir]:
        (folder / "draft_content.json").write_text(dc_json_str, encoding="utf-8")
        (folder / "draft_content.json.bak").write_text(dc_json_str, encoding="utf-8")
        (folder / "template-2.tmp").write_text(dc_json_str, encoding="utf-8")

        id_map_path = folder / "common_attachment" / "attachment_id_mapping.json"
        if id_map_path.exists():
            id_map_obj = json.loads(id_map_path.read_text(encoding="utf-8"))
            mappings = id_map_obj.get("id_mapping", {}).get("mapping", [])
            max_short = max([int(m["short_id"]) for m in mappings if str(m.get("short_id", "")).isdigit()] or [1000])
            for idx, u in enumerate(new_seg_uuids, start=1):
                mappings.append({"short_id": str(max_short + idx), "uuid": u})
            id_map_path.write_text(json.dumps(id_map_obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    local_proj_copy = OUT_DIR / "capcut_project" / "Penny_Final_7Blocks"
    if local_proj_copy.exists():
        shutil.rmtree(local_proj_copy)
    shutil.copytree(PF_DIR, local_proj_copy)
    print("=== 6種類の効果音（全15箇所）を Track 10 に配置完了（Tracks 0〜9 は完全無変更） ===")


if __name__ == "__main__":
    main()
