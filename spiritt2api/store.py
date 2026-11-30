from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from cryptography.fernet import Fernet


class Store:
    """Single-host encrypted account store; no credentials are returned by public()."""

    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.cipher = Fernet(self.key_file("encryption.key", Fernet.generate_key))
        self.api_key = self.key_file("api.key", lambda: ("sk-spiritt-" + secrets.token_urlsafe(32)).encode()).decode()
        self.admin_key = self.key_file("admin.key", lambda: secrets.token_urlsafe(36).encode()).decode()
        self.db = sqlite3.connect(self.directory / "pool.sqlite3", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS accounts (
            id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, state TEXT NOT NULL,
            device_id TEXT NOT NULL UNIQUE, created REAL NOT NULL, updated REAL NOT NULL,
            secret BLOB NOT NULL, successes INTEGER DEFAULT 0, failures INTEGER DEFAULT 0,
            cooldown REAL DEFAULT 0, enabled INTEGER DEFAULT 1
          );
          CREATE TABLE IF NOT EXISTS files (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, mime TEXT NOT NULL, size INTEGER NOT NULL,
            created REAL NOT NULL, body BLOB NOT NULL
          );
          CREATE TABLE IF NOT EXISTS account_health (
            account_id TEXT PRIMARY KEY, label TEXT DEFAULT '', last_used REAL DEFAULT 0,
            last_checked REAL DEFAULT 0, last_refreshed REAL DEFAULT 0, next_check REAL DEFAULT 0,
            refresh_count INTEGER DEFAULT 0, error_count INTEGER DEFAULT 0,
            last_error TEXT DEFAULT '', balance_json TEXT, balance_checked REAL DEFAULT 0
          );
          CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY, ts REAL NOT NULL, account_id TEXT, kind TEXT,
            status INTEGER, code TEXT, duration REAL
          );
        """)
        self.db.commit()

    def key_file(self, name, factory):
        path = self.directory / name
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as stream:
                stream.write(factory())
        value = path.read_bytes().strip()
        if not value:
            raise RuntimeError(f"Empty key file: {path}")
        return value

    def ensure_account(self, email: str):
        email = email.strip().lower()
        if "@" not in email:
            raise ValueError("Invalid email")
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM accounts WHERE email=?", (email,)).fetchone()
            if row:
                return self.public(row)
            account_id, device_id = str(uuid.uuid4()), str(uuid.uuid4())
            # These are honest, persistent client identifiers, not anti-fraud evasion.
            secret = {"cookies": [], "device": {"id": device_id, "locale": "en-US",
                      "timezone": "Europe/Moscow", "viewport": {"width": 1360, "height": 900}}}
            now = time.time()
            self.db.execute("INSERT INTO accounts(id,email,state,device_id,created,updated,secret) "
                            "VALUES(?,?,?,?,?,?,?)", (account_id, email, "pending", device_id, now, now,
                            self.cipher.encrypt(json.dumps(secret).encode())))
        return self.account(account_id)

    @staticmethod
    def public(row):
        if row is None:
            return None
        data = dict(row)
        data.pop("secret", None)
        data["enabled"] = bool(data["enabled"])
        return data

    def account(self, account_id):
        with self.lock:
            return self.public(self.db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone())

    def accounts(self):
        with self.lock:
            return [self.public(row) for row in self.db.execute("SELECT * FROM accounts ORDER BY created")]

    def health(self, account_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM account_health WHERE account_id=?", (account_id,)).fetchone()
        result = dict(row) if row else {"account_id": account_id, "label": "", "last_used": 0,
            "last_checked": 0, "last_refreshed": 0, "next_check": 0, "refresh_count": 0,
            "error_count": 0, "last_error": "", "balance_json": None, "balance_checked": 0}
        result["balance"] = json.loads(result.pop("balance_json")) if result.get("balance_json") else None
        return result

    def set_health(self, account_id, **values):
        allowed = {"label", "last_used", "last_checked", "last_refreshed", "next_check", "refresh_count",
                   "error_count", "last_error", "balance_json", "balance_checked"}
        if set(values) - allowed:
            raise ValueError("Unknown health field")
        with self.lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO account_health(account_id) VALUES(?)", (account_id,))
            if values:
                self.db.execute("UPDATE account_health SET " + ",".join(k + "=?" for k in values) +
                                " WHERE account_id=?", (*values.values(), account_id))

    def patch_account(self, account_id, **values):
        if set(values) - {"state", "enabled", "cooldown"}:
            raise ValueError("Unknown account field")
        with self.lock, self.db:
            if not self.account(account_id):
                raise KeyError(account_id)
            if values:
                self.db.execute("UPDATE accounts SET " + ",".join(k + "=?" for k in values) +
                                ",updated=? WHERE id=?", (*values.values(), time.time(), account_id))

    def delete_account(self, account_id):
        with self.lock, self.db:
            self.db.execute("DELETE FROM account_health WHERE account_id=?", (account_id,))
            self.db.execute("DELETE FROM accounts WHERE id=?", (account_id,))

    def setting(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, json.dumps(value)))

    def event(self, account_id, kind, status, code="", duration=0):
        # No prompts, answers, Cookie headers, or upstream response bodies are logged.
        with self.lock, self.db:
            self.db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?)", (str(uuid.uuid4()), time.time(),
                            account_id, kind, status, code[:80], duration))
            self.db.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY ts DESC LIMIT 10000)")

    def events(self, limit=100):
        with self.lock:
            return [dict(row) for row in self.db.execute("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,))]

    def secret(self, account_id):
        with self.lock:
            row = self.db.execute("SELECT secret FROM accounts WHERE id=?", (account_id,)).fetchone()
            if not row:
                raise KeyError(account_id)
            return json.loads(self.cipher.decrypt(row[0]))

    def save_secret(self, account_id, values, state=None):
        with self.lock, self.db:
            current = self.secret(account_id)
            current.update(values)
            self.db.execute("UPDATE accounts SET secret=?,updated=? WHERE id=?",
                            (self.cipher.encrypt(json.dumps(current).encode()), time.time(), account_id))
            if state:
                self.db.execute("UPDATE accounts SET state=? WHERE id=?", (state, account_id))

    def outcome(self, account_id, status):
        with self.lock, self.db:
            if status == 200:
                self.db.execute("UPDATE accounts SET successes=successes+1 WHERE id=?", (account_id,))
            else:
                state = "expired" if status == 401 else "blocked" if status == 403 else None
                self.db.execute("UPDATE accounts SET failures=failures+1,cooldown=? WHERE id=?",
                                (time.time() + (60 if status in (402, 429) else 5), account_id))
                if state:
                    self.db.execute("UPDATE accounts SET state=? WHERE id=?", (state, account_id))

    def put_file(self, name, mime, body):
        file_id = "file-" + uuid.uuid4().hex
        with self.lock, self.db:
            self.db.execute("INSERT INTO files VALUES(?,?,?,?,?,?)", (file_id, Path(name).name, mime,
                            len(body), time.time(), self.cipher.encrypt(body)))
        return self.file(file_id, include_body=False)

    def file(self, file_id, include_body=True):
        with self.lock:
            row = self.db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None:
                raise KeyError(file_id)
            data = dict(row)
        body = data.pop("body")
        if include_body:
            data["body"] = self.cipher.decrypt(body)
        return data

    def close(self):
        self.db.close()
