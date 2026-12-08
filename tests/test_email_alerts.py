from email.headerregistry import Address
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from flask import Flask

from parking_demo import parking_demo
from parking_fee_mail import check_subscriptions
from server_session import SQLiteSessionInterface


USER_ID = "00000000-0000-0000-0000-000000000001"
OTHER_ID = "00000000-0000-0000-0000-000000000002"
USER = {"id": USER_ID, "email": "first@example.test", "email_confirmed_at": "2026-12-01"}


class EmailSettingsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Flask(__name__, instance_path=directory.name)
        app.secret_key = "test"
        app.session_interface = SQLiteSessionInterface()
        app.register_blueprint(parking_demo)
        self.client = app.test_client()
        self.path = "/favorites/email-alerts"

    def login(self):
        with self.client.session_transaction() as session:
            session["access_token"] = "test-auth"
            session["parking_form_token"] = "test-csrf"

    def test_login_and_csrf_required(self):
        self.assertEqual(self.client.get(self.path).status_code, 401)
        self.login()
        with patch("parking_demo.store.get_user", return_value=USER), patch("parking_demo.store.call") as call:
            response = self.client.post(self.path, data={"action": "enable"})
            self.assertEqual(response.status_code, 403)
            call.assert_not_called()

    def test_save_uses_current_account(self):
        self.login()
        with patch("parking_demo.store.get_user", return_value=USER), patch("parking_demo.store.call") as call:
            response = self.client.post(self.path, data={"action": "enable", "form_token": "test-csrf", "user_id": OTHER_ID})
            self.assertTrue(response.json["enabled"])
            self.assertEqual(call.call_args.kwargs["body"], {"user_id": USER_ID})
            self.assertEqual(call.call_args.kwargs["token"], "test-auth")
            response = self.client.post(self.path, data={"action": "disable", "form_token": "test-csrf", "user_id": OTHER_ID})
            self.assertFalse(response.json["enabled"])
            self.assertTrue(call.call_args.args[0].endswith(USER_ID))

    def test_requires_verified_email_to_enable(self):
        self.login()
        with patch("parking_demo.store.get_user", return_value={**USER, "email_confirmed_at": None}), patch("parking_demo.store.call") as call:
            response = self.client.post(self.path, data={"action": "enable", "form_token": "test-csrf"})
            self.assertEqual(response.status_code, 403)
            call.assert_not_called()


class EmailWorkerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "mail.sqlite"
        self.first = Address(addr_spec="first@example.test")
        self.other = Address(addr_spec="other@example.test")
        self.lot = {"place_key": "a" * 64, "name": "주차장", "area": "과천", "lat": 37.43, "lon": 127.0}
        self.paid = {("주차장", "과천"): [((37.43, 127.0), "유료", "2026-12-07")]}

    def test_per_account_opt_in_and_deduplication(self):
        with (
            patch("parking_fee_mail.subscriptions", side_effect=lambda: iter((USER_ID, OTHER_ID))),
            patch("parking_fee_mail.owner_favorites", side_effect=lambda uid: (self.first if uid == USER_ID else self.other, [self.lot])),
            patch("parking_fee_mail.build_fee_index", return_value=self.paid) as build,
            patch("parking_fee_mail.still_subscribed", side_effect=lambda uid: uid == USER_ID),
            patch("parking_fee_mail.send_gmail") as send,
        ):
            self.assertEqual(check_subscriptions(self.first, "test", state_path=self.db), (1, 0))
            self.assertEqual(build.call_count, 1)
            self.assertEqual(check_subscriptions(self.first, "test", state_path=self.db), (0, 0))
            send.assert_called_once()
            self.assertEqual(send.call_args.args[2], self.first)

    def test_dry_run_does_not_mark_as_sent(self):
        with (
            patch("parking_fee_mail.subscriptions", side_effect=lambda: iter((USER_ID,))),
            patch("parking_fee_mail.owner_favorites", return_value=(self.first, [self.lot])),
            patch("parking_fee_mail.build_fee_index", return_value=self.paid),
            patch("parking_fee_mail.still_subscribed", return_value=True),
            patch("parking_fee_mail.send_gmail") as send,
        ):
            self.assertEqual(check_subscriptions(None, "", dry_run=True, state_path=self.db), (1, 0))
            send.assert_not_called()
            self.assertEqual(check_subscriptions(self.first, "test", state_path=self.db), (1, 0))
            send.assert_called_once()
