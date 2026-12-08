"""Opaque browser cookies backed by a local server-side session store."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import re
import secrets
import sqlite3
import threading
import time

from flask.sessions import SessionInterface, SessionMixin


class ServerSession(dict, SessionMixin):
    def __init__(self, data=None, sid=None, new=False):
        super().__init__(data or {})
        self.sid = sid or secrets.token_urlsafe(32)
        self.new = new
        self.old_sid = None
        self._dirty_keys = set()
        self._deleted_keys = set()
        self._cleared = False

    def __setitem__(self, key, value):
        self._dirty_keys.add(key)
        self._deleted_keys.discard(key)
        return super().__setitem__(key, value)

    def __delitem__(self, key):
        self._dirty_keys.discard(key)
        self._deleted_keys.add(key)
        return super().__delitem__(key)

    def pop(self, key, *args):
        if key in self:
            self._dirty_keys.discard(key)
            self._deleted_keys.add(key)
        return super().pop(key, *args)

    def setdefault(self, key, default=None):
        if key not in self:
            self._dirty_keys.add(key)
            self._deleted_keys.discard(key)
        return super().setdefault(key, default)

    def update(self, *args, **kwargs):
        incoming = dict(*args, **kwargs)
        for key in incoming:
            self._dirty_keys.add(key)
            self._deleted_keys.discard(key)
        return super().update(incoming)

    def clear(self):
        self._cleared = True
        self._dirty_keys.clear()
        self._deleted_keys.clear()
        return super().clear()

    def rotate(self):
        self.old_sid = self.sid
        self.sid = secrets.token_urlsafe(32)
        self.new = True


class SQLiteSessionInterface(SessionInterface):
    def __init__(self):
        self._init_lock = threading.Lock()
        self._initialized_paths = set()
        self._last_cleanup = {}

    def db(self, app):
        app_path = Path(app.instance_path)
        db_path = app_path / "sessions.sqlite3"
        key = str(db_path)
        needs_init = key not in self._initialized_paths or not db_path.exists()
        if needs_init:
            with self._init_lock:
                if key not in self._initialized_paths or not db_path.exists():
                    app_path.mkdir(mode=0o700, parents=True, exist_ok=True)
                    os.chmod(app_path, 0o700)
                    fd = os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)
                    os.close(fd)
                    os.chmod(db_path, 0o600)
                    db = sqlite3.connect(db_path, timeout=10)
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute("PRAGMA synchronous=NORMAL")
                    db.execute("PRAGMA busy_timeout=10000")
                    db.execute("CREATE TABLE IF NOT EXISTS sessions (sid TEXT PRIMARY KEY, data TEXT NOT NULL, expires REAL NOT NULL)")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires)")
                    db.commit()
                    self._initialized_paths.add(key)
                    return db
        db = sqlite3.connect(db_path, timeout=10)
        db.execute("PRAGMA busy_timeout=10000")
        return db

    def open_session(self, app, request):
        sid = request.cookies.get(self.get_cookie_name(app), "")
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", sid):
            with closing(self.db(app)) as db, db:
                row = db.execute("SELECT data FROM sessions WHERE sid=? AND expires>?", (sid, datetime.now(timezone.utc).timestamp())).fetchone()
            if row:
                try:
                    return ServerSession(json.loads(row[0]), sid=sid)
                except (ValueError, TypeError):
                    pass
        return ServerSession(new=True)

    def save_session(self, app, session, response):
        name = self.get_cookie_name(app)
        now_ts = datetime.now(timezone.utc).timestamp()
        cleanup_key = str(Path(app.instance_path) / "sessions.sqlite3")
        should_cleanup = False
        now_mono = time.monotonic()
        with self._init_lock:
            if now_mono - self._last_cleanup.get(cleanup_key, 0.0) >= 60.0:
                self._last_cleanup[cleanup_key] = now_mono
                should_cleanup = True
        with closing(self.db(app)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if should_cleanup:
                try:
                    db.execute("DELETE FROM demo_favorites WHERE sid IN (SELECT sid FROM sessions WHERE expires <= ?)", (now_ts,))
                except sqlite3.OperationalError:
                    pass
                db.execute("DELETE FROM sessions WHERE expires <= ?", (now_ts,))
            if session.old_sid:
                db.execute("DELETE FROM sessions WHERE sid=?", (session.old_sid,))
                try:
                    db.execute("DELETE FROM demo_favorites WHERE sid=?", (session.old_sid,))
                except sqlite3.OperationalError:
                    pass
            if not session:
                db.execute("DELETE FROM sessions WHERE sid=?", (session.sid,))
                try:
                    db.execute("DELETE FROM demo_favorites WHERE sid=?", (session.sid,))
                except sqlite3.OperationalError:
                    pass
                response.delete_cookie(name, path=self.get_cookie_path(app), secure=self.get_cookie_secure(app), httponly=True, samesite="Lax")
                return
            expires = datetime.now(timezone.utc) + timedelta(hours=8)
            values = (json.dumps(dict(session)), expires.timestamp(), session.sid)
            if session.new:
                db.execute("INSERT INTO sessions (data, expires, sid) VALUES (?, ?, ?)", values)
            else:
                existing_row = db.execute("SELECT data FROM sessions WHERE sid=?", (session.sid,)).fetchone()
                if not existing_row:
                    # SID was already rotated or deleted by a concurrent request; do not wipe the browser's newer cookie.
                    return
                try:
                    existing_data = json.loads(existing_row[0])
                except (ValueError, TypeError):
                    existing_data = {}
                if not isinstance(existing_data, dict):
                    existing_data = {}
                if session._cleared:
                    merged = dict(session)
                else:
                    merged = dict(existing_data)
                    for key in session._deleted_keys:
                        merged.pop(key, None)
                    for key in session._dirty_keys:
                        if key in session:
                            merged[key] = session[key]
                db_ver = existing_data.get("token_version", 0)
                mem_ver = merged.get("token_version", 0)
                if isinstance(db_ver, int) and isinstance(mem_ver, int) and db_ver > mem_ver:
                    for key in ("access_token", "refresh_token", "token_version"):
                        if key in existing_data:
                            merged[key] = existing_data[key]
                changed = db.execute(
                    "UPDATE sessions SET data=?, expires=? WHERE sid=?",
                    (json.dumps(merged), expires.timestamp(), session.sid),
                ).rowcount
                if not changed:
                    return
        response.set_cookie(name, session.sid, expires=expires, httponly=True, secure=self.get_cookie_secure(app), samesite="Lax", path=self.get_cookie_path(app))
