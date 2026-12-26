"""Online backup of the MediSlot SQLite database.

Usage:
    .venv\\Scripts\\python.exe scripts\\backup_db.py [--keep 30] [--dest backups]

Uses SQLite's online backup API, so it is safe to run while the web app and
scheduler are using the database. Each backup is integrity-checked and old
backups are pruned. Copy the backups folder to a USB drive / second disk too.
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_env():
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env")


def _resolve(value, default):
    raw = value or default
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def backup(database_path, dest_dir, keep):
    source_path = Path(database_path)
    if not source_path.is_file():
        print(f"error: database not found at {source_path}", file=sys.stderr)
        return 1

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = dest_dir / f"db-{stamp}.sqlite3"
    tmp = target.with_suffix(".sqlite3.tmp")

    source = sqlite3.connect(f"{source_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        dest = sqlite3.connect(tmp)
        try:
            source.backup(dest)
            result = dest.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                raise sqlite3.DatabaseError(f"integrity check failed: {result}")
        finally:
            dest.close()
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        source.close()

    tmp.replace(target)
    print(f"backup ok: {target} ({target.stat().st_size} bytes)")

    backups = sorted(dest_dir.glob("db-*.sqlite3"))
    for old in backups[:-keep] if keep > 0 else []:
        old.unlink(missing_ok=True)
        print(f"pruned: {old.name}")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Back up the MediSlot SQLite database.")
    parser.add_argument("--db", help="Source SQLite file (default: DATABASE_PATH or db.sqlite3)")
    parser.add_argument("--dest", help="Backup folder (default: backups)")
    parser.add_argument("--keep", type=int, default=30, help="Number of backups to keep (default: 30)")
    args = parser.parse_args()

    _load_env()
    database = _resolve(args.db or os.getenv("DATABASE_PATH") or "db.sqlite3", "db.sqlite3")
    dest = _resolve(args.dest or "backups", "backups")
    return backup(database, dest, args.keep)


if __name__ == "__main__":
    sys.exit(main())
