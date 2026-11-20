"""ローカル Web 管理UI（標準ライブラリ http.server + Range対応MP4プレビュー + ジョブ実行）。"""
from __future__ import annotations

import json
import mimetypes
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
from modules import reporter, uploader, watcher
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
  .badge { font-size: 11px; padding: 3px 9px; border-radius: 999px; background: #1e293b; color: var(--muted); border: 1px solid var(--border); }
  .badge.ok { color: #86efac; border-color: #166534; background: #052e16; }
  .badge.warn { color: #fde047; border-color: #854d0e; background: #422006; }
  .container { max-width: 1280px; margin: 0 auto; padding: 20px 24px 64px; }

  /* 3ステップ・フローナビ */
  .flow-nav { display: grid; grid-template-columns: 1fr auto 1fr auto 1fr; align-items: stretch; gap: 10px; margin-bottom: 18px; }
  .flow-step { background: var(--card); border: 2px solid var(--border); border-radius: 12px; padding: 14px 16px; text-align: left; cursor: pointer; transition: .15s; color: var(--text); display: flex; flex-direction: column; gap: 4px; }
  .flow-step:hover { border-color: #475569; background: #1c2230; }
  .flow-step.active { border-color: var(--accent); background: #17233b; box-shadow: 0 0 0 1px rgba(59,130,246,.35); }
  .step-num { font-size: 11px; font-weight: 700; color: #60a5fa; letter-spacing: .04em; }
  .step-title { font-size: 16px; font-weight: 700; display: flex; justify-content: space-between; align-items: center; }
  .step-sub { font-size: 12px; color: var(--muted); }
  .flow-arrow { display: flex; align-items: center; justify-content: center; font-size: 20px; color: #475569; font-weight: 700; user-select: none; }
  @media (max-width: 820px) { .flow-nav { grid-template-columns: 1fr; } .flow-arrow { display: none; } }

  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; margin-bottom: 16px; }
  .step-bar { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; border-left: 4px solid var(--accent); padding-left: 14px; margin-bottom: 16px; }
  .step-bar h2 { margin: 0; font-size: 18px; }
  .step-bar p { margin: 4px 0 0; font-size: 13px; color: var(--muted); }

  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button { cursor: pointer; border: 1px solid var(--border); background: #232a3b; color: var(--text); padding: 8px 13px; border-radius: 8px; font-size: 13px; font-weight: 600; transition: .15s; }
  button:hover { background: #2e374d; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.primary:hover { background: #2563eb; }
  button.success { background: #15803d; border-color: #166534; color: #fff; }
  button.danger { background: #991b1b; border-color: #7f1d1d; color: #fff; }
  input[type=text] { background: #0a0d14; border: 1px solid var(--border); color: var(--text); padding: 8px 12px; border-radius: 8px; font-size: 13px; min-width: 260px; }

  .cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(330px, 1fr)); gap: 16px; }
  .clip-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; }
  .clip-card video { width: 100%; max-height: 410px; background: #000; }
  .clip-body { padding: 14px; display: flex; flex-direction: column; gap: 8px; flex: 1; }
  .clip-title { font-size: 15px; font-weight: 700; line-height: 1.4; }
  .meta-line { font-size: 12px; color: var(--muted); display: flex; gap: 6px; flex-wrap: wrap; }
  .copy-box { background: #0a0d14; border: 1px solid var(--border); border-radius: 8px; padding: 8px; font-size: 12px; color: #cbd5e1; max-height: 80px; overflow: auto; white-space: pre-wrap; }

  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  pre.logbox { background: #080a0f; border: 1px solid var(--border); border-radius: 8px; padding: 12px; font-size: 12px; line-height: 1.5; max-height: 200px; overflow: auto; color: #cbd5e1; margin: 10px 0 0; white-space: pre-wrap; }
  pre.mdbox { background: #0a0d14; border: 1px solid var(--border); border-radius: 10px; padding: 16px; font-size: 13px; line-height: 1.65; white-space: pre-wrap; overflow: auto; max-height: 640px; }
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
    <button onclick="togglePanel('settingsDrawer')">⚙️ 設定</button>
    <button onclick="togglePanel('logDrawer')">🖥️ ログ</button>
    <button onclick="refreshAll()">🔄 再読込</button>
  </div>
</header>

<div class="container">
  <div id="logDrawer" class="panel" style="display:none;">
    <div style="display:flex; justify-content:space-between; align-items:center;">
      <strong id="jobStatusLabel">🖥️ 実行ログ</strong>
      <button onclick="togglePanel('logDrawer', false)">閉じる</button>
    </div>
    <pre id="jobLog" class="logbox">待機中</pre>
  </div>

  <div id="settingsDrawer" class="panel" style="display:none;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
      <strong>⚙️ 現在のパイプライン設定 (config/settings.yaml)</strong>
      <button onclick="togglePanel('settingsDrawer', false)">閉じる</button>
    </div>
    <div id="settingsBody"></div>
  </div>

  <!-- 見る順番がひと目で分かる 3ステップ・フロー -->
  <div class="flow-nav">
    <div id="nav-step1" class="flow-step active" onclick="switchStep('step1')">
      <span class="step-num">STEP 1（最初に見る）</span>
      <div class="step-title"><span>🎧 ネタ集め</span><span id="badgeStep1" class="badge">0件</span></div>
      <div class="step-sub">元動画の収集 → AI字幕解析 → 編集予定キュー</div>
    </div>
    <div class="flow-arrow">➜</div>
    <div id="nav-step2" class="flow-step" onclick="switchStep('step2')">
      <span class="step-num">STEP 2（次に確認・投稿）</span>
      <div class="step-title"><span>🎬 動画</span><span id="badgeStep2" class="badge">0本</span></div>
      <div class="step-sub">完成動画プレビュー・投稿文コピー・予約投稿</div>
    </div>
    <div class="flow-arrow">➜</div>
    <div id="nav-step3" class="flow-step" onclick="switchStep('step3')">
      <span class="step-num">STEP 3（公開後に振り返る）</span>
      <div class="step-title"><span>📊 公開後の分析レポート</span><span id="badgeStep3" class="badge">0再生</span></div>
      <div class="step-sub">再生数・維持率同期 ＋ 伸びた／伸びない原因分析</div>
    </div>
  </div>

  <div id="stepContent"></div>
</div>
<div id="trashModal" style="display:none; position:fixed; inset:0; background:rgba(0,0,0,.65); z-index:90; align-items:center; justify-content:center;">
  <div class="panel" style="max-width:460px; width:92%; margin:0;">
    <h3 style="margin-top:0">🗑️ ボツ理由を記録（Clip #<span id="trashClipId"></span>）</h3>
    <p id="trashClipTitle" style="font-size:13px; color:var(--muted); margin-top:0;"></p>
    <div class="btn-row" style="margin-bottom:10px;">
      <button onclick="pickTrashReason('内容が弱い・オチが薄い')">内容が弱い</button>
      <button onclick="pickTrashReason('字幕・翻訳のズレ')">字幕・翻訳ミス</button>
      <button onclick="pickTrashReason('冒頭フックが弱い')">フックが弱い</button>
      <button onclick="pickTrashReason('映像・音声・画質が悪い')">映像/音声が悪い</button>
      <button onclick="pickTrashReason('尺・テンポが悪い')">尺/テンポが悪い</button>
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
let STATE = { overview: null, clips: [], sources: [], report: "" };
let CURRENT_STEP = "step1";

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
  const [ov, clips, sources, rep] = await Promise.all([
    api("/api/overview"),
    api("/api/clips"),
    api("/api/sources"),
    api("/api/report"),
  ]);
  STATE = { overview: ov, clips, sources, report: rep.report_md || "" };
  renderHeader();
  renderStep();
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
  document.getElementById("settingsBody").innerHTML = `<table><tbody>
    <tr><th>自動YouTubeアップロード (upload.enabled)</th><td>${s.upload_enabled ? "✅ オン" : "⏸️ オフ（2_未投稿ストック出力まで）"}</td></tr>
    <tr><th>海外ヒップホップ自動ネタ収集 (discovery.enabled)</th><td>${s.discovery_enabled ? "✅ オン" : "オフ"}</td></tr>
    <tr><th>冒頭フック先出し (editor.hook_enabled)</th><td>${s.hook_enabled ? "✅ オン" : "⚠️ オフ"}</td></tr>
    <tr><th>BGM自動ミックス (editor.bgm_enabled)</th><td>${s.bgm_enabled ? "✅ オン" : "オフ"}</td></tr>
    <tr><th>1回の自動生成本数 (automation.edit_per_run)</th><td>${s.edit_per_run} 本</td></tr>
    <tr><th>予約投稿時間帯 (upload.post_windows)</th><td>${esc((s.post_windows || []).join(", "))}</td></tr>
    <tr><th>解析Geminiモデル</th><td>${esc(s.gemini_model)}</td></tr>
  </tbody></table>`;
}

function switchStep(step) {
  CURRENT_STEP = step;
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
    const planned = STATE.clips.filter(c => ["planned", "candidate", "failed"].includes(c.status));
    box.innerHTML = `
      <div class="panel">
        <div class="step-bar">
          <div>
            <h2>STEP 1: 🎧 ネタ集め（収集・字幕解析・編集キュー）</h2>
            <p>海外ヒップホップの人気動画／最新ニュースを集め、AIが切り抜き企画（30〜55秒）を抽出します。</p>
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
        <h3 style="margin-top:0">⏳ 次に動画化する切り抜き企画 (${planned.length} 本)</h3>
        <table>
          <thead><tr><th>ID</th><th>状態</th><th>スコア</th><th>区間</th><th>タイトル</th><th>操作</th></tr></thead>
          <tbody>${planned.length ? planned.map(c => `<tr>
            <td>${c.id}</td><td><span class="badge">${esc(c.status)}</span></td><td><strong>${c.viral_score}</strong></td>
            <td>${Math.round(c.start_sec)}s〜${Math.round(c.end_sec)}s</td>
            <td>${esc(c.title)}${c.error ? `<br><small style="color:#f87171">${esc(c.error)}</small>` : ""}</td>
            <td>${c.status !== "planned" ? `<button onclick="setClipStatus(${c.id}, 'planned')">⬆️ 編集予定にする</button>` : "編集待ち"}</td>
          </tr>`).join("") : "<tr><td colspan='6'>未編集の企画はありません。「🎧 自動でネタを集める」→「✂️ 字幕解析」を押してください。</td></tr>"}</tbody>
        </table>
      </div>

      <div class="panel">
        <h3 style="margin-top:0">📂 1_ネタ倉庫 収集済み元動画 (${STATE.sources.length} 本)</h3>
        <table>
          <thead><tr><th>video_id</th><th>状態</th><th>入手枠</th><th>元動画タイトル</th><th>尺</th><th>MP4保存</th><th>抽出企画</th></tr></thead>
          <tbody>${STATE.sources.map(s => `<tr>
            <td><a target="_blank" href="https://www.youtube.com/watch?v=${s.video_id}">${s.video_id}</a></td>
            <td><span class="badge">${esc(s.status)}</span></td>
            <td><small>${esc(s.playlist_id)}</small></td>
            <td>${esc(s.title)}</td>
            <td>${s.duration}s</td>
            <td>${s.mp4_mb !== null ? `✅ ${s.mp4_mb} MB` : "未DL"}</td>
            <td>${s.clip_count} 本</td>
          </tr>`).join("")}</tbody>
        </table>
      </div>`;
    return;
  }

  if (CURRENT_STEP === "step2") {
    const drafts = STATE.clips.filter(c => c.status === "edited");
    const trashed = STATE.clips.filter(c => c.status === "trashed");
    box.innerHTML = `
      <div class="panel">
        <div class="step-bar">
          <div>
            <h2>STEP 2: 🎬 動画（生成・プレビュー・投稿準備）</h2>
            <p>STEP 1の企画から縦型ショート動画を作成し、プレビュー確認・コピペ投稿または予約投稿を行います。</p>
          </div>
          <div class="btn-row">
            <button class="primary" onclick="runJob('edit')">🎬 企画から動画を作成する</button>
            <button onclick="runJob('upload_one')">📤 1本予約投稿テスト</button>
            <button onclick="runJob('status')">📂 フォルダ同期</button>
          </div>
        </div>
      </div>

      <h3 style="margin:0 0 12px;">📝 2_未投稿ストック (${drafts.length} 本)</h3>
      ${drafts.length ? `<div class="cards">${drafts.map(c => `
        <div class="clip-card">
          ${c.has_file ? `<video controls preload="metadata" src="/video/${c.id}"></video>` : `<div style="padding:24px;color:#94a3b8">動画ファイル未検出</div>`}
          <div class="clip-body">
            <div class="meta-line">
              <span class="badge">ID ${c.id}</span>
              <span class="badge">Score ${c.viral_score}</span>
              <span class="badge">${Math.round(c.end_sec - c.start_sec)}秒</span>
              <span class="badge">${c.has_hook ? "フックあり" : "フックなし"}</span>
            </div>
            <div class="clip-title">${esc(c.title)}</div>
            <div class="meta-line">見出し: ${esc(c.title_sub)} / ${esc(c.title_main)}</div>
            <div class="copy-box">${esc(c.copy_description)}</div>
            <div class="btn-row" style="margin-top:auto; padding-top:6px;">
              <button onclick='copyText(${JSON.stringify(c.copy_title)}, "タイトル")'>📋 タイトル</button>
              <button onclick='copyText(${JSON.stringify(c.copy_description)}, "概要欄")'>📋 概要欄</button>
              <button class="success" onclick="setClipStatus(${c.id}, 'uploaded')">✅ 公開済みにする</button>
              <button class="danger" onclick='openTrashModal(${c.id}, ${JSON.stringify(c.title)})'>🗑️ ボツ</button>
            </div>
          </div>
        </div>
      `).join("")}</div>` : "<div class='panel'>2_未投稿ストックに動画がありません。上の「🎬 企画から動画を作成する」を押してください。</div>"}

      <div class="panel" style="margin-top:18px;">
        <details>
          <summary>🗑️ 4_ボツ置き場 (${trashed.length} 本) を表示</summary>
          <table style="margin-top:10px;">
            <thead><tr><th>ID</th><th>タイトル</th><th>ボツ理由</th><th>ファイル</th><th>操作</th></tr></thead>
            <tbody>${trashed.length ? trashed.map(c => `<tr>
              <td>${c.id}</td><td>${esc(c.title)}</td><td>${esc(c.trash_reason || "-")}</td><td>${esc(c.file_name)}</td>
              <td><button onclick="setClipStatus(${c.id}, 'edited')">↩️ 未投稿へ戻す</button></td>
            </tr>`).join("") : "<tr><td colspan='5'>ボツ置き場は空です</td></tr>"}</tbody>
          </table>
        </details>
      </div>`;
    return;
  }

  if (CURRENT_STEP === "step3") {
    const pub = STATE.clips.filter(c => c.status === "uploaded").sort((a, b) => b.views - a.views);
    box.innerHTML = `
      <div class="panel">
        <div class="step-bar">
          <div>
            <h2>STEP 3: 📊 公開後の分析レポート（実績・原因分析）</h2>
            <p>YouTube API から最新の再生数・高評価・維持率を取得し、動画ごとに伸びた／伸びなかった原因を分析します。</p>
          </div>
          <div class="btn-row">
            <button class="primary" onclick="runJob('stats')">📊 YouTube最新データを取得 (stats)</button>
            <button onclick="runJob('report')">📝 AI原因分析レポートを更新 (report)</button>
          </div>
        </div>
      </div>

      <div class="panel">
        <h3 style="margin-top:0">🟢 3_公開済み＆予約中動画の実績 (${pub.length} 本)</h3>
        <table>
          <thead><tr><th>ID</th><th>タイトル</th><th>再生数</th><th>高評価</th><th>コメント</th><th>維持率</th><th>フック</th><th>公開/予約</th><th>操作</th></tr></thead>
          <tbody>${pub.length ? pub.map(c => `<tr>
            <td>${c.id}</td>
            <td><strong>${esc(c.title)}</strong><br><small style="color:#94a3b8">${c.youtube_id ? `<a target="_blank" href="https://www.youtube.com/shorts/${c.youtube_id}">https://youtube.com/shorts/${c.youtube_id}</a>` : esc(c.file_name)}</small></td>
            <td><strong>${c.views.toLocaleString()}</strong></td>
            <td>${c.likes.toLocaleString()}</td>
            <td>${c.comments.toLocaleString()}</td>
            <td>${c.avg_view_pct !== null ? c.avg_view_pct + "%" : "集計待ち"}</td>
            <td>${c.has_hook ? "あり" : "なし"}</td>
            <td><small>${esc(c.publish_at || c.uploaded_at || "-")}</small></td>
            <td><button onclick="setClipStatus(${c.id}, 'edited')">↩️ 未投稿へ戻す</button></td>
          </tr>`).join("") : "<tr><td colspan='9'>公開済み動画がまだありません</td></tr>"}</tbody>
        </table>
      </div>

      <div class="panel">
        <h3 style="margin-top:0">📋 動画ごとの原因分析レポート (REPORT.md)</h3>
        <pre class="mdbox">${esc(STATE.report || "まだレポートがありません。上の「📝 AI原因分析レポートを更新」を押してください。")}</pre>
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
                rep = resolve_path(cfg.get("paths", {}).get("report", "REPORT.md"))
                self._send_json({"report_md": rep.read_text(encoding="utf-8") if rep.exists() else ""})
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
                    if st not in ("edited", "uploaded", "trashed", "planned"):
                        self._send_json({"error": "無効なステータスです"}, 400)
                        return
                    with connect(resolve_path(cfg["paths"]["db"])) as con:
                        if st == "planned":
                            con.execute("UPDATE clips SET status='planned', error=NULL WHERE id=?", (cid,))
                        else:
                            reason = body.get("reason")
                            uploader.update_clip_publish_state(con, str(cid), state=st, reason=reason)
                        con.commit()
                        uploader.export_video_ledger(cfg, con)
                    self._send_json({"ok": True, "id": cid, "status": st})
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
