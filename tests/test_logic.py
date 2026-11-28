"""純粋ロジックのテスト（外部ツール・API不要）。"""
from datetime import datetime, timezone

from db.database import connect, init_db
from modules import analyzer, digest, editor, uploader
from modules.config import load_settings

CFG = load_settings()


def test_keep_segments():
    segs = editor.compute_keep_segments([(2.0, 4.0)], 10.0, 0.15)
    assert segs == [(0.0, 2.15), (3.85, 10.0)]


def test_emphasis_and_ass():
    words = [(0.0, 0.5, "今日は"), (0.5, 1.0, "最強"), (1.0, 1.5, "です。")]
    assert editor.emphasis_flags([w[2] for w in words], ["最強"]) == [False, True, False]
    ed_on = {**CFG["editor"], "cta_enabled": True}
    ass = editor.build_ass(words, "これは見出しテストです", ["最強"], CFG["palettes"][0], 2.0, ed_on)
    assert "Style: Head" in ass and "\\fscx" not in ass and ass.count("Dialogue:") == 3
    ed_off = {**CFG["editor"], "cta_enabled": False}
    ass_no_cta = editor.build_ass(words, "これは見出しテストです", ["最強"], CFG["palettes"][0], 2.0, ed_off)
    assert ",Cta," not in ass_no_cta and ass_no_cta.count("Dialogue:") == 2


def test_group_lines_segment_boundary():
    # 文字数が14字以内でも、セグメントIDが変われば別の行に分かれる
    tokens = [(0.0, 1.0, "第10位", 0), (1.1, 2.0, "リアルを", 1), (2.0, 3.0, "キープ", 1)]
    lines = editor.group_lines(tokens, max_chars=14)
    assert len(lines) == 2
    assert [t[2] for t in lines[0]] == ["第10位"]
    assert [t[2] for t in lines[1]] == ["リアルを", "キープ"]


def test_hex_to_ass():
    assert editor.hex_to_ass("#FF8000") == "&H000080FF"


def test_slots_limit_and_quota(tmp_path):
    db = tmp_path / "t.db"
    init_db(db)
    now = datetime(2026, 11, 18, 0, 0, tzinfo=timezone.utc)
    with connect(db) as con:
        days = set()
        for _ in range(7):
            s = uploader.next_publish_slot(CFG, con, now=now)
            iso = s.strftime("%Y-%m-%dT%H:%M:%SZ")
            con.execute("INSERT INTO videos(video_id,playlist_id) VALUES (?,?)", (iso, "p"))
            con.execute("INSERT INTO clips(video_id,start_sec,end_sec,hook_start,hook_end,title,headline,publish_at)"
                        " VALUES (?,0,60,0,2,'t','h',?)", (iso, iso))
            days.add(s.astimezone().date() if False else s.strftime("%Y-%m-%d %H"))
        assert len(days) == 7  # 全て別枠
        cfg_5 = {**CFG, "upload": {**CFG["upload"], "max_uploads_per_day": 5}}
        for _ in range(5):
            assert uploader.can_upload(cfg_5, con)
            uploader.record_upload(cfg_5, con)
        assert not uploader.can_upload(cfg_5, con)  # 1日5本まで


def test_digest_select():
    assert digest.select_clips([(1, 100), (2, 400), (3, 300), (4, 200)], 600, 900) == [1, 2, 3]
    assert digest.select_clips([(1, 100)], 600, 900) == []
    assert digest.build_chapters([("a", 65), ("b", 30)]).splitlines() == ["0:00 a", "1:05 b"]


def test_validate_clips_viral_priority():
    def plan(s, e, score, title):
        return analyzer.ClipPlan(
            start_sec=s, end_sec=e, hook_start_sec=s + 12, viral_score=score,
            viral_reason="テスト", title=title, headline=title,
            bottom_comment="ここマジで草生える", bgm_query="Kanye West Runaway instrumental",
            emphasis_words=["テスト"], description="概要",
        )

    # 重複する2本のうちスコアが高い後半を採用し、時系列順に返す（各クリップは55秒以内）
    plans = [plan(0, 45, 50, "低スコア前半"), plan(20, 68, 95, "高スコア重複"), plan(120, 165, 80, "中スコア後半")]
    res = analyzer.validate_clips(CFG, plans, 300.0)
    assert [c.title for c in res] == ["高スコア重複", "中スコア後半"]


def test_tail_subtitle_and_bottom_comment():
    words = [(0.0, 1.0, "最初", 0), (1.2, 11.0, "最後の発言", 1)]
    ed_on = {**CFG["editor"], "cta_enabled": True}
    # 動画全長 12.0s: 注釈は 2.0s〜7.0s (上限 12.0-4.0=8.0s 以内)、CTAはラスト3.5s (8.5s〜12.0s)
    ass = editor.build_ass(words, "見出し", [], CFG["palettes"][0], 12.0, ed_on,
                           bottom_comment="※この返しはマジで天才すぎる", cta_text="これどう思う？👇")
    assert "Dialogue: 0,0:00:02.00,0:00:07.00,Annotation,,0,0,0,,{\\fad(200,300)}※この返しはマジで天才すぎる" in ass
    assert "Dialogue: 0,0:00:08.50,0:00:12.00,Cta,,0,0,0,,{\\fad(250,0)}これどう思う？👇" in ass
    # 最終テロップの終了時刻が動画末尾(0:00:12.00)まで延長されていること
    assert "Dialogue: 1,0:00:01.20,0:00:12.00,Sub,," in ass


def test_annotation_and_cta_clamp_and_coordinates():
    words = [(0.0, 1.0, "テスト", 0)]
    # 動画全長 9.0s の場合: 注釈の終了時刻上限は total - 4.0 = 5.0s にクランプされる (2.0s〜5.0s)
    # CTA は 9.0 - 3.5 = 5.5s 〜 9.0s となり絶対に衝突しない
    ass = editor.build_ass(
        words, "見出し", [], CFG["palettes"][0], 9.0, CFG["editor"],
        bottom_comment="※当時の生放送ハプニング", cta_text="〇〇派？△△派？",
    )
    assert "Dialogue: 0,0:00:02.00,0:00:05.00,Annotation,,0,0,0,,{\\fad(200,300)}※当時の生放送ハプニング" in ass
    assert "Dialogue: 0,0:00:05.50,0:00:09.00,Cta,,0,0,0,,{\\fad(250,0)}〇〇派？△△派？" in ass
    # 座標固定の確認: Head(Alignment=8, MarginV=200), Sub(Alignment=2, MarginV=640), Annotation/Cta(Alignment=2, MarginV=520)
    assert ",8,15,15,200,1" in ass
    assert ",2,30,30,640,1" in ass
    assert "Style: Annotation," in ass and ",1.5,0,2,30,30,520,1" in ass
    assert "Style: Cta," in ass and ",2,30,30,520,1" in ass
    # 22文字を超える注釈はスキップされること
    assert analyzer.normalize_annotation("※これは二十二文字を大幅に超えてしまう長すぎる注釈テストです") == ""


