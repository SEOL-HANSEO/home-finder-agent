"""Send Gmail notices for opted-in members' saved parking lots."""
import argparse
from contextlib import closing
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email import policy as email_policy
from email.utils import getaddresses
from getpass import getpass
import os
from pathlib import Path
import re
import shlex
import socket
import smtplib
import sqlite3
import ssl
import subprocess
import sys
from tempfile import NamedTemporaryFile
from unicodedata import category
from uuid import UUID

from parking_fee_alerts import build_fee_index, favorite_fee_status
from parking_provider import ParkingProviderError
import supabase_store as store

PROJECT_DIR = Path(__file__).resolve().parent
STATE_DB = PROJECT_DIR / "instance" / "parking-fee-mail.sqlite3"
CRON_MARKER = "# free-parking-gmail"
GMAIL_HOST = "smtp.gmail.com"
GMAIL_PORTS = (465, 587)


class MailConfigError(Exception):
    pass


class UnverifiedRecipient(MailConfigError):
    pass


def owner_favorites(owner_id):
    user = store.call(f"/auth/v1/admin/users/{owner_id}", admin=True)
    if not isinstance(user, dict) or user.get("id") != owner_id or not user.get("email_confirmed_at"):
        raise UnverifiedRecipient("알림 대상 계정과 인증된 이메일을 확인해 주세요.")
    try:
        recipient = Address(addr_spec=user.get("email") or "")
        if not recipient.username or not recipient.domain:
            raise ValueError()
    except (HeaderParseError, TypeError, ValueError):
        raise UnverifiedRecipient("알림 대상 계정의 이메일 주소를 확인해 주세요.") from None
    rows = store.list_all_favorites(
        select="place_key,name,area,lat,lon,created_at",
        user_id=owner_id,
        admin=True,
    )
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(row.get("place_key") or ""))
        or not isinstance(row.get("name"), str) or not isinstance(row.get("area"), str)
        for row in rows
    ):
        raise store.SupabaseError()
    return recipient, rows


def open_gmail(port):
    context = ssl.create_default_context()
    if port == 465:
        return smtplib.SMTP_SSL(GMAIL_HOST, port, timeout=8, context=context)
    smtp = smtplib.SMTP(GMAIL_HOST, port, timeout=8)
    try:
        smtp.starttls(context=context)
    except (OSError, smtplib.SMTPException):
        smtp.close()
        raise
    return smtp


def network_error(error):
    if isinstance(error, socket.gaierror):
        return "DNS 조회 실패"
    if isinstance(error, TimeoutError):
        return "연결 시간 초과"
    if isinstance(error, ConnectionRefusedError):
        return "연결 거부"
    if isinstance(error, ssl.SSLError):
        return "TLS 연결 실패"
    if isinstance(error, smtplib.SMTPServerDisconnected):
        return "SMTP 연결이 중간에 끊김"
    if isinstance(error, smtplib.SMTPNotSupportedError):
        return "SMTP 인증 기능을 제공하지 않음"
    if isinstance(error, smtplib.SMTPResponseException):
        return f"SMTP 응답 {error.smtp_code}"
    if isinstance(error, OSError) and error.errno:
        return f"네트워크 오류 {error.errno}"
    return f"SMTP 처리 오류 ({type(error).__name__})"


def authenticate_gmail(sender, password):
    failures = []
    for port in GMAIL_PORTS:
        try:
            smtp = open_gmail(port)
        except (OSError, smtplib.SMTPException) as error:
            failures.append(f"{port}번 연결 · {network_error(error)}")
            continue
        try:
            smtp.login(sender.addr_spec, password)
        except smtplib.SMTPAuthenticationError as error:
            smtp.close()
            if 500 <= error.smtp_code < 600:
                if error.smtp_code == 534:
                    hint = "Google 계정에서 발급한 앱 비밀번호를 입력했는지 확인해 주세요."
                elif error.smtp_code == 535:
                    hint = "발신 Gmail 주소와 그 계정에서 발급한 앱 비밀번호를 확인해 주세요."
                else:
                    hint = "Google 계정의 보안 설정과 앱 비밀번호 사용 가능 여부를 확인해 주세요."
                raise MailConfigError(f"Gmail이 인증을 거절했어요 (SMTP {error.smtp_code}, {port}번). {hint}") from None
            failures.append(f"{port}번 인증 · {network_error(error)}")
        except (OSError, smtplib.SMTPException, UnicodeEncodeError) as error:
            smtp.close()
            failures.append(f"{port}번 인증 · {network_error(error)}")
        else:
            return smtp
    raise MailConfigError("Gmail 인증 연결 실패 · " + " / ".join(failures))


