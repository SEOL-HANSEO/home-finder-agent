"""Bound expensive requests on the single-instance deployment."""
from contextlib import closing
import hashlib
import ipaddress
import os
import time

from flask import abort, current_app, request, session


def client_ip():
    """Return the client IP, honoring Render's rightmost X-Forwarded-For hop."""
    address = request.remote_addr or "unknown"
    if os.getenv("RENDER", "").lower() == "true":
        forwarded = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
        try:
            address = str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return address


def check_rate_limit(kind, *, per_session, total, window=60, actor_key=None):
    now = time.time()
    bucket_actor = (
        hashlib.sha256(actor_key.encode("utf-8")).hexdigest()
        if actor_key is not None
        else session.sid
    )
    interface = current_app.session_interface
    with closing(interface.db(current_app)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS request_limits (kind TEXT NOT NULL, sid TEXT NOT NULL, created REAL NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_request_limits_kind_created ON request_limits(kind, created)")
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM request_limits WHERE created <= ?", (now - window,))
        all_count, session_count = db.execute(
            "SELECT count(*), count(CASE WHEN sid = ? THEN 1 END) FROM request_limits WHERE kind = ?",
            (bucket_actor, kind),
        ).fetchone()
        if all_count >= total or session_count >= per_session:
            db.commit()
            abort(429, "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.")
        db.execute("INSERT INTO request_limits (kind, sid, created) VALUES (?, ?, ?)", (kind, bucket_actor, now))
        db.commit()
