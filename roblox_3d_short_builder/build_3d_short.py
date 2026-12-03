"""
Three.js 3Dブロックアニメ ショート動画 全自動ビルダー（v7 パイプライン）

処理フロー:
  1. edge-tts で各シーンのナレーションMP3を生成し、ffprobe で実測尺を計測
  2. 実測尺からタイムラインを自動計算
  3. 90s HIPHOPビート＆SEをWAV合成し、ナレーションと完全同期ミックス
  4. Playwright (GPU加速) + FFmpeg で 1080x1920 30fps 完成MP4を書き出し
  5. 指定シーンのクリーン3D背景から 1080x1920 サムネイルPNGを自動生成
  6. 既存チャンネル形式の 投稿文.txt を自動生成
  7. channels/<channel>/2_未投稿ストック/<project_name>/ へ一式を自動配置
"""

import argparse
import asyncio
import base64
import http.server
import json
import math
import shutil
import socketserver
import subprocess
import sys
import threading
import wave
from pathlib import Path

import edge_tts
import numpy as np
from playwright.sync_api import sync_playwright

BUILDER_DIR = Path(__file__).resolve().parent
ROOT_DIR = BUILDER_DIR.parent
SR = 44100


# =========================================================
# 1. ナレーション生成＆実測尺計測
# =========================================================
async def _generate_tts_async(scenes, voice, rate, audio_dir: Path, skip_existing: bool):
    audio_dir.mkdir(parents=True, exist_ok=True)
    durations = {}
    for sc in scenes:
        sid = sc["id"]
        out_mp3 = audio_dir / f"scene_{sid}.mp3"
        if not (skip_existing and out_mp3.exists()):
            comm = edge_tts.Communicate(sc["narration"], voice=voice, rate=rate)
            await comm.save(str(out_mp3))
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(out_mp3),
            ],
            capture_output=True, text=True, check=True,
        )
        durations[sid] = round(float(res.stdout.strip()), 2)
    return durations


def build_timeline(cfg, audio_dir: Path, skip_tts: bool):
    tts_cfg = cfg.get("tts", {})
    voice = tts_cfg.get("voice", "ja-JP-NanamiNeural")
    rate = tts_cfg.get("rate", "+12%")
    pad_sec = float(tts_cfg.get("pad_sec", 0.15))

    print(f"[1/5] Generating narration ({voice}, {rate}) & measuring durations...")
    durations = asyncio.run(
        _generate_tts_async(cfg["scenes"], voice, rate, audio_dir, skip_existing=skip_tts)
    )

    t = 0.0
    timeline = []
    for sc in cfg["scenes"]:
        dur = durations[sc["id"]] + pad_sec
        item = dict(sc)
        item["start"] = round(t, 2)
        item["end"] = round(t + dur, 2)
        timeline.append(item)
        t += dur

    total_duration = round(t, 2)
    print(f"  Total duration: {total_duration:.2f}s ({len(timeline)} scenes)")
    return timeline, total_duration


# =========================================================
# 2. 90s HIPHOPビート＆SE合成 + ナレーションミックス
# =========================================================
def _add_sig(buf, start_sec, sig, gain=1.0):
    s = int(start_sec * SR)
    if s >= len(buf) or s < 0:
        return
    e = min(len(buf), s + len(sig))
    buf[s:e] += sig[: e - s] * gain


def _synth_kick():
    t = np.linspace(0, 0.24, int(SR * 0.24), endpoint=False)
    freq = 42.0 + 103.0 * np.exp(-t / 0.04)
    return np.sin(2 * np.pi * np.cumsum(freq) / SR) * np.exp(-t / 0.075)


def _synth_snare():
    n = int(SR * 0.16)
    t = np.linspace(0, 0.16, n, endpoint=False)
    noise = np.random.default_rng(42).uniform(-1, 1, n)
    tone = np.sin(2 * np.pi * 185.0 * t) * np.exp(-t / 0.03)
    return (noise * 0.7 + tone * 0.45) * np.exp(-t / 0.048)


