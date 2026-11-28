"""メールの解析と規則の仕分けの試験（合成データのみ）。"""
from __future__ import annotations

from email.header import Header

from hibi.mail.classify import Rules, classify
from hibi.mail.parse import body_to_text, decode_text, extract_invites, html_to_text, parse_meta

ME = frozenset({"me@example.jp", "me@example.org"})
RULES = Rules(
    self_addresses=ME,
    known_correspondents=frozenset({"friend@example.net"}),
    trusted_authserv_ids=frozenset({"mx.example.ac.jp"}),
    org_domains=("example.ac.jp",),
    org_names=("例大学",),
)


def _headers(**fields: str) -> bytes:
    lines = [f"{k.replace('_', '-')}: {v}" for k, v in fields.items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")


def test_parse_meta_decodes_japanese_and_threads() -> None:
    subject = Header("会議の件", "iso-2022-jp").encode()
    name = Header("山田 花子", "utf-8").encode()
    meta = parse_meta(
        _headers(
            From=f"{name} <Hanako@Example.NET>",
            To="Me <me@example.jp>, x@example.com",
            Cc="me@example.org",
            Subject=subject,
            Message_ID="<b@x>",
            In_Reply_To="<a@x>",
            References="<root@x> <a@x>",
            Date="Sat, 21 Nov 2026 10:00:00 +0900",
        )
    )
    assert meta.subject == "会議の件"
    assert meta.from_name == "山田 花子" and meta.from_addr == "hanako@example.net"
    assert meta.to_addrs == ["me@example.jp", "x@example.com"] and meta.cc_addrs == ["me@example.org"]
    assert meta.thread_key == "<root@x>" and meta.in_reply_to == ["<a@x>"]
    assert meta.sent_at is not None and meta.sent_at.hour == 10


def test_decode_text_broken_is_kept() -> None:
    assert decode_text("=?unknown-charset?B?AAAA?=") != ""


def test_body_prefers_plain_and_reads_iso2022jp() -> None:
    raw = (
        b"MIME-Version: 1.0\r\nContent-Type: multipart/alternative; boundary=b\r\n\r\n"
        b"--b\r\nContent-Type: text/plain; charset=ISO-2022-JP\r\n\r\n" + "本文です".encode("iso-2022-jp") + b"\r\n"
        b"--b\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>html</p>\r\n--b--\r\n"
    )
    assert body_to_text(raw) == "本文です"


def test_body_html_only_and_undeclared_cp932() -> None:
    raw = b"Content-Type: text/html\r\n\r\n<html><style>x{}</style><p>" + "一行目".encode("cp932") + b"</p><p>two</p></html>"
    assert body_to_text(raw) == "一行目\n\ntwo"
    assert html_to_text("<script>bad()</script>ok") == "ok"


ICS = (
    "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:abc@example.net\r\nSEQUENCE:2\r\n"
    "DTSTART;TZID=Asia/Tokyo:20261125T100000\r\nDTEND;TZID=Asia/Tokyo:20261125T110000\r\n"
    "SUMMARY:打ち合わせ\r\nORGANIZER:mailto:Boss@Example.NET\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)


def test_extract_invites() -> None:
    raw = (
        b"Content-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
        b"--b\r\nContent-Type: text/calendar; method=REQUEST; charset=utf-8\r\n\r\n" + ICS.encode() + b"\r\n--b--\r\n"
    )
    (invite,) = extract_invites(raw)
    assert invite.method == "REQUEST" and invite.ical_uid == "abc@example.net" and invite.sequence == 2
    assert invite.summary == "打ち合わせ" and invite.organizer == "boss@example.net"
    assert invite.start.isoformat() == "2026-11-25T10:00:00+09:00" and not invite.all_day
    assert extract_invites(b"Content-Type: text/calendar\r\n\r\nnot ical") == []


def _classify(**fields: str) -> str:
    return classify(parse_meta(_headers(**fields)), RULES).category


def test_classify_order() -> None:
    assert _classify(From="me@example.jp", To="me@example.jp", X_Hibi_Briefing="1") == "hibi"
    assert _classify(From="Me <me@example.org>", To="a@example.net") == "self"
    assert _classify(From="a@example.net", To="me@example.jp", X_Spam_Flag="YES") == "spam"
    assert _classify(From="a@example.net", To="me@example.jp", List_Id="<l.example.net>") == "bulk"
    assert _classify(From="no-reply@example.ac.jp", To="me@example.jp") == "notice"
    assert _classify(From="friend@example.net", To="x@example.com") == "correspondent"
    assert _classify(From="a@example.net", To="me@example.jp") == "direct"
    assert _classify(From="a@example.net", To="x@example.com", Cc="me@example.org") == "cc"
    assert _classify(From="staff@dept.example.ac.jp", To="all@example.ac.jp") == "notice"
    assert _classify(From="a@example.net", To="home@example.com") == "other"


def test_trusted_auth_failure_only_from_trusted_server() -> None:
    fail = "mx.example.ac.jp; spf=fail smtp.mailfrom=a@example.net; dkim=none; dmarc=none"
    assert _classify(From="a@example.net", To="me@example.jp", Authentication_Results=fail) == "suspect"
    dmarc = "mx.example.ac.jp; spf=pass; dkim=pass; dmarc=fail"
    assert _classify(From="a@example.net", To="me@example.jp", Authentication_Results=dmarc) == "suspect"
    # 信頼しないサーバーの結果や、DKIM の失敗だけでは疑わない
    assert _classify(From="a@example.net", To="me@example.jp", Authentication_Results="evil.example; dmarc=fail") == "direct"
    dkim_only = "mx.example.ac.jp; spf=pass; dkim=fail; dmarc=none"
    assert _classify(From="a@example.net", To="me@example.jp", Authentication_Results=dkim_only) == "direct"


def test_display_name_spoof() -> None:
    assert _classify(From=f"{Header('例大学 事務', 'utf-8').encode()} <x@phish.example>", To="me@example.jp") == "suspect"
    assert _classify(From='"boss@example.ac.jp" <x@phish.example>', To="me@example.jp") == "suspect"
    assert _classify(From=f"{Header('例大学 事務', 'utf-8').encode()} <x@example.ac.jp>", To="me@example.jp") == "direct"
    # やり取りのある相手（取引先が表示名に組織の名前を入れる）は、表示名では疑わない
    assert _classify(From=f"{Header('書店 例大学担当', 'utf-8').encode()} <friend@example.net>", To="me@example.jp") == "correspondent"


def test_first_contact() -> None:
    verdict = classify(parse_meta(_headers(From="new@example.net", To="me@example.jp")), RULES)
    assert verdict.first_contact
    assert not classify(parse_meta(_headers(From="x@example.ac.jp", To="me@example.jp")), RULES).first_contact


def test_bidi_control_is_spam() -> None:
    name = Header("‮emirP‬", "utf-8").encode()
    assert _classify(From=f"{name} <x@phish.example>", To="me@example.jp") == "spam"
    assert _classify(From="x@phish.example", To="me@example.jp", Subject=Header("更新⁦のお知らせ", "utf-8").encode()) == "spam"


DSN = (
    b"From: MAILER-DAEMON@relay.example.ac.jp (Mail Delivery System)\r\nTo: me@example.jp\r\n"
    b"Subject: Undelivered Mail Returned to Sender\r\n"
    b'Content-Type: multipart/report; report-type=delivery-status; boundary="b"\r\n\r\n'
    b"--b\r\nContent-Type: text/plain\r\n\r\nsorry\r\n"
    b"--b\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; relay\r\n\r\n"
    b"Final-Recipient: rfc822; Fwd@Example.org\r\nAction: failed\r\nStatus: 5.0.0\r\n"
    b"Diagnostic-Code: smtp; 550 rejected by content scan\r\n\r\n"
    b"--b\r\nContent-Type: text/rfc822-headers\r\n\r\n"
    b"From: Phish <p@phish.example>\r\nTo: me@example.jp\r\nSubject: =?UTF-8?B?5pu05paw?=\r\nMessage-ID: <orig@phish.example>\r\n\r\n"
    b"--b--\r\n"
)


def test_bounce_classify_and_parse() -> None:
    from hibi.mail.parse import parse_bounce

    assert classify(parse_meta(DSN.split(b"\r\n\r\n")[0] + b"\r\n\r\n"), RULES).category == "bounce"
    assert _classify(From="postmaster@example.net", To="me@example.jp", Subject="Delivery Status Notification (Failure)") == "bounce"
    bounce = parse_bounce(DSN)
    assert bounce is not None
    assert bounce.original_message_id == "<orig@phish.example>" and bounce.original_from == "p@phish.example"
    assert bounce.original_subject == "更新" and bounce.final_recipient == "fwd@example.org"
    assert bounce.status == "5.0.0" and "content scan" in (bounce.diagnostic or "")
    assert parse_bounce(b"Content-Type: text/plain\r\n\r\nhello") is None
