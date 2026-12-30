[日本語](README.ja.md)

# hibi

hibi is an assistant that reads mail and calendars, gathers daily tasks and events, and proposes work time on a calendar.
It runs on an always-on Mac (the server) together with a local LLM (Ollama `qwen3.8:27b`), and assumes that access to the server stays inside a closed network such as a tailnet. It has a single user. It was built for a university teacher's mail and calendar: the extraction prompts are tuned for, among others, notices from the university's offices and committees.

The design is in [docs/design.md](docs/design.md) (Japanese). "hibi" is a working name.

## Status

Phase P3 (writing) is in progress.

- Mail and calendars are collected every 15 minutes, and mail is classified by rules
- The local LLM extracts the owner's tasks from mail. Tasks (short-term, long-term, recurring) are kept in an append-only log
- Every morning a briefing, colour-coded by urgency, is sent to the owner
- Tasks and events can be viewed in the Web UI and over MCP (for Claude Code)
- Work blocks before deadlines can be placed on the proposal calendar (disabled by default). The main calendar is written only after a two-step confirmation
- The briefing and the today page show the previous day's work with AI agents, from kioku's daily digests
- Items from kioku can be corrected from the today page (sent back to kioku) or turned into tasks
- Tasks on the today page show related past conversations from kioku (P5)
- Not yet built: reply drafts (P3), Teams (P4, on hold)

## Principles

- Mail is read-only. Folders are opened with `EXAMINE` and bodies fetched with `BODY.PEEK[...]`, so nothing is marked as read. The read-only IMAP class has no method that issues a write command to the server
- Mail is sent only to the owner. The briefing goes over SMTP to the single configured address; any other recipient is refused. If STARTTLS is required but the server does not offer it, nothing is sent
- No secrets in config files. Passwords are entered interactively and stored in `~/.hibi/secrets/<name>` (directory 0700, files 0600)
- Calendar writes are limited. Only the proposal calendar is written automatically. Events carry a `hibi_id` so they are never created twice, no attendees are added, and hibi only changes or deletes events it created. Every write is appended to `~/.hibi/calendar-writes.jsonl`, and writes to the main calendar can be undone
- Connection checks print aggregates only. `hibi probe` prints counts and header statistics, never subjects, addresses or bodies

## Overall flow

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/architecture-dark.svg">
  <img src="docs/img/architecture.svg" alt="From mail and calendar to tasks and the morning briefing">
</picture>
</p>

The collect job (`hibi collect`) runs these steps in order every 15 minutes. Copies of mail and events go into `hibi.db`; task operations go into `task-events.jsonl`.
The briefing, Web UI and MCP read these two.

## Data structures

### Where data lives

Data lives in `~/.hibi`, in three kinds.

| Kind | What | Handling |
|---|---|---|
| Source of truth | Task operation log (`task-events.jsonl`), recurring task templates (`recurring.toml`), calendar write log (`calendar-writes.jsonl`), settings (`accounts.toml`) | Append-only |
| Cache | Copies of mail (headers and body text) and calendars (`hibi.db`) | Can be re-fetched from the servers. Bodies are deleted after 60 days |
| Derived | Task table, extraction results, urgency, briefings | Can be rebuilt |

Mail is other people's data and can be re-fetched from the server, so it is not a source of truth.

| File | Contents |
|---|---|
| `accounts.toml` | Accounts, classification rules, briefing recipient, calendars, work-block settings. Template: `accounts.example.toml` |
| `recurring.toml` | Recurring task templates (RRULE). Template: `recurring.example.toml` |
| `task-events.jsonl` | Task operations such as create, update, complete. Actors are `user`, `rule`, `llm:<version>` |
| `calendar-writes.jsonl` | Calendar writes (including previous values, used for undo) |
| `plan-declined.jsonl` | Work blocks the owner deleted (not placed again for that task until its deadline changes) |
| `health.jsonl` | Results of the daily health check |
| `hibi.db` | Cache (table below) |
| `secrets/` | Passwords, the service-account key, the MCP token and so on |

### Tasks

The task table is never saved to a file; it is rebuilt by replaying `task-events.jsonl` from the start. Automatic changes (such as auto-completion) are also logged, so a person can undo them.

