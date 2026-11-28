"""タイムアタック型パイプラインの純粋ロジック単体テスト."""
from __future__ import annotations

from modules import uploader
from pipelines.time_attack_engine import (
    _allocate_setup_frames,
    _build_ta_ass,
    _compute_canvas_geometry,
    normalize_for_tts,
    snap_drop_bounds_from_words,
    split_narration_chunks,
)
from pipelines.time_attack_script import (
    check_title_drop_consistency,
    find_ng_words_in_time_attack,
    has_intro_fluff,
    has_valid_trigger_ending,
    validate_and_normalize_time_attack_script,
)


def test_trigger_ending_and_ng_words() -> None:
    assert has_valid_trigger_ending("ライブ前に楽屋で起きた異常事態。その瞬間…")
    assert has_valid_trigger_ending("スタジオの空気が一気に凍りついた、その結果。")
    assert not has_valid_trigger_ending("とても面白かったと話していました。")

    bad_script = {
        "header_title": {"line1_yellow": "エミネム衝撃の過去", "line2_red": "放送禁止の理由"},
        "narration_phase": {"text": "ヤバすぎる発言をした。その瞬間…"},
        "drop_captions_yellow": [{"offset_sec": 1.0, "duration_sec": 2.0, "text": "まさに神"}],
    }
    found = find_ng_words_in_time_attack(bad_script)
    assert "衝撃の" in found
    assert "ヤバすぎる" in found
    assert "まさに" in found


def test_validate_and_normalize_script_constraints() -> None:
    raw = {
        "video_id": "abc123",
        "source_credit": "",
        "header_title": {
            "line1_yellow": "自分の歌詞を忘れた天才",
            "line2_red": "本番直前に取った行動",
        },
        "timeline": {
            "setup_clips": [{"start": 10.0, "end": 15.0}, {"start": 20.0, "end": 26.0}],
            "drop_clip": {"start": 30.0, "end": 37.5, "mute_caption_first_sec": 0.4},
        },
        "narration_phase": {
            "text": "ライブ本番の直前、楽屋で印刷された自分の歌詞カードを必死に暗記するリル・ウェイン。普段は紙に一切書かない男に何が起きたのか。その結果…",
            "chunks": [
                "ライブ本番の直前、",
                "楽屋で印刷された",
                "自分の歌詞カードを",
                "必死に暗記する",
                "リル・ウェイン。",
                "普段は紙に一切書かない男に",
                "何が起きたのか。",
                "その結果…"
            ],
            "target_duration_sec": 12.0,
            "bgm_track": "tense_minimal_01.mp3",
            "bgm_volume_db": -18,
        },
        "drop_captions_yellow": [
            {"offset_sec": 0.2, "duration_sec": 2.0, "text": "歌詞を全部忘れた"},
            {"offset_sec": 2.5, "duration_sec": 8.0, "text": "今暗記してる最中だ"},
        ],
        "has_embedded_subs": True,
    }
    norm, errs = validate_and_normalize_time_attack_script(
        raw,
        video_id="T_o6BmTb48A",
        source_credit="GQ",
        video_duration=240.0,
        ta_cfg={
            "setup_min_sec": 10.0,
            "setup_max_sec": 18.0,
            "drop_min_sec": 5.0,
            "drop_max_sec": 10.0,
            "mute_caption_first_sec": 1.0,
        },
    )
    assert errs == []
    assert norm["source_credit"] == "GQ"
    assert norm["timeline"]["drop_clip"]["mute_caption_first_sec"] >= 1.0
    # offset_sec は mute_caption_first_sec(1.0s) 未満にならないよう補正される
    assert norm["drop_captions_yellow"][0]["offset_sec"] == 1.0
    # 末尾は drop_clip 尺 (7.5s) を超えないようトリムされる
    last_cap = norm["drop_captions_yellow"][-1]
    assert last_cap["offset_sec"] + last_cap["duration_sec"] <= 7.5 + 1e-6


def test_frame_allocation_and_ass_generation() -> None:
    frames = _allocate_setup_frames([{"start": 0.0, "end": 4.2}, {"start": 10.0, "end": 16.5}], 331)
    assert sum(frames) == 331
    assert all(f >= 1 for f in frames)

    fg_w, fg_h, lx, ty, by = _compute_canvas_geometry(1280, 720)
    assert (fg_w, fg_h) == (1080, 608)
    assert lx == 0 and ty == 656 and by == 1264

    chunks = split_narration_chunks("自分の歌詞を書かない男が本番直前に見せた行動。その瞬間…", max_chars=13)
    assert len(chunks) >= 2

    ass_str = _build_ta_ass(
        source_credit="GQ",
        header_l1="歌詞を書かない男の秘密",
        header_l2="楽屋で起きたまさかの行動",
        narrator_events=[(0.0, 5.0, "自分の歌詞を書かない男"), (5.0, 10.0, "その瞬間…")],
        drop_events=[(11.0, 14.0, "今まさに暗記中だ")],
        total_duration=17.5,
        left_x=lx,
        top_y=ty,
        bottom_y=by,
    )
    assert "Style: Narrator,Keifont" in ass_str
    assert "Style: Original,Keifont" in ass_str
    assert "Style: HeaderYellow" in ass_str
    assert "Style: HeaderRed" in ass_str
    assert "引用元：GQ" in ass_str


