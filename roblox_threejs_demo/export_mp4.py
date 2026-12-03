import http.server
import math
import os
import socketserver
import subprocess
import sys
import threading
import wave
from pathlib import Path

import numpy as np
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
AUDIO_DIR = BASE_DIR / "audio"
OUT_MP4 = BASE_DIR / "eminem_dre_shorts.mp4"
TEMP_BGM = BASE_DIR / "_temp_bgm.wav"
TEMP_MIXED_AUDIO = BASE_DIR / "_temp_mixed_audio.m4a"

FPS = 30
TOTAL_DURATION = 61.6
BPM = 92.0
SR = 44100

SCENE_STARTS = [
    (1, 0.0),
    (2, 7.9),
    (3, 15.3),
    (4, 22.8),
    (5, 30.1),
    (6, 36.1),
    (7, 44.3),
    (8, 51.5),
]


def add_signal(buf: np.ndarray, start_sec: float, sig: np.ndarray, gain: float = 1.0):
    s = int(start_sec * SR)
    if s >= len(buf) or s < 0:
        return
    e = min(len(buf), s + len(sig))
    buf[s:e] += sig[: e - s] * gain


def synth_kick():
    dur = 0.24
    t = np.linspace(0, dur, int(SR * dur), endpoint=False)
    freq = 42.0 + (145.0 - 42.0) * np.exp(-t / 0.04)
    phase = 2 * np.pi * np.cumsum(freq) / SR
    env = np.exp(-t / 0.075)
    return np.sin(phase) * env


def synth_snare():
    dur = 0.16
    n = int(SR * dur)
    t = np.linspace(0, dur, n, endpoint=False)
    rng = np.random.default_rng(42)
    noise = rng.uniform(-1, 1, n)
    tone = np.sin(2 * np.pi * 185.0 * t) * np.exp(-t / 0.03)
    env = np.exp(-t / 0.048)
    return (noise * 0.7 + tone * 0.45) * env


def synth_hihat():
    dur = 0.045
    n = int(SR * dur)
    t = np.linspace(0, dur, n, endpoint=False)
    rng = np.random.default_rng(123)
    noise = rng.uniform(-1, 1, n)
    # 簡易ハイパス（差分）
    hp = np.diff(noise, prepend=0)
    return hp * np.exp(-t / 0.012)


def synth_bass(freq: float):
    dur = 0.30
    t = np.linspace(0, dur, int(SR * dur), endpoint=False)
    sig = np.sin(2 * np.pi * freq * t) * 0.75 + np.sin(2 * np.pi * freq * 2 * t) * 0.25
    env = np.minimum(1.0, t / 0.01) * np.exp(-t / 0.14)
    return sig * env


def synth_impact():
    dur = 0.75
    t = np.linspace(0, dur, int(SR * dur), endpoint=False)
    freq = 34.0 + (115.0 - 34.0) * np.exp(-t / 0.18)
    phase = 2 * np.pi * np.cumsum(freq) / SR
    env = np.exp(-t / 0.25)
    return np.tanh(np.sin(phase) * 2.0) * env


def synth_funny_pop():
    dur = 0.18
    t = np.linspace(0, dur, int(SR * dur), endpoint=False)
    freq = 300.0 + 420.0 * (t / dur)
    phase = 2 * np.pi * np.cumsum(freq) / SR
    env = np.exp(-t / 0.06)
    return np.sin(phase) * env


