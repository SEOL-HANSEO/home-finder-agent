"""Parking search with Supabase authentication and administrator audit."""
from contextlib import closing
from email.errors import HeaderParseError
from email.headerregistry import Address
import secrets
import hashlib
import hmac
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID
from flask import Blueprint, abort, current_app, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

import ai_assistant
from nearby import LocationNotFoundError, nearby_parking
from parking_fee_alerts import fee_snapshot, matching_fee_alerts
from parking_provider import ParkingProviderError, provider_calls
from rate_limit import check_rate_limit, client_ip
import security_agent
import supabase_store as store

parking_demo = Blueprint("parking_demo", __name__)
PLACE_TYPES = {"all": "전체", "off_street": "노외 주차장", "on_street": "노상 주차장"}
ACCOUNT_LIMIT_PER_ACTOR = 30
ACCOUNT_LIMIT_TOTAL = 180
SEARCH_LIMIT_PER_SESSION = 30
SEARCH_LIMIT_TOTAL = 240
ASSISTANT_LIMIT_PER_SESSION = 10
ASSISTANT_LIMIT_TOTAL = 60
DEMO_ASSISTANT_LIMIT_PER_SESSION = 30
DEMO_ASSISTANT_LIMIT_TOTAL = 300
_refresh_guard = threading.Lock()
_refresh_locks = {}
_pres_lock = threading.Lock()
_pres_cache = {}  # instance_path -> state dict
_admin_fast_cache = {}  # (sid, token_hash) -> expires_monotonic
_admin_cache_epoch = 0
_admin_report_lock = threading.Lock()
_report_persist_cooldown = {}  # instance_path -> expires_monotonic


class ReportReviewError(Exception):
    pass


def review_activity_count(logs, draft_count, token):
    """Re-read exactly the audit rows used by the draft, not the latest window."""
    ids = [row.get("id") for row in logs]
    if any(type(value) is not int or value <= 0 for value in ids) or len(set(ids)) != len(ids):
        raise ReportReviewError("검토 실패 단계: 활동 기록의 식별자를 확인할 수 없습니다.")
    try:
        rows = store.call("/rest/v1/parking_audit?select=id&id=in.(" + ",".join(map(str, ids)) + ")", token=token) if ids else []
    except store.SupabaseError:
        raise ReportReviewError("검토 실패 단계: 원본 활동 기록을 다시 읽지 못했습니다.") from None
    actual = len(rows)
    if actual != draft_count:
        raise ReportReviewError(f"검토 실패 단계: 활동 기록 건수 초안 {draft_count}건, 원본 재계산 {actual}건.")
    return actual


def review_report_claims(draft_text, stats):
    """Reject reports that explicitly misstate verified Python counts."""
    num = r"(\d{1,3}(?:,\d{3})+|\d+)"
    checks = (
        ("활동 기록", stats.get("activity_records"), rf"(?<!최대\s)활동(?:\s*기록)?([^\d\n]{{0,12}}){num}\s*[건회](?!\s*(?:중|까지|이내|상한))"),
        ("검색 성공", stats.get("search_success"), rf"(?:검색\s*)?성공([^\d\n]{{0,12}}){num}\s*[건회]"),
        ("검색 실패", stats.get("search_failure"), rf"(?:검색\s*)?실패([^\d\n]{{0,12}}){num}\s*[건회]"),
        ("보안 분석", stats.get("security_reports"), rf"(?<!최대\s)보안\s*(?:분석|기록|경고|리포트)(?:\s*기록)?([^\d\n]{{0,12}}){num}\s*[건회](?!\s*(?:중|까지|이내|상한))"),
    )
    for label, expected, pattern in checks:
        if expected is None:
            continue
        for match in re.finditer(pattern, draft_text):
            between = match.group(1)
            if re.search(r"(?:최대|상한|한도)\s*$", between):
                continue
            if label == "보안 분석" and re.search(r"(?:높음|차단|안전|위험)", between):
                continue
            claimed = int(match.group(2).replace(",", ""))
            if (
                label == "보안 분석"
                and match.group(0).startswith("보안 기록")
                and between.strip() == ""
                and match.group(0).endswith("건")
                and claimed == stats.get("security_limit", 50)
                and re.match(r"\s*[을를]\s*사용", draft_text[match.end():])
            ):
                continue
            if claimed != expected:
                raise ReportReviewError(f"검토 실패 단계: 보고서의 {label} 수치({claimed}건)가 원본 집계({expected}건)와 다릅니다.")


def place_serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="parking-favorite")


def favorite_token(place):
    return place_serializer().dumps({key: place[key] for key in ("name", "area", "lat", "lon")})


def favorite_place(token):
    try:
        place = place_serializer().loads(token, max_age=3600)
        if (not isinstance(place, dict) or not isinstance(place.get("name"), str)
                or not 1 <= len(place["name"]) <= 200 or not isinstance(place.get("area"), str)
                or not 1 <= len(place["area"]) <= 300 or not isinstance(place.get("lat"), (int, float))
                or not isinstance(place.get("lon"), (int, float))
                or not 33 <= place["lat"] <= 39 or not 124 <= place["lon"] <= 132):
            raise ValueError()
        return place
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        abort(400, "검색 결과가 만료됐습니다. 다시 검색해 주세요.")