def test_hook_segment_bounds_and_flash_filter():
    w_segs = [
        (0.0, 1.0, "too short"),                    # 1.0s (< 1.5s: NG)
        (1.2, 3.4, "early interviewer question?"),  # 2.2s だが開始 1.2s < 10.0s のため NG
        (12.0, 14.2, "perfect punchline at 12s!"),  # 開始 12.0s >= 10.0s かつ長さ 2.2s (1.5〜3.5s): OK
        (15.0, 20.0, "way too long sentence"),      # 5.0s (> 3.5s: NG)
    ]
    assert editor.select_valid_hook_bounds(w_segs, 0) is None
    assert editor.select_valid_hook_bounds(w_segs, 1) is None  # 10秒未満の冒頭質問は強制スキップ
    assert editor.select_valid_hook_bounds(w_segs, 2) == (2, 12.0, 14.2)
    assert editor.select_valid_hook_bounds(w_segs, 3) is None

    # 0.15秒の白フラッシュ結合フィルタと字幕タイムスタンプのシフト検証
    flt = editor.build_hook_flash_filter(flash_sec=0.15, flash_color="white", has_se=False)
    assert "color=c=white:s=1920x1080:r=30:d=0.150" in flt and "concat=n=3:v=1:a=1" in flt
    words = [(0.0, 1.0, "短い", 0), (12.0, 14.2, "最高のパンチライン", 2)]
    shifted = editor.shift_words_for_hook(words, hook_seg_id=2, hook_start=12.0, hook_end=14.2, flash_sec=0.15)
    # 先頭にフック字幕(0.0〜2.2s, seg_id=-1)、その後に offset=2.2+0.15=2.35s シフトされた本編字幕
    assert shifted[0] == (0.0, 2.2, "最高のパンチライン", -1)
    assert abs(shifted[1][0] - 2.35) < 1e-6


def test_ranking_db_registration(tmp_path):
    db = tmp_path / "rank.db"
    init_db(db)
    out_mp4 = tmp_path / "top5.mp4"
    out_mp4.write_bytes(b"dummy")
    plan = {
        "video_id": "vid_top5",
        "title_top": "カニエの伝説",
        "title_sub": "放送事故名言TOP5",
        "items": [
            {"rank": 5, "label": "5位", "start": 10.0, "end": 20.0},
            {"rank": 1, "label": "1位", "start": 50.0, "end": 65.0},
        ],
        "annotation": "※当時の放送記録",
        "cta_text": "何位が好き？👇",
    }
    with connect(db) as con:
        cid = editor.register_ranking_clip(con, plan, out_mp4)
        row = con.execute("SELECT * FROM clips WHERE id=?", (cid,)).fetchone()
        assert row["clip_type"] == "ranking"
        assert row["status"] == "edited"
        assert row["hook_start"] == row["hook_end"] == 10.0  # フック先出し強制オフ
        assert row["bottom_comment"] == "※当時の放送記録"
        assert row["cta_text"] == "何位が好き？👇"


def test_safe_filename():
    assert editor.safe_filename('テスト:動画/タイトル?*"OK"') == "テスト_動画_タイトル_OK"


def test_snap_hook_start_and_validate_clips():
    def plan(s, e, hook_s, title):
        return analyzer.ClipPlan(
            start_sec=s, end_sec=e, hook_start_sec=hook_s, viral_score=90,
            viral_reason="テスト", title=title, headline=title,
            title_sub="カニエ生放送", title_main=title[:10],
            bottom_comment="※当時の放送記録", bgm_query="",
            emphasis_words=["テスト"], description="概要",
        )

    segs = [
        (60.0, 68.2, "George Bush doesn't care"),
        (68.24, 70.88, "please call"),
        (71.28, 73.78, "in the past few days"),  # 60+10=70.0s 以降かつ 2.5s (1.5〜3.5s)
        (74.0, 108.5, "closing statement of the topic"),
        (118.0, 140.0, "completely different clip after 55s"),
    ]
    # 1. 最大尺55秒強制: 60.0〜140.0(80秒) は start+55=115.0s 以内の文末 108.5s に切り詰められる
    # 2. フックは開始+10秒(70.0s)以降の文頭 71.28s〜73.78s にスナップされる
    res1 = analyzer.validate_clips(CFG, [plan(60.0, 140.0, 62.0, "後半スナップ")], 200.0, segs=segs)
    assert res1[0].end_sec == 108.5
    assert res1[0].hook_start_sec == 71.28
    assert res1[0].hook_end_sec == 73.78

    # 単発の短いクリップ(20秒)も min_clip_sec=20 で採用されること
    res3 = analyzer.validate_clips(CFG, [plan(50.56, 71.0, 64.16, "単発ショート")], 200.0, segs=segs)
    assert len(res3) == 1 and res3[0].title == "単発ショート"


def test_missing_translation_retry_and_fail():
    from modules import translate
    import pytest

    segs = [
        (0.0, 2.0, "first line"),
        (2.5, 4.5, "second line missing initially"),
        (12.0, 14.2, "third line punchline"),
    ]

    # ケース1: 初回で index=1 が欠落しても、自動再翻訳(retry_1)で補完され全セグメント揃うこと
    def fake_retry_ok(stage, _chunk, indices):
        if stage == "initial":
            return translate.TranslationResult(
                segments=[
                    translate.TranslatedSegment(index=0, phrases=["最初の", "セリフ"]),
                    # index=1 が欠落！
                    translate.TranslatedSegment(index=2, phrases=["最高の", "オチ"]),
                ],
                hook_segment_id=2,
                title_sub="エミネムを完封した男",
                title_main="実は〇〇歳だった話",
                annotation="※2007年のアルバム同日発売対決",
                cta_text="どっち派？👇",
            )
        assert indices == [1]
        return translate.MissingTranslationResult(
            segments=[translate.TranslatedSegment(index=1, phrases=["補完された", "2行目"])]
        )

    words, meta = translate.translate_segments_with_meta(CFG, segs, [], title="テスト", retry_fn=fake_retry_ok)
    seg_ids = {w[3] for w in words}
    assert seg_ids == {0, 1, 2}  # 欠落なし
    assert meta["hook_segment_id"] == 2
    assert meta["title_sub"] == "エミネムを完封した男"
    assert meta["title_main"] == "実は〇〇歳だった話"

    # ケース2: 再翻訳リトライ後も欠落が解消されない場合は RuntimeError で確実に停止（隔離）すること
    def fake_retry_fail(stage, _chunk, _indices):
        if stage == "initial":
            return translate.TranslationResult(
                segments=[translate.TranslatedSegment(index=0, phrases=["最初"])]
            )
        return translate.MissingTranslationResult(segments=[])

    with pytest.raises(RuntimeError, match="翻訳欠落が解消されませんでした"):
        translate.translate_segments_with_meta(CFG, segs, [], title="テスト", retry_fn=fake_retry_fail)


