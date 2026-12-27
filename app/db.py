"""SQLite storage. Schema changes are appended to MIGRATIONS (never edit a shipped one);
PRAGMA user_version records how many have run."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .config import get_settings

MIGRATIONS = [
    # 1: initial schema
    """
    CREATE TABLE users(
        id INTEGER PRIMARY KEY,
        sub TEXT UNIQUE,
        username TEXT,
        display_name TEXT NOT NULL,
        email TEXT,
        is_admin INTEGER NOT NULL DEFAULT 0,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        last_login TEXT
    );
    CREATE TABLE rounds(
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('collecting', 'ranking')),
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        ranking_at TEXT
    );
    CREATE TABLE titles(
        id INTEGER PRIMARY KEY,
        round_id INTEGER NOT NULL REFERENCES rounds(id),
        media_type TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
        tmdb_id INTEGER,
        title TEXT NOT NULL,
        year TEXT,
        overview TEXT,
        poster TEXT,
        backdrop TEXT,
        runtime INTEGER,
        seasons INTEGER,
        genres TEXT,
        in_library INTEGER NOT NULL DEFAULT 0,
        plex_url TEXT,
        status TEXT NOT NULL DEFAULT 'listed' CHECK (status IN ('listed', 'watching', 'watched', 'archived')),
        progress TEXT,
        added_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        added_at TEXT NOT NULL DEFAULT (datetime('now')),
        started_at TEXT,
        finished_at TEXT,
        checked_at TEXT
    );
    CREATE UNIQUE INDEX titles_tmdb ON titles(media_type, tmdb_id) WHERE tmdb_id IS NOT NULL;
    CREATE INDEX titles_round ON titles(round_id);
    CREATE TABLE ratings(
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title_id INTEGER NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
        score INTEGER NOT NULL CHECK (score BETWEEN 1 AND 10),
        updated_at TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (user_id, title_id)
    );
    CREATE TABLE watchers(
        title_id INTEGER NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        PRIMARY KEY (title_id, user_id)
    );
    """,
    # 2: watch groups (e.g. "Main group", "two of us on a side show"); a watching title can belong to one
    """
    CREATE TABLE watch_groups(
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE TABLE watch_group_members(
        group_id INTEGER NOT NULL REFERENCES watch_groups(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        PRIMARY KEY (group_id, user_id)
    );
    ALTER TABLE titles ADD COLUMN group_id INTEGER REFERENCES watch_groups(id) ON DELETE SET NULL;
    """,
    # 3: per-person "wait for me" / "go ahead without me" on a title
    """
    CREATE TABLE presence_flags(
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title_id INTEGER NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
        flag TEXT NOT NULL CHECK (flag IN ('need', 'skip')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (user_id, title_id)
    );
    """,
    # 4: admin settings (key/value), e.g. rank_while_collecting
    """
    CREATE TABLE settings(
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # 5: when the sign-in provider last said this person signed out (back-channel logout); older sessions end
    """
    ALTER TABLE users ADD COLUMN signed_out_at REAL;
    """,
    # 6: the provider's full name, kept beside display_name (which is the nickname when there is one)
    """
    ALTER TABLE users ADD COLUMN full_name TEXT;
    """,
]


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(get_settings().db_path, timeout=15, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    return con


@contextmanager
def tx(con: sqlite3.Connection):
    """Explicit write transaction (connections are in autocommit mode otherwise)."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def migrate() -> int:
    Path(get_settings().data_dir).mkdir(parents=True, exist_ok=True)
    con = connect()
    try:
        con.execute("PRAGMA journal_mode=WAL")
        v = con.execute("PRAGMA user_version").fetchone()[0]
        for i in range(v, len(MIGRATIONS)):
            con.executescript(f"BEGIN; {MIGRATIONS[i]}; PRAGMA user_version={i + 1}; COMMIT;")
        if not con.execute("SELECT 1 FROM rounds").fetchone():
            con.execute("INSERT INTO rounds(name, status) VALUES ('Round 1', 'collecting')")
        return len(MIGRATIONS)
    finally:
        con.close()


def get_db():
    con = connect()
    try:
        yield con
    finally:
        con.close()
