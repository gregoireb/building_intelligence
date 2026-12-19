"""Email notifier (ticket #210): templates, SMTP delivery against a stub server (plain,
STARTTLS, implicit TLS, AUTH), failure handling, selection and startup guard."""

from __future__ import annotations

import base64
import datetime as dt
import email
import logging
import socket
import socketserver
import ssl
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from email.message import Message
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from backend.core import notifier as notifier_module
from backend.core.config import Settings, settings
from backend.core.email_templates import render
from backend.core.notifier import (
    ConsoleNotifier,
    Notification,
    NullNotifier,
    SMTPNotifier,
    get_notifier,
    link_for,
)
from backend.core.startup_checks import find_security_problems

TOKEN = "s3cr3t-token-value-0123456789abcdef"
EXPIRES = dt.datetime(2026, 12, 24, 10, 30, tzinfo=dt.timezone.utc)


def invitation() -> Notification:
    return Notification(
        kind="invitation",
        email="ada@example.com",
        link=link_for("invitation", TOKEN),
        expires_at=EXPIRES,
        tenant="Acme <b>",
    )


# --------------------------------------------------------------------------- stub SMTP server


@pytest.fixture(autouse=True)
def _fast_fqdn(monkeypatch: pytest.MonkeyPatch) -> None:
    """smtplib's EHLO name lookup (socket.getfqdn) can take seconds on some hosts."""
    import smtplib

    monkeypatch.setattr(smtplib.socket, "getfqdn", lambda *args: "client.test")


@dataclass
class Mailbox:
    messages: list[tuple[str, list[str], Message]] = field(default_factory=list)
    logins: list[tuple[str, str]] = field(default_factory=list)
    tls_used: list[bool] = field(default_factory=list)
    reject_rcpt: bool = False