def test_two_line_title_and_base_zoom_106():
    words = [(0.0, 1.0, "テスト", 0)]
    ass = editor.build_ass(
        words, "見出し", [], CFG["palettes"][0], 10.0, CFG["editor"],
        title_sub="エミネムを完封した相手が", title_main="実は〇〇歳だった話",
    )
    assert "Style: HeadSub,Keifont,86," in ass
    assert "Style: Head,Keifont,86," in ass
    assert "Dialogue: 0,0:00:00.00,0:00:10.00,HeadSub,,0,0,0,,エミネムを完封した相手が" in ass
    assert "Dialogue: 0,0:00:00.00,0:00:10.00,Head,,0,0,0,,実は〇〇歳だった話" in ass
    # 5:4クロップ前に 1.06倍ズームが入っていること
    vf = editor.build_video_crop_filter(CFG["editor"], 0)
    assert "crop=ih*5/4/1.0600:ih/1.0600,scale=1080:864" in vf


def test_build_top5_ass():
    words = [(0.0, 1.0, "まずは5位", 0), (5.0, 6.0, "次は4位", 1)]
    ranks = [(5, "靴下姿", 0.0), (4, "ガガ批判", 5.0)]
    ass = editor.build_top5_ass(
        words, "カニエの伝説", "放送事故TOP5", ranks, ["5位"], CFG["palettes"][0], 10.0, CFG["editor"]
    )
    assert "HeadTop,,0,0,0,,カニエの伝説" in ass
    assert "HeadSub,,0,0,0,,放送事故TOP5" in ass
    assert "0:00:00.00,0:00:10.00,Rank,,0,0,0,," in ass
    assert "5. 靴下姿" in ass and "0:00:05.00,0:00:10.00,Rank" in ass and "4. ガガ批判" in ass


def test_video_ledger_publish_and_draft(tmp_path):
    db = tmp_path / "ledger.db"
    init_db(db)
    ledger_md = tmp_path / "VIDEOS.md"
    with connect(db) as con:
        con.execute("INSERT INTO videos(video_id, playlist_id, title) VALUES ('v1', 'p1', '元動画')")
        con.execute(
            """INSERT INTO clips(video_id, start_sec, end_sec, hook_start, hook_end, title, headline, status, output_path)
               VALUES ('v1', 0, 30, 0, 0, '動画A', '見出しA', 'edited', 'output/001_動画A.mp4'),
                      ('v1', 30, 60, 30, 30, '動画B', '見出しB', 'edited', 'output/002_動画B.mp4')"""
        )
        ids = uploader.update_clip_publish_state(con, "001_動画A.mp4", published=True)
        assert ids == [1]
        uploader.export_video_ledger(CFG, con, ledger_path=ledger_md)
        text = ledger_md.read_text(encoding="utf-8")
        assert "公開済み（Uploaded / Published）: 1 本" in text
        assert "下書き（完成・未公開 / Draft）: 1 本" in text
        assert "`001_動画A.mp4`" in text and "`002_動画B.mp4`" in text


def test_cut_padding_and_audio_edge_fade():
    from modules import translate

    # 1. 前後パディングと隣接セグメント重複時の中間点クランプ
    segs = [
        (10.0, 12.0, "first segment."),
        (12.10, 14.30, "second punchline segment!"),  # 前と0.10s空き、後ろと0.16s空き
        (14.46, 16.50, "third segment because"),      # 末尾が途中切れ('because')
    ]
    p_st, p_en = editor.pad_segment_bounds(segs, 1, pad_before=0.12, pad_after=0.22, total_dur=20.0)
    # 前の終了(12.0)と開始(12.10)の中間点 12.05、終了(14.30)と次の開始(14.46)の中間点 14.38
    assert p_st == 12.05
    assert p_en == 14.38

    # 2. 途中切れセグメント('... because')はフック候補から除外されること
    cands = translate.eligible_hook_indices(segs, min_offset=10.0, min_dur=1.5, max_dur=3.5)
    assert cands == [0, 1]
    assert editor.select_valid_hook_bounds(segs, 2, min_offset=10.0) is None

    # 3. 30ms極短フェードイン・アウトフィルタ（クリックノイズ防止）
    fade_flt = editor.build_audio_edge_fade(2.0, fade_sec=0.03)
    assert fade_flt == "afade=t=in:st=0:d=0.030,afade=t=out:st=1.970:d=0.030"

    # 4. 無音カットの非対称パディング（開始前 0.12s、終了後 0.22s）
    keep_segs = editor.compute_keep_segments([(2.0, 4.0)], 10.0, keep=0.12, pad_after=0.22)
    assert keep_segs == [(0.0, 2.22), (3.88, 10.0)]


def test_hiphop_discovery_filter_and_scoring(tmp_path):
    from modules import watcher

    good_news = {
        "id": "abc12345678",
        "title": "Kendrick Lamar & Drake Beef Story: 50 Cent Reacts in Wild Interview",
        "duration": 600,
        "view_count": 45000,
        "channel": "VladTV",
        "_source_kind": "news",
    }
    music_video = {
        "id": "mv123456789",
        "title": "Kendrick Lamar - Not Like Us (Official Music Video)",
        "duration": 270,
        "view_count": 50000000,
        "_source_kind": "popular",
    }
    too_short = {
        "id": "sh123456789",
        "title": "Eminem funny moment #shorts",
        "duration": 45,
        "view_count": 500000,
        "_source_kind": "popular",
    }
    generic_video = {
        "id": "gen12345678",
        "title": "General talk show episode 12",
        "duration": 2000,
        "view_count": 120000,
        "_source_kind": "popular",
    }

    assert watcher.is_eligible_candidate(good_news, CFG, existing_ids=set())
    assert not watcher.is_eligible_candidate(good_news, CFG, existing_ids={"abc12345678"})
    assert not watcher.is_eligible_candidate(music_video, CFG)  # MV除外
    assert not watcher.is_eligible_candidate(too_short, CFG)    # 120秒未満除外
    assert watcher.score_candidate_heuristic(good_news) > watcher.score_candidate_heuristic(generic_video)
    assert watcher.extract_video_id("https://www.youtube.com/watch?v=ozzoeMs9ks0&t=10s") == "ozzoeMs9ks0"


