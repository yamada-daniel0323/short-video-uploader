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


def compute_keep_segments(
    silences: list[tuple[float, float]],
    duration: float,
    keep: float,
    pad_after: float | None = None,
) -> list[tuple[float, float]]:
    """無音区間リストから残す区間を算出する。
    発話終了後（無音開始 s 側）には pad_after、発話開始前（無音終了 e 側）には keep の余白を残して語尾切れを防ぐ。
    """
    after = keep if pad_after is None else pad_after
    segs: list[tuple[float, float]] = []
    cur = 0.0
    for s, e in silences:
        end = min(s + after, e)
        if end - cur > 0.05:
            segs.append((cur, end))
        cur = max(e - keep, end)
    if duration - cur > 0.05:
        segs.append((cur, duration))
    return segs or [(0.0, duration)]


def pad_segment_bounds(
    segs: list[tuple[float, float, str]],
    idx: int,
    pad_before: float = 0.12,
    pad_after: float = 0.22,
    total_dur: float | None = None,
) -> tuple[float, float]:
    """指定セグメント idx の前後に余白 (pad_before=0.10〜0.15s, pad_after=0.20〜0.25s) を追加する。
    隣接セグメントと重複する場合は中間点で分割し、語尾の余韻を残しつつ隣の発話が混入しないようにする。
    """
    st, en, _t = segs[idx]
    p_start = max(0.0, st - max(0.0, pad_before))
    if idx > 0:
        prev_end = segs[idx - 1][1]
        if p_start < prev_end:
            p_start = min(st, (prev_end + st) / 2.0)

    p_end = en + max(0.0, pad_after)
    if idx + 1 < len(segs):
        next_start = segs[idx + 1][0]
        if p_end > next_start:
            p_end = max(en, (en + next_start) / 2.0)
    if total_dur is not None and total_dur > 0:
        p_end = min(p_end, total_dur)
    return (round(p_start, 4), round(max(p_start + 0.1, p_end), 4))