def check_gmail_network():
    available = False
    for port in GMAIL_PORTS:
        try:
            with closing(open_gmail(port)) as smtp:
                code, _ = smtp.ehlo()
                if code != 250:
                    raise smtplib.SMTPHeloError(code, b"")
                if not smtp.has_extn("auth"):
                    raise smtplib.SMTPNotSupportedError()
                print(f"{GMAIL_HOST}:{port} · TLS 연결 성공 · 인증 요청 가능")
            available = True
        except (OSError, smtplib.SMTPException) as error:
            print(f"{GMAIL_HOST}:{port} · {network_error(error)}", file=sys.stderr)
    return 0 if available else 1


def send_gmail(sender, password, recipient, changes):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = f"즐겨찾기 주차장 유료 전환 {len(changes)}곳"
    lines = ["공공데이터에서 즐겨찾기한 다음 주차장이 유료로 표시됩니다.", ""]
    for lot, reference_date in changes:
        lines.append(f"- {lot['name']} · {lot['area']} · 데이터 기준일 {reference_date or '미제공'}")
    lines.extend(["", "출처: 공공데이터포털 전국주차장정보표준데이터",
                  "수신 설정: https://free-parking-finder-j4bh.onrender.com/#email-alerts"])
    message.set_content("\n".join(lines))
    deliver_gmail(sender, password, message)


class PreSendDeliveryError(MailConfigError):
    """Raised when Gmail connection/auth fails before SMTP DATA transmission."""


def deliver_gmail(sender, password, message):
    recipients = [addr for _, addr in getaddresses(message.get_all("To", [])) if addr]
    if not recipients:
        raise PreSendDeliveryError("전송할 수신자 이메일 주소가 없습니다.")
    needs_utf8 = any(not addr.isascii() for addr in (sender.addr_spec, *recipients))
    raw_bytes = message.as_bytes(policy=email_policy.SMTPUTF8 if needs_utf8 else email_policy.SMTP)
    smtp = authenticate_gmail(sender, password)
    with closing(smtp):
        prev_encoding = getattr(smtp, "command_encoding", "ascii")
        try:
            code, _ = smtp.noop()
            if code != 250:
                raise PreSendDeliveryError(f"전송 전 연결 확인 실패 (SMTP {code})")
            smtp.ehlo_or_helo_if_needed()
            mail_options = []
            if needs_utf8:
                if not smtp.has_extn("smtputf8"):
                    raise PreSendDeliveryError("SMTP 서버가 비ASCII 이메일 주소(SMTPUTF8)를 지원하지 않습니다.")
                mail_options.append("SMTPUTF8")
                smtp.command_encoding = "utf-8"
            code, _ = smtp.mail(sender.addr_spec, options=mail_options)
            if code != 250:
                raise PreSendDeliveryError(f"전송 전 MAIL FROM 실패 (SMTP {code})")
            for recipient in recipients:
                code, _ = smtp.rcpt(recipient)
                if code not in (250, 251):
                    raise PreSendDeliveryError(f"전송 전 RCPT TO 실패 (SMTP {code})")
        except PreSendDeliveryError:
            raise
        except (OSError, smtplib.SMTPException, UnicodeEncodeError) as error:
            raise PreSendDeliveryError(f"전송 전 단계 오류 · {network_error(error)}") from None
        try:
            code, resp = smtp.data(raw_bytes)
        finally:
            smtp.command_encoding = prev_encoding
        if code != 250:
            raise smtplib.SMTPDataError(code, resp)