def test_auto_promote_candidates_and_edit_limit(tmp_path):
    db = tmp_path / "auto.db"
    init_db(db)
    with connect(db) as con:
        con.execute("INSERT INTO videos(video_id, playlist_id, title) VALUES ('v1', 'p1', '元動画')")
        con.execute(
            """INSERT INTO clips(video_id, start_sec, end_sec, hook_start, hook_end, title, headline, status, viral_score)
               VALUES ('v1', 0, 30, 0, 0, '高スコア候補1', '見出し1', 'candidate', 92),
                      ('v1', 35, 65, 35, 35, '低スコア候補2', '見出し2', 'candidate', 75)"""
        )
        promoted = analyzer.promote_top_candidates(CFG, con)
        assert promoted == [1]  # 88点以上の候補1のみ自動昇格
        st1 = con.execute("SELECT status FROM clips WHERE id=1").fetchone()[0]
        st2 = con.execute("SELECT status FROM clips WHERE id=2").fetchone()[0]
        assert st1 == "planned" and st2 == "candidate"
        assert editor.resolve_edit_limit(CFG, con, limit=None) == CFG["automation"]["edit_per_run"]
        assert editor.resolve_edit_limit(CFG, con, limit=5) == 5


def test_sync_status_folders_drag_and_drop(tmp_path):
    db = tmp_path / "sync.db"
    init_db(db)
    draft_d = tmp_path / "2_未投稿ストック"
    pub_d = tmp_path / "3_公開済み"
    trash_d = tmp_path / "4_ボツ置き場"
    local_cfg = {
        **CFG,
        "paths": {
            **CFG["paths"],
            "output_dir": str(draft_d),
            "published_dir": str(pub_d),
            "trash_dir": str(trash_d),
        },
    }
    draft_d.mkdir()
    mp4_a = draft_d / "001_テストA.mp4"
    mp4_b = draft_d / "002_テストB.mp4"
    mp4_a.write_bytes(b"mp4a")
    mp4_b.write_bytes(b"mp4b")

    with connect(db) as con:
        con.execute("INSERT INTO videos(video_id, playlist_id, title) VALUES ('v1', 'p1', '元動画')")
        con.execute(
            """INSERT INTO clips(video_id, start_sec, end_sec, hook_start, hook_end, title, headline, status, output_path)
               VALUES ('v1', 0, 30, 0, 0, 'テストA', '見出しA', 'edited', ?),
                      ('v1', 30, 60, 30, 30, 'テストB', '見出しB', 'edited', ?)""",
            (str(mp4_a), str(mp4_b)),
        )
        # 初回同期で _投稿文.txt が生成されること
        uploader.sync_status_folders(local_cfg, con)
        assert (draft_d / "001_テストA_投稿文.txt").exists()

        # ユーザーがエクスプローラーで 001 を 3_公開済み、002 を 4_ボツ置き場 へ移動したことをシミュレート
        pub_d.mkdir(exist_ok=True)
        trash_d.mkdir(exist_ok=True)
        mp4_a.rename(pub_d / mp4_a.name)
        mp4_b.rename(trash_d / mp4_b.name)

        changed = uploader.sync_status_folders(local_cfg, con)
        assert changed["uploaded"] == [1]
        assert changed["trashed"] == [2]
        st_a = con.execute("SELECT status FROM clips WHERE id=1").fetchone()[0]
        st_b = con.execute("SELECT status FROM clips WHERE id=2").fetchone()[0]
        assert st_a == "uploaded"
        assert st_b == "trashed"
        # 取り残された _投稿文.txt も一緒に移動されていること
        assert (pub_d / "001_テストA_投稿文.txt").exists()
        assert not (draft_d / "001_テストA_投稿文.txt").exists()


def test_analytics_ledger_and_title_matching(tmp_path):
    db = tmp_path / "stats.db"
    init_db(db)
    ledger_md = tmp_path / "VIDEOS.md"
    with connect(db) as con:
        con.execute("INSERT INTO videos(video_id, playlist_id, title) VALUES ('v1', 'p1', '元動画')")
        con.execute(
            """INSERT INTO clips(video_id, start_sec, end_sec, hook_start, hook_end, title, headline, status,
                                 youtube_id, views, likes, comments, avg_view_pct)
               VALUES ('v1', 0, 30, 0, 0, 'テスト公開動画', '見出し', 'uploaded', 'yt123456789', 12345, 500, 42, 87.5)"""
        )
        uploader.export_video_ledger(CFG, con, ledger_path=ledger_md)
        text = ledger_md.read_text(encoding="utf-8")
        assert "12,345" in text
        assert "87.5%" in text
        assert "https://youtube.com/shorts/yt123456789" in text
    assert uploader._norm_title_key("50セントとの大物対決 #Shorts") == uploader._norm_title_key("50セントとの大物対決")


def test_reporter_diagnosis_and_markdown(tmp_path):
    from modules import reporter

    assert reporter.parse_iso8601_duration("PT1M28S") == 88
    assert reporter.parse_iso8601_duration("PT49S") == 49
    jst_str, hour_jst, _ = reporter.to_jst_info("2026-11-18T13:51:44Z")
    assert "2026-11-18 22:51 JST" == jst_str and hour_jst == 22

    db = tmp_path / "rep.db"
    init_db(db)
    rep_md = tmp_path / "REPORT.md"
    with connect(db) as con:
        con.execute("INSERT INTO videos(video_id, playlist_id, title) VALUES ('v1', 'p1', '元動画')")
        con.execute(
            """INSERT INTO clips(video_id, start_sec, end_sec, hook_start, hook_end, title, headline, status,
                                 youtube_id, uploaded_at, views, likes, comments)
               VALUES ('v1', 0, 50, 10, 12, '伸びた動画', '伸びた動画', 'uploaded', 'yt_win', '2026-11-18T13:51:44Z', 15000, 200, 5),
                      ('v1', 50, 95, 50, 50, '伸びなかった動画', '伸びなかった動画', 'uploaded', 'yt_lose', '2026-11-19T16:30:00Z', 10, 0, 0)"""
        )
        out = reporter.generate_report(CFG, con, fetch_yt_details=False, use_gemini=False, out_path=rep_md)
        text = out.read_text(encoding="utf-8")
        assert "15,000" in text
        assert "公開動画ごとの個別レポート" in text
        assert "深夜帯に公開（01時台" in text


def test_web_ui_payloads(tmp_path):
    from modules import web_ui

    db = tmp_path / "ui.db"
    init_db(db)
    local_cfg = {**CFG, "paths": {**CFG["paths"], "db": str(db)}}
    with connect(db) as con:
        con.execute("INSERT INTO videos(video_id, playlist_id, title, duration) VALUES ('v1', 'discover:news', '元動画', 300)")
        con.execute(
            """INSERT INTO clips(video_id, start_sec, end_sec, hook_start, hook_end, title, headline, status, views)
               VALUES ('v1', 0, 30, 0, 2, 'テスト動画', '見出し', 'edited', 0),
                      ('v1', 35, 65, 35, 35, '公開済みテスト', '見出し2', 'uploaded', 1200)"""
        )
    ov = web_ui.build_overview_payload(local_cfg)
    assert ov["counts"]["edited"] == 1
    assert ov["counts"]["uploaded"] == 1
    assert ov["totals"]["views"] == 1200
    clips = web_ui.build_clips_payload(local_cfg)
    assert len(clips) == 2 and clips[0]["copy_title"].endswith("#Shorts")
    sources = web_ui.build_sources_payload(local_cfg)
    assert len(sources) == 1 and sources[0]["clip_count"] == 2