```mermaid
erDiagram
    TASK_EVENT }o--|| TASK : "replayed into"
    TASK ||--o{ TASK : "subtasks (milestones)"
    RECURRING_TEMPLATE ||--o{ TASK : "one per occurrence"
    MESSAGE ||--o{ TASK : "source"
    TASK ||--o{ CALENDAR_WRITE : "work blocks"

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

| Field | Values |
|---|---|
| Kind | short-term (●), long-term (◆, with subtasks as milestones), recurring (↻, one task per occurrence of a template) |
| Status | todo, doing, waiting, done, cancelled, dismissed. Snoozed (`snooze`) tasks are hidden until a date |
| Importance | high, medium, low. Authority is user > rule > LLM; values set by a person are never overwritten automatically |
| Urgency | Not stored; computed each time (next diagram) |

Urgency is based on slack: the deadline minus the estimate.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/urgency-dark.svg">
  <img src="docs/img/urgency.svg" alt="Urgency is computed each time from the due date and the estimate">
</picture>
</p>

### Cache (hibi.db)

| Table | Contents |
|---|---|
| `mail_folders` | Last collected UID per account and folder |
| `messages` | Mail headers, classification, body text (deleted after 60 days), thread key |
| `invites`, `bounces` | Parsed meeting invitations (text/calendar) and delivery-failure notices |
| `calendar_events` | Copies of calendar events |
| `extractions` | Extraction results, keyed by message hash and extractor version |
| `runs`, `briefings` | Job run records and the days a briefing was sent |

## Processing

### Mail classification

Classification uses rules only, no LLM. The main categories:

| Category | Meaning | Extracted |
|---|---|---|
| `correspondent` | From someone the owner corresponds with | yes |
| `direct`, `cc` | The owner is in To or CC | yes |
| `notice` | Organization notices, organization mailing lists | yes |
| `bulk` | Bulk mail, automated notifications | no |
| `self` | Copies of mail the owner sent (used to detect replies) | no |
| `spam`, `suspect` | Spam, suspected spoofing | no |
| `hibi` | hibi's own briefings | no |

### Task extraction

The local LLM (`qwen3.8:27b`, prompt v1) extracts tasks from the target mail.
The prompt (`src/hibi/eval/prompts.py`) was tuned and evaluated on a university faculty member's mail. If your role differs, adapt it to your situation.

- The output is a kind (reply needed, todo, deadline, meeting, FYI), title, deadline, assignee (me, other, unclear) and a verbatim quote from the body
- Items not assigned to the owner do not become tasks. Items whose quote is not in the body are dropped
- No "reply needed" task is created for mail already replied to, nor when an open task of the same kind exists in the same thread
- If Ollama is unreachable, nothing is done and the mail is picked up next time

Extracted tasks are completed automatically in these cases (logged, and a person can undo them):

- the owner's reply (a sent copy) to a "reply needed" mail appears
- the meeting date has passed
- a system alert is followed by its recovery notice (the subject pairs are listed in `~/.hibi/alerts.toml`; see `alerts.example.toml`)

### Work blocks and writing to the main calendar

```mermaid
sequenceDiagram
    participant U as Owner (Claude Code / Web UI)
    participant H as hibi
    participant P as Proposal calendar
    participant M as Main calendar
    participant L as calendar-writes.jsonl

    Note over H,P: Work blocks (after collect, when [planner] enabled = true)
    H->>P: place blocks in free time before deadlines (with hibi_id)
    H->>L: log the write

    Note over U,M: Main calendar (only on explicit request)
    U->>H: hibi_calendar_create (preview)
    H-->>U: what will be written, overlapping events, confirmation token (10 min)
    U->>H: call again with the same arguments and the token
    H->>M: write (no attendees)
    H->>L: log with previous values
    H-->>U: undo_id
