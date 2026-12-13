"""自分宛ての送信（ブリーフィング、design.md §9）。

宛先は設定の 1 件（`[briefing] to`）に固定し、それ以外には送れない。平文のまま送らないよう、
STARTTLS を求める設定でサーバーが対応していなければ送らない。
"""
from __future__ import annotations

import smtplib
import socket
import ssl
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid
from pathlib import Path

from hibi.config import BriefingConfig
from hibi.secrets import read_secret

BRIEFING_HEADER = "X-Hibi-Briefing"
NOTE_SUBJECT_PREFIX = "[hibi] "
NOTE_MAX_CHARS = 20000  # 知らせの本文の上限（長い出力をそのまま送らない）
DEFAULT_TIMEOUT_SECONDS = 30


class RecipientNotAllowed(Exception):
    """設定の宛先以外に送ろうとした。"""


class TlsUnavailable(Exception):
    """STARTTLS を求めたが、サーバーが対応していない。"""


def build_message(cfg: BriefingConfig, subject: str, text: str, html: str | None = None) -> EmailMessage:
    """ブリーフィングのメールを作る。取り込みが読み飛ばせるよう `X-Hibi-Briefing` を付ける。"""
    msg = EmailMessage()
    msg["From"] = cfg.from_addr
    msg["To"] = cfg.to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg.from_addr.rsplit("@", 1)[1])
    msg[BRIEFING_HEADER] = "1"
    msg.set_content(text)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return msg


def build_note(cfg: BriefingConfig, subject: str, body: str) -> EmailMessage:
    """ほかの仕組みが出した短い知らせを、ブリーフィングと同じ経路で自分宛てのメールにする。

    件名は 1 行。本文は空にできず、`NOTE_MAX_CHARS` 文字まで。
    """
    subject = subject.strip()
    if not subject or "\n" in subject or "\r" in subject:
        raise ValueError("件名は 1 行で、空にできません")
    body = body.strip()
    if not body:
        raise ValueError("本文が空です")
    if len(body) > NOTE_MAX_CHARS:
        raise ValueError(f"本文が長すぎます（{len(body)} 文字。上限 {NOTE_MAX_CHARS}）")
    return build_message(cfg, subject=NOTE_SUBJECT_PREFIX + subject, text=body + "\n")


def _check_recipients(cfg: BriefingConfig, msg: EmailMessage) -> None:
    fields = [str(v) for name in ("To", "Cc", "Bcc") for v in (msg.get_all(name) or [])]
    addresses = {addr.strip().lower() for _, addr in getaddresses(fields) if addr}
    if addresses != {cfg.to_addr.lower()}:
        raise RecipientNotAllowed("宛先は設定の `[briefing] to` の 1 件だけにできます")


def send_to_self(
    cfg: BriefingConfig,
    msg: EmailMessage,
    home: Path,
    smtp_factory: Callable[..., smtplib.SMTP] = smtplib.SMTP,
) -> None:
    """設定の宛先 1 件にだけ送る。"""
    _check_recipients(cfg, msg)
    local_hostname = socket.getfqdn()
    with smtp_factory(cfg.smtp_host, cfg.smtp_port, local_hostname=local_hostname, timeout=DEFAULT_TIMEOUT_SECONDS) as smtp:
        smtp.ehlo()
        if cfg.starttls:
            if not smtp.has_extn("starttls"):
                raise TlsUnavailable(f"{cfg.smtp_host} が STARTTLS に対応していません（平文では送りません）")
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        if cfg.smtp_username:
            smtp.login(cfg.smtp_username, read_secret(home, cfg.secret_name))
        smtp.send_message(msg, from_addr=cfg.from_addr, to_addrs=[cfg.to_addr])