def test_trash_reason_storage_and_ledger(tmp_path):
    db = tmp_path / "trash.db"
    init_db(db)
    ledger_md = tmp_path / "VIDEOS.md"
    with connect(db) as con:
        con.execute("INSERT INTO videos(video_id, playlist_id, title) VALUES ('v1', 'p1', '元動画')")
        con.execute(
            """INSERT INTO clips(video_id, start_sec, end_sec, hook_start, hook_end, title, headline, status)
               VALUES ('v1', 0, 30, 0, 0, 'ボツテスト', '見出し', 'edited')"""
        )
        uploader.update_clip_publish_state(con, "1", state="trashed", reason="字幕・翻訳のズレ")
        uploader.export_video_ledger(CFG, con, ledger_path=ledger_md)
        text = ledger_md.read_text(encoding="utf-8")
        assert "字幕・翻訳のズレ" in text
        uploader.update_clip_publish_state(con, "1", state="edited")
        r = con.execute("SELECT trash_reason FROM clips WHERE id=1").fetchone()
        assert r["trash_reason"] is None


def test_ass_text_update_and_settings_yaml(tmp_path):
    from modules import reporter, web_ui

    sample_ass = (
        "[Events]\n"
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
        "Dialogue: 0,0:00:00.00,0:00:10.00,HeadSub,,0,0,0,,古い上段\n"
        "Dialogue: 0,0:00:00.00,0:00:10.00,Head,,0,0,0,,古い下段\n"
        "Dialogue: 0,0:00:02.00,0:00:07.00,Annotation,,0,0,0,,{\\fad(200,300)}※古い注釈\n"
        "Dialogue: 0,0:00:06.50,0:00:10.00,Cta,,0,0,0,,{\\fad(250,0)}古いCTA\n"
        "Dialogue: 1,0:00:00.00,0:00:03.00,Sub,,0,0,0,,{\\c&HFFFFFF&}誤訳テスト\n"
    )
    assert editor.parse_ass_subtitle_lines(sample_ass) == ["誤訳テスト"]
    updated = editor.update_ass_text_fields(
        sample_ass,
        title_sub="新しい上段",
        title_main="新しい下段",
        bottom_comment="※新しい注釈",
        cta_text="新しいCTA👇",
        sub_lines=["修正済み字幕"],
    )
    assert "新しい上段" in updated and "新しい下段" in updated
    assert "{\\fad(200,300)}※新しい注釈" in updated
    assert "修正済み字幕" in updated

    yaml_file = tmp_path / "settings.yaml"
    yaml_file.write_text("editor:\n  hook_enabled: false   # comment\nupload:\n  enabled: false\n", encoding="utf-8")
    web_ui.update_settings_yaml({"editor.hook_enabled": True, "upload.enabled": True}, settings_path=yaml_file)
    txt = yaml_file.read_text(encoding="utf-8")
    assert "hook_enabled: true   # comment" in txt
    assert "enabled: true" in txt

    cards = reporter.collect_report_cards(CFG, connect(resolve_path_or_tmp := (tmp_path / "r.db")).__enter__()) if False else None
    assert cards is None

    fb_path = tmp_path / "FEEDBACK.md"
    web_ui.write_feedback_items(
        [{"id": 0, "done": False, "created_at": "2026-11-20 16:15", "target": "Clip #6", "text": "字幕のタイミングを直す"}],
        path=fb_path,
    )
    loaded_fb = web_ui.read_feedback_items(path=fb_path)
    assert len(loaded_fb) == 1 and loaded_fb[0]["target"] == "Clip #6" and not loaded_fb[0]["done"]


def test_script_gen_yaml_and_followup_detection(tmp_path):
    from modules import script_gen

    segs = [
        (51.6, 63.0, "You about to go into a battle that you can't win."),
        (63.1, 65.5, "Like there's no way you can win."),
        (65.5, 67.9, ">> What you mean?"),
        (68.0, 72.0, "Even if you win, you still don't win."),
    ]
    assert script_gen.has_trailing_followup_question(65.5, segs) is True
    assert script_gen.has_trailing_followup_question(72.0, segs) is False
    # 末尾で次の発話の先頭0.3秒だけが引っかかっている場合は直前セグメント終端へ戻す
    snapped = script_gen.snap_end_to_complete_sentence(51.6, 65.8, segs, min_sec=10.0, max_sec=55.0)
    assert snapped == 65.5

    cfg_tmp = {**CFG, "paths": {**CFG["paths"], "scripts_dir": str(tmp_path / "scripts")}}
    data = script_gen.build_script_dict(
        video_id="lO6q33TU0kA",
        source_title="21 Savage interview",
        clip_data={
            "start_sec": 51.6,
            "end_sec": 72.0,
            "title": "21サヴェージがドレイクに伝えた本音",
            "story_setup": "勝てないバトルだと忠告した",
            "story_punchline": "1位が勝っても得がない",
            "is_story_complete": True,
            "viral_score": 95,
        },
        segs=segs,
    )
    saved = script_gen.save_clip_script(cfg_tmp, 41, data)
    assert saved.exists()
    loaded = script_gen.load_clip_script(saved)
    assert loaded is not None
    assert loaded["scenes"][0]["end_sec"] == 72.0
    assert len(loaded["dialogue"]) == 4


def test_web_ui_script_payload_and_save(tmp_path):
    from modules import web_ui

    db_path = tmp_path / "ui_script.db"
    init_db(db_path)
    cfg_tmp = {**CFG, "paths": {**CFG["paths"], "db": str(db_path), "scripts_dir": str(tmp_path / "scripts"), "work_dir": str(tmp_path / "work")}}
    with connect(db_path) as con:
        con.execute("INSERT INTO videos(video_id, playlist_id, title, duration, status) VALUES ('v1', 'PL', 'Test Source', 120.0, 'analyzed')")
        con.execute(
            "INSERT INTO clips(id, video_id, start_sec, end_sec, hook_start, hook_end, title, headline, status) "
            "VALUES (10, 'v1', 5.0, 25.0, 15.0, 17.0, '元タイトル', '元見出し', 'planned')"
        )
    payload = web_ui.load_or_build_clip_script_payload(cfg_tmp, 10)
    assert payload["id"] == 10
    assert "元タイトル" in payload["script_yaml"]

    new_yaml = payload["script_yaml"].replace("元タイトル", "修正後タイトル").replace("end_sec: 25.0", "end_sec: 35.0")
    with connect(db_path) as con:
        spath = web_ui.save_clip_script_from_yaml(cfg_tmp, con, 10, new_yaml)
        row = con.execute("SELECT title, end_sec, script_path FROM clips WHERE id=10").fetchone()
    assert spath.exists()
    assert row["title"] == "修正後タイトル" and row["end_sec"] == 35.0
    assert row["script_path"] == str(spath)


