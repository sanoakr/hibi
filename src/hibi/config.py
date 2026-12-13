"""実行時設定とアカウントの設定ファイル（`~/.hibi/accounts.toml`）。

秘密情報（パスワード）はこのファイルに書かない。`hibi secret set` で `~/.hibi/secrets/` に置く（secrets.py）。
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_HOME = Path.home() / ".hibi"
ACCOUNTS_FILE_NAME = "accounts.toml"
DEFAULT_IMAP_PORT = 993
DEFAULT_SMTP_PORT = 25
ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
BASE_PATH_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)*$")
ADDRESS_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
# accounts.example.toml の例の値。書き換え忘れのまま接続・送信しないよう、読み込みで断る
PLACEHOLDER_USERNAME_PREFIX = "your-"
PLACEHOLDER_LOCAL_PART = "you"


class ConfigError(Exception):
    """設定ファイルの内容が足りない・形が違う。"""


def hibi_home() -> Path:
    """データの置き場所。`HIBI_HOME` で上書きできる。"""
    value = os.environ.get("HIBI_HOME")
    return Path(value).expanduser() if value else DEFAULT_HOME


@dataclass(frozen=True)
class MailAccount:
    """IMAP で読むメールアカウント 1 つ。"""

    id: str
    imap_host: str
    username: str
    address: str
    imap_port: int = DEFAULT_IMAP_PORT
    cert_watch: bool = True  # 点検で証明書の残りの日数を見るか。自分で管理しないサーバー（共用のホスティング）は false

    @property
    def secret_name(self) -> str:
        """IMAP のパスワードの秘密情報の名前。"""
        return f"imap-{self.id}"


@dataclass(frozen=True)
class BriefingConfig:
    """ブリーフィングの送信設定。宛先はこの 1 件に固定する（design.md §9）。"""

    smtp_host: str
    from_addr: str
    to_addr: str
    smtp_port: int = DEFAULT_SMTP_PORT
    starttls: bool = True
    smtp_username: str | None = None  # None なら認証しない（組織の中継のように送信元の IP で許可するサーバー）

    @property
    def secret_name(self) -> str:
        return "smtp-briefing"


@dataclass(frozen=True)
class CalendarConfig:
    """Google カレンダーの設定（design.md §5.2）。"""

    read: tuple[str, ...]  # サービスアカウントに共有した、読むカレンダーの ID
    share_with: str  # 提案用のカレンダーを共有する相手（本人のアドレス）
    write: str | None = None  # 本カレンダーへの書き込みの既定の先（design.md §8.2）。無ければ書かない
    write_more: tuple[str, ...] = ()  # 既定のほかに書き込みを許す先（`write` を配列にしたときの 2 つ目以降）

    @property
    def writable(self) -> tuple[str, ...]:
        """書き込みを許す先の全部（既定が先頭）。"""
        return ((self.write,) if self.write else ()) + self.write_more


@dataclass(frozen=True)
class TeamsConfig:
    """Teams（Graph、design.md §5.3）。本人のテナントに登録したアプリ。秘密は持たない公開クライアント。"""

    tenant_id: str
    client_id: str


DEADLINE_KINDS = ("deadline", "meeting")


@dataclass(frozen=True)
class DeadlineConfig:
    """メールから抽出した締切・会議を、提案用のカレンダーへ自動で置く（design.md §8.1）。既定では動かない。"""

    enabled: bool = False
    kinds: tuple[str, ...] = ("deadline", "meeting")


@dataclass(frozen=True)
class PlannerConfig:
    """作業の枠の自動提案（design.md §8.1）。既定では動かない。"""

    enabled: bool = False
    work_start: int = 9
    work_end: int = 18
    max_per_day: int = 2
    max_total: int = 15
    max_block_minutes: int = 120
    max_blocks_per_task: int = 3
    skip_weekends: bool = True


@dataclass(frozen=True)
class BackupConfig:
    """正本のバックアップ（design.md §12）。dest が無ければ ~/.hibi/backups。"""

    dest: str | None = None
    keep: int = 30


@dataclass(frozen=True)
class RulesConfig:
    """仕分けの規則（design.md §5.1.1）。"""

    trusted_authserv_ids: frozenset[str] = frozenset()  # Authentication-Results を信頼する関門の名前
    org_domains: tuple[str, ...] = ()  # 組織のドメイン（サブドメインを含む）
    org_names: tuple[str, ...] = ()  # 表示名の偽装の判定に使う組織の名前


NOTIFY_DETAILS = ("title", "count")
SUGGEST_PER_DAY_MAX = 10
HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
DEFAULT_TLS_PORT = 443
TLS_SITES_MAX = 20


@dataclass(frozen=True)
class HealthConfig:
    """`[health]`：毎朝の点検で、証明書の期限を見張るサーバー（メールの口座のほか。design.md §13）。"""
    tls: tuple[tuple[str, int], ...] = ()  # （ホスト名, ポート）


QUIET_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True)
class NotifyConfig:
    """知らせ（design.md §9.1）。hibi は件を決めるだけで、送るのは Orca の bot。"""

    quiet: tuple[tuple[int, int], tuple[int, int]] | None = ((22, 0), (7, 0))  # 静かな時間（始め・終わり、日をまたいでよい。2026-12-13 に 6:30 から 7:00 へ）
    detail: str = "title"  # title：題を出す / count：種類と時刻だけ
    event_lead_minutes: int = 10  # 予定の何分前に知らせるか
    link: str | None = None  # 知らせに添える hibi の画面の URL
    suggest_per_day: int = 3  # 提案（空き時間・動かない待ち・会議の前）を 1 日に何件まで出すか。0 で出さない
    suggest_hours: tuple[tuple[int, int], tuple[int, int]] = ((9, 0), (18, 0))  # 提案を出す時間帯（日をまたがない）


@dataclass(frozen=True)
class AppConfig:
    mail: tuple[MailAccount, ...] = field(default_factory=tuple)
    briefing: BriefingConfig | None = None
    extra_self_addresses: tuple[str, ...] = field(default_factory=tuple)
    calendar: CalendarConfig | None = None
    rules: RulesConfig = field(default_factory=RulesConfig)
    ui_base_path: str = ""  # Web UI を外から見たときの接頭辞（例 /hibi）。tailscale serve のパスと同じにする
    teams: TeamsConfig | None = None
    planner: PlannerConfig = field(default_factory=PlannerConfig)
    deadlines: DeadlineConfig = field(default_factory=DeadlineConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    health: HealthConfig = field(default_factory=HealthConfig)

    @property
    def self_addresses(self) -> frozenset[str]:
        """自分のアドレス（各アカウントのアドレスと `[identity] addresses`）。小文字にそろえる。

        受信箱に届いた「差出人が自分」のメールを送信済みの控えとみなすのに使う（design.md §5.1）。
        """
        return frozenset(a.lower() for a in (*(m.address for m in self.mail), *self.extra_self_addresses))

    def account(self, account_id: str) -> MailAccount:
        for acct in self.mail:
            if acct.id == account_id:
                return acct
        known = ", ".join(a.id for a in self.mail) or "(なし)"
        raise ConfigError(f"アカウント {account_id!r} は設定にありません（あるもの: {known}）")


def _require_str(table: dict[str, Any], key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: `{key}` が必要です（文字列）")
    return value.strip()


def _optional_int(table: dict[str, Any], key: str, default: int, where: str) -> int:
    value = table.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or not (0 < value < 65536):
        raise ConfigError(f"{where}: `{key}` はポート番号（1〜65535）にしてください")
    return value


def _optional_bool(table: dict[str, Any], key: str, default: bool, where: str) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: `{key}` は true か false にしてください")
    return value


def _reject_placeholder(value: str, key: str, where: str) -> str:
    """例の値（`your-...`・`you@...`）が残っていれば断る。"""
    lowered = value.lower()
    if lowered.startswith(PLACEHOLDER_USERNAME_PREFIX) or lowered.split("@", 1)[0] == PLACEHOLDER_LOCAL_PART:
        raise ConfigError(f"{where}: `{key}` が例の値のままです（実際の値に書き換えてください）")
    return value


def _check_address(value: str, key: str, where: str) -> str:
    if not ADDRESS_RE.match(value):
        raise ConfigError(f"{where}: `{key}` がメールアドレスの形ではありません")
    return _reject_placeholder(value, key, where)


def parse_config(data: dict[str, Any]) -> AppConfig:
    """TOML を読んだ辞書から設定を作る。足りない項目はここで断る。"""
    accounts: list[MailAccount] = []
    seen: set[str] = set()
    for i, table in enumerate(data.get("mail", [])):
        where = f"[[mail]] の {i + 1} 件目"
        acct_id = _require_str(table, "id", where)
        if not ACCOUNT_ID_RE.match(acct_id):
            raise ConfigError(f"{where}: `id` は英小文字・数字・`-`・`_` で 32 文字まで")
        if acct_id in seen:
            raise ConfigError(f"{where}: `id` {acct_id!r} が重複しています")
        seen.add(acct_id)
        accounts.append(
            MailAccount(
                id=acct_id,
                imap_host=_require_str(table, "imap_host", where),
                username=_reject_placeholder(_require_str(table, "username", where), "username", where),
                address=_check_address(_require_str(table, "address", where), "address", where),
                imap_port=_optional_int(table, "imap_port", DEFAULT_IMAP_PORT, where),
                cert_watch=_optional_bool(table, "cert_watch", True, where),
            )
        )

    extra: list[str] = []
    identity = data.get("identity", {})
    if not isinstance(identity, dict):
        raise ConfigError("[identity] は表にしてください")
    addresses = identity.get("addresses", [])
    if not isinstance(addresses, list):
        raise ConfigError("[identity]: `addresses` はアドレスの配列にしてください")
    for value in addresses:
        if not isinstance(value, str):
            raise ConfigError("[identity]: `addresses` はアドレスの配列にしてください")
        extra.append(_check_address(value.strip(), "addresses", "[identity]"))

    briefing = None
    if "briefing" in data:
        table = data["briefing"]
        where = "[briefing]"
        starttls = table.get("starttls", True)
        if not isinstance(starttls, bool):
            raise ConfigError(f"{where}: `starttls` は true / false")
        username = table.get("smtp_username")
        if username is not None and (not isinstance(username, str) or not username.strip()):
            raise ConfigError(f"{where}: `smtp_username` は空にできません（認証しないなら項目ごと消す）")
        briefing = BriefingConfig(
            smtp_host=_require_str(table, "smtp_host", where),
            from_addr=_check_address(_require_str(table, "from", where), "from", where),
            to_addr=_check_address(_require_str(table, "to", where), "to", where),
            smtp_port=_optional_int(table, "smtp_port", DEFAULT_SMTP_PORT, where),
            starttls=starttls,
            smtp_username=username.strip() if username else None,
        )
    calendar = None
    if "calendar" in data:
        table = data["calendar"]
        where = "[calendar]"
        read = table.get("read")
        if not isinstance(read, list) or not read or not all(isinstance(v, str) and v.strip() for v in read):
            raise ConfigError(f"{where}: `read` は読むカレンダーの ID の配列にしてください（1 件以上）")
        write_value = table.get("write")
        if isinstance(write_value, list):
            if not write_value or not all(isinstance(v, str) and v.strip() for v in write_value):
                raise ConfigError(f"{where}: `write` を配列にするときは、書き込むカレンダーの ID を 1 件以上入れてください")
            writes = [_check_address(v.strip(), "write", where) for v in write_value]
        else:
            writes = [_check_address(_require_str(table, "write", where), "write", where)] if "write" in table else []
        calendar = CalendarConfig(
            read=tuple(v.strip() for v in read),
            share_with=_check_address(_require_str(table, "share_with", where), "share_with", where),
            write=writes[0] if writes else None,
            write_more=tuple(writes[1:]),
        )
    rules = RulesConfig()
    if "rules" in data:
        table = data["rules"]
        lists: dict[str, tuple[str, ...]] = {}
        for key in ("trusted_authserv_ids", "org_domains", "org_names"):
            value = table.get(key, [])
            if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                raise ConfigError(f"[rules]: `{key}` は文字列の配列にしてください")
            lists[key] = tuple(v.strip() for v in value)
        rules = RulesConfig(
            trusted_authserv_ids=frozenset(v.lower() for v in lists["trusted_authserv_ids"]),
            org_domains=tuple(v.lower() for v in lists["org_domains"]),
            org_names=lists["org_names"],
        )
    base_path = ""
    if "ui" in data:
        value = data["ui"].get("base_path", "")
        if not isinstance(value, str) or not BASE_PATH_RE.match(value.rstrip("/")):
            raise ConfigError("[ui]: `base_path` は /hibi のように、/ で始まる英数字のパスにしてください")
        base_path = value.rstrip("/")
    planner = PlannerConfig()
    if "planner" in data:
        table = data["planner"]
        enabled = table.get("enabled", False)
        skip = table.get("skip_weekends", True)
        if not isinstance(enabled, bool) or not isinstance(skip, bool):
            raise ConfigError("[planner]: `enabled` と `skip_weekends` は true / false")
        ints: dict[str, int] = {}
        for key, default in (("work_start", 9), ("work_end", 18), ("max_per_day", 2), ("max_total", 15), ("max_block_minutes", 120), ("max_blocks_per_task", 3)):
            value = table.get(key, default)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ConfigError(f"[planner]: `{key}` は 1 以上の整数")
            ints[key] = value
        if not (0 <= ints["work_start"] < ints["work_end"] <= 24) or ints["max_block_minutes"] < 30:
            raise ConfigError("[planner]: 勤務時間は 0 <= work_start < work_end <= 24、max_block_minutes は 30 以上")
        planner = PlannerConfig(enabled=enabled, skip_weekends=skip, **ints)
    deadlines = DeadlineConfig()
    if "deadlines" in data:
        table = data["deadlines"]
        enabled = table.get("enabled", False)
        kinds = table.get("kinds", ["deadline", "meeting"])
        if not isinstance(enabled, bool):
            raise ConfigError("[deadlines]: `enabled` は true / false")
        if not isinstance(kinds, list) or not kinds or not set(kinds) <= set(DEADLINE_KINDS):
            raise ConfigError(f"[deadlines]: `kinds` は {list(DEADLINE_KINDS)} の部分集合")
        deadlines = DeadlineConfig(enabled=enabled, kinds=tuple(kinds))
    backup = BackupConfig()
    if "backup" in data:
        table = data["backup"]
        dest = table.get("dest")
        keep = table.get("keep", 30)
        if dest is not None and (not isinstance(dest, str) or not dest.startswith(("/", "~"))):
            raise ConfigError("[backup]: `dest` は / か ~ で始まるパス")
        if not isinstance(keep, int) or isinstance(keep, bool) or keep < 1:
            raise ConfigError("[backup]: `keep` は 1 以上の整数")
        backup = BackupConfig(dest=dest, keep=keep)
    notify = _parse_notify(data.get("notify")) if "notify" in data else NotifyConfig()
    health = _parse_health(data.get("health")) if "health" in data else HealthConfig()
    teams = None
    if "teams" in data:
        table = data["teams"]
        ids = {k: _require_str(table, k, "[teams]") for k in ("tenant_id", "client_id")}
        for key, value in ids.items():
            if not GUID_RE.match(value):
                raise ConfigError(f"[teams]: `{key}` は GUID（xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx）にしてください")
        teams = TeamsConfig(**ids)
    return AppConfig(
        mail=tuple(accounts), briefing=briefing, extra_self_addresses=tuple(extra), calendar=calendar, rules=rules,
        ui_base_path=base_path, teams=teams, planner=planner, deadlines=deadlines, backup=backup, notify=notify,
        health=health,
    )


def _parse_health(table: Any) -> HealthConfig:
    """`[health]` を読む。tls = ["whale2.example.jp", "judge.example.jp:8443"]（ポートを略すと 443）。"""
    if not isinstance(table, dict):
        raise ConfigError("[health] は表にしてください")
    items = table.get("tls", [])
    if not isinstance(items, list) or len(items) > TLS_SITES_MAX:
        raise ConfigError(f"[health]: `tls` は {TLS_SITES_MAX} 件までの文字列の配列")
    sites: list[tuple[str, int]] = []
    for item in items:
        if not isinstance(item, str):
            raise ConfigError("[health]: `tls` の各項目は \"ホスト名\" か \"ホスト名:ポート\"")
        host, _, port_text = item.strip().partition(":")
        port = int(port_text) if port_text.isdigit() else (DEFAULT_TLS_PORT if not port_text else 0)
        if not HOSTNAME_RE.match(host) or not (0 < port < 65536):
            raise ConfigError(f"[health]: `tls` の {item!r} はホスト名（と 1〜65535 のポート）にしてください")
        if (host.lower(), port) not in sites:
            sites.append((host.lower(), port))
    return HealthConfig(tls=tuple(sites))


def _parse_notify(table: Any) -> NotifyConfig:
    """`[notify]` を読む。quiet = "22:00-07:00"（"" で静かな時間なし）、detail、event_lead_minutes、link、
    suggest_per_day（0〜10）、suggest_hours = "09:00-18:00"。"""
    if not isinstance(table, dict):
        raise ConfigError("[notify] は表にしてください")
    quiet_value = table.get("quiet", "22:00-07:00")
    if not isinstance(quiet_value, str):
        raise ConfigError("[notify]: `quiet` は \"22:00-07:00\" の形の文字列")
    quiet = None
    if quiet_value:
        m = QUIET_RE.match(quiet_value)
        if not m:
            raise ConfigError("[notify]: `quiet` は \"22:00-07:00\" の形（24 時間制、日をまたいでよい）")
        h1, m1, h2, m2 = (int(g) for g in m.groups())
        if (h1, m1) == (h2, m2):
            raise ConfigError("[notify]: `quiet` の始めと終わりが同じです")
        quiet = ((h1, m1), (h2, m2))
    detail = table.get("detail", "title")
    if detail not in NOTIFY_DETAILS:
        raise ConfigError(f"[notify]: `detail` は {' / '.join(NOTIFY_DETAILS)}")
    lead = table.get("event_lead_minutes", 10)
    if not isinstance(lead, int) or isinstance(lead, bool) or not 1 <= lead <= 120:
        raise ConfigError("[notify]: `event_lead_minutes` は 1〜120 の整数")
    link = table.get("link")
    if link is not None and (not isinstance(link, str) or not link.startswith(("https://", "http://"))):
        raise ConfigError("[notify]: `link` は http(s):// で始まる URL")
    per_day = table.get("suggest_per_day", 3)
    if not isinstance(per_day, int) or isinstance(per_day, bool) or not 0 <= per_day <= SUGGEST_PER_DAY_MAX:
        raise ConfigError(f"[notify]: `suggest_per_day` は 0〜{SUGGEST_PER_DAY_MAX} の整数")
    hours_value = table.get("suggest_hours", "09:00-18:00")
    m = QUIET_RE.match(hours_value) if isinstance(hours_value, str) else None
    if not m:
        raise ConfigError("[notify]: `suggest_hours` は \"09:00-18:00\" の形（24 時間制）")
    h1, m1, h2, m2 = (int(g) for g in m.groups())
    if (h1, m1) >= (h2, m2):
        raise ConfigError("[notify]: `suggest_hours` は日をまたがない（始めが終わりより前）")
    return NotifyConfig(quiet=quiet, detail=detail, event_lead_minutes=lead, link=link,
                        suggest_per_day=per_day, suggest_hours=((h1, m1), (h2, m2)))


def load_config(home: Path | None = None) -> AppConfig:
    """`<home>/accounts.toml` を読む。"""
    path = (home or hibi_home()) / ACCOUNTS_FILE_NAME
    if not path.exists():
        raise ConfigError(f"{path} がありません（accounts.example.toml を写して作ってください）")
    with path.open("rb") as fh:
        try:
            data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: TOML として読めません: {exc}") from exc
    return parse_config(data)
