# Google カレンダーの接続の準備

hibi が個人の Google アカウント（`you@gmail.com`）のカレンダーを読み書きするための準備（design.md §5.2・§11、段階 P0）。
**サービスアカウント**を使う（2026-11-21 に OAuth から変更）。GCP 側の作業はすべて gcloud で済み、ブラウザでの作業は Google カレンダーの共有の設定だけ。

## 方式と理由

| 比べること | サービスアカウント（採用） | OAuth（本人として許可） |
|---|---|---|
| GCP の作業 | gcloud だけ | 同意画面とデスクトップアプリのクライアントはブラウザのコンソールでしか作れない |
| 期限 | 鍵に期限は無い | 取り消しやパスワードの変更で切れうる（mempalace の Gmail 連携はこれで止まった） |
| 届く範囲 | **共有したカレンダーだけ** | 本人が見られる全カレンダー |
| 漏れたときの被害 | 共有したカレンダーだけ | 全カレンダー |

他人から共有されて購読しているカレンダーは、持ち主がサービスアカウントにも共有しない限り見えない。祝日など公開のカレンダーは ID で読める。
招待者は付けられないが、hibi は付けない方針（§8）なので困らない。

## 1. GCP（gcloud、済み：2026-11-21）

```fish
gcloud auth login you@gmail.com --no-launch-browser
gcloud config set project <project-id>
gcloud services enable calendar-json.googleapis.com iam.googleapis.com
gcloud iam service-accounts create hibi-calendar --display-name "hibi calendar (server)"
umask 077; gcloud iam service-accounts keys create ~/.hibi/secrets/google-service-account \
    --iam-account hibi-calendar@<project-id>.iam.gserviceaccount.com
```

- プロジェクト：`<project-id>`（課金なし）
- サービスアカウント：`hibi-calendar@<project-id>.iam.gserviceaccount.com`。**プロジェクトの役割は何も付けない**（カレンダーへの権限は共有の設定だけで決まる）
- 鍵：`~/.hibi/secrets/google-service-account`（0600）。git・kioku・チャットに出さない

鍵を取り替えるとき：

```fish
gcloud iam service-accounts keys list --iam-account hibi-calendar@<project-id>.iam.gserviceaccount.com --managed-by user
gcloud iam service-accounts keys delete <古い鍵の ID> --iam-account hibi-calendar@<project-id>.iam.gserviceaccount.com
```

## 2. 本カレンダーを共有する（ブラウザ、一度だけ）

1. Google カレンダー（ブラウザ）→ 左の「マイカレンダー」で本カレンダー（`you@gmail.com`）の「︙」→「設定と共有」
2. 「特定のユーザーまたはグループと共有する」→「ユーザーやグループを追加」
3. `hibi-calendar@<project-id>.iam.gserviceaccount.com` を入れ、権限は **「予定の表示（すべての予定の詳細）」**
   - 段階 P1・P2 は読むだけなので、これで足りる
   - 本カレンダーへの明示の書き込み（§8、段階 P3）を始めるときに「予定の変更」に上げる
4. hibi に合わせて読ませたいほかのマイカレンダーがあれば、同じように共有する

共有はいつでも同じ画面から外せる。外せば hibi からは見えなくなる。

## 3. 提案用のカレンダー（hibi が作る）

提案用のカレンダー「hibi 提案」は、サービスアカウントが自分のカレンダーとして作り、`you@gmail.com` に「予定の変更」で共有する。
共有の通知メールが届くので、開いて自分のカレンダーの一覧に足す。

```fish
# ~/.hibi/accounts.toml に [calendar] read = ["you@gmail.com"]、share_with = "you@gmail.com" を書いてから
uv run hibi calendar check            # 共有されたカレンダーが読めるか、今後 14 日の予定の件数
uv run hibi calendar setup-proposal   # 「hibi 提案」を作って共有する（あればそのまま）
uv run hibi calendar test-write       # 試験の予定を作り、二重に作られないことを確かめて消す
```

作成は 2026-11-21 に済み（`hibi calendar check` で ID が出る）。書き込みは `~/.hibi/calendar-writes.jsonl` に追記される。

- 持ち主はサービスアカウントなので、プロジェクトやサービスアカウントを消すと、このカレンダーも消える。提案だけを置く場所なので困らない
- 本カレンダーに書くのは明示の指示があったときだけ（§8）

## 確かめること（P0 の終わりの条件）

- 共有したカレンダーの一覧と、直近の予定の件数が取れる（件名は出さない）。2026-11-21 に確認
- 「hibi 提案」に試験の予定を 1 件作り、消せる（hibi が作った印 `extendedProperties.private.hibi_id` が付く）。2026-11-21 に確認
- 自動実行で 7 日続けて取れる