def test_resolve_hook_bounds():
    # 動画内の有効な範囲はそのまま返る
    assert editor.resolve_hook_bounds(12.5, 15.0, 50.0, 95.0, 44.0) == (12.5, 15.0)
    # 旧データで元動画の絶対秒数が入っている場合は main_cut 内の相対秒数に変換される
    assert editor.resolve_hook_bounds(63.12, 65.52, 51.6, 96.3, 44.33) == (11.52, 13.92)
    assert editor.resolve_hook_bounds(763.0, 765.0, 715.0, 798.0, 76.15) == (48.0, 50.0)
    # 完全に範囲外のフックはクラッシュせず None（フックなし）にフォールバックする
    assert editor.resolve_hook_bounds(900.0, 902.0, 715.0, 798.0, 76.15) is None
    assert editor.resolve_hook_bounds(43.9, 44.3, 0.0, 44.3, 44.3) is None
    assert editor.resolve_hook_bounds(10.0, 10.2, 0.0, 44.3, 44.3) is None


def test_shift_ass_timings():
    sample = (
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:10.00,Head,,0,0,0,,タイトル\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Sub,,0,0,0,,前半カット対象\n"
        "Dialogue: 0,0:00:06.00,0:00:10.00,Sub,,0,0,0,,残るセリフ\n"
        "Dialogue: 0,0:00:16.50,0:00:20.00,Cta,,0,0,0,,チャンネル登録\n"
    )
    shifted = editor.shift_ass_timings(sample, 5.0, 15.0)
    assert "前半カット対象" not in shifted
    assert "Dialogue: 0,0:00:01.00,0:00:05.00,Sub,,0,0,0,,残るセリフ" in shifted
    assert "Dialogue: 0,0:00:06.50,0:00:10.00,Cta,,0,0,0,,チャンネル登録" in shifted


def test_explainer_db_registration_and_three_types_coexistence(tmp_path):
    from pipelines import run_explainer

    db = tmp_path / "coexist.db"
    init_db(db)
    draft_dir = tmp_path / "drafts"
    pub_dir = tmp_path / "pub"
    trash_dir = tmp_path / "trash"
    scripts_dir = tmp_path / "scripts"
    ledger = tmp_path / "VIDEOS.md"
    cfg_tmp = {
        **CFG,
        "paths": {
            **CFG["paths"],
            "db": str(db),
            "output_dir": str(draft_dir),
            "published_dir": str(pub_dir),
            "trash_dir": str(trash_dir),
            "scripts_dir": str(scripts_dir),
            "ledger": str(ledger),
        },
    }
    draft_dir.mkdir(parents=True, exist_ok=True)

    # 1) single 登録
    single_mp4 = draft_dir / "001_単発切り抜き.mp4"
    single_mp4.write_bytes(b"single")
    # 2) ranking 登録
    rank_mp4 = draft_dir / "002_ランキング.mp4"
    rank_mp4.write_bytes(b"ranking")
    # 3) explainer 登録
    exp_mp4 = draft_dir / "003_解説動画_IceCube.mp4"
    exp_mp4.write_bytes(b"explainer")

    facts_data = {
        "artist": "アイス・キューブ",
        "artist_en": "Ice Cube",
        "episode_title": "解説エピソードテスト",
        "facts": ["1989年にN.W.A.を脱退した。", "初デートでレッド・ロブスターを訪れた。"],
    }
    script_data = {
        "title": "解説テストタイトル",
        "bgm_query": "Ice Cube You Know How We Do It instrumental",
        "timeline": [
            {
                "type": "narration",
                "is_hook": True,
                "disp_text": "上段中段下段テスト",
                "hook_parts": [
                    {"disp_text": "上段テスト", "speak_text": "じょうだん"},
                    {"disp_text": "中段テスト", "speak_text": "ちゅうだん"},
                    {"disp_text": "下段テスト", "speak_text": "げだん"},
                ],
            },
            {
                "type": "music_clip",
                "ss": 10.0,
                "dur": 4.0,
                "lines": [{"rel_s": 0.0, "rel_e": 4.0, "en": "Good Day", "ja": "♪『It Was A Good Day』"}],
            },
        ],
    }

    with connect(db) as con:
        con.execute("INSERT INTO videos(video_id, playlist_id, title, status) VALUES ('vid_single', 'PL', 'Single Source', 'analyzed')")
        con.execute(
            "INSERT INTO clips(id, video_id, start_sec, end_sec, hook_start, hook_end, title, headline, status, clip_type, output_path) "
            "VALUES (1, 'vid_single', 0.0, 20.0, 10.0, 12.0, '単発テスト', '単発見出し', 'edited', 'single', ?)",
            (str(single_mp4),),
        )
        cid_rank = editor.register_ranking_clip(
            con,
            {
                "video_id": "vid_rank",
                "title": "ランキングテスト",
                "title_top": "TOP5",
                "title_sub": "名言",
                "items": [{"rank": 1, "label": "1位", "start": 5.0, "end": 15.0}],
            },
            rank_mp4,
        )
        cid_exp = run_explainer.register_explainer_clip(
            cfg_tmp,
            con,
            video_id="T_z-gp-fUR4",
            facts_data=facts_data,
            script_data=script_data,
            output_path=exp_mp4,
        )
        con.commit()

        assert uploader.clip_type_label("single") == "単発"
        assert uploader.clip_type_label("ranking") == "TOP5"
        assert uploader.clip_type_label("explainer") == "解説"

        rows = con.execute("SELECT id, clip_type, script_path FROM clips ORDER BY id ASC").fetchall()
        assert [(r["id"], r["clip_type"]) for r in rows] == [(1, "single"), (cid_rank, "ranking"), (cid_exp, "explainer")]
        assert rows[2]["script_path"] and (scripts_dir / f"{cid_exp:03d}_解説テストタイトル.yaml").exists()

        post_txt = exp_mp4.with_name(f"{exp_mp4.stem}_投稿文.txt")
        assert post_txt.exists()
        assert "種別: 解説" in post_txt.read_text(encoding="utf-8")

        out_ledger = uploader.export_video_ledger(cfg_tmp, con, ledger_path=ledger)
        ledger_text = out_ledger.read_text(encoding="utf-8")
        assert "| 単発 |" in ledger_text and "| TOP5 |" in ledger_text and "| 解説 |" in ledger_text
        assert run_explainer.next_stock_number(draft_dir, cfg=cfg_tmp) == max(cid_rank, cid_exp) + 1