def send_test_mail(owner_id, sender, password):
    try:
        recipient, _ = owner_favorites(owner_id)
    except store.SupabaseError as error:
        detail = f" (HTTP {error.status})" if error.status is not None else ""
        raise MailConfigError(f"Supabase에서 테스트 메일 수신 계정을 확인하지 못했어요{detail}.") from None
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = "[무료주차장] Gmail 알림 테스트"
    message.set_content("무료주차장 Gmail 연결 확인용 메일이에요. 실제 주차장 요금 변경 알림과는 별개예요.")
    deliver_gmail(sender, password, message)


def open_state(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(descriptor)
    path.chmod(0o600)
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def ensure_state_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS paid_notice (
        user_id TEXT NOT NULL,
        place_key TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'sent',
        last_error TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (user_id, place_key)
    )""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(paid_notice)")}
    if "status" not in columns:
        db.execute("ALTER TABLE paid_notice ADD COLUMN status TEXT NOT NULL DEFAULT 'sent'")
    if "last_error" not in columns:
        db.execute("ALTER TABLE paid_notice ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
    db.commit()


def subscriptions():
    path = "/rest/v1/parking_email_subscriptions?select=user_id"
    last_id = None
    while True:
        query = path + "&order=user_id.asc&limit=100"
        if last_id is not None:
            query += f"&user_id=gt.{last_id}"
        rows = store.call(query, admin=True)
        if not isinstance(rows, list) or len(rows) > 100:
            raise store.SupabaseError()
        for row in rows:
            try:
                user_id = str(UUID(row["user_id"]))
            except (TypeError, KeyError, ValueError, AttributeError):
                raise store.SupabaseError() from None
            if last_id is not None and user_id <= last_id:
                raise store.SupabaseError()
            last_id = user_id
            yield user_id
        if len(rows) < 100:
            return


def still_subscribed(user_id):
    rows = store.call(
        f"/rest/v1/parking_email_subscriptions?select=user_id&user_id=eq.{user_id}&limit=1", admin=True,
    )
    if not isinstance(rows, list):
        raise store.SupabaseError()
    return bool(rows)


def check_subscriptions(sender, password, *, dry_run=False, state_path=STATE_DB):
    changes_count = 0
    failures = 0
    index = None
    with closing(open_state(state_path)) as db:
        ensure_state_schema(db)
        for user_id in subscriptions():
            try:
                recipient, favorites = owner_favorites(user_id)
            except UnverifiedRecipient:
                continue
            except store.SupabaseError:
                failures += 1
                continue
            if not favorites:
                continue
            if index is None:
                index = build_fee_index()
            try:
                changes_count += check_member(db, user_id, recipient, favorites, index, sender, password, dry_run)
            except (store.SupabaseError, MailConfigError, OSError, smtplib.SMTPException):
                failures += 1
    return changes_count, failures


def check_member(db, user_id, recipient, favorites, index, sender, password, dry_run):
    # Separate short DB transactions from network I/O so SMTP never holds a SQLite write lock.
    rows = db.execute("SELECT place_key, status FROM paid_notice WHERE user_id = ?", (user_id,)).fetchall()
    notified = {place_key for place_key, status in rows if status in ("sent", "pending")}
    tracked = {place_key for place_key, _ in rows}
    changes, confirmed_free = [], []
    for lot in favorites:
        state, date = favorite_fee_status(lot, index)
        if state == "free" and lot["place_key"] in tracked:
            confirmed_free.append((user_id, lot["place_key"]))
        elif state == "paid" and lot["place_key"] not in notified:
            changes.append((lot, date))
    if dry_run:
        return len(changes)
    if changes and not still_subscribed(user_id):
        if confirmed_free:
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.executemany(
                    "DELETE FROM paid_notice WHERE user_id = ? AND place_key = ?",
                    confirmed_free,
                )
        return 0
    claimed = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        active = {row[0] for row in db.execute(
            "SELECT place_key FROM paid_notice WHERE user_id = ? AND status IN ('sent', 'pending')", (user_id,)
        )}
        claimed = [(lot, date) for lot, date in changes if lot["place_key"] not in active]
        if claimed:
            db.executemany(
                "INSERT INTO paid_notice (user_id, place_key, status, last_error) VALUES (?, ?, 'pending', '') "
                "ON CONFLICT(user_id, place_key) DO UPDATE SET status = 'pending', last_error = ''",
                ((user_id, lot["place_key"]) for lot, _ in claimed),
            )
        elif confirmed_free:
            db.executemany(
                "DELETE FROM paid_notice WHERE user_id = ? AND place_key = ?",
                confirmed_free,
            )
    if not claimed:
        return 0
    try:
        send_gmail(sender, password, recipient, claimed)
    except (
        MailConfigError,
        smtplib.SMTPHeloError,
        smtplib.SMTPRecipientsRefused,
        smtplib.SMTPSenderRefused,
        smtplib.SMTPDataError,
    ) as error:
        # Explicitly rejected by Gmail (4xx or 5xx); record failure reason and allow retry on next run.
        reason = network_error(error)[:120]
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany(
                "UPDATE paid_notice SET status = 'failed', last_error = ? "
                "WHERE user_id = ? AND place_key = ? AND status = 'pending'",
                ((reason, user_id, lot["place_key"]) for lot, _ in claimed),
            )
        raise
    # If an ambiguous transport error occurred during send_message, leave rows 'pending' to prevent duplicates.
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.executemany(
            "UPDATE paid_notice SET status = 'sent', last_error = '' WHERE user_id = ? AND place_key = ?",
            ((user_id, lot["place_key"]) for lot, _ in claimed),
        )
        if confirmed_free:
            db.executemany(
                "DELETE FROM paid_notice WHERE user_id = ? AND place_key = ?",
                confirmed_free,
            )
    return len(claimed)


def save_mail_settings(settings):
    path = PROJECT_DIR / ".env"
    existing = path.read_text(encoding="utf-8").splitlines(keepends=True) if path.exists() else []
    lines = [line for line in existing if line.partition("=")[0] not in settings]
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.extend(f"{key}={value}\n" for key, value in settings.items())
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=PROJECT_DIR, prefix=".env.", suffix=".local",
                            delete=False) as handle:
        temporary = Path(handle.name)
        handle.writelines(lines)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def install_schedule():
    environment = {**os.environ, "LC_ALL": "C"}
    result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, env=environment)
    if result.returncode and "no crontab for " not in result.stderr:
        raise MailConfigError("기존 예약 목록을 읽을 수 없어 예약을 등록하지 못했어요.")
    previous = result.stdout.splitlines()
    # Cron treats percent as a newline even inside shell quotes.
    command = f"cd {shlex.quote(str(PROJECT_DIR))} && {shlex.quote(sys.executable)} -B -m parking_fee_mail"
    line = "0 9 * * * " + command.replace("%", r"\%") + f" {CRON_MARKER}"
    if line in previous:
        return
    next_lines = [entry for entry in previous if not entry.endswith(f" {CRON_MARKER}")]
    next_lines.append(line)
    result = subprocess.run(["crontab", "-"], input="\n".join(next_lines) + "\n",
                            capture_output=True, text=True, env=environment)
    if result.returncode:
        raise MailConfigError("Gmail 설정은 저장했지만 이 환경에서 예약을 등록하지 못했어요.")


