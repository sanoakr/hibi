"""設定・秘密情報・自分宛ての送信の試験（合成データのみ、ネットワークに出ない）。"""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from hibi.config import BriefingConfig, ConfigError, parse_config
from hibi.mail.smtp_self import (
    BRIEFING_HEADER,
    NOTE_MAX_CHARS,
    RecipientNotAllowed,
    TlsUnavailable,
    build_message,
    build_note,
    send_to_self,
)
from hibi.secrets import SecretError, read_secret, write_secret

GOOD = {
    "mail": [{"id": "math", "imap_host": "imap.example.jp", "username": "u", "address": "u@example.jp"}],
    "briefing": {"smtp_host": "smtp.example.jp", "from": "u@example.jp", "to": "u@example.jp"},
}


def test_self_addresses() -> None:
    cfg = parse_config({**GOOD, "identity": {"addresses": ["Me@Example.org"]}})
    assert cfg.self_addresses == frozenset({"u@example.jp", "me@example.org"})
    with pytest.raises(ConfigError):
        parse_config({**GOOD, "identity": {"addresses": "me@example.org"}})
    with pytest.raises(ConfigError):
        parse_config({**GOOD, "identity": {"addresses": ["not-an-address"]}})


def test_parse_health_tls_sites() -> None:
    cfg = parse_config({**GOOD, "health": {"tls": ["Whale2.example.jp", "judge.example.jp:8443", "whale2.example.jp"]}})
    assert cfg.health.tls == (("whale2.example.jp", 443), ("judge.example.jp", 8443))  # 重なりは 1 つに
    assert parse_config(GOOD).health.tls == ()
    for broken in (["bad host"], ["h.example.jp:0"], ["h.example.jp:x"], "h.example.jp", [443]):
        with pytest.raises(ConfigError):
            parse_config({**GOOD, "health": {"tls": broken}})


def test_parse_config_defaults() -> None:
    cfg = parse_config(GOOD)
    assert cfg.account("math").imap_port == 993
    assert cfg.account("math").secret_name == "imap-math"
    assert cfg.account("math").cert_watch  # 証明書は既定で見張る
    assert cfg.briefing is not None and cfg.briefing.smtp_port == 25 and cfg.briefing.starttls
    with pytest.raises(ConfigError):
        cfg.account("nope")


@pytest.mark.parametrize(
    "broken",
    [
        {"mail": [{"id": "Math!", "imap_host": "h", "username": "u", "address": "u@example.jp"}]},
        {"mail": [{"id": "a", "imap_host": "h", "username": "u", "address": "not-an-address"}]},
        {"mail": [{"id": "a", "imap_host": "h", "username": "u", "address": "u@example.jp", "cert_watch": "no"}]},
        {"mail": [{"id": "a", "imap_host": "h", "username": "u", "address": "u@example.jp", "imap_port": 0}]},
        {"mail": [{"id": "a", "imap_host": "h", "username": "u", "address": "u@example.jp"}] * 2},
        {"briefing": {"smtp_host": "h", "from": "u@example.jp"}},
        # accounts.example.toml の例の値が残っている
        {"mail": [{"id": "a", "imap_host": "h", "username": "your-login-name", "address": "u@example.jp"}]},
        {"mail": [{"id": "a", "imap_host": "h", "username": "u", "address": "you@example.jp"}]},
        {"briefing": {"smtp_host": "h", "from": "u@example.jp", "to": "You@example.jp"}},
    ],
)
def test_parse_config_rejects(broken: dict) -> None:
    with pytest.raises(ConfigError):
        parse_config(broken)


def test_secret_roundtrip_and_permissions(tmp_path: Path) -> None:
    path = write_secret(tmp_path, "imap-math", "s3cret")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert read_secret(tmp_path, "imap-math") == "s3cret"
    os.chmod(path, 0o644)
    with pytest.raises(SecretError):
        read_secret(tmp_path, "imap-math")


def test_secret_name_and_missing(tmp_path: Path) -> None:
    with pytest.raises(SecretError):
        write_secret(tmp_path, "../evil", "x")
    with pytest.raises(SecretError):
        read_secret(tmp_path, "imap-none")
    with pytest.raises(SecretError):
        write_secret(tmp_path, "imap-math", "")


class FakeSMTP:
    instances: list[FakeSMTP] = []

    def __init__(self, host, port, local_hostname=None, timeout=None, tls=True) -> None:
        self.host, self.port, self.tls = host, port, tls
        self.events: list[str] = []
        self.sent: list[tuple] = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        self.events.append("ehlo")

    def has_extn(self, name):
        return self.tls and name == "starttls"

    def starttls(self, context=None):
        self.events.append("starttls")

    def login(self, user, password):
        self.events.append("login")

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.sent.append((from_addr, to_addrs, msg))


BRIEF = BriefingConfig(smtp_host="smtp.example.jp", from_addr="u@example.jp", to_addr="u@example.jp")


def test_send_to_self(tmp_path: Path) -> None:
    msg = build_message(BRIEF, "件名", "本文")
    assert msg[BRIEFING_HEADER] == "1"
    send_to_self(BRIEF, msg, tmp_path, smtp_factory=FakeSMTP)
    smtp = FakeSMTP.instances[-1]
    assert smtp.events == ["ehlo", "starttls", "ehlo"]
    assert smtp.sent[0][:2] == ("u@example.jp", ["u@example.jp"])


def test_send_refuses_other_recipients(tmp_path: Path) -> None:
    msg = build_message(BRIEF, "s", "t")
    msg["Cc"] = "someone@example.com"
    with pytest.raises(RecipientNotAllowed):
        send_to_self(BRIEF, msg, tmp_path, smtp_factory=FakeSMTP)


def test_send_refuses_without_tls(tmp_path: Path) -> None:
    def factory(*a, **kw):
        return FakeSMTP(*a, tls=False, **kw)

    with pytest.raises(TlsUnavailable):
        send_to_self(BRIEF, build_message(BRIEF, "s", "t"), tmp_path, smtp_factory=factory)
    assert FakeSMTP.instances[-1].sent == []


def test_build_note() -> None:
    msg = build_note(BRIEF, "  today  ", "\nline 1\nline 2\n\n")
    assert msg["Subject"] == "[hibi] today"
    assert msg[BRIEFING_HEADER] == "1"
    assert msg["To"] == BRIEF.to_addr
    assert msg.get_content() == "line 1\nline 2\n"


@pytest.mark.parametrize(
    ("subject", "body"),
    [("", "x"), ("a\nBcc: other@example.org", "x"), ("ok", "  \n "), ("ok", "x" * (NOTE_MAX_CHARS + 1))],
)
def test_build_note_rejects(subject: str, body: str) -> None:
    with pytest.raises(ValueError):
        build_note(BRIEF, subject, body)
