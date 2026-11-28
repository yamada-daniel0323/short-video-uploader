"""ローカル Web 管理UI（3ステップ・フローUI + Range対応MP4プレビュー + 高速再出力 + 設定保存 + カード型分析レポート）。"""
from __future__ import annotations

import json
import mimetypes
import re
import sqlite3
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
    "explain": (["explain", "--limit", "1"], "解説型ショート自動生成 (explain)"),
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
            "ready": counts.get("ready", 0),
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
                      bgm_query, description, emphasis, output_path, script_path,
                      youtube_id, publish_at, uploaded_at,
                      views, likes, comments, avg_view_sec, avg_view_pct, error, trash_reason
               FROM clips ORDER BY id DESC"""
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        out_p = resolve_path(r["output_path"]) if r["output_path"] else None
        has_file = bool(out_p and out_p.exists())
        thumb_side = out_p.with_name(f"{out_p.stem}_サムネ.jpg") if out_p else None
        job_dir_name = "time_attack_jobs" if r["clip_type"] == "time_attack" else "explainer_jobs"
        job_thumb = resolve_path(f"work/{job_dir_name}/{r['video_id']}/thumbnail.jpg")
        has_thumb = bool((thumb_side and thumb_side.exists()) or job_thumb.exists())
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
                "hook_start": float(r["hook_start"]),
                "hook_end": float(r["hook_end"]),
                "has_hook": abs(float(r["hook_end"]) - float(r["hook_start"])) >= 0.5,
                "title": r["title"],
                "copy_title": f"{r['title']} #Shorts",
                "copy_description": desc_full,
                "copy_tags": ", ".join(str(t) for t in cfg.get("upload", {}).get("tags", [])),
                "post_window": ", ".join(str(w) for w in cfg.get("upload", {}).get("post_windows", ["20:00"])),
                "title_sub": r["title_sub"] or "",
                "title_main": r["title_main"] or r["headline"] or "",
                "bottom_comment": r["bottom_comment"] or "",
                "cta_text": r["cta_text"] or "",
                "bgm_query": r["bgm_query"] or "",
                "file_name": out_p.name if out_p else "",
                "has_file": has_file,
                "has_thumbnail": has_thumb,
                "has_script": bool(r["script_path"] and resolve_path(r["script_path"]).exists()),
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
    --bg: #181a20; --card: #21242c; --surface: #1b1e25; --border: #303540;
    --text: #dde1ea; --muted: #98a0b0;
    --accent: #5c85b8; --green: #5ca378; --yellow: #bfa054; --red: #bd6868;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Segoe UI", "Hiragino Kaku Gothic ProN", sans-serif; background: var(--bg); color: var(--text); }
  header { display: flex; justify-content: space-between; align-items: center; padding: 12px 24px; border-bottom: 1px solid var(--border); background: #1d2027; position: sticky; top: 0; z-index: 20; gap: 12px; flex-wrap: wrap; }
  header h1 { margin: 0; font-size: 17px; display: flex; align-items: center; gap: 10px; color: #e5e9f0; }
  .badge { font-size: 11px; padding: 3px 9px; border-radius: 999px; background: #272b34; color: var(--muted); border: 1px solid var(--border); white-space: nowrap; }
  .badge.ok { color: #a7d1b6; border-color: #365944; background: #1e2d24; }
  .badge.warn { color: #d8c28a; border-color: #5e4f2d; background: #2b2518; }
  .badge.bad { color: #d69c9c; border-color: #5f3434; background: #2d1e1e; }
  .container { max-width: 1320px; margin: 0 auto; padding: 18px 24px 64px; }

  /* 3ステップ・フローナビ */
  .flow-nav { display: grid; grid-template-columns: 1fr auto 1fr auto 1fr; align-items: stretch; gap: 10px; margin-bottom: 18px; }
  .flow-step { background: var(--card); border: 2px solid var(--border); border-radius: 12px; padding: 12px 16px; text-align: left; cursor: pointer; transition: .15s; color: var(--text); display: flex; flex-direction: column; gap: 4px; }
  .flow-step:hover { border-color: #464e5e; background: #262a34; }
  .flow-step.active { border-color: var(--accent); background: #232b38; }
  .step-num { font-size: 11px; font-weight: 700; color: #8ab0de; }
  .step-title { font-size: 16px; font-weight: 700; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .step-sub { font-size: 12px; color: var(--muted); }
  .flow-arrow { display: flex; align-items: center; justify-content: center; font-size: 20px; color: #525968; font-weight: 700; user-select: none; }
  @media (max-width: 860px) { .flow-nav { grid-template-columns: 1fr; } .flow-arrow { display: none; } }

  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; margin-bottom: 16px; }
  .step-bar { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; border-left: 4px solid var(--accent); padding-left: 14px; margin-bottom: 14px; }
  .step-bar h2 { margin: 0; font-size: 18px; }
  .step-bar p { margin: 4px 0 0; font-size: 13px; color: var(--muted); }

  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button { cursor: pointer; border: 1px solid var(--border); background: #2a2f3a; color: var(--text); padding: 8px 13px; border-radius: 8px; font-size: 13px; font-weight: 600; transition: .15s; }
  button:hover { background: #343a47; }
  button.sm { padding: 5px 10px; font-size: 12px; }
  button.primary { background: #4a6f9c; border-color: #5c85b8; color: #f3f6fa; }
  button.primary:hover { background: #587fad; }
  button.success { background: #3c6e50; border-color: #4d8764; color: #f1f7f3; }
  button.success:hover { background: #477f5d; }
  button.danger { background: #753b3b; border-color: #8f4a4a; color: #faf2f2; }
  button.danger:hover { background: #874545; }
  input[type=text], input[type=number], textarea { background: var(--surface); border: 1px solid var(--border); color: var(--text); padding: 8px 10px; border-radius: 8px; font-size: 13px; font-family: inherit; }
  input[type=text] { min-width: 220px; }
  label.field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }

  /* STEP 2: 2カラム・スタジオ */
  .studio-grid { display: grid; grid-template-columns: 280px 340px 1fr; gap: 16px; align-items: start; }
  @media (max-width: 1120px) { .studio-grid { grid-template-columns: 1fr; } }
  .clip-list { display: flex; flex-direction: column; gap: 8px; max-height: 680px; overflow: auto; }
  .clip-item { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; cursor: pointer; transition: .12s; }
  .clip-item:hover { border-color: #4a5263; }
  .clip-item.active { border-color: var(--accent); background: #232b38; }
  .player-box { background: #101216; border-radius: 12px; overflow: hidden; border: 1px solid var(--border); display: flex; justify-content: center; }
  .player-box video { width: 100%; max-height: 610px; }
  .wave-box { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 8px; margin-top: 8px; }
  .wave-canvas { width: 100%; height: 64px; display: block; cursor: crosshair; border-radius: 6px; background: #14171d; }
  .wave-tools { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; margin-top: 6px; font-size: 11px; }

  .meta-line { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; font-size: 12px; color: var(--muted); }
  .badge.info { color: #a8c2e2; border-color: #3a5273; background: #202a38; }
  .badge.muted { color: #98a0b0; border-color: #363c48; background: #22252d; }

  /* STEP 1: ネタ・企画 */
  .filter-bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; margin-bottom: 12px; }
  .pill-group { display: flex; flex-wrap: wrap; gap: 6px; }
  .pill { background: var(--surface); border: 1px solid var(--border); color: var(--muted); padding: 5px 12px; border-radius: 999px; font-size: 12px; font-weight: 600; cursor: pointer; }
  .pill.active { background: #252e3d; border-color: var(--accent); color: #e5e9f0; }
  .source-group { background: #1c1f27; border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; margin-bottom: 10px; }
  .source-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
  .clip-row { cursor: pointer; transition: background .12s; }
  .clip-row:hover td { background: rgba(92,133,184,.1); }
  .clip-row-skipped td { opacity: 0.55; }

  /* 台本モーダル */
  .modal-tabs { display: flex; gap: 6px; border-bottom: 1px solid var(--border); margin-bottom: 14px; padding-bottom: 8px; }
  .modal-tab { background: transparent; border: 1px solid transparent; color: var(--muted); padding: 6px 14px; border-radius: 8px; font-size: 13px; font-weight: 600; cursor: pointer; }
  .modal-tab.active { background: #252e3d; border-color: var(--accent); color: #e5e9f0; }
  .story-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 12px; }
  @media (max-width: 700px) { .story-grid { grid-template-columns: 1fr; } }
  .story-card { background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-size: 13px; line-height: 1.6; }
  .story-card .lbl { font-size: 11px; font-weight: 700; color: #8ab0de; margin-bottom: 4px; display: block; }
  .tl-item { display: grid; grid-template-columns: 92px 1fr; gap: 10px; padding: 10px 12px; border-bottom: 1px solid var(--border); }
  .tl-item:last-child { border-bottom: none; }
  .tl-time { font-size: 12px; color: var(--muted); font-family: Consolas, monospace; padding-top: 2px; }
  .tl-ja { font-size: 14px; font-weight: 600; color: #e5e9f0; line-height: 1.55; }
  .tl-en { font-size: 12px; color: var(--muted); margin-top: 3px; line-height: 1.45; }

  /* STEP 3: 分析カード・KPI */
  .kpi-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-top: 12px; }
  @media (max-width: 760px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } }
  .kpi-box { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; }
  .kpi-label { font-size: 11px; color: var(--muted); margin-bottom: 4px; }
  .kpi-val { font-size: 20px; font-weight: 800; color: #e5e9f0; }
  .report-cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(460px, 1fr)); gap: 14px; }
  @media (max-width: 600px) { .report-cards { grid-template-columns: 1fr; } }
  .rep-card { background: #1c1f27; border: 1px solid var(--border); border-left: 4px solid var(--border); border-radius: 12px; padding: 16px; display: flex; flex-direction: column; gap: 12px; }
  .rep-card.is-ok { border-left-color: var(--green); }
  .rep-card.is-warn { border-left-color: var(--yellow); }
  .rep-card.is-bad { border-left-color: var(--red); }
  .rep-card.is-priv { border-left-color: #525968; }
  .rep-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; }
  .rep-views { font-size: 22px; font-weight: 800; color: #e5e9f0; white-space: nowrap; }
  .rep-metrics { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; }
  .rep-m-item { display: flex; flex-direction: column; gap: 2px; }
  .rep-m-lbl { font-size: 11px; color: var(--muted); }
  .rep-m-val { font-size: 14px; font-weight: 700; color: #dde1ea; }
  .rep-box { background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-size: 13px; line-height: 1.65; color: #cfd5e0; }
  .rep-box.next { border-color: #36475e; background: #1d232d; }

  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 8px; border-bottom: 1px solid var(--border); vertical-align: middle; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  pre.logbox { background: #14161b; border: 1px solid var(--border); border-radius: 8px; padding: 12px; font-size: 12px; line-height: 1.5; max-height: 200px; overflow: auto; color: #c4cbd8; margin: 10px 0 0; white-space: pre-wrap; }
  pre.mdbox { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px; font-size: 12px; line-height: 1.6; white-space: pre-wrap; overflow: auto; max-height: 480px; }
  details summary { cursor: pointer; font-weight: 600; color: var(--muted); padding: 4px 0; }
  a { color: #8ab0de; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .toast { position: fixed; right: 20px; bottom: 20px; background: #262b35; border: 1px solid var(--accent); color: #e5e9f0; padding: 10px 16px; border-radius: 8px; font-size: 13px; display: none; z-index: 99; }
</style>
</head>
<body>
<header>
  <h1>YouTube Shorts 自動切り抜きスタジオ</h1>
  <div class="btn-row">
    <button class="primary" onclick="runJob('run')">全自動実行 (STEP 1→2)</button>
    <button onclick="togglePanel('feedbackDrawer')">要望メモ <span id="fbBadge" class="badge">0</span></button>
    <button onclick="togglePanel('settingsDrawer')">設定変更</button>
    <button onclick="togglePanel('logDrawer')">ログ</button>
    <button onclick="refreshAll()">再読込</button>
  </div>
</header>

<div class="container">
  <div id="feedbackDrawer" class="panel" style="display:none; border-color:#3b82f6;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
      <strong>修正要望・改善メモ（FEEDBACK.md に保存されます）</strong>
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
      <button class="primary" onclick="addFeedback()">メモを保存</button>
    </div>
    <div id="feedbackList"></div>
  </div>
  <div id="logDrawer" class="panel" style="display:none;">
    <div style="display:flex; justify-content:space-between; align-items:center;">
      <strong id="jobStatusLabel">実行ログ</strong>
      <button class="sm" onclick="togglePanel('logDrawer', false)">閉じる</button>
    </div>
    <pre id="jobLog" class="logbox">待機中</pre>
  </div>

  <div id="settingsDrawer" class="panel" style="display:none;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
      <strong>パイプライン設定（変更してそのまま保存できます）</strong>
      <button class="sm" onclick="togglePanel('settingsDrawer', false)">閉じる</button>
    </div>
    <div id="settingsBody"></div>
  </div>

  <!-- 見る順番がひと目で分かる 3ステップ・フロー -->
  <div class="flow-nav">
    <div id="nav-step1" class="flow-step" onclick="switchStep('step1')">
      <span class="step-num">STEP 1（最初に見る）</span>
      <div class="step-title"><span>ネタ集め</span><span id="badgeStep1" class="badge">0件</span></div>
      <div class="step-sub">元動画の収集 → AI企画抽出 → 不要企画の整理</div>
    </div>
    <div class="flow-arrow">➜</div>
    <div id="nav-step2" class="flow-step" onclick="switchStep('step2')">
      <span class="step-num">STEP 2（次に確認・修正・投稿）</span>
      <div class="step-title"><span>動画</span><span id="badgeStep2" class="badge">0本</span></div>
      <div class="step-sub">プレビュー・文字/字幕の即直し再出力・公開/ボツ</div>
    </div>
    <div class="flow-arrow">➜</div>
    <div id="nav-step3" class="flow-step" onclick="switchStep('step3')">
      <span class="step-num">STEP 3（公開後に振り返る）</span>
      <div class="step-title"><span>公開後の分析レポート</span><span id="badgeStep3" class="badge">0再生</span></div>
      <div class="step-sub">再生数・維持率同期 ＋ 伸びた／伸びない原因カード</div>
    </div>
  </div>

  <div id="stepContent"></div>
</div>

<div id="trashModal" style="display:none; position:fixed; inset:0; background:rgba(0,0,0,.65); z-index:90; align-items:center; justify-content:center;">
  <div class="panel" style="max-width:460px; width:92%; margin:0;">
    <h3 style="margin-top:0">ボツ理由を記録（Clip #<span id="trashClipId"></span>）</h3>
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
      <button class="danger" onclick="confirmTrash()">ボツ置き場へ移動</button>
    </div>
  </div>
</div>
<div id="scriptModal" style="display:none; position:fixed; inset:0; background:rgba(0,0,0,.75); z-index:95; align-items:center; justify-content:center;">
  <div class="panel" style="max-width:920px; width:94%; max-height:90vh; overflow:auto; margin:0;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
      <h3 style="margin:0; font-size:17px;">制作台本（Clip #<span id="scriptClipId"></span>）</h3>
      <button class="sm" onclick="closeScriptModal()">閉じる</button>
    </div>

    <div class="modal-tabs">
      <button id="tabBtnRead" class="modal-tab active" onclick="switchScriptTab('read')">台本を読む</button>
      <button id="tabBtnEdit" class="modal-tab" onclick="switchScriptTab('edit')">見出し・秒数を編集して動画生成</button>
    </div>

    <div id="scriptTabRead">
      <div id="scriptSummaryBox" style="margin-bottom:14px;"></div>
      <div style="font-size:12px; font-weight:700; color:var(--muted); margin-bottom:6px;">セリフ・注釈タイムライン</div>
      <div id="scriptTimelineBox" style="border:1px solid var(--border); border-radius:10px; max-height:420px; overflow:auto; background:#0a0d14;"></div>
    </div>

    <div id="scriptTabEdit" style="display:none;">
      <div style="display:grid; grid-template-columns:1fr 110px 110px; gap:8px; margin-bottom:10px;">
        <label class="field">YouTubeタイトル<input id="scTitle" type="text" /></label>
        <label class="field">開始秒<input id="scStart" type="number" step="0.1" /></label>
        <label class="field">終了秒<input id="scEnd" type="number" step="0.1" /></label>
      </div>
      <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:12px;">
        <label class="field">上部見出し 1行目<input id="scSub" type="text" style="min-width:0;" /></label>
        <label class="field">上部見出し 2行目<input id="scMain" type="text" style="min-width:0;" /></label>
        <label class="field">冒頭注釈 (22字以内)<input id="scAnn" type="text" style="min-width:0;" /></label>
        <label class="field">ラストCTA (15字以内)<input id="scCta" type="text" style="min-width:0;" /></label>
      </div>

      <details style="margin-bottom:12px;">
        <summary style="cursor:pointer; font-size:12px; color:var(--muted);">詳細YAMLを直接見る・編集する</summary>
        <textarea id="scriptYamlInput" rows="12" style="margin-top:8px; width:100%; font-family:Consolas,monospace; font-size:12px; line-height:1.45;"></textarea>
      </details>

      <div class="btn-row" style="justify-content:flex-end; margin-top:10px;">
        <button id="saveScriptBtn" onclick="saveScriptModal()">台本を保存</button>
        <button id="buildFromScriptBtn" class="primary" onclick="buildClipFromScript()">保存してこの1本を動画生成</button>
      </div>
    </div>

    <div class="btn-row" style="justify-content:flex-end; margin-top:14px; padding-top:10px; border-top:1px solid var(--border);">
      <button onclick="closeScriptModal()">閉じる</button>
    </div>
  </div>
</div>
<div id="toast" class="toast"></div>

<script>
let STATE = { overview: null, clips: [], sources: [], report: { overall_summary: "", cards: [], report_md: "" }, feedback: [] };
let CURRENT_STEP = localStorage.getItem("yt_ui_step") || "step2";
let SELECTED_DRAFT_ID = null;
let SCRIPT_TARGET_ID = null;
let STEP1_FILTER = "active";
let STEP2_TAB = "edited";
let STEP3_FILTER = "all";
let STEP3_SORT = "views";

let SCRIPT_LOADED_DATA = null;

function switchScriptTab(tab) {
  const isRead = tab === "read";
  document.getElementById("scriptTabRead").style.display = isRead ? "block" : "none";
  document.getElementById("scriptTabEdit").style.display = isRead ? "none" : "block";
  document.getElementById("tabBtnRead").classList.toggle("active", isRead);
  document.getElementById("tabBtnEdit").classList.toggle("active", !isRead);
}

function clipStatusBadge(st) {
  const map = {
    planned:  { label: "採用（作成待ち）", cls: "ok" },
    candidate:{ label: "候補", cls: "warn" },
    skipped:  { label: "ボツ", cls: "muted" },
    edited:   { label: "確認待ち", cls: "info" },
    ready:    { label: "公開OK", cls: "ok" },
    uploaded: { label: "公開済み", cls: "ok" },
    trashed:  { label: "ボツ", cls: "bad" },
    failed:   { label: "失敗", cls: "bad" },
  };
  const info = map[st] || { label: st || "-", cls: "" };
  return `<span class="badge ${info.cls}">${esc(info.label)}</span>`;
}

function clipTypeBadge(ct) {
  const map = {
    explainer:   { label: "解説", cls: "ok" },
    time_attack: { label: "TA型", cls: "ok" },
    ranking:     { label: "TOP5", cls: "warn" },
    single:      { label: "単発", cls: "muted" },
  };
  const info = map[ct || "single"] || { label: ct || "単発", cls: "muted" };
  return `<span class="badge ${info.cls}">${esc(info.label)}</span>`;
}

async function openScriptModal(id) {
  SCRIPT_TARGET_ID = id;
  SCRIPT_LOADED_DATA = null;
  switchScriptTab("read");
  document.getElementById("scriptClipId").textContent = id;
  document.getElementById("scriptSummaryBox").innerHTML = "読み込み中...";
  document.getElementById("scriptTimelineBox").innerHTML = "";
  document.getElementById("scriptYamlInput").value = "";
  document.getElementById("scriptModal").style.display = "flex";
  try {
    const res = await api(`/api/clip_script/${id}`);
    const s = res.script || {};
    SCRIPT_LOADED_DATA = s;
    const sc = s.story_check || {};
    const ts = s.title_selection || {};
    const scene0 = (s.scenes || [])[0] || {};
    const dur = (scene0.end_sec && scene0.start_sec !== undefined) ? (scene0.end_sec - scene0.start_sec).toFixed(1) : "-";
    const cands = (ts.candidates || []).map(x => `<span class="badge" style="margin:2px 4px 2px 0;">${esc(x)}</span>`).join("");
    const fullDesc = res.full_description || s.full_description || s.description || "";
    const th = s.thumbnail || {};
    const thCopies = [th.catch_top, th.catch_mid, th.catch_main].filter(Boolean);
    const hasThumb = !!res.has_thumbnail;

    document.getElementById("scriptSummaryBox").innerHTML = `
      <div style="margin-bottom:10px;">
        <div class="meta-line" style="margin-bottom:6px;">
          <span class="badge info">${esc(s.viral_score || "-")}点</span>
          <span class="badge">尺 ${dur}秒</span>
          <span class="badge">${esc(s.format || "single")}</span>
        </div>
        <div style="font-size:17px; font-weight:800; color:#fff; line-height:1.4;">${esc(s.title || "（タイトル未設定）")}</div>
      </div>
      <div class="story-grid">
        <div class="story-card"><span class="lbl">フリ（導入）</span>${esc(sc.setup || "-")}</div>
        <div class="story-card"><span class="lbl">オチ（結論）</span>${esc(sc.punchline || "-")}</div>
      </div>
      <div class="story-grid" style="margin-bottom:10px;">
        <div class="story-card">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
            <span class="lbl" style="margin:0;">概要欄（コピペ用）</span>
            ${fullDesc ? `<button class="sm" style="padding:2px 8px; font-size:11px;" onclick='copyText(${JSON.stringify(fullDesc)}, "概要欄")'>コピー</button>` : ""}
          </div>
          <pre style="margin:0; white-space:pre-wrap; font-family:inherit; font-size:12px; color:#cfd5e0; line-height:1.5; max-height:170px; overflow:auto;">${esc(fullDesc || "未生成")}</pre>
        </div>
        <div class="story-card">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
            <span class="lbl" style="margin:0;">サムネイル</span>
            ${hasThumb ? `<a href="/thumbnail/${id}" download="${esc(th.file_name || `${id}_thumb.jpg`)}" style="font-size:11px; padding:2px 8px; border:1px solid var(--border); border-radius:6px; background:#2a2f3a;">画像を保存</a>` : ""}
          </div>
          ${hasThumb ? `<div style="display:flex; gap:10px; align-items:flex-start;">
            <img src="/thumbnail/${id}?t=${Date.now()}" alt="thumbnail" style="width:92px; aspect-ratio:9/16; object-fit:cover; border-radius:8px; border:1px solid var(--border); background:#000;" />
            <div style="font-size:12px; line-height:1.55;">
              ${thCopies.length ? `<div><strong>3段コピー:</strong><br>${thCopies.map(t => `<span class="badge" style="margin:2px 2px 2px 0;">${esc(t)}</span>`).join("")}</div>` : ""}
              ${th.concept ? `<div style="color:var(--muted); margin-top:4px; font-size:11px;">${esc(th.concept)}</div>` : ""}
            </div>
          </div>` : `<div style="font-size:12px; color:var(--muted);">${thCopies.length ? `コピー案: ${esc(thCopies.join(" / "))}` : "サムネイル未生成"}</div>`}
        </div>
      </div>
      <div class="story-card" style="margin-bottom:10px;">
        <span class="lbl">背景メモ</span>${esc(s.background_research || "なし")}
      </div>
      <div class="story-card">
        <span class="lbl">心理トリガー</span>${esc(ts.trigger || "-")} ${ts.score_reason ? `<div style="color:var(--muted); font-size:12px; margin-top:4px;">${esc(ts.score_reason)}</div>` : ""}
        ${cands ? `<div style="margin-top:6px;"><span style="font-size:11px; color:var(--muted);">タイトル候補:</span> ${cands}</div>` : ""}
      </div>`;

    document.getElementById("scTitle").value = s.title || "";
    document.getElementById("scStart").value = scene0.start_sec ?? "";
    document.getElementById("scEnd").value = scene0.end_sec ?? "";
    document.getElementById("scSub").value = s.title_sub || "";
    document.getElementById("scMain").value = s.title_main || "";
    document.getElementById("scAnn").value = s.bottom_comment || "";
    document.getElementById("scCta").value = s.cta_text || "";

    const rLines = s.rendered_lines || [];
    const rAnns = s.rendered_annotations || [];
    const dlg = s.dialogue || [];
    let tlHtml = "";
    if (rLines.length) {
      const annHtml = rAnns.length
        ? `<div style="padding:8px 12px; border-bottom:1px solid var(--border); background:rgba(250,204,21,.08); font-size:12px;">
            <strong>画面注釈:</strong> ${rAnns.map(a => `<span class="badge">${a.start_sec}s〜${a.end_sec}s ${esc(a.text)}</span>`).join(" ")}
           </div>`
        : "";
      tlHtml = annHtml + rLines.map(l => `<div class="tl-item">
        <div class="tl-time">${l.start_sec}s〜${l.end_sec}s</div>
        <div class="tl-ja">${esc(l.ja)}</div>
      </div>`).join("");
    } else if (dlg.length) {
      tlHtml = dlg.map(d => `<div class="tl-item">
        <div class="tl-time">${esc(d.time || "")}</div>
        <div>
          ${d.ja ? `<div class="tl-ja">${esc(d.ja)}</div>` : ""}
          ${d.en ? `<div class="tl-en">${esc(d.en)}</div>` : ""}
          ${d.annotation ? `<div style="margin-top:4px;"><span class="badge warn">注釈: ${esc(d.annotation)}</span></div>` : ""}
        </div>
      </div>`).join("");
    } else {
      tlHtml = `<div style="padding:16px; color:var(--muted); font-size:13px;">セリフデータがありません</div>`;
    }
    document.getElementById("scriptTimelineBox").innerHTML = tlHtml;
    document.getElementById("scriptYamlInput").value = res.script_yaml || "";
  } catch (e) {
    document.getElementById("scriptSummaryBox").textContent = "読み込み失敗: " + e.message;
  }
}
function closeScriptModal() {
  document.getElementById("scriptModal").style.display = "none";
  SCRIPT_TARGET_ID = null;
}
async function saveScriptModal() {
  if (SCRIPT_TARGET_ID === null) return false;
  const btn = document.getElementById("saveScriptBtn");
  btn.disabled = true;
  try {
    await api("/api/action/save_script", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        id: SCRIPT_TARGET_ID,
        script_yaml: document.getElementById("scriptYamlInput").value,
        fields: {
          title: document.getElementById("scTitle").value,
          start_sec: parseFloat(document.getElementById("scStart").value),
          end_sec: parseFloat(document.getElementById("scEnd").value),
          title_sub: document.getElementById("scSub").value,
          title_main: document.getElementById("scMain").value,
          bottom_comment: document.getElementById("scAnn").value,
          cta_text: document.getElementById("scCta").value,
        },
      }),
    });
    toast(`Clip #${SCRIPT_TARGET_ID} の台本を保存しました`);
    await refreshAll();
    return true;
  } catch (e) {
    toast("台本保存エラー: " + e.message);
    return false;
  } finally {
    btn.disabled = false;
  }
}
async function buildClipFromScript() {
  if (SCRIPT_TARGET_ID === null) return;
  const id = SCRIPT_TARGET_ID;
  const ok = await saveScriptModal();
  if (!ok) return;
  const btn = document.getElementById("buildFromScriptBtn");
  btn.disabled = true;
  btn.textContent = "動画生成中...";
  try {
    await api("/api/action/build_clip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id }),
    });
    toast(`Clip #${id} の動画を生成しました`);
    closeScriptModal();
    SELECTED_DRAFT_ID = id;
    switchStep("step2");
    await refreshAll();
  } catch (e) {
    toast("動画生成エラー: " + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "保存してこの1本を動画生成";
  }
}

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
  const tabList = clips.filter(c => c.status === STEP2_TAB);
  if (!tabList.some(d => d.id === SELECTED_DRAFT_ID)) {
    SELECTED_DRAFT_ID = tabList.length ? tabList[0].id : null;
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
      <button class="sm" onclick="toggleFeedback(${f.id})">${f.done ? "未対応に戻す" : "完了"}</button>
      <button class="sm danger" onclick="deleteFeedback(${f.id})">削除</button>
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
  document.getElementById("badgeStep1").textContent = `元動画 ${c.sources} / 企画 ${c.planned + c.candidate}`;
  document.getElementById("badgeStep2").textContent = `未投稿 ${c.edited + (c.ready || 0)}本`;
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
      <button class="primary" onclick="saveSettings()">設定を保存</button>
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

async function copyField(elId, label) {
  const el = document.getElementById(elId);
  if (!el) return;
  await copyText(el.value || "", label);
}

async function openClipFolder(id) {
  try {
    await api("/api/action/open_folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id }),
    });
    toast("フォルダを開きました");
  } catch (e) {
    toast("エラー: " + e.message);
  }
}

function captureThumbnail(id) {
  const v = document.getElementById("previewVideo");
  if (!v || !v.videoWidth || !v.videoHeight) {
    return toast("動画を読み込んでから実行してください");
  }
  const cv = document.createElement("canvas");
  cv.width = v.videoWidth;
  cv.height = v.videoHeight;
  const ctx = cv.getContext("2d");
  ctx.drawImage(v, 0, 0, cv.width, cv.height);
  const a = document.createElement("a");
  a.href = cv.toDataURL("image/png");
  a.download = `${String(id).padStart(3, "0")}_thumb.png`;
  a.click();
  toast("現在の再生フレームをサムネ画像として保存しました");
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

let WAVE = {
  duration: 0, mainDur: 0, hookOffset: 0, peaks: [],
  trimStart: 0, trimEnd: 0,
  dragging: false, dragStartSec: 0, moved: false
};

function resetWaveMarks() {
  WAVE.trimStart = WAVE.hookOffset;
  WAVE.trimEnd = WAVE.duration;
  syncWaveToInputs();
  drawWaveform();
}

function setWaveMarkFromVideo(which) {
  const v = document.getElementById("previewVideo");
  if (!v || !WAVE.duration) return;
  const t = +Math.max(WAVE.hookOffset, Math.min(WAVE.duration, v.currentTime || 0)).toFixed(2);
  if (which === "start") WAVE.trimStart = Math.min(t, WAVE.trimEnd - 0.5);
  else WAVE.trimEnd = Math.max(t, WAVE.trimStart + 0.5);
  syncWaveToInputs();
  drawWaveform();
}

function setHookMarkFromVideo(which) {
  const v = document.getElementById("previewVideo");
  if (!v) return;
  const ho = WAVE.hookOffset || 0;
  const t = +Math.max(0, (v.currentTime || 0) - ho).toFixed(2);
  const chk = document.getElementById("edHookEnabled");
  if (chk) chk.checked = true;
  const eHs = document.getElementById("edHookStart");
  const eHe = document.getElementById("edHookEnd");
  if (which === "start" && eHs) eHs.value = t;
  if (which === "end" && eHe) eHe.value = t;
  drawHookWaveform();
}

function syncWaveToInputs() {
  const ho = WAVE.hookOffset || 0;
  const ts = Math.max(0, +(WAVE.trimStart - ho).toFixed(2));
  const te = Math.max(ts, +(WAVE.trimEnd - ho).toFixed(2));
  const eTs = document.getElementById("edTrimStart");
  const eTe = document.getElementById("edTrimEnd");
  if (eTs) eTs.value = ts;
  if (eTe) eTe.value = te;
  const lbl = document.getElementById("waveRangeLabel");
  if (lbl) {
    lbl.textContent = `本編の残す範囲: ${ts.toFixed(1)}秒 〜 ${te.toFixed(1)}秒`;
  }
}

function syncInputsToWave() {
  const ho = WAVE.hookOffset || 0;
  const ts = parseFloat(document.getElementById("edTrimStart")?.value);
  const te = parseFloat(document.getElementById("edTrimEnd")?.value);
  if (!isNaN(ts)) WAVE.trimStart = Math.max(ho, Math.min(WAVE.duration, ts + ho));
  if (!isNaN(te)) WAVE.trimEnd = Math.max(WAVE.trimStart, Math.min(WAVE.duration, te + ho));
  const lbl = document.getElementById("waveRangeLabel");
  if (lbl) {
    const outTs = Math.max(0, +(WAVE.trimStart - ho).toFixed(1));
    const outTe = Math.max(outTs, +(WAVE.trimEnd - ho).toFixed(1));
    lbl.textContent = `本編の残す範囲: ${outTs.toFixed(1)}秒 〜 ${outTe.toFixed(1)}秒`;
  }
  drawWaveform();
}

function drawWaveform() {
  const cv = document.getElementById("waveCanvas");
  if (!cv) return;
  const w = cv.clientWidth || 320;
  const h = cv.height || 64;
  if (cv.width !== w) cv.width = w;
  const ctx = cv.getContext("2d");
  ctx.clearRect(0, 0, w, h);

  const dur = WAVE.duration || 1;
  const toX = (sec) => Math.max(0, Math.min(w, (sec / dur) * w));

  // 本編の残す範囲（緑）
  const tx1 = toX(WAVE.trimStart), tx2 = toX(WAVE.trimEnd);
  ctx.fillStyle = "rgba(92, 163, 120, 0.16)";
  ctx.fillRect(tx1, 0, Math.max(1, tx2 - tx1), h);
  ctx.fillStyle = "#5ca378";
  ctx.fillRect(tx1, 0, 2, h);
  ctx.fillRect(Math.max(0, tx2 - 2), 0, 2, h);

  // フックと本編の境界線
  if (WAVE.hookOffset > 0.2) {
    const ox = toX(WAVE.hookOffset);
    ctx.strokeStyle = "rgba(191, 160, 84, 0.55)";
    ctx.setLineDash([3, 3]);
    ctx.beginPath(); ctx.moveTo(ox, 0); ctx.lineTo(ox, h); ctx.stroke();
    ctx.setLineDash([]);
  }

  // 波形バー
  const peaks = WAVE.peaks || [];
  if (peaks.length) {
    const bw = w / peaks.length;
    for (let i = 0; i < peaks.length; i++) {
      const sec = ((i + 0.5) / peaks.length) * dur;
      const inTrim = sec >= WAVE.trimStart && sec <= WAVE.trimEnd;
      ctx.fillStyle = inTrim ? "#9aa4b5" : "#3a404d";
      const bh = Math.max(3, peaks[i] * (h - 10));
      ctx.fillRect(i * bw, (h - bh) / 2, Math.max(1, bw - 0.8), bh);
    }
  }

  // 再生位置カーソル
  const v = document.getElementById("previewVideo");
  if (v && dur > 0) {
    const px = toX(v.currentTime || 0);
    ctx.fillStyle = "#c97474";
    ctx.fillRect(px - 1, 0, 2, h);
  }
  drawHookWaveform();
}

function drawHookWaveform() {
  const cv = document.getElementById("hookWaveCanvas");
  if (!cv) return;
  const w = cv.clientWidth || 320;
  const h = cv.height || 52;
  if (cv.width !== w) cv.width = w;
  const ctx = cv.getContext("2d");
  ctx.clearRect(0, 0, w, h);

  const md = WAVE.mainDur || 1;
  const dur = WAVE.duration || md;
  const ho = WAVE.hookOffset || 0;
  const toX = (sec) => Math.max(0, Math.min(w, (sec / md) * w));

  const hs = parseFloat(document.getElementById("edHookStart")?.value) || 0;
  const he = parseFloat(document.getElementById("edHookEnd")?.value) || 0;
  const enabled = !!document.getElementById("edHookEnabled")?.checked;

  // フック範囲（スレートブルー）
  if (enabled && he - hs >= 0.2) {
    const hx1 = toX(hs), hx2 = toX(he);
    ctx.fillStyle = "rgba(92, 133, 184, 0.22)";
    ctx.fillRect(hx1, 0, Math.max(2, hx2 - hx1), h);
    ctx.fillStyle = "#6e96c7";
    ctx.fillRect(hx1, 0, 2, h);
    ctx.fillRect(Math.max(0, hx2 - 2), 0, 2, h);
  }

  // 本編部分の波形バー
  const peaks = WAVE.peaks || [];
  if (peaks.length) {
    const startIdx = Math.min(peaks.length - 1, Math.max(0, Math.floor((ho / dur) * peaks.length)));
    const sub = peaks.slice(startIdx);
    const bw = w / Math.max(1, sub.length);
    for (let i = 0; i < sub.length; i++) {
      const sec = ((i + 0.5) / sub.length) * md;
      const inHook = enabled && sec >= hs && sec <= he;
      ctx.fillStyle = inHook ? "#8cb0d9" : "#555d6d";
      const bh = Math.max(3, sub[i] * (h - 8));
      ctx.fillRect(i * bw, (h - bh) / 2, Math.max(1, bw - 0.8), bh);
    }
  }

  // 本編内の再生位置カーソル
  const v = document.getElementById("previewVideo");
  if (v && md > 0) {
    const mt = (v.currentTime || 0) - ho;
    if (mt >= 0 && mt <= md) {
      const px = toX(mt);
      ctx.fillStyle = "#c97474";
      ctx.fillRect(px - 1, 0, 2, h);
    }
  }
}

let HOOK_DRAG = { dragging: false, moved: false, startSec: 0 };
function initHookWaveEvents() {
  const cv = document.getElementById("hookWaveCanvas");
  if (!cv || cv.dataset.bound) return;
  cv.dataset.bound = "1";
  const secFromEvt = (e) => {
    const rect = cv.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / Math.max(1, rect.width)));
    return +(ratio * (WAVE.mainDur || 0)).toFixed(2);
  };
  cv.addEventListener("mousedown", (e) => {
    if (!WAVE.mainDur) return;
    HOOK_DRAG.dragging = true;
    HOOK_DRAG.moved = false;
    HOOK_DRAG.startSec = secFromEvt(e);
  });
  window.addEventListener("mousemove", (e) => {
    if (!HOOK_DRAG.dragging) return;
    const curSec = secFromEvt(e);
    if (Math.abs(curSec - HOOK_DRAG.startSec) < 0.2) return;
    HOOK_DRAG.moved = true;
    const s = Math.min(HOOK_DRAG.startSec, curSec);
    const en = Math.min(WAVE.mainDur, Math.max(s + 0.5, Math.max(HOOK_DRAG.startSec, curSec)));
    const chk = document.getElementById("edHookEnabled");
    const eHs = document.getElementById("edHookStart");
    const eHe = document.getElementById("edHookEnd");
    if (chk) chk.checked = true;
    if (eHs) eHs.value = s;
    if (eHe) eHe.value = en;
    drawHookWaveform();
  });
  window.addEventListener("mouseup", (e) => {
    if (!HOOK_DRAG.dragging) return;
    HOOK_DRAG.dragging = false;
    if (!HOOK_DRAG.moved) {
      const t = secFromEvt(e);
      const v = document.getElementById("previewVideo");
      if (v) v.currentTime = t + (WAVE.hookOffset || 0);
      drawWaveform();
    }
  });
}

function initWaveEvents() {
  const cv = document.getElementById("waveCanvas");
  if (!cv || cv.dataset.bound) return;
  cv.dataset.bound = "1";
  const secFromEvt = (e) => {
    const rect = cv.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / Math.max(1, rect.width)));
    return +(ratio * (WAVE.duration || 0)).toFixed(2);
  };
  cv.addEventListener("mousedown", (e) => {
    if (!WAVE.duration) return;
    WAVE.dragging = true;
    WAVE.moved = false;
    WAVE.dragStartSec = secFromEvt(e);
  });
  window.addEventListener("mousemove", (e) => {
    if (!WAVE.dragging) return;
    const curSec = secFromEvt(e);
    if (Math.abs(curSec - WAVE.dragStartSec) < 0.25) return;
    WAVE.moved = true;
    const s = Math.max(WAVE.hookOffset, Math.min(WAVE.dragStartSec, curSec));
    const en = Math.max(s + 0.5, Math.max(WAVE.dragStartSec, curSec));
    WAVE.trimStart = s;
    WAVE.trimEnd = Math.min(WAVE.duration, en);
    syncWaveToInputs();
    drawWaveform();
  });
  window.addEventListener("mouseup", (e) => {
    if (!WAVE.dragging) return;
    WAVE.dragging = false;
    if (!WAVE.moved) {
      const t = secFromEvt(e);
      const v = document.getElementById("previewVideo");
      if (v) v.currentTime = t;
      drawWaveform();
    }
  });
}

async function loadWaveform(id) {
  const res = await api(`/api/clip_waveform/${id}`);
  WAVE.duration = res.duration || 0;
  WAVE.mainDur = res.main_dur || res.duration || 0;
  WAVE.hookOffset = res.hook_offset || 0;
  WAVE.peaks = res.peaks || [];
  WAVE.trimStart = WAVE.hookOffset;
  WAVE.trimEnd = WAVE.duration;

  const cur = (STATE.clips || []).find(c => c.id === id);
  if (cur && WAVE.mainDur > 0) {
    let hs = Number(cur.hook_start || 0);
    let he = Number(cur.hook_end || 0);
    if (hs >= WAVE.mainDur && hs >= cur.start_sec && he <= cur.end_sec) {
      hs = Math.max(0, +(hs - cur.start_sec).toFixed(2));
      he = Math.min(WAVE.mainDur, +(he - cur.start_sec).toFixed(2));
    }
    const valid = (he - hs) >= 0.5 && hs < WAVE.mainDur - 0.5;
    const chk = document.getElementById("edHookEnabled");
    const eHs = document.getElementById("edHookStart");
    const eHe = document.getElementById("edHookEnd");
    if (chk) chk.checked = valid;
    if (eHs) eHs.value = valid ? hs : 0;
    if (eHe) eHe.value = valid ? Math.min(WAVE.mainDur, he) : 0;
  }
  syncWaveToInputs();
  initWaveEvents();
  initHookWaveEvents();
  drawWaveform();
}

async function loadAssLinesIntoForm(id) {
  const [res] = await Promise.all([
    api(`/api/clip_ass/${id}`),
    loadWaveform(id).catch(() => {}),
  ]);
  const ta = document.getElementById("edSubs");
  const durHint = document.getElementById("edMainDurHint");
  if (durHint && res.main_dur) {
    durHint.textContent = `(本編: ${res.main_dur}秒)`;
  }
  if (!ta) return;
  if (res.can_rerender) {
    ta.value = (res.sub_lines || []).join("\n");
    ta.disabled = false;
  } else {
    ta.value = "（作業用カット素材がないため、再出力時は元動画から再生成します）";
    ta.disabled = true;
  }
  document.getElementById("rerenderBtn").disabled = false;
}

async function submitRerender(id) {
  const btn = document.getElementById("rerenderBtn");
  btn.disabled = true;
  btn.textContent = "再出力中...";
  try {
    const ta = document.getElementById("edSubs");
    const subLines = ta.disabled ? null : ta.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
    const trimStart = parseFloat(document.getElementById("edTrimStart").value);
    const trimEnd = parseFloat(document.getElementById("edTrimEnd").value);
    const hookEnabled = document.getElementById("edHookEnabled").checked;
    const hookStart = parseFloat(document.getElementById("edHookStart").value);
    const hookEnd = parseFloat(document.getElementById("edHookEnd").value);
    const r = await api("/api/action/rerender", {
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
        trim_start: isNaN(trimStart) ? null : trimStart,
        trim_end: isNaN(trimEnd) ? null : trimEnd,
        hook_enabled: hookEnabled,
        hook_start: isNaN(hookStart) ? null : hookStart,
        hook_end: isNaN(hookEnd) ? null : hookEnd,
      }),
    });
    toast(r.rebuilt ? `Clip #${id} を再生成しました` : `Clip #${id} を再出力しました`);
    await refreshAll();
  } catch (e) {
    toast("再出力エラー: " + e.message);
    btn.disabled = false;
    btn.textContent = "変更を反映して再出力";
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

function setStep1Filter(f) {
  STEP1_FILTER = f;
  renderStep();
}
function setStep2Tab(tab) {
  STEP2_TAB = tab;
  const list = STATE.clips.filter(c => c.status === tab);
  SELECTED_DRAFT_ID = list.length ? list[0].id : null;
  renderStep();
}
function setStep3Filter(f) {
  STEP3_FILTER = f;
  renderStep();
}
function setStep3Sort(s) {
  STEP3_SORT = s;
  renderStep();
}

function renderStep() {
  const box = document.getElementById("stepContent");

  if (CURRENT_STEP === "step1") {
    const clipsByVid = {};
    STATE.clips.forEach(c => { (clipsByVid[c.video_id] = clipsByVid[c.video_id] || []).push(c); });
    const matchFilter = (c) => {
      if (STEP1_FILTER === "active") return c.status === "planned" || c.status === "candidate";
      if (STEP1_FILTER === "done") return c.status === "edited" || c.status === "uploaded";
      if (STEP1_FILTER === "skipped") return c.status === "skipped" || c.status === "trashed" || c.status === "failed";
      return true;
    };
    const cntActive = STATE.clips.filter(c => c.status === "planned" || c.status === "candidate").length;
    const cntDone = STATE.clips.filter(c => c.status === "edited" || c.status === "uploaded").length;
    const cntSkip = STATE.clips.filter(c => c.status === "skipped" || c.status === "trashed" || c.status === "failed").length;

    const sourceCards = STATE.sources.map(s => {
      const allList = (clipsByVid[s.video_id] || []).slice().sort((a, b) => b.viral_score - a.viral_score);
      const list = allList.filter(matchFilter);
      if (STEP1_FILTER !== "all" && allList.length > 0 && list.length === 0) return "";
      return `<div class="source-group">
        <div class="source-head">
          <div>
            <strong><a target="_blank" href="https://www.youtube.com/watch?v=${s.video_id}">${esc(s.title)}</a></strong>
            <div class="meta-line" style="margin-top:4px;">
              <span>長さ ${s.duration}秒</span>
              <span>・</span>
              <span>${s.mp4_mb !== null ? `素材DL済 (${s.mp4_mb}MB)` : "素材未DL"}</span>
            </div>
          </div>
          <span class="badge">${list.length} / ${allList.length} 企画</span>
        </div>
        ${list.length ? `<table style="margin-top:10px;">
          <thead><tr><th style="width:52px;">ID</th><th style="width:128px;">状態</th><th style="width:60px;">点数</th><th style="width:86px;">区間</th><th>企画タイトル</th><th style="width:140px; text-align:right;">操作</th></tr></thead>
          <tbody>${list.map(c => `<tr class="clip-row ${c.status === "skipped" ? "clip-row-skipped" : ""}" onclick="openScriptModal(${c.id})">
            <td>#${c.id}</td>
            <td>${clipTypeBadge(c.clip_type)} ${clipStatusBadge(c.status)}</td>
            <td><strong>${c.viral_score}点</strong></td>
            <td><small style="color:var(--muted);">${Math.round(c.start_sec)}s〜${Math.round(c.end_sec)}s</small></td>
            <td style="font-weight:600;">${esc(c.title)}</td>
            <td style="text-align:right; white-space:nowrap;" onclick="event.stopPropagation()">
              ${c.status === "candidate" ? `<button class="sm" onclick="setClipStatus(${c.id}, 'planned')" title="この企画を採用（作成待ち）にする">採用</button>` : ""}
              ${c.status === "planned" || c.status === "candidate" ? `<button class="sm" onclick="setClipStatus(${c.id}, 'skipped')" title="この企画を動画化せずボツにします">ボツ</button>` : ""}
              ${c.status === "skipped" || c.status === "failed" ? `<button class="sm" onclick="setClipStatus(${c.id}, 'planned')" title="採用（作成待ち）に戻します">戻す</button>` : ""}
            </td>
          </tr>`).join("")}</tbody></table>`
        : `<div style="font-size:12px;color:var(--muted);margin-top:8px;">※ まだ字幕解析されていません（「字幕解析」で企画が抽出されます）</div>`}
      </div>`;
    }).filter(Boolean).join("");

    box.innerHTML = `
      <div class="panel">
        <div class="step-bar">
          <div>
            <h2>STEP 1: ネタ集め・台本確認</h2>
            <p>行をクリックすると台本の中身を確認できます。動画化するものだけ残して不要な企画は「ボツ」にできます。</p>
          </div>
          <div class="btn-row">
            <button class="primary" onclick="runJob('discover')">ネタ収集</button>
            <button onclick="runJob('analyze')">字幕解析</button>
          </div>
        </div>
        <div class="filter-bar" style="margin-bottom:0;">
          <div class="pill-group">
            <button class="pill ${STEP1_FILTER === "active" ? "active" : ""}" onclick="setStep1Filter('active')">未作成・採用 (${cntActive})</button>
            <button class="pill ${STEP1_FILTER === "done" ? "active" : ""}" onclick="setStep1Filter('done')">動画作成済み (${cntDone})</button>
            <button class="pill ${STEP1_FILTER === "skipped" ? "active" : ""}" onclick="setStep1Filter('skipped')">ボツ (${cntSkip})</button>
            <button class="pill ${STEP1_FILTER === "all" ? "active" : ""}" onclick="setStep1Filter('all')">すべて (${STATE.clips.length})</button>
          </div>
          <div class="btn-row">
            <input id="addUrlInput" type="text" placeholder="YouTube URL / video_id で追加..." style="min-width:210px;" />
            <button class="sm" onclick="addVideoUrl()">追加</button>
          </div>
        </div>
      </div>

      <div class="panel">
        ${sourceCards || `<div style="color:var(--muted); font-size:13px; padding:12px 0;">該当する企画がありません。上のフィルターを切り替えて確認してください。</div>`}
      </div>`;
    return;
  }

  if (CURRENT_STEP === "step2") {
    const drafts = STATE.clips.filter(c => c.status === "edited");
    const readys = STATE.clips.filter(c => c.status === "ready");
    const trashed = STATE.clips.filter(c => c.status === "trashed");
    const listItems = STEP2_TAB === "ready" ? readys : drafts;
    const cur = listItems.find(d => d.id === SELECTED_DRAFT_ID) || listItems[0] || null;
    box.innerHTML = `
      <div class="panel">
        <div class="step-bar">
          <div>
            <h2>STEP 2: 動画（プレビュー・文字修正・投稿）</h2>
            <p>左で動画を選び、真ん中で縦型プレビューを確認しながら、右でタイトルや字幕を直して即再出力できます。</p>
          </div>
          <div class="btn-row">
            <button class="primary" onclick="runJob('edit')">企画から新規作成 (単発)</button>
            <button class="primary" onclick="runJob('explain')">解説型を新規作成</button>
            <button onclick="runJob('upload_one')">1本予約投稿テスト</button>
            <button onclick="runJob('status')">フォルダ同期</button>
          </div>
        </div>
      </div>

      <div class="studio-grid">
        <div class="panel" style="margin:0;">
          <div class="pill-group" style="margin-bottom:10px;">
            <button class="pill ${STEP2_TAB === "edited" ? "active" : ""}" onclick="setStep2Tab('edited')">確認待ち (${drafts.length})</button>
            <button class="pill ${STEP2_TAB === "ready" ? "active" : ""}" onclick="setStep2Tab('ready')">公開OK (${readys.length})</button>
          </div>
          <div class="clip-list">
            ${listItems.length ? listItems.map(c => `<div class="clip-item ${cur && c.id === cur.id ? "active" : ""}" onclick="selectDraft(${c.id})">
              <div class="meta-line"><span class="badge">#${c.id}</span>${clipTypeBadge(c.clip_type)}<span class="badge">${c.viral_score}点</span><span class="badge">${Math.round(c.end_sec - c.start_sec)}s</span></div>
              <div style="font-size:13px; font-weight:700; margin-top:4px;">${esc(c.title)}</div>
            </div>`).join("") : `<div style="font-size:12px; color:var(--muted); padding:8px 0;">${STEP2_TAB === "ready" ? "公開OKの動画はありません" : "確認待ちの動画はありません"}</div>`}
          </div>
        </div>

        ${cur ? `<div>
          <div class="player-box">
            ${cur.has_file ? `<video id="previewVideo" key="${cur.id}" controls preload="metadata" ontimeupdate="drawWaveform()" onloadedmetadata="drawWaveform()" src="/video/${cur.id}?t=${Date.now()}"></video>` : `<div style="padding:40px;color:#94a3b8;">動画ファイル未検出</div>`}
          </div>
          <div class="wave-box">
            <canvas id="waveCanvas" class="wave-canvas" height="64"></canvas>
            <div class="wave-tools">
              <button class="sm" style="padding:3px 7px; font-size:11px;" onclick="setWaveMarkFromVideo('start')">現在位置→開始</button>
              <button class="sm" style="padding:3px 7px; font-size:11px;" onclick="setWaveMarkFromVideo('end')">現在位置→終了</button>
              <button class="sm" style="padding:3px 7px; font-size:11px;" onclick="resetWaveMarks()">戻す</button>
            </div>
            <div id="waveRangeLabel" style="font-size:11px; color:var(--muted); margin-top:4px;">波形をドラッグして本編の残す範囲を指定 / クリックでシーク</div>
          </div>
          <div class="btn-row" style="margin-top:10px; justify-content:space-between;">
            <button onclick='copyText(${JSON.stringify(cur.copy_title)}, "タイトル")'>タイトルコピー</button>
            <button onclick='copyText(${JSON.stringify(cur.copy_description)}, "概要欄")'>概要欄コピー</button>
          </div>
          <div class="btn-row" style="margin-top:8px; justify-content:space-between;">
            ${cur.status === "ready"
              ? `<button class="success" style="flex:1" onclick="setClipStatus(${cur.id}, 'uploaded')">公開済みにする</button>
                 <button onclick="setClipStatus(${cur.id}, 'edited')">確認待ちに戻す</button>`
              : `<button class="success" style="flex:1" onclick="setClipStatus(${cur.id}, 'ready')">公開OKにする</button>
                 <button onclick="setClipStatus(${cur.id}, 'uploaded')">公開済みにする</button>`}
            <button class="danger" onclick='openTrashModal(${cur.id}, ${JSON.stringify(cur.title)})'>ボツ</button>
          </div>
          <div class="panel" style="margin-top:10px; padding:12px;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
              <strong style="font-size:13px;">手動アップロード準備</strong>
              <div class="btn-row" style="gap:4px;">
                <button class="sm" onclick="openClipFolder(${cur.id})">フォルダを開く</button>
                <button class="sm" onclick="captureThumbnail(${cur.id})">現在位置をサムネ保存</button>
                <a href="https://studio.youtube.com" target="_blank" style="font-size:12px; padding:4px 8px; border:1px solid var(--border); border-radius:8px; background:#2a2f3a; color:var(--text); font-weight:600; text-decoration:none;">YouTube Studio ↗</a>
              </div>
            </div>
            <div style="display:flex; flex-direction:column; gap:8px;">
              <div>
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:3px;">
                  <span style="font-size:11px; color:var(--muted);">投稿タイトル</span>
                  <button class="sm" style="padding:2px 8px; font-size:11px;" onclick="copyField('upTitle', 'タイトル')">コピー</button>
                </div>
                <input id="upTitle" type="text" value="${esc(cur.copy_title)}" style="width:100%; min-width:0;" />
              </div>
              <div>
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:3px;">
                  <span style="font-size:11px; color:var(--muted);">概要欄（クレジット含む）</span>
                  <button class="sm" style="padding:2px 8px; font-size:11px;" onclick="copyField('upDesc', '概要欄')">コピー</button>
                </div>
                <textarea id="upDesc" rows="4" style="width:100%; font-size:12px; line-height:1.45;">${esc(cur.copy_description)}</textarea>
              </div>
              <div>
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:3px;">
                  <span style="font-size:11px; color:var(--muted);">タグ</span>
                  <button class="sm" style="padding:2px 8px; font-size:11px;" onclick="copyField('upTags', 'タグ')">コピー</button>
                </div>
                <input id="upTags" type="text" value="${esc(cur.copy_tags)}" style="width:100%; min-width:0; font-size:12px;" />
              </div>
              <div style="font-size:11px; color:var(--muted); background:var(--bg); border:1px solid var(--border); border-radius:8px; padding:8px 10px; line-height:1.6;">
                <strong style="color:var(--text);">公開設定チェック目安:</strong><br>
                ・視聴者: いいえ、子ども向けではありません<br>
                ・カテゴリ: エンターテインメント / 公開時刻目安: ${esc(cur.post_window || "20:00")} JST（1日1本）
              </div>
            </div>
          </div>
        </div>

        <div class="panel" style="margin:0;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
            <h3 style="margin:0; font-size:14px;">文字・字幕を直して高速再出力 (Clip #${cur.id})</h3>
            <button class="sm" onclick="openScriptModal(${cur.id})">台本を見る・編集</button>
          </div>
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
              <textarea id="edSubs" rows="6" placeholder="読み込み中..."></textarea>
            </label>
            <div style="border:1px solid var(--border); border-radius:8px; padding:10px; background:#0a0d14;">
              <div style="font-size:12px; font-weight:700; color:var(--muted); margin-bottom:8px;">本編カット範囲 <span id="edMainDurHint" style="font-weight:400;"></span></div>
              <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
                <label class="field">残す開始(本編秒)<input id="edTrimStart" type="number" step="0.1" value="0" oninput="syncInputsToWave()" style="min-width:0;" /></label>
                <label class="field">残す終了(本編秒)<input id="edTrimEnd" type="number" step="0.1" value="0" oninput="syncInputsToWave()" style="min-width:0;" /></label>
              </div>
              <div style="font-size:11px; color:var(--muted); margin-top:5px;">左の波形をドラッグして本編の残す範囲（緑）を指定できます。</div>
            </div>
            <div style="border:1px solid var(--border); border-radius:8px; padding:10px; background:#0a0d14;">
              <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                <label style="display:flex; gap:6px; align-items:center; font-size:12px; font-weight:700; color:var(--muted);"><input id="edHookEnabled" type="checkbox" ${cur.has_hook ? "checked" : ""} onchange="drawHookWaveform()" /> 冒頭フック設定</label>
                <div class="btn-row" style="gap:4px;">
                  <button class="sm" style="padding:2px 7px; font-size:11px;" onclick="setHookMarkFromVideo('start')">再生位置→開始</button>
                  <button class="sm" style="padding:2px 7px; font-size:11px;" onclick="setHookMarkFromVideo('end')">再生位置→終了</button>
                </div>
              </div>
              <canvas id="hookWaveCanvas" class="wave-canvas" height="52" style="height:52px; margin-bottom:8px;"></canvas>
              <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
                <label class="field">フック開始(本編秒)<input id="edHookStart" type="number" step="0.1" value="0" oninput="drawHookWaveform()" style="min-width:0;" /></label>
                <label class="field">フック終了(本編秒)<input id="edHookEnd" type="number" step="0.1" value="0" oninput="drawHookWaveform()" style="min-width:0;" /></label>
              </div>
            </div>
            <button id="rerenderBtn" class="primary" onclick="submitRerender(${cur.id})">変更を反映して再出力</button>
            <div class="btn-row" style="margin-top:4px; padding-top:8px; border-top:1px solid var(--border);">
              <input id="clipFbInput" type="text" placeholder="この動画(Clip #${cur.id})の直したい所をメモ..." style="flex:1; min-width:0;" />
              <button class="sm" onclick="addFeedback('Clip #${cur.id}', 'clipFbInput')">要望保存</button>
            </div>
          </div>
        </div>` : `<div style="grid-column: span 2;" class="panel">${STEP2_TAB === "ready" ? "公開OKの動画はありません。" : "確認待ちの動画はありません。「企画から新規作成」を押してください。"}</div>`}
      </div>

      <div class="panel" style="margin-top:16px;">
        <details>
          <summary>4_ボツ置き場 (${trashed.length} 本) を表示</summary>
          <table style="margin-top:10px;">
            <thead><tr><th>ID</th><th>タイトル</th><th>ボツ理由</th><th>ファイル</th><th>操作</th></tr></thead>
            <tbody>${trashed.length ? trashed.map(c => `<tr>
              <td>${c.id}</td><td>${esc(c.title)}</td><td>${esc(c.trash_reason || "-")}</td><td>${esc(c.file_name)}</td>
              <td><button class="sm" onclick="setClipStatus(${c.id}, 'edited')">未投稿へ戻す</button></td>
            </tr>`).join("") : "<tr><td colspan='5'>ボツ置き場は空です</td></tr>"}</tbody>
          </table>
        </details>
      </div>`;
    if (cur) loadAssLinesIntoForm(cur.id);
    return;
  }

  if (CURRENT_STEP === "step3") {
    const rep = STATE.report || { overall_summary: "", cards: [], report_md: "" };
    const allCards = rep.cards || [];
    const totalViews = allCards.reduce((acc, c) => acc + (c.views || 0), 0);
    const pctList = allCards.map(c => c.avg_view_pct).filter(v => v !== null && v !== undefined);
    const avgPct = pctList.length ? (pctList.reduce((a, b) => a + b, 0) / pctList.length).toFixed(1) + "%" : "-";
    const hitCount = allCards.filter(c => (c.views || 0) >= 1000).length;

    let cards = allCards.filter(c => {
      if (STEP3_FILTER === "public") return c.privacy === "public";
      if (STEP3_FILTER === "hit") return (c.views || 0) >= 1000;
      if (STEP3_FILTER === "private") return c.privacy !== "public";
      return true;
    }).slice();

    if (STEP3_SORT === "views") cards.sort((a, b) => (b.views || 0) - (a.views || 0));
    else if (STEP3_SORT === "retention") cards.sort((a, b) => (b.avg_view_pct ?? -1) - (a.avg_view_pct ?? -1));
    else if (STEP3_SORT === "id") cards.sort((a, b) => b.id - a.id);

    box.innerHTML = `
      <div class="panel">
        <div class="step-bar">
          <div>
            <h2>STEP 3: 公開後の分析レポート</h2>
            <p>動画ごとの実績と「伸びた／伸びなかった理由」を確認できます。</p>
          </div>
          <div class="btn-row">
            <button class="primary" onclick="runJob('stats')">最新データを取得</button>
            <button onclick="runJob('report')">AI原因分析を更新</button>
          </div>
        </div>
        <div class="kpi-grid">
          <div class="kpi-box"><div class="kpi-label">公開・登録本数</div><div class="kpi-val">${allCards.length} 本</div></div>
          <div class="kpi-box"><div class="kpi-label">合計再生数</div><div class="kpi-val">${totalViews.toLocaleString()}</div></div>
          <div class="kpi-box"><div class="kpi-label">平均視聴維持率</div><div class="kpi-val">${avgPct}</div></div>
          <div class="kpi-box"><div class="kpi-label">1,000再生以上</div><div class="kpi-val">${hitCount} 本</div></div>
        </div>
        ${rep.overall_summary ? `<div class="rep-box" style="margin-top:12px; border-left:3px solid var(--accent);"><strong>チャンネル総評:</strong> ${esc(rep.overall_summary)}</div>` : ""}
      </div>

      ${allCards.length ? `<div class="filter-bar">
        <div class="pill-group">
          <button class="pill ${STEP3_FILTER === "all" ? "active" : ""}" onclick="setStep3Filter('all')">すべて (${allCards.length})</button>
          <button class="pill ${STEP3_FILTER === "public" ? "active" : ""}" onclick="setStep3Filter('public')">公開中</button>
          <button class="pill ${STEP3_FILTER === "hit" ? "active" : ""}" onclick="setStep3Filter('hit')">1,000再生以上 (${hitCount})</button>
          <button class="pill ${STEP3_FILTER === "private" ? "active" : ""}" onclick="setStep3Filter('private')">予約・非公開</button>
        </div>
        <div class="btn-row">
          <span style="font-size:12px; color:var(--muted);">並び替え:</span>
          <select onchange="setStep3Sort(this.value)" style="background:#0a0d14; border:1px solid var(--border); color:var(--text); padding:6px 10px; border-radius:8px; font-size:12px;">
            <option value="views" ${STEP3_SORT === "views" ? "selected" : ""}>再生数が多い順</option>
            <option value="retention" ${STEP3_SORT === "retention" ? "selected" : ""}>維持率が高い順</option>
            <option value="id" ${STEP3_SORT === "id" ? "selected" : ""}>新しい順 (ID)</option>
          </select>
        </div>
      </div>` : ""}

      ${cards.length ? `<div class="report-cards">${cards.map(c => {
        const badgeCls = c.views >= 10000 ? "ok" : (c.views >= 1000 ? "warn" : (c.privacy !== "public" ? "muted" : "bad"));
        const cardCls = c.views >= 10000 ? "is-ok" : (c.views >= 1000 ? "is-warn" : (c.privacy !== "public" ? "is-priv" : "is-bad"));
        return `<div class="rep-card ${cardCls}">
          <div class="rep-top">
            <div style="min-width:0;">
              <div class="meta-line" style="margin-bottom:6px;">
                <span class="badge ${badgeCls}">${esc(c.verdict)}</span>
                <span>#${c.id}</span>
                <span>${c.has_hook ? "フックあり" : "フックなし"}</span>
                <span>${c.dur_sec}秒</span>
              </div>
              <div style="font-size:15px; font-weight:700; line-height:1.4; color:#fff;">${esc(c.yt_title)}</div>
              <div style="font-size:12px; color:var(--muted); margin-top:4px;">${esc(c.jst_str)} ${c.youtube_id ? `・ <a target="_blank" href="https://www.youtube.com/shorts/${c.youtube_id}">YouTubeを開く ↗</a>` : ""}</div>
            </div>
          </div>

          <div class="rep-metrics">
            <div class="rep-m-item"><span class="rep-m-lbl">再生数</span><span class="rep-m-val">${c.views.toLocaleString()}</span></div>
            <div class="rep-m-item"><span class="rep-m-lbl">維持率</span><span class="rep-m-val">${c.avg_view_pct !== null ? c.avg_view_pct + "%" : "集計待ち"}</span></div>
            <div class="rep-m-item"><span class="rep-m-lbl">高評価率</span><span class="rep-m-val">${c.like_rate}% <small style="font-weight:400; color:var(--muted);">(${c.likes})</small></span></div>
            <div class="rep-m-item"><span class="rep-m-lbl">コメント</span><span class="rep-m-val">${c.comments}</span></div>
          </div>

          <div class="rep-box">
            <div style="font-size:11px; font-weight:700; color:#94a3b8; margin-bottom:3px;">原因分析</div>
            ${esc(c.cause_analysis)}
          </div>
          <div class="rep-box next">
            <div style="font-size:11px; font-weight:700; color:#60a5fa; margin-bottom:3px;">次の改善</div>
            ${esc(c.next_action)}
          </div>

          <div class="btn-row" style="justify-content:flex-end;">
            <button class="sm" style="color:var(--muted);" onclick="setClipStatus(${c.id}, 'edited')">未投稿へ戻す</button>
          </div>
        </div>`;
      }).join("")}</div>` : `<div class="panel">${allCards.length ? "該当する動画がありません。" : "まだ公開済み動画がありません。「最新データを取得」を押してください。"}</div>`}

      <div class="panel" style="margin-top:16px;">
        <details>
          <summary>生の Markdown レポート (REPORT.md) を表示</summary>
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
  lbl.textContent = j.running ? `実行中: ${j.current_cmd}` : `完了: ${j.current_cmd || "待機中"}`;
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
    document.getElementById("jobStatusLabel").textContent = `実行中: ${j.current_cmd}`;
    const logEl = document.getElementById("jobLog");
    logEl.textContent = j.logs.join("\n");
    logEl.scrollTop = logEl.scrollHeight;
  }
}, 2500);
</script>
</body>
</html>
"""


