"""SQLite storage for users and sessions."""

import os
import sqlite3
import threading
import time
from contextlib import contextmanager

DATA_DIR = os.environ.get("DATA_DIR", "./data")
DB_PATH = os.path.join(DATA_DIR, "app.db")

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    provider TEXT NOT NULL DEFAULT 'openai',
    openai_key_enc TEXT,      -- the chosen provider's key (column predates DeepSeek support)
    openai_key_hint TEXT,
    share_link TEXT,
    knowledge_subfolder TEXT NOT NULL DEFAULT 'knowledge',
    bot_enabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at REAL NOT NULL
);
"""


def init():
    os.makedirs(DATA_DIR, exist_ok=True)
    with connect() as c:
        c.executescript(SCHEMA)
        # Databases created before provider choice existed lack the column.
        cols = {row[1] for row in c.execute("PRAGMA table_info(users)")}
        if "provider" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN provider TEXT NOT NULL DEFAULT 'openai'")


@contextmanager
def connect():
    # One short-lived connection per call; the lock serialises access so bot
    # threads and request handlers never trip over "database is locked".
    with _lock:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def user_by_id(user_id):
    with connect() as c:
        return c.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def user_by_name(username):
    with connect() as c:
        return c.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def list_users():
    with connect() as c:
        return c.execute("SELECT * FROM users ORDER BY id").fetchall()


def create_user(username, password_hash, role="user"):
    with connect() as c:
        cur = c.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
            (username, password_hash, role, time.time()),
        )
        return cur.lastrowid


# Column names are interpolated into SQL, so only these may be updated.
_UPDATABLE = {
    "password_hash", "role", "active", "provider", "openai_key_enc", "openai_key_hint",
    "share_link", "knowledge_subfolder", "bot_enabled",
}


def update_user(user_id, **fields):
    if not fields:
        return
    if not set(fields) <= _UPDATABLE:
        raise ValueError(f"Cannot update fields: {set(fields) - _UPDATABLE}")
    cols = ", ".join(f"{k} = ?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE users SET {cols} WHERE id = ?", (*fields.values(), user_id))


def delete_user(user_id):
    with connect() as c:
        c.execute("DELETE FROM users WHERE id = ?", (user_id,))


def count_active_admins():
    with connect() as c:
        return c.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1").fetchone()[0]


# ---- sessions ----

def create_session(token_hash, user_id, ttl):
    with connect() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
        c.execute("INSERT INTO sessions VALUES (?, ?, ?)", (token_hash, user_id, time.time() + ttl))


def session_user(token_hash):
    with connect() as c:
        return c.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ?",
            (token_hash, time.time()),
        ).fetchone()


def delete_session(token_hash):
    with connect() as c:
        c.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def delete_user_sessions(user_id, keep_hash=None):
    with connect() as c:
        c.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep_hash or ""))