def _certificate(tmp: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp / "cert.pem", tmp / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class StubSMTP:
    """Minimal ESMTP server (one thread per connection): EHLO, STARTTLS, AUTH PLAIN/LOGIN,
    MAIL, RCPT, DATA, RSET, NOOP, QUIT. Implicit TLS when `implicit_tls`."""

    def __init__(
        self, server_context: ssl.SSLContext, *, implicit_tls: bool = False
    ) -> None:
        self.box = Mailbox()
        box, context = self.box, server_context

        class Handler(socketserver.StreamRequestHandler):
            def setup(self) -> None:
                self.tls = implicit_tls
                if implicit_tls:
                    self.request = context.wrap_socket(self.request, server_side=True)
                super().setup()

            def reply(self, line: str) -> None:
                self.wfile.write((line + "\r\n").encode())
                self.wfile.flush()

            def handle(self) -> None:
                self.reply("220 stub ESMTP")
                sender, recipients = "", []
                while True:
                    raw = self.rfile.readline()
                    if not raw:
                        return
                    line = raw.decode().rstrip("\r\n")
                    verb = line.split(" ", 1)[0].upper()
                    if verb in {"EHLO", "HELO"}:
                        features = ["AUTH PLAIN LOGIN"] + (
                            [] if self.tls else ["STARTTLS"]
                        )
                        for feature in ["stub", *features[:-1]]:
                            self.reply(f"250-{feature}")
                        self.reply(f"250 {features[-1]}")
                    elif verb == "STARTTLS":
                        self.reply("220 go ahead")
                        self.request = context.wrap_socket(
                            self.request, server_side=True
                        )
                        self.rfile = self.request.makefile("rb")
                        self.wfile = self.request.makefile("wb")
                        self.tls = True
                    elif verb == "AUTH":
                        parts = line.split(" ")
                        if parts[1].upper() == "PLAIN":
                            _, user, password = (
                                base64.b64decode(parts[2]).decode().split("\x00")
                            )
                        else:
                            self.reply("334 VXNlcm5hbWU6")
                            user = base64.b64decode(
                                self.rfile.readline().strip()
                            ).decode()
                            self.reply("334 UGFzc3dvcmQ6")
                            password = base64.b64decode(
                                self.rfile.readline().strip()
                            ).decode()
                        box.logins.append((user, password))
                        self.reply(
                            "235 ok" if password == "right" else "535 bad credentials"
                        )
                    elif verb == "MAIL":
                        sender, recipients = (
                            line.split(":", 1)[1].strip().split(" ")[0].strip("<>"),
                            [],
                        )
                        self.reply("250 ok")
                    elif verb == "RCPT":
                        if box.reject_rcpt:
                            self.reply("550 no such user")
                        else:
                            recipients.append(line.split(":", 1)[1].strip().strip("<>"))
                            self.reply("250 ok")
                    elif verb == "DATA":
                        self.reply("354 end with .")
                        lines = []
                        while (data := self.rfile.readline()) not in (b".\r\n", b""):
                            lines.append(data[1:] if data.startswith(b"..") else data)
                        box.messages.append(
                            (
                                sender,
                                recipients,
                                email.message_from_bytes(b"".join(lines)),
                            )
                        )
                        box.tls_used.append(self.tls)
                        self.reply("250 queued")
                    elif verb == "QUIT":
                        self.reply("221 bye")
                        return
                    else:
                        self.reply("250 ok")

        class Server(socketserver.ThreadingTCPServer):
            def handle_error(self, request, client_address) -> None:  # noqa: ANN001
                pass  # failed TLS handshakes are part of the tests

        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def tls(tmp_path: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """(server context, client context trusting the throw-away certificate)."""
    cert, key = _certificate(tmp_path)
    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server.load_cert_chain(cert, key)
    client = ssl.create_default_context(cafile=str(cert))
    return server, client


@pytest.fixture()
def smtp_server(tls) -> Iterator[StubSMTP]:  # noqa: ANN001
    server = StubSMTP(tls[0])
    yield server
    server.close()


def _notifier(
    server: StubSMTP, client_ctx: ssl.SSLContext, **overrides
) -> SMTPNotifier:
    values = {
        "host": "localhost",
        "port": server.port,
        "username": "",
        "password": "",
        "sender": "Building Intelligence <no-reply@bi.example>",
        "tls": "starttls",
        "timeout": 5,
        "ssl_context": client_ctx,
    }
    values.update(overrides)
    return SMTPNotifier(**values)


# --------------------------------------------------------------------------- templates


@pytest.mark.parametrize(
    "kind",
    ["invitation", "set_password", "password_reset", "mfa_reset", "security_notice"],
)
def test_every_kind_renders_text_and_html(kind: str) -> None:
    link = (
        link_for("password_reset", TOKEN)
        if kind not in {"mfa_reset", "security_notice"}
        else ""
    )
    rendered = render(
        Notification(
            kind=kind,
            email="ada@example.com",
            link=link,
            expires_at=EXPIRES,
            message="A <new> sign-in.",
        )
    )
    assert rendered.subject and settings.APP_NAME in rendered.subject
    assert rendered.html.startswith("<!DOCTYPE html>") and 'lang="en"' in rendered.html
    if link:
        assert link in rendered.text and "2026-12-24 10:30 UTC" in rendered.text
    else:
        assert (
            "A <new> sign-in." in rendered.text
            and "A &lt;new&gt; sign-in." in rendered.html
        )


def test_html_escapes_interpolated_values() -> None:
    rendered = render(invitation())
    assert (
        "Acme <b>" in rendered.text
        and "Acme &lt;b&gt;" in rendered.html
        and "<b>" not in rendered.html
    )


# --------------------------------------------------------------------------- SMTP delivery


def test_starttls_delivery_with_auth(smtp_server: StubSMTP, tls) -> None:  # noqa: ANN001
    _notifier(smtp_server, tls[1], username="mailer", password="right").send(
        invitation()
    )
    ((sender, recipients, message),) = smtp_server.box.messages
    assert sender == "no-reply@bi.example" and recipients == ["ada@example.com"]
    assert smtp_server.box.tls_used == [True] and smtp_server.box.logins == [
        ("mailer", "right")
    ]
    assert message["To"] == "ada@example.com" and "Acme" in message["Subject"]
    assert message["Auto-Submitted"] == "auto-generated"
    parts = {
        part.get_content_type(): part.get_payload(decode=True).decode()
        for part in message.walk()
        if not part.is_multipart()
    }
    assert set(parts) == {"text/plain", "text/html"}
    assert (
        f"#token={TOKEN}" in parts["text/plain"]
        and f"#token={TOKEN}" in parts["text/html"]
    )


def test_implicit_tls_delivery(tls) -> None:  # noqa: ANN001
    server = StubSMTP(tls[0], implicit_tls=True)
    try:
        _notifier(server, tls[1], tls="ssl").send(invitation())
    finally:
        server.close()
    assert len(server.box.messages) == 1 and server.box.tls_used == [True]


def test_plain_delivery_for_local_relays(smtp_server: StubSMTP, tls) -> None:  # noqa: ANN001
    _notifier(smtp_server, tls[1], tls="none").send(invitation())
    assert smtp_server.box.tls_used == [False]


def test_untrusted_certificate_is_refused(
    smtp_server: StubSMTP, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="backend.core.notifier"):
        _notifier(smtp_server, ssl.create_default_context()).send(invitation())
    assert smtp_server.box.messages == []
    assert "SSLCertVerificationError" in caplog.text


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        (
            {"username": "mailer", "password": "wrong"},
            "SMTPAuthenticationError, SMTP 535",
        ),
        ({"port": 1}, "ConnectionRefusedError"),
    ],
)
def test_failures_are_logged_without_the_link(
    smtp_server: StubSMTP,
    tls,
    caplog: pytest.LogCaptureFixture,
    overrides: dict,
    expected: str,  # noqa: ANN001
) -> None:
    with caplog.at_level(logging.INFO, logger="backend.core.notifier"):
        _notifier(smtp_server, tls[1], **overrides).send(invitation())  # never raises
    assert smtp_server.box.messages == []
    assert expected in caplog.text and "invitation" in caplog.text
    assert TOKEN not in caplog.text and "#token" not in caplog.text