def _synth_hihat():
    n = int(SR * 0.045)
    t = np.linspace(0, 0.045, n, endpoint=False)
    noise = np.random.default_rng(123).uniform(-1, 1, n)
    return np.diff(noise, prepend=0) * np.exp(-t / 0.012)


def _synth_bass(freq):
    t = np.linspace(0, 0.30, int(SR * 0.30), endpoint=False)
    sig = np.sin(2 * np.pi * freq * t) * 0.75 + np.sin(2 * np.pi * freq * 2 * t) * 0.25
    return sig * np.minimum(1.0, t / 0.01) * np.exp(-t / 0.14)


def _synth_impact():
    t = np.linspace(0, 0.75, int(SR * 0.75), endpoint=False)
    freq = 34.0 + 81.0 * np.exp(-t / 0.18)
    return np.tanh(np.sin(2 * np.pi * np.cumsum(freq) / SR) * 2.0) * np.exp(-t / 0.25)


def _synth_funny_pop():
    t = np.linspace(0, 0.18, int(SR * 0.18), endpoint=False)
    freq = 300.0 + 420.0 * (t / 0.18)
    return np.sin(2 * np.pi * np.cumsum(freq) / SR) * np.exp(-t / 0.06)


def _is_beat_active(t, timeline):
    for sc in timeline:
        if sc["start"] <= t < sc["end"]:
            mode = sc.get("beat_mode", "off")
            local_t = t - sc["start"]
            if mode == "on":
                return True
            if mode == "first_2.2s":
                return local_t < 2.2
            if mode == "after_1.2s":
                return local_t >= 1.2
            return False
    return False


def build_audio_mix(cfg, timeline, total_duration, audio_dir: Path, work_dir: Path):
    print("[2/5] Synthesizing beat/SE and mixing narration tracks...")
    bgm_wav = work_dir / "_temp_bgm.wav"
    mixed_m4a = work_dir / "_temp_mixed_audio.m4a"

    buf = np.zeros(int((total_duration + 0.5) * SR), dtype=np.float32)
    kick, snare, hat = _synth_kick(), _synth_snare(), _synth_hihat()
    impact, pop = _synth_impact(), _synth_funny_pop()

    for sc in timeline:
        se = sc.get("se")
        if se == "impact":
            _add_sig(buf, sc["start"], impact, 0.42)
        elif se == "funny_pop":
            _add_sig(buf, sc["start"], pop, 0.35)

    bpm = float(cfg.get("bpm", 92.0))
    step_sec = (60.0 / bpm) / 4.0
    for step in range(int(total_duration / step_sec)):
        t = step * step_sec
        if not _is_beat_active(t, timeline):
            continue
        s16 = step % 16
        if s16 in (0, 7, 10):
            _add_sig(buf, t, kick, 0.28)
        if s16 in (4, 12):
            _add_sig(buf, t, snare, 0.16)
        if s16 % 2 == 0:
            _add_sig(buf, t, hat, 0.07 if s16 % 4 == 0 else 0.035)
        if s16 == 0:
            _add_sig(buf, t, _synth_bass(65.41), 0.16)
        elif s16 == 6:
            _add_sig(buf, t, _synth_bass(77.78), 0.15)
        elif s16 == 10:
            _add_sig(buf, t, _synth_bass(87.31), 0.15)
        elif s16 == 14:
            _add_sig(buf, t, _synth_bass(73.42), 0.15)

    pcm = (np.clip(buf, -0.95, 0.95) * 32767.0).astype(np.int16)
    stereo = np.column_stack((pcm, pcm))
    with wave.open(str(bgm_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(stereo.tobytes())

    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(bgm_wav)]
    for sc in timeline:
        cmd += ["-i", str(audio_dir / f"scene_{sc['id']}.mp3")]

    filters = ["[0:a]volume=0.85[bgm]"]
    labels = ["[bgm]"]
    for i, sc in enumerate(timeline, start=1):
        delay_ms = int(round(sc["start"] * 1000))
        lbl = f"n{sc['id']}"
        filters.append(f"[{i}:a]adelay={delay_ms}|{delay_ms},volume=1.15[{lbl}]")
        labels.append(f"[{lbl}]")

    filters.append(
        f"{''.join(labels)}amix=inputs={len(labels)}:duration=first:normalize=0,"
        f"alimiter=limit=0.95[aout]"
    )
    cmd += [
        "-filter_complex", ";".join(filters),
        "-map", "[aout]",
        "-t", f"{total_duration:.2f}",
        "-c:a", "aac", "-b:a", "192k",
        str(mixed_m4a),
    ]
    subprocess.run(cmd, check=True)
    bgm_wav.unlink(missing_ok=True)
    return mixed_m4a


# =========================================================
# 3. 1080x1920 MP4 書き出し & サムネイル自動生成
# =========================================================
class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, directory=None, **kwargs):
        super().__init__(*args, directory=directory, **kwargs)

    def log_message(self, format, *args):
        pass