```

- Work blocks are placed for tasks that have a deadline and an estimate (30 minutes or more), importance high or medium, and urgency "near" or "this week". At most 2 blocks a day and 15 in total
- If the owner deletes a proposed block, that is recorded as "declined" and the task gets no new block until its deadline changes
- Deadlines and meetings extracted from mail can be placed on the proposal calendar automatically (after collect, when `[deadlines] enabled = true`; off by default). A deadline becomes the hour ending at its due time, a meeting the hour starting at it (date-only: ends at 17:00 / starts at 09:00). `kinds` (default `["deadline", "meeting"]`) narrows it. Each (task, due) is proposed once, so a proposal the owner deletes is not placed again; it goes to the main calendar only through the explicit flow above
- Writes to the main calendar can be undone with `hibi calendar undo <id>`

### Scheduled jobs

`scripts/install.fish` registers them with launchd.

| Job | When | What it does |
|---|---|---|
| `org.hibi.server` | always on | Web UI and MCP (127.0.0.1:8840) |
| `org.hibi.collect` | every 15 minutes | Collect, classify, extract, auto-complete, purge bodies, collect events, work blocks |
| `org.hibi.backup` | daily 6:05 | Backs up the canonical files (task/calendar-write logs, config; not secrets or the cache) to `[backup] dest` (default `~/.hibi/backups`), keeping `keep` generations. `hibi backup --list` / `--restore FILE --to EMPTY_DIR` |
| `org.hibi.health` | daily 6:15 | Health check (IMAP, SMTP without sending, calendars, certificate expiry, plus the servers listed under `[health] tls`). Notifies the owner on failure or warning |
| `org.hibi.brief` | daily 7:00 (7:15 if not delivered) | Sends the morning briefing to the owner. Does nothing if already sent today |

## Usage

### Briefing

Every morning at 7:00 an HTML and plain-text mail goes to the owner: today's events, overdue and due-now tasks, this week's tasks, recurring tasks, next steps of long-term tasks, waiting tasks, new tasks and new mail.
Tasks made from mail show the sender and subject.

When the secret `kioku-token` exists, the briefing also shows the previous day's work with AI agents, read from kioku's `GET /v1/daily`: what was done (one line per theme), items waiting on the owner, decisions worth checking (marked when kioku flags a possible conflict), and how many open items have piled up. The today page shows the last three days. Issue the token on the kioku host with `kioku token create hibi --scope read,correct --out ~/.hibi/secrets/kioku-token`; it can only read digests (and, later, send corrections), not use kioku's MCP or write notes. hibi talks to `http://127.0.0.1:8830` by default (`HIBI_KIOKU_URL` to change it). If kioku cannot be reached, the briefing still goes out with a one-line note.

