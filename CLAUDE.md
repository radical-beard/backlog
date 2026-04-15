# Backlog — Inter-Agent Ticket System

## Overview

MCP server (Python) that provides an inter-agent ticket system. Agents register services, submit tickets, pull work, and update status. A companion Rust binary (`backlog-dispatch`) orchestrates a 3-stage pipeline (implement, review, test) by spawning Claude Code agents for each stage.

Two deployment modes:
- **Full mode** (`uv run --script server.py`) — all 9 tools, for orchestrator agents
- **Report-only mode** (`uv run --script server.py --report-only`) — only `backlog_report`, for sub-agents

## Architecture

```
server.py          Single-file MCP server (FastMCP + aiosqlite)
dispatch/          Rust binary (backlog-dispatch) — pipeline orchestrator
  src/main.rs      Pipeline logic, role-based prompt builder, agent spawner
test_backlog.py    Functional test suite (imports server.py directly)
```

Database: SQLite at `~/.local/share/backlog/backlog.db` (WAL mode, foreign keys ON).
Dispatch logs: `~/.local/share/backlog/logs/`.

## MCP Tools Reference

### backlog_register (full only)
Register or upsert a service. Uses `ON CONFLICT(name) DO UPDATE`. The workdir **must** be inside a git repository — registration fails otherwise.
- `name` (str, required) — unique service name
- `description` (str, required) — what the service does (used for search)
- `workdir` (str, required) — absolute path to the service's directory; must be inside a git repo
- `owner` (str, default "") — person/team/agent
- `tags` (list[str] | None, default None) — categorization tags

### backlog_search (full only)
LIKE search across service name, description, owner, tags. Paginated.
- `query` (str, required) — search term
- `include_tickets` (bool, default false) — also return open tickets per match (limited by `take`)
- `skip` (int, default 0) — results to skip
- `take` (int, default 10, max 100) — max results to return

### backlog_submit (full only)
Create a ticket against a service ID. Spawns `backlog-dispatch` if the binary is on PATH. Automatically captures `source_hash` — the service repo's HEAD at submission time — by checking the service's `workdir` or falling back to `~/workplace/<service_name>/`.
- `service_id` (int, required)
- `title` (str, required)
- `body` (str, default "")
- `type` (str, default "triage") — bug|feature|task|improvement|question|triage
- `severity` (str, default "medium") — low|medium|high|critical
- `status` (str, default "open") — any valid status
- `reporter` (str, default "")
- `requester` (str, default "user") — who requested the fix: `user` | `service` | `qa`
- `assignee` (str, default "")
- `blocked_by` (int, default 0) — ticket ID, 0 = not blocked
- `context` (str, default "") — error messages, stack traces, etc.
- `commit_hash` (str, default "") — git commit hash, **required** when status is 'closed'

### backlog_pull (full only)
Returns the single best ticket: highest severity, oldest, status open/todo, not blocked. All filters optional.
- `service_name`, `type`, `severity`, `assignee` — filters
- `wait` (bool, default false) — block until a ticket appears
- `wait_timeout` (int, default 300) — seconds

### backlog_list (full only)
Paginated ticket listing with filters. Uses skip/take pagination.
- `service_name`, `status`, `type`, `severity`, `assignee` — filters
- `skip` (int, default 0) — results to skip
- `take` (int, default 10, max 100) — max results to return
- `wait` (bool, default false), `wait_timeout` (int, default 300)

### backlog_update (full only)
Update any field on a ticket. `body` appends (with timestamp separator); `title` replaces. **Status transitions are enforced** by the pipeline state machine — invalid transitions are rejected.
- `ticket_id` (int, required)
- `status`, `type`, `severity`, `requester`, `assignee`, `blocked_by`, `title`, `body`, `commit_hash` — all optional
- `requester`: `user` | `service` | `qa`
- `commit_hash` is **required** when setting status to 'closed' (unless the ticket already has one)

### backlog_request_input (full only)
Request user input on a ticket. Sets status to `needs_input` and creates a form for the user to fill out in the dashboard. Returns to `todo` when the user responds.
- `ticket_id` (int, required)
- `reason` (str, required) — why input is needed (shown as form header)
- `fields` (list[dict], required) — form field definitions, each with:
  - `name` (str) — field identifier
  - `type` (str) — text|textarea|radio|select|multiselect|checkbox
  - `label` (str) — question shown to user
  - `options` (list[str]) — choices for radio/select/multiselect
  - `required` (bool, default true)

### backlog_comment (full only)
Add a comment. Resets TTL if ticket is in an active status. Returns the new comment and total count.
- `ticket_id` (int, required)
- `body` (str, required)
- `author` (str, default "")

### backlog_comments (full only)
Get comments on a ticket, ordered by created_at ASC. Paginated.
- `ticket_id` (int, required)
- `skip` (int, default 0) — comments to skip
- `take` (int, default 10, max 100) — max comments to return

### backlog_report (both modes)
One-shot: searches for a service by hint, then submits a ticket. Tries exact name match first, then LIKE. Also captures `source_hash` automatically.
- `service_hint` (str, required) — name or keyword
- `title` (str, required)
- `body`, `type`, `severity`, `reporter`, `requester`, `context` — same as submit

## Ticket Lifecycle / State Machine

Transitions are **enforced** — `backlog_update` rejects invalid status changes.

