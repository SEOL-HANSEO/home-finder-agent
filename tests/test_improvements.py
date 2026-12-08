"""Regression tests for joint Antigravity + Codex review improvements."""
from contextlib import closing
from datetime import datetime, timezone
from email.headerregistry import Address
import io
import json
from pathlib import Path
import smtplib
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from flask import Flask
from werkzeug.exceptions import InternalServerError, ServiceUnavailable, TooManyRequests

import ai_assistant
from app import app as production_app
import nearby
import parking_demo as demo_mod
from parking_demo import parking_demo
import parking_fee_alerts
import parking_fee_mail
import parking_provider
import security_agent
from server_session import SQLiteSessionInterface
import supabase_store as store


USER = {"id": "00000000-0000-0000-0000-000000000001", "email": "user@example.com"}


class ErrorPageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        instance = patch.object(production_app, "instance_path", tmp.name)
        instance.start()
        self.addCleanup(instance.stop)
        self.client = production_app.test_client()

    def test_html_errors_keep_status_and_offer_recovery(self):
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "test-token"
        with patch("parking_demo.check_rate_limit", side_effect=TooManyRequests(retry_after=30)):
            limited = self.client.post("/", data={"form_token": "test-token", "action": "search",
                                                  "location": "서울역", "place_type": "all"})
        self.assertEqual(limited.headers["Retry-After"], "30")
        with patch("parking_demo.current_user", side_effect=InternalServerError("internal-only detail")):
            failed = self.client.get("/")
        self.assertNotIn("internal-only detail", failed.get_data(as_text=True))
        with patch("parking_demo.current_user", side_effect=ServiceUnavailable()):
            unavailable = self.client.get("/")
        cases = (
            (self.client.post("/", data={"form_token": "test-token"}), 400, "요청 내용을 확인해 주세요"),
            (self.client.get("/admin"), 401, "로그인 후 이용할 수 있어요"),
            (self.client.post("/"), 403, "화면이 만료됐을 수 있어요"),
            (self.client.get("/does-not-exist-404-check"), 404, "페이지를 찾을 수 없어요"),
            (limited, 429, "요청이 너무 많아요"),
            (failed, 500, "서비스에 문제가 생겼어요"),
            (unavailable, 503, "지금은 서비스를 이용하기 어려워요"),
        )
        for response, status, message in cases:
            with self.subTest(status=status):
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.mimetype, "text/html")
                body = response.get_data(as_text=True)
                self.assertIn(message, body)
                self.assertIn('href="/">홈으로 돌아가기', body)
                self.assertIn("parking-theme", body)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                if status == 401:
                    self.assertIn('href="/account/login">로그인', body)

    def test_api_errors_and_explicit_json_accept_use_message_payloads(self):
        cases = (
            (self.client.get("/favorites"), 401),
            (self.client.get("/favorites/unknown"), 404),
            (self.client.post("/assistant"), 403),
            (self.client.post("/admin/chat-confirm"), 403),
            (self.client.get("/unknown", headers={"Accept": "application/json"}), 404),
        )
        for response, status in cases:
            with self.subTest(status=status):
                self.assertEqual(response.status_code, status)
                self.assertIsInstance(response.get_json()["message"], str)


class JointReviewImprovementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = Flask(
            __name__,
            instance_path=self.tmp.name,
            template_folder=str(Path(__file__).resolve().parents[1] / "templates"),
        )
        self.app.secret_key = "test-secret"
        self.app.session_interface = SQLiteSessionInterface()
        self.app.register_blueprint(parking_demo)
        self.app.testing = True
        self.client = self.app.test_client()
        nearby._geocode_cache.clear()
        parking_provider.clear_cache()

    def tearDown(self):
        nearby._geocode_cache.clear()
        parking_provider.clear_cache()

    def _session_cookie(self):
        cookie = self.client.get_cookie("session")
        return cookie.value if cookie else None

    @patch("parking_demo.store.record")
    @patch("parking_demo.store.preferences", return_value=[])
    @patch("parking_demo.store.is_admin", return_value=False)
    @patch("parking_demo.store.get_user", return_value=USER)
    def test_logout_rotates_and_deletes_old_authenticated_session(self, get_user, is_admin, preferences, record):
        with self.client.session_transaction() as session:
            session["access_token"] = "secret-token"
            session["parking_form_token"] = "csrf-token"
            session["assistant_history"] = [{"role": "user", "text": "강남역"}]
        old_sid = self._session_cookie()
        self.assertIsNotNone(old_sid)

        response = self.client.post("/", data={"form_token": "csrf-token", "action": "logout"})
        self.assertEqual(response.status_code, 303)
        new_sid = self._session_cookie()
        self.assertIsNotNone(new_sid)
        self.assertNotEqual(new_sid, old_sid)

        db_path = Path(self.tmp.name) / "sessions.sqlite3"
        with closing(sqlite3.connect(db_path)) as db:
            old_row = db.execute("SELECT sid FROM sessions WHERE sid = ?", (old_sid,)).fetchone()
            new_row = db.execute("SELECT data FROM sessions WHERE sid = ?", (new_sid,)).fetchone()
        self.assertIsNone(old_row)
        self.assertIsNotNone(new_row)
        data = json.loads(new_row[0])
        self.assertNotIn("access_token", data)
        self.assertEqual(data["assistant_history"], [{"role": "user", "text": "강남역"}])

    @patch("parking_demo.ai_assistant.configured", return_value=False)
    @patch("parking_demo.consume_ai_quota")
    @patch("parking_demo.store.is_owner", return_value=False)
    @patch("parking_demo.store.is_admin", return_value=True)
    @patch("parking_demo.store.get_user", return_value=USER)
    @patch("parking_demo.store.call")
    def test_admin_survives_missing_activity_table_and_skips_quota_when_ai_unconfigured(
        self, call, get_user, is_admin, is_owner, quota, configured
    ):
        with self.client.session_transaction() as session:
            session["access_token"] = "admin-token"
            session["parking_form_token"] = "csrf-token"

        def api(path, **kwargs):
            if "parking_admin_activity" in path:
                raise store.SupabaseError(404)
            if "parking_audit" in path:
                return [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "actor_alias": "guest", "action": "search", "outcome": "success", "result_count": 2, "provider_calls": 1}]
            if "parking_ai_report_runs" in path and kwargs.get("method") == "POST":
                return [{**kwargs["body"], "created_at": "2026-01-01T00:00:00Z"}]
            return []

        call.side_effect = api
        response = self.client.get("/admin")
        self.assertEqual(response.status_code, 200)
        quota.assert_not_called()
        self.assertIn("관리자 대시보드".encode(), response.data)

    @patch("parking_demo.store.setting", side_effect=lambda name: "dotenv-kakao-key" if name == "KAKAO_MAP_JAVASCRIPT_KEY" else "")
    def test_kakao_map_key_uses_store_setting(self, setting_mock):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"appkey=dotenv-kakao-key", response.data)

    @patch("parking_demo.store.record")
    @patch("nearby.urlopen")
    def test_location_not_found_returns_404_instead_of_503(self, fetch, record):
        fetch.side_effect = [
            io.BytesIO(b"[]"),
            io.BytesIO(json.dumps({"features": []}).encode()),
        ]
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "csrf-token"
        response = self.client.post(
            "/",
            data={"form_token": "csrf-token", "action": "search", "location": "존재하지않는외계주차장12345", "place_type": "all"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertIn("검색 위치를 찾지 못했습니다".encode(), response.data)

    def test_geocode_normalizes_and_cache_hits_do_not_block_on_slow_lookup(self):
        nearby._cache_set(nearby._normalize_location("강남역"), (37.4979, 127.0276))
        started = threading.Event()
        release = threading.Event()

        def slow_urlopen(req, timeout=10):
            started.set()
            release.wait(timeout=3)
            return io.BytesIO(json.dumps([{"lat": "35.1578", "lon": "129.0591"}]).encode())

        result_holder = {}
        with patch("nearby.urlopen", side_effect=slow_urlopen):
            worker = threading.Thread(target=lambda: result_holder.setdefault("slow", nearby.geocode("부산 서면")))
            worker.start()
            self.assertTrue(started.wait(timeout=2))
            try:
                # Cached lookup with extra whitespace must succeed immediately while slow request is in flight.
                self.assertEqual(nearby.geocode("  강남역  "), (37.4979, 127.0276))
            finally:
                release.set()
                worker.join(timeout=3)
        self.assertEqual(result_holder["slow"], (35.1578, 129.0591))

    def test_parking_provider_ttl_cache_avoids_repeated_fetches_and_isolates_mutations(self):
        sample_rows = [
            {
                "parkingchrgeInfo": "무료",
                "prkplceType": "노외",
                "prkplceNm": "중앙 무료주차장",
                "rdnmadr": "서울특별시 중구 세종대로 1",
                "latitude": "37.5665",
                "longitude": "126.9780",
                "referenceDate": "2026-11-01",
                "instt_nm": "서울시",
                "prkcmprt": "50",
            }
        ]
        with patch("parking_provider.parking_rows", return_value=iter(sample_rows)) as rows_mock:
            first = parking_provider.search_parking("", "all")
            first[0]["distance_km"] = 999.9
            second = parking_provider.search_parking("", "off_street")
            self.assertEqual(rows_mock.call_count, 1)
            self.assertEqual(len(second), 1)
            self.assertNotIn("distance_km", second[0])
            # Stale-while-revalidate: expired fresh TTL still serves cached rows immediately and refreshes in background
            import time as _time
            refreshed = threading.Event() if hasattr(self, "_t") else __import__("threading").Event()
            updated_rows = [{**sample_rows[0], "prkplceNm": "갱신된 무료주차장"}]

            def fake_bg_rows(fee=None):
                refreshed.set()
                return iter(updated_rows)

            parking_provider._free_cache_expires = _time.monotonic() - 1
            parking_provider._free_cache_stale_until = _time.monotonic() + 300
            with patch("parking_provider.parking_rows", side_effect=fake_bg_rows):
                stale_hit = parking_provider.search_parking("", "all")
                self.assertEqual(stale_hit[0]["name"], "중앙 무료주차장")
                self.assertTrue(refreshed.wait(timeout=2))
                for _ in range(40):
                    if parking_provider._free_cache and parking_provider._free_cache[0][2]["name"] == "갱신된 무료주차장":
                        break
                    _time.sleep(0.02)
                self.assertEqual(parking_provider._free_cache[0][2]["name"], "갱신된 무료주차장")

            # Generation guard: a slow background refresh must NOT overwrite a newer foreground fetch or clear_cache()
            bg_started = __import__("threading").Event()
            bg_release = __import__("threading").Event()

            def slow_bg_rows(fee=None):
                bg_started.set()
                bg_release.wait(timeout=2)
                return iter([{**sample_rows[0], "prkplceNm": "느린 구버전"}])

            parking_provider._free_cache_expires = _time.monotonic() - 1
            parking_provider._free_cache_stale_until = _time.monotonic() + 300
            with patch("parking_provider.parking_rows", side_effect=slow_bg_rows):
                parking_provider.search_parking("", "all")
                self.assertTrue(bg_started.wait(timeout=2))
            # While slow background refresh is blocked, expire stale window and run foreground fetch
            parking_provider._free_cache_expires = _time.monotonic() - 2
            parking_provider._free_cache_stale_until = _time.monotonic() - 1
            with patch("parking_provider.parking_rows", return_value=iter([{**sample_rows[0], "prkplceNm": "최신 포그라운드"}])):
                fg = parking_provider.search_parking("", "all")
                self.assertEqual(fg[0]["name"], "최신 포그라운드")
            bg_release.set()
            _time.sleep(0.08)
            self.assertEqual(parking_provider._free_cache[0][2]["name"], "최신 포그라운드")

    def test_templates_preserve_server_navigate_and_kakao_map_guards(self):
        root = Path(__file__).resolve().parents[1] / "templates"
        chat_html = (root / "_chat_widget.html").read_text(encoding="utf-8")
        self.assertIn("else if (!payload.navigate) payload.navigate =", chat_html)
        self.assertIn("pending: true", chat_html)
        self.assertIn("filter((entry) => !entry.pending)", chat_html)
        self.assertIn("if (data && data.safety_blocked) userEntry.text =", chat_html)
        self.assertIn("if (payload.admin_confirmation) state.messages.forEach", chat_html)
        demo_html = (root / "parking_demo.html").read_text(encoding="utf-8")
        self.assertIn("activeInfoWindow", demo_html)
        self.assertIn("fallbackToLeaflet", demo_html)
        self.assertIn("box.style.color = '#0f241f'", demo_html)
        admin_html = (root / "admin.html").read_text(encoding="utf-8")
        self.assertNotIn("차단된 내용 발췌", admin_html)

    def test_chat_safety_finding_does_not_store_raw_text_excerpt(self):
        finding = security_agent.chat_safety_finding(
            "a1b2c3d4",
            "비밀번호는 hunter2이고 주소는 서울시 강남구 테헤란로 123, 010-1234-5678",
            datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(finding["rule"], "chat_safety_block")
        self.assertEqual(finding["content_excerpt"], "")
        self.assertNotIn("hunter2", json.dumps(finding, ensure_ascii=False))
        self.assertNotIn("테헤란로", json.dumps(finding, ensure_ascii=False))

    @patch("parking_demo.ai_assistant.configured", return_value=True)
    @patch("parking_demo.ai_assistant.respond", side_effect=ai_assistant.SafetyBlockedError("blocked"))
    @patch("parking_demo.store.call", return_value=2)
    def test_assistant_safety_block_flags_response_for_browser_scrubbing(self, call, respond, configured):
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "csrf-token"
        response = self.client.post("/assistant", data={"form_token": "csrf-token", "message": "차단될 민감 텍스트"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["safety_blocked"])

    @patch("parking_demo.set_administrator")
    @patch("parking_demo.store.is_owner", return_value=True)
    @patch("parking_demo.store.is_admin", return_value=True)
    @patch("parking_demo.store.get_user", return_value=USER)
    def test_admin_chat_confirm_is_atomic_preserves_latest_and_checks_expiry_and_owner(
        self, get_user, is_admin, is_owner, set_admin
    ):
        target = "00000000-0000-0000-0000-000000000002"
        with self.client.session_transaction() as session:
            session["access_token"] = "owner-token"
            session["parking_form_token"] = "csrf-token"
        sid = self._session_cookie()

        # 1) Atomic single-use claim under concurrent threads
        with self.app.app_context():
            race_token = demo_mod.store_pending_admin_action(sid, "admin_grant", target, "friend@example.com")
        barrier = threading.Barrier(2)
        claims = []

        def claim_worker():
            with self.app.app_context():
                barrier.wait()
                claims.append(demo_mod.consume_pending_admin_action(sid, race_token))

        t1 = threading.Thread(target=claim_worker)
        t2 = threading.Thread(target=claim_worker)
        t1.start()
        t2.start()
        t1.join(timeout=3)
        t2.join(timeout=3)
        self.assertEqual(sum(1 for item in claims if item is not None), 1)

        # 2) Clicking a stale/old button must NOT delete the newer pending confirmation
        with self.app.app_context():
            old_token = demo_mod.store_pending_admin_action(sid, "admin_grant", target, "old@example.com")
            new_token = demo_mod.store_pending_admin_action(sid, "admin_grant", target, "new@example.com")
        stale = self.client.post("/admin/chat-confirm", data={
            "form_token": "csrf-token", "confirm_token": old_token, "decision": "confirm",
        })
        self.assertEqual(stale.status_code, 400)
        set_admin.assert_not_called()
        fresh = self.client.post("/admin/chat-confirm", data={
            "form_token": "csrf-token", "confirm_token": new_token, "decision": "confirm",
        })
        self.assertEqual(fresh.status_code, 200)
        self.assertTrue(fresh.json["admin_changed"])
        set_admin.assert_called_once_with(USER, "owner-token", target, True)
        set_admin.reset_mock()

        # 3) Cancel consumes token without applying change, and replay fails
        with self.app.app_context():
            cancel_token = demo_mod.store_pending_admin_action(sid, "admin_grant", target, "friend@example.com")
        canceled = self.client.post("/admin/chat-confirm", data={
            "form_token": "csrf-token", "confirm_token": cancel_token, "decision": "cancel",
        })
        self.assertEqual(canceled.status_code, 200)
        self.assertTrue(canceled.json["canceled"])
        replay = self.client.post("/admin/chat-confirm", data={
            "form_token": "csrf-token", "confirm_token": cancel_token, "decision": "confirm",
        })
        self.assertEqual(replay.status_code, 400)
        set_admin.assert_not_called()

        # 4) Expired pending action fails
        with self.app.app_context():
            expired_token = demo_mod.store_pending_admin_action(sid, "admin_grant", target, "friend@example.com", ttl=-1)
        expired = self.client.post("/admin/chat-confirm", data={
            "form_token": "csrf-token", "confirm_token": expired_token, "decision": "confirm",
        })
        self.assertEqual(expired.status_code, 400)
        set_admin.assert_not_called()

        # 5) Revoked owner rights at confirmation time return 403
        with self.app.app_context():
            recheck_token = demo_mod.store_pending_admin_action(sid, "admin_grant", target, "friend@example.com")
        is_owner.return_value = False
        denied = self.client.post("/admin/chat-confirm", data={
            "form_token": "csrf-token", "confirm_token": recheck_token, "decision": "confirm",
        })
        self.assertEqual(denied.status_code, 403)
        set_admin.assert_not_called()

    def test_favorites_cursor_pagination_reads_beyond_200_items_across_all_paths(self):
        page1 = [
            {
                "place_key": f"{i:064x}",
                "name": f"주차장 {i}",
                "area": f"서울 {i}",
                "lat": 37.5,
                "lon": 127.0,
                "created_at": f"2026-12-01T00:00:{59 - (i // 4):02d}Z",
            }
            for i in range(200)
        ]
        page2 = [
            {
                "place_key": f"{200:064x}",
                "name": "201번째 오래된 주차장",
                "area": "부산 201",
                "lat": 35.1,
                "lon": 129.0,
                "created_at": "2026-11-01T00:00:00Z",
            }
        ]
        # 1) Direct store helper + keyset query check
        with patch("supabase_store.call", side_effect=[page1, page2]) as call:
            all_items = store.list_all_favorites(token="user-token")
            self.assertEqual(len(all_items), 201)
            self.assertEqual(all_items[-1]["name"], "201번째 오래된 주차장")
            self.assertIn("order=created_at.desc,place_key.desc", call.call_args_list[0].args[0])
            self.assertIn("or=(created_at.lt.", call.call_args_list[1].args[0])

        # 2) Email worker owner_favorites reads past 200 items
        user_record = {"id": USER["id"], "email": "owner@example.test", "email_confirmed_at": "2026-12-01T00:00:00Z"}
        with patch("supabase_store.call", side_effect=[user_record, page1, page2]):
            recipient, rows = parking_fee_mail.owner_favorites(USER["id"])
            self.assertEqual(recipient.addr_spec, "owner@example.test")
            self.assertEqual(len(rows), 201)

        # 3) Non-advancing cursor raises SupabaseError instead of looping forever
        with patch("supabase_store.call", side_effect=[page1, page1]):
            with self.assertRaises(store.SupabaseError):
                store.list_all_favorites(token="user-token")

        # 4) Exact cap boundary succeeds when probe returns empty; true overflow raises SupabaseError
        full_page2 = [
            {
                "place_key": f"{200 + i:064x}",
                "name": f"주차장 {200 + i}",
                "area": f"부산 {200 + i}",
                "lat": 35.1,
                "lon": 129.0,
                "created_at": f"2026-11-01T00:00:{59 - (i // 4):02d}Z",
            }
            for i in range(200)
        ]
        with patch("supabase_store.call", side_effect=[page1, full_page2, []]) as exact_call:
            exact_items = store.list_all_favorites(token="user-token", max_pages=2)
            self.assertEqual(len(exact_items), 400)
            self.assertIn("limit=1", exact_call.call_args_list[-1].args[0])
        with patch("supabase_store.call", side_effect=[page1, full_page2, [{"place_key": f"{400:064x}"}]]):
            with self.assertRaises(store.SupabaseError):
                store.list_all_favorites(token="user-token", max_pages=2)

    @patch("parking_demo.store.record")
    @patch("parking_demo.store.call", side_effect=store.SupabaseError(401))
    def test_account_rate_limit_tracks_ip_across_fresh_sessions(self, call, record):
        for _ in range(demo_mod.ACCOUNT_LIMIT_PER_ACTOR):
            client = self.app.test_client()
            with client.session_transaction() as session:
                session["parking_form_token"] = "csrf"
            res = client.post("/account/login", data={"form_token": "csrf", "username": "a@b.com", "password": "password123"})
            self.assertEqual(res.status_code, 400)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["parking_form_token"] = "csrf"
        blocked = client.post("/account/login", data={"form_token": "csrf", "username": "a@b.com", "password": "password123"})
        self.assertEqual(blocked.status_code, 429)

    @patch("parking_demo.store.record")
    @patch("parking_demo.nearby_parking", return_value=([], (37.5, 127.0)))
    @patch("parking_demo.ai_assistant.configured", return_value=True)
    @patch("parking_demo.ai_assistant.respond", return_value={"action": "reply", "reply": "안녕", "location": "", "place_type": "all"})
    @patch("parking_demo.store.call", return_value=2)
    def test_assistant_and_search_use_separate_rate_limit_buckets(self, call, respond, configured, nearby, record):
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "csrf"
        for _ in range(demo_mod.ASSISTANT_LIMIT_PER_SESSION):
            self.assertEqual(self.client.post("/assistant", data={"form_token": "csrf", "message": "안녕"}).status_code, 200)
        self.assertEqual(self.client.post("/assistant", data={"form_token": "csrf", "message": "안녕"}).status_code, 429)
        search_res = self.client.post("/", data={"form_token": "csrf", "action": "search", "location": "서울역", "place_type": "all"})
        self.assertEqual(search_res.status_code, 200)

        # 18 classroom students sharing the same IP all complete search + local demo chat with zero 429
        for i in range(18):
            c = self.app.test_client()
            with c.session_transaction() as s:
                s["parking_form_token"] = f"tok-{i}"
            self.assertEqual(c.post("/", data={"form_token": f"tok-{i}", "action": "search", "location": "서울역", "place_type": "all"}).status_code, 200)
            self.assertEqual(c.post("/demo/mode", data={"form_token": f"tok-{i}", "action": "start"}).status_code, 303)
            c.get("/")
            with c.session_transaction() as s:
                d_tok = s["parking_form_token"]
            self.assertEqual(c.post("/assistant", data={"form_token": d_tok, "message": "다크 모드로 바꿔줘"}).status_code, 200)

    @patch("parking_demo.store.is_admin", return_value=False)
    @patch("parking_demo.store.preferences", return_value=[])
    @patch("parking_demo.store.refresh_session", return_value={"access_token": "fresh-token", "refresh_token": "fresh-refresh"})
    @patch("parking_demo.store.get_user")
    def test_expired_access_token_auto_refreshes_and_rotates_on_failure(self, get_user, refresh, preferences, is_admin):
        with self.client.session_transaction() as session:
            session["access_token"] = "expired-token"
            session["refresh_token"] = "valid-refresh"
        get_user.side_effect = [store.SupabaseError(401), USER]
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        refresh.assert_called_once_with("valid-refresh")
        with self.client.session_transaction() as session:
            self.assertEqual(session["access_token"], "fresh-token")
            self.assertEqual(session["refresh_token"], "fresh-refresh")

        # When refresh also fails with 401, session is cleared and rotated.
        old_sid = self._session_cookie()
        get_user.side_effect = [store.SupabaseError(401)]
        refresh.side_effect = store.SupabaseError(401)
        res2 = self.client.get("/")
        self.assertEqual(res2.status_code, 200)
        self.assertNotEqual(self._session_cookie(), old_sid)
        with self.client.session_transaction() as session:
            self.assertNotIn("access_token", session)

    def test_fee_matching_handles_unique_minor_coordinate_drift_only(self):
        fav = {"name": "과천 주차장", "area": "경기도 과천시 중앙로 1", "lat": 37.43000, "lon": 127.00000}
        key = (parking_fee_alerts.text_key(fav["name"]), parking_fee_alerts.text_key(fav["area"]))
        unique_drift = {key: [((37.43040, 127.00030), "유료", "2026-12-07")]}
        self.assertEqual(parking_fee_alerts.favorite_fee_status(fav, unique_drift), ("paid", "2026-12-07"))
        ambiguous_drift = {key: [
            ((37.43040, 127.00030), "유료", "2026-12-07"),
            ((37.43050, 127.00040), "유료", "2026-12-07"),
        ]}
        self.assertEqual(parking_fee_alerts.favorite_fee_status(fav, ambiguous_drift), ("unknown", ""))

    def test_mail_outbox_releases_pre_send_error_and_prevents_ambiguous_duplicates(self):
        db_path = Path(self.tmp.name) / "outbox.sqlite3"
        # Simulate a legacy database without status column
        with closing(sqlite3.connect(db_path)) as legacy:
            legacy.execute("CREATE TABLE paid_notice (user_id TEXT NOT NULL, place_key TEXT NOT NULL, PRIMARY KEY (user_id, place_key))")
            legacy.commit()
        sender = Address(addr_spec="sender@example.test")
        lot = {"place_key": "a" * 64, "name": "주차장", "area": "과천", "lat": 37.43, "lon": 127.0}
        paid = {(parking_fee_alerts.text_key("주차장"), parking_fee_alerts.text_key("과천")): [((37.43, 127.0), "유료", "2026-12-07")]}

        # 1) Pre-send MailConfigError releases pending claim -> next run retries and succeeds
        with (
            patch("parking_fee_mail.subscriptions", side_effect=lambda: iter((USER["id"],))),
            patch("parking_fee_mail.owner_favorites", return_value=(sender, [lot])),
            patch("parking_fee_mail.build_fee_index", return_value=paid),
            patch("parking_fee_mail.still_subscribed", return_value=True),
            patch("parking_fee_mail.send_gmail", side_effect=[parking_fee_mail.MailConfigError("auth"), None]) as send,
        ):
            self.assertEqual(parking_fee_mail.check_subscriptions(sender, "pw", state_path=db_path), (0, 1))
            self.assertEqual(parking_fee_mail.check_subscriptions(sender, "pw", state_path=db_path), (1, 0))
            self.assertEqual(send.call_count, 2)

        # 2) Ambiguous mid-send SMTPServerDisconnected keeps pending claim -> next run does NOT duplicate
        lot2 = {"place_key": "b" * 64, "name": "주차장2", "area": "과천", "lat": 37.43, "lon": 127.0}
        paid2 = {(parking_fee_alerts.text_key("주차장2"), parking_fee_alerts.text_key("과천")): [((37.43, 127.0), "유료", "2026-12-07")]}
        with (
            patch("parking_fee_mail.subscriptions", side_effect=lambda: iter((USER["id"],))),
            patch("parking_fee_mail.owner_favorites", return_value=(sender, [lot2])),
            patch("parking_fee_mail.build_fee_index", return_value=paid2),
            patch("parking_fee_mail.still_subscribed", return_value=True),
            patch("parking_fee_mail.send_gmail", side_effect=smtplib.SMTPServerDisconnected("drop")) as send,
        ):
            self.assertEqual(parking_fee_mail.check_subscriptions(sender, "pw", state_path=db_path), (0, 1))
            self.assertEqual(parking_fee_mail.check_subscriptions(sender, "pw", state_path=db_path), (0, 0))
            self.assertEqual(send.call_count, 1)

        # 3) Pending row recovers once the lot becomes free again, and explicit 4xx SMTP rejection retries
        free2 = {(parking_fee_alerts.text_key("주차장2"), parking_fee_alerts.text_key("과천")): [((37.43, 127.0), "무료", "2026-12-08")]}
        with (
            patch("parking_fee_mail.subscriptions", side_effect=lambda: iter((USER["id"],))),
            patch("parking_fee_mail.owner_favorites", return_value=(sender, [lot2])),
            patch("parking_fee_mail.build_fee_index", side_effect=[free2, paid2, paid2]),
            patch("parking_fee_mail.still_subscribed", return_value=True),
            patch("parking_fee_mail.send_gmail", side_effect=[smtplib.SMTPDataError(421, b"try again"), None]) as send,
        ):
            self.assertEqual(parking_fee_mail.check_subscriptions(sender, "pw", state_path=db_path), (0, 0))
            self.assertEqual(parking_fee_mail.check_subscriptions(sender, "pw", state_path=db_path), (0, 1))
            self.assertEqual(parking_fee_mail.check_subscriptions(sender, "pw", state_path=db_path), (1, 0))
            self.assertEqual(send.call_count, 2)

    def test_stale_session_save_preserves_newer_refreshed_tokens_and_logout_works_during_outage(self):
        with self.client.session_transaction() as session:
            session["access_token"] = "old-token"
            session["refresh_token"] = "old-refresh"
            session["parking_form_token"] = "csrf"
        sid = self._session_cookie()
        # Simulate another concurrent request refreshing tokens in SQLite to token_version=1
        with self.app.app_context():
            ver = demo_mod._persist_refreshed_tokens(sid, "new-token", "new-refresh")
            self.assertEqual(ver, 1)
            # Stale session copy with token_version=0 saves an unrelated field; must NOT revert tokens
            stale = self.app.session_interface.open_session(self.app, type("Req", (), {"cookies": {"session": sid}})())
            stale["access_token"] = "old-token"
            stale["refresh_token"] = "old-refresh"
            stale["token_version"] = 0
            stale["other"] = "kept"
            resp = self.app.response_class("ok")
            self.app.session_interface.save_session(self.app, stale, resp)
            reloaded = demo_mod._reload_sid_data(sid)
            self.assertEqual(reloaded["access_token"], "new-token")
            self.assertEqual(reloaded["refresh_token"], "new-refresh")
            self.assertEqual(reloaded["other"], "kept")

        # Logout succeeds locally even if Supabase get_user returns 503
        with patch("parking_demo.store.get_user", side_effect=store.SupabaseError(503)), patch("parking_demo.store.record"):
            res = self.client.post("/", data={"form_token": "csrf", "action": "logout"})
            self.assertEqual(res.status_code, 303)
            self.assertNotEqual(self._session_cookie(), sid)
            with self.client.session_transaction() as session:
                self.assertNotIn("access_token", session)

    @patch("parking_demo.store.call")
    def test_demo_admin_preview_is_read_only_without_db_calls_and_real_admin_stays_locked(self, call):
        res = self.client.get("/demo/admin")
        self.assertEqual(res.status_code, 200)
        body = res.data.decode("utf-8")
        self.assertIn("체험용 샘플", body)
        self.assertNotIn('name="action" value="grant_admin"', body)
        call.assert_not_called()

        locked = self.client.get("/admin")
        self.assertEqual(locked.status_code, 401)
        call.assert_not_called()

    def test_whitespace_location_and_invalid_type_return_specific_messages(self):
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "csrf"
        blank = self.client.post("/", data={"form_token": "csrf", "action": "search", "location": "   ", "place_type": "all"})
        self.assertEqual(blank.status_code, 400)
        self.assertIn("검색할 지역이나 주소를 입력해 주세요.", blank.data.decode("utf-8"))

        bad_type = self.client.post("/", data={"form_token": "csrf", "action": "search", "location": "서울역", "place_type": "invalid"})
        self.assertEqual(bad_type.status_code, 400)
        self.assertIn("주차장 유형을 확인해 주세요.", bad_type.data.decode("utf-8"))

    def test_guest_home_shows_demo_admin_link_fee_alert_sample_and_trust_footer(self):
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        body = res.data.decode("utf-8")
        self.assertIn("/demo/admin", body)
        self.assertIn("/demo/mode", body)
        self.assertIn("체험 예시 (샘플)", body)
        self.assertIn("실시간 빈자리 정보는 제공되지 않으며", body)
        self.assertIn("Google Gemini", body)

    @patch("parking_demo.ai_assistant.configured", return_value=True)
    @patch("parking_demo.nearby_parking")
    @patch("parking_demo.store.call")
    def test_guest_demo_mode_unlocks_all_features_in_session_without_touching_real_db_or_admin(
        self, call, nearby, configured
    ):
        # CSRF required to toggle demo mode
        self.assertEqual(self.client.post("/demo/mode", data={"action": "start"}).status_code, 403)
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "csrf"
            session["assistant_history"] = [{"role": "user", "text": "이전 대화"}]
            session["search_view"] = {"location": "서울역", "place_type": "off_street", "radius": 5, "center": [37.55, 126.97], "places": []}
        old_sid = self._session_cookie()
        start = self.client.post("/demo/mode", data={"form_token": "csrf", "action": "start"})
        self.assertEqual(start.status_code, 303)
        self.assertNotEqual(self._session_cookie(), old_sid)

        # Starting demo clears server history, triggers browser storage reset, and preserves prior search criteria
        home = self.client.get("/?demo=1")
        self.assertEqual(home.status_code, 200)
        home_text = home.data.decode("utf-8")
        self.assertIn("테스트 모드 중", home_text)
        self.assertIn("resetChatStorage = true", home_text)
        self.assertIn("방금 검색한 ‘서울역’ 전체 결과 보기", home_text)
        with self.client.session_transaction() as session:
            self.assertNotIn("assistant_history", session)
            csrf = session["parking_form_token"]

        # 1) Unlimited search results (limit=None) with ZERO audit DB writes
        places = [
            {"name": f"무료주차장 {i}", "area": f"서울 중구 {i}", "place_type": "off_street",
             "lat": 37.55 + i * 0.001, "lon": 126.97, "distance_km": 0.1 * i,
             "reference_date": "2026-11-01", "provider": "서울시", "spaces": "20",
             "weekday_start": "00:00", "weekday_end": "23:59"}
            for i in range(1, 8)
        ]
        nearby.return_value = (places, (37.55, 126.97))
        search = self.client.post("/", data={"form_token": csrf, "action": "search", "location": "서울역", "place_type": "all"})
        self.assertEqual(search.status_code, 200)
        nearby.assert_called_once_with("서울역", "all", limit=None)
        self.assertIn("7곳".encode(), search.data)

        # 2) Save preferences into demo session
        saved = self.client.post("/", data={"form_token": csrf, "action": "save", "location": "강남역", "place_type": "off_street"})
        self.assertEqual(saved.status_code, 303)
        reloaded = self.client.get("/")
        self.assertIn('value="강남역"'.encode(), reloaded.data)

        # 3) Favorites: seeded sample + fee alert + add + duplicate + one-line command (no AI quota call!) + delete
        favs = self.client.get("/favorites")
        self.assertEqual(favs.status_code, 200)
        self.assertEqual(len(favs.json["favorites"]), 1)
        fee = self.client.get("/favorites/fee-alerts")
        self.assertEqual(fee.status_code, 200)
        self.assertEqual(fee.json["state"], "ready")
        self.assertEqual(len(fee.json["alerts"]), 1)

        with self.app.app_context():
            tok1 = demo_mod.favorite_token(places[0])
            tok2 = demo_mod.favorite_token(places[1])
        added = self.client.post("/favorites", data={"form_token": csrf, "action": "add", "place": tok1})
        self.assertEqual((added.status_code, added.json["result"]), (200, "added"))
        dup = self.client.post("/favorites", data={"form_token": csrf, "action": "add", "place": tok1})
        self.assertEqual((dup.status_code, dup.json["result"]), (200, "already_saved"))
        cmd = self.client.post("/favorites/command", data={"form_token": csrf, "command": "1번 즐겨찾기 추가", "place": [tok2]})
        self.assertEqual((cmd.status_code, cmd.json["result"], cmd.json["mode"]), (200, "added", "모의 선택"))
        deleted = self.client.post("/favorites", data={"form_token": csrf, "action": "delete", "place_key": added.json["place_key"]})
        self.assertEqual(deleted.status_code, 200)

        # 4) Email alerts toggle works in session
        en = self.client.post("/favorites/email-alerts", data={"form_token": csrf, "action": "enable"})
        self.assertEqual((en.status_code, en.json["enabled"], en.json["demo"]), (200, True, True))
        dis = self.client.post("/favorites/email-alerts", data={"form_token": csrf, "action": "disable"})
        self.assertEqual((dis.status_code, dis.json["enabled"]), (200, False))

        # 5) /demo/admin rejects real/invalid emails, deduplicates case-insensitively, and real /admin STAYS 401
        demo_admin = self.client.get("/demo/admin")
        self.assertEqual(demo_admin.status_code, 200)
        self.assertIn("세션 내 편집".encode(), demo_admin.data)
        self.assertIn('href="#activity"'.encode(), demo_admin.data)
        self.assertEqual(self.client.post("/demo/admin", data={"form_token": csrf, "action": "grant_admin", "email": "real@gmail.com"}).status_code, 400)
        self.assertEqual(self.client.post("/demo/admin", data={"form_token": csrf, "action": "grant_admin", "email": "@example.test"}).status_code, 400)
        granted = self.client.post("/demo/admin", data={"form_token": csrf, "action": "grant_admin", "email": "Judge@example.test"})
        self.assertEqual(granted.status_code, 303)
        dup_grant = self.client.post("/demo/admin", data={"form_token": csrf, "action": "grant_admin", "email": "judge@example.test"})
        self.assertEqual(dup_grant.status_code, 303)
        after_grant = self.client.get("/demo/admin")
        after_html = after_grant.data.decode("utf-8")
        self.assertEqual(after_html.count("<td>judge@example.test (체험 추가 · 샘플)</td>"), 1)
        self.assertEqual(after_html.count('value="judge@example.test (체험 추가 · 샘플)"'), 1)
        self.assertEqual(self.client.get("/admin").status_code, 401)

        # 6) Demo chatbot works locally with ZERO Supabase RPC/AI calls, and map_select returns search payload
        chat_theme = self.client.post("/assistant", data={"form_token": csrf, "message": "다크 모드로 바꿔줘"})
        self.assertEqual((chat_theme.status_code, chat_theme.json["theme"]), (200, "dark"))
        chat_map = self.client.post("/assistant", data={"form_token": csrf, "message": "1번 지도에서 보여줘"})
        self.assertEqual((chat_map.status_code, chat_map.json["map_index"]), (200, 0))
        self.assertIn("search", chat_map.json)

        # 7) Atomic SQLite 50-item cap: two concurrent additions at 49 -> strictly 1 added, 1 limit_reached
        sid_now = self._session_cookie()
        with self.app.app_context():
            with closing(demo_mod._demo_favorites_db()) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM demo_favorites WHERE sid = ?", (sid_now,))
                for i in range(demo_mod.DEMO_MAX_FAVORITES - 1):
                    item = {"place_key": f"{i:064x}", "name": f"기존 {i}", "area": f"서울 {i}", "lat": 37.5, "lon": 127.0, "created_at": "2026-12-01T00:00:00Z"}
                    db.execute("INSERT INTO demo_favorites VALUES (?, ?, ?, ?)", (sid_now, item["place_key"], json.dumps(item, ensure_ascii=False), item["created_at"]))
                db.commit()
        p50 = {"name": "동시50", "area": "서울 50", "lat": 37.551, "lon": 126.971}
        p51 = {"name": "동시51", "area": "서울 51", "lat": 37.552, "lon": 126.972}
        barrier = threading.Barrier(2)
        outcomes = []

        def add_worker(place):
            with self.app.test_request_context("/"):
                from flask import session as flask_session
                flask_session.sid = sid_now
                barrier.wait()
                outcomes.append(demo_mod.demo_add_favorite(place)["result"])

        t1 = threading.Thread(target=add_worker, args=(p50,))
        t2 = threading.Thread(target=add_worker, args=(p51,))
        t1.start()
        t2.start()
        t1.join(timeout=3)
        t2.join(timeout=3)
        self.assertEqual(sorted(outcomes), ["added", "limit_reached"])
        self.assertEqual(len(self.client.get("/favorites").json["favorites"]), demo_mod.DEMO_MAX_FAVORITES)

        # At 50-item cap, find-and-favorite via chat must NOT emit favorites_changed=True
        chat_full = self.client.post("/assistant", data={"form_token": csrf, "message": "서울역 주차장 찾아서 찜해줘"})
        self.assertEqual(chat_full.status_code, 200)
        self.assertNotIn("favorites_changed", chat_full.json)
        self.assertIn("한도", chat_full.json["message"])

        # ZERO real Supabase calls (no audit, no quota, no favorites, no admin) throughout!
        call.assert_not_called()

        # 8) Stop demo mode clears state, rotates session, and triggers chat reset
        sid_before_stop = self._session_cookie()
        stopped = self.client.post("/demo/mode", data={"form_token": csrf, "action": "stop"})
        self.assertEqual(stopped.status_code, 303)
        self.assertNotEqual(self._session_cookie(), sid_before_stop)
        self.assertEqual(self.client.get("/favorites").status_code, 401)

    def test_round2_report_claims_login_email_preservation_and_405_handler(self):
        # 1) Report claims catch activity count and shorthand failure count mismatches
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("검색 성공 2건, 실패 99건, 활동 기록 999건", {"activity_records": 3, "search_success": 2, "search_failure": 1})

        # 2) Login 400 preserves submitted email
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "csrf"
        bad_login = self.client.post("/account/login", data={"form_token": "csrf", "username": "keepme@example.test", "password": "short"})
        self.assertEqual(bad_login.status_code, 400)
        self.assertIn('value="keepme@example.test"', bad_login.data.decode("utf-8"))

        # 3) 405 Method Not Allowed preserves Allow header and returns JSON for API path / HTML for browser
        import app as main_app
        c = main_app.app.test_client()
        r_api = c.get("/assistant")
        self.assertEqual((r_api.status_code, r_api.mimetype), (405, "application/json"))
        self.assertIn("POST", r_api.headers.get("Allow", ""))
        r_html = c.delete("/")
        self.assertEqual((r_html.status_code, r_html.mimetype), (405, "text/html"))
        self.assertIn("홈으로 돌아가기", r_html.data.decode("utf-8"))
        self.assertIn("GET", r_html.headers.get("Allow", ""))

        # 4) Pre-DATA SMTP noop()/MAIL FROM/RCPT TO disconnects raise PreSendDeliveryError (MailConfigError -> retried)
        from email.message import EmailMessage
        sample_msg = EmailMessage()
        sample_msg["From"] = Address(addr_spec="s@example.test")
        sample_msg["To"] = Address(addr_spec="r@example.test")
        sample_msg["Subject"] = "테스트"
        sample_msg.set_content("본문")

        class DropOnNoop:
            def noop(self):
                raise smtplib.SMTPServerDisconnected("closed before DATA")

            def close(self):
                pass

        with patch("parking_fee_mail.authenticate_gmail", return_value=DropOnNoop()):
            with self.assertRaises(parking_fee_mail.PreSendDeliveryError) as ctx:
                parking_fee_mail.deliver_gmail(Address(addr_spec="s@example.test"), "pw", sample_msg)
            self.assertIsInstance(ctx.exception, parking_fee_mail.MailConfigError)

        class DropOnMailFrom:
            def noop(self):
                return (250, b"OK")

            def ehlo_or_helo_if_needed(self):
                pass

            def mail(self, _sender, options=()):
                raise smtplib.SMTPServerDisconnected("closed on MAIL FROM")

            def data(self, _raw):
                raise AssertionError("data must not run after MAIL FROM failure")

            def close(self):
                pass

        with patch("parking_fee_mail.authenticate_gmail", return_value=DropOnMailFrom()):
            with self.assertRaises(parking_fee_mail.PreSendDeliveryError):
                parking_fee_mail.deliver_gmail(Address(addr_spec="s@example.test"), "pw", sample_msg)

        # 5) demo_resume_search persists across /demo/admin -> / visits until user submits a search
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "csrf"
            session["search_view"] = {"location": "강남역", "place_type": "all", "radius": 3, "center": [37.498, 127.028], "places": []}
        started = self.client.post("/demo/mode", data={"form_token": "csrf", "action": "start", "next": "/demo/admin"})
        self.assertEqual(started.status_code, 303)
        self.assertEqual(self.client.get("/demo/admin").status_code, 200)
        home_with_banner = self.client.get("/")
        self.assertIn("방금 검색한 ‘강남역’ 전체 결과 보기", home_with_banner.data.decode("utf-8"))
        home_again = self.client.get("/")
        self.assertIn("방금 검색한 ‘강남역’ 전체 결과 보기", home_again.data.decode("utf-8"))
        with self.client.session_transaction() as session:
            demo_csrf = session["parking_form_token"]
        with patch("parking_demo.nearby_parking", return_value=([], (37.498, 127.028))):
            self.client.post("/", data={"form_token": demo_csrf, "action": "search", "location": "강남역", "place_type": "all", "radius": "3"})
        home_after_search = self.client.get("/")
        self.assertNotIn("방금 검색한 ‘강남역’ 전체 결과 보기", home_after_search.data.decode("utf-8"))

    def test_round1_session_key_merge_report_claim_check_554_retry_and_413_handler(self):
        # A) Disjoint concurrent session key updates merge cleanly & rotated SID does not delete new cookie
        with self.client.session_transaction() as session:
            session["demo_mode"] = True
            session["a"] = 1
        sid = self._session_cookie()
        with self.app.app_context():
            req = type("Req", (), {"cookies": {"session": sid}})()
            s1 = self.app.session_interface.open_session(self.app, req)
            s2 = self.app.session_interface.open_session(self.app, req)
            s1["demo_email_alerts"] = True
            s2["demo_favorites"] = [{"place_key": "1" * 64}]
            self.app.session_interface.save_session(self.app, s1, self.app.response_class("ok"))
            self.app.session_interface.save_session(self.app, s2, self.app.response_class("ok"))
            merged = demo_mod._reload_sid_data(sid)
            self.assertTrue(merged["demo_email_alerts"])
            self.assertEqual(merged["demo_favorites"], [{"place_key": "1" * 64}])

            # Rotate s1 (deletes old sid); late save from stale s2 must NOT emit Set-Cookie delete
            s1.rotate()
            self.app.session_interface.save_session(self.app, s1, self.app.response_class("ok"))
            late_resp = self.app.response_class("ok")
            self.app.session_interface.save_session(self.app, s2, late_resp)
            self.assertNotIn("Set-Cookie", late_resp.headers)

        # B) Report claim consistency rejects contradicting search counts
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("최근 검색 성공 99건, 검색 실패 0건입니다.", {"search_success": 2, "search_failure": 1})
        demo_mod.review_report_claims("최근 검색 성공 2건, 검색 실패 1건입니다.", {"search_success": 2, "search_failure": 1})

        # C) Explicit SMTP 554 permanent/content rejection marks failed (not stuck pending) & allows retry
        db_path = Path(self.tmp.name) / "smtp554.sqlite3"
        sender = Address(addr_spec="sender@example.test")
        lot = {"place_key": "c" * 64, "name": "주차장554", "area": "과천", "lat": 37.43, "lon": 127.0}
        paid = {(parking_fee_alerts.text_key("주차장554"), parking_fee_alerts.text_key("과천")): [((37.43, 127.0), "유료", "2026-12-07")]}
        with (
            patch("parking_fee_mail.subscriptions", side_effect=lambda: iter((USER["id"],))),
            patch("parking_fee_mail.owner_favorites", return_value=(sender, [lot])),
            patch("parking_fee_mail.build_fee_index", return_value=paid),
            patch("parking_fee_mail.still_subscribed", return_value=True),
            patch("parking_fee_mail.send_gmail", side_effect=[smtplib.SMTPDataError(554, b"rejected"), None]) as send,
        ):
            self.assertEqual(parking_fee_mail.check_subscriptions(sender, "pw", state_path=db_path), (0, 1))
            with closing(sqlite3.connect(db_path)) as db:
                row = db.execute("SELECT status, last_error FROM paid_notice WHERE place_key = ?", ("c" * 64,)).fetchone()
            self.assertEqual(row[0], "failed")
            self.assertIn("554", row[1])
            self.assertEqual(parking_fee_mail.check_subscriptions(sender, "pw", state_path=db_path), (1, 0))
            self.assertEqual(send.call_count, 2)

        # D) 413 Payload Too Large returns Korean HTML for browser and JSON for API
        import app as main_app
        big_client = main_app.app.test_client()
        oversized = "x" * (20 * 1024)
        html_413 = big_client.post("/", data={"location": oversized})
        self.assertEqual((html_413.status_code, html_413.mimetype), (413, "text/html"))
        self.assertIn("홈으로 돌아가기", html_413.data.decode("utf-8"))
        api_413 = big_client.post("/assistant", data={"message": oversized})
        self.assertEqual((api_413.status_code, api_413.mimetype), (413, "application/json"))
        self.assertIn("message", api_413.json)


    def test_round3_demo_isolation_on_login_expiry_comma_claims_and_sample_badge(self):
        # 1) Comma-formatted & shorthand activity counts are caught; limit captions ("최대 100건", "100건 중") are allowed
        stats = {"activity_records": 4, "search_success": 2, "search_failure": 1}
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("최근 활동 999건, 검색 성공: 1,000건, 실패 1건입니다.", stats)
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("활동 4건, 검색 성공: 1,000건, 실패 1건입니다.", stats)
        demo_mod.review_report_claims("최근 활동 100건 중 활동 4건, 검색 성공: 2건, 실패 1건입니다. (최대 100건)", stats)

        # 2) /demo/admin labels report panel as fixed sample (not live Gemini run)
        demo_admin_html = self.client.get("/demo/admin").data.decode("utf-8")
        self.assertIn("체험용 샘플", demo_admin_html)
        self.assertNotIn('<span class="count">Gemini 분석</span>', demo_admin_html)

        # 3) Demo chat history & demo_favorites do NOT leak into authenticated session on login
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "csrf"
        self.client.post("/demo/mode", data={"form_token": "csrf", "action": "start"})
        self.client.get("/")
        demo_sid = self._session_cookie()
        with self.client.session_transaction() as session:
            demo_csrf = session["parking_form_token"]
        self.client.post("/assistant", data={"form_token": demo_csrf, "message": "demo-only-secret-marker"})
        with self.app.app_context():
            with closing(demo_mod._demo_favorites_db()) as db:
                self.assertGreater(db.execute("SELECT COUNT(*) FROM demo_favorites WHERE sid = ?", (demo_sid,)).fetchone()[0], 0)
        with (
            patch("parking_demo.store.call", return_value={"access_token": "real-tok", "refresh_token": "real-ref"}),
            patch("parking_demo.store.get_user", return_value=USER),
            patch("parking_demo.store.record"),
        ):
            logged_in = self.client.post("/account/login", data={"form_token": demo_csrf, "username": "user@example.test", "password": "password123"})
        self.assertEqual(logged_in.status_code, 303)
        with self.client.session_transaction() as session:
            self.assertEqual(session.get("assistant_history", []), [])
            self.assertTrue(session.get("reset_chat_storage"))
        with self.app.app_context():
            with closing(demo_mod._demo_favorites_db()) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM demo_favorites WHERE sid = ?", (demo_sid,)).fetchone()[0], 0)

        # 4) Session expiry cleanup also prunes orphaned demo_favorites rows
        c2 = self.app.test_client()
        with c2.session_transaction() as session:
            session["parking_form_token"] = "csrf2"
        c2.post("/demo/mode", data={"form_token": "csrf2", "action": "start"})
        exp_sid = c2.get_cookie("session").value
        with self.app.app_context():
            with closing(self.app.session_interface.db(self.app)) as db, db:
                db.execute("UPDATE sessions SET expires = 1 WHERE sid = ?", (exp_sid,))
            self.app.session_interface._last_cleanup.clear()
        self.app.test_client().get("/")
        with self.app.app_context():
            with closing(demo_mod._demo_favorites_db()) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM demo_favorites WHERE sid = ?", (exp_sid,)).fetchone()[0], 0)


    def test_round4_cleanup_tx_seed_preserve_smtputf8_demo_chat_key_and_limit_wording(self):
        # 1) Existing valid session + forced cleanup must return 200 (no nested BEGIN IMMEDIATE 500)
        self.client.get("/")
        self.app.session_interface._last_cleanup.clear()
        self.assertEqual(self.client.get("/").status_code, 200)

        # 2) Forced cleanup during POST /demo/mode start AND from another concurrent request preserves seeded demo_favorites
        c = self.app.test_client()
        with c.session_transaction() as session:
            session["parking_form_token"] = "csrf-clean"
        self.app.session_interface._last_cleanup.clear()
        res = c.post("/demo/mode", data={"form_token": "csrf-clean", "action": "start"})
        self.assertEqual(res.status_code, 303)
        favs = c.get("/favorites").json["favorites"]
        self.assertEqual(len(favs), 1)
        self.assertIn("체험 예시", favs[0]["name"])
        # Cross-request cleanup after seed commit and before demo session save must not drop the seed
        with self.app.app_context():
            from server_session import ServerSession
            racing = ServerSession(new=True)
            racing.rotate()
            demo_mod._seed_demo_favorites(racing.sid)
            racing["demo_mode"] = True
            self.app.session_interface._last_cleanup.clear()
            self.app.test_client().get("/")
            self.app.session_interface.save_session(self.app, racing, self.app.response_class("ok"))
            with closing(demo_mod._demo_favorites_db()) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM demo_favorites WHERE sid = ?", (racing.sid,)).fetchone()[0], 1)

        # 3) Demo chat widget uses isolated parking-chat-demo-v1 & v2 keys and removes legacy parking-chat-v1
        demo_html = c.get("/").data.decode("utf-8")
        self.assertIn("const isDemoMode = true;", demo_html)
        self.assertIn("parking-chat-demo-v1", demo_html)
        normal_html = self.app.test_client().get("/").data.decode("utf-8")
        self.assertIn("const isDemoMode = false;", normal_html)
        self.assertIn("parking-chat-v2", normal_html)
        self.assertIn("sessionStorage.removeItem('parking-chat-v1');", normal_html)
        self.assertIn("if (!isDemoMode) sessionStorage.removeItem('parking-chat-demo-v1');", normal_html)

        # 4) SMTPUTF8 non-ASCII recipient succeeds when advertised; UnicodeEncodeError in auth or pre-DATA raises MailConfigError
        from email.message import EmailMessage
        utf8_msg = EmailMessage()
        utf8_msg["From"] = Address(addr_spec="s@example.test")
        utf8_msg["To"] = Address(addr_spec="r@예시.test")
        utf8_msg["Subject"] = "유료 전환"
        utf8_msg.set_content("안내")

        smtp_utf8 = smtplib.SMTP()
        smtp_utf8.ehlo_resp = b"OK"
        smtp_utf8.does_esmtp = True
        smtp_utf8.esmtp_features = {"smtputf8": "", "8bitmime": ""}
        smtp_utf8.getreply = lambda: (250, b"OK")
        smtp_utf8.send = lambda data: data.encode(smtp_utf8.command_encoding) if isinstance(data, str) else None
        smtp_utf8.data = lambda _raw: (250, b"OK")
        with patch("parking_fee_mail.authenticate_gmail", return_value=smtp_utf8):
            parking_fee_mail.deliver_gmail(Address(addr_spec="s@example.test"), "pw", utf8_msg)
        self.assertEqual(smtp_utf8.command_encoding, "ascii")

        smtp_ascii = smtplib.SMTP()
        smtp_ascii.ehlo_resp = b"OK"
        smtp_ascii.does_esmtp = True
        smtp_ascii.esmtp_features = {}
        smtp_ascii.getreply = lambda: (250, b"OK")
        smtp_ascii.send = lambda data: data.encode(smtp_ascii.command_encoding) if isinstance(data, str) else None
        with patch("parking_fee_mail.authenticate_gmail", return_value=smtp_ascii):
            with self.assertRaises(parking_fee_mail.PreSendDeliveryError):
                parking_fee_mail.deliver_gmail(Address(addr_spec="s@example.test"), "pw", utf8_msg)

        class AuthUnicodeFail:
            def login(self, _user, _pw):
                raise UnicodeEncodeError("ascii", "예시", 0, 1, "ordinal not in range")

            def close(self):
                pass

        with patch("parking_fee_mail.open_gmail", return_value=AuthUnicodeFail()):
            with self.assertRaises(parking_fee_mail.MailConfigError):
                parking_fee_mail.authenticate_gmail(Address(addr_spec="sender@예시.test"), "pw")

        # 5) Report review allows limit wording while rejecting wrong counts in 건/회 and security_reports
        stats = {"activity_records": 4, "search_success": 2, "search_failure": 1, "security_reports": 0}
        demo_mod.review_report_claims("활동 최대 100건, 보안 기록 50건을 사용합니다. 활동 4건, 검색 성공 2회, 실패 1회, 보안 분석 0건.", stats)
        demo_mod.review_report_claims("보안 분석 중 높음 1건이 포함됐습니다.", {**stats, "security_reports": 3})
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("활동 최대 100건 기준 활동 9건입니다.", stats)
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("활동 기록은 한도 내에서 99건입니다.", stats)
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("검색 성공은 999회입니다.", stats)
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("보안 분석 999건이 탐지됐습니다.", stats)
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("보안 분석 999건을 사용했습니다.", {**stats, "security_reports": 3})
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("보안 기록 총 50건을 사용했습니다.", {**stats, "security_reports": 3})
        with self.assertRaises(demo_mod.ReportReviewError):
            demo_mod.review_report_claims("보안 기록 50회를 사용했습니다.", {**stats, "security_reports": 3})

        # 6) Demo chatbot honors "체험 종료" / "테스트 종료" but does NOT exit on how-to questions
        exit_client = self.app.test_client()
        exit_client.get("/")
        with exit_client.session_transaction() as sess:
            tok = sess["parking_form_token"]
        exit_client.post("/demo/mode", data={"form_token": tok, "action": "start"})
        with exit_client.session_transaction() as sess:
            tok_demo = sess["parking_form_token"]
            self.assertTrue(sess.get("demo_mode"))
        q_ex = exit_client.post("/assistant", data={"message": "테스트 종료 방법 알려줘", "form_token": tok_demo})
        self.assertEqual(q_ex.status_code, 200)
        self.assertFalse(q_ex.json.get("navigate"))
        with exit_client.session_transaction() as sess:
            self.assertTrue(sess.get("demo_mode"))
        ex = exit_client.post("/assistant", data={"message": "체험 종료", "form_token": tok_demo})
        self.assertEqual(ex.status_code, 200)
        self.assertIn("테스트 모드를 종료했어요.", ex.json["message"])
        self.assertTrue(ex.json.get("navigate"))
        with exit_client.session_transaction() as sess:
            self.assertFalse(sess.get("demo_mode"))

        # 7) Login persists CSRF form_token immediately upon rotation so concurrent first tabs share the same token
        login_client = self.app.test_client()
        login_client.get("/account/login")
        with login_client.session_transaction() as sess:
            login_csrf = sess["parking_form_token"]
        with (
            patch("parking_demo.store.call", return_value={"access_token": "tok-new", "refresh_token": "ref-new"}),
            patch("parking_demo.store.get_user", return_value=USER),
            patch("parking_demo.store.record"),
        ):
            lr = login_client.post("/account/login", data={"form_token": login_csrf, "username": "a@example.test", "password": "password123"})
            self.assertEqual(lr.status_code, 303)
        with login_client.session_transaction() as sess:
            self.assertTrue(sess.get("parking_form_token"))
            self.assertNotEqual(sess["parking_form_token"], login_csrf)

        # 8) Concurrent /admin dashboard loads with stale report only invoke Gemini report generation once
        import threading as _threading
        entered = _threading.Event()
        release = _threading.Event()
        runs_store = []
        gen_calls = []

        def fake_admin_report(_stats):
            gen_calls.append(1)
            entered.set()
            release.wait(timeout=2)
            return "활동 1건, 검색 성공 1건, 검색 실패 0건, 보안 분석 0건."

        def fake_store_call(path, method="GET", **kwargs):
            if "parking_ai_report_runs" in path and method == "POST":
                row = {**kwargs["body"], "created_at": "2099-01-01T00:00:00+00:00"}
                runs_store.append(row)
                return [row]
            if "parking_ai_report_runs" in path:
                return list(runs_store[-1:])
            if "parking_audit" in path:
                return [{"id": 1, "action": "search", "outcome": "success", "created_at": "2026-12-08T00:00:00+00:00"}]
            return []

        results_admin = []

        def load_admin():
            tc = self.app.test_client()
            with tc.session_transaction() as s:
                s["access_token"] = "admin-tok"
                s["parking_form_token"] = "tok"
            results_admin.append(tc.get("/admin").status_code)

        with (
            patch("parking_demo.store.get_user", return_value=USER),
            patch("parking_demo.store.is_admin", return_value=True),
            patch("parking_demo.store.is_owner", return_value=False),
            patch("parking_demo.store.call", side_effect=fake_store_call),
            patch("parking_demo.security_agent.analyze", return_value=[]),
            patch("parking_demo.ai_assistant.configured", return_value=True),
            patch("parking_demo.consume_ai_quota", return_value=99) as quota_mock,
            patch("parking_demo.ai_assistant.admin_report", side_effect=fake_admin_report),
        ):
            t1 = _threading.Thread(target=load_admin)
            t2 = _threading.Thread(target=load_admin)
            t1.start()
            self.assertTrue(entered.wait(timeout=2))
            t2.start()
            release.set()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(results_admin, [200, 200])
            self.assertEqual(len(gen_calls), 1)
            self.assertEqual(quota_mock.call_count, 1)

        # 8b) If saving the generated run fails with SupabaseError, a waiting /admin request does NOT double-charge quota
        demo_mod._report_persist_cooldown.clear()
        fail_gen_calls = []

        def fail_persist_call(path, method="GET", **kwargs):
            if "parking_ai_report_runs" in path and method == "POST":
                raise store.SupabaseError(503)
            if "parking_audit" in path:
                return [{"id": 1, "action": "search", "outcome": "success", "created_at": "2026-12-08T00:00:00+00:00"}]
            return []

        fail_results = []

        def load_admin_fail():
            tc = self.app.test_client()
            with tc.session_transaction() as s:
                s["access_token"] = "admin-tok"
                s["parking_form_token"] = "tok"
            fail_results.append(tc.get("/admin").status_code)

        with (
            patch("parking_demo.store.get_user", return_value=USER),
            patch("parking_demo.store.is_admin", return_value=True),
            patch("parking_demo.store.is_owner", return_value=False),
            patch("parking_demo.store.call", side_effect=fail_persist_call),
            patch("parking_demo.security_agent.analyze", return_value=[]),
            patch("parking_demo.ai_assistant.configured", return_value=True),
            patch("parking_demo.consume_ai_quota", return_value=99) as quota_mock2,
            patch("parking_demo.ai_assistant.admin_report", side_effect=lambda _s: (fail_gen_calls.append(1), "활동 1건, 검색 성공 1건, 검색 실패 0건, 보안 분석 0건.")[1]),
        ):
            load_admin_fail()
            load_admin_fail()
            self.assertEqual(fail_results, [503, 503])
            self.assertEqual(len(fail_gen_calls), 1)
            self.assertEqual(quota_mock2.call_count, 1)
        demo_mod._report_persist_cooldown.clear()

    def test_presentation_public_pitch_and_admin_only_broadcast_remote(self):
        # 1) Public /pitch, allowlisted images, and /presentation/status work without login; unknown image is 404
        pitch = self.client.get("/pitch")
        self.assertEqual(pitch.status_code, 200)
        self.assertIn("무료주차장 찾기", pitch.data.decode("utf-8"))
        img_ok = self.client.get("/pitch/img/01_home_search.png")
        self.assertEqual((img_ok.status_code, img_ok.mimetype), (200, "image/png"))
        self.assertEqual(self.client.get("/pitch/img/../../.env").status_code, 404)
        self.assertEqual(self.client.get("/pitch/img/other.png").status_code, 404)
        st0 = self.client.get("/presentation/status")
        self.assertEqual((st0.status_code, st0.json["active"], st0.json["slide"]), (200, False, 0))

        # 2) Guest, demo mode, and non-admin cannot control presentation broadcast
        with self.client.session_transaction() as session:
            session["parking_form_token"] = "csrf"
        self.assertEqual(self.client.post("/admin/presentation", data={"form_token": "csrf", "action": "start"}).status_code, 401)
        self.assertNotIn('id="pitch-remote-form"', self.client.get("/demo/admin").data.decode("utf-8"))
        with self.client.session_transaction() as session:
            session["access_token"] = "user-tok"
            session["parking_form_token"] = "csrf"
        with (
            patch("parking_demo.store.get_user", return_value=USER),
            patch("parking_demo.store.is_admin", return_value=False),
        ):
            self.assertEqual(self.client.post("/admin/presentation", data={"form_token": "csrf", "action": "start"}).status_code, 403)

        # 3) Real admin can start, navigate slides (next/goto/prev), and stop broadcast
        with (
            patch("parking_demo.store.get_user", return_value=USER),
            patch("parking_demo.store.is_admin", return_value=True),
        ):
            hdr = {"X-Requested-With": "fetch", "Accept": "application/json"}
            r_start = self.client.post("/admin/presentation", data={"form_token": "csrf", "action": "start"}, headers=hdr)
            self.assertEqual((r_start.status_code, r_start.json["active"], r_start.json["slide"]), (200, True, 0))
            r_next = self.client.post("/admin/presentation", data={"form_token": "csrf", "action": "next"}, headers=hdr)
            self.assertEqual((r_next.status_code, r_next.json["slide"]), (200, 1))
            r_goto = self.client.post("/admin/presentation", data={"form_token": "csrf", "action": "goto", "slide": "4"}, headers=hdr)
            self.assertEqual((r_goto.status_code, r_goto.json["slide"]), (200, 4))
            r_prev = self.client.post("/admin/presentation", data={"form_token": "csrf", "action": "prev"}, headers=hdr)
            self.assertEqual((r_prev.status_code, r_prev.json["slide"]), (200, 3))
            r_flow = self.client.post("/admin/presentation", data={"form_token": "csrf", "action": "flow", "flow_scenario": "map", "flow_step": "2"}, headers=hdr)
            self.assertEqual((r_flow.status_code, r_flow.json["flow_scenario"], r_flow.json["flow_step"]), (200, "map", 2))
            self.assertEqual(self.client.post("/admin/presentation", data={"form_token": "csrf", "action": "flow", "flow_scenario": "bad", "flow_step": "0"}, headers=hdr).status_code, 400)
            admin_pitch = self.client.get("/pitch").data.decode("utf-8")
            self.assertIn('"isAdmin": true', admin_pitch)
            live_st = self.client.get("/presentation/status").json
            self.assertEqual((live_st["active"], live_st["slide"], live_st["flow_scenario"], live_st["flow_step"]), (True, 3, "map", 2))
            r_stop = self.client.post("/admin/presentation", data={"form_token": "csrf", "action": "stop"}, headers=hdr)
            self.assertEqual((r_stop.status_code, r_stop.json["active"]), (200, False))
            self.assertFalse(self.client.get("/presentation/status").json["active"])
            # Admin revocation immediately invalidates fast admin cache
            with patch("parking_demo.store.is_owner", return_value=True), patch("parking_demo.store.call"):
                demo_mod.set_administrator(USER, "user-tok", "00000000-0000-0000-0000-000000000002", False)
            self.assertEqual(len(demo_mod._admin_fast_cache), 0)
        guest_pitch = self.app.test_client().get("/pitch").data.decode("utf-8")
        self.assertIn('"isAdmin": false', guest_pitch)
        self.assertIn('"csrfToken": ""', guest_pitch)
        self.assertIn('id="viewer-prev-btn"', guest_pitch)
        self.assertIn("controlChain", guest_pitch)
        self.assertIn("key !== localKey", guest_pitch)
        self.assertIn("let wasBroadcastActive = fromLiveRedirect;", guest_pitch)
        self.assertIn(".live-banner, .pitch-err-toast, .viewer-home-pill, .reel-layer, .reel-badge, .reel-bar { display: none !important; }", guest_pitch)
        for anim_img in ("01a_home_start.png", "01c_gangnam_5km.png", "02b_demo_dark.png", "03b_demo_admin_sec.png"):
            resp = self.client.get(f"/pitch/img/{anim_img}")
            try:
                self.assertEqual(resp.status_code, 200)
            finally:
                resp.close()

        # 4) Home discoverability, quick-chip 5km 강남역, mode-specific chat disclosure, and Gemini 404 model fallback
        home_guest = self.app.test_client().get("/").data.decode("utf-8")
        self.assertIn('href="/pitch"', home_guest)
        self.assertIn('class="demo-cta"', home_guest)
        self.assertIn('로그인 없이 전체 체험 →', home_guest)
        self.assertIn('data-quick-location="강남역" data-quick-radius="5"', home_guest)
        self.assertIn("Google Gemini에 전송되며", home_guest)

        demo_c = self.app.test_client()
        demo_c.get("/")
        with demo_c.session_transaction() as sess:
            dtok = sess["parking_form_token"]
        demo_c.post("/demo/mode", data={"form_token": dtok, "action": "start"})
        home_demo = demo_c.get("/").data.decode("utf-8")
        self.assertIn("규칙 기반 체험 도우미", home_demo)
        self.assertIn("Google Gemini로 전송되지 않으며", home_demo)
        self.assertNotIn("Google Gemini에 전송되며", home_demo)

        # Logged-out /demo/admin must show live Gemini disclosure (matching /assistant), while demo-session /demo/admin shows rule-based disclosure
        guest_admin_preview = self.app.test_client().get("/demo/admin").data.decode("utf-8")
        self.assertIn("Google Gemini에 전송되며", guest_admin_preview)
        self.assertNotIn("Google Gemini로 전송되지 않으며", guest_admin_preview)
        self.assertIn("const isDemoMode = false;", guest_admin_preview)
        demo_admin_preview = demo_c.get("/demo/admin").data.decode("utf-8")
        self.assertIn("Google Gemini로 전송되지 않으며", demo_admin_preview)
        self.assertIn("const isDemoMode = true;", demo_admin_preview)

        import ai_assistant, io, json as _json
        from urllib.error import HTTPError as _HTTPError
        prev_active = ai_assistant._active_model
        ai_assistant._active_model = None
        try:
            ok_body = _json.dumps({"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": _json.dumps({"action": "reply", "reply": "안녕", "location": "", "place_type": "all", "favorite_after_search": False})}]}}]}).encode()

            class _Resp:
                def __enter__(self): return io.BytesIO(ok_body)
                def __exit__(self, *a): return False

            with (
                patch("ai_assistant.setting", side_effect=lambda k: {"GEMINI_API_KEY": "k", "GEMINI_FREE_TIER_CONFIRMED": "true"}.get(k, "")),
                patch("ai_assistant.urlopen", side_effect=[_HTTPError("https://x", 503, "high demand", {}, None), _Resp()]) as u_mock,
            ):
                ans = ai_assistant.respond("안녕", [])
                self.assertEqual(ans["reply"], "안녕")
                self.assertEqual(u_mock.call_count, 2)
                self.assertIn("gemini-3-flash-preview", u_mock.call_args_list[1].args[0].full_url)
                self.assertEqual(ai_assistant._active_model, "gemini-3-flash-preview")
        finally:
            ai_assistant._active_model = prev_active


if __name__ == "__main__":
    unittest.main()
