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
                      views, likes, comments, avg_view_sec, avg_view_pct, error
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
    --bg: #0f1117; --card: #181b24; --border: #262b38; --text: #eef1f7;
    --muted: #98a2b3; --accent: #3b82f6; --green: #22c55e; --yellow: #eab308;
    --red: #ef4444; --purple: #a855f7;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Segoe UI", "Hiragino Kaku Gothic ProN", sans-serif; background: var(--bg); color: var(--text); }
  header { display: flex; justify-content: space-between; align-items: center; padding: 14px 24px; border-bottom: 1px solid var(--border); background: #13161f; position: sticky; top: 0; z-index: 10; }
  header h1 { margin: 0; font-size: 18px; display: flex; align-items: center; gap: 10px; }
  .badge { font-size: 12px; padding: 3px 9px; border-radius: 999px; background: #1f2937; color: var(--muted); border: 1px solid var(--border); }
  .badge.ok { color: #86efac; border-color: #166534; background: #052e16; }
  .badge.warn { color: #fde047; border-color: #854d0e; background: #422006; }
  .container { max-width: 1320px; margin: 0 auto; padding: 20px 24px 60px; }
  .stats-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 18px; }
  .stat-card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
  .stat-label { font-size: 12px; color: var(--muted); }
  .stat-val { font-size: 24px; font-weight: 700; margin-top: 4px; }
  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 18px; }
  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button { cursor: pointer; border: 1px solid var(--border); background: #232836; color: var(--text); padding: 8px 14px; border-radius: 8px; font-size: 13px; font-weight: 600; transition: .15s; }
  button:hover { background: #2f3649; }
  button:disabled { opacity: .45; cursor: not-allowed; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.primary:hover { background: #2563eb; }
  button.success { background: #15803d; border-color: #166534; color: #fff; }
  button.danger { background: #991b1b; border-color: #7f1d1d; color: #fff; }
  input[type=text] { background: #0d1017; border: 1px solid var(--border); color: var(--text); padding: 8px 12px; border-radius: 8px; font-size: 13px; min-width: 280px; }
  .tabs { display: flex; gap: 6px; margin-bottom: 16px; border-bottom: 1px solid var(--border); padding-bottom: 10px; flex-wrap: wrap; }
  .tab { background: transparent; border: 1px solid transparent; color: var(--muted); padding: 8px 14px; border-radius: 8px; }
  .tab.active { background: #232836; border-color: var(--border); color: var(--text); }
  .cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); gap: 16px; }
  .clip-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; }
  .clip-card video { width: 100%; max-height: 420px; background: #000; }
  .clip-body { padding: 14px; display: flex; flex-direction: column; gap: 8px; flex: 1; }
  .clip-title { font-size: 15px; font-weight: 700; line-height: 1.4; }
  .meta-line { font-size: 12px; color: var(--muted); display: flex; gap: 8px; flex-wrap: wrap; }
  .copy-box { background: #0d1017; border: 1px solid var(--border); border-radius: 8px; padding: 8px; font-size: 12px; color: #cbd5e1; max-height: 84px; overflow: auto; white-space: pre-wrap; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  pre.logbox { background: #0a0c10; border: 1px solid var(--border); border-radius: 8px; padding: 12px; font-size: 12px; line-height: 1.5; max-height: 220px; overflow: auto; color: #cbd5e1; margin: 10px 0 0; white-space: pre-wrap; }
  pre.mdbox { background: #0d1017; border: 1px solid var(--border); border-radius: 10px; padding: 16px; font-size: 13px; line-height: 1.65; white-space: pre-wrap; overflow: auto; max-height: 680px; }
  a { color: #60a5fa; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .toast { position: fixed; right: 20px; bottom: 20px; background: #1e293b; border: 1px solid var(--accent); color: #fff; padding: 10px 16px; border-radius: 8px; font-size: 13px; display: none; z-index: 99; }
</style>
</head>
<body>
<header>
  <h1>🎬 YouTube Shorts 自動切り抜きスタジオ <span id="authBadge" class="badge">確認中...</span></h1>
  <div class="btn-row">
    <button onclick="refreshAll()">🔄 再読込</button>
  </div>
</header>

<div class="container">
  <div class="stats-grid" id="statsGrid"></div>

  <div class="panel">
    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:10px;">
      <strong>⚡ パイプライン操作パネル</strong>
      <div class="btn-row">
        <input id="addUrlInput" type="text" placeholder="YouTube URL または video_id を追加..." />
        <button onclick="addVideoUrl()">➕ URL追加</button>
      </div>
    </div>
    <div class="btn-row">
      <button class="primary" onclick="runJob('run')">🚀 全自動実行 (run)</button>
      <button onclick="runJob('discover')">🎧 ネタ収集 (discover)</button>
      <button onclick="runJob('analyze')">✂️ 字幕解析 (analyze)</button>
      <button onclick="runJob('edit')">🎬 動画編集 (edit)</button>
      <button onclick="runJob('stats')">📊 YouTube統計同期 (stats)</button>
      <button onclick="runJob('report')">📝 分析レポート生成 (report)</button>
      <button onclick="runJob('upload_one')">📤 テスト投稿 1本</button>
      <button onclick="runJob('status')">📂 フォルダ同期</button>
    </div>
    <pre id="jobLog" class="logbox">待機中（上のボタンを押すとリアルタイムでログが表示されます）</pre>
  </div>

  <div class="tabs">
    <button class="tab active" onclick="switchTab('drafts', this)">📝 2_未投稿ストック (<span id="cntDraft">0</span>)</button>
    <button class="tab" onclick="switchTab('published', this)">🟢 3_公開済み＆分析 (<span id="cntPub">0</span>)</button>
    <button class="tab" onclick="switchTab('report', this)">📊 原因分析レポート (REPORT.md)</button>
    <button class="tab" onclick="switchTab('sources', this)">🎧 1_ネタ倉庫＆未編集 (<span id="cntSrc">0</span>)</button>
    <button class="tab" onclick="switchTab('trashed', this)">🗑️ 4_ボツ置き場 (<span id="cntTrash">0</span>)</button>
    <button class="tab" onclick="switchTab('settings', this)">⚙️ 設定確認</button>
  </div>

  <div id="tabContent"></div>
</div>
<div id="toast" class="toast"></div>

<script>
let STATE = { overview: null, clips: [], sources: [], report: "" };
let CURRENT_TAB = "drafts";

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  setTimeout(() => { el.style.display = "none"; }, 2600);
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
  renderTab();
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
  document.getElementById("cntDraft").textContent = c.edited;
  document.getElementById("cntPub").textContent = c.uploaded;
  document.getElementById("cntSrc").textContent = c.sources;
  document.getElementById("cntTrash").textContent = c.trashed;

  document.getElementById("statsGrid").innerHTML = `
    <div class="stat-card"><div class="stat-label">1_ネタ倉庫 (未解析: ${c.sources_new})</div><div class="stat-val">${c.sources} 本</div></div>
    <div class="stat-card"><div class="stat-label">未編集 (予定: ${c.planned} / 候補: ${c.candidate})</div><div class="stat-val">${c.planned + c.candidate} 本</div></div>
    <div class="stat-card"><div class="stat-label">2_未投稿ストック</div><div class="stat-val" style="color:#60a5fa">${c.edited} 本</div></div>
    <div class="stat-card"><div class="stat-label">3_公開済み</div><div class="stat-val" style="color:#4ade80">${c.uploaded} 本</div></div>
    <div class="stat-card"><div class="stat-label">累計再生数 (高評価: ${ov.totals.likes.toLocaleString()})</div><div class="stat-val">${ov.totals.views.toLocaleString()}</div></div>
  `;
}

function switchTab(name, btn) {
  CURRENT_TAB = name;
  document.querySelectorAll(".tab").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  renderTab();
}

function esc(s) {
  return String(s || "").replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

async function copyText(text, label) {
  await navigator.clipboard.writeText(text);
  toast(label + " をコピーしました");
}

async function setClipStatus(id, status) {
  await api("/api/action/status", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id, status }),
  });
  toast(`Clip #${id} を ${status} へ更新しました`);
  await refreshAll();
}

async function runJob(job) {
  try {
    const r = await api("/api/action/run_job", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ job }),
    });
    toast(r.message);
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
    toast("追加完了: " + r.video_id);
    await refreshAll();
  } catch (e) {
    toast("エラー: " + e.message);
  }
}

function renderTab() {
  const box = document.getElementById("tabContent");
  if (CURRENT_TAB === "drafts") {
    const list = STATE.clips.filter(c => c.status === "edited");
    if (!list.length) { box.innerHTML = "<div class='panel'>2_未投稿ストックに動画がありません。「🎬 動画編集」または「🚀 全自動実行」で作成できます。</div>"; return; }
    box.innerHTML = `<div class="cards">${list.map(c => `
      <div class="clip-card">
        ${c.has_file ? `<video controls preload="metadata" src="/video/${c.id}"></video>` : `<div style="padding:24px;color:#98a2b3">動画ファイル未検出</div>`}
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
            <button class="danger" onclick="setClipStatus(${c.id}, 'trashed')">🗑️ ボツ</button>
          </div>
        </div>
      </div>
    `).join("")}</div>`;
    return;
  }

  if (CURRENT_TAB === "published") {
    const list = STATE.clips.filter(c => c.status === "uploaded").sort((a, b) => b.views - a.views);
    box.innerHTML = `<div class="panel"><table>
      <thead><tr><th>ID</th><th>タイトル</th><th>再生数</th><th>高評価</th><th>コメント</th><th>維持率</th><th>フック</th><th>公開/予約</th><th>操作</th></tr></thead>
      <tbody>${list.map(c => `<tr>
        <td>${c.id}</td>
        <td><strong>${esc(c.title)}</strong><br><small style="color:#98a2b3">${c.youtube_id ? `<a target="_blank" href="https://www.youtube.com/shorts/${c.youtube_id}">https://youtube.com/shorts/${c.youtube_id}</a>` : esc(c.file_name)}</small></td>
        <td><strong>${c.views.toLocaleString()}</strong></td>
        <td>${c.likes.toLocaleString()}</td>
        <td>${c.comments.toLocaleString()}</td>
        <td>${c.avg_view_pct !== null ? c.avg_view_pct + "%" : "集計待ち"}</td>
        <td>${c.has_hook ? "あり" : "なし"}</td>
        <td><small>${esc(c.publish_at || c.uploaded_at || "-")}</small></td>
        <td><button onclick="setClipStatus(${c.id}, 'edited')">↩️ 未投稿へ戻す</button></td>
      </tr>`).join("")}</tbody></table></div>`;
    return;
  }

  if (CURRENT_TAB === "report") {
    box.innerHTML = `<div class="panel">
      <div class="btn-row" style="justify-content:space-between; margin-bottom:10px;">
        <strong>📊 動画ごとの伸びた／伸びなかった原因分析レポート (REPORT.md)</strong>
        <button onclick="runJob('report')">🔄 AIレポート再生成</button>
      </div>
      <pre class="mdbox">${esc(STATE.report || "まだレポートがありません。「📝 分析レポート生成」を押してください。")}</pre>
    </div>`;
    return;
  }

  if (CURRENT_TAB === "sources") {
    const planned = STATE.clips.filter(c => ["planned", "candidate", "failed"].includes(c.status));
    box.innerHTML = `
      <div class="panel">
        <h3 style="margin-top:0">⏳ 未編集の切り抜き企画・候補 (${planned.length} 本)</h3>
        <table>
          <thead><tr><th>ID</th><th>状態</th><th>スコア</th><th>区間</th><th>タイトル</th><th>操作</th></tr></thead>
          <tbody>${planned.map(c => `<tr>
            <td>${c.id}</td><td><span class="badge">${esc(c.status)}</span></td><td><strong>${c.viral_score}</strong></td>
            <td>${Math.round(c.start_sec)}s〜${Math.round(c.end_sec)}s</td>
            <td>${esc(c.title)}${c.error ? `<br><small style="color:#f87171">${esc(c.error)}</small>` : ""}</td>
            <td>${c.status !== "planned" ? `<button onclick="setClipStatus(${c.id}, 'planned')">⬆️ 編集予定へ昇格</button>` : "-"}</td>
          </tr>`).join("")}</tbody>
        </table>
      </div>
      <div class="panel">
        <h3 style="margin-top:0">🎧 1_ネタ倉庫 収集済み元動画 (${STATE.sources.length} 本)</h3>
        <table>
          <thead><tr><th>video_id</th><th>状態</th><th>入手経路</th><th>タイトル</th><th>尺</th><th>MP4保存</th><th>企画数</th></tr></thead>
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

  if (CURRENT_TAB === "trashed") {
    const list = STATE.clips.filter(c => c.status === "trashed");
    box.innerHTML = `<div class="panel"><table>
      <thead><tr><th>ID</th><th>タイトル</th><th>ファイル</th><th>操作</th></tr></thead>
      <tbody>${list.length ? list.map(c => `<tr>
        <td>${c.id}</td><td>${esc(c.title)}</td><td>${esc(c.file_name)}</td>
        <td><button onclick="setClipStatus(${c.id}, 'edited')">↩️ 未投稿へ戻す</button></td>
      </tr>`).join("") : "<tr><td colspan='4'>ボツ置き場は空です</td></tr>"}</tbody>
    </table></div>`;
    return;
  }

  if (CURRENT_TAB === "settings") {
    const s = STATE.overview.settings;
    box.innerHTML = `<div class="panel">
      <h3 style="margin-top:0">⚙️ 現在の設定 (config/settings.yaml)</h3>
      <table>
        <tbody>
          <tr><th>自動YouTubeアップロード (upload.enabled)</th><td>${s.upload_enabled ? "✅ オン" : "⏸️ オフ（2_未投稿ストック出力まで）"}</td></tr>
          <tr><th>海外ヒップホップ自動ネタ収集 (discovery.enabled)</th><td>${s.discovery_enabled ? "✅ オン" : "オフ"}</td></tr>
          <tr><th>冒頭フック先出し (editor.hook_enabled)</th><td>${s.hook_enabled ? "✅ オン" : "⚠️ オフ"}</td></tr>
          <tr><th>BGM自動ミックス (editor.bgm_enabled)</th><td>${s.bgm_enabled ? "✅ オン" : "オフ"}</td></tr>
          <tr><th>1回の自動生成本数 (automation.edit_per_run)</th><td>${s.edit_per_run} 本</td></tr>
          <tr><th>予約投稿時間帯 (upload.post_windows)</th><td>${esc((s.post_windows || []).join(", "))}</td></tr>
          <tr><th>解析Geminiモデル</th><td>${esc(s.gemini_model)}</td></tr>
        </tbody>
      </table>
    </div>`;
  }
}

async function pollJobs() {
  const j = await api("/api/jobs");
  const logEl = document.getElementById("jobLog");
  if (j.logs && j.logs.length) {
    logEl.textContent = j.logs.join("\n");
    logEl.scrollTop = logEl.scrollHeight;
  }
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
                            uploader.update_clip_publish_state(con, str(cid), state=st)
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