def build_audio_edge_fade(seg_dur: float, fade_sec: float = 0.03) -> str:
    """カット境界のクリックノイズ（プツッという音）を除去するための極短(30ms)フェードイン・アウトフィルタ。"""
    if fade_sec <= 0 or seg_dur <= fade_sec * 2.5:
        return "anull"
    out_st = max(0.0, seg_dur - fade_sec)
    return f"afade=t=in:st=0:d={fade_sec:.3f},afade=t=out:st={out_st:.3f}:d={fade_sec:.3f}"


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
              bottom_comment: str | None = None, cta_text: str | None = None,
              annotation_start: float | None = None,
              title_sub: str | None = None, title_main: str | None = None,
              annotations: list[tuple[float, float, str]] | None = None) -> str:
    """参考ショート風レイアウトのASS (PlayResX: 1080, PlayResY: 1920):
    - 上部タイトル2段: HeadSub(上段・人物/状況・14字以内・白・小さめ) + Head(下段・強い引き・10字以内・アクセント色・大きめ)
    - メイン字幕(Sub): Alignment=2, MarginV=640
    - 注釈(Annotation) & コメント誘導(Cta): Alignment=2, MarginV=520
    """
    from modules.analyzer import normalize_annotation, normalize_cta

    emph = hex_to_ass(palette["emphasis"])
    white = hex_to_ass("#FFFFFF")
    black = hex_to_ass("#000000")
    font, bold_font = ed["font_name"], ed.get("title_font_name", ed["font_name"])
    sub_margin_v = int(ed.get("subtitle_margin_v", 640))
    sub_max_chars = int(ed.get("title_sub_max_chars", 12))
    main_max_chars = int(ed.get("title_main_max_chars", 12))
    tsub = (title_sub or "").replace("\\N", " ").splitlines()[0].strip()[:sub_max_chars] if title_sub else ""
    tmain = (title_main or "").replace("\\N", " ").splitlines()[0].strip()[:main_max_chars] if title_main else ""
    head_sub_size = int(ed.get("title_sub_font_size", ed.get("title_font_size", 86)))
    head_sub_margin_v = int(ed.get("title_sub_margin_v", 175))
    head_main_size = int(ed.get("title_main_font_size", ed.get("title_font_size", 86)))
    head_margin_v = int(ed.get("title_main_margin_v", 285) if tsub else ed.get("title_margin_v", 200))
    sub_color = hex_to_ass(palette.get("title_sub", "#2979FF"))
    sub_outline = hex_to_ass(palette.get("title_sub_outline", "#FFFFFF"))
    main_color = hex_to_ass(palette["title"])
    main_outline = hex_to_ass(palette["title_outline"])
    ann_margin_v = int(ed.get("annotation_margin_v", 520))
    cta_margin_v = int(ed.get("cta_margin_v", 520))
    ann_font_size = max(34, min(38, int(ed.get("annotation_font_size", 36))))
    ann_outline = float(ed.get("annotation_outline", 1.5))
    cta_font_size = int(ed.get("cta_font_size", 54))
    fmt = ("Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,"
           "Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,"
           "MarginL,MarginR,MarginV,Encoding")
    head = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "WrapStyle: 2", "",
        "[V4+ Styles]", fmt,
        f"Style: Sub,{font},{ed['subtitle_font_size']},{white},{white},{black},&H80000000,1,0,0,0,100,100,0,0,1,6,2,2,30,30,{sub_margin_v},1",
        f"Style: HeadSub,{bold_font},{head_sub_size},{sub_color},{white},{sub_outline},&H00000000,1,0,0,0,100,100,1,0,1,9,3,8,15,15,{head_sub_margin_v},1",
        f"Style: Head,{bold_font},{head_main_size},{main_color},{white},{main_outline},&H00000000,1,0,0,0,100,100,1,0,1,9,3,8,15,15,{head_margin_v},1",
        f"Style: Annotation,{font},{ann_font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,{ann_outline:g},0,2,30,30,{ann_margin_v},1",
        f"Style: Cta,{bold_font},{cta_font_size},{hex_to_ass(palette['cta'])},{white},{hex_to_ass(palette['cta_outline'])},&H00000000,1,0,0,0,100,100,2,0,1,8,3,2,30,30,{cta_margin_v},1",
        "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    t0, t1 = ass_time(0), ass_time(total)
    ev: list[str] = []
    if tsub:
        ev.append(f"Dialogue: 0,{t0},{t1},HeadSub,,0,0,0,,{tsub}")
    main_text = tmain if tmain else wrap_headline(headline, ed.get("title_wrap", 10))
    ev.append(f"Dialogue: 0,{t0},{t1},Head,,0,0,0,,{main_text}")

    # 注釈（Annotation）: 複数タイムスタンプ指定があれば動的表示、無ければ bottom_comment を冒頭5秒間表示
    max_ann_end = total - 4.0
    if annotations:
        prev_end = -1.0
        for st_a, en_a, txt_a in sorted(annotations, key=lambda x: x[0]):
            ann = normalize_annotation(txt_a, max_len=22)
            if not ann:
                continue
            a_start = max(0.0, float(st_a), prev_end + 0.2)
            a_end = min(float(en_a), max_ann_end)
            if a_end > a_start + 0.4:
                ev.append(f"Dialogue: 0,{ass_time(a_start)},{ass_time(a_end)},Annotation,,0,0,0,,{{\\fad(200,300)}}{ann}")
                prev_end = a_end
    else:
        ann = normalize_annotation(bottom_comment, max_len=22)
        if ann:
            a_start = float(ed.get("annotation_start_sec", 2.0) if annotation_start is None else annotation_start)
            a_dur = min(float(ed.get("annotation_duration_sec", 5.0)), 5.0)
            a_end = min(a_start + a_dur, max_ann_end)
            if a_end > a_start + 0.2:
                ev.append(f"Dialogue: 0,{ass_time(a_start)},{ass_time(a_end)},Annotation,,0,0,0,,{{\\fad(200,300)}}{ann}")

    # コメント誘導（CTA）: 15文字以内の短い問いかけ、ラスト3.5秒に下の黒余白へフェードイン表示
    if ed.get("cta_enabled", True):
        cta_max = int(ed.get("cta_max_chars", 15))
        cta = normalize_cta(cta_text, max_len=cta_max, default=ed.get("cta_text", ""))
        if cta:
            cta_last = float(ed.get("cta_last_sec", 3.5))
            cta_st = max(0.0, total - cta_last)
            if total > cta_st + 0.1:
                ev.append(f"Dialogue: 0,{ass_time(cta_st)},{t1},Cta,,0,0,0,,{{\\fad(250,0)}}{cta}")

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
    """sources/ に保存済みの元動画 .mp4 があればそこから高速切り出しし、無ければ yt-dlp で区間DLする。"""
    import time
    from modules import watcher

    local_mp4 = watcher.find_local_source_mp4(cfg, video_id)
    if local_mp4 is not None:
        dst = out.with_suffix(".mp4")
        ff = ffmpeg_bin(cfg)
        log.info("保存済みネタ動画(%s)から区間切り出し: %.1fs〜%.1fs", local_mp4.name, start, end)
        run([
            ff, "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(local_mp4),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k",
            str(dst),
        ])
        return dst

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
    """無音区間をカット（前後に余白を確保＋各カット境界に30ms音声フェード適用）し、1920x1080/30fps に正規化する。"""
    ff, ed = ffmpeg_bin(cfg), cfg["editor"]
    dur = probe_duration(ff, src)
    pad_before = float(ed.get("cut_padding_before", ed.get("silence_keep_sec", 0.12)))
    pad_after = float(ed.get("cut_padding_after", 0.22))
    edge_fade = float(ed.get("cut_audio_fade_sec", 0.03))
    segs = compute_keep_segments(
        detect_silences(ff, src, ed["silence_noise_db"], ed["silence_min_sec"]),
        dur,
        keep=pad_before,
        pad_after=pad_after,
    )
    parts = []
    for i, (a, b) in enumerate(segs):
        seg_dur = max(0.05, b - a)
        afade = build_audio_edge_fade(seg_dur, fade_sec=edge_fade)
        af_tail = f",{afade}" if afade != "anull" else ""
        parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}]")
        parts.append(f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS{af_tail}[a{i}]")
    ins = "".join(f"[v{i}][a{i}]" for i in range(len(segs)))
    parts.append(f"{ins}concat=n={len(segs)}:v=1:a=1[vc][ac]")
    parts.append(f"[vc]{NORM_V.format(fps=FPS)}[v]")
    parts.append(f"[ac]{NORM_A}[a]")
    script = dst.with_suffix(".filter.txt")
    script.write_text(";\n".join(parts), encoding="utf-8")
    run([ff, "-y", "-i", str(src), "-filter_complex_script", str(script), "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(dst)])
    log.info("無音カット: %.1fs → %d 区間 (pad=-%.2fs/+%.2fs, fade=%.2fs)", dur, len(segs), pad_before, pad_after, edge_fade)


def normalize_hook(cfg: dict[str, Any], src: Path, dst: Path, hook_sec: float) -> None:
    ff = ffmpeg_bin(cfg)
    edge_fade = float(cfg.get("editor", {}).get("cut_audio_fade_sec", 0.03))
    afade = build_audio_edge_fade(hook_sec, fade_sec=edge_fade)
    af_tail = f",{afade}" if afade != "anull" else ""
    run([ff, "-y", "-i", str(src), "-t", f"{hook_sec:.2f}",
         "-vf", NORM_V.format(fps=FPS), "-af", f"{NORM_A}{af_tail},apad", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "18", "-c:a", "aac", "-b:a", "192k", "-shortest", str(dst)])


def trim_hook_segment(cfg: dict[str, Any], src: Path, start: float, end: float, dst: Path) -> None:
    """正規化済み本編から (start〜end) で映像を切り出し、PTSを0起点にリセット＋先頭・末尾に30ms音声フェードを掛ける。"""
    ff = ffmpeg_bin(cfg)
    dur = max(0.1, end - start)
    edge_fade = float(cfg.get("editor", {}).get("cut_audio_fade_sec", 0.03))
    afade = build_audio_edge_fade(dur, fade_sec=edge_fade)
    af_tail = f",{afade}" if afade != "anull" else ""
    run([ff, "-y", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{dur:.3f}",
         "-vf", "setpts=PTS-STARTPTS," + NORM_V.format(fps=FPS),
         "-af", f"asetpts=PTS-STARTPTS,{NORM_A}{af_tail},apad",
         "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "18", "-c:a", "aac", "-b:a", "192k", "-shortest", str(dst)])


def select_valid_hook_bounds(
    segs: list[tuple[float, float, str]],
    hook_segment_id: int | None,
    min_dur: float = 1.5,
    max_dur: float = 3.5,
    min_offset: float = 10.0,
    pad_before: float = 0.0,
    pad_after: float = 0.0,
    total_dur: float | None = None,
) -> tuple[int, float, float] | None:
    """faster-whisper のセグメントから Gemini が選んだ hook_segment_id の文境界を取得し、
    開始時刻が min_offset(10秒)以降、質問文や途中切れ文以外、かつ発話長が min_dur〜max_dur (1.5秒〜3.5秒) の範囲内かを強制検証する。
    pad_before / pad_after が指定されている場合は隣接セグメントと重ならない余白付きの (hook_segment_id, start, end) を返す。
    """
    from modules.analyzer import is_question_or_noise

    if not segs or hook_segment_id is None:
        return None
    if not (0 <= hook_segment_id < len(segs)):
        return None
    st, en, text = segs[hook_segment_id]
    clean_t = text.strip()
    if is_question_or_noise(clean_t):
        log.info("フック候補(%s)が質問文または非発話のためフック先出しをスキップ", clean_t)
        return None
    incomplete_tails = (" to", " and", " but", " or", " the", " a", " an", " that", " if", " so", " because", " pretty")
    low = clean_t.rstrip(".,!?;:").lower()
    if clean_t.endswith(",") or any(low.endswith(tail) for tail in incomplete_tails):
        log.info("フック候補(%s)が文の途中切れのためフック先出しをスキップ", clean_t)
        return None
    if st < min_offset:
        log.info("フック開始位置(%.2fs)が冒頭%.1fs未満のためフック先出しをスキップ", st, min_offset)
        return None
    dur = en - st
    if not (min_dur <= dur <= max_dur):
        log.info("フック長(%.2fs)が許容範囲(%.1f〜%.1fs)外のためフック先出しをスキップ", dur, min_dur, max_dur)
        return None
    if pad_before > 0 or pad_after > 0:
        p_st, p_en = pad_segment_bounds(segs, hook_segment_id, pad_before=pad_before, pad_after=pad_after, total_dur=total_dur)
        return (hook_segment_id, p_st, p_en)
    return (hook_segment_id, st, en)


def build_hook_flash_filter(
    flash_sec: float = 0.15,
    flash_color: str = "white",
    has_se: bool = False,
    edge_fade_sec: float = 0.03,
) -> str:
    """フック(0) + 0.15秒フラッシュ(無音バッファ/SE) + 本編(1) を結合する ffmpeg filter_complex 文字列を生成する。
    フック末尾と本編先頭にも極短フェードを適用して境界のクリックノイズと音声衝突を防ぐ。
    """
    c = "black" if str(flash_color).lower() == "black" else "white"
    fl_v = f"color=c={c}:s=1920x1080:r={FPS}:d={flash_sec:.3f},format=yuv420p[fv]"
    if has_se:
        se_fade = build_audio_edge_fade(flash_sec, fade_sec=min(0.02, flash_sec / 4))
        se_tail = f",{se_fade}" if se_fade != "anull" else ""
        fl_a = f"[2:a]{NORM_A},apad,atrim=0:{flash_sec:.3f},asetpts=PTS-STARTPTS{se_tail}[fa]"
    else:
        fl_a = f"anullsrc=r=48000:cl=stereo:d={flash_sec:.3f}[fa]"
    main_in_fade = f"[1:a]afade=t=in:st=0:d={edge_fade_sec:.3f}[a1];" if edge_fade_sec > 0 else "[1:a]anull[a1];"
    return f"{fl_v};{fl_a};{main_in_fade}[0:v][0:a][fv][fa][1:v][a1]concat=n=3:v=1:a=1[v][a]"


def concat_hook_with_flash(cfg: dict[str, Any], hook_path: Path, main_path: Path, dst: Path) -> float:
    """フックと本編の結合部分に 0.15秒の白フラッシュ（または黒フレーム）を挟んで結合し、フラッシュ秒数を返す。"""
    ff = ffmpeg_bin(cfg)
    ed = cfg.get("editor", {})
    flash_sec = float(ed.get("hook_flash_sec", 0.15))
    flash_color = str(ed.get("hook_flash_color", "white"))
    se_cfg = ed.get("hook_se_path", "")
    se_path = resolve_path(se_cfg) if se_cfg else None
    has_se = bool(se_path and se_path.exists())
    fcomplex = build_hook_flash_filter(flash_sec=flash_sec, flash_color=flash_color, has_se=has_se)
    inputs = ["-i", str(hook_path), "-i", str(main_path)]
    if has_se and se_path is not None:
        inputs += ["-i", str(se_path)]
    run([ff, "-y", *inputs, "-filter_complex", fcomplex, "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(dst)])
    return flash_sec


def shift_words_for_hook(
    words: list[tuple[float, float, str, int]],
    hook_seg_id: int,
    hook_start: float,
    hook_end: float,
    flash_sec: float = 0.15,
) -> list[tuple[float, float, str, int]]:
    """フック先出し分(hook_dur)を冒頭に配置し、本編トークンを hook_dur + flash_sec 後ろへシフトする。"""
    hook_dur = round(max(0.0, hook_end - hook_start), 4)
    offset = round(hook_dur + flash_sec, 4)
    hook_words: list[tuple[float, float, str, int]] = []
    for st, en, phrase, sid in words:
        if sid == hook_seg_id:
            hst = round(max(0.0, st - hook_start), 4)
            hen = round(min(hook_dur, max(hst + 0.05, en - hook_start)), 4)
            hook_words.append((hst, hen, phrase, -1))
    shifted = [(round(st + offset, 4), round(en + offset, 4), phrase, sid) for st, en, phrase, sid in words]
    return hook_words + shifted


def normalize_clip(cfg: dict[str, Any], src: Path, dst: Path) -> None:
    """無音カットをせず、1920x1080/30fps・48kHzステレオへ正規化する（先頭・末尾に30ms音声フェード適用で結合ノイズ防止）。"""
    ff = ffmpeg_bin(cfg)
    dur = probe_duration(ff, src)
    edge_fade = float(cfg.get("editor", {}).get("cut_audio_fade_sec", 0.03))
    afade = build_audio_edge_fade(dur, fade_sec=edge_fade)
    af_tail = f",{afade}" if afade != "anull" else ""
    run([ff, "-y", "-i", str(src), "-vf", NORM_V.format(fps=FPS), "-af", f"{NORM_A}{af_tail}",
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


def split_word_segments(words: list[Any], pause: float = 0.28, max_words: int = 9) -> list[tuple[float, float, str]]:
    """Whisperの単語タイムスタンプを、ポーズや文末・句読点・語数上限で短い発話単位へ分割する（長文の要約抜け防止）。"""
    out: list[tuple[float, float, str]] = []
    cur: list[Any] = []
    for w in words:
        if not w.word.strip():
            continue
        if cur:
            prev_word = cur[-1].word.strip()
            gap = w.start - cur[-1].end
            is_punct = bool(re.search(r"[.!?]$", prev_word))
            is_comma_split = len(cur) >= 6 and (bool(re.search(r"[,;:]$", prev_word)) or gap >= 0.15)
            is_max_split = len(cur) >= max_words and gap >= 0.08
            if gap >= pause or is_punct or is_comma_split or is_max_split:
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
    segments, _ = model.transcribe(
        str(media),
        language=w["language"],
        word_timestamps=True,
        vad_filter=False,
        condition_on_previous_text=False,
    )
    out: list[tuple[float, float, str]] = []
    for s in segments:
        if s.words:
            out.extend(split_word_segments(list(s.words)))
        elif s.text.strip():
            out.append((s.start, s.end, s.text.strip()))
    return out


def extract_audio_bytes(cfg: dict[str, Any], media: Path, max_bytes: int = 4_000_000) -> bytes | None:
    """翻訳精度向上のため、動画から軽量モノラルMP3を抽出してバイト列で返す（失敗時はNone）。"""
    tmp = media.with_suffix(".gemini.mp3")
    try:
        run([ffmpeg_bin(cfg), "-y", "-i", str(media), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(tmp)],
            check=False)
        if tmp.exists() and 0 < tmp.stat().st_size <= max_bytes:
            return tmp.read_bytes()
    except Exception as e:  # noqa: BLE001
        log.warning("Gemini用音声抽出をスキップ: %s", e)
    finally:
        tmp.unlink(missing_ok=True)
    return None


def subtitle_tokens(cfg: dict[str, Any], media: Path, emphasis: list[str], title: str = "") -> list[tuple[float, float, str, int]]:
    """書き起こし → 日本語フレーズへ翻訳 → (開始, 終了, フレーズ, セグメントID) の列。"""
    from modules.translate import translate_segments

    return translate_segments(cfg, transcribe_segments(cfg, media), emphasis, title)


def build_video_crop_filter(ed: dict[str, Any], zoom_idx: int) -> str:
    """5:4クロップ前に base_zoom(1.06倍) ズームを入れて左右端・下端の元動画ロゴ見切れを消すフィルタ文字列を返す。"""
    base_zoom = max(1.0, float(ed.get("base_zoom", 1.06)))
    crop_expr = f"crop=ih*5/4/{base_zoom:.4f}:ih/{base_zoom:.4f}"
    zoom = ZOOM_PATTERNS[zoom_idx % len(ZOOM_PATTERNS)]
    if ed.get("zoom_enabled", False):
        return (f"{crop_expr},scale=1620:1296,"
                f"zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x864:fps={FPS}")
    return f"{crop_expr},scale=1080:864"


def render_vertical(cfg: dict[str, Any], workdir: Path, combined: str, ass: str, out: str,
                    zoom_idx: int, palette: dict[str, str], trim_end: float | None = None,
                    bgm_path: Path | None = None, video_y: int | None = None,
                    extra_vf: str = "", se_times: list[float] | None = None) -> None:
    """参考ショート風: 1080x1920黒背景に16:9素材を1.06倍ズーム＋5:4(1080x864)中央クロップして overlay=0:440 配置＋ASS焼き込み。"""
    ed = cfg["editor"]
    vy = int(ed.get("video_y", 440) if video_y is None else video_y)
    bg = palette.get("bg", "#000000").lstrip("#")
    fontdir = ""
    if cfg["paths"].get("font_dir"):
        fd = str(resolve_path(cfg["paths"]["font_dir"])).replace("\\", "/").replace(":", "\\:")
        fontdir = f":fontsdir='{fd}'"
    video = build_video_crop_filter(ed, zoom_idx)
    if extra_vf:
        video = f"{video},{extra_vf}"
    chain = (
        f"[0:v]setpts=PTS-STARTPTS,{video},"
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
    """1クリップを完成まで編集し、出力パスを返す。台本YAMLがあればそれを優先適用し、確定字幕・注釈も台本へ記録する。"""
    from modules.script_gen import build_script_dict, load_clip_script, save_clip_script
    from modules.translate import translate_segments_with_meta

    c = dict(con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone())
    script_path_str = c.get("script_path")
    script_data = load_clip_script(script_path_str)
    if script_data is None:
        sdir = resolve_path(cfg.get("paths", {}).get("scripts_dir", "scripts"))
        found = sorted(sdir.glob(f"{clip_id:03d}_*.yaml")) if sdir.exists() else []
        if found:
            script_path_str = str(found[0])
            script_data = load_clip_script(script_path_str)
    if script_data:
        scenes = script_data.get("scenes") or []
        if scenes:
            c["start_sec"] = float(scenes[0].get("start_sec", c["start_sec"]))
            c["end_sec"] = float(scenes[0].get("end_sec", c["end_sec"]))
        for k in ("title", "title_sub", "title_main", "headline", "cta_text", "bottom_comment", "bgm_query", "description"):
            if k in script_data and script_data[k] is not None:
                c[k] = script_data[k]
        if script_data.get("emphasis_words") is not None:
            c["emphasis"] = json.dumps(script_data["emphasis_words"], ensure_ascii=False)

    clip_type = c.get("clip_type") or "single"
    wd = resolve_path(cfg["paths"]["work_dir"]) / "clips" / str(clip_id)
    wd.mkdir(parents=True, exist_ok=True)
    palette = cfg["palettes"][c["palette_idx"] % len(cfg["palettes"])]
    emphasis = json.loads(c["emphasis"])
    vrow = con.execute("SELECT title FROM videos WHERE video_id=?", (c["video_id"],)).fetchone()
    vtitle = (vrow["title"] if vrow else "") or ""
    bg_note = (script_data or {}).get("background_research") or ""
    dlg_ja = " / ".join(
        str(d.get("ja") or "").strip() for d in ((script_data or {}).get("dialogue") or []) if d.get("ja")
    )
    clip_context = " / ".join(
        x for x in (c["title"], c.get("description", ""), c.get("viral_reason", ""), bg_note,
                    f"台本訳: {dlg_ja}" if dlg_ja else "")
        if x
    )
    ed = cfg.get("editor", {})
    pad_before = float(ed.get("cut_padding_before", 0.12))
    pad_after = float(ed.get("cut_padding_after", 0.22))

    seamless = (
        clip_type != "ranking"
        and ed.get("loop_seamless", False)
        and (c["hook_start"] - c["start_sec"] >= 5.0)
        and (c["end_sec"] - c["hook_start"] >= 5.0)
    )
    if seamless:
        # 無限ループ構成: [後半(hook_start〜end)] → [前半(start〜hook_start)] の順で結合
        p1_dl = download_section(cfg, c["video_id"], max(0.0, c["hook_start"] - pad_before), c["end_sec"] + pad_after, wd / "part1_src.mp4")
        p2_dl = download_section(cfg, c["video_id"], max(0.0, c["start_sec"] - pad_before), c["hook_start"] + pad_after, wd / "part2_src.mp4")
        cut_silence(cfg, p1_dl, wd / "part1_cut.mp4")
        cut_silence(cfg, p2_dl, wd / "part2_cut.mp4")
        concat_parts(cfg, wd / "part1_cut.mp4", wd / "part2_cut.mp4", wd / "combined.mp4")
        concat_parts(cfg, wd / "part2_cut.mp4", wd / "part1_cut.mp4", wd / "main_cut.mp4")
        cleanup: tuple[Path, ...] = (p1_dl, p2_dl, wd / "part1_cut.mp4", wd / "part2_cut.mp4", wd / "combined.mp4")
        w_segs = transcribe_segments(cfg, wd / "combined.mp4")
        audio_bytes = extract_audio_bytes(cfg, wd / "combined.mp4")
        words, meta = translate_segments_with_meta(
            cfg, w_segs, emphasis, vtitle, context_summary=clip_context, audio_bytes=audio_bytes
        )
    else:
        from modules.analyzer import clamp_end_to_sentence, parse_json3

        max_clip_sec = min(float(cfg["gemini"].get("max_clip_sec", 55)), 55.0)
        min_clip_sec = float(cfg["gemini"].get("min_clip_sec", 20))
        start_s = float(c["start_sec"])
        end_s = float(c["end_sec"])
        if end_s - start_s > max_clip_sec:
            sub_files = sorted((resolve_path(cfg["paths"]["work_dir"]) / "subs").glob(f"{c['video_id']}*.json3"))
            sub_segs = parse_json3(sub_files[0]) if sub_files else None
            clamped = clamp_end_to_sentence(start_s, end_s, max_clip_sec, min_clip_sec, sub_segs)
            end_s = clamped if clamped is not None else (start_s + max_clip_sec)
            log.info("最大尺(%.0fs)制限により終了秒をクランプ: %.2fs → %.2fs", max_clip_sec, float(c["end_sec"]), end_s)
            con.execute("UPDATE clips SET end_sec=? WHERE id=?", (end_s, clip_id))
        dl_start = max(0.0, start_s - pad_before)
        dl_end = end_s + pad_after
        main_dl = download_section(cfg, c["video_id"], dl_start, dl_end, wd / "main_src.mp4")
        cut_silence(cfg, main_dl, wd / "main_cut.mp4")
        main_dur = probe_duration(ffmpeg_bin(cfg), wd / "main_cut.mp4")
        w_segs = transcribe_segments(cfg, wd / "main_cut.mp4")
        # 55秒以内の文境界で本編セグメントを切り、終了後に pad_after の余白を残す
        cut_segs = [s for s in w_segs if s[1] <= max_clip_sec]
        if cut_segs and cut_segs[-1][1] >= min_clip_sec:
            w_segs = cut_segs
            target_end = min(main_dur, w_segs[-1][1] + pad_after)
            if target_end + 0.25 < main_dur:
                trim_hook_segment(cfg, wd / "main_cut.mp4", 0.0, target_end, wd / "main_trimmed.mp4")
                shutil.move(str(wd / "main_trimmed.mp4"), str(wd / "main_cut.mp4"))
                main_dur = probe_duration(ffmpeg_bin(cfg), wd / "main_cut.mp4")
        audio_bytes = extract_audio_bytes(cfg, wd / "main_cut.mp4")
        words, meta = translate_segments_with_meta(
            cfg, w_segs, emphasis, vtitle, context_summary=clip_context, audio_bytes=audio_bytes
        )

        # clip_type == 'ranking' のときはコード側でフック先出しを強制オフ
        hook_enabled = (clip_type != "ranking") and bool(ed.get("hook_enabled", True))
        hook_min = float(cfg["gemini"].get("hook_min_sec", 1.5))
        hook_max = float(cfg["gemini"].get("hook_max_sec", 3.5))
        hook_offset = float(cfg["gemini"].get("hook_min_offset_sec", 10.0))
        hook_bounds = (
            select_valid_hook_bounds(
                w_segs, meta.get("hook_segment_id"),
                min_dur=hook_min, max_dur=hook_max, min_offset=hook_offset,
                pad_before=pad_before, pad_after=pad_after, total_dur=main_dur,
            )
            if hook_enabled else None
        )
        if hook_bounds is not None:
            h_sid, h_start, h_end = hook_bounds
            trim_hook_segment(cfg, wd / "main_cut.mp4", h_start, h_end, wd / "hook.mp4")
            flash_sec = concat_hook_with_flash(cfg, wd / "hook.mp4", wd / "main_cut.mp4", wd / "combined.mp4")
            words = shift_words_for_hook(words, h_sid, h_start, h_end, flash_sec=flash_sec)
            con.execute("UPDATE clips SET hook_start=?, hook_end=? WHERE id=?", (h_start, h_end, clip_id))
            cleanup = (main_dl, wd / "hook.mp4", wd / "combined.mp4")
        else:
            shutil.copy2(str(wd / "main_cut.mp4"), str(wd / "combined.mp4"))
            cleanup = (main_dl, wd / "combined.mp4")

    total = probe_duration(ffmpeg_bin(cfg), wd / "combined.mp4")
    tail_pad = cfg["editor"].get("tail_pad_sec", 0.2)
    max_total_sec = min(float(cfg["gemini"].get("max_clip_sec", 55)), 55.0)
    trim_end = min(total, max_total_sec, (max(w[1] for w in words) + tail_pad) if words else total)
    bottom = (
        c["bottom_comment"]
        if ("bottom_comment" in c.keys() and c["bottom_comment"])
        else meta.get("annotation") or None
    )
    cta_val = (
        c["cta_text"]
        if ("cta_text" in c.keys() and c["cta_text"])
        else meta.get("cta_text") or None
    )
    tsub_val = (
        c["title_sub"]
        if ("title_sub" in c.keys() and c["title_sub"])
        else meta.get("title_sub") or None
    )
    tmain_val = (
        c["title_main"]
        if ("title_main" in c.keys() and c["title_main"])
        else meta.get("title_main") or c["headline"]
    )
    seg_start_map: dict[int, float] = {}
    for w_st, _w_en, _w_txt, w_sid in words:
        if w_sid >= 0 and w_sid not in seg_start_map:
            seg_start_map[w_sid] = float(w_st)
    timed_annotations: list[tuple[float, float, str]] = []
    if bottom:
        ann_s = float(ed.get("annotation_start_sec", 2.0))
        ann_d = min(float(ed.get("annotation_duration_sec", 5.0)), 5.0)
        timed_annotations.append((ann_s, ann_s + ann_d, str(bottom)))
    seen_ann_texts = {str(bottom).strip()} if bottom else set()
    for ta in (meta.get("annotations") or []):
        txt = str(ta.get("text") or "").strip()
        sid = ta.get("seg_id")
        if not txt or txt in seen_ann_texts or sid not in seg_start_map:
            continue
        seen_ann_texts.add(txt)
        st_a = seg_start_map[sid]
        dur_a = float(ta.get("duration_sec", 3.5))
        timed_annotations.append((st_a, st_a + dur_a, txt))
    ass = build_ass(words, c["headline"], emphasis, palette, trim_end, cfg["editor"],
                    bottom_comment=bottom, cta_text=cta_val,
                    title_sub=tsub_val, title_main=tmain_val,
                    annotations=timed_annotations or None)
    (wd / "subs.ass").write_text(ass, encoding="utf-8")
    bgm_path = None
    if cfg["editor"].get("bgm_enabled", False) and "bgm_query" in c.keys() and c["bgm_query"]:
        from modules.bgm import fetch_bgm

        bgm_path = fetch_bgm(cfg, c["bgm_query"])
    render_vertical(cfg, wd, "combined.mp4", "subs.ass", "final.mp4", c["zoom_idx"], palette,
                    trim_end=trim_end, bgm_path=bgm_path)

    for f in cleanup:
        f.unlink(missing_ok=True)
    out_dir = resolve_path(cfg["paths"].get("output_dir", "2_未投稿ストック"))
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{clip_id:03d}_{safe_filename(c['title'])}.mp4"
    shutil.move(str(wd / "final.mp4"), str(out))
    con.execute(
        "UPDATE clips SET status='edited', raw_path=?, output_path=?, start_sec=?, end_sec=?, title=?,"
        " headline=?, bottom_comment=?, cta_text=?, title_sub=?, title_main=?, error=NULL WHERE id=?",
        (str(wd / "main_cut.mp4"), str(out), c["start_sec"], c["end_sec"], c["title"],
         c["headline"], bottom, cta_val, tsub_val, tmain_val, clip_id),
    )
    if script_data is None:
        script_data = build_script_dict(
            video_id=c["video_id"],
            source_title=vtitle or c["video_id"],
            clip_data={**c, "clip_type": clip_type, "bottom_comment": bottom or "", "cta_text": cta_val or "",
                       "title_sub": tsub_val or "", "title_main": tmain_val or "", "emphasis_words": emphasis},
        )
    script_data["rendered_annotations"] = [
        {"start_sec": round(float(st_a), 2), "end_sec": round(float(en_a), 2), "text": str(txt_a)}
        for st_a, en_a, txt_a in timed_annotations
    ]
    script_data["rendered_lines"] = [
        {"start_sec": round(float(ln[0][0]), 2), "end_sec": round(float(ln[-1][1]), 2), "ja": "".join(x[2].strip() for x in ln)}
        for ln in group_lines(words, max_chars=cfg["editor"].get("subtitle_max_chars", 14)) if ln
    ]
    saved_script = save_clip_script(cfg, clip_id, script_data)
    con.execute("UPDATE clips SET script_path=? WHERE id=?", (str(saved_script), clip_id))
    updated_row = con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
    if updated_row is not None:
        from modules.uploader import write_clip_post_txt

        write_clip_post_txt(cfg, updated_row, out)
    return out


def resolve_edit_limit(cfg: dict[str, Any], con: sqlite3.Connection, limit: int | None = None) -> int | None:
    """今回の edit で作成する最大成功本数を決定する（None=全件, 0=ストック上限到達につきスキップ）。"""
    if limit is not None:
        return limit
    acfg = cfg.get("automation", {})
    per_run = int(acfg.get("edit_per_run", 0))
    target_stock = int(acfg.get("target_draft_stock", 0))
    eff: int | None = per_run if per_run > 0 else None
    if target_stock > 0:
        draft_cnt = con.execute("SELECT COUNT(*) FROM clips WHERE status='edited'").fetchone()[0]
        remain = max(0, target_stock - draft_cnt)
        eff = remain if eff is None else min(eff, remain)
    return eff


def edit_pending(cfg: dict[str, Any], con: sqlite3.Connection, limit: int | None = None) -> int:
    from modules import watcher

    eff_limit = resolve_edit_limit(cfg, con, limit=limit)
    if eff_limit == 0:
        log.info("未公開ストックが上限(target_draft_stock)に達しているため新規編集をスキップします")
        return 0
    raw_rows = con.execute(
        "SELECT id, video_id, viral_score FROM clips WHERE status='planned' ORDER BY viral_score DESC, id ASC"
    ).fetchall()
    # 1_ネタ倉庫 に元動画(.mp4)が保存済みのネタを最優先し、次に viral_score の高い順で編集する
    rows = sorted(
        raw_rows,
        key=lambda r: (watcher.find_local_source_mp4(cfg, r["video_id"]) is not None, int(r["viral_score"]), -int(r["id"])),
        reverse=True,
    )
    done = 0
    for r in rows:
        if eff_limit is not None and done >= eff_limit:
            break
        try:
            out = edit_clip(cfg, con, r["id"])
            done += 1
            log.info("編集完了 (%d%s) clip=%s → %s", done, f"/{eff_limit}" if eff_limit else "", r["id"], out)
        except Exception as e:  # noqa: BLE001
            log.error("編集失敗 clip=%s: %s", r["id"], e)
            con.execute("UPDATE clips SET status='failed', error=? WHERE id=?", (str(e)[:500], r["id"]))
        con.commit()
    return done


def parse_ass_subtitle_lines(ass_text: str) -> list[str]:
    """ASS テキストから Sub スタイルの字幕行（タグ除去済み）を抽出する。"""
    lines: list[str] = []
    for raw in ass_text.splitlines():
        if raw.startswith("Dialogue:") and ",Sub," in raw:
            parts = raw.split(",", 9)
            if len(parts) == 10:
                clean = re.sub(r"\{[^}]*\}", "", parts[9]).strip()
                lines.append(clean)
    return lines


def update_ass_text_fields(
    ass_text: str,
    title_sub: str | None = None,
    title_main: str | None = None,
    bottom_comment: str | None = None,
    cta_text: str | None = None,
    sub_lines: list[str] | None = None,
) -> str:
    """ASS ファイルの HeadSub / Head / Annotation / Cta / Sub テキストを安全に書き換える。"""
    out_lines: list[str] = []
    sub_idx = 0
    for raw in ass_text.splitlines():
        if not raw.startswith("Dialogue:"):
            out_lines.append(raw)
            continue
        parts = raw.split(",", 9)
        if len(parts) != 10:
            out_lines.append(raw)
            continue
        style = parts[3]
        if style == "HeadSub" and title_sub is not None:
            parts[9] = title_sub.strip()
        elif style == "Head" and title_main is not None:
            parts[9] = title_main.strip()
        elif style == "Annotation" and bottom_comment is not None:
            txt = bottom_comment.strip()
            parts[9] = f"{{\\fad(200,300)}}{txt}" if txt else ""
            if not txt:
                continue
        elif style == "Cta" and cta_text is not None:
            txt = cta_text.strip()
            parts[9] = f"{{\\fad(250,0)}}{txt}" if txt else ""
            if not txt:
                continue
        elif style == "Sub" and sub_lines is not None and sub_idx < len(sub_lines):
            new_sub = sub_lines[sub_idx].strip()
            sub_idx += 1
            if new_sub:
                parts[9] = new_sub
        out_lines.append(",".join(parts))
    return "\n".join(out_lines) + "\n"


def parse_ass_time(s: str) -> float:
    """ASS 時刻文字列 'H:MM:SS.cs' を秒数へ変換する。"""
    parts = s.strip().split(":")
    if len(parts) != 3:
        return 0.0
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])


def shift_ass_timings(ass_text: str, trim_start: float, trim_end: float) -> str:
    """main_cut トリミング [trim_start, trim_end] に合わせて ASS の時間軸をシフト・調整する。"""
    new_dur = max(0.5, trim_end - trim_start)
    out_lines: list[str] = []
    for raw in ass_text.splitlines():
        if not raw.startswith("Dialogue:"):
            out_lines.append(raw)
            continue
        parts = raw.split(",", 9)
        if len(parts) != 10:
            out_lines.append(raw)
            continue
        style = parts[3]
        st = parse_ass_time(parts[1])
        en = parse_ass_time(parts[2])
        if style in ("HeadSub", "Head", "HeadTop"):
            parts[1] = ass_time(0.0)
            parts[2] = ass_time(min(new_dur, max(en, 10.0)))
        elif style == "Cta":
            cta_len = min(3.5, max(1.0, en - st))
            parts[1] = ass_time(max(0.0, new_dur - cta_len))
            parts[2] = ass_time(new_dur)
        else:
            ns = max(0.0, st - trim_start)
            ne = min(new_dur, en - trim_start)
            if ne <= ns + 0.05:
                continue
            parts[1] = ass_time(ns)
            parts[2] = ass_time(ne)
        out_lines.append(",".join(parts))
    return "\n".join(out_lines) + "\n"


def extract_audio_waveform(cfg: dict[str, Any], video_path: Path, bins: int = 160) -> dict[str, Any]:
    """動画ファイルから音声波形ピーク配列 (0.0..1.0) を高速抽出する。"""
    import array

    ff = ffmpeg_bin(cfg)
    dur = probe_duration(ff, video_path)
    if dur <= 0.1:
        return {"duration": 0.0, "peaks": [0.1] * bins}
    try:
        proc = subprocess.run(
            [ff, "-v", "error", "-i", str(video_path), "-ac", "1", "-ar", "4000", "-f", "s16le", "-vn", "-"],
            capture_output=True,
            check=True,
            timeout=15,
        )
        samples = array.array("h")
        samples.frombytes(proc.stdout)
        n = len(samples)
        if n == 0:
            return {"duration": round(dur, 2), "peaks": [0.05] * bins}
        step = max(1, n // bins)
        raw_peaks: list[int] = []
        for i in range(bins):
            s = i * step
            e = n if i == bins - 1 else min(n, s + step)
            chunk = samples[s:e]
            pk = max((abs(v) for v in chunk), default=0) if chunk else 0
            raw_peaks.append(pk)
        mx = max(raw_peaks) or 1
        peaks = [round(max(0.04, p / mx), 3) for p in raw_peaks]
        return {"duration": round(dur, 2), "peaks": peaks}
    except Exception as e:  # noqa: BLE001
        log.warning("波形抽出フォールバック (%s): %s", video_path.name, e)
        return {"duration": round(dur, 2), "peaks": [0.15] * bins}


def resolve_hook_bounds(
    hook_start: float | None,
    hook_end: float | None,
    clip_start: float,
    clip_end: float,
    main_dur: float,
) -> tuple[float, float] | None:
    """フック区間を main_cut.mp4 内の有効な秒数 (0..main_dur) に正規化する。無効なら None。"""
    if hook_start is None or hook_end is None or main_dur <= 0.5:
        return None
    h_start = float(hook_start)
    h_end = float(hook_end)
    if h_end <= h_start or (h_end - h_start) < 0.5:
        return None
    # 旧データで元動画の絶対秒数が入っている場合は main_cut 内の相対位置へ変換する
    if h_start >= main_dur and clip_start <= h_start < h_end <= clip_end:
        h_start -= float(clip_start)
        h_end -= float(clip_start)
    h_start = max(0.0, min(h_start, main_dur))
    h_end = max(0.0, min(h_end, main_dur))
    if (h_end - h_start) < 0.5 or h_start >= (main_dur - 0.5):
        return None
    return (round(h_start, 2), round(h_end, 2))


def load_clip_ass_fields(cfg: dict[str, Any], clip_id: int) -> dict[str, Any]:
    """work/clips/<clip_id>/subs.ass から現在焼き込まれている字幕行などを読み込む。"""
    wd = resolve_path(cfg["paths"]["work_dir"]) / "clips" / str(clip_id)
    ass_path = wd / "subs.ass"
    main_cut = wd / "main_cut.mp4"
    main_dur = probe_duration(ffmpeg_bin(cfg), main_cut) if main_cut.exists() else None
    if not ass_path.exists():
        return {"can_rerender": False, "sub_lines": [], "main_dur": main_dur}
    return {
        "can_rerender": main_cut.exists(),
        "sub_lines": parse_ass_subtitle_lines(ass_path.read_text(encoding="utf-8")),
        "main_dur": round(main_dur, 2) if main_dur else None,
    }


def rerender_clip_text(
    cfg: dict[str, Any],
    con: sqlite3.Connection,
    clip_id: int,
    title: str | None = None,
    title_sub: str | None = None,
    title_main: str | None = None,
    bottom_comment: str | None = None,
    cta_text: str | None = None,
    sub_lines: list[str] | None = None,
    hook_enabled: bool | None = None,
    hook_start: float | None = None,
    hook_end: float | None = None,
    trim_start: float | None = None,
    trim_end: float | None = None,
) -> Path:
    """既存の main_cut.mp4 と subs.ass を流用し、テキスト・トリミング・フック変更を反映して高速再出力する。"""
    c = con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
    if c is None:
        raise ValueError(f"clip_id={clip_id} が見つかりません")
    wd = resolve_path(cfg["paths"]["work_dir"]) / "clips" / str(clip_id)
    ass_path = wd / "subs.ass"
    main_cut = wd / "main_cut.mp4"
    if not ass_path.exists() or not main_cut.exists():
        raise FileNotFoundError(f"再出力に必要な作業ファイルが見つかりません: {wd}")

    new_title = (title if title is not None else c["title"]).strip() or c["title"]
    new_sub = title_sub.strip() if title_sub is not None else (c["title_sub"] or "")
    new_main = title_main.strip() if title_main is not None else (c["title_main"] or c["headline"] or "")
    new_ann = bottom_comment.strip() if bottom_comment is not None else (c["bottom_comment"] or "")
    new_cta = cta_text.strip() if cta_text is not None else (c["cta_text"] or "")

    updated_ass = update_ass_text_fields(
        ass_path.read_text(encoding="utf-8"),
        title_sub=new_sub if title_sub is not None else None,
        title_main=new_main if title_main is not None else None,
        bottom_comment=new_ann if bottom_comment is not None else None,
        cta_text=new_cta if cta_text is not None else None,
        sub_lines=sub_lines,
    )

    ff = ffmpeg_bin(cfg)
    main_dur = probe_duration(ff, main_cut)
    ts = max(0.0, float(trim_start)) if trim_start is not None else 0.0
    te = min(main_dur, float(trim_end)) if trim_end is not None else main_dur
    if (te - ts) >= 1.0 and (ts > 0.05 or te < main_dur - 0.05):
        trimmed = wd / "main_trimmed.mp4"
        trim_hook_segment(cfg, main_cut, ts, te, trimmed)
        shutil.move(str(trimmed), str(main_cut))
        updated_ass = shift_ass_timings(updated_ass, ts, te)
        main_dur = probe_duration(ff, main_cut)
        con.execute(
            "UPDATE clips SET start_sec=?, end_sec=? WHERE id=?",
            (round(float(c["start_sec"]) + ts, 2), round(float(c["start_sec"]) + te, 2), clip_id),
        )
    ass_path.write_text(updated_ass, encoding="utf-8")

    ed = cfg.get("editor", {})
    if hook_enabled is False:
        hook_bounds = None
    else:
        raw_hs = hook_start if hook_start is not None else float(c["hook_start"])
        raw_he = hook_end if hook_end is not None else float(c["hook_end"])
        hook_bounds = resolve_hook_bounds(raw_hs, raw_he, float(c["start_sec"]), float(c["end_sec"]), main_dur)

    combined = wd / "combined.mp4"
    cleanup: list[Path] = [combined]
    if hook_bounds is not None and not ed.get("loop_seamless", False):
        h_start, h_end = hook_bounds
        hook_mp4 = wd / "hook.mp4"
        trim_hook_segment(cfg, main_cut, h_start, h_end, hook_mp4)
        concat_hook_with_flash(cfg, hook_mp4, main_cut, combined)
        cleanup.append(hook_mp4)
        new_hs, new_he = h_start, h_end
    else:
        shutil.copy2(str(main_cut), str(combined))
        new_hs, new_he = (0.0, 0.0) if hook_enabled is False else (float(c["hook_start"]), float(c["hook_end"]))

    total = probe_duration(ff, combined)
    palette = cfg["palettes"][int(c["palette_idx"]) % len(cfg["palettes"])]
    bgm_path = None
    if ed.get("bgm_enabled", False) and c["bgm_query"]:
        from modules.bgm import fetch_bgm

        bgm_path = fetch_bgm(cfg, c["bgm_query"])

    render_vertical(cfg, wd, "combined.mp4", "subs.ass", "final.mp4", int(c["zoom_idx"]), palette, trim_end=total, bgm_path=bgm_path)
    for f in cleanup:
        f.unlink(missing_ok=True)

    out_dir = resolve_path(cfg["paths"].get("output_dir", "2_未投稿ストック"))
    out_dir.mkdir(parents=True, exist_ok=True)
    new_out = out_dir / f"{clip_id:03d}_{safe_filename(new_title)}.mp4"
    old_out = resolve_path(c["output_path"]) if c["output_path"] else None
    if old_out and old_out.exists() and old_out.resolve() != new_out.resolve():
        old_txt = old_out.with_name(f"{old_out.stem}_投稿文.txt")
        old_out.unlink(missing_ok=True)
        old_txt.unlink(missing_ok=True)
    shutil.move(str(wd / "final.mp4"), str(new_out))

    con.execute(
        """UPDATE clips
           SET title=?, title_sub=?, title_main=?, bottom_comment=?, cta_text=?,
               hook_start=?, hook_end=?, output_path=?, error=NULL
           WHERE id=?""",
        (new_title, new_sub or None, new_main or None, new_ann or None, new_cta or None, new_hs, new_he, str(new_out), clip_id),
    )
    row = con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
    if row is not None:
        from modules.uploader import write_clip_post_txt

        write_clip_post_txt(cfg, row, new_out)
    log.info("高速再出力完了 clip=%d → %s", clip_id, new_out)
    return new_out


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
    ed = cfg.get("editor", {})
    pad_before = float(ed.get("cut_padding_before", 0.12))
    pad_after = float(ed.get("cut_padding_after", 0.22))
    for i, it in enumerate(items):
        p_st = max(0.0, float(it["start"]) - pad_before)
        p_en = float(it["end"]) + pad_after
        src = download_section(cfg, video_id, p_st, p_en, wd / f"part{i}_src.mp4")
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


def register_ranking_clip(
    con: sqlite3.Connection,
    plan: dict[str, Any],
    output_path: Path,
    raw_path: Path | None = None,
) -> int:
    """生成済みランキング動画を clips テーブルに clip_type='ranking', status='edited' で登録し clip_id を返す。"""
    from modules.analyzer import normalize_annotation, normalize_cta

    video_id = str(plan["video_id"])
    playlist_id = str(plan.get("playlist_id", "manual_ranking"))
    title_top = str(plan.get("title_top", ""))
    title_sub = str(plan.get("title_sub", ""))
    title = str(plan.get("title") or f"{title_top} {title_sub}".strip() or plan.get("out_name", "TOP5"))
    headline = str(plan.get("headline") or title_sub or title_top or title)[:16]
    items = plan.get("items") or []
    starts = [float(it["start"]) for it in items] if items else [0.0]
    ends = [float(it["end"]) for it in items] if items else [0.0]
    start_sec = min(starts)
    end_sec = max(ends)
    emphasis = json.dumps(plan.get("emphasis") or [], ensure_ascii=False)
    description = str(plan.get("description") or f"{title_top} {title_sub}".strip())
    palette_idx = int(plan.get("palette_idx", 0))
    viral_score = int(plan.get("viral_score", 100))
    bottom_comment = normalize_annotation(plan.get("bottom_comment") or plan.get("annotation"), max_len=22)
    cta_text = normalize_cta(plan.get("cta_text"), max_len=15)
    bgm_query = str(plan.get("bgm_query", ""))

    con.execute(
        "INSERT OR IGNORE INTO videos(video_id, playlist_id, title, status) VALUES (?,?,?,'analyzed')",
        (video_id, playlist_id, title),
    )
    # clip_type == 'ranking' ではフック先出しを強制オフ (hook_start = hook_end = start_sec)
    cur = con.execute(
        """INSERT INTO clips(
               video_id, start_sec, end_sec, hook_start, hook_end, title, headline,
               emphasis, description, palette_idx, zoom_idx, status, viral_score,
               viral_reason, bottom_comment, cta_text, bgm_query, clip_type, raw_path, output_path
           ) VALUES (?,?,?,?,?,?,?,?,?,?,0,'edited',?,?,?,?,?,'ranking',?,?)""",
        (
            video_id, start_sec, end_sec, start_sec, start_sec, title, headline,
            emphasis, description, palette_idx, viral_score,
            "TOP5 ranking", bottom_comment, cta_text, bgm_query,
            str(raw_path) if raw_path else None, str(output_path),
        ),
    )
    return int(cur.lastrowid)


def run_ranking_plan(cfg: dict[str, Any], con: sqlite3.Connection, plan_path: Path) -> Path:
    """YAMLプランからTOP5ランキング動画を生成し、clips テーブルへ clip_type='ranking', status='edited' で登録する。"""
    import copy
    import yaml

    plan = yaml.safe_load(Path(plan_path).read_text(encoding="utf-8"))
    if not isinstance(plan, dict) or "video_id" not in plan or "items" not in plan:
        raise ValueError(f"ランキングYAMLには video_id と items が必須です: {plan_path}")

    # clip_type == 'ranking' のときはコード側でフック先出しを強制オフ
    rank_cfg = copy.deepcopy(cfg)
    rank_cfg.setdefault("editor", {})["hook_enabled"] = False
    rank_cfg["editor"]["loop_seamless"] = False

    title_top = str(plan.get("title_top", ""))
    title_sub = str(plan.get("title_sub", ""))
    out_name = str(plan.get("out_name") or plan.get("title") or f"{title_top}_{title_sub}".strip("_") or "top5")
    out = create_top5_video(
        rank_cfg,
        video_id=str(plan["video_id"]),
        title_top=title_top,
        title_sub=title_sub,
        items=list(plan["items"]),
        out_name=out_name,
        emphasis=list(plan.get("emphasis") or []),
        bgm_query=str(plan.get("bgm_query", "")),
        palette_idx=int(plan.get("palette_idx", 0)),
    )
    wd = resolve_path(rank_cfg["paths"]["work_dir"]) / "top5" / safe_filename(out_name)
    raw = wd / "combined.mp4"
    clip_id = register_ranking_clip(con, plan, out, raw_path=raw if raw.exists() else None)
    log.info("ランキング動画完了 clip=%d → %s", clip_id, out)
    return out
