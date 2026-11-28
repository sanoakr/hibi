"""読み取り専用の IMAP ラッパの試験（合成データのみ）。"""
from __future__ import annotations

from datetime import date

import pytest

from hibi.mail.imap_ro import (
    ImapReadOnlyError,
    ReadOnlyImap,
    imap_date,
    iter_fetch_items,
    parse_internaldate,
    parse_list_line,
    parse_uid,
    quote_mailbox,
    uid_ranges,
    validate_fetch_items,
)


class FakeClient:
    """imaplib.IMAP4 の代わり。送られた命令を記録する。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"3"]

    def response(self, code):
        return code, [b"1700000000"]

    def uid(self, command, *args):
        self.calls.append(("uid", command, *args))
        if command == "SEARCH":
            return "OK", [b"1 2 3"]
        return "OK", [(b"1 (UID 1 INTERNALDATE \"21-Nov-2026 09:00:00 +0900\" BODY[HEADER] {5}", b"X: y\r\n"), b")"]


@pytest.mark.parametrize(
    "items",
    [
        "(UID INTERNALDATE)",
        "(UID BODY.PEEK[HEADER])",
        "(UID BODY.PEEK[HEADER.FIELDS (TO CC BCC)])",
        "(UID FLAGS RFC822.SIZE BODY.PEEK[]<0.2048>)",
        "uid body.peek[text]",
    ],
)
def test_allowed_fetch_items(items: str) -> None:
    validate_fetch_items(items)


@pytest.mark.parametrize(
    "items",
    [
        "(UID BODY[HEADER])",  # \Seen が付く
        "(UID RFC822)",
        "(RFC822.TEXT)",
        "(UID BODY[])",
        "()",
        "(UID FLAGS) +FLAGS (\\Deleted)",
    ],
)
def test_rejected_fetch_items(items: str) -> None:
    with pytest.raises(ImapReadOnlyError):
        validate_fetch_items(items)


def test_examine_uses_readonly_select() -> None:
    client = FakeClient()
    imap = ReadOnlyImap(client)  # type: ignore[arg-type]
    info = imap.examine("INBOX")
    assert client.calls == [("select", '"INBOX"', True)]
    assert info.exists == 3
    assert info.uidvalidity == 1700000000


def test_search_and_fetch_require_examine() -> None:
    imap = ReadOnlyImap(FakeClient())  # type: ignore[arg-type]
    with pytest.raises(ImapReadOnlyError):
        imap.uid_search("ALL")
    with pytest.raises(ImapReadOnlyError):
        imap.uid_fetch([1], "(UID)")


def test_fetch_rejects_before_sending() -> None:
    client = FakeClient()
    imap = ReadOnlyImap(client)  # type: ignore[arg-type]
    imap.examine("INBOX")
    with pytest.raises(ImapReadOnlyError):
        imap.uid_fetch([1], "(BODY[])")
    assert not any(c[0] == "uid" for c in client.calls)


def test_no_write_methods() -> None:
    for name in ("store", "expunge", "copy", "move", "append", "delete", "create", "rename", "select"):
        assert not hasattr(ReadOnlyImap, name)


def test_uid_ranges() -> None:
    assert uid_ranges([5, 1, 2, 3, 7, 9, 10]) == "1:3,5,7,9:10"
    assert uid_ranges([4]) == "4"
    with pytest.raises(ValueError):
        uid_ranges([])


def test_imap_date_is_locale_independent() -> None:
    assert imap_date(date(2026, 11, 1)) == "01-Nov-2026"


def test_quote_mailbox() -> None:
    assert quote_mailbox('a "b"\\c') == '"a \\"b\\"\\\\c"'
    with pytest.raises(ValueError):
        quote_mailbox("a\r\nb")


def test_parse_list_line_quoted_and_literal() -> None:
    folder = parse_list_line(b'(\\HasNoChildren \\Sent) "/" "&kAFP4W4IMOEw,DDr-"')
    assert folder is not None
    assert folder.name == "送信済メール"
    assert folder.raw_name == "&kAFP4W4IMOEw,DDr-"
    assert folder.special_use == frozenset({"\\Sent"})

    literal = parse_list_line((b'(\\HasNoChildren) "." {5}', b"Junk!"))
    assert literal is not None and literal.raw_name == "Junk!"

    noselect = parse_list_line(b'(\\Noselect \\HasChildren) "/" "Folders"')
    assert noselect is not None and not noselect.selectable

    plain = parse_list_line(b'(\\HasNoChildren) "/" INBOX')
    assert plain is not None and plain.raw_name == "INBOX"


def test_fetch_response_parsing() -> None:
    data = [
        (b'1 (UID 42 INTERNALDATE "21-Nov-2026 09:00:00 +0900" BODY[HEADER] {5}', b"X: y\r\n"),
        b")",
        b'2 (UID 43 INTERNALDATE "20-Nov-2026 23:59:00 +0000")',
    ]
    items = list(iter_fetch_items(data))
    assert [parse_uid(meta) for meta, _ in items] == [42, 43]
    assert items[0][1] == b"X: y\r\n" and items[1][1] is None
    assert parse_internaldate(items[0][0]) is not None