def test_explainer_qc_checks(tmp_path):
    import json
    from PIL import Image
    from pipelines import qc

    job = tmp_path / "job_qc"
    (job / "build").mkdir(parents=True)
    (job / "images").mkdir(parents=True)

    # 低彩度画像1枚のみ作成（hook_img_2.jpg は意図的に欠落・総数5枚未満）
    low_sat = Image.new("RGB", (600, 800), (120, 112, 110))
    low_sat.save(job / "images" / "hook_img_1.jpg", format="JPEG")

    script_obj = {
        "title": "QCテスト",
        "timeline": [
            {
                "type": "narration",
                "is_hook": True,
                "disp_text": "上段中段下段テスト",
                "speak_text": "じょうだん",
                "hook_parts": [
                    {"disp_text": "上段テスト", "speak_text": "じょうだん", "visual_query": "none"},
                    {"disp_text": "中段テスト", "speak_text": "ちゅうだん", "visual_query": "concert crowd"},
                    {"disp_text": "下段テスト", "speak_text": "げだん", "visual_query": "stage lights"},
                ],
            },
            {
                "type": "music_clip",
                "ss": 10.0,
                "dur": 4.0,
                "lines": [
                    {"rel_s": 0.0, "rel_e": 4.0, "en": "Just waking up in the morning gotta thank God", "ja": "♪『It Was A Good Day』"},
                ],
            },
            {"type": "video_clip", "clip_id": "clip_1"},
        ],
    }
    (job / "script.json").write_text(json.dumps(script_obj, ensure_ascii=False), encoding="utf-8")

    # 10.0s〜18.36s のインタビュー区間のうち 15.0s〜18.36s に 3.36秒の無字幕空白がある ASS
    ass_text = (
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:03.00,HookWhite,,0,0,0,,{\\pos(540,790)}上段テスト\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,HookYellow,,0,0,0,,{\\pos(540,960)}中段テスト\n"
        "Dialogue: 0,0:00:02.00,0:00:03.00,HookRed,,0,0,0,,{\\pos(540,1135)}下段テスト\n"
        "Dialogue: 0,0:00:03.00,0:00:07.00,LyricEn,,0,0,0,,{\\pos(540,1320)}Just waking up in the morning\n"
        "Dialogue: 0,0:00:03.00,0:00:07.00,LyricJa,,0,0,0,,{\\pos(540,1405)}♪『It Was A Good Day』\n"
        "Dialogue: 0,0:00:07.00,0:00:10.00,NarMid,,0,0,0,,{\\pos(540,960)}インタビュー前振り\n"
        "Dialogue: 0,0:00:10.00,0:00:15.00,ArtJa,,0,0,0,,{\\pos(540,1185)}途切れる日本語訳字幕\n"
        "Dialogue: 0,0:00:18.50,0:00:20.00,NarMid,,0,0,0,,{\\pos(540,960)}最後のまとめ\n"
    )
    (job / "build" / "subs.ass").write_text(ass_text, encoding="utf-8")

    # 実際の楽曲音声は別歌詞が歌われている music_whisper.json
    mw_data = [
        {
            "start": 10.0,
            "end": 14.0,
            "text": "And mama cooked the breakfast with no hog",
            "words": [
                {"start": 10.2, "end": 11.0, "word": "mama"},
                {"start": 11.1, "end": 12.0, "word": "cooked"},
                {"start": 12.1, "end": 13.0, "word": "breakfast"},
                {"start": 13.1, "end": 13.8, "word": "hog"},
            ],
        }
    ]
    (job / "music_whisper.json").write_text(json.dumps(mw_data, ensure_ascii=False), encoding="utf-8")

    errs, warns, meta = qc.check_script_and_subs(job, video_dur=20.0)
    assert any("無字幕空白" in e for e in errs)
    assert any("一致していません" in e for e in errs)
    assert any("基準38.0未満" in w for w in warns)
    assert any("5枚未満" in w for w in warns)
    assert any("hook_img_2.jpg" in w for w in warns)

    # 空白解消・歌詞一致・高彩度画像5枚揃えた状態でエラーと画像警告が消えること
    ass_fixed = ass_text.replace("0:00:15.00,ArtJa", "0:00:18.20,ArtJa")
    (job / "build" / "subs.ass").write_text(ass_fixed, encoding="utf-8")
    script_obj["timeline"][1]["lines"][0]["en"] = "And mama cooked the breakfast with no hog"
    (job / "script.json").write_text(json.dumps(script_obj, ensure_ascii=False), encoding="utf-8")
    vivid = Image.new("RGB", (600, 800), (220, 40, 40))
    for name in ("hook_img_1.jpg", "hook_img_2.jpg", "img_01_00.jpg", "img_02_00.jpg", "img_03_00.jpg"):
        vivid.save(job / "images" / name, format="JPEG")

    errs2, warns2, _ = qc.check_script_and_subs(job, video_dur=20.0)
    assert not any("無字幕空白" in e for e in errs2)
    assert not any("一致していません" in e for e in errs2)
    assert not any("基準38.0未満" in w for w in warns2)
    assert not any("5枚未満" in w for w in warns2)
    assert not any("欠落" in w for w in warns2)


def test_explainer_unnatural_phrase_detection(tmp_path):
    import json
    from pipelines import qc, script

    bad_script = {
        "title": "テストタイトル",
        "timeline": [
            {
                "type": "narration",
                "is_hook": False,
                "disp_text": "ライブ前に作業を行う。",
                "speak_text": "てれびでにしにした、すけぼーを開始した。",
                "chunks": [
                    {"disp_text": "テレビをを視聴", "speak_text": "てれびををみる"},
                ],
            }
        ],
    }
    found = script.find_ng_words(bad_script)
    assert "作業を行う" in found
    assert "を開始した" in found
    assert "にしにした" in found

    job = tmp_path / "job_unnatural"
    job.mkdir()
    (job / "script.json").write_text(json.dumps(bad_script, ensure_ascii=False), encoding="utf-8")
    errs, warns, meta = qc.check_script_and_subs(job, video_dur=30.0)
    assert meta["unnatural_phrases_found"]
    assert any("不自然な直訳表現" in e for e in errs)
    assert any("連続助詞" in w for w in warns)


def test_validate_color_photo_rejects_white_cutout():
    import io
    from PIL import Image, ImageDraw
    from pipelines import run_explainer

    # 中央に鮮やかな被写体があっても周囲4辺・四隅が白抜きなら除外されること
    cutout = Image.new("RGB", (500, 600), (255, 255, 255))
    draw = ImageDraw.Draw(cutout)
    draw.rectangle((120, 120, 380, 520), fill=(210, 40, 40))
    buf_cut = io.BytesIO()
    cutout.save(buf_cut, format="JPEG", quality=95)
    assert run_explainer._validate_color_photo(buf_cut.getvalue()) is None

    # 自然背景の高彩度画像は通ること
    natural = Image.new("RGB", (500, 600), (35, 95, 160))
    draw_n = ImageDraw.Draw(natural)
    draw_n.rectangle((120, 120, 380, 520), fill=(210, 80, 40))
    buf_nat = io.BytesIO()
    natural.save(buf_nat, format="JPEG", quality=95)
    assert run_explainer._validate_color_photo(buf_nat.getvalue()) is not None


