"""編集：部分DL → 無音カット → 冒頭2秒フック先出し → 文字起こし → ASS字幕 → 縦型レンダリング。"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from modules.config import ffmpeg_bin, log, resolve_path, run, ytdlp_cmd

FPS = 30

# 動的ズームのパターン（zoompan の z 式。on=出力フレーム番号）。クリップ毎にローテーション
ZOOM_PATTERNS: list[str] = [
    f"1+0.07*abs(sin(on/{FPS}*PI/3))",                      # 0: 3秒周期のパルス
    f"1+0.10*(0.5-0.5*cos(2*PI*on/{FPS}/8))",               # 1: 8秒周期のゆっくり呼吸
    f"1+0.12*exp(-2.5*mod(on/{FPS},5))",                    # 2: 5秒毎のパンチイン→戻り
    f"1+0.04*floor(mod(on/{FPS},12)/3)",                    # 3: 3秒毎の段階ズーム
]

NORM_V = "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p"
NORM_A = "aresample=48000,aformat=channel_layouts=stereo"


# --- 純粋ロジック（テスト容易）---------------------------------------


def compute_keep_segments(silences: list[tuple[float, float]], duration: float, keep: float) -> list[tuple[float, float]]:
    """無音区間リストから残す区間を算出する。無音の前後 keep 秒は残して自然さを保つ。"""
    segs: list[tuple[float, float]] = []
    cur = 0.0
    for s, e in silences:
        end = min(s + keep, e)
        if end - cur > 0.05:
            segs.append((cur, end))
        cur = max(e - keep, end)
    if duration - cur > 0.05:
        segs.append((cur, duration))
    return segs or [(0.0, duration)]


def hex_to_ass(color: str, alpha: int = 0) -> str:
    """#RRGGBB → ASS の &HAABBGGRR。"""
    c = color.lstrip("#")
    r, g, b = c[0:2], c[2:4], c[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper().replace("&H", "&H")


def ass_time(t: float) -> str:
    cs = int(round(t * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def group_lines(words: list[tuple[Any, ...]], max_chars: int = 14, gap: float = 0.4) -> list[list[tuple[Any, ...]]]:
    """単語（トークン）を字幕1行ぶんへグルーピングする。セグメント境界(4要素目のseg_id)をまたがない。"""
    lines: list[list[tuple[Any, ...]]] = []
    cur: list[tuple[Any, ...]] = []
    for w in words:
        n = sum(len(x[2].strip()) for x in cur)
        seg_changed = cur and len(cur[-1]) > 3 and len(w) > 3 and w[3] != cur[-1][3]
        if cur and (seg_changed or n + len(w[2].strip()) > max_chars or w[0] - cur[-1][1] > gap):
            lines.append(cur)
            cur = []
        cur.append(w)
        if re.search(r"[。！？!?]$", w[2].strip()):
            lines.append(cur)
            cur = []
    if cur:
        lines.append(cur)
    return lines


def emphasis_flags(tokens: list[str], emphasis: list[str]) -> list[bool]:
    """行テキスト中の強調語の位置を求め、各トークンが強調範囲に含まれるかを返す。"""
    text = "".join(t.strip() for t in tokens)
    mask = [False] * len(text)
    for w in emphasis:
        w = w.strip()
        if not w:
            continue
        for m in re.finditer(re.escape(w), text):
            for i in range(m.start(), m.end()):
                mask[i] = True
    flags: list[bool] = []
    pos = 0
    for t in tokens:
        n = len(t.strip())
        flags.append(n > 0 and any(mask[pos:pos + n]))
        pos += n
    return flags


def wrap_headline(text: str, width: int = 9) -> str:
    """見出しを2行まで折り返す。"""
    if len(text) <= width:
        return text
    half = (len(text) + 1) // 2  # 2行を均等に分割
    return text[:half] + "\\N" + text[half:half * 2]


def build_ass(words: list[tuple[Any, ...]], headline: str, emphasis: list[str],
              palette: dict[str, str], total: float, ed: dict[str, Any],
              bottom_comment: str | None = None) -> str:
    """参考ショート風レイアウトのASS: 上部に縁取りタイトル、下部に動的コメント、動画下部に強調色付き字幕。"""
    emph = hex_to_ass(palette["emphasis"])
    white = hex_to_ass("#FFFFFF")
    black = hex_to_ass("#000000")
    font, bold_font = ed["font_name"], ed.get("title_font_name", ed["font_name"])
    fmt = ("Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,"
           "Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,"
           "MarginL,MarginR,MarginV,Encoding")
    head = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "WrapStyle: 2", "",
        "[V4+ Styles]", fmt,
        f"Style: Sub,{font},{ed['subtitle_font_size']},{white},{white},{black},&H80000000,1,0,0,0,100,100,0,0,1,6,2,2,30,30,{ed['subtitle_margin_v']},1",
        f"Style: Head,{bold_font},{ed['title_font_size']},{hex_to_ass(palette['title'])},{white},{hex_to_ass(palette['title_outline'])},&H00000000,1,0,0,0,100,100,2,0,1,9,3,8,30,30,{ed['title_margin_v']},1",
        f"Style: Cta,{bold_font},{ed['cta_font_size']},{hex_to_ass(palette['cta'])},{white},{hex_to_ass(palette['cta_outline'])},&H00000000,1,0,0,0,100,100,2,0,1,8,3,8,30,30,{ed['cta_margin_v']},1",
        "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    t0, t1 = ass_time(0), ass_time(total)
    ev = [f"Dialogue: 0,{t0},{t1},Head,,0,0,0,,{wrap_headline(headline, ed.get('title_wrap', 10))}"]
    if ed.get("cta_enabled", True):
        cta = ed.get("cta_text", "") if bottom_comment is None else bottom_comment
        if cta:
            if "\\N" not in cta:
                cta = wrap_headline(cta, ed.get("cta_wrap", 12))
            ev.append(f"Dialogue: 0,{t0},{t1},Cta,,0,0,0,,{cta}")
    lines = group_lines(words, max_chars=ed.get("subtitle_max_chars", 14))
    for idx, line in enumerate(lines):
        flags = emphasis_flags([w[2] for w in line], emphasis)
        st = line[0][0]
        en = max(line[-1][1], st + 0.15)
        if idx + 1 < len(lines):
            en = min(en, max(lines[idx + 1][0][0], st + 0.1))
        else:  # 最終フレーズが動画終了前に途中で消えないよう、カット末尾まで表示を保証
            en = max(en, total)
        parts = [f"{{\\c{emph if flags[j] else white}&}}{tok[2].strip()}" for j, tok in enumerate(line)]
        ev.append(f"Dialogue: 1,{ass_time(st)},{ass_time(en)},Sub,,0,0,0,,{''.join(parts)}")
    return "\n".join(head + ev) + "\n"


# --- FFmpeg 処理 -------------------------------------------------------


def probe_duration(ff: str, path: Path) -> float:
    """ffmpeg -i の出力から動画長（秒）を取得する。"""
    res = run([ff, "-hide_banner", "-i", str(path)], check=False)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr)
    if not m:
        raise RuntimeError(f"動画長を取得できません: {path}")
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])