def render_mp4_and_thumbnail(cfg, timeline, total_duration, mixed_audio: Path, work_dir: Path):
    fps = int(cfg.get("fps", 30))
    scene_html = (BUILDER_DIR / cfg["scene_html"]).resolve()
    out_mp4 = work_dir / cfg["output_mp4_name"]
    out_thumb = work_dir / cfg["output_thumb_name"]

    handler = lambda *a, **kw: _QuietHandler(*a, directory=str(scene_html.parent), **kw)
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    print(f"[3/5] Rendering 1080x1920 @ {fps}fps MP4 ({total_duration:.2f}s)...")
    total_frames = int(math.ceil(total_duration * fps))
    ff_log = work_dir / "_temp_ffmpeg.log"
    ff_err = open(ff_log, "wb")
    ff = subprocess.Popen(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(fps), "-i", "-",
            "-i", str(mixed_audio),
            "-vf", "scale=1080:1920:flags=lanczos",
            "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "copy", "-shortest", "-movflags", "+faststart",
            str(out_mp4),
        ],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=ff_err,
    )

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--use-gl=angle", "--use-angle=d3d11", "--enable-webgl", "--ignore-gpu-blocklist"],
            )
            ctx = browser.new_context(viewport={"width": 360, "height": 640}, device_scale_factor=2)
            page = ctx.new_page()
            page.goto(f"http://127.0.0.1:{port}/{scene_html.name}?export=1", wait_until="networkidle")
            page.wait_for_function('() => typeof window.renderAt === "function"')

            # 外部JSONタイムライン＆文言の同期（対応HTMLの場合）
            ext_payload = {
                "totalDuration": total_duration,
                "topTitle": cfg.get("top_title", {}),
                "scenes": [
                    {
                        "id": s["id"],
                        "start": s["start"],
                        "end": s["end"],
                        "title": s["title"],
                        "html": s["subtitle_html"],
                        "tsukkomi": s.get("tsukkomi"),
                    }
                    for s in timeline
                ],
            }
            page.evaluate(
                "(payload) => { if (typeof window.applyExternalConfig === 'function') window.applyExternalConfig(payload); }",
                ext_payload,
            )

            for f in range(total_frames):
                t = f / fps
                page.evaluate(f"window.renderAt({t:.4f})")
                ff.stdin.write(page.screenshot(type="jpeg", quality=92))
                if (f + 1) % 120 == 0 or f == total_frames - 1:
                    print(f"  Rendered {f + 1}/{total_frames} frames ({(f + 1)/total_frames*100:.1f}%)", flush=True)

            # サムネイル生成（1080x1920 高精細）
            print("[4/5] Generating 1080x1920 thumbnail PNG...")
            thumb_cfg = cfg["thumbnail"]
            cap_sc = next(s for s in timeline if s["id"] == thumb_cfg["capture_scene_id"])
            cap_t = min(cap_sc["end"] - 0.1, cap_sc["start"] + float(thumb_cfg.get("capture_offset_sec", 2.0)))

            ctx3 = browser.new_context(viewport={"width": 360, "height": 640}, device_scale_factor=3)
            p_bg = ctx3.new_page()
            p_bg.goto(f"http://127.0.0.1:{port}/{scene_html.name}?export=1", wait_until="networkidle")
            p_bg.wait_for_function('() => typeof window.renderAt === "function"')
            p_bg.evaluate(
                "(payload) => { if (typeof window.applyExternalConfig === 'function') window.applyExternalConfig(payload); }",
                ext_payload,
            )
            p_bg.evaluate(
                f"""() => {{
                for (const sel of ['.top-title-wrap', '.subtitle-overlay', '.tsukkomi-box', '.progress-bar-wrap']) {{
                    const el = document.querySelector(sel);
                    if (el) el.style.display = 'none';
                }}
                window.renderAt({cap_t:.4f});
            }}"""
            )
            bg_b64 = base64.b64encode(p_bg.screenshot(type="png")).decode("ascii")

            thumb_html = f"""<!DOCTYPE html><html lang="ja"><head><meta charset="UTF-8"><style>
              * {{ box-sizing:border-box; margin:0; padding:0; }}
              body {{ width:360px; height:640px; overflow:hidden; position:relative;
                font-family:"Hiragino Kaku Gothic ProN","Yu Gothic","Meiryo",sans-serif; background:#000; }}
              .bg {{ position:absolute; inset:0; width:100%; height:100%; object-fit:cover; filter:contrast(1.14) saturate(1.18); }}
              .vignette {{ position:absolute; inset:0; background:linear-gradient(180deg, rgba(0,0,0,0.84) 0%, rgba(0,0,0,0.06) 36%, rgba(0,0,0,0.06) 64%, rgba(0,0,0,0.90) 100%); }}
              .top {{ position:absolute; top:38px; left:10px; right:10px; text-align:center; display:flex; flex-direction:column; align-items:center; gap:6px; }}
              .pill {{ background:#e62e4d; color:#fff; font-size:13.5px; font-weight:900; padding:4px 14px; border-radius:999px; letter-spacing:0.06em; box-shadow:0 4px 14px rgba(230,46,77,0.65); }}
              .main1 {{ font-size:32px; font-weight:900; color:#ffe047; line-height:1.15; text-shadow:-3px -3px 0 #000,3px -3px 0 #000,-3px 3px 0 #000,3px 3px 0 #000,0 6px 18px rgba(0,0,0,0.95); }}
              .main2 {{ font-size:29px; font-weight:900; color:#fff; line-height:1.18; text-shadow:-3px -3px 0 #000,3px -3px 0 #000,-3px 3px 0 #000,3px 3px 0 #000,0 6px 18px rgba(0,0,0,0.95); }}
              .bottom {{ position:absolute; bottom:44px; left:12px; right:12px; text-align:center; display:flex; flex-direction:column; align-items:center; gap:8px; }}
              .sub {{ background:rgba(0,0,0,0.75); border:2px solid #ffd166; color:#ffd166; font-size:15px; font-weight:900; padding:6px 14px; border-radius:8px; }}
              .names {{ font-size:21px; font-weight:900; color:#fff; letter-spacing:0.08em; text-shadow:0 3px 12px #000; }}
            </style></head><body>
              <img class="bg" src="data:image/png;base64,{bg_b64}" />
              <div class="vignette"></div>
              <div class="top">
                <div class="pill">{thumb_cfg['pill']}</div>
                <div class="main1">{thumb_cfg['main1']}</div>
                <div class="main2">{thumb_cfg['main2']}</div>
              </div>
              <div class="bottom">
                <div class="sub">{thumb_cfg['sub']}</div>
                <div class="names">{thumb_cfg['names']}</div>
              </div>
            </body></html>"""
            p_th = ctx3.new_page()
            p_th.set_content(thumb_html)
            p_th.screenshot(path=str(out_thumb), type="png")
            browser.close()
    finally:
        if ff.stdin:
            ff.stdin.close()
        ret = ff.wait()
        ff_err.close()
        httpd.shutdown()
        if ret != 0:
            raise RuntimeError(ff_log.read_text(encoding="utf-8", errors="ignore"))
        ff_log.unlink(missing_ok=True)
        mixed_audio.unlink(missing_ok=True)

    return out_mp4, out_thumb


