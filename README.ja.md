[English](README.md)

# hibi

hibi はメールとカレンダーを読んで日々のタスクと予定をまとめ、作業の時間をカレンダーに提案するアシスタントです。
常時動かす Mac（サーバー）で、ローカル LLM（Ollama の `qwen3.8:27b`）とともに動かします。サーバーへのアクセスは tailnet などの閉じたネットワークの中に限る前提です。利用者は 1 人です。大学教員のメールとカレンダーを想定して作っていて、抽出のプロンプトは、学内の事務や委員会からの通知などに合わせて調整しています。

設計は [docs/design.md](docs/design.md) にあります。hibi は仮の名前です。

## 状況

段階 P3（書き込み）の途中です。

- メールとカレンダーを 15 分ごとに取り込み、メールを規則で仕分けます
- ローカル LLM がメールから本人のタスクを取り出します。タスク（短期・長期・周期）は追記だけの記録に置きます
- 毎朝、緊急度の色を付けたブリーフィングを自分宛てに送ります
- Web UI と MCP（Claude Code 用）でタスクと予定を見られます
- 期限の前の作業の枠を提案用のカレンダーに置けます（既定は無効）。本カレンダーには二段の確認を通したときだけ書けます
- ブリーフィングと今日の画面に、kioku の日ごとのまとめから、前日の AI との作業を出します
- kioku から来た項目は、今日の画面から訂正（kioku に送る）したり、タスクにしたりできます
- 今日の画面のタスクに、kioku の関連する過去の会話を添えます（P5）
- まだ無いもの：返信の下書き（P3）、Teams（P4、保留）

## 原則

- メールは読むだけです。フォルダは `EXAMINE` で開き、本文は `BODY.PEEK[...]` で取るので、既読の印は付きません。読み取り用の IMAP のクラスには、サーバーに書く命令を出すメソッドがありません
- 自分宛てにしか送りません。ブリーフィングは SMTP で設定の 1 件にだけ送り、ほかの宛先は断ります。STARTTLS を求める設定でサーバーが対応していなければ送りません
- 秘密情報は設定ファイルに書きません。パスワードは対話で入力し、`~/.hibi/secrets/<名前>`（ディレクトリ 0700、ファイル 0600）に置きます
- カレンダーに書く先を限ります。自動で書くのは提案用のカレンダーだけです。予定には `hibi_id` を付けて二重に作らず、招待者は付けず、hibi が作った予定しか変えたり消したりしません。書き込みはすべて `~/.hibi/calendar-writes.jsonl` に追記し、本カレンダーへの書き込みは取り消せます
- 接続確認の出力は集計だけです。`hibi probe` は件数とヘッダの統計だけを出し、件名・アドレス・本文は出しません

## 全体の流れ

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/architecture.ja-dark.svg">
  <img src="docs/img/architecture.ja.svg" alt="メールとカレンダーから、タスクとブリーフィングができるまで">
</picture>
</p>

取り込みのジョブ（`hibi collect`）が 15 分ごとに上から順に動きます。メールとカレンダーの写しは `hibi.db` に、タスクの操作は `task-events.jsonl` に入ります。
ブリーフィング、Web UI、MCP はこの 2 つを読んで出します。

## データの構造

### 置き場所

データは `~/.hibi` に置きます。hibi のデータは 3 つに分かれます。

| 区分 | 何が入るか | 扱い |
|---|---|---|
| 正本 | タスクの操作の記録（`task-events.jsonl`）、周期タスクのひな形（`recurring.toml`）、カレンダーへの書き込みの記録（`calendar-writes.jsonl`）、設定（`accounts.toml`） | 追記だけ |
| キャッシュ | メールの写し（ヘッダと本文のテキスト）、カレンダーの写し（`hibi.db`） | サーバーから取り直せる。本文は 60 日で消す |
| 派生 | タスクの表、抽出の結果、緊急度、ブリーフィング | 作り直せる |

メールは他人のデータで、サーバーから取り直せるので、正本にはしません。

