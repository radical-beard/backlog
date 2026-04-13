# Backlog MCP Server

Inter-agent ticket system for Claude Code. Allows agents to register services, search for them, submit tickets, and pull tickets to work on.

## Running

```bash
# Full mode (all tools — for orchestrator agents)
uv run --script server.py

# Report-only mode (just backlog_report — for sub-agents / dogfooding)
uv run --script server.py --report-only
```

## Tools

| Tool | Mode | Purpose |
|------|------|---------|
| `backlog_register` | full | Register a service/team |
| `backlog_search` | full | Search services to find the right target |
| `backlog_submit` | full | Submit a ticket to a specific service by ID |
| `backlog_pull` | full | Pull the single next ticket to work on (highest severity, oldest, not blocked) |
| `backlog_list` | full | Paginated list of ticket IDs/titles with filtering |
| `backlog_update` | full | Update any ticket field (status, type, severity, assignee, blocked_by, title, body) |
| `backlog_comment` | full | Add a comment to a ticket (resets TTL if in active status) |
| `backlog_comments` | full | Get all comments on a ticket |
| `backlog_report` | both | One-shot report: searches + submits in one call |

## Ticket Fields

| Field | Values | Default |
|-------|--------|---------|
| `type` | `bug`, `feature`, `task`, `improvement`, `question`, `triage` | `triage` |
| `severity` | `low`, `medium`, `high`, `critical` | `medium` |
| `status` | `open`, `todo`, `in_progress`, `to_review`, `under_review`, `to_test`, `testing`, `done`, `closed` | `open` |
| `assignee` | free text (agent name, user, etc.) | `""` |

| `blocked_by` | ticket ID (0 = not blocked) | `0` |

## Blocked-By

Tickets can be blocked by another ticket via the `blocked_by` field. A blocked ticket is excluded from `backlog_pull` results unless the blocker's status is `done` or `closed` (or `include_blocked=True` is passed). Circular dependencies are detected and rejected with a clear error.

## Active Status TTL

Tickets in any active status (`in_progress`, `under_review`, `testing`) have a 15-minute TTL. If not completed or commented on within that window, they are automatically reverted to their queue counterpart on the next DB access:

| Active Status | Reverts To |
|--------------|------------|
| `in_progress` | `todo` |
| `under_review` | `to_review` |
| `testing` | `to_test` |

Adding a comment to a ticket in any active status resets its timer.

## Dispatch Pipeline (backlog-dispatch)

A Rust binary at `dispatch/` that manages a 3-stage pipeline for each ticket: **implement → review → test**.

### Pipeline Stages

| Stage | Agent Role | Pulls From | On Success | On Rejection | Tool Permissions |
|-------|-----------|-----------|------------|--------------|-----------------|
| Implement | Implementer | `open`/`todo` | → `to_review` | comment + `todo` | Edit, Write, Read, Bash, Glob, Grep + backlog + remember |
| Review | Reviewer | `to_review` | → `to_test` | comment + `todo` | Read, Bash, Glob, Grep + backlog + remember (NO Edit/Write) |
| Test | Tester | `to_test` | → `done` | comment + `todo` | Read, Bash, Glob, Grep + backlog + remember (NO Edit/Write) |

### How it works

1. When `backlog_submit` or `backlog_report` creates a ticket, the MCP server spawns `backlog-dispatch <ticket-id>` in the background (fire-and-forget).
2. The binary reads the ticket status and spawns the appropriate agent role for the current stage.
3. Each agent gets the full ticket (including all comments from prior stages) injected into its prompt, along with role-specific instructions.
4. After each agent exits, dispatch re-reads the ticket status and spawns the next stage's agent — looping until `done`/`closed` or max 10 iterations.
5. If an agent is active (status is `in_progress`/`under_review`/`testing`), dispatch waits for the TTL to revert it before retrying.
6. Rejection (reviewer/tester sets status to `todo` with comments) loops back to the implementer.

### Setup

```bash
# Build and install
cd dispatch && cargo build --release
cp target/release/backlog-dispatch ~/.local/bin/

# Register services with workdir so dispatch knows where to launch agents
backlog_register(name="my-service", description="...", workdir="/absolute/path/to/repo")
```

### CLI

```bash
backlog-dispatch <ticket-id>        # Run the pipeline for a ticket
backlog-dispatch --dump <ticket-id> # Print ticket data (with comments) to stdout
```

If `backlog-dispatch` is not on PATH or the service has no `workdir`, dispatch is silently skipped.

## Access Control

Two MCP server entries are configured in `~/.claude/settings.json`:
- **`backlog`** — full mode, all 6 tools. Use for orchestrator agents.
- **`backlog-report`** — report-only mode, just `backlog_report`. Use for sub-agents.

To restrict a sub-agent to report-only, give it access to only the `backlog-report` MCP server.

## Database

SQLite at `~/.local/share/backlog/backlog.db`. Uses WAL mode for concurrent reads.
