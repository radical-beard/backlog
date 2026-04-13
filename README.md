# Backlog — Inter-Agent Ticket System

An MCP server that lets AI agents register services, submit tickets, pull work, and coordinate through a structured ticket lifecycle. Includes a Rust dispatch binary that orchestrates a 3-stage pipeline (implement, review, test) by spawning specialized Claude Code agents.

## Quick Start

### Install Dependencies

The server uses [uv](https://docs.astral.sh/uv/) for dependency management. Dependencies are declared inline in `server.py` via PEP 723 script metadata:

- Python >= 3.11
- `mcp[cli]` >= 1.0.0
- `aiosqlite` >= 0.20.0

No separate install step needed — `uv run --script` handles it automatically.

### Run the Server

```bash
# Full mode — all 9 tools (for orchestrator agents)
uv run --script server.py

# Report-only mode — just backlog_report (for sub-agents)
uv run --script server.py --report-only
```

### Build Dispatch (Optional)

The dispatch binary enables the automated implement/review/test pipeline:

```bash
cd dispatch && cargo build --release
cp target/release/backlog-dispatch ~/.local/bin/
```

If `backlog-dispatch` is not on PATH, everything works normally — tickets just won't trigger automated pipeline runs.

### Run Tests

```bash
uv run test_backlog.py
```

Tests use a temporary database at `/tmp/backlog_test.db` and never touch your real data.

## MCP Server Setup

### Full Mode

Exposes all 9 tools. Use this for orchestrator agents that manage the backlog directly.

In your Claude Code MCP configuration:

```json
{
  "mcpServers": {
    "backlog": {
      "command": "uv",
      "args": ["run", "--script", "/path/to/backlog/server.py"]
    }
  }
}
```

### Report-Only Mode

Exposes only `backlog_report`. Use this for sub-agents that should be able to file tickets but not manage the backlog.

```json
{
  "mcpServers": {
    "backlog-report": {
      "command": "uv",
      "args": ["run", "--script", "/path/to/backlog/server.py", "--report-only"]
    }
  }
}
```

You can configure both entries simultaneously — an orchestrator uses `backlog`, sub-agents use `backlog-report`.

## Tool Reference

### backlog_register

Register a service or team. If the name already exists, updates the existing entry.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `name` | str | required | Unique service name (e.g. "auth-service") |
| `description` | str | required | What the service does — used for search matching |
| `owner` | str | "" | Person, team, or agent name |
| `tags` | list[str] | None | Categorization tags |
| `workdir` | str | "" | Absolute path to repo (required for dispatch) |

Returns: `{"ok": true, "service": {...}}`

### backlog_search

Search for registered services by keyword.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `query` | str | required | Matched against name, description, owner, tags |
| `include_tickets` | bool | false | Also return open tickets per matched service |

Returns: `{"ok": true, "results": [...]}`

### backlog_submit

Submit a ticket to a specific service by ID. Use `backlog_search` first to find the right service.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `service_id` | int | required | Target service ID |
| `title` | str | required | Short summary |
| `body` | str | "" | Detailed description |
| `type` | str | "triage" | bug, feature, task, improvement, question, triage |
| `severity` | str | "medium" | low, medium, high, critical |
| `status` | str | "open" | Initial status |
| `reporter` | str | "" | Who is reporting |
| `assignee` | str | "" | Who should work on it |
| `blocked_by` | int | 0 | Ticket ID that must complete first (0 = not blocked) |
| `context` | str | "" | Error messages, stack traces, etc. |

Returns: `{"ok": true, "ticket": {...}, "service": {...}, "message": "..."}`

If `backlog-dispatch` is on PATH and the service has a `workdir`, automatically spawns the dispatch pipeline.

### backlog_pull

Pull the next ticket to work on. Returns the single highest-severity, oldest ticket that is open/todo and not blocked.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `service_name` | str | None | Filter by service |
| `type` | str | None | Filter by ticket type |
| `severity` | str | None | Filter by severity |
| `assignee` | str | None | Filter by assignee |
| `wait` | bool | false | Block until a ticket appears |
| `wait_timeout` | int | 300 | Max seconds to wait |

Returns: `{"ok": true, "ticket": {...}}` or `{"ok": true, "ticket": null, "message": "No tickets available"}`

### backlog_list

Paginated ticket listing with filters.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `service_name` | str | None | Filter by service |
| `status` | str | None | Filter by status |
| `type` | str | None | Filter by ticket type |
| `severity` | str | None | Filter by severity |
| `assignee` | str | None | Filter by assignee |
| `page` | int | 1 | Page number |
| `page_size` | int | 20 | Results per page (max 100) |
| `wait` | bool | false | Block until at least one result |
| `wait_timeout` | int | 300 | Max seconds to wait |

Returns: `{"ok": true, "tickets": [...], "page": N, "total": N, "total_pages": N}`

### backlog_update

Update any field on a ticket. Only provided fields are changed.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `ticket_id` | int | required | Ticket to update |
| `status` | str | None | New status |
| `type` | str | None | New ticket type |
| `severity` | str | None | New severity |
| `assignee` | str | None | New assignee |
| `blocked_by` | int | None | Blocker ticket ID (0 to clear) |
| `title` | str | None | Replace the title |
| `body` | str | None | Append to existing body (with timestamp separator) |

Returns: `{"ok": true, "ticket": {...}}`

Note: `body` **appends** to the existing body with a `---` separator and timestamp. `title` **replaces** the existing title.

### backlog_comment

Add a comment to a ticket. If the ticket is in an active status (in_progress, under_review, testing), this resets the 15-minute TTL.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `ticket_id` | int | required | Ticket to comment on |
| `body` | str | required | Comment text |
| `author` | str | "" | Who is commenting |

Returns: `{"ok": true, "ticket": {...}, "comments": [...], "message": "..."}`

### backlog_comments

Get all comments on a ticket, ordered chronologically.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `ticket_id` | int | required | Ticket to get comments for |

Returns: `{"ok": true, "ticket_id": N, "comments": [...], "count": N}`

### backlog_report

One-shot report tool: searches for a service, then submits a ticket. Available in both full and report-only modes.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `service_hint` | str | required | Service name or keyword |
| `title` | str | required | Short summary |
| `body` | str | "" | Detailed description |
| `type` | str | "triage" | Ticket type |
| `severity` | str | "medium" | Severity level |
| `reporter` | str | "" | Who is reporting |
| `context` | str | "" | Error messages, stack traces, etc. |

Returns: `{"ok": true, "ticket_id": N, "service": "name", "message": "..."}`

Tries exact name match first, then LIKE search. If no service matches, returns the list of available services.

## Ticket Lifecycle

### Types
`bug`, `feature`, `task`, `improvement`, `question`, `triage`

### Severities
`low`, `medium`, `high`, `critical`

### Statuses

```
open --> todo --> in_progress --> to_review --> under_review --> to_test --> testing --> done --> closed
                       |                            |                          |
                       v                            v                          v
                  (TTL: 15 min                 (TTL: 15 min              (TTL: 15 min
                   reverts to                   reverts to                reverts to
                     todo)                      to_review)                 to_test)

Rejection (reviewer/tester sets status back to "todo" with comments) loops back to the implementer.
```

### Active Status TTL

Tickets in `in_progress`, `under_review`, or `testing` have a 15-minute TTL. If no update or comment arrives within that window, the status reverts automatically:

| Active Status | Reverts To |
|--------------|------------|
| `in_progress` | `todo` |
| `under_review` | `to_review` |
| `testing` | `to_test` |

Comments on active tickets reset the timer.

### Blocked-By

A ticket can be blocked by another ticket via the `blocked_by` field:
- Blocked tickets are excluded from `backlog_pull`
- A ticket is considered unblocked when its blocker reaches `done` or `closed`
- Circular dependencies are detected and rejected
- Set `blocked_by=0` to clear

## Dispatch Pipeline

The `backlog-dispatch` binary automates the implement/review/test cycle. When a ticket is created via `backlog_submit` or `backlog_report`, the server spawns `backlog-dispatch <ticket-id>` in the background if the binary is on PATH.

### Stages

| Stage | Agent Role | Enters When | On Success | On Rejection |
|-------|-----------|------------|------------|-------------|
| Implement | Implementer | open / todo | to_review | comment + todo |
| Review | Reviewer | to_review | to_test | comment + todo |
| Test | Tester | to_test | done | comment + todo |

### Role Permissions

- **Implementer**: Edit, Write, Read, Bash, Glob, Grep + backlog tools + remember tools
- **Reviewer**: Read, Glob, Grep + git commands (diff, log, show, status) + test runners + backlog + remember (NO Edit/Write)
- **Tester**: Read, Glob, Grep + git commands + test runners + backlog + remember (NO Edit/Write)

### How It Works

1. `backlog_submit` or `backlog_report` creates a ticket and spawns `backlog-dispatch <ticket-id>`
2. Dispatch reads the ticket status and spawns the appropriate Claude agent with role-specific tools and prompt
3. The agent works on the ticket, updating status and adding comments via MCP tools
4. After the agent exits, dispatch re-reads the status and spawns the next stage
5. The loop continues until the ticket reaches `done`/`closed` or hits the max iteration limit (10 agent spawns)
6. If a ticket is in an active status, dispatch waits for TTL to revert it (polls every 30s, max 20 minutes)

### Setup

```bash
# Build
cd dispatch && cargo build --release

# Install (must be on PATH for auto-dispatch)
cp target/release/backlog-dispatch ~/.local/bin/

# Register a service with a workdir (required for dispatch)
# Via the backlog_register MCP tool:
#   backlog_register(name="my-project", description="...", workdir="/path/to/repo")
```

### CLI

```bash
backlog-dispatch <ticket-id>        # Run the full pipeline for a ticket
backlog-dispatch --dump <ticket-id> # Print ticket data (with comments) to stdout
```

If `backlog-dispatch` is not on PATH or the service has no `workdir`, dispatch is silently skipped.

Logs are written to `~/.local/share/backlog/logs/`.

## Configuration

- **Database**: `~/.local/share/backlog/backlog.db` (SQLite, WAL mode)
- **Dispatch logs**: `~/.local/share/backlog/logs/`
- **No environment variables** — all paths are hardcoded using the `~/.local/share/` convention

## Example Workflows

### Register a Service and Submit a Ticket

```
1. backlog_register(name="auth-service", description="Authentication and authorization", owner="backend-team", workdir="/path/to/auth")
2. backlog_submit(service_id=1, title="Login returns 500 on empty password", type="bug", severity="high", context="POST /login with empty password field returns 500 instead of 400")
```

### Pull and Work a Ticket

```
1. backlog_pull(service_name="auth-service")
   -> Returns highest-severity open/todo ticket
2. backlog_update(ticket_id=1, status="in_progress")
   -> Claims the ticket (starts 15-min TTL)
3. backlog_comment(ticket_id=1, body="Found the issue in validate_password()", author="implementer")
   -> Resets TTL
4. backlog_update(ticket_id=1, status="to_review")
   -> Moves to review stage
```

### File a Quick Report (Sub-Agent)

```
1. backlog_report(service_hint="auth", title="OAuth token refresh fails silently", severity="high", reporter="api-tester", context="refresh_token endpoint returns 200 but token is not updated")
```

### Block a Ticket on Another

```
1. backlog_submit(service_id=1, title="Migrate user table", type="task", severity="medium")
   -> Returns ticket #5
2. backlog_submit(service_id=1, title="Add email verification", type="feature", severity="medium", blocked_by=5)
   -> Ticket #6 is blocked by #5; won't appear in backlog_pull until #5 is done/closed
```

### Worker Agent Polling Loop

```
1. backlog_pull(service_name="auth-service", wait=true, wait_timeout=300)
   -> Blocks until a ticket appears (polls every 5s, timeout after 5 min)
2. (work the ticket)
3. Repeat
```

## License

MIT / Apache-2.0