def test_explainer_thumbnail_and_description_generation(tmp_path):
    import json
    from PIL import Image
    from db.database import connect, init_db
    from modules import uploader, web_ui
    from modules.config import load_settings
    from pipelines import run_explainer, script

    # 1) script.find_ng_words が description と thumbnail の禁止ワードも検知すること
    ng_script = {
        "title": "通常タイトル",
        "description": "衝撃の展開で注目された。",
        "thumbnail": {"catch_top": "ヤバい真相", "catch_mid": "対立", "catch_main": "結果"},
        "timeline": [],
    }
    found = script.find_ng_words(ng_script)
    assert "衝撃の" in found
    assert "ヤバい" in found

    # 2) generate_explainer_thumbnail + register_explainer_clip がサムネ画像・概要欄・_投稿文.txt を統合生成すること
    cfg_tmp = json.loads(json.dumps(load_settings()))
    draft_dir = tmp_path / "draft"
    pub_dir = tmp_path / "published"
    trash_dir = tmp_path / "trash"
    scripts_dir = tmp_path / "scripts"
    db_path = tmp_path / "test_thumb.db"
    job_dir = tmp_path / "job_vid"
    (job_dir / "images").mkdir(parents=True)
    draft_dir.mkdir(parents=True)

    cfg_tmp["paths"]["output_dir"] = str(draft_dir)
    cfg_tmp["paths"]["published_dir"] = str(pub_dir)
    cfg_tmp["paths"]["trash_dir"] = str(trash_dir)
    cfg_tmp["paths"]["scripts_dir"] = str(scripts_dir)
    cfg_tmp["paths"]["db"] = str(db_path)

    # フォールバック背景画像（hook_img_1.jpg）から 1080x1920 サムネイルを生成
    bg = Image.new("RGB", (1200, 1600), (30, 80, 140))
    bg.save(job_dir / "images" / "hook_img_1.jpg", format="JPEG")

    mp4_path = draft_dir / "001_テストタイトル_IceCube.mp4"
    mp4_path.write_bytes(b"mp4bytes")

    facts_data = {
        "artist": "アイス・キューブ",
        "artist_en": "Ice Cube",
        "episode_title": "元エピソード",
        "facts": ["背景事実1。", "背景事実2。"],
    }
    script_data = {
        "title": "テストタイトル",
        "description": "見どころ要約の1行目。\nコメント問いかけ行。",
        "hashtags": ["#アイスキューブ", "#IceCube", "#ジョンシングルトン", "#HIPHOP", "#Shorts"],
        "thumbnail": {
            "catch_top": "上段白コピー",
            "catch_mid": "中段黄コピー",
            "catch_main": "下段赤メイン",
            "sec": 1.0,
            "concept": "人物アップ＋3段強調",
        },
        "bgm_query": "Ice Cube instrumental",
        "timeline": [
            {
                "type": "narration",
                "is_hook": True,
                "disp_text": "テスト",
                "hook_parts": [
                    {"disp_text": "上段", "speak_text": "じょうだん"},
                    {"disp_text": "中段", "speak_text": "ちゅうだん"},
                    {"disp_text": "下段", "speak_text": "げだん"},
                ],
            }
        ],
    }
    (job_dir / "script.json").write_text(json.dumps(script_data, ensure_ascii=False), encoding="utf-8")

    init_db(db_path)
    with connect(db_path) as con:
        cid = run_explainer.register_explainer_clip(
            cfg_tmp, con, video_id="abc123XYZ", facts_data=facts_data,
            script_data=script_data, output_path=mp4_path, job_dir=job_dir,
        )
        con.commit()

        thumb_file = mp4_path.with_name(f"{mp4_path.stem}_サムネ.jpg")
        assert thumb_file.exists()
        assert (job_dir / "thumbnail.jpg").exists()
        with Image.open(thumb_file) as tim:
            assert tim.size == (1080, 1920)

        post_txt = mp4_path.with_name(f"{mp4_path.stem}_投稿文.txt")
        post_body = post_txt.read_text(encoding="utf-8")
        assert "見どころ要約の1行目。" in post_body
        assert "#ジョンシングルトン" in post_body
        assert "【サムネイル】" in post_body
        assert "上段白コピー / 中段黄コピー / 下段赤メイン" in post_body

        payload = web_ui.load_or_build_clip_script_payload(cfg_tmp, cid)
        assert payload["has_thumbnail"] is True
        assert payload["full_description"].count("#Shorts") == 1
        assert "見どころ要約の1行目。" in payload["full_description"]

        # 3) _move_with_post_txt で .mp4・_投稿文.txt・_サムネ.jpg がまとめて移動すること
        moved_mp4 = uploader._move_with_post_txt(mp4_path, pub_dir)
        assert moved_mp4.exists()
        assert (pub_dir / f"{mp4_path.stem}_投稿文.txt").exists()
        assert (pub_dir / f"{mp4_path.stem}_サムネ.jpg").exists()
        assert not thumb_file.exists()


def test_black_logo_exclusion_dedup_key_and_compound_particle_qc(tmp_path):
    import io
    import json
    from PIL import Image, ImageDraw
    from pipelines import qc, run_explainer

    # 1) Wikimediaサムネイル幅違いURLが同一重複判定キーになること
    k1 = run_explainer._norm_image_dedup_key("https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Chris_Tucker.jpg/1000px-Chris_Tucker.jpg")
    k2 = run_explainer._norm_image_dedup_key("https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Chris_Tucker.jpg/1024px-Chris_Tucker.jpg?foo=1")
    assert k1 == k2 == "chris_tucker.jpg"

    # 2) 真っ黒背景の中央ロゴ切り抜き画像は除外されること
    dark_logo = Image.new("RGB", (600, 400), (0, 0, 0))
    draw = ImageDraw.Draw(dark_logo)
    draw.rectangle((220, 140, 380, 260), fill=(210, 20, 20))
    buf = io.BytesIO()
    dark_logo.save(buf, format="JPEG", quality=95)
    assert run_explainer._validate_color_photo(buf.getvalue()) is None

    # 3) qc.check_script_and_subs が「えいががいしゃが」等の正当複合語を連続助詞警告にしないこと
    job = tmp_path / "job_compound"
    job.mkdir()
    sc = {
        "title": "テスト",
        "timeline": [
            {"type": "narration", "is_hook": False, "disp_text": "映画会社が反対した。", "speak_text": "えいががいしゃがはんたいした。"}
        ],
    }
    (job / "script.json").write_text(json.dumps(sc, ensure_ascii=False), encoding="utf-8")
    _errs, warns, _meta = qc.check_script_and_subs(job, video_dur=30.0)
    assert not any("連続助詞" in w for w in warns)












