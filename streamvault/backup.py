"""Safety copies of your data, made every time StreamVault starts (and so after every update).

What's copied: config.yaml (streamers, settings), data/archive.json (the Archive list: every
recording, clip and download with its info and links), data/streamvault.db (accounts and the
Activity log) and data/vod-archive.txt. The video files themselves are never touched by updates,
so they aren't copied (that would double the disk space).

Copies go to data/backups/<date-time>/ and the newest KEEP are kept.
To restore one: stop StreamVault, copy the files back over the ones in data/ (and config.yaml),
then start it again.
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
import time
from pathlib import Path

log = logging.getLogger("streamvault.backup")
KEEP = 20


def snapshot(config_path: Path, data_dir: Path, keep: int = KEEP) -> Path | None:
    root = data_dir / "backups"
    dest = root / time.strftime("%Y-%m-%d_%H-%M-%S")
    try:
        dest.mkdir(parents=True, exist_ok=True)
        copied = 0
        for src in (config_path, data_dir / "archive.json", data_dir / "vod-archive.txt"):
            if src.is_file() and src.stat().st_size:
                shutil.copy2(src, dest / src.name)
                copied += 1
        db = data_dir / "streamvault.db"
        if db.is_file():                          # sqlite's own backup: safe even while it's in use
            with sqlite3.connect(str(db)) as s, sqlite3.connect(str(dest / db.name)) as d:
                s.backup(d)
            copied += 1
        if not copied:
            dest.rmdir()
            return None
        try:
            for f in dest.iterdir():
                f.chmod(0o600)                    # accounts are in here
        except OSError:
            pass
        old = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
        for p in old[:-keep]:
            shutil.rmtree(p, ignore_errors=True)
        log.info("backed up your archive, accounts and activity to %s", dest)
        return dest
    except Exception as e:                        # noqa: BLE001 - a backup problem must never stop the app
        log.warning("couldn't make the startup backup: %s", e)
        return None
