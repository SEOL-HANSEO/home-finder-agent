"""Supabase Auth and data API calls. Tokens remain on the server."""
import json
import os
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

_env_lock = Lock()
_env_cache_key = None
_env_cache = {}


class SupabaseError(Exception):
    def __init__(self, status=None):
        self.status = status


def _env_values():
    global _env_cache_key, _env_cache
    path = Path(__file__).with_name(".env")
    try:
        stat = path.stat()
    except OSError:
        with _env_lock:
            _env_cache_key = None
            _env_cache = {}
        return {}
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _env_lock:
        if _env_cache_key == key:
            return _env_cache
    parsed = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            name, separator, value = line.partition("=")
            if separator and name and name not in parsed:
                parsed[name] = value.strip()
    except OSError:
        return {}
    with _env_lock:
        _env_cache_key = key
        _env_cache = parsed
    return parsed


def setting(name):
    value = os.getenv(name, "").strip()
    if value:
        return value
    return _env_values().get(name, "")


def call(path, *, method="GET", body=None, token=None, admin=False, prefer=None):
    url = setting("SUPABASE_URL").rstrip("/")
    key = setting("SUPABASE_SECRET_KEY" if admin else "SUPABASE_PUBLISHABLE_KEY")
    if not url.startswith("https://") or not key:
        raise SupabaseError()
    headers = {"apikey": key, "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    if prefer:
        headers["Prefer"] = prefer
    request = Request(url + path, data=json.dumps(body).encode() if body is not None else None, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            payload = response.read()
        return json.loads(payload) if payload else None
    except HTTPError as error:
        raise SupabaseError(error.code) from None
    except (URLError, OSError, ValueError):
        raise SupabaseError() from None


def get_user(token):
    return call("/auth/v1/user", token=token)


def refresh_session(refresh_token):
    return call("/auth/v1/token?grant_type=refresh_token", method="POST", body={"refresh_token": refresh_token})


def is_admin(token):
    result = call("/rest/v1/parking_admins?select=user_id&limit=1", token=token)
    return bool(result)


def is_owner(token):
    result = call("/rest/v1/parking_owner?select=user_id&limit=1", token=token)
    return bool(result)


def user_id_by_email(email):
    """Look up an exact email on the server after the caller checks owner rights."""
    matches = []
    for page in range(1, 101):
        data = call(f"/auth/v1/admin/users?page={page}&per_page=1000", admin=True)
        users = data.get("users") if isinstance(data, dict) else None
        if not isinstance(users, list):
            raise SupabaseError()
        matches.extend(u.get("id") for u in users if isinstance(u, dict) and isinstance(u.get("email"), str)
                       and u["email"].casefold() == email.casefold() and u.get("id"))
        if len(users) < 1000:
            if len(matches) > 1:
                raise SupabaseError()
            return matches[0] if matches else None
    raise SupabaseError()


def preferences(token):
    return call("/rest/v1/parking_preferences?select=location,place_type&limit=1", token=token)


def save_preferences(token, user_id, location, place_type):
    return call("/rest/v1/parking_preferences?on_conflict=user_id", method="POST", token=token,
                body={"user_id": user_id, "location": location, "place_type": place_type},
                prefer="resolution=merge-duplicates,return=minimal")


def list_all_favorites(*, select="place_key,name,area,lat,lon,created_at", token=None, admin=False, user_id=None, page_size=200, max_pages=50):
    """Read all favorites using keyset pagination on (created_at, place_key)."""
    base = f"/rest/v1/parking_favorites?select={select}&order=created_at.desc,place_key.desc&limit={page_size}"
    if user_id is not None:
        base += f"&user_id=eq.{user_id}"
    call_kwargs = {"admin": True} if admin else {"token": token}
    items = []
    seen = set()
    cursor = None
    for _ in range(max_pages):
        query = base
        if cursor is not None:
            q_created = quote(str(cursor[0]), safe="")
            q_key = quote(str(cursor[1]), safe="")
            query += f"&or=(created_at.lt.{q_created},and(created_at.eq.{q_created},place_key.lt.{q_key}))"
        rows = call(query, **call_kwargs)
        if not isinstance(rows, list) or len(rows) > page_size:
            raise SupabaseError()
        for row in rows:
            if not isinstance(row, dict):
                raise SupabaseError()
            key = row.get("place_key")
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            items.append(row)
        if len(rows) < page_size:
            return items
        last = rows[-1]
        last_created, last_key = last.get("created_at"), last.get("place_key")
        if not isinstance(last_created, str) or not last_created or not isinstance(last_key, str) or not last_key:
            raise SupabaseError()
        next_cursor = (last_created, last_key)
        if cursor is not None and next_cursor >= cursor:
            raise SupabaseError()
        cursor = next_cursor
    q_created = quote(str(cursor[0]), safe="")
    q_key = quote(str(cursor[1]), safe="")
    probe = f"/rest/v1/parking_favorites?select=place_key&order=created_at.desc,place_key.desc&limit=1"
    if user_id is not None:
        probe += f"&user_id=eq.{user_id}"
    probe += f"&or=(created_at.lt.{q_created},and(created_at.eq.{q_created},place_key.lt.{q_key}))"
    more = call(probe, **call_kwargs)
    if not isinstance(more, list):
        raise SupabaseError()
    if more:
        raise SupabaseError()
    return items


def record(user_id, action, outcome, count=0, calls=0):
    try:
        call("/rest/v1/parking_audit", method="POST", admin=True,
             body={"actor_alias": str(user_id)[:8] if user_id else "guest",
                   "action": action, "outcome": outcome, "result_count": count, "provider_calls": calls},
             prefer="return=minimal")
        return True
    except SupabaseError:
        from flask import current_app
        current_app.logger.warning("활동 기록 저장에 실패했습니다.")
        return False
