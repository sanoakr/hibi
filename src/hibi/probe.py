"""段階 P0 の接続確認（design.md §13）。

IMAP にログインし、対応機能・フォルダの構成・1 日あたりの通数・ヘッダの実態を調べる。
メールは読み取り専用で開き（ReadOnlyImap）、出力は件数などの集計だけにする。件名・アドレス・本文は出さない。
"""
from __future__ import annotations

import json
import os
import re
import statistics
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

from hibi.config import MailAccount
from hibi.mail.headers import count_distinct_recipients, survey_headers, survey_self_copies
from hibi.mail.imap_ro import (
    Folder,
    ReadOnlyImap,
    imap_date,
    iter_fetch_items,
    parse_internaldate,
)
from hibi.secrets import read_secret

DEFAULT_DAYS = 30
DEFAULT_SAMPLE = 300
JUNK_SAMPLE = 200
SENT_LOOKBACK_DAYS = 365
PROBE_DIR_NAME = "probe"
# 特別な用途の印が無いサーバーのために、名前でも探す
_KIND_PATTERNS: dict[str, re.Pattern[str]] = {
    "junk": re.compile(r"junk|spam|迷惑", re.IGNORECASE),
    "sent": re.compile(r"sent|送信", re.IGNORECASE),
    "drafts": re.compile(r"draft|下書き", re.IGNORECASE),
    "trash": re.compile(r"trash|deleted|ゴミ|削除", re.IGNORECASE),
    "archive": re.compile(r"archive|アーカイブ", re.IGNORECASE),
}
_SPECIAL_TO_KIND = {"\\Junk": "junk", "\\Sent": "sent", "\\Drafts": "drafts", "\\Trash": "trash", "\\Archive": "archive"}


def folder_kind(folder: Folder) -> str | None:
    """フォルダの用途（inbox / junk / sent / drafts / trash / archive）。分からなければ None。"""
    if folder.raw_name.upper() == "INBOX":
        return "inbox"
    for flag in folder.special_use:
        if flag in _SPECIAL_TO_KIND:
            return _SPECIAL_TO_KIND[flag]
    leaf = re.split(r"[./]", folder.name)[-1]
    for kind, pattern in _KIND_PATTERNS.items():
        if pattern.search(leaf):
            return kind
    return None


def pick_folder(folders: list[Folder], kind: str) -> Folder | None:
    """用途に合うフォルダを 1 つ選ぶ。特別な用途の印があるものを優先する。"""
    candidates = [f for f in folders if f.selectable and folder_kind(f) == kind]
    candidates.sort(key=lambda f: (not f.special_use, len(f.raw_name)))
    return candidates[0] if candidates else None


def daily_stats(dates: list[date], since: date, until: date) -> dict[str, float | int]:
    """期間内の日ごとの通数の平均・中央値・最大。来なかった日も 0 として数える。"""
    days = (until - since).days + 1
    per_day = Counter(d for d in dates if since <= d <= until)
    counts = [per_day.get(since + timedelta(days=i), 0) for i in range(days)]
    return {
        "days": days,
        "total": sum(counts),
        "mean": round(statistics.fmean(counts), 1) if counts else 0,
        "median": statistics.median(counts) if counts else 0,
        "max": max(counts) if counts else 0,
    }


def _fetch_dates(imap: ReadOnlyImap, uids: list[int]) -> list[date]:
    if not uids:
        return []
    data = imap.uid_fetch(uids, "(UID INTERNALDATE)")
    result = []
    for meta, _ in iter_fetch_items(data):
        stamp = parse_internaldate(meta)
        if stamp is not None:
            result.append(stamp.date())
    return result


def _fetch_headers(imap: ReadOnlyImap, uids: list[int], fields: str | None = None) -> list[bytes]:
    if not uids:
        return []
    section = f"BODY.PEEK[HEADER.FIELDS ({fields})]" if fields else "BODY.PEEK[HEADER]"
    data = imap.uid_fetch(uids, f"(UID {section})")
    return [literal for _, literal in iter_fetch_items(data) if literal]


def _folder_volume(imap: ReadOnlyImap, folder: Folder, since: date, until: date) -> dict[str, object]:
    info = imap.examine(folder.raw_name)
    uids = imap.uid_search("SINCE", imap_date(since))
    stats = daily_stats(_fetch_dates(imap, uids), since, until)
    return {"name": folder.name, "exists": info.exists, "uidvalidity_present": info.uidvalidity is not None, **stats}


