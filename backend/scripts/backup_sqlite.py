"""Consistent SQLite backup using SQLite's online backup API."""
from __future__ import annotations
import os
import sqlite3
from datetime import datetime
from pathlib import Path

url = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///data/tradebot.db")
prefix = "sqlite+aiosqlite:///"
if not url.startswith(prefix):
    raise SystemExit("This helper currently supports SQLite DATABASE_URL only.")
source = Path(url[len(prefix):]).expanduser().resolve()
if not source.is_file():
    raise SystemExit(f"Database file does not exist: {source}")
backup_dir = Path(os.getenv("TRADEBOT_BACKUP_DIR", str(source.parent / "backups"))).expanduser().resolve()
backup_dir.mkdir(parents=True, exist_ok=True)
destination = backup_dir / f"tradebot-{datetime.now().strftime('%Y%m%d-%H%M%S')}.sqlite3"
with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as src, sqlite3.connect(destination) as dst:
    src.backup(dst)
    result = dst.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        destination.unlink(missing_ok=True)
        raise SystemExit(f"Backup integrity check failed: {result}")
print(destination)
