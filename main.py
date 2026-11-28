"""全体オーケストレーター。

使い方:
  python main.py run [--limit N] [--mode single|explainer|time_attack|both]
  python main.py discover
  python main.py add --url <YouTube_URL_or_ID>
  python main.py ui [--port 8765]
  python main.py init-db | auth | watch | analyze | edit | explain | time-attack | upload | stats | report | digest | status
  python main.py explain [--url <YouTube_URL>] [--limit N]
  python main.py time-attack [--url <YouTube_URL>] [--limit N]
  python main.py rank --plan <yaml_path>
  python main.py status [--publish <id_or_file> ...] [--draft <id_or_file> ...]
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from db.database import connect, init_db
from modules import analyzer, digest, editor, reporter, uploader, watcher, web_ui
from modules.config import load_settings, log, resolve_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="YouTube Shorts 自動切り抜きパイプライン")
    ap.add_argument(
        "command",
        choices=["init-db", "ui", "auth", "watch", "discover", "add", "analyze", "edit", "explain", "time-attack", "upload", "stats", "report", "digest", "rank", "status", "run"],
    )
    ap.add_argument("--limit", type=int, default=None, help="edit / explain / time-attack / run / upload で処理する最大クリップ数")
    ap.add_argument("--mode", choices=["single", "explainer", "time_attack", "both"], default=None, help="edit / run で使用する編集方式 (single=単発, explainer=解説型, time_attack=タイムアタック型, both=単発+解説)")
    ap.add_argument("--port", type=int, default=8765, help="ui サーバーのポート番号")
    ap.add_argument("--no-browser", action="store_true", help="ui 起動時にブラウザを自動で開かない")
    ap.add_argument("--plan", type=str, default=None, help="rank で使用するランキング定義YAMLのパス")
    ap.add_argument("--url", type=str, default=None, help="add で追加するYouTube動画URLまたはvideo_id")
    ap.add_argument("--publish", nargs="*", default=None, help="status で『3_公開済み(uploaded)』にするクリップIDまたはファイル名")
    ap.add_argument("--draft", nargs="*", default=None, help="status で『2_未投稿ストック(edited)』に戻すクリップIDまたはファイル名")
    ap.add_argument("--trash", nargs="*", default=None, help="status で『4_ボツ置き場(trashed)』にするクリップIDまたはファイル名")
    ap.add_argument("--reason", type=str, default=None, help="status --trash 時に記録するボツ理由")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    cfg = load_settings()
    db_path = resolve_path(cfg["paths"]["db"])
    init_db(db_path)  # 冪等
    if args.command == "init-db":
        log.info("DB 初期化済み: %s", db_path)
        return 0

    if args.command == "ui":
        web_ui.serve_ui(cfg, port=args.port, open_browser=not args.no_browser)
        return 0

    if args.command == "auth":
        token_path = uploader.test_auth(cfg)
        log.info("YouTube Data API / Analytics API 認証完了！トークンを保存しました: %s", token_path)
        return 0

    if args.command == "stats":
        with connect(db_path) as con:
            uploader.sync_status_folders(cfg, con)
            res = uploader.sync_video_stats(cfg, con)
            rep = reporter.generate_report(cfg, con, fetch_yt_details=True)
            log.info("アナリティクス同期完了: 新規紐付け=%d 本, 統計更新=%d 本 / レポート更新: %s", res["linked"], res["updated"], rep)
        return 0

    if args.command == "report":
        with connect(db_path) as con:
            rep = reporter.generate_report(cfg, con, fetch_yt_details=True, use_gemini=True)
            log.info("パフォーマンス分析レポートを作成しました: %s", rep)
        return 0

    if args.command == "status":
        with connect(db_path) as con:
            uploader.sync_status_folders(cfg, con)
            for target in (args.publish or []):
                ids = uploader.update_clip_publish_state(con, target, published=True, state="uploaded")
                log.info("公開済みに更新: %s → clip_ids=%s", target, ids)
            for target in (args.draft or []):
                ids = uploader.update_clip_publish_state(con, target, published=False, state="edited")
                log.info("未投稿ストックに更新: %s → clip_ids=%s", target, ids)
            for target in (args.trash or []):
                ids = uploader.update_clip_publish_state(con, target, published=False, state="trashed", reason=args.reason)
                log.info("ボツ置き場に更新: %s → clip_ids=%s (理由: %s)", target, ids, args.reason or "-")
            con.commit()
            ledger = uploader.export_video_ledger(cfg, con)
            log.info("フォルダ同期＆動画管理台帳を更新しました: %s", ledger)
        return 0

    if args.command == "discover":
        with connect(db_path) as con:
            log.info("== discover (海外ヒップホップ自動ネタ収集) ==")
            added = watcher.discover_hiphop_videos(cfg, con, force=True)
            con.commit()
            uploader.export_video_ledger(cfg, con)
            log.info("自動発掘完了: 新規登録 %d 本 (%s)", len(added), added)
        return 0

    if args.command == "add":
        if not args.url:
            ap.error("add コマンドには --url <YouTube_URL_or_ID> が必要です")
        with connect(db_path) as con:
            watcher.add_video_manual(cfg, con, args.url)
            con.commit()
            uploader.export_video_ledger(cfg, con)
        return 0

    if args.command == "rank":
        if not args.plan:
            ap.error("rank コマンドには --plan <yaml_path> が必要です")
        with connect(db_path) as con:
            log.info("== rank ==")
            editor.run_ranking_plan(cfg, con, Path(args.plan))
            con.commit()
            uploader.export_video_ledger(cfg, con)
        return 0

    if args.command == "explain":
        from pipelines.run_explainer import run_explainer_batch

        ex_cfg = cfg.get("explainer") or {}
        with connect(db_path) as con:
            uploader.sync_status_folders(cfg, con)
            outs = run_explainer_batch(
                cfg,
                url=args.url,
                limit=args.limit,
                whisper_model=str(ex_cfg.get("whisper_model", "base")),
                con=con,
            )
            con.commit()
            uploader.export_video_ledger(cfg, con)
            log.info("解説型ショート生成完了: %s", [str(p) for p in outs])
        return 0

    if args.command == "time-attack":
        from pipelines.run_time_attack import run_time_attack_batch

        ta_cfg = cfg.get("time_attack") or {}
        with connect(db_path) as con:
            uploader.sync_status_folders(cfg, con)
            outs = run_time_attack_batch(
                cfg,
                url=args.url,
                limit=args.limit,
                whisper_model=str(ta_cfg.get("whisper_model", "base")),
                con=con,
            )
            con.commit()
            uploader.export_video_ledger(cfg, con)
            log.info("タイムアタック型ショート生成完了: %s", [str(p) for p in outs])
        return 0

    def _run_analyze_with_autofill(c, con):
        analyzer.analyze_pending(c, con)
        con.commit()
        # 解析後も planned が 0 件なら、自動で新規ヒップホップ動画を発掘して再解析する（ネタ切れ防止）
        planned_cnt = con.execute("SELECT COUNT(*) FROM clips WHERE status='planned'").fetchone()[0]
        if planned_cnt == 0 and c.get("discovery", {}).get("enabled", False):
            log.info("編集予定(planned)が0件のため、海外ヒップホップの新規ネタを強制発掘して補充します")
            added = watcher.discover_hiphop_videos(c, con, force=True)
            con.commit()
            if added:
                analyzer.analyze_pending(c, con)
                con.commit()

    def _run_edit(c, con):
        mode = args.mode or c.get("automation", {}).get("edit_mode", "single")
        if mode in ("single", "both"):
            editor.edit_pending(c, con, limit=args.limit)
            con.commit()
        if mode in ("explainer", "both"):
            from pipelines.run_explainer import run_explainer_batch

            ex_cfg = c.get("explainer") or {}
            run_explainer_batch(
                c,
                url=None,
                limit=args.limit,
                whisper_model=str(ex_cfg.get("whisper_model", "base")),
                con=con,
            )
            con.commit()
        if mode == "time_attack":
            from pipelines.run_time_attack import run_time_attack_batch

            ta_cfg = c.get("time_attack") or {}
            run_time_attack_batch(
                c,
                url=None,
                limit=args.limit,
                whisper_model=str(ta_cfg.get("whisper_model", "base")),
                con=con,
            )
            con.commit()

    steps = {
        "watch": lambda c, con: watcher.watch(c, con),
        "analyze": _run_analyze_with_autofill,
        "edit": _run_edit,
        "upload": lambda c, con: uploader.upload_pending(c, con, limit=args.limit),
        "digest": lambda c, con: digest.run_digest(c, con),
    }
    order = list(steps) if args.command == "run" else [args.command]
    with connect(db_path) as con:
        uploader.sync_status_folders(cfg, con)
        for name in order:
            log.info("== %s ==", name)
            steps[name](cfg, con)
            con.commit()
        uploader.export_video_ledger(cfg, con)
    return 0


if __name__ == "__main__":
    sys.exit(main())
