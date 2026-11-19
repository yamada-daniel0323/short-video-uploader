"""全体オーケストレーター。

使い方:
  python main.py init-db | watch | analyze | edit | upload | digest | run
"""
from __future__ import annotations

import argparse
import logging
import sys

from db.database import connect, init_db
from modules import analyzer, digest, editor, uploader, watcher
from modules.config import load_settings, log, resolve_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="YouTube Shorts 自動切り抜きパイプライン")
    ap.add_argument("command", choices=["init-db", "watch", "analyze", "edit", "upload", "digest", "run"])
    ap.add_argument("--limit", type=int, default=None, help="edit で処理する最大クリップ数")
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

    steps = {
        "watch": watcher.watch,
        "analyze": lambda c, con: analyzer.analyze_pending(c, con),
        "edit": lambda c, con: editor.edit_pending(c, con, limit=args.limit),
        "upload": lambda c, con: uploader.upload_pending(c, con),
        "digest": lambda c, con: digest.run_digest(c, con),
    }
    order = list(steps) if args.command == "run" else [args.command]
    with connect(db_path) as con:
        for name in order:
            log.info("== %s ==", name)
            steps[name](cfg, con)
            con.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