| ファイル | 中身 |
|---|---|
| `accounts.toml` | アカウント、仕分けの規則、ブリーフィングの送り先、カレンダー、作業の枠の設定。ひな形は `accounts.example.toml` |
| `recurring.toml` | 周期タスクのひな形（RRULE）。ひな形は `recurring.example.toml` |
| `task-events.jsonl` | タスクの作成・変更・完了などの操作。書き手は `user`、`rule`、`llm:<バージョン>` |
| `calendar-writes.jsonl` | カレンダーへの書き込み（取り消しに使う、変える前の値も持つ） |
| `plan-declined.jsonl` | 本人が消した作業の枠（同じタスクには期限が変わるまで置かない） |
| `health.jsonl` | 毎日の点検の結果 |
| `hibi.db` | キャッシュ（下の表） |
| `secrets/` | パスワード、サービスアカウントの鍵、MCP のトークンなど |

### タスク

タスクの表はファイルに保存せず、`task-events.jsonl` を頭から読み直して作ります。自動の変更（済みにした、など）も記録に残るので、人が取り消せます。

```mermaid
erDiagram
    TASK_EVENT }o--|| TASK : "再生して作る"
    TASK ||--o{ TASK : "子タスク（区切り）"
    RECURRING_TEMPLATE ||--o{ TASK : "回ごとに作る"
    MESSAGE ||--o{ TASK : "出どころ"
    TASK ||--o{ CALENDAR_WRITE : "作業の枠"

    TASK_EVENT {
        text op
        text task_id
        text actor
        text at
    }
    TASK {
        text id
        text title
        text kind
        text status
        text due
        int estimate_minutes
        text importance
        text parent_id
        text template_id
    }
    RECURRING_TEMPLATE {
        text rrule
        int lead_days
    }
    MESSAGE {
        text message_id
        text category
        text subject
    }
    CALENDAR_WRITE {
        text id
        text hibi_id
        text action
    }
```

| 項目 | 値 |
|---|---|
| 種類 | 短期（●）、長期（◆、子タスクで区切りを持つ）、周期（↻、ひな形から回ごとに作る） |
| 状態 | 未着手、進行中、待ち、済み、取りやめ、不要。先送り（`snooze`）は日付まで隠す |
| 重要度 | 高、中、低。書き手の強さは人 > 規則 > LLM で、人が変えた値は自動の処理で上書きしない |
| 緊急度 | 保存せず、毎回計算する（次の図） |

緊急度は期限から見積もりを引いた「余裕」で決めます。

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/urgency.ja-dark.svg">
  <img src="docs/img/urgency.ja.svg" alt="緊急度は期限と見積もりから、保存せずに毎回計算する">
</picture>
</p>

### キャッシュ（hibi.db）

| 表 | 中身 |
|---|---|
| `mail_folders` | アカウントとフォルダごとの、取り込んだ最後の UID |
| `messages` | メールのヘッダ、仕分けの区分、本文のテキスト（60 日で消す）、スレッドの鍵 |
| `invites`、`bounces` | 会議の招待（text/calendar）と、配送エラーの通知を読んだもの |
| `calendar_events` | カレンダーの予定の写し |
| `extractions` | 抽出の結果。メッセージのハッシュと抽出器のバージョンを鍵に持つ |
| `runs`、`briefings` | ジョブの実行の記録と、ブリーフィングを送った日 |

## 処理の内容

### メールの仕分け

仕分けは規則だけで行い、LLM は使いません。主な区分は次のとおりです。

| 区分 | 内容 | 抽出の対象 |
|---|---|---|
| `correspondent` | やり取りのある相手から | はい |
| `direct`、`cc` | 自分が To か CC にある | はい |
| `notice` | 組織の通知、組織のメーリングリスト | はい |
| `bulk` | 一斉送信、自動の通知 | いいえ |
| `self` | 自分が送ったメールの控え（返信済みの判定に使う） | いいえ |
| `spam`、`suspect` | 迷惑メール、なりすましの疑い | いいえ |
| `hibi` | hibi 自身のブリーフィング | いいえ |

### タスクの取り出し

ローカル LLM（`qwen3.8:27b`、プロンプト v1）が、対象のメールからタスクを取り出します。
プロンプト（`src/hibi/eval/prompts.py`）は、大学教員のメールで評価して決めたものです。ほかの立場で使うときは、自分の状況に合わせて直してください。

- 出力は種類（返信が要る・やること・締切・会議・参考）、件名、期限、担当（自分・他人・不明）、本文からの逐語の引用です
- 担当が自分でない項目はタスクにしません。引用が本文に無い項目は捨てます
- 返信済みのメールからは「返信が要る」のタスクを作りません。同じスレッドに同じ種類の開いたタスクがあれば作りません
- Ollama に届かないときは何もせず、次の回に取ります

