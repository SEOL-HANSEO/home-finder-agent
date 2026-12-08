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
            if should_cleanup:
                db.execute("DELETE FROM sessions WHERE expires <= ?", (now_ts,))
            if session.old_sid:
                db.execute("DELETE FROM sessions WHERE sid=?", (session.old_sid,))
            if not session:
                db.execute("DELETE FROM sessions WHERE sid=?", (session.sid,))
                response.delete_cookie(name, path=self.get_cookie_path(app), secure=self.get_cookie_secure(app), httponly=True, samesite="Lax")
                return
            expires = datetime.now(timezone.utc) + timedelta(hours=8)
            values = (json.dumps(dict(session)), expires.timestamp(), session.sid)
            if session.new:
                db.execute("INSERT INTO sessions (data, expires, sid) VALUES (?, ?, ?)", values)
            else:
                db.execute("BEGIN IMMEDIATE")
                existing_row = db.execute("SELECT data FROM sessions WHERE sid=?", (session.sid,)).fetchone()
                if not existing_row:
                    db.commit()
                    response.delete_cookie(name, path=self.get_cookie_path(app), secure=self.get_cookie_secure(app), httponly=True, samesite="Lax")
                    return
                merged = dict(session)
                try:
                    existing_data = json.loads(existing_row[0])
                except (ValueError, TypeError):
                    existing_data = {}
                if isinstance(existing_data, dict):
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
                    response.delete_cookie(name, path=self.get_cookie_path(app), secure=self.get_cookie_secure(app), httponly=True, samesite="Lax")
                    return
        response.set_cookie(name, session.sid, expires=expires, httponly=True, secure=self.get_cookie_secure(app), samesite="Lax", path=self.get_cookie_path(app))
