"""ローカル Web 管理UI（3ステップ・フローUI + Range対応MP4プレビュー + 高速再出力 + 設定保存 + カード型分析レポート）。"""
from __future__ import annotations

import json
import mimetypes
import re
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from db.database import connect, init_db
from modules import editor, reporter, uploader, watcher
from modules.config import ROOT, load_settings, log, resolve_path


class JobManager:
    """バックグラウンドで main.py サブコマンドを1つずつ安全に実行しログを保持する。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running: bool = False
        self.current_cmd: str = ""
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.returncode: int | None = None
        self.logs: deque[str] = deque(maxlen=400)

    def start(self, cmd_args: list[str], label: str) -> tuple[bool, str]:
        with self._lock:
            if self.running:
                return False, f"現在「{self.current_cmd}」を実行中です。完了までお待ちください。"
            self.running = True
            self.current_cmd = label
            self.started_at = time.time()
            self.finished_at = None
            self.returncode = None
            self.logs.clear()
            self.logs.append(f"$ python main.py {' '.join(cmd_args)}")

        t = threading.Thread(target=self._run_proc, args=(cmd_args,), daemon=True)
        t.start()
        return True, f"「{label}」を開始しました。"

    def _run_proc(self, cmd_args: list[str]) -> None:
        try:
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "main.py"), *cmd_args],
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                with self._lock:
                    self.logs.append(line.rstrip("\r\n"))
            rc = proc.wait()
        except Exception as e:  # noqa: BLE001
            with self._lock:
                self.logs.append(f"[ERROR] {e}")
            rc = 1
        with self._lock:
            self.returncode = rc
            self.finished_at = time.time()
            self.running = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "current_cmd": self.current_cmd,
                "returncode": self.returncode,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "logs": list(self.logs),
            }


JOBS = JobManager()

ALLOWED_JOBS: dict[str, tuple[list[str], str]] = {
    "run": (["run"], "全自動パイプライン (run)"),
    "discover": (["discover"], "海外ヒップホップ自動ネタ収集 (discover)"),
    "analyze": (["analyze"], "字幕解析・企画抽出 (analyze)"),
    "edit": (["edit"], "ショート動画編集 (edit)"),
    "stats": (["stats"], "YouTube統計同期 (stats)"),
    "report": (["report"], "AI分析レポート生成 (report)"),
    "upload_one": (["upload", "--limit", "1"], "テスト予約投稿 1本 (upload --limit 1)"),
    "status": (["status"], "フォルダ同期・台帳更新 (status)"),
}


def update_settings_yaml(updates: dict[str, Any], settings_path: Path | None = None) -> None:
    """settings.yaml のコメントを保ったまま主要設定値（セクション:キー）を安全に更新する。"""
    p = settings_path or (ROOT / "config" / "settings.yaml")
    lines = p.read_text(encoding="utf-8").splitlines()
    # updates のキー形式: "section.key" -> value
    cur_section = ""
    out: list[str] = []
    for raw in lines:
        sec_m = re.match(r"^([A-Za-z0-9_]+):\s*(?:#.*)?$", raw)
        if sec_m and not raw.startswith(" "):
            cur_section = sec_m.group(1)
            out.append(raw)
            continue
        kv_m = re.match(r"^(\s{2})([A-Za-z0-9_]+):\s*([^#\r\n]*?)(\s*(?:#.*)?)$", raw)
        if kv_m and cur_section:
            indent, key, _val, comment = kv_m.groups()
            full_key = f"{cur_section}.{key}"
            if full_key in updates:
                v = updates[full_key]
                v_str = ("true" if v else "false") if isinstance(v, bool) else str(int(v))
                out.append(f"{indent}{key}: {v_str}{comment}")
                continue
        out.append(raw)
    p.write_text("\n".join(out) + "\n", encoding="utf-8")


def feedback_file_path(cfg: dict[str, Any] | None = None) -> Path:
    """修正要望メモファイル (FEEDBACK.md) のパスを返す。"""
    p = (cfg or {}).get("paths", {}).get("feedback", "FEEDBACK.md")
    return resolve_path(p)


def read_feedback_items(path: Path | None = None) -> list[dict[str, Any]]:
    """FEEDBACK.md から要望リストを読み込む。"""
    fp = path or feedback_file_path()
    if not fp.exists():
        return []
    items: list[dict[str, Any]] = []
    for raw in fp.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^- \[([ xX])\]\s+\[([^\]]+)\]\s+\(([^)]+)\)\s+(.+)$", raw.strip())
        if m:
            done_flag, ts, target, text = m.groups()
            items.append({
                "id": len(items),
                "done": done_flag.lower() == "x",
                "created_at": ts,
                "target": target,
                "text": text,
            })
    return items


def write_feedback_items(items: list[dict[str, Any]], path: Path | None = None) -> Path:
    """要望リストを FEEDBACK.md に書き出す。"""
    fp = path or feedback_file_path()
    lines = [
        "# 💬 修正要望・改善メモ（UI連携）",
        "",
        "UIの「💬 要望メモ」から登録した改善リクエスト・動画へのメモ一覧です。",
        "AIに「`FEEDBACK.md` の未対応を直して」と伝えるとそのまま実装できます。",
        "",
    ]
    for it in items:
        mark = "x" if it.get("done") else " "
        lines.append(f"- [{mark}] [{it['created_at']}] ({it['target']}) {it['text']}")
    fp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return fp


def build_overview_payload(cfg: dict[str, Any]) -> dict[str, Any]:
    """ダッシュボード用の集計・設定情報を返す。"""
    db_path = resolve_path(cfg["paths"]["db"])
    init_db(db_path)
    with connect(db_path) as con:
        counts = {
            r["status"]: int(r["cnt"])
            for r in con.execute("SELECT status, COUNT(*) AS cnt FROM clips GROUP BY status").fetchall()
        }
        v_counts = {
            r["status"]: int(r["cnt"])
            for r in con.execute("SELECT status, COUNT(*) AS cnt FROM videos GROUP BY status").fetchall()
        }
        totals = con.execute(
            "SELECT COALESCE(SUM(views),0) AS views, COALESCE(SUM(likes),0) AS likes, "
            "COALESCE(SUM(comments),0) AS comments FROM clips WHERE status='uploaded'"
        ).fetchone()
    token_exists = resolve_path(cfg["paths"]["token"]).exists()
    secret_exists = resolve_path(cfg["paths"]["client_secret"]).exists()
    return {
        "counts": {
            "sources": sum(v_counts.values()),
            "sources_new": v_counts.get("new", 0),
            "planned": counts.get("planned", 0),
            "candidate": counts.get("candidate", 0),
            "edited": counts.get("edited", 0),
            "uploaded": counts.get("uploaded", 0),
            "trashed": counts.get("trashed", 0),
            "failed": counts.get("failed", 0),
        },
        "totals": {
            "views": int(totals["views"]),
            "likes": int(totals["likes"]),
            "comments": int(totals["comments"]),
        },
        "auth": {
            "client_secret": secret_exists,
            "token": token_exists,
        },
        "settings": {
            "upload_enabled": bool(cfg.get("upload", {}).get("enabled", False)),
            "discovery_enabled": bool(cfg.get("discovery", {}).get("enabled", False)),
            "hook_enabled": bool(cfg.get("editor", {}).get("hook_enabled", False)),
            "bgm_enabled": bool(cfg.get("editor", {}).get("bgm_enabled", False)),
            "edit_per_run": int(cfg.get("automation", {}).get("edit_per_run", 3)),
            "post_windows": cfg.get("upload", {}).get("post_windows", []),
            "gemini_model": cfg.get("gemini", {}).get("model", ""),
        },
    }


def build_clips_payload(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """全クリップ一覧をUI用JSON形式で返す。"""
    db_path = resolve_path(cfg["paths"]["db"])
    with connect(db_path) as con:
        rows = con.execute(
            """SELECT id, video_id, clip_type, status, viral_score, viral_reason,
                      start_sec, end_sec, hook_start, hook_end,
                      title, headline, title_sub, title_main, bottom_comment, cta_text,
                      bgm_query, description, emphasis, output_path,
                      youtube_id, publish_at, uploaded_at,
                      views, likes, comments, avg_view_sec, avg_view_pct, error, trash_reason
               FROM clips ORDER BY id DESC"""
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        has_file = bool(r["output_path"] and resolve_path(r["output_path"]).exists())
        desc_full = uploader.build_description(cfg, r)
        out.append(
            {
                "id": int(r["id"]),
                "video_id": r["video_id"],
                "clip_type": r["clip_type"],
                "status": r["status"],
                "viral_score": int(r["viral_score"] or 0),
                "viral_reason": r["viral_reason"] or "",
                "start_sec": float(r["start_sec"]),
                "end_sec": float(r["end_sec"]),
                "has_hook": abs(float(r["hook_end"]) - float(r["hook_start"])) >= 0.5,
                "title": r["title"],
                "copy_title": f"{r['title']} #Shorts",
                "copy_description": desc_full,
                "title_sub": r["title_sub"] or "",
                "title_main": r["title_main"] or r["headline"] or "",
                "bottom_comment": r["bottom_comment"] or "",
                "cta_text": r["cta_text"] or "",
                "bgm_query": r["bgm_query"] or "",
                "file_name": Path(r["output_path"]).name if r["output_path"] else "",
                "has_file": has_file,
                "youtube_id": r["youtube_id"] or "",
                "publish_at": r["publish_at"] or "",
                "uploaded_at": r["uploaded_at"] or "",
                "views": int(r["views"] or 0),
                "likes": int(r["likes"] or 0),
                "comments": int(r["comments"] or 0),
                "avg_view_pct": r["avg_view_pct"],
                "error": r["error"] or "",
                "trash_reason": r["trash_reason"] or "",
            }
        )
    return out


def build_sources_payload(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """1_ネタ倉庫/ の元動画一覧を返す。"""
    db_path = resolve_path(cfg["paths"]["db"])
    with connect(db_path) as con:
        rows = con.execute(
            "SELECT video_id, playlist_id, title, duration, status, error, created_at FROM videos ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
        clip_cnts = {
            r["video_id"]: int(r["cnt"])
            for r in con.execute("SELECT video_id, COUNT(*) AS cnt FROM clips GROUP BY video_id").fetchall()
        }
    out: list[dict[str, Any]] = []
    for r in rows:
        vid = r["video_id"]
        mp4 = watcher.find_local_source_mp4(cfg, vid)
        out.append(
            {
                "video_id": vid,
                "playlist_id": r["playlist_id"],
                "title": r["title"] or vid,
                "duration": int(r["duration"]) if r["duration"] else 0,
                "status": r["status"],
                "error": r["error"] or "",
                "mp4_mb": round(mp4.stat().st_size / (1024 * 1024), 1) if mp4 else None,
                "clip_count": clip_cnts.get(vid, 0),
            }
        )
    return out


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>YouTube Shorts 自動切り抜きスタジオ</title>
<style>
  :root {
    --bg: #0d1017; --card: #161a24; --border: #262c3d; --text: #eef1f7;
    --muted: #94a3b8; --accent: #3b82f6; --green: #22c55e; --yellow: #eab308;
    --red: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Segoe UI", "Hiragino Kaku Gothic ProN", sans-serif; background: var(--bg); color: var(--text); }
  header { display: flex; justify-content: space-between; align-items: center; padding: 12px 24px; border-bottom: 1px solid var(--border); background: #121620; position: sticky; top: 0; z-index: 20; gap: 12px; flex-wrap: wrap; }
  header h1 { margin: 0; font-size: 17px; display: flex; align-items: center; gap: 10px; }
  .badge { font-size: 11px; padding: 3px 9px; border-radius: 999px; background: #1e293b; color: var(--muted); border: 1px solid var(--border); white-space: nowrap; }
  .badge.ok { color: #86efac; border-color: #166534; background: #052e16; }
  .badge.warn { color: #fde047; border-color: #854d0e; background: #422006; }
  .badge.bad { color: #fca5a5; border-color: #7f1d1d; background: #450a0a; }
  .container { max-width: 1320px; margin: 0 auto; padding: 18px 24px 64px; }

  /* 3ステップ・フローナビ */
  .flow-nav { display: grid; grid-template-columns: 1fr auto 1fr auto 1fr; align-items: stretch; gap: 10px; margin-bottom: 18px; }
  .flow-step { background: var(--card); border: 2px solid var(--border); border-radius: 12px; padding: 12px 16px; text-align: left; cursor: pointer; transition: .15s; color: var(--text); display: flex; flex-direction: column; gap: 4px; }
  .flow-step:hover { border-color: #475569; background: #1c2230; }
  .flow-step.active { border-color: var(--accent); background: #17233b; box-shadow: 0 0 0 1px rgba(59,130,246,.35); }
  .step-num { font-size: 11px; font-weight: 700; color: #60a5fa; }
  .step-title { font-size: 16px; font-weight: 700; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .step-sub { font-size: 12px; color: var(--muted); }
  .flow-arrow { display: flex; align-items: center; justify-content: center; font-size: 20px; color: #475569; font-weight: 700; user-select: none; }
  @media (max-width: 860px) { .flow-nav { grid-template-columns: 1fr; } .flow-arrow { display: none; } }

  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; margin-bottom: 16px; }
  .step-bar { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; border-left: 4px solid var(--accent); padding-left: 14px; margin-bottom: 14px; }
  .step-bar h2 { margin: 0; font-size: 18px; }
  .step-bar p { margin: 4px 0 0; font-size: 13px; color: var(--muted); }

  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button { cursor: pointer; border: 1px solid var(--border); background: #232a3b; color: var(--text); padding: 8px 13px; border-radius: 8px; font-size: 13px; font-weight: 600; transition: .15s; }
  button:hover { background: #2e374d; }
  button.sm { padding: 5px 10px; font-size: 12px; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.primary:hover { background: #2563eb; }
  button.success { background: #15803d; border-color: #166534; color: #fff; }
  button.danger { background: #991b1b; border-color: #7f1d1d; color: #fff; }
  input[type=text], input[type=number], textarea { background: #0a0d14; border: 1px solid var(--border); color: var(--text); padding: 8px 10px; border-radius: 8px; font-size: 13px; font-family: inherit; }
  input[type=text] { min-width: 220px; }
  label.field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }

  /* STEP 2: 2カラム・スタジオ */
  .studio-grid { display: grid; grid-template-columns: 280px 340px 1fr; gap: 16px; align-items: start; }
  @media (max-width: 1120px) { .studio-grid { grid-template-columns: 1fr; } }
  .clip-list { display: flex; flex-direction: column; gap: 8px; max-height: 680px; overflow: auto; }
  .clip-item { background: #10141d; border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; cursor: pointer; transition: .12s; }
  .clip-item:hover { border-color: #475569; }
  .clip-item.active { border-color: var(--accent); background: #17233b; }
  .player-box { background: #000; border-radius: 12px; overflow: hidden; border: 1px solid var(--border); display: flex; justify-content: center; }
  .player-box video { width: 100%; max-height: 610px; }

  /* STEP 3: 分析カード */
  .report-cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(460px, 1fr)); gap: 14px; }
  @media (max-width: 600px) { .report-cards { grid-template-columns: 1fr; } }
  .rep-card { background: #11151f; border: 1px solid var(--border); border-radius: 12px; padding: 15px; display: flex; flex-direction: column; gap: 10px; }
  .rep-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; }
  .rep-views { font-size: 22px; font-weight: 800; color: #fff; white-space: nowrap; }
  .rep-box { background: #0a0d14; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-size: 13px; line-height: 1.55; }

  /* STEP 1: ネタグループ */
  .source-group { background: #11151f; border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; margin-bottom: 10px; }
  .source-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }

  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 8px; border-bottom: 1px solid var(--border); vertical-align: middle; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  pre.logbox { background: #080a0f; border: 1px solid var(--border); border-radius: 8px; padding: 12px; font-size: 12px; line-height: 1.5; max-height: 200px; overflow: auto; color: #cbd5e1; margin: 10px 0 0; white-space: pre-wrap; }
  pre.mdbox { background: #0a0d14; border: 1px solid var(--border); border-radius: 10px; padding: 14px; font-size: 12px; line-height: 1.6; white-space: pre-wrap; overflow: auto; max-height: 480px; }
  details summary { cursor: pointer; font-weight: 600; color: var(--muted); padding: 4px 0; }
  a { color: #60a5fa; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .toast { position: fixed; right: 20px; bottom: 20px; background: #1e293b; border: 1px solid var(--accent); color: #fff; padding: 10px 16px; border-radius: 8px; font-size: 13px; display: none; z-index: 99; }
</style>
</head>
<body>
<header>
  <h1>🎬 YouTube Shorts 自動切り抜きスタジオ <span id="authBadge" class="badge">確認中...</span></h1>
  <div class="btn-row">
    <button class="primary" onclick="runJob('run')">🚀 全自動実行 (STEP 1→2)</button>
    <button onclick="togglePanel('feedbackDrawer')">💬 要望メモ <span id="fbBadge" class="badge">0</span></button>
    <button onclick="togglePanel('settingsDrawer')">⚙️ 設定変更</button>
    <button onclick="togglePanel('logDrawer')">🖥️ ログ</button>
    <button onclick="refreshAll()">🔄 再読込</button>
  </div>
</header>

<div class="container">
  <div id="feedbackDrawer" class="panel" style="display:none; border-color:#3b82f6;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
      <strong>💬 修正要望・改善メモ（FEEDBACK.md に保存されます）</strong>
      <button class="sm" onclick="togglePanel('feedbackDrawer', false)">閉じる</button>
    </div>
    <div class="btn-row" style="margin-bottom:10px;">
      <select id="fbTarget" style="background:#0a0d14; border:1px solid var(--border); color:var(--text); padding:8px; border-radius:8px; font-size:13px;">
        <option value="全体・UI">全体・UI</option>
        <option value="字幕・翻訳ルール">字幕・翻訳ルール</option>
        <option value="ネタ収集・企画">ネタ収集・企画</option>
        <option value="分析レポート">分析レポート</option>
      </select>
      <input id="fbInput" type="text" placeholder="『ここをこう直してほしい』『〇〇機能を追加して』など..." style="flex:1; min-width:260px;" />
      <button class="primary" onclick="addFeedback()">📝 メモを保存</button>
    </div>
    <div id="feedbackList"></div>
  </div>
  <div id="logDrawer" class="panel" style="display:none;">
    <div style="display:flex; justify-content:space-between; align-items:center;">
      <strong id="jobStatusLabel">🖥️ 実行ログ</strong>
      <button class="sm" onclick="togglePanel('logDrawer', false)">閉じる</button>
    </div>
    <pre id="jobLog" class="logbox">待機中</pre>
  </div>

  <div id="settingsDrawer" class="panel" style="display:none;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
      <strong>⚙️ パイプライン設定（変更してそのまま保存できます）</strong>
      <button class="sm" onclick="togglePanel('settingsDrawer', false)">閉じる</button>
    </div>
    <div id="settingsBody"></div>
  </div>

  <!-- 見る順番がひと目で分かる 3ステップ・フロー -->
  <div class="flow-nav">
    <div id="nav-step1" class="flow-step" onclick="switchStep('step1')">
      <span class="step-num">STEP 1（最初に見る）</span>
      <div class="step-title"><span>🎧 ネタ集め</span><span id="badgeStep1" class="badge">0件</span></div>
      <div class="step-sub">元動画の収集 → AI企画抽出 → 不要企画の整理</div>
    </div>
    <div class="flow-arrow">➜</div>
    <div id="nav-step2" class="flow-step" onclick="switchStep('step2')">
      <span class="step-num">STEP 2（次に確認・修正・投稿）</span>
      <div class="step-title"><span>🎬 動画</span><span id="badgeStep2" class="badge">0本</span></div>
      <div class="step-sub">プレビュー・文字/字幕の即直し再出力・公開/ボツ</div>
    </div>
    <div class="flow-arrow">➜</div>
    <div id="nav-step3" class="flow-step" onclick="switchStep('step3')">
      <span class="step-num">STEP 3（公開後に振り返る）</span>
      <div class="step-title"><span>📊 公開後の分析レポート</span><span id="badgeStep3" class="badge">0再生</span></div>
      <div class="step-sub">再生数・維持率同期 ＋ 伸びた／伸びない原因カード</div>
    </div>
  </div>

  <div id="stepContent"></div>
</div>

<div id="trashModal" style="display:none; position:fixed; inset:0; background:rgba(0,0,0,.65); z-index:90; align-items:center; justify-content:center;">
  <div class="panel" style="max-width:460px; width:92%; margin:0;">
    <h3 style="margin-top:0">🗑️ ボツ理由を記録（Clip #<span id="trashClipId"></span>）</h3>
    <p id="trashClipTitle" style="font-size:13px; color:var(--muted); margin-top:0;"></p>
    <div class="btn-row" style="margin-bottom:10px;">
      <button class="sm" onclick="pickTrashReason('内容が弱い・オチが薄い')">内容が弱い</button>
      <button class="sm" onclick="pickTrashReason('字幕・翻訳のズレ')">字幕・翻訳ミス</button>
      <button class="sm" onclick="pickTrashReason('冒頭フックが弱い')">フックが弱い</button>
      <button class="sm" onclick="pickTrashReason('映像・音声・画質が悪い')">映像/音声が悪い</button>
      <button class="sm" onclick="pickTrashReason('尺・テンポが悪い')">尺/テンポが悪い</button>
    </div>
    <input id="trashReasonInput" type="text" placeholder="その他の理由やメモを入力（任意）..." style="width:100%; margin-bottom:12px;" />
    <div class="btn-row" style="justify-content:flex-end;">
      <button onclick="closeTrashModal()">キャンセル</button>
      <button class="danger" onclick="confirmTrash()">🗑️ ボツ置き場へ移動</button>
    </div>
  </div>
</div>
<div id="toast" class="toast"></div>

<script>
let STATE = { overview: null, clips: [], sources: [], report: { overall_summary: "", cards: [], report_md: "" }, feedback: [] };
let CURRENT_STEP = localStorage.getItem("yt_ui_step") || "step2";
let SELECTED_DRAFT_ID = null;

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  setTimeout(() => { el.style.display = "none"; }, 2600);
}

function togglePanel(id, force) {
  const el = document.getElementById(id);
  const show = force !== undefined ? force : (el.style.display === "none");
  el.style.display = show ? "block" : "none";
}

async function api(url, opts) {
  const res = await fetch(url, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "APIエラー");
  return data;
}

async function refreshAll() {
  const [ov, clips, sources, rep, fb] = await Promise.all([
    api("/api/overview"),
    api("/api/clips"),
    api("/api/sources"),
    api("/api/report"),
    api("/api/feedback"),
  ]);
  STATE = { overview: ov, clips, sources, report: rep, feedback: fb };
  const drafts = clips.filter(c => c.status === "edited");
  if (!drafts.some(d => d.id === SELECTED_DRAFT_ID)) {
    SELECTED_DRAFT_ID = drafts.length ? drafts[0].id : null;
  }
  renderHeader();
  renderFeedback();
  switchStep(CURRENT_STEP, false);
}

function renderFeedback() {
  const list = STATE.feedback || [];
  const openCnt = list.filter(x => !x.done).length;
  const badge = document.getElementById("fbBadge");
  if (badge) {
    badge.textContent = openCnt;
    badge.className = "badge" + (openCnt ? " warn" : "");
  }
  const el = document.getElementById("feedbackList");
  if (!el) return;
  if (!list.length) {
    el.innerHTML = `<div style="font-size:12px; color:var(--muted);">まだ要望メモはありません。「ここを直して」「こういう動画にしたい」などを自由に書き残せます。</div>`;
    return;
  }
  el.innerHTML = `<table><tbody>${list.slice().reverse().map(f => `<tr>
    <td style="width:90px;"><span class="badge ${f.done ? "ok" : "warn"}">${f.done ? "対応済み" : "未対応"}</span></td>
    <td style="width:120px;"><span class="badge">${esc(f.target)}</span></td>
    <td style="${f.done ? "text-decoration:line-through;color:var(--muted);" : ""}">${esc(f.text)}<br><small style="color:var(--muted);">${esc(f.created_at)}</small></td>
    <td style="width:150px; text-align:right;">
      <button class="sm" onclick="toggleFeedback(${f.id})">${f.done ? "↩️ 未対応" : "✅ 完了"}</button>
      <button class="sm danger" onclick="deleteFeedback(${f.id})">🗑️</button>
    </td>
  </tr>`).join("")}</tbody></table>`;
}

async function addFeedback(customTarget, customInputId) {
  const target = customTarget || document.getElementById("fbTarget").value;
  const inp = document.getElementById(customInputId || "fbInput");
  const text = (inp.value || "").trim();
  if (!text) return toast("要望内容を入力してください");
  await api("/api/action/feedback", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ op: "add", target, text }),
  });
  inp.value = "";
  toast("要望メモを FEEDBACK.md に保存しました");
  await refreshAll();
}

async function toggleFeedback(id) {
  await api("/api/action/feedback", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ op: "toggle", id }),
  });
  await refreshAll();
}

async function deleteFeedback(id) {
  await api("/api/action/feedback", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ op: "delete", id }),
  });
  await refreshAll();
}

function renderHeader() {
  const ov = STATE.overview;
  if (!ov) return;
  const c = ov.counts;
  const ab = document.getElementById("authBadge");
  if (ov.auth.token) {
    ab.textContent = "YouTube API 接続済み";
    ab.className = "badge ok";
  } else {
    ab.textContent = "YouTube API 未認証";
    ab.className = "badge warn";
  }
  document.getElementById("badgeStep1").textContent = `元動画 ${c.sources} / 企画 ${c.planned + c.candidate}`;
  document.getElementById("badgeStep2").textContent = `未投稿 ${c.edited}本`;
  document.getElementById("badgeStep3").textContent = `公開 ${c.uploaded}本 / ${ov.totals.views.toLocaleString()}再生`;

  const s = ov.settings;
  document.getElementById("settingsBody").innerHTML = `
    <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(230px, 1fr)); gap:12px; margin-bottom:12px;">
      <label style="display:flex; gap:8px; align-items:center;"><input id="cfgHook" type="checkbox" ${s.hook_enabled ? "checked" : ""}> 冒頭フック先出し (hook_enabled)</label>
      <label style="display:flex; gap:8px; align-items:center;"><input id="cfgBgm" type="checkbox" ${s.bgm_enabled ? "checked" : ""}> BGM自動ミックス (bgm_enabled)</label>
      <label style="display:flex; gap:8px; align-items:center;"><input id="cfgDisc" type="checkbox" ${s.discovery_enabled ? "checked" : ""}> 自動ネタ収集 (discovery.enabled)</label>
      <label style="display:flex; gap:8px; align-items:center;"><input id="cfgUpload" type="checkbox" ${s.upload_enabled ? "checked" : ""}> 自動予約投稿 (upload.enabled)</label>
      <label class="field">1回の生成本数 (edit_per_run)<input id="cfgPerRun" type="number" min="1" max="20" value="${s.edit_per_run}" style="width:100px;"></label>
    </div>
    <div class="btn-row">
      <button class="primary" onclick="saveSettings()">💾 設定を保存</button>
      <span style="font-size:12px; color:var(--muted);">予約枠: ${esc((s.post_windows || []).join(", "))} / モデル: ${esc(s.gemini_model)}</span>
    </div>`;
}

async function saveSettings() {
  await api("/api/action/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      "editor.hook_enabled": document.getElementById("cfgHook").checked,
      "editor.bgm_enabled": document.getElementById("cfgBgm").checked,
      "discovery.enabled": document.getElementById("cfgDisc").checked,
      "upload.enabled": document.getElementById("cfgUpload").checked,
      "automation.edit_per_run": Number(document.getElementById("cfgPerRun").value) || 3,
    }),
  });
  toast("設定を保存しました (config/settings.yaml)");
  await refreshAll();
}

function switchStep(step, save = true) {
  CURRENT_STEP = step;
  if (save) localStorage.setItem("yt_ui_step", step);
  ["step1", "step2", "step3"].forEach(s => {
    document.getElementById("nav-" + s).classList.toggle("active", s === step);
  });
  renderStep();
}

function esc(s) {
  return String(s || "").replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

async function copyText(text, label) {
  await navigator.clipboard.writeText(text);
  toast(label + " をコピーしました");
}

async function setClipStatus(id, status, reason) {
  await api("/api/action/status", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id, status, reason }),
  });
  toast(`Clip #${id} を更新しました`);
  await refreshAll();
}

let TRASH_TARGET_ID = null;
function openTrashModal(id, title) {
  TRASH_TARGET_ID = id;
  document.getElementById("trashClipId").textContent = id;
  document.getElementById("trashClipTitle").textContent = title;
  document.getElementById("trashReasonInput").value = "";
  document.getElementById("trashModal").style.display = "flex";
}
function closeTrashModal() {
  document.getElementById("trashModal").style.display = "none";
  TRASH_TARGET_ID = null;
}
function pickTrashReason(text) {
  const inp = document.getElementById("trashReasonInput");
  inp.value = inp.value ? (inp.value + " / " + text) : text;
}
async function confirmTrash() {
  if (TRASH_TARGET_ID === null) return;
  const reason = document.getElementById("trashReasonInput").value.trim();
  const id = TRASH_TARGET_ID;
  closeTrashModal();
  await setClipStatus(id, "trashed", reason);
}

async function selectDraft(id) {
  SELECTED_DRAFT_ID = id;
  renderStep();
}

async function loadAssLinesIntoForm(id) {
  const res = await api(`/api/clip_ass/${id}`);
  const ta = document.getElementById("edSubs");
  if (!ta) return;
  if (res.can_rerender) {
    ta.value = (res.sub_lines || []).join("\n");
    ta.disabled = false;
    document.getElementById("rerenderBtn").disabled = false;
  } else {
    ta.value = "（この動画は作業用カット素材が残っていないためテキスト再出力できません）";
    ta.disabled = true;
    document.getElementById("rerenderBtn").disabled = true;
  }
}

async function submitRerender(id) {
  const btn = document.getElementById("rerenderBtn");
  btn.disabled = true;
  btn.textContent = "⏳ 再出力中...";
  try {
    const subText = document.getElementById("edSubs").value;
    const subLines = subText.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
    await api("/api/action/rerender", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        id,
        title: document.getElementById("edTitle").value,
        title_sub: document.getElementById("edSub").value,
        title_main: document.getElementById("edMain").value,
        bottom_comment: document.getElementById("edAnn").value,
        cta_text: document.getElementById("edCta").value,
        sub_lines: subLines,
      }),
    });
    toast(`Clip #${id} を高速再出力しました！`);
    await refreshAll();
  } catch (e) {
    toast("再出力エラー: " + e.message);
    btn.disabled = false;
    btn.textContent = "🔄 文字・字幕だけ高速再出力";
  }
}

async function runJob(job) {
  try {
    const r = await api("/api/action/run_job", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ job }),
    });
    toast(r.message);
    togglePanel("logDrawer", true);
    pollJobs();
  } catch (e) {
    toast(e.message);
  }
}

async function addVideoUrl() {
  const inp = document.getElementById("addUrlInput");
  const url = inp.value.trim();
  if (!url) return toast("URLまたはvideo_idを入力してください");
  try {
    const r = await api("/api/action/add_url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    inp.value = "";
    toast("ネタ倉庫へ追加しました: " + r.video_id);
    await refreshAll();
  } catch (e) {
    toast("エラー: " + e.message);
  }
}

function renderStep() {
  const box = document.getElementById("stepContent");

  if (CURRENT_STEP === "step1") {
    const clipsByVid = {};
    STATE.clips.forEach(c => { (clipsByVid[c.video_id] = clipsByVid[c.video_id] || []).push(c); });
    box.innerHTML = `
      <div class="panel">
        <div class="step-bar">
          <div>
            <h2>STEP 1: 🎧 ネタ集め（収集・字幕解析・企画の整理）</h2>
            <p>元動画ごとに抽出された切り抜き企画を確認し、不要なものはスキップできます。</p>
          </div>
          <div class="btn-row">
            <button class="primary" onclick="runJob('discover')">🎧 自動でネタを集める</button>
            <button onclick="runJob('analyze')">✂️ 字幕解析して企画を作る</button>
          </div>
        </div>
        <div class="btn-row">
          <input id="addUrlInput" type="text" placeholder="個別に使いたい YouTube URL / video_id を入力..." />
          <button onclick="addVideoUrl()">➕ 手動でネタ追加</button>
        </div>
      </div>

      <div class="panel">
        <h3 style="margin-top:0">📂 1_ネタ倉庫（元動画 × 抽出企画グループ: ${STATE.sources.length} 本）</h3>
        ${STATE.sources.map(s => {
          const list = (clipsByVid[s.video_id] || []).slice().sort((a, b) => b.viral_score - a.viral_score);
          return `<div class="source-group">
            <div class="source-head">
              <div>
                <strong><a target="_blank" href="https://www.youtube.com/watch?v=${s.video_id}">${esc(s.title)}</a></strong>
                <div class="meta-line" style="margin-top:3px;">
                  <span class="badge">${esc(s.status)}</span>
                  <span class="badge">${esc(s.playlist_id)}</span>
                  <span class="badge">${s.duration}s</span>
                  <span class="badge">${s.mp4_mb !== null ? `MP4 ✅ ${s.mp4_mb}MB` : "MP4 未DL"}</span>
                </div>
              </div>
              <span class="badge">${list.length} 企画</span>
            </div>
            ${list.length ? `<table style="margin-top:8px;"><tbody>${list.map(c => `<tr>
              <td style="width:52px;">#${c.id}</td>
              <td style="width:88px;"><span class="badge">${esc(c.status)}</span></td>
              <td style="width:68px;"><strong>${c.viral_score}点</strong></td>
              <td style="width:100px;"><small>${Math.round(c.start_sec)}s〜${Math.round(c.end_sec)}s</small></td>
              <td>${esc(c.title)}</td>
              <td style="width:180px; text-align:right;">
                ${c.status === "candidate" || c.status === "skipped" || c.status === "failed" ? `<button class="sm" onclick="setClipStatus(${c.id}, 'planned')">⬆️ 編集予定</button>` : ""}
                ${c.status === "planned" || c.status === "candidate" ? `<button class="sm" onclick="setClipStatus(${c.id}, 'skipped')">⏭️ スキップ</button>` : ""}
              </td>
            </tr>`).join("")}</tbody></table>` : `<div style="font-size:12px;color:var(--muted);margin-top:6px;">※ まだ字幕解析されていません（「✂️ 字幕解析して企画を作る」で抽出されます）</div>`}
          </div>`;
        }).join("")}
      </div>`;
    return;
  }

  if (CURRENT_STEP === "step2") {
    const drafts = STATE.clips.filter(c => c.status === "edited");
    const trashed = STATE.clips.filter(c => c.status === "trashed");
    const cur = drafts.find(d => d.id === SELECTED_DRAFT_ID) || drafts[0] || null;
    box.innerHTML = `
      <div class="panel">
        <div class="step-bar">
          <div>
            <h2>STEP 2: 🎬 動画（プレビュー・文字修正・投稿）</h2>
            <p>左で動画を選び、真ん中で縦型プレビューを確認しながら、右でタイトルや字幕を直して即再出力できます。</p>
          </div>
          <div class="btn-row">
            <button class="primary" onclick="runJob('edit')">🎬 企画から新規作成</button>
            <button onclick="runJob('upload_one')">📤 1本予約投稿テスト</button>
            <button onclick="runJob('status')">📂 フォルダ同期</button>
          </div>
        </div>
      </div>

      ${cur ? `<div class="studio-grid">
        <div class="panel" style="margin:0;">
          <h3 style="margin-top:0; font-size:14px;">📝 2_未投稿ストック (${drafts.length} 本)</h3>
          <div class="clip-list">
            ${drafts.map(c => `<div class="clip-item ${c.id === cur.id ? "active" : ""}" onclick="selectDraft(${c.id})">
              <div class="meta-line"><span class="badge">#${c.id}</span><span class="badge">${c.viral_score}点</span><span class="badge">${Math.round(c.end_sec - c.start_sec)}s</span></div>
              <div style="font-size:13px; font-weight:700; margin-top:4px;">${esc(c.title)}</div>
            </div>`).join("")}
          </div>
        </div>

        <div>
          <div class="player-box">
            ${cur.has_file ? `<video key="${cur.id}" controls preload="metadata" src="/video/${cur.id}?t=${Date.now()}"></video>` : `<div style="padding:40px;color:#94a3b8;">動画ファイル未検出</div>`}
          </div>
          <div class="btn-row" style="margin-top:10px; justify-content:space-between;">
            <button onclick='copyText(${JSON.stringify(cur.copy_title)}, "タイトル")'>📋 タイトルコピー</button>
            <button onclick='copyText(${JSON.stringify(cur.copy_description)}, "概要欄")'>📋 概要欄コピー</button>
          </div>
          <div class="btn-row" style="margin-top:8px; justify-content:space-between;">
            <button class="success" style="flex:1" onclick="setClipStatus(${cur.id}, 'uploaded')">✅ 公開済みにする</button>
            <button class="danger" onclick='openTrashModal(${cur.id}, ${JSON.stringify(cur.title)})'>🗑️ ボツ</button>
          </div>
        </div>

        <div class="panel" style="margin:0;">
          <h3 style="margin-top:0; font-size:14px;">✏️ 文字・字幕を直して高速再出力 (Clip #${cur.id})</h3>
          <div style="display:flex; flex-direction:column; gap:10px;">
            <label class="field">YouTubeタイトル<input id="edTitle" type="text" value="${esc(cur.title)}" /></label>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
              <label class="field">上部見出し 1行目<input id="edSub" type="text" value="${esc(cur.title_sub)}" style="min-width:0;" /></label>
              <label class="field">上部見出し 2行目<input id="edMain" type="text" value="${esc(cur.title_main)}" style="min-width:0;" /></label>
            </div>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
              <label class="field">冒頭注釈 (5秒)<input id="edAnn" type="text" value="${esc(cur.bottom_comment)}" style="min-width:0;" /></label>
              <label class="field">ラストCTA (3.5秒)<input id="edCta" type="text" value="${esc(cur.cta_text)}" style="min-width:0;" /></label>
            </div>
            <label class="field">焼き込み字幕テキスト（1行＝1カット。行数は変えずに文字を直せます）
              <textarea id="edSubs" rows="7" placeholder="読み込み中..."></textarea>
            </label>
            <button id="rerenderBtn" class="primary" onclick="submitRerender(${cur.id})">🔄 文字・字幕だけ高速再出力（約5秒）</button>
            <div class="btn-row" style="margin-top:4px; padding-top:8px; border-top:1px solid var(--border);">
              <input id="clipFbInput" type="text" placeholder="この動画(Clip #${cur.id})の直したい所をメモ..." style="flex:1; min-width:0;" />
              <button class="sm" onclick="addFeedback('Clip #${cur.id}', 'clipFbInput')">💬 要望保存</button>
            </div>
          </div>
        </div>
      </div>` : `<div class="panel">2_未投稿ストックに動画がありません。「🎬 企画から新規作成」を押してください。</div>`}

      <div class="panel" style="margin-top:16px;">
        <details>
          <summary>🗑️ 4_ボツ置き場 (${trashed.length} 本) を表示</summary>
          <table style="margin-top:10px;">
            <thead><tr><th>ID</th><th>タイトル</th><th>ボツ理由</th><th>ファイル</th><th>操作</th></tr></thead>
            <tbody>${trashed.length ? trashed.map(c => `<tr>
              <td>${c.id}</td><td>${esc(c.title)}</td><td>${esc(c.trash_reason || "-")}</td><td>${esc(c.file_name)}</td>
              <td><button class="sm" onclick="setClipStatus(${c.id}, 'edited')">↩️ 未投稿へ戻す</button></td>
            </tr>`).join("") : "<tr><td colspan='5'>ボツ置き場は空です</td></tr>"}</tbody>
          </table>
        </details>
      </div>`;
    if (cur) loadAssLinesIntoForm(cur.id);
    return;
  }

  if (CURRENT_STEP === "step3") {
    const rep = STATE.report || { overall_summary: "", cards: [], report_md: "" };
    const cards = rep.cards || [];
    box.innerHTML = `
      <div class="panel">
        <div class="step-bar">
          <div>
            <h2>STEP 3: 📊 公開後の分析レポート（実績・原因分析）</h2>
            <p>YouTube API から再生数・維持率を取得し、1本ごとに「なぜ伸びたか／なぜ伸びなかったか」をカードで確認できます。</p>
          </div>
          <div class="btn-row">
            <button class="primary" onclick="runJob('stats')">📊 最新データを取得 (stats)</button>
            <button onclick="runJob('report')">📝 AI原因分析を更新 (report)</button>
          </div>
        </div>
        ${rep.overall_summary ? `<div class="rep-box" style="border-left:3px solid var(--accent);"><strong>📌 チャンネル総評:</strong> ${esc(rep.overall_summary)}</div>` : ""}
      </div>

      ${cards.length ? `<div class="report-cards">${cards.map(c => {
        const badgeCls = c.views >= 10000 ? "ok" : (c.views >= 1000 ? "warn" : (c.privacy !== "public" ? "" : "bad"));
        return `<div class="rep-card">
          <div class="rep-top">
            <div>
              <div class="meta-line" style="margin-bottom:4px;">
                <span class="badge ${badgeCls}">${esc(c.verdict)}</span>
                <span class="badge">ID ${c.id}</span>
                <span class="badge">${c.has_hook ? "フックあり" : "フックなし"}</span>
                <span class="badge">${c.dur_sec}s</span>
              </div>
              <div style="font-size:15px; font-weight:700;">${esc(c.yt_title)}</div>
              <small style="color:var(--muted);">${esc(c.jst_str)} ${c.youtube_id ? `・ <a target="_blank" href="https://www.youtube.com/shorts/${c.youtube_id}">YouTubeで見る</a>` : ""}</small>
            </div>
            <div class="rep-views">${c.views.toLocaleString()}<span style="font-size:12px;color:var(--muted);font-weight:400;"> 再生</span></div>
          </div>
          <div class="meta-line">
            <span>👍 高評価: <strong>${c.likes.toLocaleString()}</strong> (${c.like_rate}%)</span>
            <span>💬 コメント: <strong>${c.comments}</strong></span>
            <span>⏱️ 維持率: <strong>${c.avg_view_pct !== null ? c.avg_view_pct + "%" : "集計待ち"}</strong></span>
          </div>
          <div class="rep-box"><strong>🔍 原因分析:</strong> ${esc(c.cause_analysis)}</div>
          <div class="rep-box" style="border-color:#1e3a5f;"><strong>💡 次の改善:</strong> ${esc(c.next_action)}</div>
          <div class="btn-row" style="justify-content:flex-end;">
            <button class="sm" onclick="setClipStatus(${c.id}, 'edited')">↩️ 未投稿へ戻す</button>
          </div>
        </div>`;
      }).join("")}</div>` : `<div class="panel">まだ公開済み動画がありません。「📊 最新データを取得」を押してください。</div>`}

      <div class="panel" style="margin-top:16px;">
        <details>
          <summary>📄 生の Markdown レポート (REPORT.md) を表示</summary>
          <pre class="mdbox" style="margin-top:10px;">${esc(rep.report_md || "レポート未生成")}</pre>
        </details>
      </div>`;
  }
}

async function pollJobs() {
  const j = await api("/api/jobs");
  const logEl = document.getElementById("jobLog");
  const lbl = document.getElementById("jobStatusLabel");
  if (j.logs && j.logs.length) {
    logEl.textContent = j.logs.join("\n");
    logEl.scrollTop = logEl.scrollHeight;
  }
  lbl.textContent = j.running ? `⏳ 実行中: ${j.current_cmd}` : `✅ 完了: ${j.current_cmd || "待機中"}`;
  if (j.running) {
    setTimeout(pollJobs, 1500);
  } else if (j.finished_at) {
    await refreshAll();
  }
}

refreshAll();
setInterval(async () => {
  const j = await api("/api/jobs");
  if (j.running) {
    togglePanel("logDrawer", true);
    document.getElementById("jobStatusLabel").textContent = `⏳ 実行中: ${j.current_cmd}`;
    const logEl = document.getElementById("jobLog");
    logEl.textContent = j.logs.join("\n");
    logEl.scrollTop = logEl.scrollHeight;
  }
}, 2500);
</script>
</body>
</html>
"""