def generate_bgm_and_se_wav():
    print("[1/3] Generating 90s HIPHOP beat & SE track...")
    total_samples = int((TOTAL_DURATION + 0.5) * SR)
    buf = np.zeros(total_samples, dtype=np.float32)

    kick = synth_kick()
    snare = synth_snare()
    hat = synth_hihat()
    impact = synth_impact()
    pop = synth_funny_pop()

    # シーン切替SE
    add_signal(buf, 0.0, impact, 0.42)
    add_signal(buf, 22.8, impact, 0.42)
    add_signal(buf, 30.1, pop, 0.35)
    add_signal(buf, 51.5, impact, 0.42)

    # 90s Boom Bap ビート配置
    step_sec = (60.0 / BPM) / 4.0
    total_steps = int(TOTAL_DURATION / step_sec)
    for step in range(total_steps):
        t = step * step_sec
        beat_active = (
            (0.0 <= t < 2.2)
            or (16.5 <= t < 30.1)
            or (36.1 <= t < 44.3)
            or (51.5 <= t < TOTAL_DURATION)
        )
        if not beat_active:
            continue
        s16 = step % 16
        if s16 in (0, 7, 10):
            add_signal(buf, t, kick, 0.28)
        if s16 in (4, 12):
            add_signal(buf, t, snare, 0.16)
        if s16 % 2 == 0:
            add_signal(buf, t, hat, 0.07 if s16 % 4 == 0 else 0.035)
        if s16 == 0:
            add_signal(buf, t, synth_bass(65.41), 0.16)
        elif s16 == 6:
            add_signal(buf, t, synth_bass(77.78), 0.15)
        elif s16 == 10:
            add_signal(buf, t, synth_bass(87.31), 0.15)
        elif s16 == 14:
            add_signal(buf, t, synth_bass(73.42), 0.15)

    buf = np.clip(buf, -0.95, 0.95)
    pcm = (buf * 32767.0).astype(np.int16)
    stereo = np.column_stack((pcm, pcm))
    with wave.open(str(TEMP_BGM), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(stereo.tobytes())


def mix_audio_tracks():
    print("[2/3] Mixing narration MP3s with beat track...")
    cmd = ["ffmpeg", "-y", "-i", str(TEMP_BGM)]
    for idx, _ in SCENE_STARTS:
        cmd += ["-i", str(AUDIO_DIR / f"scene_{idx}.mp3")]

    filters = ["[0:a]volume=0.85[bgm]"]
    mix_labels = ["[bgm]"]
    for i, (idx, start_sec) in enumerate(SCENE_STARTS, start=1):
        delay_ms = int(round(start_sec * 1000))
        lbl = f"n{idx}"
        filters.append(f"[{i}:a]adelay={delay_ms}|{delay_ms},volume=1.15[{lbl}]")
        mix_labels.append(f"[{lbl}]")

    n_inputs = len(mix_labels)
    filters.append(
        f"{''.join(mix_labels)}amix=inputs={n_inputs}:duration=first:normalize=0,"
        f"alimiter=limit=0.95[aout]"
    )

    cmd += [
        "-filter_complex", ";".join(filters),
        "-map", "[aout]",
        "-t", f"{TOTAL_DURATION:.2f}",
        "-c:a", "aac",
        "-b:a", "192k",
        str(TEMP_MIXED_AUDIO),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def log_message(self, format, *args):
        pass


def render_video_to_mp4():
    print("[3/3] Rendering 1080x1920 @ 30fps via Playwright + FFmpeg...")
    httpd = socketserver.TCPServer(("127.0.0.1", 0), QuietHandler)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()

    total_frames = int(math.ceil(TOTAL_DURATION * FPS))
    ffmpeg_cmd = [
        "ffmpeg", "-y",
        "-loglevel", "error",
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "-framerate", str(FPS),
        "-i", "-",
        "-i", str(TEMP_MIXED_AUDIO),
        "-vf", "scale=1080:1920:flags=lanczos",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "18",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        "-shortest",
        "-movflags", "+faststart",
        str(OUT_MP4),
    ]

    ff_log = BASE_DIR / "_temp_ffmpeg.log"
    ff_err_file = open(ff_log, "wb")
    ff = subprocess.Popen(
        ffmpeg_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=ff_err_file,
    )

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--use-gl=angle",
                    "--use-angle=d3d11",
                    "--enable-webgl",
                    "--ignore-gpu-blocklist",
                ],
            )
            context = browser.new_context(
                viewport={"width": 360, "height": 640},
                device_scale_factor=2,  # 720x1280高速レンダリング → FFmpegで1080x1920へ
            )
            page = context.new_page()
            page.goto(
                f"http://127.0.0.1:{port}/hiphop_eminem_dre.html?export=1",
                wait_until="networkidle",
                timeout=30000,
            )
            page.wait_for_function("() => typeof window.renderAt === 'function'", timeout=15000)

            for f in range(total_frames):
                t = f / FPS
                page.evaluate(f"window.renderAt({t:.4f})")
                jpg = page.screenshot(type="jpeg", quality=92)
                ff.stdin.write(jpg)
                if (f + 1) % 60 == 0 or f == total_frames - 1:
                    pct = (f + 1) / total_frames * 100
                    print(f"  Rendered {f + 1}/{total_frames} frames ({pct:.1f}%)", flush=True)

            browser.close()
    finally:
        if ff.stdin:
            ff.stdin.close()
        ret = ff.wait()
        ff_err_file.close()
        httpd.shutdown()
        if ret != 0:
            stderr_out = ff_log.read_text(encoding="utf-8", errors="ignore")
            print("FFmpeg error:", stderr_out, file=sys.stderr)
            raise RuntimeError(f"FFmpeg exited with code {ret}")
        if ff_log.exists():
            ff_log.unlink()

    # 一時ファイル削除
    for tmp in (TEMP_BGM, TEMP_MIXED_AUDIO):
        if tmp.exists():
            tmp.unlink()

    print(f"Done! Saved to: {OUT_MP4}")


if __name__ == "__main__":
    generate_bgm_and_se_wav()
    mix_audio_tracks()
    render_video_to_mp4()