def favorite_key(place):
    return hashlib.sha256(json.dumps([place["name"], place["area"], place["lat"], place["lon"]], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def add_favorite(user, token, place):
    key = favorite_key(place)
    inserted = store.call("/rest/v1/parking_favorites?on_conflict=user_id,place_key&select=place_key", method="POST", token=token,
                          body={"user_id": user["id"], "place_key": key, **place},
                          prefer="resolution=ignore-duplicates,return=representation")
    if (not isinstance(inserted, list) or len(inserted) > 1 or
            (inserted and (not isinstance(inserted[0], dict) or inserted[0].get("place_key") != key))):
        raise store.SupabaseError()
    return {"place_key": key, "result": "added" if inserted else "already_saved"}


def favorite_feedback(place, outcome):
    if outcome["result"] == "limit_reached":
        return {
            "place_key": outcome["place_key"],
            "place_name": place["name"],
            "result": "limit_reached",
            "result_label": f"체험 한도({DEMO_MAX_FAVORITES}곳)에 도달했어요",
            "next_action": "기존 즐겨찾기 삭제 후 다시 저장",
            "choice_mode": "모의 선택",
            "message": f"테스트 모드 즐겨찾기는 최대 {DEMO_MAX_FAVORITES}곳까지 저장할 수 있어요. 기존 항목을 삭제한 뒤 다시 추가해 주세요.",
        }
    added = outcome["result"] == "added"
    return {"place_key": outcome["place_key"], "place_name": place["name"], "result": outcome["result"],
            "result_label": "새로 찜했어요" if added else "이미 찜한 주차장이에요",
            "next_action": "즐겨찾기 목록 열기" if added else "기존 항목 찾아 표시",
            "choice_mode": "" if ai_assistant.configured() else "모의 선택",
            "message": f"{place['name']}을(를) 즐겨찾기에 추가했어요." if added else f"{place['name']}은(는) 이미 즐겨찾기에 있어요."}


def clear_login(user):
    store.record(user["id"] if user else None, "logout", "success")
    history, search = session.get("assistant_history", []), session.get("search_view")
    session.clear()
    session.rotate()
    form_token()
    if history:
        session["assistant_history"] = history
    if search:
        session["search_view"] = search


def set_administrator(actor, token, target, grant):
    if not store.is_admin(token) or not store.is_owner(token):
        abort(403)
    try:
        target = str(UUID(target.strip()))
    except (ValueError, AttributeError):
        abort(400, "올바른 사용자 ID를 입력해 주세요.")
    if not grant and target == actor["id"]:
        abort(400, "최고 관리자 본인의 권한은 해제할 수 없습니다.")
    if grant:
        store.call("/rest/v1/parking_admins?on_conflict=user_id", method="POST", token=token,
                   body={"user_id": target}, prefer="resolution=ignore-duplicates,return=minimal")
    else:
        store.call("/rest/v1/parking_admins?user_id=eq." + target, method="DELETE", token=token, prefer="return=minimal")
    global _admin_cache_epoch
    with _pres_lock:
        _admin_cache_epoch += 1
        _admin_fast_cache.clear()


def select_place(items, number=0, name="", default_first=False):
    if name:
        normalized = "".join(name.split()).casefold()
        matches = [p for p in items if normalized in "".join(p.get("name", "").split()).casefold()]
        return matches[0] if len(matches) == 1 else None
    if number:
        return items[number - 1] if 1 <= number <= len(items) else None
    return items[0] if items and (default_first or len(items) == 1) else None


def explicit_removal_reference(message, number, name):
    """Avoid deleting a guessed favorite when the user did not identify it."""
    compact = "".join(message.split()).casefold()
    if re.search(r"(하지마|하지말|하지않|말아|말고)", compact):
        return False
    if name and "".join(name.split()).casefold() in compact:
        return True
    if number and (compact == str(number) or re.search(rf"(?<!\d){number}\s*번", message) or
                   (number == 1 and re.search(r"첫\s*번|첫째", message)) or
                   (number == 2 and re.search(r"두\s*번|둘째", message)) or
                   (number == 3 and re.search(r"세\s*번|셋째", message))):
        return True
    return False


def search_view(location, kind, center, places):
    return {"location": location, "place_type": kind, "center": center, "places": places}


def client_search_view(view, user, *, full_access=None):
    unlocked = bool(user) if full_access is None else bool(full_access)
    places = view["places"] if unlocked else view["places"][:5]
    result = {**view, "places": []}
    for place in places:
        item = dict(place)
        if unlocked and item.get("lat") is not None and item.get("lon") is not None:
            item["favorite_token"] = favorite_token(item)
            item["favorite_key"] = favorite_key(item)
        result["places"].append(item)
    return result


DEMO_SEED_PLACE = {
    "name": "배방읍 행정복지센터 부설주차장 (체험 예시)",
    "area": "충청남도 아산시 배방읍 배방로 22",
    "lat": 36.77456,
    "lon": 127.05642,
}
DEMO_SEED_KEY = favorite_key(DEMO_SEED_PLACE)
DEMO_MAX_FAVORITES = 50


def is_demo_session(user):
    return not user and bool(session.get("demo_mode"))


def _demo_favorites_db():
    db = current_app.session_interface.db(current_app)
    db.execute("""CREATE TABLE IF NOT EXISTS demo_favorites (
        sid TEXT NOT NULL,
        place_key TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (sid, place_key)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_demo_favorites_sid_created ON demo_favorites(sid, created_at DESC)")
    return db


def _seed_demo_favorites(sid):
    seed = {
        "place_key": DEMO_SEED_KEY,
        **DEMO_SEED_PLACE,
        "created_at": "2026-11-04T00:00:00Z",
    }
    with closing(_demo_favorites_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM demo_favorites WHERE sid = ?", (sid,))
        db.execute(
            "INSERT INTO demo_favorites (sid, place_key, payload, created_at) VALUES (?, ?, ?, ?)",
            (sid, DEMO_SEED_KEY, json.dumps(seed, ensure_ascii=False), seed["created_at"]),
        )
        db.commit()


def _clear_demo_favorites(sid):
    with closing(_demo_favorites_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM demo_favorites WHERE sid = ?", (sid,))
        db.commit()


def demo_favorites():
    sid = session.sid
    with closing(_demo_favorites_db()) as db:
        rows = db.execute(
            "SELECT payload FROM demo_favorites WHERE sid = ? ORDER BY created_at DESC, place_key DESC",
            (sid,),
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def demo_add_favorite(place):
    sid = session.sid
    key = favorite_key(place)
    now_iso = datetime.now(timezone.utc).isoformat()
    entry = {"place_key": key, **place, "created_at": now_iso}
    with closing(_demo_favorites_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        exists = db.execute(
            "SELECT 1 FROM demo_favorites WHERE sid = ? AND place_key = ?",
            (sid, key),
        ).fetchone()
        if exists:
            db.commit()
            return {"place_key": key, "result": "already_saved"}
        count = db.execute("SELECT count(*) FROM demo_favorites WHERE sid = ?", (sid,)).fetchone()[0]
        if count >= DEMO_MAX_FAVORITES:
            db.commit()
            return {"place_key": key, "result": "limit_reached"}
        db.execute(
            "INSERT INTO demo_favorites (sid, place_key, payload, created_at) VALUES (?, ?, ?, ?)",
            (sid, key, json.dumps(entry, ensure_ascii=False), now_iso),
        )
        db.commit()
    return {"place_key": key, "result": "added"}


def demo_delete_favorite(key):
    sid = session.sid
    with closing(_demo_favorites_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM demo_favorites WHERE sid = ? AND place_key = ?", (sid, key))
        db.commit()


def _demo_assistant_answer(message):
    """Local rule-based assistant for Demo Mode so demo chat never touches production AI quota/DB."""
    text = message.strip()
    compact = "".join(text.split()).casefold()
    if re.search(r"(다크|어둡|어두운)", text):
        return {"action": "theme", "reply": "다크 모드로 바꿀게요.", "location": "", "place_type": "all", "theme": "dark"}
    if re.search(r"(라이트|화이트|밝은)", text):
        return {"action": "theme", "reply": "화이트 모드로 바꿀게요.", "location": "", "place_type": "all", "theme": "light"}
    if re.search(r"(찜|즐겨찾기).*(목록|보여|열어)", text):
        return {"action": "favorite_view", "reply": "즐겨찾기 목록을 열게요.", "location": "", "place_type": "all"}
    if re.search(r"(기본.*저장|기본\s*설정)", text):
        return {"action": "save_preferences", "reply": "현재 검색을 기본으로 저장할게요.", "location": "", "place_type": "all"}
    if re.search(r"(관리자|대시보드)", text) and not re.search(r"(부여|추가|해제|회수|권한)", text):
        return {"action": "navigate", "reply": "체험 관리자 대시보드로 이동할게요.", "location": "", "place_type": "all", "page": "admin"}
    if re.search(r"(로그\s*아웃|(?:체험|테스트(?:\s*모드)?)\s*종료)", text) and not re.search(r"(방법|어떻게|알려|설명|궁금|\?)", text):
        return {"action": "logout", "reply": "테스트 모드를 종료할게요.", "location": "", "place_type": "all"}
    if re.search(r"(출처|공공데이터\s*링크)", text):
        return {"action": "open_source", "reply": "데이터 출처 링크예요.", "location": "", "place_type": "all"}
    if re.search(r"지도.*(확대|크게)", text):
        return {"action": "map_zoom", "reply": "지도를 확대할게요.", "location": "", "place_type": "all", "direction": "in"}
    if re.search(r"지도.*(축소|작게)", text):
        return {"action": "map_zoom", "reply": "지도를 축소할게요.", "location": "", "place_type": "all", "direction": "out"}
    num_match = re.search(r"(\d{1,2})\s*번", text)
    number = int(num_match.group(1)) if num_match else (1 if re.search(r"(첫\s*번|첫째)", text) else 2 if re.search(r"(두\s*번|둘째)", text) else 0)
    if re.search(r"지도.*(보여|표시|선택)", text):
        return {"action": "map_select", "reply": "지도에서 보여드릴게요.", "location": "", "place_type": "all", "number": number}
    if re.search(r"(찜|즐겨찾기).*(해제|취소|삭제|풀)", text):
        return {"action": "favorite_remove", "reply": "즐겨찾기를 해제할게요.", "location": "", "place_type": "all", "number": number}
    if re.search(r"(찜|즐겨찾기)", text) and not re.search(r"(찾아|검색)", text):
        return {"action": "favorite_add", "reply": "즐겨찾기에 추가할게요.", "location": "", "place_type": "all", "number": number}
    search_match = re.search(r"([가-힣A-Za-z0-9\s]{2,30}?)\s*(?:근처|주변|인근)?\s*(?:무료\s*)?(?:노상|노외)?\s*주차장", text)
    if search_match:
        loc = re.sub(r"\s*(?:근처|주변|인근|무료|노상|노외)$", "", search_match.group(1).strip()).strip()
        kind = "on_street" if "노상" in text else "off_street" if "노외" in text else "all"
        if loc:
            return {
                "action": "search", "reply": f"{loc} 주변을 찾아볼게요.", "location": loc,
                "place_type": kind, "favorite_after_search": bool(re.search(r"(찜|즐겨찾기)", text)),
                "number": number,
            }
    return {
        "action": "reply",
        "reply": "테스트 모드 도우미예요! 예: ‘서울역 무료 주차장 찾아줘’, ‘1번 즐겨찾기 추가’, ‘1번 지도에서 보여줘’, ‘찜 목록 보여줘’, ‘다크 모드로 바꿔줘’, ‘관리자 화면 열어줘’",
        "location": "", "place_type": "all",
    }


def demo_admins():
    items = session.get("demo_admins")
    if not isinstance(items, list):
        items = [
            {"user_id": "demo-owner@example.test (최고 관리자 · 샘플)", "is_owner": True},
            {"user_id": "demo-staff@example.test (일반 관리자 · 샘플)", "is_owner": False},
        ]
        session["demo_admins"] = items
    return items


def form_token():
    return session.setdefault("parking_form_token", secrets.token_urlsafe(32))


def check_form_token():
    token = session.get("parking_form_token")
    supplied = request.form.get("form_token", "")
    if not token or not supplied.isascii() or not secrets.compare_digest(token, supplied):
        abort(403)


def consume_ai_quota(user):
    """Limit non-admin users per account or guest network, plus the shared API budget."""
    if user:
        identity = "user:" + user["id"]
        limit = 0 if store.is_admin(session["access_token"]) else 5
    else:
        identity = "guest:" + client_ip()
        limit = 3
    secret = store.setting("GEMINI_API_KEY")
    digest = hmac.new(secret.encode(), identity.encode(), hashlib.sha256).hexdigest()
    remaining = store.call("/rest/v1/rpc/parking_consume_ai", method="POST", admin=True,
                           body={"p_actor_hash": digest, "p_actor_limit": limit})
    if type(remaining) is not int:
        raise store.SupabaseError()
    return remaining


def _sid_refresh_lock(sid):
    with _refresh_guard:
        if len(_refresh_locks) > 512:
            _refresh_locks.clear()
        return _refresh_locks.setdefault(sid, threading.Lock())


def _reload_sid_data(sid):
    with closing(current_app.session_interface.db(current_app)) as db:
        row = db.execute(
            "SELECT data FROM sessions WHERE sid = ? AND expires > ?",
            (sid, datetime.now(timezone.utc).timestamp()),
        ).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row[0])
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def _persist_refreshed_tokens(sid, access_token, refresh_token):
    with closing(current_app.session_interface.db(current_app)) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT data FROM sessions WHERE sid = ?", (sid,)).fetchone()
        new_version = 1
        if row:
            try:
                data = json.loads(row[0])
            except (ValueError, TypeError):
                data = {}
            if isinstance(data, dict):
                prev_ver = data.get("token_version", 0)
                new_version = (prev_ver + 1) if isinstance(prev_ver, int) else 1
                data["access_token"] = access_token
                if refresh_token:
                    data["refresh_token"] = refresh_token
                data["token_version"] = new_version
                db.execute("UPDATE sessions SET data = ? WHERE sid = ?", (json.dumps(data), sid))
        db.commit()
    return new_version


def current_user():
    token = session.get("access_token")
    if not token:
        return None
    try:
        return store.get_user(token)
    except store.SupabaseError as error:
        if error.status not in (401, 403):
            abort(503, "로그인 상태를 확인하지 못했습니다.")
    refresh_token = session.get("refresh_token")
    if refresh_token:
        with _sid_refresh_lock(session.sid):
            latest = _reload_sid_data(session.sid)
            if latest and isinstance(latest.get("access_token"), str) and latest["access_token"] != token:
                new_token = latest["access_token"]
                new_refresh = latest.get("refresh_token") if isinstance(latest.get("refresh_token"), str) else ""
                try:
                    user = store.get_user(new_token)
                    session["access_token"] = new_token
                    if new_refresh:
                        session["refresh_token"] = new_refresh
                    if isinstance(latest.get("token_version"), int):
                        session["token_version"] = latest["token_version"]
                    return user
                except store.SupabaseError as latest_error:
                    if latest_error.status not in (401, 403):
                        abort(503, "로그인 상태를 확인하지 못했습니다.")
                    refresh_token = new_refresh or refresh_token
            try:
                refreshed = store.refresh_session(refresh_token)
                new_token = refreshed.get("access_token") if isinstance(refreshed, dict) else None
                if new_token:
                    user = store.get_user(new_token)
                    new_refresh = refreshed.get("refresh_token") if isinstance(refreshed.get("refresh_token"), str) else ""
                    session["access_token"] = new_token
                    if new_refresh:
                        session["refresh_token"] = new_refresh
                    session["token_version"] = _persist_refreshed_tokens(session.sid, new_token, new_refresh)
                    return user
            except store.SupabaseError as refresh_error:
                if refresh_error.status not in (400, 401, 403):
                    abort(503, "로그인 상태를 확인하지 못했습니다.")
    history, search = session.get("assistant_history", []), session.get("search_view")
    session.clear()
    session.rotate()
    form_token()
    if history:
        session["assistant_history"] = history
    if search:
        session["search_view"] = search
    return None


@parking_demo.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@parking_demo.route("/account/<mode>", methods=["GET", "POST"])
def account(mode):
    if mode not in ("login", "signup"):
        abort(404)
    error = ""
    notice = ""
    status = 200
    email = ""
    if request.method == "POST":
        check_form_token()
        check_rate_limit("account", per_session=ACCOUNT_LIMIT_PER_ACTOR, total=ACCOUNT_LIMIT_TOTAL, actor_key="ip:" + client_ip())
        email = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if not (3 <= len(email) <= 254 and "@" in email and 8 <= len(password) <= 128):
            error, status = "이메일과 8자 이상의 비밀번호를 입력해 주세요.", 400
        else:
            try:
                path = "/auth/v1/signup" if mode == "signup" else "/auth/v1/token?grant_type=password"
                data = store.call(path, method="POST", body={"email": email, "password": password})
                token = data.get("access_token")
                if token:
                    user = store.get_user(token)
                    was_demo = bool(session.get("demo_mode"))
                    old_sid = session.sid
                    history = [] if was_demo else session.get("assistant_history", [])
                    search = None if was_demo else session.get("search_view")
                    pending = None if was_demo else session.get("pending_favorite")
                    session.clear()
                    session.rotate()
                    form_token()
                    if was_demo:
                        _clear_demo_favorites(old_sid)
                        session["reset_chat_storage"] = True
                    session["access_token"] = token
                    if isinstance(data.get("refresh_token"), str) and data["refresh_token"]:
                        session["refresh_token"] = data["refresh_token"]
                    if history:
                        session["assistant_history"] = history
                    if search:
                        session["search_view"] = search
                    if pending:
                        try:
                            outcome = add_favorite(user, token, pending)
                            session["login_favorite_feedback"] = favorite_feedback(pending, outcome)
                        except store.SupabaseError:
                            session["login_favorite_error"] = "로그인은 완료됐지만 찜 저장에 실패했어요. 다시 시도해 주세요."
                    store.record(user["id"], mode, "success")
                    return redirect(url_for(".parking", from_chat="1") if search else url_for(".parking"), code=303)
                if mode == "signup":
                    store.record(None, "signup", "success")
                    notice = "가입 확인 이메일을 확인한 뒤 로그인해 주세요."
                else:
                    raise store.SupabaseError()
            except store.SupabaseError as exc:
                store.record(None, mode, "failure")
                if exc.status == 429:
                    if mode == "signup":
                        error = "인증 메일 발송 또는 가입 요청이 너무 많습니다. 잠시 기다린 뒤 다시 시도해 주세요."
                    else:
                        error = "로그인 요청이 너무 많습니다. 잠시 기다린 뒤 다시 시도해 주세요."
                    status = 429
                elif exc.status in (400, 401, 422):
                    error, status = "이메일이나 비밀번호를 확인해 주세요.", 400
                else:
                    error, status = "인증 서비스를 사용할 수 없습니다. 설정과 연결 상태를 확인해 주세요.", 503
    return render_template("account.html", mode=mode, error=error, notice=notice, email=email, form_token=form_token(), demo_mode=bool(session.get("demo_mode"))), status


@parking_demo.post("/demo/mode")
def toggle_demo_mode():
    check_form_token()
    action = request.form.get("action", "").strip()
    if action not in ("start", "stop"):
        abort(400)
    next_target = request.form.get("next", "").strip()
    if action == "start":
        if session.get("access_token"):
            return redirect(url_for(".parking"), code=303)
        prev_search = session.get("search_view") if isinstance(session.get("search_view"), dict) else None
        old_sid = session.sid
        session.clear()
        session.rotate()
        form_token()
        _clear_demo_favorites(old_sid)
        _seed_demo_favorites(session.sid)
        session["demo_mode"] = True
        session["demo_email_alerts"] = False
        session["reset_chat_storage"] = True
        demo_admins()
        if prev_search and prev_search.get("location") and prev_search.get("place_type") in PLACE_TYPES:
            resume = {
                "location": prev_search["location"],
                "place_type": prev_search["place_type"],
                "radius": int(prev_search.get("radius", 3)) if str(prev_search.get("radius", 3)) in ("3", "5") else 3,
            }
            session["demo_preferences"] = {"location": resume["location"], "place_type": resume["place_type"]}
            session["demo_resume_search"] = resume
        if next_target == url_for(".admin_demo"):
            return redirect(url_for(".admin_demo"), code=303)
        return redirect(url_for(".parking", demo="1"), code=303)
    old_sid = session.sid
    session.clear()
    session.rotate()
    form_token()
    _clear_demo_favorites(old_sid)
    session["reset_chat_storage"] = True
    return redirect(url_for(".parking"), code=303)


@parking_demo.route("/", methods=["GET", "POST"])
def parking():
    if request.method == "POST" and request.form.get("action") == "logout":
        check_form_token()
        user = None
        token = session.get("access_token")
        if token:
            try:
                user = store.get_user(token)
            except store.SupabaseError:
                user = None
        clear_login(user)
        return redirect(url_for(".parking"), code=303)
    user = current_user()
    demo = is_demo_session(user)
    full_access = bool(user or demo)
    token = session.get("access_token")
    results = None
    center = None
    message = ""
    status = 200
    values = ("", "all")
    admin = False
    if user:
        try:
            saved = store.preferences(token)
            if saved:
                values = (saved[0]["location"], saved[0]["place_type"])
            admin = store.is_admin(token)
        except store.SupabaseError:
            abort(503, "계정 정보를 불러오지 못했습니다.")
    elif demo:
        demo_pref = session.get("demo_preferences")
        if isinstance(demo_pref, dict) and demo_pref.get("location") and demo_pref.get("place_type") in PLACE_TYPES:
            values = (demo_pref["location"], demo_pref["place_type"])
    if request.method == "GET" and request.args.get("from_chat") == "1":
        view = session.get("search_view")
        if view:
            values = (view["location"], view["place_type"])
            center = view["center"]
            results = view["places"] if full_access else view["places"][:5]
    if request.method == "POST":
        check_form_token()
        action = request.form.get("action")
        if action == "logout":
            clear_login(user)
            return redirect(url_for(".parking"), code=303)
        if action not in ("search", "save"):
            abort(400)
        if action == "save" and not full_access:
            store.record(None, "save", "denied")
            abort(401)
        location = request.form.get("location", "").strip()
        place_type = request.form.get("place_type", "")
        if not location:
            message, status = "검색할 지역이나 주소를 입력해 주세요.", 400
        elif len(location) > 100:
            message, status = "검색 위치는 100자 이하로 입력해 주세요.", 400
        elif place_type not in PLACE_TYPES:
            message, status = "주차장 유형을 확인해 주세요.", 400
        elif action == "save":
            if demo:
                session["demo_preferences"] = {"location": location, "place_type": place_type}
                return redirect(url_for(".parking", saved="1"), code=303)
            try:
                store.save_preferences(token, user["id"], location, place_type)
                store.record(user["id"], "save", "success")
                return redirect(url_for(".parking", saved="1"), code=303)
            except store.SupabaseError:
                store.record(user["id"], "save", "failure")
                message, status = "설정을 저장하지 못했습니다.", 503
        else:
            values = (location, place_type)
            radius = request.form.get("radius", "3")
            if radius not in ("3", "5"):
                abort(400)
            check_rate_limit("search", per_session=SEARCH_LIMIT_PER_SESSION, total=SEARCH_LIMIT_TOTAL,
                             actor_key=f"user:{user['id']}" if user else session.sid)
            provider_calls.set(0)
            try:
                if radius == "3":
                    results, center = nearby_parking(location, place_type, limit=None if full_access else 5)
                else:
                    results, center = nearby_parking(location, place_type, limit=None if full_access else 5, radius_km=5)
                session["search_view"] = {**search_view(location, place_type, center, results), "radius": int(radius)}
                if demo:
                    session.pop("demo_resume_search", None)
                else:
                    store.record(user["id"] if user else None, "search", "success", len(results), provider_calls.get())
            except LocationNotFoundError as error:
                if not demo:
                    store.record(user["id"] if user else None, "search", "failure", calls=provider_calls.get())
                message, status = str(error), 404
            except ParkingProviderError as error:
                if not demo:
                    store.record(user["id"] if user else None, "search", "failure", calls=provider_calls.get())
                message, status = str(error), 503
    demo_resume = session.get("demo_resume_search") if (demo and results is None) else None
    if request.args.get("saved") == "1" and full_access and not message:
        message = "체험 세션에 기본 검색 설정을 저장했습니다." if demo else "설정을 저장했습니다."
    elif request.args.get("demo") == "1" and demo and not message:
        message = "테스트 모드가 켜졌습니다. 로그인 없이 전체 검색·즐겨찾기·알림 설정·관리자 미리보기를 자유롭게 사용해 보세요."
    return render_template("parking_demo.html",
                           alias="게스트 체험" if demo else (user.get("email") if user else None),
                           user_id=user.get("id") if user else None,
                           demo_mode=demo,
                           demo_resume_search=demo_resume,
                           reset_chat_storage=bool(session.pop("reset_chat_storage", False)),
                           admin=admin, values=values, place_types=PLACE_TYPES, results=results,
                           center=center, message=message, form_token=form_token(), favorite_token=favorite_token, favorite_key=favorite_key,
                           favorite_ai_configured=ai_assistant.configured(),
                           kakao_map_key=store.setting("KAKAO_MAP_JAVASCRIPT_KEY"),
                           login_favorite_feedback=session.pop("login_favorite_feedback", None),
                           login_favorite_error=session.pop("login_favorite_error", None)), status


@parking_demo.route("/favorites", methods=["GET", "POST"])
def favorites():
    user = current_user()
    if is_demo_session(user):
        if request.method == "GET":
            return jsonify(favorites=demo_favorites())
        check_form_token()
        action = request.form.get("action")
        if action == "add":
            place = favorite_place(request.form.get("place", ""))
            outcome = demo_add_favorite(place)
            payload = favorite_feedback(place, outcome)
            return jsonify(**payload), (400 if outcome["result"] == "limit_reached" else 200)
        if action == "delete":
            key = request.form.get("place_key", "")
            if not re.fullmatch(r"[0-9a-f]{64}", key):
                abort(400)
            demo_delete_favorite(key)
            return jsonify(message="즐겨찾기에서 삭제했습니다.")
        abort(400)
    if not user:
        return jsonify(message="로그인 후 즐겨찾기를 사용할 수 있어요."), 401
    token = session["access_token"]
    try:
        if request.method == "GET":
            items = store.list_all_favorites(select="place_key,name,area,lat,lon,created_at", token=token)
            focus = request.args.get("focus", "")
            if focus:
                if not re.fullmatch(r"[0-9a-f]{64}", focus):
                    abort(400)
                if not any(item["place_key"] == focus for item in items):
                    found = store.call("/rest/v1/parking_favorites?select=place_key,name,area,lat,lon,created_at&place_key=eq." + focus + "&limit=1", token=token)
                    items = found + items
            return jsonify(favorites=items)
        check_form_token()
        action = request.form.get("action")
        if action == "add":
            place = favorite_place(request.form.get("place", ""))
            outcome = add_favorite(user, token, place)
            return jsonify(**favorite_feedback(place, outcome))
        if action == "delete":
            key = request.form.get("place_key", "")
            if not re.fullmatch(r"[0-9a-f]{64}", key):
                abort(400)
            store.call("/rest/v1/parking_favorites?place_key=eq." + key, method="DELETE", token=token, prefer="return=minimal")
            return jsonify(message="즐겨찾기에서 삭제했습니다.")
        abort(400)
    except store.SupabaseError:
        return jsonify(message="즐겨찾기를 저장하거나 불러오지 못했습니다."), 503


@parking_demo.route("/favorites/email-alerts", methods=["GET", "POST"])
def favorite_email_alerts():
    user = current_user()
    if is_demo_session(user):
        if request.method == "GET":
            return jsonify(enabled=bool(session.get("demo_email_alerts")), confirmed=True, demo=True)
        check_form_token()
        action = request.form.get("action")
        if action not in ("enable", "disable"):
            abort(400)
        session["demo_email_alerts"] = (action == "enable")
        return jsonify(enabled=action == "enable", confirmed=True, demo=True)
    if not user:
        return jsonify(message="로그인 후 이메일 알림을 설정할 수 있어요."), 401
    token = session["access_token"]
    confirmed = bool(user.get("email") and user.get("email_confirmed_at"))
    subscriptions = "/rest/v1/parking_email_subscriptions"
    try:
        if request.method == "GET":
            rows = store.call(subscriptions + "?select=user_id&limit=1", token=token)
            return jsonify(enabled=bool(rows), confirmed=confirmed)

        check_form_token()
        action = request.form.get("action")
        if action == "enable":
            if not confirmed:
                return jsonify(message="가입한 이메일을 인증한 뒤 알림을 켜 주세요."), 403
            store.call(subscriptions + "?on_conflict=user_id", method="POST", token=token,
                       body={"user_id": user["id"]}, prefer="resolution=ignore-duplicates,return=minimal")
        elif action == "disable":
            store.call(subscriptions + f"?user_id=eq.{user['id']}", method="DELETE", token=token,
                       prefer="return=minimal")
        else:
            abort(400)
    except store.SupabaseError:
        return jsonify(message="이메일 알림 설정을 처리하지 못했어요. 잠시 뒤 다시 시도해 주세요."), 503
    return jsonify(enabled=action == "enable", confirmed=confirmed)


@parking_demo.get("/favorites/fee-alerts")
def favorite_fee_alerts():
    user = current_user()
    if is_demo_session(user):
        check_rate_limit("favorite_fee_alerts", per_session=30, total=240, actor_key=session.sid)
        items = demo_favorites()
        alerts = []
        if any(item.get("place_key") == DEMO_SEED_KEY for item in items):
            alerts.append({"place_key": DEMO_SEED_KEY, "reference_date": "2026-11-04 (체험 예시)"})
        return jsonify(state="ready", alerts=alerts, unknown=0)
    if not user:
        return jsonify(message="로그인 후 즐겨찾기 요금 알림을 볼 수 있어요."), 401
    check_rate_limit("favorite_fee_alerts", per_session=10, total=120, actor_key=f"user:{user['id']}")
    state, index = fee_snapshot()
    alerts, unknown = [], 0
    if state == "ready":
        try:
            items = store.list_all_favorites(
                select="place_key,name,area,lat,lon,created_at",
                token=session["access_token"],
            )
        except store.SupabaseError:
            return jsonify(message="즐겨찾기 요금을 확인하지 못했어요."), 503
        alerts, unknown = matching_fee_alerts(items, index)
    return jsonify(state=state, alerts=alerts, unknown=unknown)


@parking_demo.post("/favorites/command")
def favorite_command():
    check_form_token()
    user = current_user()
    demo = is_demo_session(user)
    if not user and not demo:
        return jsonify(message="로그인 후 즐겨찾기를 사용할 수 있어요."), 401
    command = request.form.get("command", "").strip()
    tokens = request.form.getlist("place")
    if not command or len(command) > 200 or not tokens or len(tokens) > 30:
        return jsonify(message="검색 후 '1번 즐겨찾기 추가'처럼 입력해 주세요."), 400
    places = [favorite_place(token) for token in tokens]
    check_rate_limit("favorite_command", per_session=30, total=240,
                     actor_key=f"user:{user['id']}" if user else session.sid)
    mode = "모의 선택"
    remaining = None
    if not demo and ai_assistant.configured():
        try:
            remaining = consume_ai_quota(user)
        except store.SupabaseError:
            return jsonify(message="AI 사용 권한을 확인하지 못했습니다."), 503
        if type(remaining) is not int:
            return jsonify(message="AI 사용 권한을 확인하지 못했습니다."), 503
    if not demo and remaining is not None and remaining >= 0:
        mode = "AI 선택"
        try:
            number = ai_assistant.select_favorite(command, places)
        except ai_assistant.AssistantError as error:
            return jsonify(message=str(error), mode=mode, remaining=remaining), 503
    else:
        match = re.fullmatch(r"\s*(\d{1,2})\s*번\s*(?:을|를)?\s*즐겨찾기(?:에)?\s*(?:추가|저장)(?:해\s*줘|해주세요)?\s*[.!]?\s*", command)
        number = int(match.group(1)) if match else 0
    if not 1 <= number <= len(places):
        return jsonify(message="저장할 항목을 찾지 못했어요. 예: 1번 즐겨찾기 추가", mode=mode, remaining=remaining), 400
    place = places[number - 1]
    if demo:
        outcome = demo_add_favorite(place)
        payload = favorite_feedback(place, outcome)
        return jsonify(**payload, mode=mode, remaining=remaining), (400 if outcome["result"] == "limit_reached" else 200)
    try:
        outcome = add_favorite(user, session["access_token"], place)
    except store.SupabaseError:
        return jsonify(message="즐겨찾기를 저장하지 못했습니다.", mode=mode, remaining=remaining), 503
    return jsonify(**favorite_feedback(place, outcome), mode=mode, remaining=remaining)


@parking_demo.route("/admin", methods=["GET", "POST"])
def admin():
    user = current_user()
    if not user:
        abort(401)
    error = ""
    status = 200
    try:
        token = session["access_token"]
        if not store.is_admin(token):
            abort(403)
        owner = store.is_owner(token)
        if request.method == "POST":
            check_form_token()
            action = request.form.get("action")
            if action not in ("grant_admin", "revoke_admin"):
                abort(400)
            if not owner:
                abort(403)
            target = request.form.get("user_id", "").strip()
            if action == "grant_admin" and request.form.get("email") is not None:
                email = request.form.get("email", "").strip()
                if not (3 <= len(email) <= 254 and "@" in email and not any(c.isspace() for c in email)):
                    error, status = "올바른 가입 이메일을 입력해 주세요.", 400
                else:
                    target = store.user_id_by_email(email)
                    if not target:
                        error, status = "가입된 계정을 찾지 못했습니다. 이메일을 확인해 주세요.", 404
            if not error:
                set_administrator(user, token, target, action == "grant_admin")
                return redirect(url_for(".admin", updated="1"), code=303)
        logs = store.call("/rest/v1/parking_audit?select=id,created_at,actor_alias,action,outcome,result_count,provider_calls&order=created_at.desc&limit=100", token=token)
        findings = security_agent.analyze(logs)
        for finding in findings:
            try:
                store.call("/rest/v1/parking_security_reports?on_conflict=fingerprint", method="POST", admin=True,
                           body=finding, prefer="resolution=ignore-duplicates,return=minimal")
            except store.SupabaseError:
                current_app.logger.warning("보안 분석 기록 저장에 실패했습니다.")
        security_reports = store.call("/rest/v1/parking_security_reports?select=recorded_at,observed_at,actor_alias,severity,rule,summary&order=recorded_at.desc&limit=50", admin=True)
        try:
            changes = store.call("/rest/v1/parking_admin_activity?select=occurred_at,actor_id,parking_lot_id,operation&order=occurred_at.desc&limit=100", token=token)
        except store.SupabaseError:
            current_app.logger.warning("주차장 데이터 변경 기록을 불러오지 못했습니다.")
            changes = []
        favorite_records = store.call("/rest/v1/parking_favorites?select=name,area,created_at&order=created_at.desc&limit=1000", admin=True)
        favorite_totals = {}
        for item in favorite_records:
            key = (item.get("name", ""), item.get("area", ""))
            if not all(key):
                continue
            entry = favorite_totals.setdefault(key, {"name": key[0], "area": key[1], "count": 0, "latest": item.get("created_at", "")})
            entry["count"] += 1
        favorite_ranking = sorted(favorite_totals.values(), key=lambda item: item["count"], reverse=True)[:10]
        search_summary = {
            "success": sum(1 for item in logs if item.get("action") == "search" and item.get("outcome") == "success"),
            "failure": sum(1 for item in logs if item.get("action") == "search" and item.get("outcome") == "failure"),
        }
        admins = store.call("/rest/v1/parking_admins?select=user_id&order=user_id.asc", token=token) if owner else []
        with _admin_report_lock:
            import time as _time
            runs = store.call("/rest/v1/parking_ai_report_runs?select=*&order=created_at.desc&limit=1", admin=True)
            successes = store.call("/rest/v1/parking_ai_report_runs?select=*&status=eq.success&order=created_at.desc&limit=1", admin=True)
            report_run = runs[0] if runs else {}
            report = successes[0] if successes else {}
            now = datetime.now(timezone.utc)
            last_run = security_agent._time(report_run.get("created_at"))
            cooldown_key = str(current_app.instance_path)
            if last_run is None or (now - last_run).total_seconds() >= 3600:
                if _time.monotonic() < _report_persist_cooldown.get(cooldown_key, 0.0):
                    abort(503, "AI 보고서 저장에 일시적으로 실패했습니다. 잠시 후 다시 시도해 주세요.")
                stats = {"activity_records": len(logs), "search_success": search_summary["success"],
                         "search_failure": search_summary["failure"], "favorite_records": len(favorite_records),
                         "favorite_places_in_top_list": len(favorite_ranking), "security_reports": len(security_reports),
                         "security_high": sum(1 for item in security_reports if item.get("severity") == "high"),
                         "chat_safety_blocks": sum(1 for item in security_reports if item.get("rule") == "chat_safety_block"),
                         "parking_changes": len(changes), "activity_limit": 100, "security_limit": 50,
                         "favorite_limit": 1000, "change_limit": 100}
                run = {"status": "empty", "reason": "분석할 활동 기록이 없습니다."}
                quota_charged = False
                if logs:
                    try:
                        if not ai_assistant.configured():
                            raise ai_assistant.AssistantError("AI 보고서 서비스를 사용할 수 없습니다.")
                        if consume_ai_quota(user) < 0:
                            raise ai_assistant.AssistantError("AI 이용 한도에 도달했습니다.")
                        quota_charged = True
                        draft_text = ai_assistant.admin_report(stats)
                        review_activity_count(logs, stats["activity_records"], token)
                        review_report_claims(draft_text, stats)
                        run = {"status": "success", "reason": "검토 통과: 활동 기록 건수 및 검색·보안 집계 일치", "report_text": draft_text,
                               "stats": stats, "evidence_audit_id": logs[0].get("id")}
                    except ReportReviewError as review_error:
                        run = {"status": "failure", "reason": str(review_error)}
                    except (ai_assistant.AssistantError, store.SupabaseError) as report_error:
                        run = {"status": "failure", "reason": str(report_error) if isinstance(report_error, ai_assistant.AssistantError) else "이용 한도 확인에 실패했습니다."}
                try:
                    saved = store.call("/rest/v1/parking_ai_report_runs?select=*", method="POST", admin=True, body=run, prefer="return=representation")
                except store.SupabaseError:
                    if quota_charged:
                        _report_persist_cooldown[cooldown_key] = _time.monotonic() + 60.0
                    raise
                report_run = saved[0] if saved else {"status": "failure", "reason": "실행 기록을 저장하지 못했습니다.", "created_at": now.isoformat()}
                if report_run["status"] == "success":
                    report = report_run
    except store.SupabaseError:
        abort(503, "기록을 불러오지 못했습니다.")
    return render_template("admin.html", logs=logs, changes=changes, error=error,
                           favorite_ranking=favorite_ranking, search_summary=search_summary,
                           security_reports=security_reports, admin_ai_report=report, admin_ai_report_run=report_run,
                           form_token=form_token(), updated=request.args.get("updated") == "1",
                           owner=owner, admins=admins, owner_id=user["id"], demo_mode=False,
                           presentation_state=get_presentation_state()), status


@parking_demo.route("/demo/admin", methods=["GET", "POST"])
def admin_demo():
    """Sample admin dashboard for evaluators; interactive only within the visitor's demo session."""
    user = current_user()
    demo_interactive = is_demo_session(user)
    error = ""
    status = 200
    admins = demo_admins() if demo_interactive else []
    if request.method == "POST":
        check_form_token()
        if not demo_interactive:
            abort(403, "테스트 모드를 켠 뒤 샘플 권한 관리를 체험할 수 있어요.")
        action = request.form.get("action")
        if action == "grant_admin":
            raw_email = request.form.get("email", "").strip()
            try:
                parsed = Address(addr_spec=raw_email)
                if not parsed.username or not parsed.domain or any(c.isspace() for c in raw_email) or len(raw_email) > 254:
                    raise ValueError()
                normalized_email = f"{parsed.username}@{parsed.domain}".casefold()
                domain = parsed.domain.casefold()
            except (HeaderParseError, TypeError, ValueError):
                error, status = "올바른 이메일 형식을 입력해 주세요.", 400
                normalized_email = ""
                domain = ""
            if not error and domain not in ("example.test", "example.com"):
                error, status = "개인정보 보호를 위해 테스트 모드에서는 @example.test 또는 @example.com 예시 이메일만 사용할 수 있어요.", 400
            elif not error:
                current = list(demo_admins())
                label = f"{normalized_email} (체험 추가 · 샘플)"
                if not any(item["user_id"].split(" ", 1)[0].casefold() == normalized_email for item in current):
                    if len(current) >= 20:
                        error, status = "체험 세션에서는 최대 20명까지 추가할 수 있어요.", 400
                    else:
                        current.append({"user_id": label, "is_owner": False})
                        session["demo_admins"] = current
                if not error:
                    return redirect(url_for(".admin_demo", updated="1"), code=303)
        elif action == "revoke_admin":
            target = request.form.get("user_id", "").strip()
            current = list(demo_admins())
            if any(item["user_id"] == target and item.get("is_owner") for item in current):
                error, status = "최고 관리자 본인의 권한은 해제할 수 없습니다.", 400
            else:
                session["demo_admins"] = [item for item in current if item["user_id"] != target]
                return redirect(url_for(".admin_demo", updated="1"), code=303)
        else:
            abort(400)
        admins = demo_admins()
    sample_logs = [
        {"id": 104, "created_at": "2026-12-08T00:15:00Z", "actor_alias": "guest", "action": "search", "outcome": "success", "result_count": 5, "provider_calls": 0},
        {"id": 103, "created_at": "2026-12-08T00:12:18Z", "actor_alias": "demo12ab", "action": "search", "outcome": "success", "result_count": 14, "provider_calls": 12},
        {"id": 102, "created_at": "2026-12-08T00:08:40Z", "actor_alias": "demo12ab", "action": "save", "outcome": "success", "result_count": 0, "provider_calls": 0},
        {"id": 101, "created_at": "2026-12-08T00:04:11Z", "actor_alias": "guest", "action": "search", "outcome": "failure", "result_count": 0, "provider_calls": 0},
    ]
    sample_security = [
        {
            "observed_at": "2026-12-08T00:05:00Z",
            "recorded_at": "2026-12-08T00:05:01Z",
            "actor_alias": "guest",
            "severity": "medium",
            "rule": "chat_safety_block",
            "summary": "AI 안전 필터가 챗봇 입력을 차단했습니다. (원문 미저장)",
        },
        {
            "observed_at": "2026-12-07T23:40:00Z",
            "recorded_at": "2026-12-07T23:40:02Z",
            "actor_alias": "guest",
            "severity": "medium",
            "rule": "repeated_failures",
            "summary": "계정 별칭 guest에서 15분 안에 실패 또는 거부가 5회 기록됐습니다.",
        },
    ]
    sample_favorites = [
        {"name": "서울역 인근 공영주차장 (샘플)", "area": "서울특별시 중구 통일로 일대", "count": 18, "latest": "2026-12-08T00:10:00Z"},
        {"name": "과천시민회관 무료주차장 (샘플)", "area": "경기도 과천시 통영로 일대", "count": 11, "latest": "2026-12-07T22:30:00Z"},
        {"name": "부산 서면 공영 노외주차장 (샘플)", "area": "부산광역시 부산진구 중앙대로 일대", "count": 9, "latest": "2026-12-07T19:15:00Z"},
    ]
    sample_changes = [
        {"occurred_at": "2026-12-07T15:00:00Z", "actor_id": "시스템(예약 점검)", "parking_lot_id": "SAMPLE-288-3-000002", "operation": "fee_status_checked"},
    ]
    sample_report = {
        "created_at": "2026-12-08T00:15:00Z",
        "status": "success",
        "reason": "검토 통과: 활동 기록 건수 일치 (체험용 샘플)",
        "report_text": (
            "[체험용 샘플 운영 보고서]\n"
            "• 검색 현황: 최근 활동 4건 중 검색 성공 2건, 실패 1건입니다. 2회차 검색은 서버 TTL 캐시가 적중해 외부 API 호출 0회로 응답했습니다.\n"
            "• 보안 신호: AI 안전 필터 차단 1건, 반복 실패 1건이 감지됐으며 개인정보 보호를 위해 입력 원문은 저장하지 않았습니다.\n"
            "• 확인 권장: 실제 운영 데이터와 최고 관리자 권한 관리는 관리자 계정 로그인 후 /admin에서 확인할 수 있습니다."
        ),
        "stats": {"activity_records": len(sample_logs)},
        "evidence_audit_id": None,
    }
    return render_template(
        "admin.html",
        logs=sample_logs,
        changes=sample_changes,
        error=error,
        favorite_ranking=sample_favorites,
        search_summary={"success": 2, "failure": 1},
        security_reports=sample_security,
        admin_ai_report=sample_report,
        admin_ai_report_run=sample_report,
        form_token=form_token(),
        updated=request.args.get("updated") == "1",
        owner=demo_interactive,
        admins=admins,
        owner_id=admins[0]["user_id"] if admins else "",
        demo_mode=True,
        chat_demo_mode=demo_interactive,
        reset_chat_storage=bool(session.pop("reset_chat_storage", False)),
    ), status


@parking_demo.get("/admin/audit/<int:audit_id>")
def audit_detail(audit_id):
    user = current_user()
    if not user:
        abort(401)
    token = session["access_token"]
    try:
        if not store.is_admin(token):
            abort(403)
        rows = store.call(f"/rest/v1/parking_audit?id=eq.{audit_id}&select=id,created_at,actor_alias,action,outcome,result_count,provider_calls&limit=1", token=token)
    except store.SupabaseError:
        abort(503, "기록을 불러오지 못했습니다.")
    if not rows:
        abort(404, "원본 기록을 찾을 수 없습니다.")
    return render_template("audit_detail.html", log=rows[0])


def _pending_admin_db():
    db = current_app.session_interface.db(current_app)
    db.execute("""CREATE TABLE IF NOT EXISTS pending_admin_actions (
        token TEXT PRIMARY KEY,
        sid TEXT NOT NULL,
        action TEXT NOT NULL,
        target_id TEXT NOT NULL,
        target_label TEXT NOT NULL,
        expires REAL NOT NULL
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_pending_admin_sid ON pending_admin_actions(sid)")
    return db


def store_pending_admin_action(sid, action, target_id, target_label, ttl=300):
    now = datetime.now(timezone.utc).timestamp()
    confirm_token = secrets.token_urlsafe(24)
    with closing(_pending_admin_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM pending_admin_actions WHERE expires <= ? OR sid = ?", (now, sid))
        db.execute(
            "INSERT INTO pending_admin_actions (token, sid, action, target_id, target_label, expires) VALUES (?, ?, ?, ?, ?, ?)",
            (confirm_token, sid, action, target_id, target_label, now + ttl),
        )
        db.commit()
    return confirm_token


def consume_pending_admin_action(sid, supplied_token):
    """Atomically claim a pending confirmation by exact (sid, token) without disturbing newer tokens."""
    with closing(_pending_admin_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT action, target_id, target_label, expires FROM pending_admin_actions WHERE token = ? AND sid = ?",
            (supplied_token, sid),
        ).fetchone()
        if not row:
            db.commit()
            return None
        deleted = db.execute(
            "DELETE FROM pending_admin_actions WHERE token = ? AND sid = ?",
            (supplied_token, sid),
        ).rowcount
        db.commit()
        if not deleted:
            return None
    return {"action": row[0], "target_id": row[1], "target_label": row[2], "expires": row[3]}


@parking_demo.post("/admin/chat-confirm")
def confirm_chat_admin_action():
    check_form_token()
    user = current_user()
    if not user:
        return jsonify(message="로그인 후 다시 시도해 주세요."), 401
    decision = request.form.get("decision", "").strip()
    supplied = request.form.get("confirm_token", "")
    if decision not in ("confirm", "cancel") or not supplied or not supplied.isascii():
        return jsonify(message="확인 요청이 올바르지 않습니다."), 400
    pending = consume_pending_admin_action(session.sid, supplied)
    if not pending:
        return jsonify(message="확인할 관리자 권한 변경 요청이 없거나 이미 처리됐어요."), 400
    history = session.get("assistant_history", [])
    if decision == "cancel":
        reply = "관리자 권한 변경 요청을 취소했어요."
        session["assistant_history"] = (history + [{"role": "model", "text": reply}])[-6:]
        return jsonify(message=reply, canceled=True)
    if float(pending["expires"]) < datetime.now(timezone.utc).timestamp():
        return jsonify(message="확인 시간이 만료됐어요. 챗봇에서 다시 요청해 주세요."), 400
    action = pending["action"]
    target = pending["target_id"]
    if action not in ("admin_grant", "admin_revoke"):
        return jsonify(message="확인 요청이 올바르지 않습니다."), 400
    token = session["access_token"]
    try:
        if not store.is_admin(token) or not store.is_owner(token):
            return jsonify(message="관리자 권한은 최고 관리자만 변경할 수 있어요."), 403
        if action == "admin_revoke" and target == user["id"]:
            return jsonify(message="최고 관리자 본인의 권한은 해제할 수 없어요."), 400
        set_administrator(user, token, target, action == "admin_grant")
    except store.SupabaseError:
        return jsonify(message="요청을 처리하지 못했습니다. 잠시 후 다시 시도해 주세요."), 503
    reply = "관리자 권한을 부여했어요." if action == "admin_grant" else "관리자 권한을 해제했어요."
    session["assistant_history"] = (history + [{"role": "model", "text": reply}])[-6:]
    return jsonify(message=reply, admin_changed=True)


@parking_demo.post("/assistant")
def assistant():
    check_form_token()
    user = current_user()
    demo = is_demo_session(user)
    full_access = bool(user or demo)
    message = request.form.get("message", "").strip()
    if not message or len(message) > 500:
        return jsonify(message="메시지를 1자 이상 500자 이하로 입력해 주세요."), 400
    if not demo and not ai_assistant.configured():
        return jsonify(message="AI 서비스가 아직 설정되지 않았습니다. 관리자에게 문의해 주세요."), 503
    if demo:
        check_rate_limit("demo_assistant", per_session=DEMO_ASSISTANT_LIMIT_PER_SESSION, total=DEMO_ASSISTANT_LIMIT_TOTAL,
                         actor_key=session.sid)
    else:
        check_rate_limit("assistant", per_session=ASSISTANT_LIMIT_PER_SESSION, total=ASSISTANT_LIMIT_TOTAL,
                         actor_key=f"user:{user['id']}" if user else session.sid)
    remaining = None
    if not demo:
        try:
            remaining = consume_ai_quota(user)
        except store.SupabaseError:
            return jsonify(message="이용 권한을 확인하지 못했습니다. 잠시 후 다시 시도해 주세요."), 503
        if remaining < 0:
            text = "오늘 서비스의 전체 또는 일반 사용자 AI 이용 한도에 도달했어요. 나중에 다시 이용해 주세요." if remaining == -2 else "오늘의 AI 이용 횟수를 모두 사용했어요. 내일 다시 이용해 주세요."
            return jsonify(message=text), 429
    try:
        history = session.get("assistant_history", [])
        previous_view = session.get("search_view") or {}
        context_places = previous_view.get("places", [])
        if not full_access:
            context_places = context_places[:5]
        answer = _demo_assistant_answer(message) if demo else ai_assistant.respond(message, history, context_places, authenticated=full_access)
    except ai_assistant.SafetyBlockedError as error:
        if not demo:
            actor = str(user["id"])[:8] if user else "guest"
            finding = security_agent.chat_safety_finding(actor, message, datetime.now(timezone.utc))
            try:
                store.call("/rest/v1/parking_security_reports?on_conflict=fingerprint", method="POST", admin=True,
                           body=finding, prefer="resolution=ignore-duplicates,return=minimal")
            except store.SupabaseError:
                current_app.logger.warning("챗봇 차단 보안 기록 저장에 실패했습니다.")
        return jsonify(message="보안 필터가 이 메시지를 차단했습니다. 다른 표현으로 다시 요청해 주세요.", remaining=remaining, safety_blocked=True)
    except ai_assistant.AssistantError as error:
        return jsonify(message=str(error), remaining=remaining), 503
    if (answer["action"] == "favorite_add" and not context_places
            and answer.get("location")):
        # A combined find-and-save request can be classified as favorite_add even
        # though the assistant has no current result list yet. Search first.
        answer["action"] = "search"
        answer["favorite_after_search"] = True
    if answer["action"] == "reply":
        session["assistant_history"] = (history + [{"role": "user", "text": message},
                                        {"role": "model", "text": answer["reply"]}])[-6:]
        return jsonify(message=answer["reply"], places=[], remaining=remaining)
    if answer["action"] != "search":
        action = answer["action"]
        extra = {}
        try:
            if action == "favorite_add" and not full_access:
                place = select_place(context_places, answer.get("number", 0), answer.get("target_name", ""), default_first=True)
                if not place:
                    reply = "먼저 주차장을 검색하고 찜할 장소를 알려주세요."
                elif re.search(r"(하지\s*마|하지\s*말|말고|취소)", message):
                    reply = "즐겨찾기를 추가하지 않았어요."
                else:
                    session["pending_favorite"] = {key: place[key] for key in ("name", "area", "lat", "lon")}
                    reply = f"{place['name']}은 로그인하면 자동으로 찜할게요."
                    extra["navigate"] = url_for(".account", mode="login")
            elif action in ("favorite_remove", "favorite_view", "save_preferences") and not full_access:
                reply = "이 기능은 로그인 후 사용할 수 있어요. 로그인한 뒤 다시 말씀해 주세요."
            elif action in ("admin_grant", "admin_revoke") and not user:
                reply = "실제 관리자 권한 변경은 최고 관리자 계정으로 로그인해야 사용할 수 있어요." + (" 체험용 권한 화면은 /demo/admin에서 확인해 주세요." if demo else "")
            elif action == "favorite_add":
                places = previous_view.get("places", [])
                place = select_place(places, answer.get("number", 0), answer.get("target_name", ""), default_first=True)
                if re.search(r"(하지\s*마|하지\s*말|말고|취소)", message):
                    reply = "즐겨찾기를 추가하지 않았어요."
                elif not place:
                    reply = "먼저 주차장을 검색하고, 저장할 주차장 이름이나 번호를 알려주세요."
                else:
                    favorite = {key: place[key] for key in ("name", "area", "lat", "lon")}
                    outcome = demo_add_favorite(favorite) if demo else add_favorite(user, session["access_token"], favorite)
                    feedback = favorite_feedback(favorite, outcome)
                    reply = f"{feedback['place_name']} · 첫 결과: {feedback['result_label']} · 선택한 행동: {feedback['next_action']}"
                    if outcome["result"] != "limit_reached":
                        extra["favorites_changed"] = True
                        extra["favorite_feedback"] = feedback
            elif action == "favorite_remove":
                items = demo_favorites() if demo else store.list_all_favorites(select="place_key,name,area,lat,lon,created_at", token=session["access_token"])
                number, name = answer.get("number", 0), answer.get("target_name", "")
                negated = re.search(r"(하지\s*(마|말|않)|말아|말고|하지는\s*마)", message)
                if negated:
                    reply = "즐겨찾기를 그대로 두었어요."
                elif not items:
                    reply = "해제할 즐겨찾기가 없어요."
                elif not (place := (select_place(items, number, name) if explicit_removal_reference(message, number, name)
                                    else items[0] if len(items) == 1 and not number and not name else None)):
                    reply = "어느 즐겨찾기를 해제할까요? 번호나 이름을 알려주세요.\n" + "\n".join(
                        f"{i}. {item['name']}" for i, item in enumerate(items[:20], 1))
                else:
                    if demo:
                        demo_delete_favorite(place["place_key"])
                    else:
                        store.call("/rest/v1/parking_favorites?place_key=eq." + place["place_key"], method="DELETE", token=session["access_token"], prefer="return=minimal")
                    reply = f"{place['name']}을(를) 즐겨찾기에서 삭제했어요."
                    extra["favorites_changed"] = True
            elif action == "favorite_view":
                reply = "즐겨찾기 목록을 보여드릴게요."
                extra["open_favorites"] = True
            elif action == "save_preferences":
                location = answer.get("location") or previous_view.get("location", "")
                same_location = "".join(location.split()) == "".join(previous_view.get("location", "").split())
                kind = previous_view.get("place_type", "all") if same_location else answer.get("place_type", "all")
                if not location or len(location) > 100 or kind not in PLACE_TYPES:
                    reply = "기본 검색으로 저장할 지역을 먼저 알려주세요."
                else:
                    if demo:
                        session["demo_preferences"] = {"location": location, "place_type": kind}
                    else:
                        store.save_preferences(session["access_token"], user["id"], location, kind)
                        store.record(user["id"], "save", "success")
                    reply = f"{location}을(를) 기본 검색 위치로 저장했어요."
                    extra["preferences"] = {"location": location, "place_type": kind}
            elif action == "theme":
                theme = answer.get("theme")
                if theme not in ("dark", "light"):
                    reply = "다크 모드와 화이트 모드 중 어떤 화면을 원하세요?"
                else:
                    extra["theme"] = theme
                    reply = "다크 모드로 바꿨어요." if theme == "dark" else "화이트 모드로 바꿨어요."
            elif action == "map_select":
                place = select_place(context_places, answer.get("number", 0), answer.get("target_name", ""), default_first=True)
                if not place or place.get("lat") is None or place.get("lon") is None:
                    reply = "지도에서 볼 주차장을 먼저 검색하고 이름이나 번호를 알려주세요."
                else:
                    if previous_view and previous_view.get("places"):
                        extra["search"] = client_search_view(previous_view, user, full_access=full_access)
                    extra["map_index"] = context_places.index(place)
                    reply = f"지도에서 {place['name']} 위치를 보여드릴게요."
            elif action == "map_zoom":
                direction = answer.get("direction")
                if direction in ("in", "out"):
                    extra["map_zoom"] = direction
                    reply = "지도를 확대했어요." if direction == "in" else "지도를 축소했어요."
                else:
                    reply = "지도를 확대할까요, 축소할까요?"
            elif action == "guide":
                direction = answer.get("direction")
                if direction in ("next", "previous", "play"):
                    extra["guide"] = direction
                    reply = "서비스 안내를 조작할게요."
                else:
                    reply = "서비스 안내를 재생하거나 이전·다음 단계로 이동할 수 있어요."
            elif action == "open_source":
                extra["link"] = "https://www.data.go.kr/data/15012896/standard.do"
                reply = "주차장 데이터 출처를 열 수 있는 링크예요."
            elif action == "navigate":
                page = answer.get("page")
                if page == "login" and user:
                    reply = "이미 로그인되어 있어요. 원하시는 기능을 말씀해 주세요."
                elif page == "admin" and demo:
                    extra["navigate"] = url_for(".admin_demo")
                    reply = "체험용 관리자 대시보드로 이동할게요."
                elif page == "admin" and (not user or not store.is_admin(session["access_token"])):
                    reply = "관리자 화면은 관리자 계정으로 로그인해야 열 수 있어요."
                elif page in ("home", "login", "signup", "admin"):
                    extra["navigate"] = (url_for(".parking", from_chat="1") if page == "home" else
                                         url_for(".admin") if page == "admin" else url_for(".account", mode=page))
                    reply = {"home": "검색 화면으로 이동할게요.", "login": "로그인 화면으로 이동할게요.", "signup": "회원가입 화면으로 이동할게요.", "admin": "관리자 화면으로 이동할게요."}[page]
                else:
                    reply = "어느 화면으로 이동할까요?"
            elif action == "logout":
                exit_phrase = re.search(r"(로그\s*아웃|sign\s*out|log\s*out)", message, re.I) or (
                    demo and re.search(r"(?:체험|테스트(?:\s*모드)?)\s*종료", message)
                )
                if not exit_phrase or re.search(r"(하지\s*마|하지\s*말|말고|취소|방법|어떻게|알려|설명|궁금|\?)", message):
                    reply = "테스트 모드를 종료하려면 ‘테스트 종료’라고 말씀해 주세요." if demo else "로그아웃을 원하시면 말씀해 주세요."
                else:
                    reply = "로그아웃했어요." if user else ("테스트 모드를 종료했어요." if demo else "이미 로그아웃되어 있어요.")
                    extra["navigate"] = url_for(".parking", from_chat="1")
            elif action in ("admin_grant", "admin_revoke"):
                raw_target = (answer.get("email") or answer.get("user_id", "")).strip()
                target = raw_target
                if not store.is_owner(session["access_token"]):
                    reply = "관리자 권한은 최고 관리자만 변경할 수 있어요."
                elif not target or target.casefold() not in message.casefold():
                    reply = "권한을 변경할 사용자의 가입 이메일을 메시지에 직접 적어 주세요."
                elif re.search(r"(하지\s*마|하지\s*말|말고|취소|금지)", message) or not re.search(r"(관리자|admin)", message, re.I) or not re.search(r"(부여|추가|지정|줘|해제|회수|제거|삭제)", message):
                    reply = "관리자 권한을 부여할지 해제할지 명확히 말씀해 주세요."
                elif action == "admin_grant" and re.search(r"(해제|회수|제거|삭제)", message):
                    reply = "관리자 권한 변경 요청을 다시 확인해 주세요."
                elif action == "admin_revoke" and not re.search(r"(해제|회수|제거|삭제)", message):
                    reply = "관리자 권한 변경 요청을 다시 확인해 주세요."
                else:
                    target_label = raw_target
                    if "@" in target:
                        target = store.user_id_by_email(target)
                        if not target:
                            reply = "가입된 계정을 찾지 못했어요. 이메일을 확인해 주세요."
                            session["assistant_history"] = (history + [{"role": "user", "text": message}, {"role": "model", "text": reply}])[-6:]
                            return jsonify(message=reply, remaining=remaining)
                    try:
                        target = str(UUID(target))
                    except ValueError:
                        reply = "사용자 ID 형식을 확인해 주세요."
                    else:
                        if action == "admin_revoke" and target == user["id"]:
                            reply = "최고 관리자 본인의 권한은 해제할 수 없어요."
                        else:
                            action_label = "관리자 권한 부여" if action == "admin_grant" else "관리자 권한 해제"
                            confirm_token = store_pending_admin_action(session.sid, action, target, target_label)
                            display = f"{target_label} ({target})" if target_label != target else target
                            reply = f"최고 관리자 확인이 필요해요.\n대상: {display}\n동작: {action_label}\n아래 버튼으로 확인해 주세요."
                            extra["admin_confirmation"] = {
                                "token": confirm_token,
                                "action": action,
                                "action_label": action_label,
                                "target_id": target,
                                "target_label": target_label,
                            }
            else:
                reply = "요청을 처리하지 못했어요. 다시 말씀해 주세요."
        except (store.SupabaseError, KeyError, TypeError):
            return jsonify(message="요청을 처리하지 못했습니다. 잠시 후 다시 시도해 주세요.", remaining=remaining), 503
        session["assistant_history"] = (history + [{"role": "user", "text": message}, {"role": "model", "text": reply}])[-6:]
        if action == "logout" and extra.get("navigate"):
            if user:
                clear_login(user)
            elif demo:
                old_sid = session.sid
                session.clear()
                session.rotate()
                form_token()
                _clear_demo_favorites(old_sid)
                session["reset_chat_storage"] = True
        return jsonify(message=reply, remaining=remaining, **extra)
    location, kind = answer["location"], answer["place_type"]
    provider_calls.set(0)
    try:
        places, center = nearby_parking(location, kind, limit=None if full_access else 5)
        view = {**search_view(location, kind, center, places), "radius": 3}
        session["search_view"] = view
        if not demo:
            store.record(user["id"] if user else None, "search", "success", len(places), provider_calls.get())
    except LocationNotFoundError as error:
        if not demo:
            store.record(user["id"] if user else None, "search", "failure", calls=provider_calls.get())
        return jsonify(message=str(error), places=[], remaining=remaining), 404
    except ParkingProviderError as error:
        if not demo:
            store.record(user["id"] if user else None, "search", "failure", calls=provider_calls.get())
        return jsonify(message=str(error), remaining=remaining), 503
    extra = {}
    favorite_requested = answer.get("favorite_after_search", False)
    canceled = re.search(r"(하지\s*마|하지\s*말|말고|취소)", message)
    if favorite_requested and places and not canceled:
        place = select_place(places, answer.get("number", 0), answer.get("target_name", ""), default_first=True)
        if not place:
            reply = f"'{location}'에서 주차장을 찾았어요. 찜할 주차장 이름이나 번호를 알려주세요."
        elif full_access:
            favorite = {key: place[key] for key in ("name", "area", "lat", "lon")}
            try:
                outcome = demo_add_favorite(favorite) if demo else add_favorite(user, session["access_token"], favorite)
                feedback = favorite_feedback(favorite, outcome)
                reply = f"'{location}'에서 찾은 주차장이에요. {feedback['place_name']} · {feedback['result_label']}"
                if outcome["result"] != "limit_reached":
                    extra["favorites_changed"] = True
                    extra["favorite_feedback"] = feedback
                else:
                    reply += f" ({feedback['next_action']})"
            except store.SupabaseError:
                reply = f"'{location}'에서 주차장은 찾았지만 찜 저장에 실패했어요. 다시 시도해 주세요."
        else:
            session["pending_favorite"] = {key: place[key] for key in ("name", "area", "lat", "lon")}
            reply = f"'{location}'에서 찾은 {place['name']}을(를) 찜할게요. 로그인하면 자동으로 저장됩니다."
            extra["navigate"] = url_for(".account", mode="login")
    elif favorite_requested and canceled and places:
        reply = f"'{location}'에서 주차장을 찾았어요. 요청하신 대로 즐겨찾기는 추가하지 않았습니다."
    elif not places:
        reply = f"'{location}'에서 3km 이내에 조건에 맞는 무료 주차장을 찾지 못했어요. 다른 위치나 유형으로 검색해 보세요."
    else:
        reply = f"'{location}'에서 가까운 무료 주차장이에요. 직선거리 기준이며 실제 이용 가능 여부는 현장에서 확인해 주세요."
    session["assistant_history"] = (history + [{"role": "user", "text": message},
                                    {"role": "model", "text": reply}])[-6:]
    return jsonify(message=reply, places=places[:3], remaining=remaining, search=client_search_view(view, user, full_access=full_access), **extra)


PRESENTATION_DIR = Path(__file__).resolve().parent / "presentation"
PRESENTATION_SLIDES = 6
PRESENTATION_SCENARIOS = frozenset({"search", "map", "account", "email"})
PRESENTATION_IMAGES = frozenset({
    "01_home_search.png",
    "01a_home_start.png",
    "01c_gangnam_5km.png",
    "02_demo_mode_features.png",
    "02b_demo_dark.png",
    "03_demo_admin.png",
    "03b_demo_admin_sec.png",
})


def _presentation_db():
    db = current_app.session_interface.db(current_app)
    db.execute("""CREATE TABLE IF NOT EXISTS presentation_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        active INTEGER NOT NULL DEFAULT 0,
        slide INTEGER NOT NULL DEFAULT 0,
        flow_scenario TEXT NOT NULL DEFAULT 'search',
        flow_step INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL DEFAULT 0
    )""")
    for col_sql in (
        "ALTER TABLE presentation_state ADD COLUMN flow_scenario TEXT NOT NULL DEFAULT 'search'",
        "ALTER TABLE presentation_state ADD COLUMN flow_step INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            db.execute(col_sql)
        except Exception:
            pass
    return db


def get_presentation_state():
    cache_key = str(current_app.instance_path)
    with _pres_lock:
        cached = _pres_cache.get(cache_key)
        if cached is not None:
            return dict(cached)
        with closing(_presentation_db()) as db:
            row = db.execute(
                "SELECT active, slide, flow_scenario, flow_step, updated_at FROM presentation_state WHERE id = 1"
            ).fetchone()
        if not row:
            state = {
                "active": False,
                "slide": 0,
                "total_slides": PRESENTATION_SLIDES,
                "flow_scenario": "search",
                "flow_step": 0,
                "updated_at": 0.0,
            }
        else:
            slide = max(0, min(PRESENTATION_SLIDES - 1, int(row[1])))
            scenario = row[2] if row[2] in PRESENTATION_SCENARIOS else "search"
            flow_step = max(0, min(5, int(row[3])))
            state = {
                "active": bool(row[0]),
                "slide": slide,
                "total_slides": PRESENTATION_SLIDES,
                "flow_scenario": scenario,
                "flow_step": flow_step,
                "updated_at": float(row[4]),
            }
        _pres_cache[cache_key] = dict(state)
        return state


def set_presentation_state(active=None, slide=None, step=None, flow_scenario=None, flow_step=None):
    cache_key = str(current_app.instance_path)
    now_ts = datetime.now(timezone.utc).timestamp()
    with _pres_lock:
        with closing(_presentation_db()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT active, slide, flow_scenario, flow_step FROM presentation_state WHERE id = 1"
            ).fetchone()
            cur_active = bool(row[0]) if row else False
            cur_slide = int(row[1]) if row else 0
            cur_scenario = row[2] if (row and row[2] in PRESENTATION_SCENARIOS) else "search"
            cur_fstep = int(row[3]) if row else 0
            next_active = cur_active if active is None else bool(active)
            if slide is not None:
                next_slide = max(0, min(PRESENTATION_SLIDES - 1, int(slide)))
            elif step is not None:
                next_slide = max(0, min(PRESENTATION_SLIDES - 1, cur_slide + int(step)))
            else:
                next_slide = max(0, min(PRESENTATION_SLIDES - 1, cur_slide))
            next_scenario = flow_scenario if flow_scenario in PRESENTATION_SCENARIOS else cur_scenario
            next_fstep = max(0, min(5, int(flow_step))) if flow_step is not None else cur_fstep
            db.execute(
                "INSERT INTO presentation_state (id, active, slide, flow_scenario, flow_step, updated_at) "
                "VALUES (1, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET active = excluded.active, slide = excluded.slide, "
                "flow_scenario = excluded.flow_scenario, flow_step = excluded.flow_step, updated_at = excluded.updated_at",
                (1 if next_active else 0, next_slide, next_scenario, next_fstep, now_ts),
            )
            db.commit()
        state = {
            "active": next_active,
            "slide": next_slide,
            "total_slides": PRESENTATION_SLIDES,
            "flow_scenario": next_scenario,
            "flow_step": next_fstep,
            "updated_at": now_ts,
        }
        _pres_cache[cache_key] = dict(state)
        return state


def _verify_presentation_admin():
    """Verify real admin for presentation remote with 5s fast cache, cleared immediately on admin changes."""
    import time as _time
    token = session.get("access_token")
    if not token:
        abort(401)
    cache_key = (session.sid, hashlib.sha256(token.encode("utf-8")).hexdigest())
    now_mono = _time.monotonic()
    with _pres_lock:
        epoch_before = _admin_cache_epoch
        exp = _admin_fast_cache.get(cache_key, 0.0)
    if exp > now_mono:
        return
    user = current_user()
    if not user:
        abort(401)
    try:
        if not store.is_admin(session["access_token"]):
            abort(403)
    except store.SupabaseError:
        abort(503, "관리자 권한을 확인하지 못했습니다.")
    fresh_key = (session.sid, hashlib.sha256(session["access_token"].encode("utf-8")).hexdigest())
    with _pres_lock:
        if _admin_cache_epoch == epoch_before:
            if len(_admin_fast_cache) > 64:
                _admin_fast_cache.clear()
            _admin_fast_cache[fresh_key] = now_mono + 5.0


@parking_demo.get("/pitch/")
@parking_demo.get("/pitch")
def pitch_deck():
    html_path = PRESENTATION_DIR / "index.html"
    if not html_path.is_file():
        abort(404, "발표 자료를 찾을 수 없습니다.")
    is_pitch_admin = False
    user = current_user()
    if user:
        try:
            is_pitch_admin = bool(store.is_admin(session["access_token"]))
        except store.SupabaseError:
            is_pitch_admin = False
    cfg = {
        "isAdmin": is_pitch_admin,
        "csrfToken": form_token() if is_pitch_admin else "",
        "controlUrl": url_for(".control_presentation"),
        "statusUrl": url_for(".presentation_status"),
        "state": get_presentation_state(),
    }
    html = html_path.read_text(encoding="utf-8")
    inject = f"<script>window.__PITCH_CONFIG__ = {json.dumps(cfg, ensure_ascii=False)};</script>\n</head>"
    html = html.replace("</head>", inject, 1)
    response = current_app.response_class(html, mimetype="text/html; charset=utf-8")
    response.headers["Cache-Control"] = "no-store"
    return response


@parking_demo.get("/pitch/img/<filename>")
def pitch_image(filename):
    if filename not in PRESENTATION_IMAGES:
        abort(404)
    img_dir = PRESENTATION_DIR / "img"
    if not (img_dir / filename).is_file():
        abort(404)
    response = send_from_directory(img_dir, filename, mimetype="image/png", max_age=3600)
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


@parking_demo.get("/presentation/status")
def presentation_status():
    return jsonify(get_presentation_state())


@parking_demo.post("/admin/presentation")
def control_presentation():
    check_form_token()
    _verify_presentation_admin()
    action = request.form.get("action", "").strip()
    if action == "start":
        slide_raw = request.form.get("slide", "").strip()
        slide_val = int(slide_raw) if slide_raw.isdigit() else 0
        state = set_presentation_state(active=True, slide=slide_val)
    elif action == "stop":
        state = set_presentation_state(active=False)
    elif action == "prev":
        state = set_presentation_state(step=-1)
    elif action == "next":
        state = set_presentation_state(step=1)
    elif action == "goto":
        slide_raw = request.form.get("slide", "").strip()
        if not slide_raw.isdigit():
            abort(400, "올바른 슬라이드 번호를 선택해 주세요.")
        state = set_presentation_state(slide=int(slide_raw))
    elif action == "flow":
        sc = request.form.get("flow_scenario", "").strip()
        fstep_raw = request.form.get("flow_step", "").strip()
        if sc not in PRESENTATION_SCENARIOS or not fstep_raw.isdigit():
            abort(400, "올바른 작동 방식 단계 요청이 아닙니다.")
        state = set_presentation_state(flow_scenario=sc, flow_step=int(fstep_raw))
    else:
        abort(400, "올바른 발표 제어 요청이 아닙니다.")
    wants_json = request.headers.get("X-Requested-With") == "fetch" or (
        request.accept_mimetypes.best_match(("application/json", "text/html")) == "application/json"
    )
    if wants_json:
        return jsonify(state)
    return redirect(url_for(".admin"), code=303)