def _resolve_clip_thumbnail_path(row: sqlite3.Row | dict[str, Any]) -> Path | None:
    """クリップに対応するサムネイル画像ファイル（_サムネ.jpg または job_dir/thumbnail.jpg）を返す。"""
    out_raw = row["output_path"]
    if out_raw:
        out_p = resolve_path(out_raw)
        side = out_p.with_name(f"{out_p.stem}_サムネ.jpg")
        if side.exists():
            return side
    job_dir_name = "time_attack_jobs" if row["clip_type"] == "time_attack" else "explainer_jobs"
    job_thumb = resolve_path(f"work/{job_dir_name}/{row['video_id']}/thumbnail.jpg")
    if job_thumb.exists():
        return job_thumb
    return None


def load_or_build_clip_script_payload(cfg: dict[str, Any], clip_id: int) -> dict[str, Any]:
    """UI用に指定クリップの台本YAMLを読み込む（未生成の既存クリップはその場で構築）。"""
    import yaml
    from modules import analyzer, script_gen

    with connect(resolve_path(cfg["paths"]["db"])) as con:
        row = con.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
        if row is None:
            raise ValueError(f"Clip #{clip_id} が見つかりません")
        vrow = con.execute("SELECT title FROM videos WHERE video_id=?", (row["video_id"],)).fetchone()
    c = dict(row)
    sdata = script_gen.load_clip_script(c.get("script_path"))
    has_file = sdata is not None
    if sdata is None:
        sub_files = sorted((resolve_path(cfg["paths"]["work_dir"]) / "subs").glob(f"{c['video_id']}*.json3"))
        segs = analyzer.parse_json3(sub_files[0]) if sub_files else None
        sdata = script_gen.build_script_dict(
            video_id=c["video_id"],
            source_title=(vrow["title"] if vrow else "") or c["video_id"],
            clip_data={
                **c,
                "hook_start_sec": c["hook_start"],
                "hook_end_sec": c["hook_end"],
                "emphasis_words": json.loads(c["emphasis"] or "[]"),
            },
            segs=segs,
        )
    full_description = str(sdata.get("full_description") or "") or uploader.build_description(cfg, row)
    thumb_path = _resolve_clip_thumbnail_path(row)
    yaml_text = yaml.safe_dump(sdata, allow_unicode=True, sort_keys=False, width=120)
    return {
        "id": clip_id,
        "has_script_file": has_file,
        "script": sdata,
        "script_yaml": yaml_text,
        "full_description": full_description,
        "has_thumbnail": thumb_path is not None,
    }