def download_section(cfg: dict[str, Any], video_id: str, start: float, end: float, out: Path) -> Path:
    """yt-dlp --download-sections で必要区間のみ取得する（一時的な403対策で最大3回試行）。"""
    import time

    cmd = ytdlp_cmd(cfg) + [
        "--download-sections", f"*{start:.2f}-{end:.2f}", "--force-keyframes-at-cuts",
        "--retries", "3", "--fragment-retries", "3",
        "-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
        "--merge-output-format", "mp4",
        "-o", str(out.with_suffix("")) + ".%(ext)s",
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    for i in range(3):
        for old in out.parent.glob(out.stem + ".*"):
            old.unlink()
        try:
            run(cmd)
            return next(out.parent.glob(out.stem + ".*"))
        except RuntimeError:
            if i == 2:
                raise
            log.warning("部分DL失敗、3秒後に再試行(%d/3)", i + 1)
            time.sleep(3)
    raise RuntimeError("到達不能")


def detect_silences(ff: str, path: Path, noise_db: float, min_sec: float) -> list[tuple[float, float]]:
    res = run([ff, "-hide_banner", "-i", str(path), "-af", f"silencedetect=noise={noise_db}dB:d={min_sec}",
               "-f", "null", "-"], check=False)
    starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[\d.]+)", res.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", res.stderr)]
    return [(max(s, 0.0), e) for s, e in zip(starts, ends)]