def probe_account(
    acct: MailAccount,
    home: Path,
    days: int = DEFAULT_DAYS,
    sample: int = DEFAULT_SAMPLE,
    connect: Callable[[str, int], ReadOnlyImap] = ReadOnlyImap.connect,
    today: date | None = None,
    self_addresses: frozenset[str] | None = None,
) -> dict[str, object]:
    """1 つのアカウントを調べ、集計だけの辞書を返す。`self_addresses` が無ければアカウントのアドレスだけを自分とみなす。"""
    today = today or date.today()
    self_addresses = self_addresses or frozenset({acct.address.lower()})
    year_ago = imap_date(today - timedelta(days=SENT_LOOKBACK_DAYS))
    since = today - timedelta(days=days - 1)
    report: dict[str, object] = {"account": acct.id, "host": acct.imap_host, "probed_at": datetime.now().isoformat(timespec="seconds")}

    imap = connect(acct.imap_host, acct.imap_port)
    try:
        report["capabilities_before_login"] = sorted(imap.capabilities())
        imap.login(acct.username, read_secret(home, acct.secret_name))
        caps = imap.capabilities()
        report["capabilities"] = sorted(caps)
        report["features"] = {
            name: name in caps for name in ("IDLE", "CONDSTORE", "QRESYNC", "SPECIAL-USE", "UIDPLUS", "MOVE", "X-GM-EXT-1")
        }

        folders = imap.list_folders()
        named: list[dict[str, object]] = []
        others = 0
        for folder in folders:
            kind = folder_kind(folder)
            if kind is None:
                others += 1
                continue
            named.append(
                {
                    "name": folder.name,
                    "kind": kind,
                    "special_use": sorted(folder.special_use),
                    "messages": imap.status_messages(folder.raw_name) if folder.selectable else None,
                }
            )
        report["folders"] = {"total": len(folders), "named": named, "other_count": others}

        # 受信箱：1 日あたりの通数とヘッダ
        inbox = pick_folder(folders, "inbox")
        if inbox is not None:
            report["inbox_volume"] = _folder_volume(imap, inbox, since, today)
            all_uids = imap.uid_search("ALL")
            recent = sorted(all_uids)[-sample:]
            report["inbox_headers"] = survey_headers(_fetch_headers(imap, recent)).to_dict()
            # 受信箱に届く送信済みの控え（Bcc で自分に送ったもの）。SEARCH FROM は部分一致なので、ヘッダで確かめ直す
            self_uids: set[int] = set()
            for address in sorted(self_addresses):
                self_uids.update(imap.uid_search("SINCE", year_ago, "FROM", f'"{address}"'))
            report["inbox_self_copies"] = survey_self_copies(
                _fetch_headers(imap, sorted(self_uids), "FROM TO CC BCC IN-REPLY-TO X-HIBI-BRIEFING"), self_addresses
            )

        # 迷惑メールのフォルダ：サーバーやメールソフトが振り分けた量と、そのヘッダ
        junk = pick_folder(folders, "junk")
        if junk is not None:
            report["junk_volume"] = _folder_volume(imap, junk, since, today)
            junk_uids = sorted(imap.uid_search("ALL"))[-min(sample, JUNK_SAMPLE) :]
            report["junk_headers"] = survey_headers(_fetch_headers(imap, junk_uids)).to_dict()
        else:
            report["junk_volume"] = None

        # 送信済み：やり取りのある相手の数（アドレスは出さない）
        sent = pick_folder(folders, "sent")
        if sent is not None:
            imap.examine(sent.raw_name)
            sent_uids = imap.uid_search("SINCE", year_ago)
            raw = _fetch_headers(imap, sent_uids, "TO CC BCC")
            report["sent"] = {
                "name": sent.name,
                "messages_last_year": len(sent_uids),
                "distinct_recipients_last_year": count_distinct_recipients(raw, self_addresses),
            }
        else:
            report["sent"] = None
    finally:
        imap.logout()
    return report


