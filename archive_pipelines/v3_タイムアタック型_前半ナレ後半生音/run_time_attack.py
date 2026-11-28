"""タイムアタック型ショート動画 全自動パイプライン（素材準備 → Step1台本 → Step2-4音声同期・2段階Mix・UI/字幕レンダリング → DB/ストック登録）.

使い方:
  python pipelines/run_time_attack.py
  python pipelines/run_time_attack.py --url "https://www.youtube.com/watch?v=..."
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from db.database import connect, init_db
from modules import script_gen, uploader, watcher
from modules.config import ffmpeg_bin, load_settings, log, resolve_path, ytdlp_cmd
from modules.editor import probe_duration
from pipelines.extract import download_source_video, transcribe_with_whisper
from pipelines.run_explainer import next_stock_number, safe_filename_part
from pipelines.scout import record_used_angle, run_scout
from pipelines.time_attack_engine import TimeAttackRenderResult, render_time_attack_video
from pipelines.time_attack_script import generate_time_attack_meta, run_time_attack_script


def _extract_video_id(url_or_id: str) -> str:
    s = (url_or_id or "").strip()
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{6,})", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", s):
        return s
    return "custom"


def _pick_source_candidate(cfg: dict[str, Any], con: sqlite3.Connection | None) -> tuple[str, str]:
    """--url 未指定時に 1_ネタ倉庫 の未使用ローカル動画、または scout.py から 1 本選定する。"""
    used_ta_vids: set[str] = set()
    if con is not None:
        rows = con.execute("SELECT DISTINCT video_id FROM clips WHERE clip_type='time_attack'").fetchall()
        used_ta_vids = {str(r[0]) for r in rows}

    sources_root = resolve_path(cfg["paths"]["sources_dir"])
    if sources_root.exists():
        for d in sorted(sources_root.iterdir()):
            if not d.is_dir():
                continue
            vid = d.name.split("_", 1)[0]
            if not vid or vid in used_ta_vids:
                continue
            mp4s = list(d.glob("*.mp4"))
            if mp4s and mp4s[0].stat().st_size > 10_000:
                return f"https://www.youtube.com/watch?v={vid}", d.name.split("_", 1)[1].replace("_", " ") if "_" in d.name else vid

    scout_res = run_scout(per_channel=12, out_json=resolve_path("work/time_attack_scout_latest.json"))
    selected = scout_res.get("selected") or []
    if not selected:
        raise RuntimeError("タイムアタック型向けの元動画候補を取得できませんでした")
    return str(selected[0]["url"]), str(selected[0].get("title") or "")


def _fetch_video_metadata(
    cfg: dict[str, Any],
    url: str,
    vid: str,
    con: sqlite3.Connection | None,
    fallback_title: str = "",
) -> tuple[str, str]:
    """元動画のタイトルとチャンネル名 (source_credit) を取得する。"""
    title = fallback_title
    channel = ""

    if con is not None:
        vrow = con.execute("SELECT title FROM videos WHERE video_id=?", (vid,)).fetchone()
        if vrow and vrow["title"]:
            title = title or str(vrow["title"])

    # ローカルの 1_ネタ倉庫 フォルダ名も補助参照
    sources_root = resolve_path(cfg["paths"]["sources_dir"])
    if sources_root.exists():
        for d in sorted(sources_root.glob(f"{vid}_*")):
            if d.is_dir():
                guessed = d.name[len(vid) + 1:].replace("_", " ").strip()
                if guessed and not title:
                    title = guessed
                break

    try:
        proc = subprocess.run(
            ytdlp_cmd(cfg) + ["--dump-json", "--skip-download", "--no-playlist", url],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            obj = json.loads(proc.stdout.splitlines()[0])
            title = str(obj.get("title") or title).strip()
            channel = str(obj.get("channel") or obj.get("uploader") or "").strip()
    except Exception:
        pass

    if not channel:
        # タイトルから番組名・チャンネルらしきヒントを抽出、無ければ YouTube
        if "vladtv" in title.lower():
            channel = "djvlad"
        elif "breakfast club" in title.lower():
            channel = "Breakfast Club Power 105.1 FM"
        elif "hot 97" in title.lower() or "ebro" in title.lower():
            channel = "HOT 97"
        elif "drink champs" in title.lower():
            channel = "Drink Champs"
        elif "big boy" in title.lower():
            channel = "BigBoyTV"
        elif "nardwuar" in title.lower():
            channel = "NardwuarServiette"
        else:
            channel = "YouTube"
    return (title or vid), channel


def _prepare_source_and_whisper(
    cfg: dict[str, Any],
    url: str,
    vid: str,
    job_dir: Path,
    whisper_model: str,
) -> tuple[Path, list[dict[str, Any]]]:
    """source.mp4 と whisper_segments.json を準備（既存キャッシュ・1_ネタ倉庫を高速再利用）。"""
    job_dir.mkdir(parents=True, exist_ok=True)
    src_mp4 = job_dir / "source.mp4"
    if not (src_mp4.exists() and src_mp4.stat().st_size > 10_000):
        ex_src = resolve_path(f"work/explainer_jobs/{vid}/source.mp4")
        local_src = watcher.find_local_source_mp4(cfg, vid)
        if ex_src.exists() and ex_src.stat().st_size > 10_000:
            log.info("既存キャッシュ動画を再利用: %s -> %s", ex_src, src_mp4)
            shutil.copy2(ex_src, src_mp4)
        elif local_src is not None and local_src.exists() and local_src.stat().st_size > 10_000:
            log.info("1_ネタ倉庫のローカル動画を再利用: %s -> %s", local_src, src_mp4)
            shutil.copy2(local_src, src_mp4)
        else:
            download_source_video(url, src_mp4)

    seg_cache = job_dir / "whisper_segments.json"
    if not seg_cache.exists():
        ex_seg = resolve_path(f"work/explainer_jobs/{vid}/whisper_segments.json")
        if ex_seg.exists():
            log.info("既存 Whisper キャッシュを再利用: %s", ex_seg)
            shutil.copy2(ex_seg, seg_cache)
    segments = transcribe_with_whisper(src_mp4, job_dir, model_size=whisper_model)
    if not segments:
        raise RuntimeError("Whisper による文字起こし結果が空でした")
    return src_mp4, segments


def generate_time_attack_thumbnail(
    ff: str,
    rendered_mp4: Path,
    render_res: TimeAttackRenderResult,
    job_dir: Path | None = None,
) -> Path | None:
    """完成動画のドロップ開始直後フレームからサムネイル画像を抽出・保存する。"""
    if not rendered_mp4.exists() or rendered_mp4.stat().st_size < 1000:
        return None
    sample_sec = min(
        max(0.2, render_res.total_duration - 0.4),
        render_res.setup_duration + min(1.2, max(0.3, render_res.drop_duration * 0.25)),
    )
    out_thumb = rendered_mp4.with_name(f"{rendered_mp4.stem}_サムネ.jpg")
    job_thumb = (job_dir / "thumbnail.jpg") if job_dir else out_thumb
    job_thumb.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-ss", f"{sample_sec:.2f}",
            "-i", str(rendered_mp4),
            "-frames:v", "1",
            "-vf", "eq=contrast=1.05:saturation=1.08",
            "-q:v", "2",
            str(job_thumb),
        ],
        check=True,
    )
    if job_thumb.resolve() != out_thumb.resolve():
        shutil.copy2(job_thumb, out_thumb)
    log.info("タイムアタック型サムネイル生成完了: %s", out_thumb.name)
    return out_thumb


def _read_ta_rendered_lines(job_dir: Path, script_data: dict[str, Any]) -> list[dict[str, Any]]:
    """build/subs.ass からタイムライン表示行を抽出する。"""
    ass_p = job_dir / "build" / "subs.ass"
    if ass_p.exists():
        def _to_sec(s: str) -> float:
            h, m, sec = s.strip().split(":")
            return round(int(h) * 3600 + int(m) * 60 + float(sec), 2)

        rows: list[dict[str, Any]] = []
        for raw in ass_p.read_text(encoding="utf-8").splitlines():
            if not raw.startswith("Dialogue:"):
                continue
            parts = raw.split(",", 9)
            if len(parts) == 10 and parts[3].strip() in ("Narrator", "Original"):
                txt = re.sub(r"\{[^}]*\}", "", parts[9]).replace("\\N", " ").strip()
                if txt:
                    rows.append({"start_sec": _to_sec(parts[1]), "end_sec": _to_sec(parts[2]), "ja": txt})
        if rows:
            return rows

    nar_txt = str(script_data.get("narration_phase", {}).get("text") or "")
    t_dur = float(script_data.get("narration_phase", {}).get("target_duration_sec") or 12.0)
    rows = [{"start_sec": 0.0, "end_sec": round(t_dur, 2), "ja": nar_txt}]
    for cap in script_data.get("drop_captions_yellow") or []:
        st = round(t_dur + float(cap.get("offset_sec", 1.0)), 2)
        en = round(st + float(cap.get("duration_sec", 2.0)), 2)
        rows.append({"start_sec": st, "end_sec": en, "ja": str(cap.get("text", ""))})
    return rows


def register_time_attack_clip(
    cfg: dict[str, Any],
    con: sqlite3.Connection,
    *,
    video_id: str,
    source_title: str,
    script_data: dict[str, Any],
    meta_data: dict[str, Any],
    render_res: TimeAttackRenderResult,
    output_path: Path,
    job_dir: Path,
) -> int:
    """タイムアタック型動画を clips テーブル (clip_type='time_attack') に登録し、サムネ・互換YAML・_投稿文.txt を生成する。"""
    ht = script_data.get("header_title") or {}
    title_sub = str(ht.get("line1_yellow") or "").strip()
    title_main = str(ht.get("line2_red") or "").strip()
    headline = f"{title_sub} {title_main}".strip()
    title = str(meta_data.get("youtube_title") or headline or source_title or video_id).strip()[:40]

    artist = str(meta_data.get("artist") or "HIPHOP").strip()
    artist_en = str(meta_data.get("artist_en") or "").strip()
    raw_tags = meta_data.get("hashtags") or []
    emph_list: list[str] = []
    for t in raw_tags:
        tag = re.sub(r"^#+", "", str(t).strip()).replace(" ", "")
        if tag and tag.lower() != "shorts" and tag not in emph_list:
            emph_list.append(tag)
    for fb in (artist.replace("・", ""), artist_en, "HIPHOP"):
        c = str(fb or "").strip().replace(" ", "")
        if c and c not in emph_list:
            emph_list.append(c)
    emph_list = emph_list[:6]
    emphasis_json = json.dumps(emph_list, ensure_ascii=False)

    bgm_track = str(script_data.get("narration_phase", {}).get("bgm_track") or "tense_minimal_01.mp3")
    source_credit = str(script_data.get("source_credit") or "YouTube")
    body_desc = str(meta_data.get("description") or script_data.get("narration_phase", {}).get("text") or title).strip()
    description = f"{body_desc}\n\n引用元：{source_credit}".strip()

    ff = ffmpeg_bin(cfg)
    thumb_path = generate_time_attack_thumbnail(ff, output_path, render_res, job_dir=job_dir)
    end_sec = round(max(1.0, render_res.total_duration), 2)
    hook_end = round(render_res.setup_duration, 2)

    con.execute(
        "INSERT OR IGNORE INTO videos(video_id, playlist_id, title, duration, status) VALUES (?, 'time_attack', ?, ?, 'analyzed')",
        (video_id, source_title or title, end_sec),
    )

    existing = con.execute(
        "SELECT id FROM clips WHERE output_path=? OR (video_id=? AND clip_type='time_attack') ORDER BY id DESC LIMIT 1",
        (str(output_path), video_id),
    ).fetchone()

    if existing is not None:
        clip_id = int(existing["id"])
        con.execute(
            """UPDATE clips
               SET start_sec=0.0, end_sec=?, hook_start=0.0, hook_end=?,
                   title=?, headline=?, title_sub=?, title_main=?, emphasis=?,
                   description=?, bgm_query=?, clip_type='time_attack', status='edited',
                   output_path=?, error=NULL
               WHERE id=?""",
            (
                end_sec, hook_end, title, headline, title_sub or None, title_main or None,
                emphasis_json, description, bgm_track, str(output_path), clip_id,
            ),
        )
    else:
        cur = con.execute(
            """INSERT INTO clips(
                   video_id, start_sec, end_sec, hook_start, hook_end,
                   title, headline, title_sub, title_main, emphasis, description,
                   palette_idx, zoom_idx, status, viral_score, viral_reason,
                   bgm_query, clip_type, output_path
               ) VALUES (?, 0.0, ?, 0.0, ?, ?, ?, ?, ?, ?, ?, 0, 0, 'edited', 95, 'タイムアタック型（前半AIナレーション＋後半生音声ドロップ）', ?, 'time_attack', ?)""",
            (
                video_id, end_sec, hook_end, title, headline, title_sub or None, title_main or None,
                emphasis_json, description, bgm_track, str(output_path),
            ),
        )
        clip_id = int(cur.lastrowid)

    row = con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
    full_description = uploader.build_description(cfg, row) if row is not None else description
    rendered_lines = _read_ta_rendered_lines(job_dir, script_data)
    compat_script = {
        "video_id": video_id,
        "source_title": source_title,
        "source_credit": source_credit,
        "format": "time_attack",
        "viral_score": 95,
        "story_check": {
            "setup": str(script_data.get("narration_phase", {}).get("text") or ""),
            "punchline": " / ".join(str(c.get("text", "")) for c in (script_data.get("drop_captions_yellow") or [])),
            "is_complete": True,
            "viral_reason": "タイムアタック型（前半AIナレーション＋後半生音声ドロップ・0秒カット）",
        },
        "title": title,
        "title_sub": title_sub,
        "title_main": title_main,
        "headline": headline,
        "bgm_query": bgm_track,
        "emphasis_words": emph_list,
        "hashtags": [f"#{t}" for t in emph_list] + ["#Shorts"],
        "description": description,
        "full_description": full_description,
        "thumbnail": {
            "file_name": thumb_path.name if thumb_path else "",
            "path": str(thumb_path) if thumb_path else "",
        },
        "timing": {
            "setup_duration": render_res.setup_duration,
            "drop_duration": render_res.drop_duration,
            "total_duration": render_res.total_duration,
            "atempo_applied": render_res.atempo_applied,
        },
        "rendered_lines": rendered_lines,
        "time_attack_script": script_data,
    }
    saved_script = script_gen.save_clip_script(cfg, clip_id, compat_script)
    con.execute("UPDATE clips SET script_path=? WHERE id=?", (str(saved_script), clip_id))

    row = con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
    if row is not None:
        uploader.write_clip_post_txt(cfg, row, output_path)
    return clip_id


def run_full_time_attack(
    *,
    url: str | None = None,
    job_name: str | None = None,
    whisper_model: str = "base",
    out_file: str | None = None,
    force_script: bool = False,
    cfg: dict[str, Any] | None = None,
    con: sqlite3.Connection | None = None,
) -> Path:
    """タイムアタック型ショート動画の完全生成パイプラインを実行する。"""
    cfg = cfg or load_settings()
    fallback_title = ""
    if not url:
        url, fallback_title = _pick_source_candidate(cfg, con)
        log.info("① タイムアタック元動画選定: %s (%s)", fallback_title, url)

    vid = _extract_video_id(url)
    if vid == "custom":
        raise ValueError(f"YouTube動画IDを解釈できませんでした: {url}")
    if "youtube.com" not in url and "youtu.be" not in url:
        url = f"https://www.youtube.com/watch?v={vid}"

    job_dir = resolve_path(f"work/time_attack_jobs/{job_name or vid}")
    job_dir.mkdir(parents=True, exist_ok=True)

    source_title, source_credit = _fetch_video_metadata(cfg, url, vid, con, fallback_title=fallback_title)
    src_mp4, segments = _prepare_source_and_whisper(cfg, url, vid, job_dir, whisper_model)

    script_path = job_dir / "script.json"
    if script_path.exists() and not force_script:
        script_data = json.loads(script_path.read_text(encoding="utf-8"))
        log.info("既存タイムアタック script.json を使用: %s", script_path)
    else:
        script_data = run_time_attack_script(
            video_id=vid,
            source_mp4=src_mp4,
            segments=segments,
            source_title=source_title,
            source_credit=source_credit,
            job_dir=job_dir,
            cfg=cfg,
        )
        log.info("Step 1 完了: drop=[%.2f..%.2f], setup_clips=%d, has_embedded_subs=%s",
                 script_data["timeline"]["drop_clip"]["start"],
                 script_data["timeline"]["drop_clip"]["end"],
                 len(script_data["timeline"]["setup_clips"]),
                 script_data["has_embedded_subs"])

    meta_path = job_dir / "meta.json"
    if meta_path.exists() and not force_script:
        meta_data = json.loads(meta_path.read_text(encoding="utf-8"))
    else:
        meta_data = generate_time_attack_meta(script_data, source_title=source_title, cfg=cfg)
        meta_path.write_text(json.dumps(meta_data, ensure_ascii=False, indent=2), encoding="utf-8")

    output_dir = resolve_path(cfg["paths"]["output_dir"])
    ht = script_data.get("header_title") or {}
    raw_title = str(meta_data.get("youtube_title") or f"{ht.get('line1_yellow', '')}_{ht.get('line2_red', '')}" or source_title)
    title_part = safe_filename_part(raw_title)
    artist_part = safe_filename_part(str(meta_data.get("artist") or "HIPHOP"), max_len=16)

    if out_file:
        out_mp4 = resolve_path(out_file)
    else:
        existing_out: Path | None = None
        if con is not None:
            erow = con.execute(
                "SELECT output_path FROM clips WHERE video_id=? AND clip_type='time_attack' AND output_path IS NOT NULL ORDER BY id DESC LIMIT 1",
                (vid,),
            ).fetchone()
            if erow and erow["output_path"]:
                existing_out = resolve_path(erow["output_path"])
        elif cfg.get("paths", {}).get("db"):
            db_path = resolve_path(cfg["paths"]["db"])
            if db_path.exists():
                with connect(db_path) as tmp_con:
                    erow = tmp_con.execute(
                        "SELECT output_path FROM clips WHERE video_id=? AND clip_type='time_attack' AND output_path IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (vid,),
                    ).fetchone()
                    if erow and erow["output_path"]:
                        existing_out = resolve_path(erow["output_path"])
        if existing_out is not None:
            out_mp4 = existing_out
        else:
            num = next_stock_number(output_dir, cfg=cfg)
            out_mp4 = output_dir / f"{num:03d}_{title_part}_{artist_part}.mp4"

    render_res = render_time_attack_video(
        script_data=script_data,
        source_mp4=src_mp4,
        build_dir=job_dir / "build",
        out_mp4=out_mp4,
        cfg=cfg,
    )

    if con is not None:
        cid = register_time_attack_clip(
            cfg, con, video_id=vid, source_title=source_title,
            script_data=script_data, meta_data=meta_data,
            render_res=render_res, output_path=out_mp4, job_dir=job_dir,
        )
        con.commit()
        uploader.export_video_ledger(cfg, con)
        log.info("DB/台帳登録完了: clip_id=%d (clip_type=time_attack)", cid)
    elif cfg.get("paths", {}).get("db"):
        db_path = resolve_path(cfg["paths"]["db"])
        init_db(db_path)
        with connect(db_path) as own_con:
            cid = register_time_attack_clip(
                cfg, own_con, video_id=vid, source_title=source_title,
                script_data=script_data, meta_data=meta_data,
                render_res=render_res, output_path=out_mp4, job_dir=job_dir,
            )
            own_con.commit()
            uploader.export_video_ledger(cfg, own_con)
            log.info("DB/台帳登録完了: clip_id=%d (clip_type=time_attack)", cid)

    record_used_angle(f"[TA] {artist_part}: {title_part}")
    return out_mp4


def run_time_attack_batch(
    cfg: dict[str, Any],
    *,
    url: str | None = None,
    limit: int | None = None,
    whisper_model: str | None = None,
    force_script: bool = False,
    con: sqlite3.Connection | None = None,
) -> list[Path]:
    """設定または --limit に従ってタイムアタック型動画を連続生成する。"""
    ta_cfg = cfg.get("time_attack") or {}
    wm = whisper_model or str(ta_cfg.get("whisper_model", "base"))
    if url:
        return [run_full_time_attack(url=url, whisper_model=wm, force_script=force_script, cfg=cfg, con=con)]
    count = limit if limit is not None else int(ta_cfg.get("edit_per_run", 1))
    outputs: list[Path] = []
    for _ in range(max(0, count)):
        outputs.append(run_full_time_attack(url=None, whisper_model=wm, force_script=force_script, cfg=cfg, con=con))
    return outputs


if __name__ == "__main__":
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="タイムアタック型ショート動画 全自動パイプライン")
    ap.add_argument("--url", default=None, help="対象YouTube動画URLまたはvideo_id（省略時は自動選定）")
    ap.add_argument("--job-name", default=None, help="作業ディレクトリ名")
    ap.add_argument("--whisper-model", default="base")
    ap.add_argument("--out-file", default=None, help="出力MP4パスを明示指定")
    ap.add_argument("--force-script", action="store_true", help="既存script.jsonがあっても再生成する")
    args = ap.parse_args()
    out = run_full_time_attack(
        url=args.url,
        job_name=args.job_name,
        whisper_model=args.whisper_model,
        out_file=args.out_file,
        force_script=args.force_script,
    )
    print("GENERATED:", out)