def clean_address_input(value, prompt):
    cleaned = "".join(char for char in value if category(char) != "Cf").strip()
    return cleaned.removeprefix(prompt).strip()


def configure_mail(sender_value=None):
    if not sys.stdin.isatty():
        raise MailConfigError("앱 비밀번호를 안전하게 입력할 수 있는 일반 Ubuntu 터미널에서 실행해 주세요.")
    sender_prompt = "발신용 Gmail 주소:"
    if sender_value is None:
        sender_value = input(sender_prompt + " ")
    try:
        sender = Address(addr_spec=clean_address_input(sender_value, sender_prompt))
        if not sender.username or not sender.domain:
            raise ValueError()
    except (HeaderParseError, TypeError, ValueError):
        raise MailConfigError("발신할 Gmail 주소만 입력해 주세요. 예: name@gmail.com") from None
    account_prompt = "무료주차장 로그인 이메일 (같으면 Enter):"
    account = clean_address_input(input(account_prompt + " "), account_prompt) or sender.addr_spec
    try:
        owner_id = store.user_id_by_email(account)
    except store.SupabaseError as error:
        detail = f" (HTTP {error.status})" if error.status is not None else ""
        raise MailConfigError(f"Supabase 로그인 계정 조회에 실패했어요{detail}. 프로젝트 상태와 서버 키를 확인해 주세요.") from None
    if not owner_id:
        raise MailConfigError("무료주차장 앱에서 가입한 이메일을 확인해 주세요.")
    owner_id = str(UUID(owner_id))
    try:
        owner_favorites(owner_id)
    except store.SupabaseError as error:
        detail = f" (HTTP {error.status})" if error.status is not None else ""
        raise MailConfigError(f"Supabase 즐겨찾기 조회에 실패했어요{detail}. 서버 역할의 조회 권한을 확인해 주세요.") from None
    password = "".join(getpass("Google 앱 비밀번호 (입력 내용은 표시되지 않음): ").split())
    if not re.fullmatch(r"[A-Za-z0-9]{16}", password):
        raise MailConfigError("Google 계정에서 발급한 16자리 앱 비밀번호를 입력해 주세요.")
    authenticate_gmail(sender, password).close()
    save_mail_settings({"PARKING_ALERT_USER_ID": owner_id, "GMAIL_SENDER_EMAIL": sender.addr_spec,
                        "GMAIL_APP_PASSWORD": password})
    print("Gmail 인증을 확인했고 발송 설정을 저장했어요.")
    try:
        install_schedule()
    except OSError:
        raise MailConfigError("Gmail 설정은 저장했지만 이 환경에서 crontab을 실행하지 못했어요.") from None
    print("Ubuntu 장치 시간으로 매일 오전 9시에 확인하도록 예약했어요. Ubuntu가 실행 중일 때 동작해요.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="메일과 발송 이력을 변경하지 않고 대상 건수를 확인")
    mode.add_argument("--configure", action="store_true", help="Gmail 인증과 매일 오전 9시 예약 설정")
    mode.add_argument("--test-mail", action="store_true", help="등록 계정으로 테스트 메일 한 통 발송")
    mode.add_argument("--check-gmail-network", action="store_true", help="앱 비밀번호 없이 Gmail 두 포트의 TLS 연결 확인")
    parser.add_argument("--sender", metavar="EMAIL", help="--configure에서 발신 Gmail 주소를 직접 지정")
    args = parser.parse_args()
    if args.sender is not None and not args.configure:
        parser.error("--sender는 --configure와 같이 사용해 주세요.")
    if args.check_gmail_network:
        return check_gmail_network()
    try:
        if args.configure:
            configure_mail(args.sender)
            return 0
        sender = None
        password = ""
        if not args.dry_run:
            password = "".join(store.setting("GMAIL_APP_PASSWORD").split())
            try:
                sender = Address(addr_spec=store.setting("GMAIL_SENDER_EMAIL"))
                if not sender.username or not sender.domain:
                    raise ValueError()
            except (HeaderParseError, TypeError, ValueError):
                raise MailConfigError("GMAIL_SENDER_EMAIL을 설정해 주세요.") from None
            if not password:
                raise MailConfigError("GMAIL_APP_PASSWORD에 Gmail 앱 비밀번호를 설정해 주세요.")
        if args.test_mail:
            try:
                owner_id = str(UUID(store.setting("PARKING_ALERT_USER_ID")))
            except ValueError:
                raise MailConfigError("테스트 메일을 받을 계정은 --configure에서 설정해 주세요.") from None
            send_test_mail(owner_id, sender, password)
            print("Gmail이 테스트 메일을 접수했어요. 받은편지함을 확인해 주세요.")
            return 0
        count, failures = check_subscriptions(sender, password, dry_run=args.dry_run)
    except MailConfigError as error:
        print(error, file=sys.stderr)
        return 1
    except (store.SupabaseError, ParkingProviderError, smtplib.SMTPException, OSError, sqlite3.Error):
        print("메일 알림 작업에 실패했습니다. Supabase, 공공데이터, Gmail 설정과 접속 상태를 확인해 주세요.", file=sys.stderr)
        return 1
    if args.dry_run:
        print(f"새 유료 전환 알림 대상 {count}곳")
    else:
        print(f"새 유료 전환 {count}곳" + ("을 메일 한 통으로 보냈어요." if count else " · 발송 없음"))
    if failures:
        print(f"알림 처리 실패 또는 재시도 대상 {failures}계정", file=sys.stderr)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