def save_report(home: Path, report: dict[str, object]) -> Path:
    """集計を `<home>/probe/<account>-<時刻>.json` に残す（集計だけで、個人の情報は入らない）。"""
    directory = home / PROBE_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = directory / f"{report['account']}-{stamp}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _pct(part: int, total: int) -> str:
    return f"{part}/{total} ({part * 100 // total}%)" if total else f"{part}/0"


def format_report(report: dict[str, object]) -> str:
    """人が読む形にする。"""
    lines = [f"# {report['account']}（{report['host']}）"]
    features = report.get("features", {})
    lines.append("対応機能: " + ", ".join(f"{k}={'○' if v else '×'}" for k, v in features.items()))  # type: ignore[union-attr]
    folders = report.get("folders", {})
    lines.append(f"フォルダ: 全 {folders.get('total')} 個（用途の分かるもの以外 {folders.get('other_count')} 個）")  # type: ignore[union-attr]
    for f in folders.get("named", []):  # type: ignore[union-attr]
        su = ",".join(f["special_use"]) or "印なし"
        lines.append(f"  - {f['kind']:8} {f['name']}  [{su}]  {f['messages']} 通")
    for key, label in (("inbox_volume", "受信箱"), ("junk_volume", "迷惑メール")):
        vol = report.get(key)
        if vol:
            lines.append(
                f"{label}の通数（直近 {vol['days']} 日、いま残っている分）: 計 {vol['total']}、"
                f"1 日平均 {vol['mean']}・中央値 {vol['median']}・最大 {vol['max']}"
            )
        elif key == "junk_volume":
            lines.append("迷惑メールのフォルダ: 見つからない")
    for key, label in (("inbox_headers", "受信箱"), ("junk_headers", "迷惑メールのフォルダ")):
        hs = report.get(key)
        if not hs:
            continue
        total = hs["total"]
        lines.append(f"{label}のヘッダ（新しい {total} 通）:")
        for name in ("authentication-results", "received-spf", "dkim-signature", "list-unsubscribe", "list-id", "precedence", "auto-submitted"):
            lines.append(f"  {name:24} {_pct(hs['present'].get(name, 0), total)}")
        lines.append(f"  一斉送信の印あり          {_pct(hs['bulk'], total)}")
        lines.append(f"  迷惑判定系のヘッダ名     {hs['spam_header_names'] or 'なし'}")
        if hs["spam_flag"]:
            lines.append(f"  X-Spam-Flag の値          {hs['spam_flag']}")
        if hs["spam_status"]:
            lines.append(f"  X-Spam-Status の判定      {hs['spam_status']}")
        if hs["score_buckets"]:
            lines.append(f"  迷惑度の点数の分布        {hs['score_buckets']}")
        if hs.get("klms_status"):
            lines.append(f"  組織の関門（KLMS）の判定    {hs['klms_status']}")
        if hs.get("ms_scl"):
            lines.append(f"  Microsoft の SCL          {hs['ms_scl']}")
        if hs.get("ms_bcl"):
            lines.append(f"  Microsoft の BCL          {hs['ms_bcl']}")
        if hs.get("subject_spam_tag"):
            lines.append(f"  件名に迷惑の印            {_pct(hs['subject_spam_tag'], total)}")
        lines.append(f"  送信元の認証の結果        {hs['auth_results'] or 'なし'}")
        if hs.get("authserv_ids"):
            lines.append(f"  認証を判定したサーバー    {hs['authserv_ids']}")
        lines.append(f"  件名の符号化              {hs['subject_encodings']}")
    sent = report.get("sent")
    if sent:
        lines.append(
            f"送信済み（{sent['name']}）: 直近 1 年に {sent['messages_last_year']} 通、"
            f"宛先の異なるアドレス {sent['distinct_recipients_last_year']} 件"
        )
    else:
        lines.append("送信済みのフォルダ: 見つからない")
    copies = report.get("inbox_self_copies")
    if copies is not None:
        lines.append(
            f"受信箱の送信済みの控え（直近 1 年、差出人が自分）: 計 {copies['total']}"
            f"（Bcc の控え {copies['bcc_copy']}・自分だけ宛て {copies['self_only']}・他人と自分 {copies['with_others']}、"
            f"返信 {copies['replies']}）、宛先の異なるアドレス {copies['distinct_recipients']} 件"
        )
    return "\n".join(lines)