def test_uploader_clip_type_label() -> None:
    assert uploader.clip_type_label("time_attack") == "タイムアタック"
    assert uploader.clip_type_label("explainer") == "解説"
    assert uploader.clip_type_label("single") == "単発"


def test_render_ta_video_segment_with_embedded_subs_boxblur(tmp_path) -> None:
    import subprocess
    from modules.config import ffmpeg_bin, load_settings
    from pipelines.time_attack_engine import _render_ta_video_segment

    cfg = load_settings()
    ff = ffmpeg_bin(cfg)
    src = tmp_path / "dummy_src.mp4"
    out = tmp_path / "out_blur.mp4"
    subprocess.run(
        [
            ff, "-y", "-v", "error", "-f", "lavfi",
            "-i", "testsrc=size=1280x720:rate=30:duration=2.0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src),
        ],
        check=True,
    )
    _render_ta_video_segment(
        ff, src, 0.0, 1.0, 30, out,
        fg_w=1080, fg_h=608,
        has_embedded_subs=True,
        blur_cfg=cfg["time_attack"]["blur_sub_region"],
        src_total_dur=2.0,
    )
    assert out.exists() and out.stat().st_size > 1000
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,nb_frames", "-of", "json", str(out)],
        capture_output=True, text=True, check=True,
    )
    import json
    st = json.loads(probe.stdout)["streams"][0]
    assert int(st["width"]) == 1080
    assert int(st["height"]) == 1920
    assert int(st["nb_frames"]) == 30


def test_normalize_for_tts_removes_nakaguro_and_symbols() -> None:
    assert normalize_for_tts("リル・ウェイン。") == "リルウェイン"
    assert normalize_for_tts("「100万曲書いた？」と") == "100万曲書いたと"
    assert normalize_for_tts("カニエ・ウェスト…その瞬間") == "カニエウェストその瞬間"
    assert normalize_for_tts("Lil Wayneが") == "リルウェインが"


def test_intro_fluff_and_title_consistency_checks() -> None:
    assert has_intro_fluff("数多くのヒット曲を生み出し、世界中を熱狂させた") == "数多くの"
    assert has_intro_fluff("「100万曲書いた？」と聞かれたリル・ウェイン。") is None

    # タイトルが「理由」を求めているのに直後に本論の理由がはみ出しているケースを検出
    segs = [
        {"start": 154.0, "end": 158.0, "text": "That's not true because I don't write."},
        {"start": 158.0, "end": 160.0, "text": "You don't write."},
        {"start": 160.0, "end": 164.0, "text": "I just go in there and what I was feeling that day is how it goes."},
    ]
    err = check_title_drop_consistency(
        {"line1_yellow": "歌詞を書かない天才", "line2_red": "１曲も書かない理由"},
        [{"offset_sec": 1.2, "duration_sec": 2.0, "text": "歌詞は書かない"}],
        153.0,
        160.0,
        segments=segs,
    )
    assert err is not None

    # 理由まで含む区間なら整合 OK
    ok_err = check_title_drop_consistency(
        {"line1_yellow": "歌詞を書かない天才", "line2_red": "１曲も書かない理由"},
        [{"offset_sec": 1.2, "duration_sec": 2.0, "text": "その日の感情で録るだけさ"}],
        154.5,
        164.0,
        segments=segs,
    )
    assert ok_err is None


def test_snap_drop_bounds_from_words_avoids_incomplete_cut() -> None:
    # 末尾に「You don't」が言いかけで混入しているケース（159.4で切らず、手前157.8で切る）
    words = [
        {"start": 154.2, "end": 154.6, "word": "That's"},
        {"start": 154.6, "end": 154.9, "word": "not"},
        {"start": 154.9, "end": 155.3, "word": "true"},
        {"start": 155.3, "end": 155.8, "word": "because"},
        {"start": 155.8, "end": 156.0, "word": "I"},
        {"start": 156.0, "end": 156.4, "word": "don't"},
        {"start": 156.4, "end": 157.8, "word": "write."},
        {"start": 158.8, "end": 159.1, "word": "You"},
        {"start": 159.1, "end": 159.5, "word": "don't"},
        # 次単語がまだ続いていて途中切れ（文末記号なし・直後ギャップも小さい）
        {"start": 159.55, "end": 160.1, "word": "write?"},
    ]
    # min_dur=5.0 の場合、[154.12 .. 159.5] だと「You don't」で切らず「write?」まで伸びて完結
    st, en = snap_drop_bounds_from_words(words, 154.2, 159.4, min_dur=5.0, max_dur=10.0)
    assert en >= 160.1

    # 言いかけ自体が文末に至らない（153.0スタートで159.4カット、手前に完結文157.8+0.08>=157.88があり、5s以上を満たす）
    words_incomplete_tail = words[:7] + [
        {"start": 158.9, "end": 159.2, "word": "You"},
        {"start": 159.2, "end": 159.5, "word": "don't—"},
    ]
    st2, en2 = snap_drop_bounds_from_words(words_incomplete_tail, 152.5, 159.4, min_dur=5.0, max_dur=10.0)
    assert 157.8 <= en2 <= 158.2