# =========================================================
# 4. 投稿文.txt 自動生成 & チャンネル未投稿ストックへ配置
# =========================================================
def generate_post_text(cfg, work_dir: Path):
    print("[5/5] Generating 投稿文.txt...")
    post = cfg["post"]
    titles_block = "\n".join(f"案{i}: {t}" for i, t in enumerate(post["titles"], 1))
    artist_block = "\n".join(post.get("artist_info", []))
    tags_line = ", ".join(post.get("studio_tags", []))
    pins_block = "\n\n".join(
        f"【パターン{i}】\n{c}" for i, c in enumerate(post.get("pinned_comments", []), 1)
    )

    content = f"""============================================================
■ 1. YouTubeタイトル（一番刺さるものを1つ選んでコピペ）
============================================================
{titles_block}


============================================================
■ 2. 概要欄（説明文・そのままコピペ用）
============================================================
{post['description_lead']}
{post['description_detail']}

■ 登場アーティスト・楽曲情報
{artist_block}

────────────────────
■ クレジット・補足
※本動画は実話エピソードを分かりやすく伝えるため、独自の3Dアニメーションおよび日本語ナレーションで再現した解説コンテンツです。
────────────────────

{post['hashtags']}


============================================================
■ 3. YouTube Studio「タグ（詳細設定のタグ欄）」コピペ用
============================================================
{tags_line}


============================================================
■ 4. 固定コメント（ピン留め用）
============================================================
{pins_block}
"""
    out_txt = work_dir / "投稿文.txt"
    out_txt.write_text(content, encoding="utf-8")
    return out_txt