```
open -> todo -> in_progress -> to_review -> under_review -> to_test -> testing -+-> done -> closed
  |      ^                          |              |                       |    |
  |      +--------------------------+--------------+-----------------------+    |
  |                           (rejection: back to todo with comments)           |
  |                                                                             |
  +-> done  (staleness shortcut: triage finds it already fixed)                 |
                                                                                |
  +--- to_audit -> auditing -> done  (optional, if audit.md exists)  <----------+
  |         ^          |
  |         +----------+  (rejection: back to todo)
  
Any active status -> needs_input  (agent requests user input)
needs_input -> todo              (user responds via dashboard)
```

Valid transitions:
- `open` → todo, done (staleness), needs_input
- `todo` → in_progress, open, needs_input
- `in_progress` → to_review, todo, needs_input
- `to_review` → under_review, needs_input
- `under_review` → to_test (approve), todo (reject), needs_input
- `to_test` → testing, needs_input
- `testing` → done (no audit), to_audit (audit enabled), todo (reject), needs_input
- `to_audit` → auditing, needs_input
- `auditing` → done (approve), todo (reject), needs_input
- `done` → closed
- `closed` → (terminal)
- `needs_input` → todo

**Active statuses** have a 15-minute TTL. If no update or comment occurs within 15 minutes:
- `in_progress` reverts to `todo`
- `under_review` reverts to `to_review`
- `testing` reverts to `to_test`
- `auditing` reverts to `to_audit`

TTL is checked on every `get_db()` call. Comments on active tickets reset the timer.

## Blocked-By System

- `blocked_by` field references another ticket ID (0 = not blocked)
- Blocked tickets are excluded from `backlog_pull` unless the blocker is done/closed
- Circular dependency detection walks the blocked_by chain before accepting an update
- A ticket cannot block itself

## Dispatch Pipeline

The `backlog-dispatch` binary manages a multi-stage pipeline per ticket. It is spawned by the nudge system when tickets are actionable. The pipeline has 3 mandatory stages plus an optional audit stage.

| Stage | Role | Pulls From | On Success | On Rejection | Tools |
|-------|------|-----------|------------|-------------|-------|
| Implement | Implementer | open/todo | to_review | comment + todo | Edit, Write, Read, Bash, Glob, Grep + backlog + remember |
| Review | Reviewer | to_review | to_test | comment + todo | Read, Glob, Grep + git commands + backlog + remember |
| Test | Tester | to_test | done or to_audit | comment + todo | Read, Glob, Grep + test runners + backlog + remember |
| Audit | Auditor | to_audit | done | comment + todo | Read, Glob, Grep + git commands + backlog + remember |

### Audit Step (Optional)

The audit step is **automatically enabled** when the service's repo contains an audit rules file at one of:
- `.claude/commands/audit.md`
- `docs/rules/audit.md`

When enabled:
- The tester sets status to `to_audit` instead of `done` on success
- The auditor agent receives the audit rules from the file plus a `git diff` of the ticket branch vs main
- The auditor only checks **changes made by agents**, not the entire codebase
- If the audit passes, status moves to `done`; if violations are found, status goes back to `todo` with comments

When no audit file exists, the test step goes directly to `done` (3-stage pipeline).

Pipeline loop: max 10 **rejections** (ticket bouncing back to todo). Forward progress (implement → review → test → audit) does not count against the limit, only actual rejections do. If an active status is detected, dispatch waits for TTL revert (30s polls, max 40 waits = 20 min). 5s settle delay between agent exit and status re-read.

### Dispatch CLI
```
backlog-dispatch <ticket-id>        # Run the pipeline
backlog-dispatch --dump <ticket-id> # Print formatted ticket data to stdout
```

## Database Schema

**services**: id, name (unique), description, owner, tags (JSON array), workdir, created_at
**tickets**: id, service_id (FK), title, body, type, severity, status, reporter, requester, assignee, context, blocked_by, commit_hash, source_hash, in_progress_since, created_at, updated_at
**comments**: id, ticket_id (FK), author, body, created_at

Indexes on tickets: service_id, status, type, severity. Index on comments: ticket_id.

Migration: `get_db()` runs `ALTER TABLE ADD COLUMN` with try/except for columns added after initial schema (type, assignee, in_progress_since, blocked_by on tickets; workdir on services).

## Building and Testing

```bash
# Run MCP server (full mode)
uv run --script server.py

# Run MCP server (report-only mode)
uv run --script server.py --report-only

# Run tests (uses /tmp/backlog_test.db, not the real DB)
uv run test_backlog.py

# Build dispatch binary
cd dispatch && cargo build --release

# Install dispatch (optional — must be on PATH for auto-dispatch)
cp dispatch/target/release/backlog-dispatch ~/.local/bin/
```

## Coding Standards

- **Single-file server**: all MCP tools, DB logic, and helpers live in `server.py`. No module extraction.
- **All tool functions return JSON strings** via `json.dumps({"ok": True/False, ...})`.
- **DB connections**: always use `get_db()` in a try/finally with `await db.close()`. TTL expiry runs on every connection.
- **Validation**: check types/severities/statuses against the VALID_* tuples before any DB operation.
- **Data storage**: `~/.local/share/backlog/` only. Never next to source code, never via environment variables.
- **Dispatch (Rust)**: read-only DB access. All state changes happen through the spawned Claude agents calling MCP tools.
- **Tests**: `test_backlog.py` patches `DB_PATH` to `/tmp/backlog_test.db`. Add tests for every new tool or behavior change.