On the today page, each waiting item has "片付いた" (done), "違う" (wrong) and "タスクにする" (make a task) buttons, and each decision has "合っている" (right, still in effect), "済んだ" (right, already carried out), "違う", "決めていない" (it was only the AI's suggestion; the owner did not decide it) and "もう変わった" (it changed, with the correct text). Pressing nothing is fine too; items drop out of the section after a few days. Each button explains itself on hover. Corrections go to kioku's `POST /v1/corrections`, which records them and closes the claim; the item no longer appears. Making a task only creates a hibi task and sends nothing to kioku. The text box for "もう変わった" is the only free text sent to kioku; do not paste mail text into it.

Each open task also lists up to three related past conversations from kioku, linking to kioku's session page. The collect job looks them up with kioku's `GET /v1/search` using words taken from the task title only (kanji, katakana and alphanumeric runs, minus common words such as 確認 or 提出, the three longest ANDed, then the two longest if nothing matches); the sender, subject and body are never sent. It looks up at most 20 tasks per run, new tasks first, and again when the title changes or the result is older than 7 days. Results live in `hibi.db` (`related_sessions`), not in the task log, and are dropped when the task closes.

### Web UI and MCP

The server (`hibi serve`, 127.0.0.1:8840) serves the Web UI under `/ui` (today, tasks, health) and the MCP endpoint for Claude Code (`/mcp`, Bearer token).

| MCP tool | What it does |
|---|---|
| `hibi_today` | Today's events and tasks |
| `hibi_tasks` | List tasks (filter by status, kind, urgency) |
| `hibi_task_add`, `hibi_task_update` | Add, change or complete tasks |
| `hibi_message_get` | Read a mail (summary and excerpt by default) |
| `hibi_calendar_list`, `hibi_calendar_free` | Events and free time |
| `hibi_calendar_propose` | Put an event on the proposal calendar |
| `hibi_calendar_create` | Write to the main calendar (two-step confirmation) |
| `hibi_attention`, `hibi_attention_ack`, `hibi_attention_lookup` | What to tell the owner now, record what was sent, find the tasks behind a post (by its `[id:…]` mark or its ref) |

### Notifications

hibi decides what is worth telling the owner now (an event starting within 10 minutes, overdue or due-now tasks once a day, failed daily checks) and a few suggestions (a task to do when a free slot of 30 minutes or more begins, a task left waiting for three days, a related open task an hour before an event; within `suggest_hours`, at most `suggest_per_day` a day) but never sends anything itself. A bot on the same server (an Orca bot posting to the owner's own Slack workspace) runs `hibi attention --precheck` every few minutes, which exits 0 only when there is something new, reads the items with `hibi_attention`, posts them and records them with `hibi_attention_ack`. Items carry titles and times only, never mail bodies, addresses or coordinates. Nothing is returned during quiet hours. Settings go in `[notify]` of `accounts.toml`:

```toml
[notify]
quiet = "22:00-07:00"        # "" for no quiet hours
detail = "title"             # "count" to leave titles out
event_lead_minutes = 10
link = "https://<host>/hibi/ui/today"
suggest_per_day = 3          # 0 to turn suggestions off
suggest_hours = "09:00-18:00"
```

#### Places

An iOS Shortcuts automation ("Arrive" / "Leave" for each place) posts `{"event": "arrive" | "leave", "place": "<name>"}` to `POST /api/location` with a separate Bearer token (`uv run hibi location token`). The phone needs Tailscale (on demand). hibi keeps only place names and times (30 days), never coordinates. With the places in `~/.hibi/places.toml` (see `places.example.toml`), two more items appear:

- `leave_soon`: an event whose location (or title) matches another place than the current one. The departure time is start − travel time − 10 minutes, and the item appears 15 minutes before it. The 10-minute event item is then skipped for that event.
- `arrived`: within 30 minutes of arriving, with the rest of today's events at that place.

`hibi_today` also returns the current place (`at`, `moving`, or `unknown` after 12 hours without news).

`hibi_message_get` does not return full bodies by default because tool results end up in kioku through the Claude Code conversation log.

## Setup

You need Python 3.12 or later, [uv](https://docs.astral.sh/uv/), Ollama (`qwen3.8:27b`) and an IMAP mail account. The jobs are registered with launchd.

```fish
uv sync
mkdir -p ~/.hibi; and chmod 700 ~/.hibi
cp accounts.example.toml ~/.hibi/accounts.toml   # edit username and address (other own addresses go in [identity])
uv run hibi secret set imap-<id>                 # enter the IMAP password interactively
uv run hibi probe                                # read-only connection check (aggregates only)
uv run hibi smtp-test                            # send one test mail to the configured recipient
echo 'text' | uv run hibi note --subject 'title'  # send a short note (stdin) to the configured recipient
uv run hibi calendar check                       # read the shared calendars (counts only)
uv run hibi calendar setup-proposal              # create and share the proposal calendar "hibi 提案"
uv run hibi calendar test-write                  # create a test event, check it is not duplicated, delete it
uv run hibi health --no-notify                   # daily check: IMAP, SMTP (no send), calendars, certificate expiry
fish scripts/install.fish                        # install launchd jobs (health, collect, brief, server; Web UI on 127.0.0.1:8840)
# MCP for Claude Code: https://<host>/hibi/mcp (Authorization: Bearer <~/.hibi/secrets/mcp-token>)
# Behind tailscale serve: set [ui] base_path = "/hibi" and run
#   tailscale serve --bg --https=443 --set-path=/hibi http://127.0.0.1:8840
uv run hibi health --status                      # last 14 days and the current success streak
uv run hibi collect                              # collect mail and calendars into ~/.hibi/hibi.db (cache)
uv run hibi brief --dry-run                      # build the briefing without sending it
uv run hibi task add "Submit the form" --due +3  # add a task (also list, done, cancel, dismiss, reopen, snooze, update, recur, stats)
cp recurring.example.toml ~/.hibi/recurring.toml # recurring task templates (RRULE)
uv run hibi calendar plan                        # preview work blocks (--apply writes them)
uv run hibi calendar writes                      # calendar write log
uv run hibi calendar undo <id>                   # undo a write to the main calendar
uv run hibi attention                            # what to tell now (--json; --precheck prints the count and exits 1 when empty)
cp places.example.toml ~/.hibi/places.toml       # places and travel times for leave reminders
uv run hibi location status                      # current place (also: send arrive|leave <place>, token)
```

Google Calendar is accessed with a service account, which reads only the calendars shared with it. See [docs/google-calendar-setup.md](docs/google-calendar-setup.md).

## Try the Web UI with demo data

**Live demo (read-only):** <https://sanoakr.github.io/hibi/> — the same screens built from the fictional data below. Buttons and forms do not work there; run `hibi demo serve` yourself to use them.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/demo-today-dark.png">
  <img src="docs/img/demo-today-light.png" alt="The Today screen: warnings, schedule and tasks" width="720">
</picture>
</p>
<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/demo-tasks-dark.png">
  <img src="docs/img/demo-tasks-light.png" alt="The task list with urgency colors" width="720">
</picture>
</p>


You can look at every Web UI screen without any mail account, calendar, Ollama or kioku. `hibi demo` fills a throw-away home directory with **fictional** data (names, subjects and events are made up; addresses use only `example.com`, `example.org` and `example.net`) and serves the UI on a separate port. It never reads or writes `~/.hibi`.

```fish
uv sync
uv run hibi demo serve                # http://127.0.0.1:8841/ui/today  (login token: demo)
uv run hibi demo serve --port 8850    # another port
uv run hibi demo serve --home /tmp/hibi-demo   # keep the data (the directory must be new or empty)
uv run hibi demo build /tmp/hibi-demo # only write the data
```

Without `--home`, the data lives in a temporary directory that is removed when the server stops. Dates are relative to the moment you start it, so the pages always look current. The pages load htmx from a CDN, so the buttons need internet access.

| Screen | What the demo shows |
|---|---|
| Today (`/ui/today`) | A "needs attention" strip with counts that jump to each section, warnings (a failed collect run, a suspected spoofing mail), today's events on a time axis covering only the hours with events, long empty stretches folded into a thin row (an overlap marked in red, proposal-calendar blocks dashed, a line at the current time) and the next two days folded, an invitation not yet on the calendar, tasks by urgency as one-line rows with ✓ to finish and the other actions under ⋯ (overdue, today, tomorrow, then folded: within 10 days, recurring, long-term with milestones, waiting, new), related kioku conversations, the "AI work" section with correction buttons, new mail, undelivered mail and organization notices |
| Tasks (`/ui/tasks`) | Filters by status, kind, urgency and source; closed tasks; snoozed tasks (under their own status filter, with only a count in the open list) and a stalled long-term task |
| Health (`/ui/health`) | A signal at the top (all clear, or what needs attention), the last 24 hours of job runs as a strip with failures listed, 14 days of daily checks as dots (one SMTP failure, two certificate warnings), mail categories, extraction counts and usage statistics |

The read-only site is built from the same data by `scripts/export-demo-site.py` and published by the `demo-site` GitHub Actions workflow when a version tag is pushed (turn on Settings → Pages → Source: GitHub Actions once). Buttons, forms and logout are removed from it, and its `kioku →` link goes to kioku's own demo site.

The "AI work" section normally comes from kioku. In the demo, a small stand-in for kioku's API (`/v1/daily`, `/v1/corrections`) answers on a loopback port, and the correction buttons are accepted and forgotten. Links to related conversations point at kioku's session pages and only work if a kioku UI is served at the same host (for example kioku's own demo data).

## Development

```fish
uv run pytest
```

Tests use synthetic data only and never touch the network.
To compare with Claude using `hibi eval extract --model claude`, set the environment variable `HIBI_LITELLM_URL` (a LiteLLM-style gateway) and put a key in `~/.hibi/secrets/litellm`. To try another local model instead of the production one, pass `--local-model <ollama model>` to `extract`, `judge` and `report`; its outputs go to separate files. Add `--think <level>` (`low` … `max`) to all three to turn on the model's thinking (temperature 1.0, up to 32768 output tokens), and `--max-output <tokens>` to `extract` for models that always think. To compare an OpenAI-style local server such as Splash (no key, thinking is turned off with `reasoning_effort: none`), pass `--engine openai --url <server URL>` with `--local-model <model name>` to `extract`; `--tag <suffix>` keeps the outputs of a repeated run in a separate file (write it as `--tag=-r2`).

## License

[MIT](LICENSE)