取り出したタスクは次の場合に自動で済みにします（記録に残り、人が取り消せます）。

- 「返信が要る」のメールに、自分の返信（送信済みの控え）が現れた
- 会議の日付が過ぎた
- システムのアラートのあとに、直った知らせが届いた（件名の組は `~/.hibi/alerts.toml` に書く。例は `alerts.example.toml`）

### 作業の枠と本カレンダーへの書き込み

```mermaid
sequenceDiagram
    participant U as 本人（Claude Code / Web UI）
    participant H as hibi
    participant P as 提案用のカレンダー
    participant M as 本カレンダー
    participant L as calendar-writes.jsonl

    Note over H,P: 作業の枠（[planner] enabled = true のとき、collect のあと）
    H->>P: 期限の前の空きに枠を置く（hibi_id 付き）
    H->>L: 書き込みを記録

    Note over U,M: 本カレンダー（明示の指示のときだけ）
    U->>H: hibi_calendar_create（下見）
    H-->>U: 何をどう書くか・重なる予定・確認の札（10 分）
    U->>H: 同じ引数に札を付けて呼び直す
    H->>M: 書く（招待者なし）
    H->>L: 変える前の値とともに記録
    H-->>U: undo_id
```

- 作業の枠は、期限と見積もり（30 分以上）があり、重要度が高か中で、緊急度が「近い」か「今週」のタスクに置きます。1 日 2 枠、全体で 15 枠までです
- 本人が提案を消したら「採らない」と記録し、同じタスクには期限が変わるまで置きません
- メールから抽出した締切と会議は、提案用のカレンダーへ自動で置けます（collect のあと、`[deadlines] enabled = true` のとき。既定は無効）。締切は期限の時刻で終わる 1 時間、会議は期限の時刻から始まる 1 時間です（日付だけなら 17:00 に終わる／9:00 から）。`kinds`（既定は `["deadline", "meeting"]`）で絞れます。（タスク, 期限）ごとに 1 回だけ置くので、本人が消した提案は置き直しません。本カレンダーへは上の明示の手順だけで移します
- 本カレンダーへの書き込みは `hibi calendar undo <id>` で取り消せます

### 定期ジョブ

`scripts/install.fish` が launchd に登録します。

| ジョブ | 時刻 | 内容 |
|---|---|---|
| `org.hibi.server` | 常駐 | Web UI と MCP（127.0.0.1:8840） |
| `org.hibi.collect` | 15 分ごと | 取り込み、仕分け、抽出、自動の完了、本文の消去、予定の取り込み、作業の枠 |
| `org.hibi.backup` | 毎日 6:05 | 正本（タスクとカレンダー書き込みの記録、設定。秘密情報とキャッシュは除く）を `[backup] dest`（既定 `~/.hibi/backups`）に `keep` 世代まで保存する。`hibi backup --list` / `--restore FILE --to 空のDIR` |
| `org.hibi.health` | 毎日 6:15 | 点検（IMAP、SMTP（送らない）、カレンダー、証明書の期限。`[health] tls` に書いたサーバーの証明書も見る）。失敗か警告があれば自分宛てに知らせる |
| `org.hibi.brief` | 毎日 7:00（届かなければ 7:15） | 朝のブリーフィングを自分宛てに送る。今日すでに送っていれば何もしない |

## 使い方

### ブリーフィング

毎朝 7:00 に、HTML と文字のメールを自分宛てに送ります。今日の予定、期限切れと今すぐのタスク、今週のタスク、周期タスク、長期タスクの次の一手、待ち、新しいタスク、新着のメールを並べます。
メールから作ったタスクには差出人と件名を添えます。

秘密情報 `kioku-token` があれば、kioku の `GET /v1/daily` から前日の AI との作業も読んで並べます。中身は、やったこと（テーマごとに 1 行）、返事待ち、確認したい決定（kioku が食い違いの可能性を注記したものには印を付ける）、溜まっている未解決の件数です。今日の画面には直近 3 日分を出します。トークンは kioku のサーバーで `kioku token create hibi --scope read,correct --out ~/.hibi/secrets/kioku-token` で発行します。まとめを読むこと（と、次の段階の訂正）しかできず、kioku の MCP やノートの追記には使えません。接続先は既定で `http://127.0.0.1:8830` です（`HIBI_KIOKU_URL` で変えられます）。kioku に届かないときも、ブリーフィングは一言添えて送ります。

