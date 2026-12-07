"""Daily SQLite backups to DATA_DIR/backups (online backup API, gzipped, rotated)."""

import gzip
import os
import logging
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import get_settings

log = logging.getLogger(__name__)


def backup_dir() -> Path:
    d = Path(get_settings().data_dir) / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def run_backup() -> Path:
    s = get_settings()
    stamp = datetime.now(ZoneInfo(s.timezone)).strftime("%Y%m%d-%H%M%S")
    dest = backup_dir() / f"watch-party-{stamp}.db.gz"
    with tempfile.TemporaryDirectory(dir=backup_dir()) as tmp:
        raw = Path(tmp) / "snapshot.db"
        src = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
        dst = sqlite3.connect(raw)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        chk = sqlite3.connect(raw)
        ok = chk.execute("PRAGMA integrity_check").fetchone()[0]
        chk.close()
        if ok != "ok":
            raise RuntimeError(f"integrity check failed on snapshot: {ok}")
        with open(raw, "rb") as fi, gzip.open(dest, "wb") as fo:
            shutil.copyfileobj(fi, fo)
    os.chmod(dest, 0o600)  # private regardless of the umask of whoever triggered it
    old = sorted(backup_dir().glob("watch-party-*.db.gz"))[: -s.backup_keep or None]
    for f in old:
        f.unlink(missing_ok=True)
    log.info("backup written: %s (%d removed)", dest.name, len(old))
    return dest


def seconds_until_next() -> float:
    s = get_settings()
    now = datetime.now(ZoneInfo(s.timezone))
    nxt = now.replace(hour=s.backup_hour, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()