def save_clip_script_from_yaml(
    cfg: dict[str, Any],
    con: Any,
    clip_id: int,
    script_yaml: str,
    fields: dict[str, Any] | None = None,
) -> Path:
    """UIから編集された台本YAML（およびフォーム入力値）を検証・保存し、clips テーブルにも同期する。"""
    import yaml
    from modules import script_gen

    parsed = yaml.safe_load(script_yaml)
    if not isinstance(parsed, dict) or not parsed.get("title"):
        raise ValueError("台本YAMLの形式が不正です（title が必要です）")
    if isinstance(fields, dict):
        for k in ("title", "title_sub", "title_main", "bottom_comment", "cta_text"):
            if k in fields and fields[k] is not None:
                parsed[k] = str(fields[k])
        if fields.get("title_main"):
            parsed["headline"] = str(fields["title_main"])
        scenes = parsed.get("scenes") or []
        if scenes:
            if fields.get("start_sec") is not None and fields["start_sec"] == fields["start_sec"]:
                scenes[0]["start_sec"] = float(fields["start_sec"])
            if fields.get("end_sec") is not None and fields["end_sec"] == fields["end_sec"]:
                scenes[0]["end_sec"] = float(fields["end_sec"])
            scenes[0]["duration_sec"] = round(max(0.0, float(scenes[0]["end_sec"]) - float(scenes[0]["start_sec"])), 2)
    saved_path = script_gen.save_clip_script(cfg, clip_id, parsed)
    scenes = parsed.get("scenes") or []
    updates: dict[str, Any] = {
        "title": str(parsed["title"]),
        "title_sub": str(parsed.get("title_sub") or ""),
        "title_main": str(parsed.get("title_main") or ""),
        "headline": str(parsed.get("headline") or parsed.get("title_main") or parsed["title"]),
        "bottom_comment": str(parsed.get("bottom_comment") or ""),
        "cta_text": str(parsed.get("cta_text") or ""),
        "bgm_query": str(parsed.get("bgm_query") or ""),
        "description": str(parsed.get("description") or ""),
        "script_path": str(saved_path),
    }
    if scenes:
        updates["start_sec"] = float(scenes[0]["start_sec"])
        updates["end_sec"] = float(scenes[0]["end_sec"])
    if parsed.get("emphasis_words") is not None:
        updates["emphasis"] = json.dumps(parsed["emphasis_words"], ensure_ascii=False)
    set_clause = ", ".join(f"{k}=?" for k in updates)
    con.execute(f"UPDATE clips SET {set_clause} WHERE id=?", (*updates.values(), clip_id))
    return saved_path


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
            if path.startswith("/api/clip_waveform/"):
                cid_str = path.split("/", 3)[-1]
                if not cid_str.isdigit():
                    self._send_json({"error": "invalid id"}, 400)
                    return
                cid = int(cid_str)
                with connect(resolve_path(cfg["paths"]["db"])) as con:
                    row = con.execute("SELECT output_path FROM clips WHERE id=?", (cid,)).fetchone()
                main_cut = resolve_path(cfg["paths"]["work_dir"]) / "clips" / str(cid) / "main_cut.mp4"
                fpath = resolve_path(row["output_path"]) if row and row["output_path"] else main_cut
                if not fpath.exists() and main_cut.exists():
                    fpath = main_cut
                if not fpath.exists():
                    self._send_json({"duration": 0, "main_dur": 0, "hook_offset": 0, "peaks": []})
                    return
                wf = editor.extract_audio_waveform(cfg, fpath, bins=160)
                ff = editor.ffmpeg_bin(cfg)
                main_dur = editor.probe_duration(ff, main_cut) if main_cut.exists() else wf["duration"]
                hook_offset = max(0.0, round(wf["duration"] - main_dur, 2))
                wf["main_dur"] = round(main_dur, 2)
                wf["hook_offset"] = hook_offset
                self._send_json(wf)
                return
            if path.startswith("/api/clip_script/"):
                cid_str = path.split("/", 3)[-1]
                if not cid_str.isdigit():
                    self._send_json({"error": "invalid id"}, 400)
                    return
                try:
                    self._send_json(load_or_build_clip_script_payload(cfg, int(cid_str)))
                except ValueError as e:
                    self._send_json({"error": str(e)}, 404)
                return
            if path.startswith("/thumbnail/"):
                cid_str = path.split("/", 2)[-1]
                if not cid_str.isdigit():
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                with connect(resolve_path(cfg["paths"]["db"])) as con:
                    row = con.execute("SELECT video_id, output_path FROM clips WHERE id=?", (int(cid_str),)).fetchone()
                tpath = _resolve_clip_thumbnail_path(row) if row is not None else None
                if tpath is None or not tpath.exists():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                raw_img = tpath.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mimetypes.guess_type(str(tpath))[0] or "image/jpeg")
                self.send_header("Content-Length", str(len(raw_img)))
                self.end_headers()
                self.wfile.write(raw_img)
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
                if path == "/api/action/open_folder":
                    import subprocess
                    cid = int(body["id"])
                    with connect(resolve_path(cfg["paths"]["db"])) as con:
                        row = con.execute("SELECT output_path FROM clips WHERE id=?", (cid,)).fetchone()
                    if not row or not row["output_path"]:
                        self._send_json({"error": "動画ファイルが見つかりません"}, 404)
                        return
                    fpath = resolve_path(row["output_path"])
                    if not fpath.exists():
                        self._send_json({"error": f"ファイルが存在しません: {fpath}"}, 404)
                        return
                    if sys.platform.startswith("win"):
                        subprocess.Popen(["explorer", "/select,", str(fpath)])
                    elif sys.platform == "darwin":
                        subprocess.Popen(["open", "-R", str(fpath)])
                    else:
                        subprocess.Popen(["xdg-open", str(fpath.parent)])
                    self._send_json({"ok": True})
                    return

                if path == "/api/action/status":
                    cid = int(body["id"])
                    st = str(body["status"])
                    if st not in ("edited", "ready", "uploaded", "trashed", "planned", "skipped"):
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
                        cur_row = con.execute("SELECT * FROM clips WHERE id=?", (cid,)).fetchone()
                        if cur_row is None:
                            self._send_json({"error": f"clip_id={cid} が見つかりません"}, 404)
                            return
                        if cur_row["clip_type"] == "explainer":
                            from pipelines.run_explainer import run_full_explainer

                            vid = str(cur_row["video_id"])
                            job_dir = resolve_path(f"work/explainer_jobs/{vid}")
                            sp_json = job_dir / "script.json"
                            new_title = (str(body.get("title") or "").strip()) or cur_row["title"]
                            if sp_json.exists() and new_title:
                                sj = json.loads(sp_json.read_text(encoding="utf-8"))
                                if sj.get("title") != new_title:
                                    sj["title"] = new_title
                                    sp_json.write_text(json.dumps(sj, ensure_ascii=False, indent=2), encoding="utf-8")
                            out = run_full_explainer(
                                url=f"https://www.youtube.com/watch?v={vid}",
                                job_name=vid,
                                out_file=cur_row["output_path"],
                                cfg=cfg,
                                con=con,
                            )
                            con.commit()
                            uploader.export_video_ledger(cfg, con)
                            self._send_json({"ok": True, "id": cid, "output_path": str(out), "rebuilt": True})
                            return
                        if cur_row["clip_type"] == "time_attack":
                            from pipelines.run_time_attack import run_full_time_attack

                            vid = str(cur_row["video_id"])
                            out = run_full_time_attack(
                                url=f"https://www.youtube.com/watch?v={vid}",
                                job_name=vid,
                                out_file=cur_row["output_path"],
                                cfg=cfg,
                                con=con,
                            )
                            con.commit()
                            uploader.export_video_ledger(cfg, con)
                            self._send_json({"ok": True, "id": cid, "output_path": str(out), "rebuilt": True})
                            return
                        new_start = body.get("start_sec")
                        new_end = body.get("end_sec")
                        old_start = float(cur_row["start_sec"])
                        old_end = float(cur_row["end_sec"])
                        cut_changed = (
                            new_start is not None
                            and new_end is not None
                            and (abs(float(new_start) - old_start) >= 0.05 or abs(float(new_end) - old_end) >= 0.05)
                        )
                        wd = resolve_path(cfg["paths"]["work_dir"]) / "clips" / str(cid)
                        can_fast = (wd / "main_cut.mp4").exists() and (wd / "subs.ass").exists()
                        if cut_changed or not can_fast:
                            st_val = float(new_start) if new_start is not None else old_start
                            en_val = float(new_end) if new_end is not None else old_end
                            if en_val <= st_val:
                                self._send_json({"error": "終了秒は開始秒より大きくしてください"}, 400)
                                return
                            new_title = (str(body.get("title") or "").strip()) or cur_row["title"]
                            new_sub = (str(body.get("title_sub") or "").strip() or None) if "title_sub" in body else cur_row["title_sub"]
                            new_main = (str(body.get("title_main") or "").strip() or None) if "title_main" in body else cur_row["title_main"]
                            new_ann = (str(body.get("bottom_comment") or "").strip() or None) if "bottom_comment" in body else cur_row["bottom_comment"]
                            new_cta = (str(body.get("cta_text") or "").strip() or None) if "cta_text" in body else cur_row["cta_text"]
                            con.execute(
                                """UPDATE clips
                                   SET title=?, title_sub=?, title_main=?, bottom_comment=?, cta_text=?,
                                       start_sec=?, end_sec=?, error=NULL
                                   WHERE id=?""",
                                (new_title, new_sub, new_main, new_ann, new_cta, st_val, en_val, cid),
                            )
                            # edit_clip は台本YAMLを優先読み込みするため、台本YAMLが存在する場合は先に同期更新する
                            sp = cur_row["script_path"]
                            if not sp:
                                sdir = resolve_path(cfg.get("paths", {}).get("scripts_dir", "scripts"))
                                found = sorted(sdir.glob(f"{cid:03d}_*.yaml")) if sdir.exists() else []
                                sp = str(found[0]) if found else None
                            sdata = script_gen.load_clip_script(sp) if sp else None
                            if sdata:
                                sdata["title"] = new_title
                                sdata["title_sub"] = new_sub or ""
                                sdata["title_main"] = new_main or ""
                                sdata["bottom_comment"] = new_ann or ""
                                sdata["cta_text"] = new_cta or ""
                                scenes = sdata.get("scenes") or []
                                if scenes:
                                    scenes[0]["start_sec"] = st_val
                                    scenes[0]["end_sec"] = en_val
                                else:
                                    sdata["scenes"] = [{"start_sec": st_val, "end_sec": en_val}]
                                new_sp = script_gen.save_clip_script(cfg, cid, sdata)
                                con.execute("UPDATE clips SET script_path=? WHERE id=?", (str(new_sp), cid))
                            out = editor.edit_clip(cfg, con, cid)
                            rebuilt = True
                        else:
                            hs_val = float(body["hook_start"]) if body.get("hook_start") is not None else None
                            he_val = float(body["hook_end"]) if body.get("hook_end") is not None else None
                            ts_val = float(body["trim_start"]) if body.get("trim_start") is not None else None
                            te_val = float(body["trim_end"]) if body.get("trim_end") is not None else None
                            he_flag = body.get("hook_enabled")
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
                                hook_enabled=bool(he_flag) if he_flag is not None else None,
                                hook_start=hs_val,
                                hook_end=he_val,
                                trim_start=ts_val,
                                trim_end=te_val,
                            )
                            rebuilt = False
                        con.commit()
                        uploader.export_video_ledger(cfg, con)
                    self._send_json({"ok": True, "id": cid, "output_path": str(out), "rebuilt": rebuilt})
                    return

                if path == "/api/action/save_script":
                    cid = int(body["id"])
                    with connect(resolve_path(cfg["paths"]["db"])) as con:
                        spath = save_clip_script_from_yaml(
                            cfg, con, cid, str(body.get("script_yaml") or ""), fields=body.get("fields")
                        )
                        con.commit()
                        uploader.export_video_ledger(cfg, con)
                    self._send_json({"ok": True, "id": cid, "script_path": str(spath)})
                    return

                if path == "/api/action/build_clip":
                    cid = int(body["id"])
                    with connect(resolve_path(cfg["paths"]["db"])) as con:
                        out = editor.edit_clip(cfg, con, cid)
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
