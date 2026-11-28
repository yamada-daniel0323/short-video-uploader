"""解説型ショート動画 全自動パイプライン（①scout → ②extract → ③script → ④render）.

使い方:
  python pipelines/run_explainer.py
  python pipelines/run_explainer.py --url "https://www.youtube.com/watch?v=..."
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from db.database import connect, init_db
from modules import script_gen, uploader
from modules.bgm import fetch_bgm
from modules.config import ffmpeg_bin, load_settings, log, resolve_path, with_retry, ytdlp_cmd
from modules.editor import ass_time, probe_duration
from pipelines.common_gemini import call_gemini_json
from pipelines.explainer_engine import (
    NarGroup,
    NarPart,
    RealSpec,
    _build_ass_header,
    ass_fontsdir_opt,
    render_explainer_video,
)
from pipelines.extract import run_extract
from pipelines.qc import _extract_whisper_text_for_range, _norm_en_words, run_qc
from pipelines.scout import record_used_angle, run_scout
from pipelines.script import run_script


def next_stock_number(output_dir: Path, cfg: dict[str, Any] | None = None) -> int:
    max_num = 0
    dirs = [output_dir]
    if cfg:
        p = cfg.get("paths", {})
        for k in ("output_dir", "published_dir", "trash_dir"):
            if p.get(k):
                dirs.append(resolve_path(p[k]))
    for d in dict.fromkeys(dirs):
        if d.exists():
            for fp in d.glob("*.mp4"):
                m = re.match(r"^(\d{3})_", fp.name)
                if m:
                    max_num = max(max_num, int(m.group(1)))
    if cfg and cfg.get("paths", {}).get("db"):
        db_p = resolve_path(cfg["paths"]["db"])
        if db_p.exists():
            with connect(db_p) as con:
                row = con.execute("SELECT COALESCE(MAX(id), 0) FROM clips").fetchone()
                if row:
                    max_num = max(max_num, int(row[0]))
    return max_num + 1


def safe_filename_part(text: str, max_len: int = 36) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", text).strip()
    return s[:max_len] or "video"


def split_ja_phrases(text: str, max_chars: int = 13) -> list[str]:
    """テロップ1行が max_chars 以内に収まるよう、改行・句読点・助詞で短いフレーズ列に分割する。"""
    raw_lines = [s.strip() for s in text.replace("\\N", "\n").splitlines() if s.strip()]
    out: list[str] = []
    for seg in raw_lines:
        # まず読点「、」で自然な区切りがあれば分割候補にする
        sub_segs = [x for x in re.split(r"(?<=、)", seg) if x]
        buf = ""
        for sub in sub_segs:
            if buf and len(buf) + len(sub) <= max_chars:
                buf += sub
            else:
                if buf:
                    out.append(buf)
                buf = sub
        if buf:
            out.append(buf)

    # まだ max_chars を超える要素があれば強制的に語境界で細分化する
    final: list[str] = []
    for piece in out:
        rest = piece
        while len(rest) > max_chars:
            target = len(rest) // 2 if len(rest) <= max_chars * 2 else max_chars
            cut = target
            for offset in range(0, min(5, target)):
                for idx in (target - offset, target + offset):
                    if 2 <= idx <= max_chars and idx < len(rest) and rest[idx - 1] in ("、", "。", "は", "が", "を", "に", "で", "と", "の", "」", "）", "て"):
                        cut = idx
                        break
                else:
                    continue
                break
            final.append(rest[:cut])
            rest = rest[cut:]
        if rest:
            final.append(rest)
    return final or [text.strip()]


def split_hook_three_parts(disp_text: str, speak_text: str) -> list[tuple[str, str]]:
    """hook_parts 未指定時のフォールバック：1文フックを3段分に分割する。"""
    chunks = split_ja_phrases(disp_text, max_chars=9)
    while len(chunks) > 3:
        # 一番短い隣接ペアを結合して3個にする
        best_i = min(range(len(chunks) - 1), key=lambda i: len(chunks[i]) + len(chunks[i + 1]))
        chunks[best_i : best_i + 2] = [chunks[best_i] + chunks[best_i + 1]]
    while len(chunks) < 3 and len(max(chunks, key=len)) >= 4:
        idx = max(range(len(chunks)), key=lambda i: len(chunks[i]))
        mid = len(chunks[idx]) // 2
        chunks[idx : idx + 1] = [chunks[idx][:mid], chunks[idx][mid:]]
    while len(chunks) < 3:
        chunks.append(chunks[-1])
    total_chars = max(1, sum(len(c) for c in chunks))
    sp_clean = speak_text.replace("\n", "")
    sp_len = len(sp_clean)
    res: list[tuple[str, str]] = []
    pos = 0
    for i, c in enumerate(chunks):
        end = sp_len if i == len(chunks) - 1 else min(sp_len, pos + round(sp_len * len(c) / total_chars))
        res.append((c, sp_clean[pos:end] or c))
        pos = end
    return res


_NON_PHOTO_KEYWORDS = (
    "drawing", "engraving", "illustration", "sketch", "diagram",
    "map", "page", "book", "coat of arms", "logo", "wordmark", "poster", "banner", "17", "18",
)
_BRIDGE_PHRASES = ("本人が語っている", "本人が明かしている", "当時の懐事情を", "その時の出来事を")
_SELF_VIDEO_MARKERS = {"none", "self_video", "broll", "person_video", "main_video"}


def _norm_image_dedup_key(img_url: str) -> str:
    """Wikimedia/Wikipedia サムネイル幅プレフィックス (/1000px- 等) を除去して重複判定キーを返す。"""
    base = img_url.split("?", 1)[0].rstrip("/").lower()
    fname = base.rsplit("/", 1)[-1]
    fname = re.sub(r"^\d+px-", "", fname)
    return fname or base


def _validate_color_photo(raw: bytes, min_sat: float = 40.0) -> Image.Image | None:
    """有効なカラー実写写真かサイズ・HSV彩度・白抜き/黒抜きロゴ背景除外で検証する。"""
    try:
        im = Image.open(io.BytesIO(raw))
        if im.width < 400 or im.height < 250:
            return None
        rgb = im.convert("RGB")
        hsv = rgb.convert("HSV")
        if ImageStat.Stat(hsv).mean[1] < min_sat:
            return None
        mean_luma = ImageStat.Stat(rgb.convert("L")).mean[0]
        w, h = rgb.size
        sample_pts = ((4, 4), (w - 5, 4), (4, h // 3), (w - 5, h // 3))
        white_corners = 0
        black_corners = 0
        for px, py in sample_pts:
            patch = rgb.crop((max(0, px - 3), max(0, py - 3), min(w, px + 4), min(h, py + 4)))
            mr, mg, mb = ImageStat.Stat(patch).mean[:3]
            if mr > 240.0 and mg > 240.0 and mb > 240.0:
                white_corners += 1
            elif mr < 12.0 and mg < 12.0 and mb < 12.0:
                black_corners += 1
        if white_corners >= 3:
            return None
        if black_corners >= 3 and mean_luma < 45.0:
            return None
        return rgb
    except Exception:
        return None


def _collect_free_photo_candidates(query: str, used_urls: set[str] | None = None, limit: int = 6) -> list[tuple[str, bytes]]:
    """Pexels/Pixabay(任意キー)・Wikimedia(実写)・Flickr(パブリック)からカラー実写候補を集める。"""
    cands: list[tuple[str, bytes]] = []
    seen_local: set[str] = set()
    ua_headers = {"User-Agent": "ShortVideoExplainerBot/1.0"}

    def try_add(img_url: str, extra_headers: dict[str, str] | None = None) -> bool:
        norm_key = _norm_image_dedup_key(img_url)
        if not img_url or img_url in seen_local or norm_key in seen_local:
            return False
        if used_urls is not None and (img_url in used_urls or norm_key in used_urls):
            return False
        seen_local.add(img_url)
        seen_local.add(norm_key)
        try:
            hdrs = dict(ua_headers)
            if extra_headers:
                hdrs.update(extra_headers)
            req = urllib.request.Request(img_url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
            rgb = _validate_color_photo(raw)
            if rgb is None:
                return False
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=92)
            cands.append((img_url, buf.getvalue()))
            return True
        except Exception:
            return False

    # 0. Wikipedia PageImages (実在人物・固有名詞の公式写真を最優先で取得)
    if len(cands) < limit:
        try:
            wiki_api = (
                "https://en.wikipedia.org/w/api.php?"
                + urllib.parse.urlencode({
                    "action": "query",
                    "generator": "search",
                    "gsrsearch": query,
                    "gsrlimit": "3",
                    "prop": "pageimages",
                    "pithumbsize": "1000",
                    "format": "json",
                })
            )
            with urllib.request.urlopen(urllib.request.Request(wiki_api, headers=ua_headers), timeout=8) as r:
                wdata = json.loads(r.read().decode("utf-8"))
            for pg in (wdata.get("query") or {}).get("pages", {}).values():
                u = (pg.get("thumbnail") or {}).get("source")
                if u and try_add(u) and len(cands) >= limit:
                    break
        except Exception:
            pass

    # 1. Optional: Pexels API
    pexels_key = os.environ.get("PEXELS_API_KEY", "").strip()
    if pexels_key and len(cands) < limit:
        try:
            p_url = "https://api.pexels.com/v1/search?" + urllib.parse.urlencode({"query": query, "per_page": 6})
            req = urllib.request.Request(p_url, headers={"Authorization": pexels_key, **ua_headers})
            with urllib.request.urlopen(req, timeout=8) as r:
                for p in json.loads(r.read().decode("utf-8")).get("photos", []):
                    u = (p.get("src") or {}).get("large") or (p.get("src") or {}).get("medium")
                    if u and try_add(u) and len(cands) >= limit:
                        break
        except Exception:
            pass

    # 2. Optional: Pixabay API
    pixabay_key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if pixabay_key and len(cands) < limit:
        try:
            pb_url = "https://pixabay.com/api/?" + urllib.parse.urlencode({
                "key": pixabay_key, "q": query, "image_type": "photo", "per_page": 6, "safesearch": "true",
            })
            with urllib.request.urlopen(urllib.request.Request(pb_url, headers=ua_headers), timeout=8) as r:
                for h in json.loads(r.read().decode("utf-8")).get("hits", []):
                    u = h.get("largeImageURL") or h.get("webformatURL")
                    if u and try_add(u) and len(cands) >= limit:
                        break
        except Exception:
            pass

    # 3. Wikimedia Commons (JPEG実写限定・挿絵/古文書除外・彩度チェック)
    if len(cands) < limit:
        try:
            api = (
                "https://commons.wikimedia.org/w/api.php?"
                + urllib.parse.urlencode({
                    "action": "query",
                    "generator": "search",
                    "gsrnamespace": "6",
                    "gsrsearch": f"{query} filetype:bitmap",
                    "gsrlimit": "15",
                    "prop": "imageinfo",
                    "iiprop": "url|mime",
                    "iiurlwidth": "1024",
                    "format": "json",
                })
            )
            with urllib.request.urlopen(urllib.request.Request(api, headers=ua_headers), timeout=10) as r:
                data = json.loads(r.read().decode("utf-8"))
            for pg in (data.get("query") or {}).get("pages", {}).values():
                title = (pg.get("title") or "").lower()
                if any(b in title for b in _NON_PHOTO_KEYWORDS):
                    continue
                ii = (pg.get("imageinfo") or [{}])[0]
                if ii.get("mime") != "image/jpeg":
                    continue
                img_url = ii.get("thumburl") or ii.get("url")
                if img_url and try_add(img_url) and len(cands) >= limit:
                    break
        except Exception:
            pass

    # 4. Flickr Public Feed (APIキー不要・現代実写)
    if len(cands) < limit:
        try:
            words = [w for w in re.sub(r"[^a-zA-Z0-9\s]", "", query).lower().split() if len(w) > 2]
            tags = ",".join(words[:3]) if words else query
            f_url = "https://www.flickr.com/services/feeds/photos_public.gne?" + urllib.parse.urlencode({
                "format": "json", "nojsoncallback": 1, "tags": tags, "tagmode": "all",
            })
            with urllib.request.urlopen(urllib.request.Request(f_url, headers=ua_headers), timeout=8) as r:
                items = json.loads(r.read().decode("utf-8")).get("items", [])
            for it in items[:6]:
                u = (it.get("media") or {}).get("m", "").replace("_m.jpg", "_b.jpg")
                if u and try_add(u) and len(cands) >= limit:
                    break
        except Exception:
            pass

    return cands


def crop_image_to_9_16_smart(
    im: Image.Image,
    focus_x: float = 0.5,
    focus_y: float = 0.45,
) -> Image.Image:
    """元画像からメイン被写体中心 (focus_x, focus_y) を軸に 9:16 領域を切り抜いて 1080x1920 に整える。"""
    w, h = im.size
    target_ratio = 9 / 16
    fx = max(0.05, min(0.95, float(focus_x)))
    fy = max(0.05, min(0.95, float(focus_y)))
    if w / max(1, h) > target_ratio:
        crop_h = h
        crop_w = max(1, int(round(h * target_ratio)))
        cx = int(round(w * fx))
        left = max(0, min(w - crop_w, cx - crop_w // 2))
        top = 0
    else:
        crop_w = w
        crop_h = max(1, int(round(w / target_ratio)))
        cy = int(round(h * fy))
        top = max(0, min(h - crop_h, cy - crop_h // 2))
        left = 0
    cropped = im.crop((left, top, left + crop_w, top + crop_h))
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
    return cropped.convert("RGB").resize((1080, 1920), resample)


def _build_query_fallbacks(query: str) -> list[str]:
    """4語以上の抽象クエリでヒットしない場合に備え、具体名詞2語・1語へ段階フォールバック列を作る。"""
    q = " ".join(query.strip().split())
    if not q:
        return []
    noise = {
        "hiphop", "hip", "hop", "rapper", "rap", "intense", "confrontation",
        "memorizing", "printed", "drama", "tension", "stressed", "crowded",
        "extras", "behind", "performing", "close", "up", "portrait", "on",
        "in", "at", "with", "of", "the", "and", "no", "from", "to", "a",
    }
    words = [w for w in re.sub(r"[^a-zA-Z0-9\s-]", " ", q).split() if len(w) >= 3]
    core = [w for w in words if w.lower() not in noise] or words
    cands = [q]
    if len(core) >= 2:
        cands.append(f"{core[0]} {core[1]}")
        cands.append(f"{core[-2]} {core[-1]}")
    for w in reversed(core):
        if len(w) >= 4:
            cands.append(w)
    out: list[str] = []
    for c in cands:
        cl = c.strip()
        if cl and cl.lower() not in {x.lower() for x in out}:
            out.append(cl)
    return out[:4]


def select_best_candidate_with_gemini(
    disp_text: str, query: str, candidates: list[tuple[str, bytes]],
) -> tuple[int, float, float]:
    """Gemini Vision でテロップ内容に合う実写画像のインデックスと被写体中心座標 (focus_x, focus_y) を返す。"""
    if not candidates:
        return (-1, 0.5, 0.45)
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return (0, 0.5, 0.45)
    try:
        from google import genai
        from google.genai import types

        cfg = load_settings()
        g = cfg.get("gemini", {})
        client = genai.Client(api_key=api_key)

        parts: list[Any] = [
            f"ショート動画のテロップ『{disp_text}』（検索意図: {query}）の背景として9:16縦長フルスクリーンに切り抜いて使います。\n"
            f"以下の全体候補画像 0〜{len(candidates) - 1} から内容が最も合致し、9:16縦帯で切り抜いた時にメインの被写体（顔や対象物）が見切れずバランスよく収まる画像番号 best_index を選び、"
            "さらに切り抜き枠の中央に据えるべき被写体の中心座標 focus_x (左端0.0〜右端1.0), focus_y (上端0.0〜下端1.0) を返してください。\n"
            "【厳守ルール（ミスマッチ・人物誤認防止）】\n"
            "1. 古い白黒挿絵・セピア調/低彩度の退色写真・無関係な風景・映画タイトルロゴや文字だけのバナー画像は選ばず best_index: -1 を返すこと。\n"
            "2. 人物の行動や衝突・対立・感情（「激しく衝突した」「対応に追われた」「怒り」等）のテロップに対し、無関係な撮影機材・カメラレンズ単体・マイク単体だけの写真は選ばないでください。\n"
            "3. 特定の人物名やその人物の発言（「故バーニー・マックは」「警告の言葉を残した」等）を表すテロップに対し、無関係な別人の顔クローズアップ写真を選ぶと視聴者が本人と誤認するため、該当本人と確信できない無関係な人物の顔アップしか候補にない場合は絶対に選ばず best_index: -1 を返してください。\n"
            "4. 真っ白な背景の人物切り抜き画像も選ばないでください。選外(-1)と判断した場合は reason に理由を書いた上で、必ず best_index フィールド自体を -1 にすること（reasonに不適格と書きながら best_index に 0 以上を返さないこと）。\n"
            'JSON形式のみで返答: {"best_index": int, "focus_x": float, "focus_y": float, "reason": str}'
        ]
        for idx, (_, img_bytes) in enumerate(candidates):
            with Image.open(io.BytesIO(img_bytes)) as im:
                im.thumbnail((448, 448))
                tb = io.BytesIO()
                im.convert("RGB").save(tb, format="JPEG", quality=82)
            parts.append(f"[候補 {idx}]")
            parts.append(types.Part.from_bytes(data=tb.getvalue(), mime_type="image/jpeg"))

        models = [g.get("model", "gemini-3.5-flash-lite")] + list(g.get("fallback_models", ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]))
        for m in dict.fromkeys(models):
            try:
                res = with_retry(
                    lambda model_n=m: client.models.generate_content(
                        model=model_n,
                        contents=parts,
                        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
                    )
                )
                txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", (res.text or "").strip())
                parsed = json.loads(txt)
                idx_val = int(parsed.get("best_index", -1))
                fx = max(0.05, min(0.95, float(parsed.get("focus_x", 0.5))))
                fy = max(0.05, min(0.95, float(parsed.get("focus_y", 0.45))))
                reason = str(parsed.get("reason", ""))
                # Gemini が reason で選外/別人指摘しつつ best_index に 0 以上を返す矛盾を防ぐ
                if idx_val >= 0 and (
                    any(tok in reason for tok in ("-1", "選外", "一致する画像がない", "該当する画像がない", "該当画像なし", "適切な候補がない", "すべて不適格", "全て不適格"))
                    or re.search(rf"候補\s*{idx_val}[^。]*?(?:別人|不適格|無関係)", reason)
                    or ("不適格" in reason and f"候補{idx_val}" not in reason and f"候補 {idx_val}" not in reason)
                ):
                    log.warning("画像判定矛盾補正 [%s]: best_index=%d だが reason が選外示唆のため -1 (%s)", disp_text, idx_val, reason)
                    idx_val = -1
                log.info("画像判定 [%s] -> idx=%d focus=(%.2f,%.2f) (%s)", disp_text, idx_val, fx, fy, reason)
                if 0 <= idx_val < len(candidates):
                    return (idx_val, fx, fy)
                return (-1, 0.5, 0.45)
            except Exception as e:
                log.warning("画像判定失敗 (%s): %s", m, e)
    except Exception as e:
        log.warning("Gemini マルチモーダル判定スキップ: %s", e)
    return (-1, 0.5, 0.45)


def fetch_verified_free_image(
    query: str, disp_text: str, out_path: Path, used_urls: set[str] | None = None,
) -> Path | None:
    """フリー実写画像候補を取得し（必要に応じ段階フォールバック）、Gemini選定＋被写体中心9:16クロップで保存する。"""
    if out_path.exists() and out_path.stat().st_size > 5000:
        return out_path
    for q_try in _build_query_fallbacks(query):
        cands = _collect_free_photo_candidates(q_try, used_urls=used_urls, limit=6)
        if not cands:
            continue
        best_idx, fx, fy = select_best_candidate_with_gemini(disp_text, q_try, cands)
        if best_idx < 0:
            continue
        chosen_url, chosen_bytes = cands[best_idx]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(io.BytesIO(chosen_bytes)) as im:
            smart_9_16 = crop_image_to_9_16_smart(im.convert("RGB"), fx, fy)
            smart_9_16.save(out_path, format="JPEG", quality=92)
        if used_urls is not None:
            used_urls.add(chosen_url)
            used_urls.add(_norm_image_dedup_key(chosen_url))
        return out_path
    return None


def fetch_wikimedia_image(
    query: str, out_path: Path, used_urls: set[str] | None = None, disp_text: str = "",
) -> Path | None:
    """後方互換ラッパー."""
    return fetch_verified_free_image(query, disp_text or query, out_path, used_urls=used_urls)


def ensure_music_clip(
    cfg: dict[str, Any],
    entry: dict[str, Any],
    facts_data: dict[str, Any],
    job_dir: Path,
) -> Path | None:
    """music_clip.mp4 が未存在なら script の query（またはアーティスト代表曲MV）を自動DLする。"""
    music_mp4 = job_dir / "music_clip.mp4"
    if music_mp4.exists() and music_mp4.stat().st_size > 10_000:
        return music_mp4
    query = str(entry.get("query") or "").strip()
    if not query:
        artist = str(facts_data.get("artist_en") or facts_data.get("artist") or "hip hop").strip()
        query = f"{artist} official music video"
    cmd = ytdlp_cmd(cfg) + [
        "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b",
        "--merge-output-format", "mp4",
        "--download-sections", "*30-90",
        "--no-playlist",
        "-o", str(music_mp4),
        f"ytsearch1:{query}",
    ]
    log.info("代表曲MVクリップ取得中: %s", query)
    try:
        subprocess.run(cmd, check=True)
        if music_mp4.exists() and music_mp4.stat().st_size > 10_000:
            return music_mp4
    except Exception as e:
        log.warning("代表曲MVクリップ取得失敗 (%s): %s", query, e)
    return None


def ensure_broll_clips(
    cfg: dict[str, Any],
    script_data: dict[str, Any],
    facts_data: dict[str, Any],
    job_dir: Path,
) -> dict[str, Path]:
    """本人や関連作品のYouTube映像（Bロール）を最大2本自動収集してキャッシュする。"""
    queries = [str(q).strip() for q in (script_data.get("broll_queries") or []) if str(q).strip()]
    if not queries:
        artist = str(facts_data.get("artist_en") or facts_data.get("artist") or "").strip()
        if artist:
            queries = [f"{artist} live performance stage", f"{artist} interview clip"]

    out: dict[str, Path] = {}
    for idx, q in enumerate(queries[:2]):
        key = f"broll_{idx}"
        dst = job_dir / f"{key}.mp4"
        if dst.exists() and dst.stat().st_size > 20_000:
            out[key] = dst
            continue
        cmd = ytdlp_cmd(cfg) + [
            "-f", "bv*[height<=720][ext=mp4]/b[height<=720][ext=mp4]/b",
            "--download-sections", "*20-55",
            "--no-playlist",
            "-o", str(dst),
            f"ytsearch1:{q}",
        ]
        log.info("本人・関連映像(Bロール)取得中 [%s]: %s", key, q)
        try:
            subprocess.run(cmd, check=True)
            if dst.exists() and dst.stat().st_size > 20_000:
                out[key] = dst
        except Exception as e:
            log.warning("Bロール取得失敗 (%s): %s", q, e)
    return out


def _wrap_en_line(text: str, max_chars: int = 48) -> str:
    """英語歌詞が 50文字を超えないよう空白境界で折り返す。"""
    s = text.replace("\\N", " ").strip()
    if len(s) <= max_chars:
        return s
    words = s.split()
    lines: list[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip() if cur else w
        if len(cand) <= max_chars:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w[:max_chars]
    if cur:
        lines.append(cur)
    return "\\N".join(lines)


def _detect_face_opencv(img_bytes: bytes) -> tuple[float, float] | None:
    """OpenCV Haar Cascade による顔中心座標のフォールバック検出。"""
    try:
        import cv2
        import numpy as np

        arr = np.frombuffer(img_bytes, np.uint8)
        im = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if im is None:
            return None
        h, w = im.shape[:2]
        min_s = max(24, int(min(w, h) * 0.11))
        gray = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
        fc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        pc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")
        boxes = list(fc.detectMultiScale(gray, 1.1, 4, minSize=(min_s, min_s)))
        if not boxes:
            boxes = list(pc.detectMultiScale(gray, 1.1, 4, minSize=(min_s, min_s)))
        if not boxes:
            flipped = cv2.flip(gray, 1)
            for x, y, bw, bh in pc.detectMultiScale(flipped, 1.1, 4, minSize=(min_s, min_s)):
                boxes.append((w - x - bw, y, bw, bh))
        if not boxes:
            return None
        bx, by, bbw, bbh = max(boxes, key=lambda b: int(b[2]) * int(b[3]))
        return (
            round(max(0.10, min(0.90, (bx + bbw / 2) / w)), 3),
            round(max(0.10, min(0.80, (by + bbh / 2) / h)), 3),
        )
    except Exception:
        return None


def transcribe_music_with_whisper(
    cfg: dict[str, Any],
    music_mp4: Path,
    job_dir: Path,
    model_size: str = "base",
) -> list[dict[str, Any]]:
    """代表曲MP4を 16kHz WAV に変換し、faster-whisper でワード時刻付き書き起こしを行う。"""
    cache_json = job_dir / "music_whisper.json"
    if cache_json.exists():
        try:
            raw = json.loads(cache_json.read_text(encoding="utf-8"))
            segs = raw if isinstance(raw, list) else raw.get("segments", [])
            if isinstance(segs, list) and segs:
                return segs
        except Exception:
            pass

    ff = ffmpeg_bin(cfg)
    wav_16k = job_dir / "music_16k.wav"
    subprocess.run([
        ff, "-y", "-v", "error", "-i", str(music_mp4),
        "-vn", "-ar", "16000", "-ac", "1", str(wav_16k),
    ], check=True)

    from faster_whisper import WhisperModel

    log.info("代表曲MV Whisper 歌詞同期解析中 (%s)...", model_size)
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(wav_16k), language="en", word_timestamps=True)
    out: list[dict[str, Any]] = []
    for seg in segments:
        txt = (seg.text or "").strip()
        words = [
            {
                "start": round(float(w.start), 2),
                "end": round(float(w.end), 2),
                "word": (w.word or "").strip(),
                "prob": round(float(getattr(w, "probability", 1.0)), 3),
            }
            for w in (getattr(seg, "words", None) or [])
            if (w.word or "").strip()
        ]
        if not txt and not words:
            continue
        out.append({
            "start": round(float(seg.start), 2),
            "end": round(float(seg.end), 2),
            "text": txt,
            "words": words,
        })
    cache_json.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def _measure_frame_luma(ff: str, mp4_path: Path, t_sec: float) -> float:
    """指定秒数のフレーム平均輝度(0〜255)を返す（計測失敗時は 50.0 を返す）。"""
    try:
        proc = subprocess.run(
            [
                ff, "-v", "error", "-ss", f"{max(0.0, t_sec):.2f}", "-i", str(mp4_path),
                "-frames:v", "1", "-vf", "scale=160:90:force_original_aspect_ratio=decrease",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-",
            ],
            capture_output=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout:
            with Image.open(io.BytesIO(proc.stdout)) as im:
                return float(ImageStat.Stat(im.convert("L")).mean[0])
    except Exception:
        pass
    return 50.0


def align_music_clip_lyrics(
    cfg: dict[str, Any],
    music_mp4: Path,
    entry: dict[str, Any],
    facts_data: dict[str, Any],
    job_dir: Path,
    script_data: dict[str, Any] | None = None,
) -> bool:
    """music_clip の実音声と英語歌詞のズレを faster-whisper で自動同期・補正する。"""
    segs = transcribe_music_with_whisper(cfg, music_mp4, job_dir)
    if not segs:
        log.warning("代表曲MVでボーカル区間が検出されませんでした: %s", music_mp4.name)
        return False

    ff = ffmpeg_bin(cfg)
    m_ss = float(entry.get("ss", 15.0))
    m_dur = max(1.0, float(entry.get("dur", 4.0)))
    cur_whisper_txt = _extract_whisper_text_for_range(segs, m_ss, m_dur)
    cur_en = " ".join(str(ln.get("en", "")) for ln in (entry.get("lines") or []))
    w_words = _norm_en_words(cur_whisper_txt)
    l_words = _norm_en_words(cur_en)
    common = w_words & l_words
    ratio = len(common) / max(1, min(len(w_words), len(l_words))) if (w_words and l_words) else 0.0
    if len(w_words) >= 3 and ratio >= 0.35 and len(common) >= 2:
        cur_luma = min(
            _measure_frame_luma(ff, music_mp4, m_ss + m_dur * 0.4),
            _measure_frame_luma(ff, music_mp4, m_ss + m_dur * 0.7),
        )
        if cur_luma >= 20.0:
            log.info("代表曲MV歌詞同期OK: ss=%.2fs, overlap=%.2f, luma=%.1f", m_ss, ratio, cur_luma)
            return False
        log.info("代表曲MV現区間が暗転シーンのため明るい別区間を再選定します: ss=%.2fs, luma=%.1f", m_ss, cur_luma)

    all_words: list[dict[str, Any]] = []
    for seg in segs:
        wlist = seg.get("words") or []
        if wlist:
            all_words.extend(wlist)
        elif str(seg.get("text") or "").strip():
            toks = str(seg["text"]).strip().split()
            s0, s1 = float(seg.get("start", 0.0)), float(seg.get("end", 0.0))
            step = max(0.05, (s1 - s0) / max(1, len(toks)))
            for idx_t, tok in enumerate(toks):
                all_words.append({
                    "start": round(s0 + idx_t * step, 2),
                    "end": round(s0 + (idx_t + 1) * step, 2),
                    "word": tok,
                    "prob": 0.7,
                })
    if not all_words:
        log.warning("代表曲MVに単語タイムスタンプがありません: %s", music_mp4.name)
        return False

    total_dur = probe_duration(ff, music_mp4)
    cands: list[tuple[float, float, float, list[dict[str, Any]]]] = []

    for i, w0 in enumerate(all_words):
        cand_st = max(0.0, float(w0["start"]) - 0.12)
        if total_dur > 8.0 and cand_st > total_dur - 4.0:
            continue
        win: list[dict[str, Any]] = []
        for j in range(i, len(all_words)):
            wj = all_words[j]
            if win and float(wj["start"]) - float(win[-1]["end"]) > 1.2:
                break
            if float(wj["end"]) - cand_st > 3.5:
                break
            win.append(wj)
        if len(win) < 4:
            continue
        cand_dur = round(max(2.6, min(3.4, float(win[-1]["end"]) - cand_st + 0.25)), 2)
        if total_dur > 4.5 and cand_st + cand_dur > total_dur - 0.1:
            continue
        uniq_w = _norm_en_words(" ".join(x["word"] for x in win))
        if len(uniq_w) < 3:
            continue
        avg_prob = sum(float(x.get("prob", 0.8)) for x in win) / len(win)
        score = len(uniq_w) * 1.3 + avg_prob * 3.0
        if 8.0 <= cand_st <= 45.0:
            score += 1.5
        if 2.8 <= cand_dur <= 3.3:
            score += 1.0
        cands.append((score, round(cand_st, 2), cand_dur, win))

    if not cands:
        log.warning("代表曲MVで適切な4秒ボーカル区間が見つかりませんでした")
        return False

    cands.sort(key=lambda x: x[0], reverse=True)
    # 開始位置を少しずつ離しながら上位最大8候補で映像輝度をチェックし、暗転でない最良区間を選ぶ
    sampled_cands: list[tuple[float, float, float, list[dict[str, Any]]]] = []
    for item in cands:
        if all(abs(item[1] - sc[1]) >= 1.5 for sc in sampled_cands):
            sampled_cands.append(item)
            if len(sampled_cands) >= 8:
                break

    best_win: tuple[float, float, list[dict[str, Any]]] | None = None
    best_luma = -1.0
    for _score, cst, cdur, cwin in sampled_cands:
        luma = min(
            _measure_frame_luma(ff, music_mp4, cst + cdur * 0.4),
            _measure_frame_luma(ff, music_mp4, cst + cdur * 0.7),
        )
        if luma >= 20.0:
            best_win = (cst, cdur, cwin)
            best_luma = luma
            break
        if luma > best_luma:
            best_luma = luma
            best_win = (cst, cdur, cwin)
    assert best_win is not None
    log.info("代表曲MV候補選定: ss=%.2fs, min_luma=%.1f", best_win[0], best_luma)

    best_st, best_dur, win_words = best_win
    mid_idx = max(1, len(win_words) // 2)
    raw_en1 = " ".join(x["word"] for x in win_words[:mid_idx]).strip()
    raw_en2 = " ".join(x["word"] for x in win_words[mid_idx:]).strip()
    mid_t = (float(win_words[mid_idx - 1]["end"]) + float(win_words[mid_idx]["start"])) / 2.0
    split_rel = round(max(1.2, min(best_dur - 1.2, mid_t - best_st)), 2)

    artist = str(facts_data.get("artist") or facts_data.get("artist_en") or "HIPHOP").strip()
    q_hint = str(entry.get("query") or "").strip()
    old_ja1 = str((entry.get("lines") or [{}])[0].get("ja", "")).strip()
    song_hint = old_ja1 if old_ja1.startswith("♪") else ""

    final_en1, final_en2 = raw_en1, raw_en2
    final_ja1 = song_hint or f"♪『{q_hint.split('official')[0].strip()[:14]}』"
    final_ja2 = f"{artist}の代表曲"[:18]

    try:
        prompt = (
            f"アーティスト「{artist}」の楽曲（検索: {q_hint}）から実際に音声認識された以下の英語歌詞フレーズを補正し、短い日本語字幕を作ってください。\n"
            f"実音声1行目: {raw_en1}\n"
            f"実音声2行目: {raw_en2}\n"
            "【厳守】\n"
            "- en_1, en_2 は必ず上記実音声の単語・内容に忠実に最小限のスペル/句読点のみ整えること（別部分の歌詞に差し替え禁止）。\n"
            "- ja_1 は曲タイトル（♪『曲名』 の形式）または1行目歌詞の日本語訳（必ず20文字以内。括弧が途中で切れないようにすること）。\n"
            "- ja_2 は2行目歌詞の自然な日本語訳（必ず18文字以内）。\n"
            'JSON形式のみで返答: {"en_1": str, "ja_1": str, "en_2": str, "ja_2": str}'
        )
        translated = call_gemini_json(prompt, prefer_pro=False)
        cand_en1 = str(translated.get("en_1") or "").strip() or raw_en1
        cand_en2 = str(translated.get("en_2") or "").strip() or raw_en2
        raw_w = _norm_en_words(f"{raw_en1} {raw_en2}")
        cand_w = _norm_en_words(f"{cand_en1} {cand_en2}")
        if raw_w and len(raw_w & cand_w) / len(raw_w) >= 0.5:
            final_en1, final_en2 = cand_en1, cand_en2
        j1 = str(translated.get("ja_1") or "").replace("\n", "").strip()
        j2 = str(translated.get("ja_2") or "").replace("\n", "").strip()
        if j1:
            if len(j1) > 20 and j1.startswith("♪『"):
                final_ja1 = f"{j1[:19]}』"
            else:
                final_ja1 = j1[:20]
        if j2:
            final_ja2 = j2[:18]
    except Exception as e:
        log.warning("代表曲MV歌詞のGemini翻訳失敗（生テキスト使用）: %s", e)

    entry["ss"] = best_st
    entry["dur"] = best_dur
    entry["lines"] = [
        {"rel_s": 0.0, "rel_e": split_rel, "en": final_en1, "ja": final_ja1[:20]},
        {"rel_s": split_rel, "rel_e": best_dur, "en": final_en2, "ja": final_ja2[:20]},
    ]
    if script_data is not None:
        (job_dir / "script.json").write_text(json.dumps(script_data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("代表曲MV歌詞を実音声と自動同期しました: ss=%.2fs dur=%.2fs (%s / %s)", best_st, best_dur, final_en1, final_en2)
    return True


def detect_speaker_positions_for_timestamps(
    ff: str,
    src_mp4: Path,
    timestamps: list[float],
    cache_path: Path,
    default_x: float = 0.50,
    default_y: float = 0.32,
    artist_name: str = "",
    out_target_flags: dict[str, bool] | None = None,
) -> dict[str, tuple[float, float]]:
    """動画の各切り出し秒数における主役アーティスト(またはメイン話者)の顔中心 (x, y) を検出しキャッシュする。"""
    cached: dict[str, Any] = {}
    if cache_path.exists():
        try:
            raw_cache = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw_cache, dict):
                cached = raw_cache
        except Exception:
            cached = {}

    result: dict[str, tuple[float, float]] = {}
    target_flags: dict[str, bool] = {}
    need: list[tuple[str, float, bytes]] = []
    seen_keys: set[str] = set()
    for t in timestamps:
        k = f"{round(t, 1):.1f}"
        if k in seen_keys:
            continue
        seen_keys.add(k)
        cval = cached.get(k)
        if isinstance(cval, dict) and "x" in cval and "y" in cval and ("is_target" in cval or not artist_name):
            result[k] = (float(cval["x"]), float(cval["y"]))
            target_flags[k] = bool(cval.get("is_target", True))
            continue
        if isinstance(cval, (list, tuple)) and (len(cval) >= 3 or (len(cval) == 2 and not artist_name)):
            result[k] = (float(cval[0]), float(cval[1]))
            target_flags[k] = bool(cval[2]) if len(cval) >= 3 else True
            continue
        try:
            proc = subprocess.run(
                [
                    ff, "-v", "error", "-ss", f"{max(0.0, t):.2f}", "-i", str(src_mp4),
                    "-frames:v", "1", "-vf", "scale=384:216:force_original_aspect_ratio=decrease",
                    "-f", "image2pipe", "-vcodec", "mjpeg", "-",
                ],
                capture_output=True,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout:
                need.append((k, t, proc.stdout))
        except Exception:
            pass

    if need:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if api_key:
            try:
                from google import genai
                from google.genai import types

                cfg = load_settings()
                g = cfg.get("gemini", {})
                client = genai.Client(api_key=api_key)
                models = [g.get("model", "gemini-3.5-flash-lite")] + list(
                    g.get("fallback_models", ["gemini-3.1-flash-lite", "gemini-3-flash-preview"])
                )
                target_inst = (
                    f"主役アーティストは『{artist_name}』です。各フレームを見て、\n"
                    f"1) 『{artist_name}』本人が画面内に映っているか is_target (true/false) を判定し、\n"
                    f"2) 映っている場合は（ポッドキャスト司会者や聞き手ではなく）必ず『{artist_name}』本人の顔の中心座標 (x, y) を返してください。\n"
                    f"画面に司会者・ホストや別人のみが映っていて『{artist_name}』本人が映っていない場合は、必ず is_target: false とし、画面上で話している中心人物の顔 (x, y) を返してください。\n"
                    if artist_name
                    else "動画の切り抜きズーム位置を決めるため、各フレームに映っている「話している中心人物（顔）」の中心座標を返してください（is_target は顔があれば true）。\n"
                )
                for chunk_start in range(0, len(need), 12):
                    batch = need[chunk_start : chunk_start + 12]
                    parts: list[Any] = [
                        target_inst
                        + "座標は x (左端0.0〜右端1.0), y (上端0.0〜下端1.0) です。1人正面アップで中央なら約 x=0.50、左寄りなら x=0.20〜0.35、右寄りなら x=0.65〜0.80 です。"
                        "人物の顔がないフレームは x=0.50, y=0.35, is_target=false にしてください。\n"
                        'JSON形式のみで返答: {"frames": [{"key": "キー文字列", "x": float, "y": float, "is_target": bool}]}'
                    ]
                    for key, _ts, jpg_bytes in batch:
                        parts.append(f"[key={key}]")
                        parts.append(types.Part.from_bytes(data=jpg_bytes, mime_type="image/jpeg"))
                    for m in dict.fromkeys(models):
                        try:
                            res = with_retry(
                                lambda model_n=m: client.models.generate_content(
                                    model=model_n,
                                    contents=parts,
                                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
                                )
                            )
                            txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", (res.text or "").strip())
                            parsed = json.loads(txt)
                            for item in parsed.get("frames", []):
                                fk = str(item.get("key", ""))
                                fx = max(0.10, min(0.90, float(item.get("x", default_x))))
                                fy = max(0.10, min(0.80, float(item.get("y", default_y))))
                                result[fk] = (round(fx, 3), round(fy, 3))
                                target_flags[fk] = bool(item.get("is_target", True))
                            break
                        except Exception as e:
                            log.warning("話者顔位置検出失敗 (%s): %s", m, e)
            except Exception as e:
                log.warning("話者顔位置 Gemini 検出スキップ: %s", e)

        for key, _ts, jpg_bytes in need:
            if key not in result:
                cv_pos = _detect_face_opencv(jpg_bytes)
                result[key] = cv_pos if cv_pos is not None else (default_x, default_y)
                target_flags[key] = True

        save_map = dict(cached)
        for k, v in result.items():
            save_map[k] = [v[0], v[1], bool(target_flags.get(k, True))]
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(save_map, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("話者座標検出完了 (%dフレーム): %s", len(need), {k: (result.get(k), target_flags.get(k)) for k, _, _ in need})

    if out_target_flags is not None:
        out_target_flags.update(target_flags)
    return result


def build_engine_items(
    script_data: dict[str, Any],
    facts_data: dict[str, Any],
    job_dir: Path,
    cfg: dict[str, Any] | None = None,
) -> list[NarGroup | RealSpec]:
    cfg = cfg or load_settings()
    clips_by_id = {c["clip_id"]: c for c in facts_data.get("clips", []) if "clip_id" in c}
    default_ss = float(facts_data["clips"][0]["start_sec"]) if facts_data.get("clips") else 10.0
    speaker_x = float(facts_data.get("speaker_x_ratio", 0.28))

    items: list[NarGroup | RealSpec] = []
    pending_nars: list[NarPart] = []
    pending_se = False
    img_dir = job_dir / "images"
    used_urls: set[str] = set()
    broll_map = ensure_broll_clips(cfg, script_data, facts_data, job_dir)
    broll_keys = sorted(broll_map.keys())
    ff_bin = ffmpeg_bin(cfg)
    broll_durs = {k: probe_duration(ff_bin, p) for k, p in broll_map.items()}
    free_img_count = 0
    max_free_imgs = 5

    def _pick_self_video_src(idx_seed: int, default_main_ss: float) -> tuple[str, float]:
        if broll_keys:
            cycle = len(broll_keys) + 1
            slot = idx_seed % cycle
            if slot < len(broll_keys):
                bk = broll_keys[slot]
                bdur = max(5.0, broll_durs.get(bk, 25.0))
                base_start = 10.0 if bdur >= 18.0 else 2.0
                span = max(4.0, bdur - base_start - 3.5)
                bss = round(min(max(1.5, bdur - 4.0), base_start + ((idx_seed * 4.5) % span)), 2)
                return (bk, bss)
        return ("main", default_main_ss)

    def flush_nars(is_hook: bool = False) -> None:
        nonlocal pending_nars, pending_se
        if pending_nars:
            items.append(NarGroup(list(pending_nars), is_hook=is_hook, se_before=pending_se))
            pending_nars = []
            pending_se = False

    nar_idx = 0
    for entry in script_data.get("timeline", []):
        etype = entry.get("type")
        if etype == "narration":
            is_hook = bool(entry.get("is_hook", nar_idx == 0))
            disp_raw = str(entry.get("disp_text", ""))
            speak_raw = str(entry.get("speak_text") or disp_raw).replace("\n", "")
            base_vq = str(entry.get("visual_query", "")).strip()

            # 1文目フック：3段テロップごとに3つの異なる素材（動画ズーム＋画像①＋画像②/赤ズーム）を切り替え
            if is_hook:
                flush_nars()
                hp_list = entry.get("hook_parts")
                if isinstance(hp_list, list) and len(hp_list) == 3:
                    hook_tuples = [
                        (
                            str(hp.get("disp_text", "")).replace("\n", ""),
                            str(hp.get("speak_text", "")).replace("\n", ""),
                            str(hp.get("visual_query") or base_vq).strip(),
                        )
                        for hp in hp_list
                    ]
                else:
                    fallback = split_hook_three_parts(disp_raw, speak_raw)
                    hook_tuples = [(d, s, base_vq) for d, s in fallback]

                hq1 = hook_tuples[1][2]
                hq2 = hook_tuples[2][2]
                h_img1 = fetch_verified_free_image(hq1, hook_tuples[1][0], img_dir / "hook_img_1.jpg", used_urls=used_urls) if hq1 and hq1.lower() not in _SELF_VIDEO_MARKERS else None
                h_img2 = fetch_verified_free_image(hq2, hook_tuples[2][0], img_dir / "hook_img_2.jpg", used_urls=used_urls) if hq2 and hq2.lower() not in _SELF_VIDEO_MARKERS else None

                if h_img1 is not None:
                    h1_src, h1_ss = "main", default_ss + 14.0
                elif broll_keys:
                    h1_src, h1_ss = broll_keys[0], 10.0 if broll_durs.get(broll_keys[0], 25.0) >= 16.0 else 3.0
                else:
                    h1_src, h1_ss = "main", default_ss + 14.0

                if h_img2 is not None:
                    h2_src, h2_ss = "main", default_ss + 25.0
                elif len(broll_keys) >= 2:
                    b2 = broll_keys[1] if h1_src == broll_keys[0] else broll_keys[0]
                    h2_src, h2_ss = b2, 14.0 if broll_durs.get(b2, 25.0) >= 20.0 else 4.0
                elif broll_keys and h1_src != broll_keys[0]:
                    h2_src, h2_ss = broll_keys[0], 14.0 if broll_durs.get(broll_keys[0], 25.0) >= 20.0 else 4.0
                elif (job_dir / "music_clip.mp4").exists():
                    h2_src, h2_ss = "music", 18.0
                else:
                    h2_src, h2_ss = "main", default_ss + 24.0

                hook_configs = [
                    # (style, pos_y, se_type, layout, src_key, ss_abs, red_tint, image_path)
                    ("HookWhite", 790, "boom", "full_zoom", "main", default_ss, False, None),
                    ("HookYellow", 960, "whoosh", "full_zoom" if h_img1 is None else "letterbox_zoom", h1_src, h1_ss, False, h_img1),
                    ("HookRed", 1135, "slam", "full_zoom" if h_img2 is None else "letterbox_zoom", h2_src, h2_ss, True, h_img2),
                ]
                hook_parts: list[NarPart] = []
                for (h_disp, h_speak, _), (st_name, py, se_k, lay, s_key, s_ss, r_tint, h_img) in zip(hook_tuples, hook_configs):
                    hook_parts.append(NarPart(
                        speak=h_speak,
                        disp=h_disp,
                        src_key=s_key,
                        ss=s_ss,
                        layout=lay,
                        red=r_tint,
                        style=st_name,
                        pos=(540, py),
                        image_path=h_img,
                        se_type=se_k,
                        speaker_x=speaker_x if s_key == "main" else 0.50,
                    ))
                items.append(NarGroup(hook_parts, is_hook=True))
                pending_se = True
            else:
                # 通常ナレーション：1チャンクごとに別素材・別ズームへ切り替え、必ずSE(pop/tick)を付与
                fb_ss = max(0.0, default_ss + (nar_idx * 4.0))
                raw_chunks = entry.get("chunks")
                if isinstance(raw_chunks, list) and raw_chunks:
                    chunk_tuples: list[tuple[str, str, str, bool]] = []
                    for ch in raw_chunks:
                        cd = str(ch.get("disp_text", "")).replace("\n", "").strip()
                        if not cd:
                            continue
                        cs = str(ch.get("speak_text", "") or cd).replace("\n", "")
                        cvq = str(ch.get("visual_query") or base_vq).strip()
                        has_vq = bool(str(ch.get("visual_query", "")).strip())
                        if len(cd) > 15:
                            pieces = split_ja_phrases(cd, max_chars=13)
                            tot_c = max(1, sum(len(p) for p in pieces))
                            sp_pos = 0
                            for pi, piece in enumerate(pieces):
                                sp_end = len(cs) if pi == len(pieces) - 1 else min(len(cs), sp_pos + round(len(cs) * len(piece) / tot_c))
                                chunk_tuples.append((piece, cs[sp_pos:sp_end] or piece, cvq, has_vq if pi == 0 else False))
                                sp_pos = sp_end
                        else:
                            chunk_tuples.append((cd, cs, cvq, has_vq))
                else:
                    phrases = split_ja_phrases(disp_raw, max_chars=13)
                    if len(phrases) == 1:
                        chunk_tuples = [(phrases[0], speak_raw, base_vq, False)]
                    else:
                        tot_c = max(1, sum(len(p) for p in phrases))
                        sp_pos = 0
                        chunk_tuples = []
                        for ci, ph in enumerate(phrases):
                            sp_end = len(speak_raw) if ci == len(phrases) - 1 else min(len(speak_raw), sp_pos + round(len(speak_raw) * len(ph) / tot_c))
                            chunk_tuples.append((ph, speak_raw[sp_pos:sp_end] or ph, base_vq, False))
                            sp_pos = sp_end

                zoom_cycle = ("full_zoom", "letterbox_zoom", "letterbox")
                se_pool = ("pop", "tick", "shutter", "chime", "slam")
                for c_i, (c_disp, c_speak, c_vq, has_explicit_vq) in enumerate(chunk_tuples):
                    is_bridge = any(bp in c_disp for bp in _BRIDGE_PHRASES) or not c_vq or c_vq.lower() in _SELF_VIDEO_MARKERS
                    c_img: Path | None = None
                    target_img_path = img_dir / f"img_{nar_idx:02d}_{c_i:02d}.jpg"
                    if target_img_path.exists() and target_img_path.stat().st_size > 5000:
                        c_img = target_img_path
                    elif not is_bridge and (c_i % 2 == 0 or has_explicit_vq) and free_img_count < max_free_imgs:
                        c_img = fetch_verified_free_image(c_vq, c_disp, target_img_path, used_urls=used_urls)
                        if c_img is not None:
                            free_img_count += 1
                    prev_se = pending_nars[-1].se_type if pending_nars else ""
                    if any(w in c_disp for w in ("拒絶", "衝突", "怒", "嫌", "門前払い", "禁止", "警告")):
                        cand_se = "slam"
                    elif any(w in c_disp for w in ("スター", "君臨", "最高", "成功", "恩人", "勉強")):
                        cand_se = "chime"
                    elif c_img is not None:
                        cand_se = "shutter"
                    else:
                        cand_se = se_pool[(nar_idx + c_i) % len(se_pool)]
                    if cand_se == prev_se:
                        cand_se = se_pool[(se_pool.index(cand_se) + 1) % len(se_pool)]
                    se_k = cand_se
                    s_key, s_ss = _pick_self_video_src(nar_idx * 3 + c_i, fb_ss + (c_i * 5.0))
                    lay = zoom_cycle[(nar_idx + c_i) % len(zoom_cycle)]
                    pending_nars.append(NarPart(
                        speak=c_speak,
                        disp=c_disp,
                        src_key=s_key,
                        ss=s_ss,
                        layout=lay,
                        style="NarMid",
                        pos=(540, 960),
                        image_path=c_img,
                        se_type=se_k,
                        speaker_x=speaker_x if s_key == "main" else 0.50,
                    ))
            nar_idx += 1
        elif etype == "video_clip":
            flush_nars()
            cid = entry.get("clip_id")
            clip = clips_by_id.get(cid) or (facts_data["clips"][0] if facts_data.get("clips") else None)
            if not clip:
                continue
            st = float(clip["start_sec"])
            en = float(clip["end_sec"])
            dur = max(1.0, en - st)
            raw_lines = clip.get("lines") or [{"rel_s": 0.0, "rel_e": dur, "en": clip.get("en_text", ""), "ja": clip.get("summary_ja", "")}]
            max_rel_e = max((float(ln.get("rel_e", 0.0)) for ln in raw_lines), default=0.0)
            if max_rel_e >= 2.0 and dur > max_rel_e + 0.35:
                log.info("video_clip(%s) 末尾無字幕空白を自動トリミング: %.2fs -> %.2fs", cid or "main", dur, max_rel_e + 0.25)
                dur = round(max_rel_e + 0.25, 2)
            lines: list[tuple[float, float, str, str]] = []
            for ln in raw_lines:
                rs = max(0.0, float(ln.get("rel_s", 0.0)))
                re_ = min(dur, float(ln.get("rel_e", dur)))
                if re_ <= rs:
                    continue
                ja_phrases = split_ja_phrases(str(ln.get("ja", "")), max_chars=16)
                tot_c = max(1, sum(len(p) for p in ja_phrases))
                cur_t = rs
                for pi, jp in enumerate(ja_phrases):
                    seg_e = re_ if pi == len(ja_phrases) - 1 else min(re_, cur_t + (re_ - rs) * len(jp) / tot_c)
                    if seg_e > cur_t:
                        lines.append((cur_t, seg_e, str(ln.get("en", "")), jp))
                    cur_t = seg_e
            items.append(RealSpec(
                src_key="main",
                ss=st,
                dur=dur,
                lines=lines,
                is_music=False,
                fade_out=0.20,
                speaker_x=speaker_x,
                zoom_punchline=True,
            ))
            pending_se = True
        elif etype == "music_clip":
            flush_nars()
            music_mp4 = ensure_music_clip(cfg, entry, facts_data, job_dir)
            if music_mp4 and music_mp4.exists():
                align_music_clip_lyrics(cfg, music_mp4, entry, facts_data, job_dir, script_data=script_data)
                m_dur = max(1.0, float(entry.get("dur", 4.0)))
                actual_dur = probe_duration(ffmpeg_bin(cfg), music_mp4)
                m_ss = float(entry.get("ss", 15.0))
                if actual_dur > m_dur + 0.5:
                    m_ss = max(0.0, min(m_ss, actual_dur - m_dur - 0.5))
                else:
                    m_ss = 0.0
                    if actual_dur > 1.0:
                        m_dur = min(m_dur, actual_dur)
                m_lines: list[tuple[float, float, str, str]] = []
                for ln in entry.get("lines", []):
                    en_txt = _wrap_en_line(str(ln.get("en", "")), max_chars=48)
                    ja_raw = str(ln.get("ja", "")).strip()
                    if any(len(seg) > 20 for seg in ja_raw.split("\\N")):
                        ja_txt = "\\N".join(split_ja_phrases(ja_raw, max_chars=18))
                    else:
                        ja_txt = ja_raw
                    m_lines.append((
                        float(ln.get("rel_s", 0.0)),
                        min(m_dur, float(ln.get("rel_e", m_dur))),
                        en_txt,
                        ja_txt,
                    ))
                items.append(RealSpec(
                    src_key="music",
                    ss=m_ss,
                    dur=m_dur,
                    lines=m_lines,
                    is_music=True,
                    layout="letterbox",
                    fade_out=0.25,
                    zoom_punchline=False,
                ))
                pending_se = True

    flush_nars()

    src_mp4_str = str(facts_data.get("source_mp4") or "")
    src_mp4 = Path(src_mp4_str) if src_mp4_str else None
    if src_mp4 and src_mp4.exists():
        ff = ffmpeg_bin(cfg)
        src_dur = probe_duration(ff, src_mp4)
        probe_times: list[float] = []
        for it in items:
            if isinstance(it, NarGroup):
                for p in it.parts:
                    if src_dur > 5.0 and p.src_key == "main":
                        p.ss = max(0.5, min(p.ss, src_dur - 4.0))
                    if p.image_path is None and p.src_key == "main":
                        probe_times.append(p.ss + 0.35)
            elif not it.is_music and it.src_key == "main":
                probe_times.append(it.ss + (it.dur * 0.72 if it.zoom_punchline and it.dur >= 3.0 else 0.4))
                # 主役フレーム確保のためクリップ中間点と冒頭も補助プローブする
                probe_times.append(it.ss + 0.8)
                if it.dur >= 3.0:
                    probe_times.append(it.ss + it.dur * 0.35)
                    probe_times.append(it.ss + it.dur * 0.55)
        if probe_times:
            def_x = speaker_x if 0.1 <= speaker_x <= 0.9 else 0.50
            artist_label = " / ".join(
                x for x in (str(facts_data.get("artist") or "").strip(), str(facts_data.get("artist_en") or "").strip()) if x
            )
            target_flags: dict[str, bool] = {}
            pos_map = detect_speaker_positions_for_timestamps(
                ff,
                src_mp4,
                probe_times,
                job_dir / "speaker_positions.json",
                default_x=def_x,
                default_y=0.32,
                artist_name=artist_label,
                out_target_flags=target_flags,
            )
            target_keys = [k for k in pos_map if target_flags.get(k, False)]
            used_target_counts: dict[str, int] = {k: 0 for k in target_keys}
            if artist_label and not target_keys:
                log.warning("全サンプルフレームで主役(%s)が検出されませんでした。default_x=%.2f へフォールバックします。", artist_label, def_x)

            for it in items:
                if isinstance(it, NarGroup):
                    for p in it.parts:
                        if p.image_path is None and p.src_key == "main":
                            k = f"{round(p.ss + 0.35, 1):.1f}"
                            if not target_flags.get(k, True) and target_keys:
                                cur_t = p.ss + 0.35
                                best_k = min(
                                    target_keys,
                                    key=lambda tk: (used_target_counts[tk], abs(float(tk) - cur_t)),
                                )
                                used_target_counts[best_k] += 1
                                new_ss = max(0.5, min(max(0.5, src_dur - 4.0), float(best_k) - 0.35))
                                log.info("司会者/別人物フレーム回避: ss=%.2fs -> %.2fs (%s -> %s)", p.ss, new_ss, k, best_k)
                                p.ss = round(new_ss, 2)
                                p.speaker_x, p.speaker_y = pos_map[best_k]
                            else:
                                if k in used_target_counts:
                                    used_target_counts[k] += 1
                                p.speaker_x, p.speaker_y = pos_map.get(k, (def_x, 0.32))
                elif not it.is_music and it.src_key == "main":
                    t_probe = it.ss + (it.dur * 0.72 if it.zoom_punchline and it.dur >= 3.0 else 0.4)
                    k = f"{round(t_probe, 1):.1f}"
                    it.speaker_x, it.speaker_y = pos_map.get(k, (def_x, 0.32))

    return items


def select_bgm_for_script(
    cfg: dict[str, Any],
    script_data: dict[str, Any],
    facts_data: dict[str, Any],
    script_path: Path | None = None,
) -> Path:
    """動画の内容・雰囲気・アーティストに応じて全体BGM（インスト）を選定・取得する。"""
    artist = str(facts_data.get("artist") or "HIPHOP").strip()
    title = str(script_data.get("title") or "").strip()
    bgm_mood = str(script_data.get("bgm_mood") or "").strip()
    bgm_query = str(script_data.get("bgm_query") or "").strip()

    if not bgm_query:
        nar_summary = " ".join(
            str(x.get("disp_text", ""))
            for x in script_data.get("timeline", [])
            if x.get("type") == "narration"
        )
        prompt = (
            "以下のHIPHOP解説ショート動画の内容と雰囲気に最も合う全体BGM（ボーカルなしのインスト曲）を選定してください。\n"
            f"アーティスト: {artist}\nタイトル: {title}\nあらすじ: {nar_summary}\n"
            'JSON形式のみで返答: {"bgm_mood": "laid_back_west_coast|upbeat_story|emotional_struggle|dark_beef|classic_boombap|modern_trap", '
            '"bgm_query": "英語YouTube検索クエリ（例: Ice Cube You Know How We Do It instrumental / 2Pac Changes instrumental）"}'
        )
        try:
            picked = call_gemini_json(prompt, prefer_pro=False)
            bgm_mood = str(picked.get("bgm_mood") or bgm_mood or "classic_boombap").strip()
            bgm_query = str(picked.get("bgm_query") or "").strip()
        except Exception as e:
            log.warning("BGM自動選定(Gemini)失敗、キーワードで代替: %s", e)

        if not bgm_query:
            serious = any(k in (title + nar_summary) for k in ("銃撃", "逮捕", "死", "貧困", "ビーフ", "裏切り", "対立"))
            bgm_mood = "emotional_struggle" if serious else "upbeat_story"
            bgm_query = f"{artist} {'sad ' if serious else ''}type beat instrumental".strip()

        script_data["bgm_mood"] = bgm_mood
        script_data["bgm_query"] = bgm_query
        if script_path is not None:
            script_path.write_text(json.dumps(script_data, ensure_ascii=False, indent=2), encoding="utf-8")

    bgm_path = fetch_bgm(cfg, bgm_query)
    if bgm_path and bgm_path.exists():
        log.info("④ BGM選定: mood=%s, query=%s -> %s", bgm_mood or "-", bgm_query, bgm_path.name)
        return bgm_path

    bgm_dir = resolve_path(cfg["paths"]["work_dir"]) / "bgm"
    cands = sorted(p for p in bgm_dir.glob("*.*") if p.suffix.lower() in (".m4a", ".mp3", ".wav")) if bgm_dir.exists() else []
    artist_key = re.sub(r"[^a-z0-9]+", "", artist.lower())
    for c in cands:
        if artist_key and artist_key in re.sub(r"[^a-z0-9]+", "", c.stem.lower()):
            log.warning("BGM取得失敗のためアーティスト一致ファイルを代用: %s", c.name)
            return c
    if bgm_mood in ("emotional_struggle", "dark_beef"):
        for hint in ("Changes", "Meet_the_Grahams", "Crying_Over_You"):
            for c in cands:
                if hint.lower() in c.stem.lower():
                    log.warning("BGM取得失敗のためムード一致ファイルを代用: %s", c.name)
                    return c
    elif cands:
        log.warning("BGM取得失敗のため既存BGMから選択: %s", cands[0].name)
        return cands[0]
    return resolve_path("work/bgm/Hip_Hop_Rap_Instrumental_Crying_Over_You_christophermorrow_N.m4a")


def _read_explainer_rendered_lines(script_data: dict[str, Any], facts_data: dict[str, Any], job_dir: Path | None) -> list[dict[str, Any]]:
    """build/subs.ass（なければscript.json）から台本モーダル用のタイムライン行を構築する。"""
    ass_p = (job_dir / "build" / "subs.ass") if job_dir else None
    if ass_p and ass_p.exists():
        def _to_sec(s: str) -> float:
            h, m, sec = s.strip().split(":")
            return round(int(h) * 3600 + int(m) * 60 + float(sec), 2)

        rows: list[dict[str, Any]] = []
        for raw in ass_p.read_text(encoding="utf-8").splitlines():
            if not raw.startswith("Dialogue:"):
                continue
            parts = raw.split(",", 9)
            if len(parts) == 10:
                txt = re.sub(r"\{[^}]*\}", "", parts[9]).replace("\\N", " ").strip()
                if txt:
                    rows.append({"start_sec": _to_sec(parts[1]), "end_sec": _to_sec(parts[2]), "ja": txt})
        if rows:
            return rows

    clips_by_id = {c["clip_id"]: c for c in facts_data.get("clips", []) if "clip_id" in c}
    lines: list[dict[str, Any]] = []
    cur = 0.0
    for entry in script_data.get("timeline", []):
        et = entry.get("type")
        if et == "narration":
            txt = str(entry.get("disp_text") or "").replace("\\N", " ").strip()
            dur = max(1.5, round(len(txt) * 0.16, 2))
            lines.append({"start_sec": round(cur, 2), "end_sec": round(cur + dur, 2), "ja": txt})
            cur += dur
        elif et == "music_clip":
            dur = float(entry.get("dur", 4.0))
            txt = " / ".join(str(x.get("ja") or x.get("en") or "") for x in (entry.get("lines") or [])).strip()
            lines.append({"start_sec": round(cur, 2), "end_sec": round(cur + dur, 2), "ja": txt or "♪ 楽曲クリップ"})
            cur += dur
        elif et == "video_clip":
            c = clips_by_id.get(entry.get("clip_id")) or {}
            dur = max(1.0, float(c.get("end_sec", 0.0)) - float(c.get("start_sec", 0.0)))
            lines.append({"start_sec": round(cur, 2), "end_sec": round(cur + dur, 2), "ja": str(c.get("summary_ja") or "本人インタビュー")})
            cur += dur
    return lines


def _resolve_thumbnail_spec(script_data: dict[str, Any], facts_data: dict[str, Any]) -> dict[str, Any]:
    """台本データからサムネイル用3段キャッチコピー・抽出秒数・狙いを解決する。"""
    raw = script_data.get("thumbnail") if isinstance(script_data.get("thumbnail"), dict) else {}
    timeline = script_data.get("timeline") or []
    hook_entry = next((x for x in timeline if x.get("type") == "narration" and x.get("is_hook")), timeline[0] if timeline else {})
    hp = hook_entry.get("hook_parts") or []

    def _hp_txt(i: int) -> str:
        return str(hp[i].get("disp_text", "")).replace("\n", "").strip() if isinstance(hp, list) and len(hp) > i else ""

    title = str(script_data.get("title") or facts_data.get("episode_title") or "HIPHOP解説").strip()
    top = str(raw.get("catch_top") or _hp_txt(0) or facts_data.get("artist") or "衝撃の裏話").strip()
    mid = str(raw.get("catch_mid") or _hp_txt(1) or title[:9]).strip()
    main = str(raw.get("catch_main") or _hp_txt(2) or title[9:18] or "真相がヤバい").strip()
    try:
        sec = float(raw.get("sec")) if raw.get("sec") is not None else 2.0
    except (TypeError, ValueError):
        sec = 2.0
    concept = str(raw.get("concept") or f"{facts_data.get('artist') or ''}本人の表情アップ＋3段強調フック文字".strip()).strip()
    return {
        "catch_top": top,
        "catch_mid": mid,
        "catch_main": main,
        "sec": round(max(0.0, sec), 2),
        "concept": concept,
    }


def _pick_thumbnail_source_and_sec(
    ff: str,
    facts_data: dict[str, Any],
    job_dir: Path | None,
    prefer_sec: float,
) -> tuple[Path | None, bool, float, float]:
    """サムネイル背景に使う最適フレーム（本人映像または静止画）と座標・抽出秒を返す。"""
    src_mp4_str = str(facts_data.get("source_mp4") or "").strip()
    src_mp4 = Path(src_mp4_str) if src_mp4_str else None
    default_sx = float(facts_data.get("speaker_x_ratio", 0.50) or 0.50)
    if not (0.10 <= default_sx <= 0.90):
        default_sx = 0.50

    if src_mp4 and src_mp4.exists() and src_mp4.stat().st_size > 1000:
        src_dur = probe_duration(ff, src_mp4)
        cands: list[float] = [prefer_sec]
        for c in (facts_data.get("clips") or [])[:1]:
            if c.get("start_sec") is not None:
                cands.append(float(c["start_sec"]) + 1.5)
        cands.extend([1.5, 3.0, 6.0, 10.0, 15.0])
        if src_dur > 2.0:
            cands = [round(max(0.3, min(src_dur - 1.0, t)), 2) for t in cands]
        cands = list(dict.fromkeys(cands))

        pos_cache: dict[str, Any] = {}
        if job_dir and (job_dir / "speaker_positions.json").exists():
            try:
                pos_cache = json.loads((job_dir / "speaker_positions.json").read_text(encoding="utf-8"))
            except Exception:
                pos_cache = {}

        # キャッシュに主役本人(is_target=True)と判定された秒数があれば最優先候補の先頭に足す
        target_cached: list[tuple[float, float]] = []
        for k, val in pos_cache.items():
            try:
                t_val = float(k)
            except ValueError:
                continue
            if isinstance(val, (list, tuple)) and len(val) >= 3 and bool(val[2]):
                target_cached.append((abs(t_val - prefer_sec), t_val))
        target_cached.sort()
        ordered_cands = [t for _, t in target_cached[:3]] + [t for t in cands if t not in {x for _, x in target_cached[:3]}]

        best_sec = ordered_cands[0] if ordered_cands else 1.5
        best_luma = -1.0
        for ts in ordered_cands:
            luma = _measure_frame_luma(ff, src_mp4, ts)
            if luma >= 28.0:
                best_sec = ts
                best_luma = luma
                break
            if luma > best_luma:
                best_luma = luma
                best_sec = ts

        sx = default_sx
        if pos_cache:
            nearest_k = min(
                (k for k in pos_cache if isinstance(pos_cache[k], (list, tuple)) and len(pos_cache[k]) >= 2),
                key=lambda k: abs(float(k) - best_sec),
                default="",
            )
            if nearest_k:
                sx = max(0.15, min(0.85, float(pos_cache[nearest_k][0])))
        return (src_mp4, True, best_sec, sx)

    if job_dir:
        img_dir = job_dir / "images"
        if img_dir.exists():
            for cand in [img_dir / "hook_img_1.jpg", *sorted(img_dir.glob("*.jpg"))]:
                if cand.exists() and cand.stat().st_size > 3000:
                    return (cand, False, 0.0, 0.50)
    return (None, False, 0.0, 0.50)


def generate_explainer_thumbnail(
    script_data: dict[str, Any],
    facts_data: dict[str, Any],
    output_path: Path,
    job_dir: Path | None,
    cfg: dict[str, Any] | None = None,
) -> Path | None:
    """解説型動画の 1080x1920 サムネイル画像 (<動画名>_サムネ.jpg および job_dir/thumbnail.jpg) を生成する。"""
    cfg = cfg or load_settings()
    ff = ffmpeg_bin(cfg)
    spec = _resolve_thumbnail_spec(script_data, facts_data)

    src_path, is_video, best_sec, sx = _pick_thumbnail_source_and_sec(ff, facts_data, job_dir, float(spec["sec"]))
    if src_path is None:
        log.warning("サムネイル生成用の背景素材が見つからないためスキップします: %s", output_path.name)
        return None

    build_dir = (job_dir / "build") if job_dir else output_path.parent
    build_dir.mkdir(parents=True, exist_ok=True)
    ass_path = build_dir / "thumb.ass"

    ass_lines = _build_ass_header()
    row_defs = (
        ("HookWhite", 790, spec["catch_top"]),
        ("HookYellow", 960, spec["catch_mid"]),
        ("HookRed", 1135, spec["catch_main"]),
    )
    for style_name, py, raw_txt in row_defs:
        txt = str(raw_txt or "").replace("\n", "").strip()
        if not txt:
            continue
        scale_tag = "\\fscx84\\fscy84" if len(txt) >= 10 else ""
        ass_lines.append(
            f"Dialogue: 0,0:00:00.00,0:00:05.00,{style_name},,0,0,0,,{{\\pos(540,{py}){scale_tag}}}{txt}"
        )
    ass_path.write_text("\n".join(ass_lines) + "\n", encoding="utf-8")

    job_thumb = (job_dir / "thumbnail.jpg") if job_dir else output_path.with_name(f"{output_path.stem}_サムネ.jpg")
    job_thumb.parent.mkdir(parents=True, exist_ok=True)

    f_opts = ass_fontsdir_opt()
    if is_video:
        vf = (
            f"crop=min(iw\\,trunc(ih*9/16/2)*2):ih:clip(iw*{sx:.3f}-ow/2\\,0\\,iw-ow):0,"
            "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
            f"eq=contrast=1.06:saturation=1.10:brightness=-0.03,subtitles=thumb.ass:{f_opts}"
        )
        cmd = [ff, "-y", "-v", "error", "-ss", f"{best_sec:.2f}", "-i", str(src_path), "-frames:v", "1", "-vf", vf, "-q:v", "2", str(job_thumb)]
    else:
        vf = (
            "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
            f"eq=contrast=1.06:saturation=1.10:brightness=-0.03,subtitles=thumb.ass:{f_opts}"
        )
        cmd = [ff, "-y", "-v", "error", "-i", str(src_path), "-frames:v", "1", "-vf", vf, "-q:v", "2", str(job_thumb)]

    subprocess.run(cmd, check=True, cwd=build_dir)
    out_thumb = output_path.with_name(f"{output_path.stem}_サムネ.jpg")
    out_thumb.parent.mkdir(parents=True, exist_ok=True)
    if job_thumb.resolve() != out_thumb.resolve():
        shutil.copy2(job_thumb, out_thumb)
    spec["sec"] = round(best_sec, 2)
    log.info("サムネイル生成完了: %s (sec=%.2fs, x=%.2f)", out_thumb.name, best_sec, sx)
    return out_thumb


def _extract_hashtags_to_emphasis(script_data: dict[str, Any], artist: str, artist_en: str) -> list[str]:
    """script_data.hashtags（あれば）またはアーティスト名から固有タグ配列（#なし）を作る。"""
    raw_tags = script_data.get("hashtags")
    cleaned: list[str] = []
    if isinstance(raw_tags, list):
        for t in raw_tags:
            tag = re.sub(r"^#+", "", str(t).strip()).replace(" ", "")
            if tag and tag.lower() != "shorts" and tag not in cleaned:
                cleaned.append(tag)
    for fb in (artist.replace("・", ""), artist_en, "HIPHOP"):
        c = str(fb or "").strip().replace(" ", "")
        if c and c not in cleaned:
            cleaned.append(c)
    return cleaned[:6]