今日の画面では、返事待ちに「片付いた」「違う」「タスクにする」、確認したい決定に「合っている」（正しく、まだ続いている）「済んだ」（正しく、もう実行し終えた）「違う」「決めていない」（AI の提案で、自分は決めていない）「もう変わった（正しい文つき）」のボタンがあります。何も押さなくても、数日で欄から消えます。ボタンに重ねると意味が出ます。訂正は kioku の `POST /v1/corrections` に送られ、kioku が記録して記述を閉じるので、その項目は出なくなります。「タスクにする」は hibi のタスクを作るだけで、kioku には何も送りません。kioku に送る自由な文は「もう変わった」の正しい文の欄だけです。メールの文は貼らないでください。

開いているタスクには、kioku の関連する過去の会話を最大 3 件添え、kioku の会話の画面にリンクします。取り込みのジョブが kioku の `GET /v1/search` で引きます。検索語はタスクの題だけから作ります（漢字・カタカナ・英数字の連続から「確認」「提出」のようなありふれた語を除き、長い 3 語を AND。当たらなければ長い 2 語）。メールの相手・件名・本文は送りません。1 回に引くのは新しいタスクから最大 20 件で、題が変わったときと、7 日たったときに引き直します。結果はタスクの記録ではなく `hibi.db`（`related_sessions`）に置き、タスクが閉じたら消します。

### Web UI と MCP

サーバー（`hibi serve`、127.0.0.1:8840）は、`/ui` の下の Web UI（今日、タスク、点検）と、Claude Code 用の MCP（`/mcp`、Bearer トークン）を出します。

| MCP のツール | 内容 |
|---|---|
| `hibi_today` | 今日の予定とタスク |
| `hibi_tasks` | タスクの一覧（状態・種類・緊急度で絞る） |
| `hibi_task_add`、`hibi_task_update` | タスクを足す、変える、済みにする |
| `hibi_message_get` | メールを読む（既定は要約と抜粋だけ） |
| `hibi_calendar_list`、`hibi_calendar_free` | 予定と空き時間 |
| `hibi_calendar_propose` | 提案用のカレンダーに予定を置く |
| `hibi_calendar_create` | 本カレンダーに書く（二段の確認） |
| `hibi_attention`・`hibi_attention_ack`・`hibi_attention_lookup` | いま知らせる件、送った記録、投稿からタスクを引く（印 `[id:…]` か ref で） |

### 知らせ

hibi は、いま本人に知らせる件（10 分以内に始まる予定、期限切れと今すぐのタスクを 1 日 1 回、毎日の点検の失敗）と、いくつかの提案（30 分以上の空き時間の始まりに勧めるタスク、3 日動かない待ちのタスク、予定の 1 時間前に関係しそうな開いたタスク。`suggest_hours` の中で 1 日 `suggest_per_day` 件まで）を決めるだけで、自分では何も送りません。同じサーバーの bot（本人だけの Slack ワークスペースに投稿する Orca の bot）が、数分ごとに `hibi attention --precheck`（新しい件があるときだけ 0 で終わる）を動かし、`hibi_attention` で件を読んで投稿し、`hibi_attention_ack` で送った記録を残します。件に入るのは題と時刻だけで、メールの本文・アドレス・座標は入りません。静かな時間は何も返しません。設定は `accounts.toml` の `[notify]` に書きます:

```toml
[notify]
quiet = "22:00-07:00"        # "" で静かな時間なし
detail = "title"             # "count" で題を出さない
event_lead_minutes = 10
link = "https://<host>/hibi/ui/today"
suggest_per_day = 3          # 0 で提案を出さない
suggest_hours = "09:00-18:00"
```

#### 場所

iOS のショートカットのオートメーション（場所ごとの「到着」「出発」）が、`POST /api/location` に `{"event": "arrive" | "leave", "place": "<名前>"}` を、別の Bearer トークン（`uv run hibi location token`）を付けて送ります。iPhone では Tailscale をオンデマンドでつないでおきます。hibi が持つのは場所の名前と時刻だけで（30 日）、座標は持ちません。`~/.hibi/places.toml`（`places.example.toml` を参照）に場所を書くと、次の 2 つが加わります:

