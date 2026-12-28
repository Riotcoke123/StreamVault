"""StreamVault accounts, stored in an SQLite database (data/streamvault.db).

Each person signs in with their own account. Everything they add (streamers, live recordings,
downloads, archive items) is owned by them: other users can't see, stop, change or delete it.
Admins see and manage everything, can hand a streamer to another user, and manage accounts.

Passwords are stored as salted hashes (werkzeug / scrypt), never in plain text.
The first admin is created on the server:  python streamvault.py add-user NAME --admin

Tables
    users(name TEXT PRIMARY KEY COLLATE NOCASE, hash, admin, created, last_login, session_version,
          avatar, avatar_at)                         -- avatar: file name in data/avatars/
    meta(key TEXT PRIMARY KEY, value TEXT)          -- allow_signup, schema_version
    activity(id INTEGER PRIMARY KEY, t, user, kind, msg, ip)   -- the admin Activity log
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash

from .textclean import strip_emoji

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD = 8
SCHEMA_VERSION = 1
_DUMMY_HASH = generate_password_hash("not-a-real-password")


class UserError(ValueError):
    pass


class UserStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=30, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    name            TEXT PRIMARY KEY COLLATE NOCASE,
                    hash            TEXT    NOT NULL,
                    admin           INTEGER NOT NULL DEFAULT 0,
                    created         REAL    NOT NULL,
                    last_login      REAL,
                    session_version INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS activity (
                    id   INTEGER PRIMARY KEY AUTOINCREMENT,
                    t    REAL NOT NULL,
                    user TEXT,
                    kind TEXT NOT NULL,
                    msg  TEXT NOT NULL,
                    ip   TEXT
                );
                CREATE INDEX IF NOT EXISTS activity_t ON activity(t);
            """)
            cols = {r["name"] for r in self._db.execute("PRAGMA table_info(users)")}
            for col, typ in (("avatar", "TEXT"), ("avatar_at", "REAL")):   # profile photos (added later)
                if col not in cols:
                    self._db.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
            self._db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                             (str(SCHEMA_VERSION),))
            self._db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('allow_signup', '1')")
        try:
            path.chmod(0o600)
        except OSError:
            pass

    # ---------- helpers ----------
    @staticmethod
    def _rec(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["admin"] = bool(d["admin"])
        return d

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _write(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def _admin_count(self) -> int:
        return self._one("SELECT COUNT(*) FROM users WHERE admin = 1")[0]

    # ---------- settings ----------
    @property
    def allow_signup(self) -> bool:
        row = self._one("SELECT value FROM meta WHERE key = 'allow_signup'")
        return (row["value"] if row else "1") == "1"

    def set_allow_signup(self, on: bool) -> None:
        self._write("INSERT INTO meta(key, value) VALUES ('allow_signup', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value", ("1" if on else "0",))

    # ---------- queries ----------
    def get(self, name: str | None) -> dict | None:
        if not name:
            return None
        return self._rec(self._one("SELECT * FROM users WHERE name = ?", (str(name),)))

    def has_admin(self) -> bool:
        return self._admin_count() > 0

    def first_admin(self) -> str | None:
        row = self._one("SELECT name FROM users WHERE admin = 1 ORDER BY created LIMIT 1")
        return row["name"] if row else None

    def count(self) -> int:
        return self._one("SELECT COUNT(*) FROM users")[0]

    def public_list(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT name, admin, created, last_login, avatar, avatar_at FROM users ORDER BY name COLLATE NOCASE").fetchall()
        return [{"name": r["name"], "admin": bool(r["admin"]), "created": r["created"],
                 "last_login": r["last_login"], "avatar": r["avatar"] or "", "avatar_at": r["avatar_at"] or 0}
                for r in rows]

    def set_avatar(self, name: str, filename: str | None) -> None:
        n = self._write("UPDATE users SET avatar = ?, avatar_at = ? WHERE name = ?",
                        (filename or None, time.time() if filename else None, str(name)))
        if not n:
            raise UserError("No such user")

    # ---------- changes ----------
    def create(self, name: str, password: str, admin: bool = False) -> dict:
        name = str(name or "").strip()
        if not USERNAME_RE.match(name):
            raise UserError("Usernames are 3-32 letters, numbers, dots, dashes or underscores")
        if len(password or "") < MIN_PASSWORD:
            raise UserError(f"Passwords need at least {MIN_PASSWORD} characters")
        try:
            self._write("INSERT INTO users(name, hash, admin, created) VALUES (?, ?, ?, ?)",
                        (name, generate_password_hash(password), 1 if admin else 0, time.time()))
        except sqlite3.IntegrityError:
            raise UserError("That username is taken") from None
        return self.get(name)

    def check(self, name: str, password: str) -> dict | None:
        u = self.get(name)
        if not u:
            check_password_hash(_DUMMY_HASH, password or "")   # same timing whether or not the user exists
            return None
        if not check_password_hash(u["hash"], password or ""):
            return None
        self._write("UPDATE users SET last_login = ? WHERE name = ?", (time.time(), u["name"]))
        return u

    def set_password(self, name: str, password: str) -> None:
        if len(password or "") < MIN_PASSWORD:
            raise UserError(f"Passwords need at least {MIN_PASSWORD} characters")
        n = self._write("UPDATE users SET hash = ?, session_version = session_version + 1 WHERE name = ?",
                        (generate_password_hash(password), str(name)))   # also signs out their other sessions
        if not n:
            raise UserError("No such user")

    def set_admin(self, name: str, admin: bool) -> None:
        with self._lock:
            u = self.get(name)
            if not u:
                raise UserError("No such user")
            if not admin and u["admin"] and self._admin_count() <= 1:
                raise UserError("There has to be at least one admin")
            self._write("UPDATE users SET admin = ? WHERE name = ?", (1 if admin else 0, u["name"]))

    def delete(self, name: str) -> None:
        with self._lock:
            u = self.get(name)
            if not u:
                raise UserError("No such user")
            if u["admin"] and self._admin_count() <= 1:
                raise UserError("You can't delete the last admin")
            self._write("DELETE FROM users WHERE name = ?", (u["name"],))

    # ---------- activity log ----------
    KEEP_ACTIVITY = 50000          # oldest entries beyond this are trimmed

    def log(self, kind: str, msg: str, user: str | None = None, ip: str | None = None) -> None:
        try:
            with self._lock:
                cur = self._db.execute("INSERT INTO activity(t, user, kind, msg, ip) VALUES (?, ?, ?, ?, ?)",
                                       (time.time(), user, kind, str(msg)[:2000], ip))
                if cur.lastrowid and cur.lastrowid % 1000 == 0:
                    self._db.execute("DELETE FROM activity WHERE id <= ?", (cur.lastrowid - self.KEEP_ACTIVITY,))
        except sqlite3.Error:
            pass                    # the log must never break the app

    def activity(self, limit: int = 300, q: str = "", kind: str = "", before: float | None = None) -> list[dict]:
        sql, args = "SELECT t, user, kind, msg, ip FROM activity WHERE 1=1", []
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        if q:
            sql += " AND (msg LIKE ? OR user LIKE ? OR ip LIKE ?)"
            args += [f"%{q}%"] * 3
        if before:
            sql += " AND t < ?"
            args.append(before)
        sql += " ORDER BY t DESC, id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 2000)))
        with self._lock:
            rows = [dict(r) for r in self._db.execute(sql, args).fetchall()]
        for r in rows:                  # older entries were saved with emoji in them
            r["msg"] = strip_emoji(r.get("msg") or "")
        return rows

    def close(self) -> None:
        with self._lock:
            self._db.close()