def test_rejected_recipient_is_logged(
    smtp_server: StubSMTP, tls, caplog: pytest.LogCaptureFixture
) -> None:  # noqa: ANN001
    smtp_server.box.reject_rcpt = True
    with caplog.at_level(logging.ERROR, logger="backend.core.notifier"):
        _notifier(smtp_server, tls[1]).send(invitation())
    assert "SMTPRecipientsRefused" in caplog.text and TOKEN not in caplog.text


def test_unreachable_relay_times_out_quickly(caplog: pytest.LogCaptureFixture) -> None:
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(1)  # accepts, never greets
    try:
        with caplog.at_level(logging.ERROR, logger="backend.core.notifier"):
            SMTPNotifier(
                host="127.0.0.1",
                port=silent.getsockname()[1],
                sender="a@b.c",
                tls="none",
                timeout=1,
            ).send(invitation())
    finally:
        silent.close()
    assert "could not be sent" in caplog.text


# --------------------------------------------------------------------------- selection and guard


def test_notifier_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notifier_module, "_custom", None)
    for value, kind in (
        ("console", ConsoleNotifier),
        ("none", NullNotifier),
        ("smtp", SMTPNotifier),
    ):
        monkeypatch.setattr(settings, "LOCAL_AUTH_NOTIFIER", value)
        assert isinstance(get_notifier(), kind)


def test_console_withholds_links_outside_dev(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ConsoleNotifier().send(invitation())
    assert TOKEN in capsys.readouterr().err
    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    ConsoleNotifier().send(invitation())
    err = capsys.readouterr().err
    assert TOKEN not in err and "withheld" in err


def _prod(**overrides) -> Settings:
    values = {
        "ENVIRONMENT": "prod",
        "AUTH_ENABLED": True,
        "LOCAL_AUTH_ENABLED": True,
        "LOCAL_AUTH_ISSUER": "https://api.example.com",
        "LOCAL_AUTH_SIGNING_KEY_FILE": "/run/secrets/key.pem",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_settings_and_startup_guard_for_the_notifier() -> None:
    def notifier_problems(config: Settings) -> list[str]:
        return [
            p for p in find_security_problems(config) if "NOTIFIER" in p or "SMTP" in p
        ]

    assert any(
        "LOCAL_AUTH_NOTIFIER must be 'smtp'" in p for p in notifier_problems(_prod())
    )
    assert notifier_problems(_prod(LOCAL_AUTH_NOTIFIER="none")) == []
    smtp = {
        "LOCAL_AUTH_NOTIFIER": "SMTP",
        "SMTP_HOST": "smtp.example.com",
        "SMTP_FROM": "no-reply@example.com",
    }
    assert notifier_problems(_prod(**smtp)) == []
    assert any(
        "SMTP_TLS" in p for p in notifier_problems(_prod(**smtp, SMTP_TLS="none"))
    )
    with pytest.raises(ValueError, match="SMTP_HOST, SMTP_FROM"):
        _prod(LOCAL_AUTH_NOTIFIER="smtp")