def main():
    parser = argparse.ArgumentParser(description="Three.js 3Dブロックアニメ ショート動画ビルダー (v7)")
    parser.add_argument("--config", required=True, help="企画設定JSONのパス")
    parser.add_argument("--skip-tts", action="store_true", help="既存ナレーションMP3を再利用する")
    parser.add_argument("--no-copy", action="store_true", help="channels/*/2_未投稿ストック/ への自動コピーをスキップ")
    args = parser.parse_args()

    cfg_path = Path(args.config).resolve()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    work_dir = BUILDER_DIR / "output" / cfg["project_name"]
    audio_dir = work_dir / "audio"
    work_dir.mkdir(parents=True, exist_ok=True)

    timeline, total_duration = build_timeline(cfg, audio_dir, skip_tts=args.skip_tts)
    mixed_audio = build_audio_mix(cfg, timeline, total_duration, audio_dir, work_dir)
    out_mp4, out_thumb = render_mp4_and_thumbnail(cfg, timeline, total_duration, mixed_audio, work_dir)
    out_txt = generate_post_text(cfg, work_dir)

    print(f"\n✅ Build complete: {work_dir}")
    print(f"  - MP4      : {out_mp4}")
    print(f"  - Thumbnail: {out_thumb}")
    print(f"  - Post text: {out_txt}")

    if not args.no_copy and cfg.get("channel"):
        stock_dir = ROOT_DIR / "channels" / cfg["channel"] / "2_未投稿ストック" / cfg["project_name"]
        stock_dir.mkdir(parents=True, exist_ok=True)
        for src in (out_mp4, out_thumb, out_txt):
            shutil.copy2(src, stock_dir / src.name)
        print(f"📦 Copied to stock: {stock_dir}")


if __name__ == "__main__":
    main()
