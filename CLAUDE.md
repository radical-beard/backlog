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
Register or upsert a service. Uses `ON CONFLICT(name) DO UPDATE`.
- `name` (str, required) — unique service name
- `description` (str, required) — what the service does (used for search)
- `owner` (str, default "") — person/team/agent
- `tags` (list[str] | None, default None) — categorization tags
- `workdir` (str, default "") — absolute path; required for dispatch to work

### backlog_search (full only)
LIKE search across service name, description, owner, tags.
- `query` (str, required) — search term
- `include_tickets` (bool, default false) — also return open tickets per match

### backlog_submit (full only)
Create a ticket against a service ID. Spawns `backlog-dispatch` if the binary is on PATH.
- `service_id` (int, required)
- `title` (str, required)
- `body` (str, default "")
- `type` (str, default "triage") — bug|feature|task|improvement|question|triage
- `severity` (str, default "medium") — low|medium|high|critical
- `status` (str, default "open") — any valid status
- `reporter` (str, default "")
- `assignee` (str, default "")
- `blocked_by` (int, default 0) — ticket ID, 0 = not blocked
- `context` (str, default "") — error messages, stack traces, etc.

### backlog_pull (full only)
Returns the single best ticket: highest severity, oldest, status open/todo, not blocked. All filters optional.
- `service_name`, `type`, `severity`, `assignee` — filters
- `wait` (bool, default false) — block until a ticket appears
- `wait_timeout` (int, default 300) — seconds

### backlog_list (full only)
Paginated ticket listing with filters.
- `service_name`, `status`, `type`, `severity`, `assignee` — filters
- `page` (int, default 1), `page_size` (int, default 20, max 100)
- `wait` (bool, default false), `wait_timeout` (int, default 300)

### backlog_update (full only)
Update any field on a ticket. `body` appends (with timestamp separator); `title` replaces.
- `ticket_id` (int, required)
- `status`, `type`, `severity`, `assignee`, `blocked_by`, `title`, `body` — all optional

### backlog_comment (full only)
Add a comment. Resets TTL if ticket is in an active status.
- `ticket_id` (int, required)
- `body` (str, required)
- `author` (str, default "")

### backlog_comments (full only)
Get all comments on a ticket, ordered by created_at ASC.
- `ticket_id` (int, required)

### backlog_report (both modes)
One-shot: searches for a service by hint, then submits a ticket. Tries exact name match first, then LIKE.
- `service_hint` (str, required) — name or keyword
- `title` (str, required)
- `body`, `type`, `severity`, `reporter`, `context` — same as submit

## Ticket Lifecycle / State Machine

```
open -> todo -> in_progress -> to_review -> under_review -> to_test -> testing -> done -> closed
         ^                          |              |                       |
         +--------------------------+--------------+-----------------------+
                              (rejection: back to todo with comments)
```

**Active statuses** have a 15-minute TTL. If no update or comment occurs within 15 minutes:
- `in_progress` reverts to `todo`
- `under_review` reverts to `to_review`
- `testing` reverts to `to_test`

TTL is checked on every `get_db()` call. Comments on active tickets reset the timer.

## Blocked-By System

- `blocked_by` field references another ticket ID (0 = not blocked)
- Blocked tickets are excluded from `backlog_pull` unless the blocker is done/closed
- Circular dependency detection walks the blocked_by chain before accepting an update
- A ticket cannot block itself

## Dispatch Pipeline

The `backlog-dispatch` binary manages a 3-stage pipeline per ticket. It is spawned automatically by `backlog_submit`/`backlog_report` if the binary is on PATH and the service has a `workdir`.

| Stage | Role | Pulls From | On Success | On Rejection | Tools |
|-------|------|-----------|------------|-------------|-------|
| Implement | Implementer | open/todo | to_review | comment + todo | Edit, Write, Read, Bash, Glob, Grep + backlog + remember |
| Review | Reviewer | to_review | to_test | comment + todo | Read, Glob, Grep + git commands + backlog + remember |
| Test | Tester | to_test | done | comment + todo | Read, Glob, Grep + test runners + backlog + remember |

Pipeline loop: max 10 agent spawns (iterations). If an active status is detected, dispatch waits for TTL revert (30s polls, max 40 waits = 20 min) without counting as an iteration. 5s settle delay between agent exit and status re-read.

### Dispatch CLI
```
backlog-dispatch <ticket-id>        # Run the pipeline
backlog-dispatch --dump <ticket-id> # Print formatted ticket data to stdout
```

## Database Schema

**services**: id, name (unique), description, owner, tags (JSON array), workdir, created_at
**tickets**: id, service_id (FK), title, body, type, severity, status, reporter, assignee, context, blocked_by, in_progress_since, created_at, updated_at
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
