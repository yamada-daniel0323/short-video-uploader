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
        for _ in range(5):
            assert uploader.can_upload(CFG, con)
            uploader.record_upload(CFG, con)
        assert not uploader.can_upload(CFG, con)  # 1日5本まで


def test_digest_select():
    assert digest.select_clips([(1, 100), (2, 400), (3, 300), (4, 200)], 600, 900) == [1, 2, 3]
    assert digest.select_clips([(1, 100)], 600, 900) == []
    assert digest.build_chapters([("a", 65), ("b", 30)]).splitlines() == ["0:00 a", "1:05 b"]


def test_validate_clips_viral_priority():
    def plan(s, e, score, title):
        return analyzer.ClipPlan(
            start_sec=s, end_sec=e, hook_start_sec=s + 10, viral_score=score,
            viral_reason="テスト", title=title, headline=title,
            bottom_comment="ここマジで草生える", bgm_query="Kanye West Runaway instrumental",
            emphasis_words=["テスト"], description="概要",
        )

    # 重複する2本のうちスコアが高い後半を採用し、時系列順に返す
    plans = [plan(0, 70, 50, "低スコア前半"), plan(20, 90, 95, "高スコア重複"), plan(120, 190, 80, "中スコア後半")]
    res = analyzer.validate_clips(CFG, plans, 300.0)
    assert [c.title for c in res] == ["高スコア重複", "中スコア後半"]


def test_tail_subtitle_and_bottom_comment():
    words = [(0.0, 1.0, "最初", 0), (1.2, 2.0, "最後の発言", 1)]
    ed_on = {**CFG["editor"], "cta_enabled": True}
    # 最後のセリフ(2.0s) + 2.0s = 4.0s でカットされる想定
    ass = editor.build_ass(words, "見出し", [], CFG["palettes"][0], 4.0, ed_on,
                           bottom_comment="この返しはマジで天才すぎるだろ")
    assert "この返しはマジで\\N天才すぎるだろ" in ass
    # 最終テロップの終了時刻が動画末尾(0:00:04.00)まで延長されていること
    assert "Dialogue: 1,0:00:01.20,0:00:04.00,Sub,," in ass


def test_safe_filename():
    assert editor.safe_filename('テスト:動画/タイトル?*"OK"') == "テスト_動画_タイトル_OK"


def test_snap_hook_start_and_validate_clips():
    def plan(s, e, hook_s, title):
        return analyzer.ClipPlan(
            start_sec=s, end_sec=e, hook_start_sec=hook_s, viral_score=90,
            viral_reason="テスト", title=title, headline=title,
            bottom_comment="ここマジで草生える", bgm_query="",
            emphasis_words=["テスト"], description="概要",
        )

    segs = [
        (60.0, 68.2, "George Bush doesn't care"),
        (68.24, 70.88, "please call"),
        (71.28, 76.08, "in the past few days"),
    ]
    # 70.0 は直前の文の末尾(70.88)の途中なので、直近の文頭 71.28 へスナップされる
    res1 = analyzer.validate_clips(CFG, [plan(60.0, 140.0, 70.0, "後半スナップ")], 200.0, segs=segs)
    assert res1[0].hook_start_sec == 71.28

    # 冒頭がクライマックス(start_sec + 5 未満)なら +10秒 へ強制押し上げしない
    res2 = analyzer.validate_clips(CFG, [plan(60.0, 140.0, 61.0, "冒頭クライマックス")], 200.0, segs=segs)
    assert res2[0].hook_start_sec == 61.0

    # 単発の短いクリップ(20秒)も min_clip_sec=20 で採用されること
    res3 = analyzer.validate_clips(CFG, [plan(50.56, 71.0, 64.16, "単発ショート")], 200.0, segs=segs)
    assert len(res3) == 1 and res3[0].title == "単発ショート"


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


