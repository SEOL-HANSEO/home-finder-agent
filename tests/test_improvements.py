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
        for _ in range(10):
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
        for _ in range(5):
            self.assertEqual(self.client.post("/assistant", data={"form_token": "csrf", "message": "안녕"}).status_code, 200)
        self.assertEqual(self.client.post("/assistant", data={"form_token": "csrf", "message": "안녕"}).status_code, 429)
        search_res = self.client.post("/", data={"form_token": "csrf", "action": "search", "location": "서울역", "place_type": "all"})
        self.assertEqual(search_res.status_code, 200)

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


if __name__ == "__main__":
    unittest.main()