def cut_silence(cfg: dict[str, Any], src: Path, dst: Path) -> None:
    """無音区間をカットし、1920x1080/30fps に正規化して出力する。"""
    ff, ed = ffmpeg_bin(cfg), cfg["editor"]
    dur = probe_duration(ff, src)
    segs = compute_keep_segments(detect_silences(ff, src, ed["silence_noise_db"], ed["silence_min_sec"]),
                                 dur, ed["silence_keep_sec"])
    parts = []
    for i, (a, b) in enumerate(segs):
        parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}]")
        parts.append(f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[a{i}]")
    ins = "".join(f"[v{i}][a{i}]" for i in range(len(segs)))
    parts.append(f"{ins}concat=n={len(segs)}:v=1:a=1[vc][ac]")
    parts.append(f"[vc]{NORM_V.format(fps=FPS)}[v]")
    parts.append(f"[ac]{NORM_A}[a]")
    script = dst.with_suffix(".filter.txt")
    script.write_text(";\n".join(parts), encoding="utf-8")
    run([ff, "-y", "-i", str(src), "-filter_complex_script", str(script), "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(dst)])
    log.info("無音カット: %.1fs → %d 区間", dur, len(segs))


def normalize_hook(cfg: dict[str, Any], src: Path, dst: Path, hook_sec: float) -> None:
    ff = ffmpeg_bin(cfg)
    run([ff, "-y", "-i", str(src), "-t", f"{hook_sec:.2f}",
         "-vf", NORM_V.format(fps=FPS), "-af", NORM_A + ",apad", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "18", "-c:a", "aac", "-b:a", "192k", "-shortest", str(dst)])


def normalize_clip(cfg: dict[str, Any], src: Path, dst: Path) -> None:
    """無音カットをせず、1920x1080/30fps・48kHzステレオへ正規化する（途中の急な途切れ防止）。"""
    ff = ffmpeg_bin(cfg)
    run([ff, "-y", "-i", str(src), "-vf", NORM_V.format(fps=FPS), "-af", NORM_A,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(dst)])


def concat_many(cfg: dict[str, Any], parts: list[Path], dst: Path) -> None:
    """複数の正規化済み動画を順番に結合する。"""
    ff = ffmpeg_bin(cfg)
    inputs: list[str] = []
    streams: list[str] = []
    for i, p in enumerate(parts):
        inputs += ["-i", str(p)]
        streams.append(f"[{i}:v][{i}:a]")
    run([ff, "-y", *inputs, "-filter_complex",
         f"{''.join(streams)}concat=n={len(parts)}:v=1:a=1[v][a]", "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(dst)])


def concat_parts(cfg: dict[str, Any], part1: Path, part2: Path, dst: Path) -> None:
    """2つの正規化済み動画を順番に結合する。"""
    concat_many(cfg, [part1, part2], dst)


def split_word_segments(words: list[Any], pause: float = 0.35) -> list[tuple[float, float, str]]:
    """Whisperの単語タイムスタンプを、ポーズや文末記号で短い発話単位へ分割する。"""
    out: list[tuple[float, float, str]] = []
    cur: list[Any] = []
    for w in words:
        if not w.word.strip():
            continue
        if cur and (w.start - cur[-1].end >= pause or re.search(r"[.!?]$", cur[-1].word.strip())):
            out.append((cur[0].start, cur[-1].end, "".join(x.word for x in cur).strip()))
            cur = []
        cur.append(w)
    if cur:
        out.append((cur[0].start, cur[-1].end, "".join(x.word for x in cur).strip()))
    return out


def transcribe_segments(cfg: dict[str, Any], media: Path) -> list[tuple[float, float, str]]:
    """faster-whisper で単語タイムスタンプ付きの正確な発話セグメントを取得する。"""
    from faster_whisper import WhisperModel

    w = cfg["whisper"]
    model = WhisperModel(w["model_size"], device=w.get("device", "auto"), compute_type=w["compute_type"])
    segments, _ = model.transcribe(str(media), language=w["language"], word_timestamps=True, vad_filter=True)
    out: list[tuple[float, float, str]] = []
    for s in segments:
        if s.words:
            out.extend(split_word_segments(list(s.words)))
        elif s.text.strip():
            out.append((s.start, s.end, s.text.strip()))
    return out


def subtitle_tokens(cfg: dict[str, Any], media: Path, emphasis: list[str], title: str = "") -> list[tuple[float, float, str, int]]:
    """書き起こし → 日本語フレーズへ翻訳 → (開始, 終了, フレーズ, セグメントID) の列。"""
    from modules.translate import translate_segments

    return translate_segments(cfg, transcribe_segments(cfg, media), emphasis, title)


def render_vertical(cfg: dict[str, Any], workdir: Path, combined: str, ass: str, out: str,
                    zoom_idx: int, palette: dict[str, str], trim_end: float | None = None,
                    bgm_path: Path | None = None, video_y: int | None = None,
                    extra_vf: str = "", se_times: list[float] | None = None) -> None:
    """参考ショート風: 黒背景に16:9素材を5:4へ中央クロップして配置＋動的ズーム＋ASS焼き込み。"""
    ed = cfg["editor"]
    vy = ed["video_y"] if video_y is None else video_y
    zoom = ZOOM_PATTERNS[zoom_idx % len(ZOOM_PATTERNS)]
    bg = palette.get("bg", "#000000").lstrip("#")
    fontdir = ""
    if cfg["paths"].get("font_dir"):
        fd = str(resolve_path(cfg["paths"]["font_dir"])).replace("\\", "/").replace(":", "\\:")
        fontdir = f":fontsdir='{fd}'"
    if ed.get("zoom_enabled", False):
        video = (f"crop=ih*5/4:ih,scale=1620:1296,"
                 f"zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x864:fps={FPS},")
    else:  # ズームなし: 5:4クロップを等倍で配置
        video = "crop=ih*5/4:ih,scale=1080:864,"
    evf = f"{extra_vf}," if extra_vf else ""
    chain = (
        f"[0:v]{video}{evf}"
        f"pad=1080:1920:0:{vy}:color=0x{bg},setsar=1,"
        f"subtitles={ass}{fontdir},format=yuv420p[v]"
    )
    fade = ed.get("loop_fade_sec", 0.0)
    afade = (f"afade=t=in:st=0:d={fade:.3f},afade=t=out:st={trim_end - fade:.3f}:d={fade:.3f}"
             if fade > 0 and trim_end and trim_end > fade * 2 else "anull")
    inputs = ["-i", combined]
    audio_mix = ["[0:a]"]
    extra_audio = ""
    idx = 1
    if bgm_path and bgm_path.exists():
        inputs += ["-stream_loop", "-1", "-i", str(bgm_path)]
        vol = ed.get("bgm_volume", 0.08)
        extra_audio += f";[{idx}:a]{NORM_A},volume={vol:.3f}[bgm]"
        audio_mix.append("[bgm]")
        idx += 1
    for j, st in enumerate(se_times or []):
        ms = int(round(st * 1000))
        inputs += ["-f", "lavfi", "-t", "0.22", "-i", "sine=frequency=660:sample_rate=48000"]
        extra_audio += f";[{idx}:a]{NORM_A},afade=t=out:st=0.04:d=0.18,volume=0.28,adelay={ms}|{ms}[se{j}]"
        audio_mix.append(f"[se{j}]")
        idx += 1
    if len(audio_mix) > 1:
        achain = f"{extra_audio};{''.join(audio_mix)}amix=inputs={len(audio_mix)}:duration=first:dropout_transition=0,{afade}[a]"
    else:
        achain = f";[0:a]{afade}[a]"
    (workdir / "render.filter.txt").write_text(chain + achain, encoding="utf-8")
    t_opt = ["-t", f"{trim_end:.3f}"] if trim_end else []
    run([ffmpeg_bin(cfg), "-y", *inputs, "-filter_complex_script", "render.filter.txt",
         "-map", "[v]", "-map", "[a]", *t_opt, "-c:v", "libx264", "-preset", "medium", "-crf", "20",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out], cwd=workdir)


# --- オーケストレーション ---------------------------------------------


def safe_filename(name: str, max_len: int = 50) -> str:
    """Windows/Linuxで使える安全なファイル名へ変換する。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip(" ._")
    return (cleaned[:max_len].strip(" ._") or "clip")


def edit_clip(cfg: dict[str, Any], con: sqlite3.Connection, clip_id: int) -> Path:
    """1クリップを完成まで編集し、出力パスを返す。"""
    c = con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
    hook_sec = c["hook_end"] - c["hook_start"]
    wd = resolve_path(cfg["paths"]["work_dir"]) / "clips" / str(clip_id)
    wd.mkdir(parents=True, exist_ok=True)
    palette = cfg["palettes"][c["palette_idx"] % len(cfg["palettes"])]

    seamless = (
        cfg["editor"].get("loop_seamless", True)
        and (c["hook_start"] - c["start_sec"] >= 5.0)
        and (c["end_sec"] - c["hook_start"] >= 5.0)
    )
    if seamless:
        # 無限ループ構成: [後半(hook_start〜end)] → [前半(start〜hook_start)] の順で結合
        p1_dl = download_section(cfg, c["video_id"], c["hook_start"], c["end_sec"], wd / "part1_src.mp4")
        p2_dl = download_section(cfg, c["video_id"], c["start_sec"], c["hook_start"], wd / "part2_src.mp4")
        cut_silence(cfg, p1_dl, wd / "part1_cut.mp4")
        cut_silence(cfg, p2_dl, wd / "part2_cut.mp4")
        concat_parts(cfg, wd / "part1_cut.mp4", wd / "part2_cut.mp4", wd / "combined.mp4")
        concat_parts(cfg, wd / "part2_cut.mp4", wd / "part1_cut.mp4", wd / "main_cut.mp4")
        cleanup = (p1_dl, p2_dl, wd / "part1_cut.mp4", wd / "part2_cut.mp4", wd / "combined.mp4")
    else:
        main_dl = download_section(cfg, c["video_id"], c["start_sec"], c["end_sec"], wd / "main_src.mp4")
        cut_silence(cfg, main_dl, wd / "main_cut.mp4")
        if cfg["editor"].get("hook_enabled", True):
            hook_dl = download_section(cfg, c["video_id"], c["hook_start"], c["hook_end"], wd / "hook_src.mp4")
            normalize_hook(cfg, hook_dl, wd / "hook.mp4", hook_sec)
            concat_parts(cfg, wd / "hook.mp4", wd / "main_cut.mp4", wd / "combined.mp4")
            cleanup = (main_dl, hook_dl, wd / "hook.mp4", wd / "combined.mp4")
        else:
            shutil.copy2(str(wd / "main_cut.mp4"), str(wd / "combined.mp4"))
            cleanup = (main_dl, wd / "combined.mp4")

    total = probe_duration(ffmpeg_bin(cfg), wd / "combined.mp4")
    emphasis = json.loads(c["emphasis"])
    vrow = con.execute("SELECT title FROM videos WHERE video_id=?", (c["video_id"],)).fetchone()
    vtitle = (vrow["title"] if vrow else "") or ""
    words = subtitle_tokens(cfg, wd / "combined.mp4", emphasis, vtitle)
    tail_pad = cfg["editor"].get("tail_pad_sec", 0.6)
    trim_end = min(total, max(w[1] for w in words) + tail_pad) if words else total
    bottom = c["bottom_comment"] if "bottom_comment" in c.keys() and c["bottom_comment"] else None
    ass = build_ass(words, c["headline"], emphasis, palette, trim_end, cfg["editor"], bottom_comment=bottom)
    (wd / "subs.ass").write_text(ass, encoding="utf-8")
    bgm_path = None
    if cfg["editor"].get("bgm_enabled", False) and "bgm_query" in c.keys() and c["bgm_query"]:
        from modules.bgm import fetch_bgm

        bgm_path = fetch_bgm(cfg, c["bgm_query"])
    render_vertical(cfg, wd, "combined.mp4", "subs.ass", "final.mp4", c["zoom_idx"], palette,
                    trim_end=trim_end, bgm_path=bgm_path)

    for f in cleanup:
        f.unlink(missing_ok=True)
    out_dir = resolve_path(cfg["paths"].get("output_dir", "output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{clip_id:03d}_{safe_filename(c['title'])}.mp4"
    shutil.move(str(wd / "final.mp4"), str(out))
    con.execute("UPDATE clips SET status='edited', raw_path=?, output_path=?, error=NULL WHERE id=?",
                (str(wd / "main_cut.mp4"), str(out), clip_id))
    return out


def edit_pending(cfg: dict[str, Any], con: sqlite3.Connection, limit: int | None = None) -> None:
    sql = "SELECT id FROM clips WHERE status='planned' ORDER BY viral_score DESC, id ASC"
    rows = con.execute(sql + (" LIMIT ?" if limit else ""), (limit,) if limit else ()).fetchall()
    for r in rows:
        try:
            out = edit_clip(cfg, con, r["id"])
            log.info("編集完了 clip=%s → %s", r["id"], out)
        except Exception as e:  # noqa: BLE001
            log.error("編集失敗 clip=%s: %s", r["id"], e)
            con.execute("UPDATE clips SET status='failed', error=? WHERE id=?", (str(e)[:500], r["id"]))
        con.commit()


def build_top5_ass(
    words: list[tuple[Any, ...]],
    title_top: str,
    title_sub: str,
    rank_timings: list[tuple[int, str, float]],
    emphasis: list[str],
    palette: dict[str, str],
    total: float,
    ed: dict[str, Any],
) -> str:
    """TOP5ランキング形式のASS字幕を生成する（5位→1位へ順に左側リストが埋まる）。

    rank_timings: [(rank(1..5), label, start_sec), ...]
    """
    emph = hex_to_ass(palette["emphasis"])
    white = hex_to_ass("#FFFFFF")
    black = hex_to_ass("#000000")
    gold = hex_to_ass("#FFD700")
    rank_colors = {
        1: gold,
        2: hex_to_ass("#E0E0E0"),
        3: hex_to_ass("#CD7F32"),
        4: white,
        5: white,
    }
    font, bold_font = ed["font_name"], ed.get("title_font_name", ed["font_name"])
    fmt = ("Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,"
           "Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,"
           "MarginL,MarginR,MarginV,Encoding")
    sub_margin_v = ed.get("top5_subtitle_margin_v", 370)
    head = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "WrapStyle: 2", "",
        "[V4+ Styles]", fmt,
        f"Style: Sub,{font},{ed['subtitle_font_size']},{white},{white},{black},&H80000000,1,0,0,0,100,100,0,0,1,6,2,2,30,30,{sub_margin_v},1",
        f"Style: HeadTop,{bold_font},88,{white},{white},{black},&H00000000,1,0,0,0,100,100,2,0,1,8,3,8,30,30,110,1",
        f"Style: HeadSub,{bold_font},92,{gold},{white},{black},&H00000000,1,0,0,0,100,100,2,0,1,9,3,8,30,30,210,1",
        f"Style: Rank,{bold_font},50,{white},{white},{black},&H00000000,1,0,0,0,100,100,1,0,1,5,2,7,45,30,350,1",
        "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    t0, t1 = ass_time(0), ass_time(total)
    ev = [
        f"Dialogue: 0,{t0},{t1},HeadTop,,0,0,0,,{title_top}",
        f"Dialogue: 0,{t0},{t1},HeadSub,,0,0,0,,{title_sub}",
    ]
    y_map = {1: 355, 2: 425, 3: 495, 4: 565, 5: 635}
    for rank in range(1, 6):
        c = rank_colors[rank]
        ev.append(f"Dialogue: 0,{t0},{t1},Rank,,0,0,0,,{{\\pos(45,{y_map[rank]})\\c{c}&}}{rank}.")
    for rank, label, start_sec in rank_timings:
        c = rank_colors.get(rank, white)
        ev.append(
            f"Dialogue: 2,{ass_time(start_sec)},{t1},Rank,,0,0,0,,"
            f"{{\\pos(45,{y_map[rank]})\\c{c}&\\t(0,140,\\fscx118\\fscy118)\\t(140,280,\\fscx100\\fscy100)}}{rank}. {label}"
        )

    lines = group_lines(words, max_chars=ed.get("subtitle_max_chars", 14))
    for idx, line in enumerate(lines):
        flags = emphasis_flags([w[2] for w in line], emphasis)
        st = line[0][0]
        en = max(line[-1][1], st + 0.15)
        if idx + 1 < len(lines):
            en = min(en, max(lines[idx + 1][0][0], st + 0.1))
        else:
            en = max(en, total)
        parts = [f"{{\\c{emph if flags[j] else white}&}}{tok[2].strip()}" for j, tok in enumerate(line)]
        ev.append(f"Dialogue: 1,{ass_time(st)},{ass_time(en)},Sub,,0,0,0,,{''.join(parts)}")
    return "\n".join(head + ev) + "\n"


def create_top5_video(
    cfg: dict[str, Any],
    video_id: str,
    title_top: str,
    title_sub: str,
    items: list[dict[str, Any]],
    out_name: str,
    emphasis: list[str] | None = None,
    bgm_query: str = "",
    palette_idx: int = 0,
) -> Path:
    """1本の元動画から5区間を切り出し、5位→1位のTOP5ランキングショート動画を生成する。

    items: [{"rank": 5, "label": "...", "start": 96.0, "end": 111.5}, ...] (再生順)
    """
    ff = ffmpeg_bin(cfg)
    wd = resolve_path(cfg["paths"]["work_dir"]) / "top5" / safe_filename(out_name)
    wd.mkdir(parents=True, exist_ok=True)
    palette = cfg["palettes"][palette_idx % len(cfg["palettes"])]

    cut_paths: list[Path] = []
    rank_timings: list[tuple[int, str, float]] = []
    all_words: list[tuple[Any, ...]] = []
    emph = emphasis or []
    cur = 0.0
    seg_offset = 0
    for i, it in enumerate(items):
        src = download_section(cfg, video_id, it["start"], it["end"], wd / f"part{i}_src.mp4")
        cut = wd / f"part{i}_cut.mp4"
        normalize_clip(cfg, src, cut)
        dur = probe_duration(ff, cut)
        # クリップごとに個別に文字起こし・翻訳し、結合後のオフセットで同期させる（ズレ防止）
        part_words = subtitle_tokens(cfg, cut, emph, f"{title_top} {title_sub} {it['label']}")
        max_seg = -1
        for w in part_words:
            st = min(w[0] + cur, cur + dur - 0.05)
            en = min(max(w[1] + cur, st + 0.05), cur + dur)
            sid = (w[3] if len(w) > 3 else 0) + seg_offset
            max_seg = max(max_seg, sid)
            all_words.append((st, en, w[2], sid))
        seg_offset = max_seg + 1
        rank_timings.append((it["rank"], it["label"], cur))
        cur += dur
        cut_paths.append(cut)

    combined = wd / "combined.mp4"
    concat_many(cfg, cut_paths, combined)
    total = probe_duration(ff, combined)
    tail_pad = cfg["editor"].get("tail_pad_sec", 0.2)
    trim_end = min(total, max(w[1] for w in all_words) + tail_pad) if all_words else total
    ass = build_top5_ass(all_words, title_top, title_sub, rank_timings, emph, palette, trim_end, cfg["editor"])
    (wd / "subs.ass").write_text(ass, encoding="utf-8")

    bgm_path = None
    if cfg["editor"].get("bgm_enabled", False) and bgm_query:
        from modules.bgm import fetch_bgm

        bgm_path = fetch_bgm(cfg, bgm_query)
    delogo_vf = "delogo=x=1:y=705:w=225:h=105,delogo=x=850:y=705:w=229:h=105"
    se_times = [t for _r, _l, t in rank_timings if t > 0.1]
    render_vertical(
        cfg, wd, "combined.mp4", "subs.ass", "final.mp4", 0, palette,
        trim_end=trim_end, bgm_path=bgm_path, video_y=720,
        extra_vf=delogo_vf, se_times=se_times,
    )

    out_dir = resolve_path(cfg["paths"].get("output_dir", "output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{safe_filename(out_name)}.mp4"
    shutil.move(str(wd / "final.mp4"), str(out))
    return out
