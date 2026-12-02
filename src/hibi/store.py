"""キャッシュの保存先 `~/.hibi/hibi.db`（SQLite、design.md §4）。

メッセージとカレンダーの写しはキャッシュで、サーバーから取り直せる。正本（タスクの記録・書き込みの記録）はここに置かない。
本文は期限（既定 60 日）を過ぎたら消す。
"""
from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

DB_FILE_NAME = "hibi.db"
# IN (...) に一度に渡す数の上限（SQLite の変数の上限より十分小さく）
SQL_IN_CHUNK = 500
SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS mail_folders (
    account TEXT NOT NULL,
    folder TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    last_uid INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account, folder)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    folder TEXT NOT NULL,
    folder_kind TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    message_id TEXT,
    in_reply_to TEXT,
    refs TEXT,
    thread_key TEXT,
    from_addr TEXT,
    from_name TEXT,
    to_addrs TEXT,
    cc_addrs TEXT,
    subject TEXT,
    sent_at TEXT,
    received_at TEXT NOT NULL,
    size INTEGER,
    flags TEXT,
    category TEXT NOT NULL,
    reasons TEXT,
    self_sent INTEGER NOT NULL DEFAULT 0,
    first_contact INTEGER NOT NULL DEFAULT 0,
    body_text TEXT,
    body_fetched_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (account, folder, uidvalidity, uid)
);
CREATE INDEX IF NOT EXISTS messages_received ON messages (received_at);
CREATE INDEX IF NOT EXISTS messages_message_id ON messages (message_id);
CREATE INDEX IF NOT EXISTS messages_thread ON messages (thread_key);

CREATE TABLE IF NOT EXISTS invites (
    id INTEGER PRIMARY KEY,
    message_rowid INTEGER NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
    method TEXT,
    ical_uid TEXT,
    sequence INTEGER,
    summary TEXT,
    start TEXT,
    end TEXT,
    all_day INTEGER NOT NULL DEFAULT 0,
    organizer TEXT,
    location TEXT
);
CREATE INDEX IF NOT EXISTS invites_start ON invites (start);