def make_handler(cfg_ref: dict[str, Any]):
    class UIHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            log.debug("UI %s", format % args)

        def _send_json(self, data: Any, status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            cfg = load_settings()
            if path == "/":
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/overview":
                self._send_json(build_overview_payload(cfg))
                return
            if path == "/api/clips":
                self._send_json(build_clips_payload(cfg))
                return
            if path == "/api/sources":
                self._send_json(build_sources_payload(cfg))
                return
            if path == "/api/jobs":
                self._send_json(JOBS.snapshot())
                return
            if path == "/api/report":
                with connect(resolve_path(cfg["paths"]["db"])) as con:
                    self._send_json(reporter.collect_report_cards(cfg, con))
                return
            if path == "/api/feedback":
                self._send_json(read_feedback_items(feedback_file_path(cfg)))
                return
            if path.startswith("/api/clip_ass/"):
                cid_str = path.split("/", 3)[-1]
                if not cid_str.isdigit():
                    self._send_json({"error": "invalid id"}, 400)
                    return
                self._send_json(editor.load_clip_ass_fields(cfg, int(cid_str)))
                return
            if path.startswith("/video/"):
                cid_str = path.split("/", 2)[-1]
                if not cid_str.isdigit():
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                with connect(resolve_path(cfg["paths"]["db"])) as con:
                    row = con.execute("SELECT output_path FROM clips WHERE id=?", (int(cid_str),)).fetchone()
                if not row or not row["output_path"]:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                fpath = resolve_path(row["output_path"])
                if not fpath.exists():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self._serve_video_range(fpath)
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def _serve_video_range(self, fpath: Path) -> None:
            size = fpath.stat().st_size
            ctype = mimetypes.guess_type(str(fpath))[0] or "video/mp4"
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                parts = rng.replace("bytes=", "").split("-", 1)
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if parts[1] else size - 1
                end = min(end, size - 1)
                length = max(0, end - start + 1)
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                with open(fpath, "rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        chunk = f.read(min(65536, rem))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        rem -= len(chunk)
            else:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with open(fpath, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            cfg = load_settings()
            try:
                body = self._read_json()
                if path == "/api/action/status":
                    cid = int(body["id"])
                    st = str(body["status"])
                    if st not in ("edited", "uploaded", "trashed", "planned", "skipped"):
                        self._send_json({"error": "無効なステータスです"}, 400)
                        return
                    with connect(resolve_path(cfg["paths"]["db"])) as con:
                        if st in ("planned", "skipped"):
                            con.execute("UPDATE clips SET status=?, error=NULL WHERE id=?", (st, cid))
                        else:
                            reason = body.get("reason")
                            uploader.update_clip_publish_state(con, str(cid), state=st, reason=reason)
                        con.commit()
                        uploader.export_video_ledger(cfg, con)
                    self._send_json({"ok": True, "id": cid, "status": st})
                    return

                if path == "/api/action/rerender":
                    cid = int(body["id"])
                    with connect(resolve_path(cfg["paths"]["db"])) as con:
                        out = editor.rerender_clip_text(
                            cfg,
                            con,
                            cid,
                            title=body.get("title"),
                            title_sub=body.get("title_sub"),
                            title_main=body.get("title_main"),
                            bottom_comment=body.get("bottom_comment"),
                            cta_text=body.get("cta_text"),
                            sub_lines=body.get("sub_lines"),
                        )
                        con.commit()
                        uploader.export_video_ledger(cfg, con)
                    self._send_json({"ok": True, "id": cid, "output_path": str(out)})
                    return

                if path == "/api/action/settings":
                    update_settings_yaml(body)
                    self._send_json({"ok": True})
                    return

                if path == "/api/action/feedback":
                    fp = feedback_file_path(cfg)
                    items = read_feedback_items(fp)
                    op = str(body.get("op") or "add")
                    if op == "add":
                        from datetime import datetime as _dt

                        text = str(body.get("text") or "").strip()
                        if not text:
                            self._send_json({"error": "メモ内容が空です"}, 400)
                            return
                        target = str(body.get("target") or "全体・UI").strip()
                        items.append({
                            "id": len(items),
                            "done": False,
                            "created_at": _dt.now().strftime("%Y-%m-%d %H:%M"),
                            "target": target,
                            "text": text,
                        })
                    elif op == "toggle":
                        fid = int(body["id"])
                        if 0 <= fid < len(items):
                            items[fid]["done"] = not items[fid]["done"]
                    elif op == "delete":
                        fid = int(body["id"])
                        if 0 <= fid < len(items):
                            items.pop(fid)
                    write_feedback_items(items, fp)
                    self._send_json({"ok": True, "count": len(items)})
                    return

                if path == "/api/action/add_url":
                    url = str(body.get("url") or "").strip()
                    with connect(resolve_path(cfg["paths"]["db"])) as con:
                        vid = watcher.add_video_manual(cfg, con, url)
                        con.commit()
                        uploader.export_video_ledger(cfg, con)
                    self._send_json({"ok": True, "video_id": vid})
                    return

                if path == "/api/action/run_job":
                    job = str(body.get("job") or "")
                    if job not in ALLOWED_JOBS:
                        self._send_json({"error": "不明なジョブです"}, 400)
                        return
                    cmd_args, label = ALLOWED_JOBS[job]
                    ok, msg = JOBS.start(cmd_args, label)
                    self._send_json({"ok": ok, "message": msg}, 200 if ok else 409)
                    return

                self._send_json({"error": "Not Found"}, 404)
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)}, 400)

    return UIHandler


def serve_ui(cfg: dict[str, Any], host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    """ローカルWeb UIサーバーを起動する。"""
    init_db(resolve_path(cfg["paths"]["db"]))
    server = ThreadingHTTPServer((host, port), make_handler(cfg))
    url = f"http://{host}:{port}/"
    log.info("管理UIを起動しました: %s (終了するには Ctrl+C)", url)
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("管理UIを終了します")
    finally:
        server.server_close()