def register_explainer_clip(
    cfg: dict[str, Any],
    con: sqlite3.Connection,
    *,
    video_id: str,
    facts_data: dict[str, Any],
    script_data: dict[str, Any],
    output_path: Path,
    job_dir: Path | None = None,
) -> int:
    """解説型動画を clips テーブル（clip_type='explainer'）に登録し、サムネイル・互換台本YAML・_投稿文.txt を生成する。"""
    v_title = str(facts_data.get("episode_title") or script_data.get("title") or video_id)
    artist = str(facts_data.get("artist") or "HIPHOP").strip()
    artist_en = str(facts_data.get("artist_en") or "").strip()
    facts = [str(f).strip() for f in (facts_data.get("facts") or []) if str(f).strip()]

    title = str(script_data.get("title") or v_title or output_path.stem)
    timeline = script_data.get("timeline") or []
    hook_entry = next((x for x in timeline if x.get("type") == "narration" and x.get("is_hook")), timeline[0] if timeline else {})
    hp = hook_entry.get("hook_parts") or []
    if isinstance(hp, list) and len(hp) >= 3:
        title_sub = f"{hp[0].get('disp_text', '')} {hp[1].get('disp_text', '')}".strip()
        title_main = str(hp[2].get("disp_text", "")).strip()
    else:
        title_sub = ""
        title_main = str(hook_entry.get("disp_text") or title)[:24]
    headline = (f"{title_sub} {title_main}".strip() or title)[:32]

    bgm_query = str(script_data.get("bgm_query") or "").strip()
    script_desc = str(script_data.get("description") or "").strip()
    body_summary = script_desc or "\n".join(facts[:2])
    meta_lines = [f"登場アーティスト：{artist}" + (f"（{artist_en}）" if artist_en else "")]
    for entry in timeline:
        if entry.get("type") == "music_clip":
            m_lines = " ".join(str(x.get("ja", "")) for x in (entry.get("lines") or []))
            if m_lines.strip():
                meta_lines.append(f"挿入楽曲：{m_lines.strip()}")
                break
    if bgm_query:
        meta_lines.append(f"BGM：{bgm_query}")
    description = "\n".join([x for x in (body_summary, "\n".join(meta_lines)) if x]).strip()

    emph_list = _extract_hashtags_to_emphasis(script_data, artist, artist_en)
    emphasis_json = json.dumps(emph_list, ensure_ascii=False)

    thumb_spec = _resolve_thumbnail_spec(script_data, facts_data)
    thumb_path = generate_explainer_thumbnail(script_data, facts_data, output_path, job_dir, cfg=cfg)
    thumb_info: dict[str, Any] = {
        **thumb_spec,
        "file_name": thumb_path.name if thumb_path else "",
        "path": str(thumb_path) if thumb_path else "",
    }
    if job_dir is not None:
        sp_json = job_dir / "script.json"
        if sp_json.exists():
            try:
                cur_sj = json.loads(sp_json.read_text(encoding="utf-8"))
                cur_sj["description"] = body_summary
                cur_sj["hashtags"] = [f"#{t}" for t in emph_list] + ["#Shorts"]
                cur_sj["thumbnail"] = thumb_info
                sp_json.write_text(json.dumps(cur_sj, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as e:
                log.warning("script.json の概要欄・サムネ追記に失敗: %s", e)

    dur = 0.0
    if output_path.exists() and output_path.stat().st_size > 1000:
        try:
            dur = probe_duration(ffmpeg_bin(cfg), output_path)
        except Exception:
            dur = 0.0
    rendered_lines = _read_explainer_rendered_lines(script_data, facts_data, job_dir)
    if dur <= 0.0 and rendered_lines:
        dur = float(rendered_lines[-1]["end_sec"])
    end_sec = round(max(1.0, dur or 40.0), 2)

    con.execute(
        "INSERT OR IGNORE INTO videos(video_id, playlist_id, title, duration, status) VALUES (?, 'explainer', ?, ?, 'analyzed')",
        (video_id, v_title, end_sec),
    )

    existing = con.execute(
        "SELECT id FROM clips WHERE output_path=? OR (video_id=? AND clip_type='explainer') ORDER BY id DESC LIMIT 1",
        (str(output_path), video_id),
    ).fetchone()

    if existing is not None:
        clip_id = int(existing["id"])
        con.execute(
            """UPDATE clips
               SET start_sec=0.0, end_sec=?, hook_start=0.0, hook_end=3.0,
                   title=?, headline=?, title_sub=?, title_main=?, emphasis=?,
                   description=?, bgm_query=?, clip_type='explainer', status='edited',
                   output_path=?, error=NULL
               WHERE id=?""",
            (end_sec, title, headline, title_sub or None, title_main or None,
             emphasis_json, description, bgm_query, str(output_path), clip_id),
        )
    else:
        cur = con.execute(
            """INSERT INTO clips(
                   video_id, start_sec, end_sec, hook_start, hook_end,
                   title, headline, title_sub, title_main, emphasis, description,
                   palette_idx, zoom_idx, status, viral_score, viral_reason,
                   bgm_query, clip_type, output_path
               ) VALUES (?, 0.0, ?, 0.0, 3.0, ?, ?, ?, ?, ?, ?, 0, 0, 'edited', 95, '解説型ショート構成', ?, 'explainer', ?)""",
            (video_id, end_sec, title, headline, title_sub or None, title_main or None,
             emphasis_json, description, bgm_query, str(output_path)),
        )
        clip_id = int(cur.lastrowid)

    row = con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
    full_description = uploader.build_description(cfg, row) if row is not None else description
    compat_script = {
        "video_id": video_id,
        "source_title": v_title,
        "format": "explainer",
        "viral_score": 95,
        "background_research": "\n".join(facts),
        "story_check": {
            "setup": title_sub or title,
            "punchline": str(facts[-1] if facts else title_main),
            "is_complete": True,
            "viral_reason": "解説型ショート構成（冒頭3段フック＋VOICEVOX解説＋本人映像）",
        },
        "title": title,
        "title_sub": title_sub,
        "title_main": title_main,
        "headline": headline,
        "bgm_query": bgm_query,
        "emphasis_words": emph_list,
        "hashtags": [f"#{t}" for t in emph_list] + ["#Shorts"],
        "description": description,
        "full_description": full_description,
        "thumbnail": thumb_info,
        "scenes": [{"part": 1, "start_sec": 0.0, "end_sec": end_sec, "duration_sec": end_sec}],
        "rendered_lines": rendered_lines,
        "timeline": timeline,
    }
    saved_script = script_gen.save_clip_script(cfg, clip_id, compat_script)
    con.execute("UPDATE clips SET script_path=? WHERE id=?", (str(saved_script), clip_id))

    row = con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
    if row is not None:
        uploader.write_clip_post_txt(cfg, row, output_path)
    return clip_id


def run_full_explainer(
    url: str | None = None,
    job_name: str | None = None,
    whisper_model: str = "base",
    out_file: str | None = None,
    cfg: dict[str, Any] | None = None,
    con: sqlite3.Connection | None = None,
) -> Path:
    cfg = cfg or load_settings()
    selected_info: dict[str, Any] = {}

    if not url:
        scout_res = run_scout(per_channel=15, out_json=resolve_path("work/explainer_scout_latest.json"))
        selected_list = scout_res.get("selected") or []
        if not selected_list:
            raise RuntimeError("scout.py が候補を選定できませんでした")
        selected_info = selected_list[0]
        url = selected_info["url"]
        log.info("① scout 選定完了: %s (%s)", selected_info.get("title"), url)

    vid_match = re.search(r"v=([A-Za-z0-9_-]{6,})", url)
    vid = vid_match.group(1) if vid_match else "custom"
    job_dir = resolve_path(f"work/explainer_jobs/{job_name or vid}")
    job_dir.mkdir(parents=True, exist_ok=True)

    facts_path = job_dir / "facts.json"
    if facts_path.exists():
        facts_data = json.loads(facts_path.read_text(encoding="utf-8"))
    else:
        facts_data = run_extract(url, job_dir, model_size=whisper_model)
    log.info("② extract 完了: artist=%s, clips=%d, facts=%d",
             facts_data.get("artist"), len(facts_data.get("clips", [])), len(facts_data.get("facts", [])))

    script_path = job_dir / "script.json"
    if script_path.exists():
        script_data = json.loads(script_path.read_text(encoding="utf-8"))
    else:
        script_data = run_script(facts_data, job_dir)
    log.info("③ script 完了: title=%s, timeline=%d",
             script_data.get("title"), len(script_data.get("timeline", [])))

    output_dir = resolve_path(cfg["paths"]["output_dir"])
    title_part = safe_filename_part(str(script_data.get("title") or facts_data.get("episode_title") or "解説動画"))
    artist_part = safe_filename_part(str(facts_data.get("artist") or selected_info.get("artist") or "HIPHOP"), max_len=16)
    if out_file:
        out_mp4 = resolve_path(out_file)
    else:
        existing_out: Path | None = None
        if con is not None:
            erow = con.execute(
                "SELECT output_path FROM clips WHERE video_id=? AND clip_type='explainer' AND output_path IS NOT NULL ORDER BY id DESC LIMIT 1",
                (vid,),
            ).fetchone()
            if erow and erow["output_path"]:
                existing_out = resolve_path(erow["output_path"])
        if existing_out is not None:
            out_mp4 = existing_out
        else:
            num = next_stock_number(output_dir, cfg=cfg)
            out_mp4 = output_dir / f"{num:03d}_{title_part}_{artist_part}.mp4"

    bgm_m4a = select_bgm_for_script(cfg, script_data, facts_data, script_path=script_path)
    items = build_engine_items(script_data, facts_data, job_dir, cfg=cfg)
    srcs = {"main": Path(facts_data["source_mp4"])}
    music_mp4 = job_dir / "music_clip.mp4"
    if music_mp4.exists():
        srcs["music"] = music_mp4
    for bp in sorted(job_dir.glob("broll_*.mp4")):
        srcs[bp.stem] = bp
    render_explainer_video(items=items, srcs=srcs, bgm_m4a=bgm_m4a, build_dir=job_dir / "build", out_mp4=out_mp4)

    qc_report = run_qc(out_mp4, job_dir=job_dir, json_out=job_dir / "qc_report.json")
    log.info("⑤ QC完了: status=%s, errors=%d, warnings=%d",
             qc_report["status"], len(qc_report["errors"]), len(qc_report["warnings"]))

    if con is not None:
        cid = register_explainer_clip(
            cfg, con, video_id=vid, facts_data=facts_data,
            script_data=script_data, output_path=out_mp4, job_dir=job_dir,
        )
        con.commit()
        uploader.export_video_ledger(cfg, con)
        log.info("⑥ DB/台帳登録完了: clip_id=%d (clip_type=explainer)", cid)
    elif cfg.get("paths", {}).get("db"):
        db_path = resolve_path(cfg["paths"]["db"])
        init_db(db_path)
        with connect(db_path) as own_con:
            cid = register_explainer_clip(
                cfg, own_con, video_id=vid, facts_data=facts_data,
                script_data=script_data, output_path=out_mp4, job_dir=job_dir,
            )
            own_con.commit()
            uploader.export_video_ledger(cfg, own_con)
            log.info("⑥ DB/台帳登録完了: clip_id=%d (clip_type=explainer)", cid)

    angle_label = selected_info.get("angle_ja") or f"{artist_part}: {title_part}"
    record_used_angle(angle_label)
    return out_mp4


def run_explainer_batch(
    cfg: dict[str, Any],
    *,
    url: str | None = None,
    limit: int | None = None,
    whisper_model: str | None = None,
    con: sqlite3.Connection | None = None,
) -> list[Path]:
    """設定または --limit に従って解説型動画を連続生成する。"""
    ex_cfg = cfg.get("explainer") or {}
    wm = whisper_model or str(ex_cfg.get("whisper_model", "base"))
    if url:
        return [run_full_explainer(url=url, whisper_model=wm, cfg=cfg, con=con)]
    count = limit if limit is not None else int(ex_cfg.get("edit_per_run", 1))
    outputs: list[Path] = []
    for _ in range(max(0, count)):
        outputs.append(run_full_explainer(url=None, whisper_model=wm, cfg=cfg, con=con))
    return outputs


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="①scout → ②extract → ③script → ④render 全自動実行")
    ap.add_argument("--url", default=None, help="特定YouTube URLから②以降を実行（省略時は①scoutから自動選定）")
    ap.add_argument("--job-name", default=None, help="作業ディレクトリ名")
    ap.add_argument("--whisper-model", default="base")
    ap.add_argument("--out-file", default=None, help="出力MP4パスを明示指定（再出力時用）")
    args = ap.parse_args()
    out = run_full_explainer(url=args.url, job_name=args.job_name, whisper_model=args.whisper_model, out_file=args.out_file)
    print("GENERATED:", out)
