import base64
import http.server
import socketserver
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = Path(__file__).resolve().parent


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE), **kwargs)

    def log_message(self, format, *args):
        pass


def main():
    httpd = socketserver.TCPServer(("127.0.0.1", 0), QuietHandler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--use-gl=angle", "--use-angle=d3d11", "--enable-webgl", "--ignore-gpu-blocklist"],
        )
        ctx = browser.new_context(viewport={"width": 360, "height": 640}, device_scale_factor=3)
        page = ctx.new_page()
        page.goto(f"http://127.0.0.1:{port}/hiphop_eminem_dre.html?export=1", wait_until="networkidle")
        page.wait_for_function('() => typeof window.renderAt === "function"')

        # Scene 8（金色スポットライトのエミネム＆Dr.ドレー）のクリーンな3D映像のみキャプチャ
        page.evaluate(
            """() => {
            document.querySelector('.top-title-wrap').style.display = 'none';
            document.querySelector('.subtitle-overlay').style.display = 'none';
            document.querySelector('.tsukkomi-box').style.display = 'none';
            document.querySelector('.progress-bar-wrap').style.display = 'none';
            window.renderAt(55.2);
        }"""
        )
        bg_b64 = base64.b64encode(page.screenshot(type="png")).decode("ascii")

        thumb_html = f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 360px; height: 640px; overflow: hidden; position: relative;
    font-family: "Hiragino Kaku Gothic ProN", "Yu Gothic", "Meiryo", sans-serif;
    background: #000;
  }}
  .bg {{
    position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover;
    filter: contrast(1.14) saturate(1.18);
  }}
  .vignette {{
    position: absolute; inset: 0;
    background: linear-gradient(180deg,
      rgba(0,0,0,0.84) 0%,
      rgba(0,0,0,0.06) 36%,
      rgba(0,0,0,0.06) 64%,
      rgba(0,0,0,0.90) 100%);
  }}
  .top {{
    position: absolute; top: 38px; left: 10px; right: 10px;
    text-align: center; display: flex; flex-direction: column; align-items: center; gap: 6px;
  }}
  .pill {{
    background: #e62e4d; color: #fff; font-size: 13.5px; font-weight: 900;
    padding: 4px 14px; border-radius: 999px; letter-spacing: 0.06em;
    box-shadow: 0 4px 14px rgba(230,46,77,0.65);
  }}
  .main1 {{
    font-size: 32px; font-weight: 900; color: #ffe047; line-height: 1.15;
    text-shadow: -3px -3px 0 #000, 3px -3px 0 #000, -3px 3px 0 #000, 3px 3px 0 #000, 0 6px 18px rgba(0,0,0,0.95);
  }}
  .main2 {{
    font-size: 29px; font-weight: 900; color: #ffffff; line-height: 1.18;
    text-shadow: -3px -3px 0 #000, 3px -3px 0 #000, -3px 3px 0 #000, 3px 3px 0 #000, 0 6px 18px rgba(0,0,0,0.95);
  }}
  .bottom {{
    position: absolute; bottom: 44px; left: 12px; right: 12px;
    text-align: center; display: flex; flex-direction: column; align-items: center; gap: 8px;
  }}
  .sub {{
    background: rgba(0,0,0,0.75); border: 2px solid #ffd166; color: #ffd166;
    font-size: 15px; font-weight: 900; padding: 6px 14px; border-radius: 8px;
  }}
  .names {{
    font-size: 21px; font-weight: 900; color: #ffffff; letter-spacing: 0.08em;
    text-shadow: 0 3px 12px #000;
  }}
</style>
</head>
<body>
  <img class="bg" src="data:image/png;base64,{bg_b64}" />
  <div class="vignette"></div>
  <div class="top">
    <div class="pill">HIPHOP 伝説の実話</div>
    <div class="main1">再生10秒で即決！</div>
    <div class="main2">「今すぐ探せ！」</div>
  </div>
  <div class="bottom">
    <div class="sub">床の1枚のCDから最強ラッパー誕生</div>
    <div class="names">EMINEM × Dr. DRE</div>
  </div>
</body>
</html>"""

        page2 = ctx.new_page()
        page2.set_content(thumb_html)
        out_path = BASE / "thumbnail_eminem_dre.png"
        page2.screenshot(path=str(out_path), type="png")
        browser.close()

    httpd.shutdown()
    for tmp in ("_thumb_bg.png", "_thumb_dre.png"):
        p_tmp = BASE / tmp
        if p_tmp.exists():
            p_tmp.unlink()
    print(f"Saved: {out_path}")


if __name__ == "__main__":
    main()
