"""ヘッダの実態調査の試験（合成データのみ）。"""
from __future__ import annotations

from hibi.mail.headers import (
    count_distinct_recipients,
    is_bulk,
    parse_headers,
    spam_score,
    subject_encoding,
    survey_headers,
    survey_self_copies,
)
from hibi.mail.mutf7 import decode_mutf7

SPAM = (
    b"From: a@example.com\r\n"
    b"Subject: =?ISO-2022-JP?B?GyRCJUYlOSVIGyhC?=\r\n"
    b"X-Spam-Flag: YES\r\n"
    b"X-Spam-Status: Yes, score=7.3 required=5.0 tests=FOO\r\n"
    b"Authentication-Results: mx.example.jp; spf=fail smtp.mailfrom=a@example.com; dkim=none\r\n"
    b"\r\n"
)
HAM = (
    b"From: b@example.org\r\n"
    b"To: me@example.jp, Other <c@example.net>\r\n"
    b"Cc: d@example.net\r\n"
    b"Subject: =?UTF-8?B?44OG44K544OI?=\r\n"
    b"X-Spam-Status: No, score=-0.5\r\n"
    b"Authentication-Results: mx.example.jp; spf=pass; dkim=pass; dmarc=pass\r\n"
    b"List-Unsubscribe: <mailto:u@example.org>\r\n"
    b"\r\n"
)
RSPAMD = b"Subject: plain\r\nX-Spamd-Result: default: False [3.20 / 15.00]\r\n\r\n"


def test_survey_counts_only() -> None:
    survey = survey_headers([SPAM, HAM, RSPAMD])
    d = survey.to_dict()
    assert d["total"] == 3
    assert d["present"]["authentication-results"] == 2
    assert d["spam_flag"] == {"YES": 1}
    assert d["spam_status"] == {"Yes": 1, "No": 1}
    assert d["score_buckets"] == {"5-10": 1, "<0": 1, "2-5": 1}
    assert d["auth_results"]["spf=fail"] == 1
    assert d["auth_results"]["dmarc=pass"] == 1
    assert d["subject_encodings"] == {"iso-2022-jp": 1, "utf-8": 1, "ascii": 1}
    assert d["bulk"] == 1
    assert "x-spam-flag" in d["spam_header_names"] and "x-spamd-result" in d["spam_header_names"]
    # 件名・アドレスは集計に入らない
    text = repr(d)
    assert "example" not in text and "GyRC" not in text


def test_spam_score_variants() -> None:
    assert spam_score(parse_headers(b"X-Spam-Score: 4.5\r\n\r\n")) == 4.5
    assert spam_score(parse_headers(RSPAMD)) == 3.2
    assert spam_score(parse_headers(b"Subject: x\r\n\r\n")) is None


def test_is_bulk() -> None:
    assert is_bulk(parse_headers(b"Precedence: bulk\r\n\r\n"))
    assert is_bulk(parse_headers(b"Auto-Submitted: auto-generated\r\n\r\n"))
    assert not is_bulk(parse_headers(b"Auto-Submitted: no\r\n\r\n"))
    assert not is_bulk(parse_headers(b"Subject: hi\r\n\r\n"))


def test_subject_encoding_raw_8bit() -> None:
    assert subject_encoding(parse_headers("Subject: 日本語\r\n\r\n".encode("shift_jis"))) == "raw-8bit"
    assert subject_encoding(parse_headers(b"From: x\r\n\r\n")) == "none"


def test_count_distinct_recipients() -> None:
    assert count_distinct_recipients([HAM, b"To: ME@example.jp\r\nBcc: e@example.net\r\n\r\n"]) == 4


def test_decode_mutf7() -> None:
    assert decode_mutf7("INBOX") == "INBOX"
    assert decode_mutf7("&kAFP4W4IMOEw,DDr-") == "送信済メール"
    assert decode_mutf7("&j,dg0TDhMPww6w-") == "迷惑メール"
    assert decode_mutf7("A&-B") == "A&B"
    assert decode_mutf7("&!!!-") == "&!!!-"  # 壊れた符号はそのまま


GATEWAY = (
    b"Subject: =?UTF-8?B?W1NQQU1dIOOBguOChA==?=\r\n"
    b"X-KLMS-AntiSpam-Status: spam, bases: 2026/11/20\r\n"
    b"X-Forefront-Antispam-Report: CIP:192.0.2.1;CTRY:JP;SCL:5;SRV:BULK;\r\n"
    b"X-Microsoft-Antispam: BCL:7;\r\n"
    b"Authentication-Results: mx.example.ac.jp; spf=fail smtp.mailfrom=x@example.com\r\n"
    b"Authentication-Results: spf=pass (sender IP is 192.0.2.1) smtp.mailfrom=example.com; dkim=none\r\n"
    b"\r\n"
)


def test_survey_gateway_verdicts() -> None:
    d = survey_headers([GATEWAY] * 10 + [HAM]).to_dict()
    assert d["klms_status"] == {"spam": 10}
    assert d["ms_scl"] == {"5": 10}
    assert d["ms_bcl"] == {"7": 10}
    # 10 通以上の名前だけ出し、少ないもの（HAM の mx.example.jp）は「その他」にまとめる
    assert d["authserv_ids"] == {"mx.example.ac.jp": 10, "(なし)": 10, "(その他)": 1}
    assert d["subject_spam_tag"] == 10
    # アドレス・IP・件名は集計に入らない
    text = repr(d)
    assert "x@example.com" not in text and "192.0.2.1" not in text and "SPAM]" not in text


ME = frozenset({"me@example.jp", "me@example.org"})
COPIES = [
    # Bcc の控え（返信）
    b"From: Me <ME@example.jp>\r\nTo: a@example.net\r\nIn-Reply-To: <x@example.net>\r\n\r\n",
    # 別のアドレスから、自分だけ宛て
    b"From: me@example.org\r\nTo: me@example.jp\r\n\r\n",
    # 他人と自分
    b"From: me@example.jp\r\nTo: b@example.net\r\nCc: me@example.jp, a@example.net\r\n\r\n",
    # hibi のブリーフィングと他人のメールは数えない
    b"From: me@example.jp\r\nTo: me@example.jp\r\nX-Hibi-Briefing: 1\r\n\r\n",
    b"From: someone-me@example.jp\r\nTo: me@example.jp\r\n\r\n",
]


def test_survey_self_copies() -> None:
    d = survey_self_copies(COPIES, ME)
    assert d == {"total": 3, "bcc_copy": 1, "self_only": 1, "with_others": 1, "replies": 1, "distinct_recipients": 2}
    assert "example" not in repr(d)


def test_count_distinct_recipients_excludes_self() -> None:
    assert count_distinct_recipients(COPIES[:3], ME) == 2