- `leave_soon`：予定の場所の欄（無ければ題）が、いまの場所と違う場所に当たる予定。出る時刻は 開始 − 移動時間 − 10 分 で、その 15 分前に出ます。その予定の 10 分前の知らせは出しません
- `arrived`：着いてから 30 分のあいだ、その場所での今日の残りの予定を添えて出ます

`hibi_today` は、いまの場所（`at`・`moving`、12 時間知らせが無ければ `unknown`）も返します。

`hibi_message_get` が既定で全文を返さないのは、ツールの結果が Claude Code の会話ログを通って kioku に残るためです。

## 準備

必要なものは Python 3.12 以上、[uv](https://docs.astral.sh/uv/)、Ollama（`qwen3.8:27b`）、メールの IMAP アカウントです。ジョブは launchd に登録します。

```fish
uv sync
mkdir -p ~/.hibi; and chmod 700 ~/.hibi
cp accounts.example.toml ~/.hibi/accounts.toml   # username と address を書き換える（ほかの自分のアドレスは [identity] に）
uv run hibi secret set imap-<id>                 # IMAP のパスワードを対話で入力
uv run hibi probe                                # 読み取り専用の接続確認（集計だけ）
uv run hibi smtp-test                            # 設定の宛先に試験のメールを 1 通送る
echo '本文' | uv run hibi note --subject '件名'     # 標準入力の本文を設定の宛先に送る（ほかの仕組みからの知らせ）
uv run hibi calendar check                       # 共有されたカレンダーを読む（件数だけ）
uv run hibi calendar setup-proposal              # 提案用のカレンダー「hibi 提案」を作って共有する
uv run hibi calendar test-write                  # 試験の予定を作り、二重に作らないことを確かめて消す
uv run hibi health --no-notify                   # 毎日の点検：IMAP・SMTP（送らない）・カレンダー・証明書の期限
fish scripts/install.fish                        # launchd のジョブ（health・collect・brief・server。Web UI は 127.0.0.1:8840）を入れる
# Claude Code 用の MCP: https://<host>/hibi/mcp（Authorization: Bearer <~/.hibi/secrets/mcp-token>）
# tailscale serve の後ろに置くとき: [ui] base_path = "/hibi" を書いて、
#   tailscale serve --bg --https=443 --set-path=/hibi http://127.0.0.1:8840
uv run hibi health --status                      # 直近 14 日と連続の成功日数
uv run hibi collect                              # メールとカレンダーを ~/.hibi/hibi.db（キャッシュ）に取り込む
uv run hibi brief --dry-run                      # ブリーフィングを作るだけで送らない
uv run hibi task add "書類を出す" --due +3        # タスクを足す（ほかに list、done、cancel、dismiss、reopen、snooze、update、recur、stats）
cp recurring.example.toml ~/.hibi/recurring.toml # 周期タスクのひな形（RRULE）
uv run hibi calendar plan                        # 作業の枠の下見（--apply で書く）
uv run hibi calendar writes                      # カレンダーへの書き込みの記録
uv run hibi calendar undo <id>                   # 本カレンダーへの書き込みを取り消す
uv run hibi attention                            # いま知らせる件（--json。--precheck は件数を出し、無ければ 1 で終わる）
cp places.example.toml ~/.hibi/places.toml       # 出る時刻の知らせに使う場所と移動時間
uv run hibi location status                      # いまの場所（ほかに send arrive|leave <場所>、token）
```

Google カレンダーはサービスアカウントで使い、それに共有したカレンダーだけを読みます。準備の手順は [docs/google-calendar-setup.md](docs/google-calendar-setup.md) にあります。

## デモのデータで Web UI を試す

**公開デモ（読むだけ）:** <https://sanoakr.github.io/hibi/> — 下の架空のデータから作った、同じ画面です。ボタンとフォームは動きません。使うには `hibi demo serve` を自分で動かします。

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/demo-today-dark.png">
  <img src="docs/img/demo-today-light.png" alt="今日の画面：警告・予定・タスク" width="720">
</picture>
</p>
<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/demo-tasks-dark.png">
  <img src="docs/img/demo-tasks-light.png" alt="緊急度の色つきのタスク一覧" width="720">
</picture>
</p>


メールのアカウントも、カレンダーも、Ollama も、kioku も無くても、Web UI の全画面を見られます。`hibi demo` は使い捨ての置き場に**架空の**データ（名前・件名・予定は作り物で、アドレスは `example.com`・`example.org`・`example.net` だけ）を作り、別のポートで UI を出します。`~/.hibi` は読みも書きもしません。

```fish
uv sync
uv run hibi demo serve                # http://127.0.0.1:8841/ui/today （ログインのトークンは demo）
uv run hibi demo serve --port 8850    # 別のポート
uv run hibi demo serve --home /tmp/hibi-demo   # データを残す（新しいか空のディレクトリ）
uv run hibi demo build /tmp/hibi-demo # データを作るだけ
```

`--home` を付けないと、データは一時ディレクトリに置かれ、サーバーを止めると消えます。日付は起動した時刻からの相対なので、画面はいつも「いま」の見た目になります。画面は htmx を CDN から読むので、ボタンの操作にはインターネットが要ります。

| 画面 | デモで見られるもの |
|---|---|
| 今日（`/ui/today`） | 件数つきでその欄へ飛べる「要確認」の帯、警告（取り込みの失敗、なりすましの疑い）、時間軸で描いた今日の予定（予定のある時だけを出し、長い空きは細い行に畳む。重複は赤、提案用カレンダーの枠は破線、今の時刻の線）と畳んだ明日・明後日の予定、カレンダーにまだ無い招待、緊急度ごとの 1 行のタスク（✓ で済み、ほかの操作は ⋯ に畳む。期限切れ・今日・明日、畳んだ 10日以内・周期・節目つきの長期・待ち・新しいタスク）、関連する kioku の会話、訂正のボタンつきの「AI との作業」、新着、送れなかったメール、組織の通知 |
| タスク（`/ui/tasks`） | 状態・種類・緊急度・出どころでの絞り込み、閉じたタスク、先送り中のタスク（「隠しているもの」で絞る。一覧には件数だけ出す）、滞っている長期タスク |
| 状態（`/ui/health`） | 先頭の信号（正常か、要確認の中身）、直近 24 時間のジョブの実行の帯と失敗の一覧、点で並べた 14 日分の毎日の点検（SMTP の失敗 1 回、証明書の警告 2 回）、メールの区分、抽出の件数、使われ方の集計 |

読むだけのサイトは、同じデータから `scripts/export-demo-site.py` で作り、バージョンタグを push したときに GitHub Actions の `demo-site` が公開します（最初に一度、Settings → Pages → Source を GitHub Actions にします）。ボタン・フォーム・ログアウトは外し、`kioku →` のリンクは kioku のデモのサイトに向けます。

「AI との作業」は、ふだんは kioku から読みます。デモでは、kioku の API（`/v1/daily`・`/v1/corrections`）に答える小さな代わりを、ループバックのポートで動かします。訂正のボタンは受け付けて、何も残しません。関連する会話のリンクは kioku のセッションの画面を指すので、同じホストで kioku の UI（たとえば kioku のデモ）を出しているときだけ開けます。

## 開発

```fish
uv run pytest
```

試験は合成データだけを使い、ネットワークには出ません。
`hibi eval extract --model claude` で Claude と比べるときは、環境変数 `HIBI_LITELLM_URL`（LiteLLM などのゲートウェイ）と、`~/.hibi/secrets/litellm` の鍵が要ります。本番以外のローカルモデルを試すときは、`extract`・`judge`・`report` に `--local-model <Ollama のモデル>` を付けます（出力は別のファイルに分かれます）。考える深さは 3 つとも `--think <段階>`（`low` 〜 `max`。温度 1.0、出力は最大 32768 トークン）で、いつも考えるモデルには `extract` に `--max-output <トークン数>` を付けます。Splash など鍵のいらない OpenAI 形式のローカルサーバーと比べるときは、`extract` に `--engine openai --url <サーバーの URL>` と `--local-model <モデル名>` を付けます（思考は `reasoning_effort: none` で切ります）。同じモデルを測り直すときは `--tag=-r2` のように印を付けると、出力が別のファイルに分かれます。

## ライセンス

[MIT](LICENSE)