CREATE TABLE IF NOT EXISTS bounces (
    id INTEGER PRIMARY KEY,
    message_rowid INTEGER NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
    original_message_id TEXT,
    original_from TEXT,
    original_subject TEXT,
    final_recipient TEXT,
    status TEXT,
    diagnostic TEXT,
    self_sent INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS calendar_events (
    calendar_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    status TEXT,
    summary TEXT,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    all_day INTEGER NOT NULL DEFAULT 0,
    transparency TEXT,
    location TEXT,
    ical_uid TEXT,
    hibi_id TEXT,
    updated TEXT,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (calendar_id, event_id)
);
CREATE INDEX IF NOT EXISTS calendar_events_start ON calendar_events (start);

CREATE TABLE IF NOT EXISTS extractions (
    message_key TEXT NOT NULL,
    version TEXT NOT NULL,
    message_id TEXT,
    items TEXT,
    kept INTEGER NOT NULL DEFAULT 0,
    seconds REAL,
    error TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (message_key, version)
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    job TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    ok INTEGER,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS runs_job ON runs (job, started_at);

-- タスクに関連する kioku の会話（related.py、§10）。タスクの正本には書かない。閉じたタスクの行は消す
CREATE TABLE IF NOT EXISTS related_sessions (
    task_id TEXT PRIMARY KEY,
    terms TEXT NOT NULL,
    sessions TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS briefings (
    day TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL,
    message_id TEXT
);

-- 場所の出入り（§5.4）。iPhone のショートカットから届く。座標は持たない。30 日で消す
CREATE TABLE IF NOT EXISTS place_events (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    place TEXT NOT NULL,
    event TEXT NOT NULL,
    via TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS place_events_at ON place_events (at);
"""
# 後から足した列（表, 列, 型）。古い hibi.db には ALTER TABLE で足す
ADDED_COLUMNS = (("calendar_events", "location", "TEXT"),)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True)
class FolderState:
    uidvalidity: int
    last_uid: int


class Store:
    """hibi.db の窓口。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @classmethod
    def open(cls, home: Path) -> Store:
        """`<home>/hibi.db` を開く（無ければ作る。ディレクトリは 0700、ファイルは 0600）。"""
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = home / DB_FILE_NAME
        if not path.exists():
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        conn = sqlite3.connect(path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        store = cls(conn)
        store.migrate()
        return store

    @classmethod
    def memory(cls) -> Store:
        """試験用のメモリ上の DB。"""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        store = cls(conn)
        store.migrate()
        return store

    def migrate(self) -> None:
        self.conn.executescript(SCHEMA)
        for table, column, kind in ADDED_COLUMNS:
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        self.conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # --- 関連する会話（related.py）
    def related_rows(self, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        """タスク id → {terms, sessions（list）, fetched_at}。"""
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(task_ids), SQL_IN_CHUNK):
            chunk = task_ids[i:i + SQL_IN_CHUNK]
            for r in self.conn.execute(f"SELECT * FROM related_sessions WHERE task_id IN ({','.join('?' * len(chunk))})", chunk):
                out[r["task_id"]] = {"terms": r["terms"], "sessions": json.loads(r["sessions"]), "fetched_at": r["fetched_at"]}
        return out

    def put_related(self, task_id: str, terms: str, sessions: list[dict[str, Any]], fetched_at: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO related_sessions (task_id, terms, sessions, fetched_at) VALUES (?, ?, ?, ?)",
                          (task_id, terms, json.dumps(sessions, ensure_ascii=False), fetched_at))
        self.conn.commit()

    def prune_related(self, keep: set[str]) -> int:
        """keep に無いタスク（閉じた・消えた）の行を消す。消した数。"""
        gone = [r["task_id"] for r in self.conn.execute("SELECT task_id FROM related_sessions") if r["task_id"] not in keep]
        for task_id in gone:
            self.conn.execute("DELETE FROM related_sessions WHERE task_id = ?", (task_id,))
        self.conn.commit()
        return len(gone)

    # --- 小さな設定値
    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    # --- メールのフォルダの状態
    def folder_state(self, account: str, folder: str) -> FolderState | None:
        row = self.conn.execute(
            "SELECT uidvalidity, last_uid FROM mail_folders WHERE account = ? AND folder = ?", (account, folder)
        ).fetchone()
        return FolderState(row["uidvalidity"], row["last_uid"]) if row else None

    def set_folder_state(self, account: str, folder: str, uidvalidity: int, last_uid: int) -> None:
        self.conn.execute(
            "INSERT INTO mail_folders (account, folder, uidvalidity, last_uid, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (account, folder) DO UPDATE SET uidvalidity = excluded.uidvalidity, "
            "last_uid = excluded.last_uid, updated_at = excluded.updated_at",
            (account, folder, uidvalidity, last_uid, now_iso()),
        )

    def drop_folder(self, account: str, folder: str) -> int:
        """UIDVALIDITY が変わったフォルダの写しを消す（読み直すため）。消した件数を返す。"""
        cur = self.conn.execute("DELETE FROM messages WHERE account = ? AND folder = ?", (account, folder))
        self.conn.execute("DELETE FROM mail_folders WHERE account = ? AND folder = ?", (account, folder))
        return cur.rowcount

    def reset_mail(self) -> int:
        """メールの写しとフォルダの状態を消す（規則を変えたあと、取り直して仕分けし直すため）。消した件数を返す。"""
        count = self.conn.execute("DELETE FROM messages").rowcount
        self.conn.execute("DELETE FROM mail_folders")
        self.conn.commit()
        return count

    # --- メッセージ
    def insert_message(self, row: dict[str, object]) -> int | None:
        """メッセージを 1 件入れる。すでにあれば入れずに None を返す。"""
        columns = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        cur = self.conn.execute(f"INSERT OR IGNORE INTO messages ({columns}) VALUES ({placeholders})", tuple(row.values()))
        return cur.lastrowid if cur.rowcount else None

    def insert_invite(self, message_rowid: int, invite: dict[str, object]) -> None:
        row = {"message_rowid": message_rowid, **invite}
        columns = ", ".join(row)
        self.conn.execute(f"INSERT INTO invites ({columns}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))

    def message_ids_in(self, categories: Iterable[str]) -> set[str]:
        """区分のどれかに入った Message-ID（アカウントをまたいで重なりを除くのに使う）。"""
        cats = tuple(categories)
        rows = self.conn.execute(
            f"SELECT DISTINCT message_id FROM messages WHERE message_id IS NOT NULL AND category IN ({', '.join('?' for _ in cats)})",
            cats,
        )
        return {row["message_id"] for row in rows}

    def has_body(self, message_id: str) -> bool:
        """同じ Message-ID の本文をすでに持っているか（別のアカウントで取ったものを含む）。"""
        row = self.conn.execute(
            "SELECT 1 FROM messages WHERE message_id = ? AND body_text IS NOT NULL LIMIT 1", (message_id,)
        ).fetchone()
        return row is not None

    def insert_bounce(self, message_rowid: int, bounce: dict[str, object], self_sent: bool) -> None:
        row = {"message_rowid": message_rowid, **bounce, "self_sent": int(self_sent)}
        columns = ", ".join(row)
        self.conn.execute(f"INSERT INTO bounces ({columns}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))

    def mark_spam(self, message_id: str, reason: str) -> int:
        """同じ Message-ID のメール（全アカウント）を迷惑メールにする。変えた件数を返す。"""
        return self.conn.execute(
            "UPDATE messages SET category = 'spam', reasons = ? WHERE message_id = ? AND category NOT IN ('self', 'hibi')",
            (reason, message_id),
        ).rowcount

    def known_correspondents(self) -> set[str]:
        """送信済みの控えの宛先（To・Cc）。自分は含めない呼び出し側で除く。"""
        addrs: set[str] = set()
        for row in self.conn.execute("SELECT to_addrs, cc_addrs FROM messages WHERE self_sent = 1"):
            for field in (row["to_addrs"], row["cc_addrs"]):
                addrs.update(a for a in (field or "").split(",") if a)
        return addrs

    def replied_message_ids(self) -> set[str]:
        """自分の送信が返信している Message-ID（In-Reply-To と References）。"""
        ids: set[str] = set()
        for row in self.conn.execute("SELECT in_reply_to, refs FROM messages WHERE self_sent = 1"):
            ids.update(x for x in (row["in_reply_to"] or "").split() if x)
            ids.update(x for x in (row["refs"] or "").split() if x)
        return ids

    def received_at_of(self, message_id: str) -> str | None:
        """Message-ID から受け取りの時刻を引く。"""
        row = self.conn.execute("SELECT received_at FROM messages WHERE message_id = ? LIMIT 1", (message_id,)).fetchone()
        return row["received_at"] if row else None

    def subjects_since(self, prefix: str, after: str) -> list[str]:
        """件名が `prefix` で始まり、`after` より後に受け取ったメッセージの件名。"""
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self.conn.execute(
            "SELECT subject FROM messages WHERE subject LIKE ? ESCAPE '\\' AND received_at > ?", (escaped + "%", after)
        )
        return [r["subject"] or "" for r in rows]

    def purge_bodies(self, before: str) -> int:
        """受け取りが `before` より前のメッセージの本文を消す（ヘッダは残す）。"""
        cur = self.conn.execute(
            "UPDATE messages SET body_text = NULL WHERE body_text IS NOT NULL AND received_at < ?", (before,)
        )
        return cur.rowcount

    def purge_messages(self, before: str) -> int:
        """受け取りが `before` より前のメッセージを消す（ヘッダの保持期限、既定 1 年）。"""
        return self.conn.execute("DELETE FROM messages WHERE received_at < ?", (before,)).rowcount

    # --- カレンダーの写し
    def replace_calendar_window(self, calendar_id: str, start: str, end: str, events: Iterable[dict[str, object]]) -> int:
        """期間に重なる写しを入れ替える。入れた件数を返す。"""
        self.conn.execute(
            "DELETE FROM calendar_events WHERE calendar_id = ? AND end > ? AND start < ?", (calendar_id, start, end)
        )
        count = 0
        for event in events:
            row = {"calendar_id": calendar_id, **event}
            columns = ", ".join(row)
            self.conn.execute(
                f"INSERT OR REPLACE INTO calendar_events ({columns}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values())
            )
            count += 1
        return count

    # --- 実行の記録
    def start_run(self, job: str) -> int:
        cur = self.conn.execute("INSERT INTO runs (job, started_at) VALUES (?, ?)", (job, now_iso()))
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def finish_run(self, run_id: int, ok: bool, detail: str) -> None:
        self.conn.execute("UPDATE runs SET finished_at = ?, ok = ?, detail = ? WHERE id = ?", (now_iso(), int(ok), detail, run_id))
        self.conn.commit()

    def last_success(self, job: str) -> str | None:
        row = self.conn.execute(
            "SELECT finished_at FROM runs WHERE job = ? AND ok = 1 ORDER BY id DESC LIMIT 1", (job,)
        ).fetchone()
        return row["finished_at"] if row else None

    def recent_failures(self, job: str, since: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT started_at, detail FROM runs WHERE job = ? AND ok = 0 AND started_at >= ? ORDER BY id", (job, since)
            )
        )

    # --- ブリーフィング
    def briefing_sent(self, day: str) -> bool:
        return self.conn.execute("SELECT 1 FROM briefings WHERE day = ?", (day,)).fetchone() is not None

    def mark_briefing(self, day: str, message_id: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO briefings (day, sent_at, message_id) VALUES (?, ?, ?)", (day, now_iso(), message_id)
        )
        self.conn.commit()

    def last_briefing_at(self) -> str | None:
        row = self.conn.execute("SELECT sent_at FROM briefings ORDER BY sent_at DESC LIMIT 1").fetchone()
        return row["sent_at"] if row else None
