# Skill: Debug the Dispatch Pipeline

## When to Use

When the dispatch pipeline is not working as expected — tickets are not progressing, agents are not being spawned, or status transitions are not happening.

## Diagnostic Steps

### 1. Check if dispatch is available

```bash
which backlog-dispatch
```

If not found, dispatch is silently skipped. Build and install it:

```bash
cd dispatch && cargo build --release
cp target/release/backlog-dispatch ~/.local/bin/
```

### 2. Check dispatch logs

Logs are at `~/.local/share/backlog/logs/`. Two types:
- `dispatch-<ticket-id>.log` — from the MCP server's `_try_dispatch()` spawn
- `ticket-<ticket-id>.log` — from dispatch itself (agent stdout/stderr)

```bash
ls ~/.local/share/backlog/logs/
cat ~/.local/share/backlog/logs/dispatch-<id>.log
cat ~/.local/share/backlog/logs/ticket-<id>.log
```

### 3. Check the ticket state

```bash
./dispatch/target/release/backlog-dispatch --dump <ticket-id>
```

This prints the ticket data with all comments. Look for:
- Is the status one that dispatch handles? (open, todo, to_review, to_test)
- If it is in an active status (in_progress, under_review, testing), is the TTL expired?
- Is the service's `workdir` set and pointing to a valid directory?

### 4. Run dispatch manually

```bash
./dispatch/target/release/backlog-dispatch <ticket-id>
```

This runs in the foreground with stderr output showing each pipeline step:
- `spawning <role> agent in <workdir>` — agent is being launched
- `ticket #N status: <status>` — current status at each loop iteration
- `waiting for TTL revert` — ticket is in active status, dispatch is polling
- `pipeline complete` — ticket reached done/closed
- `reached max iterations` — hit the 10-iteration limit

## Common Issues

### Ticket stuck in active status

**Symptom**: Ticket shows `in_progress`, `under_review`, or `testing` but no agent is working on it.

**Cause**: An agent crashed or was killed before updating the status.

**Fix**: Wait for the 15-minute TTL to expire (checked on next `get_db()` call), or manually reset:
- Use `backlog_update(ticket_id=N, status="todo")` to send back to implementer
- Use `backlog_update(ticket_id=N, status="to_review")` to send to reviewer
- Use `backlog_update(ticket_id=N, status="to_test")` to send to tester

### Dispatch exits immediately

**Symptom**: Dispatch log shows error and exits.

Check for:
- `service has no workdir` — register the service with a `workdir` parameter
- `workdir does not exist` — the path in the service record is wrong
- `ticket not found` — wrong ticket ID

### Agent spawns but does nothing useful

**Symptom**: Dispatch log shows agent launched and exited, but ticket status did not change.

**Cause**: The agent failed to call `backlog_update`. Check the agent log at `~/.local/share/backlog/logs/ticket-<id>.log` for errors.

Common agent issues:
- MCP server not configured in the agent's environment
- Agent hit a tool permission error (wrong allowed-tools for the role)
- Agent prompt was too long or confusing

### Pipeline loops endlessly

**Symptom**: Dispatch hits max iterations (10) without reaching `done`.

**Cause**: Reviewer or tester keeps rejecting, sending the ticket back to `todo` repeatedly.

**Fix**: Read the comments to understand why rejection is happening. The rejection comments explain what needs to change. You may need to manually intervene on the ticket.

### TTL revert happens while agent is working

**Symptom**: Agent is actively working but ticket reverts to queue status.

**Cause**: Agent did not comment within 15 minutes.

**Fix**: Agents should add comments periodically to reset the TTL. The dispatch prompt instructs agents to do this, but long-running tasks may exceed the window. Consider adding intermediate `backlog_comment` calls in the agent's workflow.

## Key Constants (dispatch/src/main.rs)

- `MAX_PIPELINE_ITERATIONS`: 10 (max agent spawns per ticket)
- `MAX_ACTIVE_WAITS`: 40 (max 30s polls while waiting for TTL revert = 20 min)
- `SETTLE_DELAY`: 5 seconds (pause after agent exits before re-reading status)
- `STALE_CHECK_DELAY`: 30 seconds (poll interval when waiting for active status to clear)

## Key Constants (server.py)

- `ACTIVE_TTL`: 15 minutes
- `POLL_INTERVAL`: 5 seconds (for wait=True on pull/list)
- `DEFAULT_WAIT_TIMEOUT`: 300 seconds (5 min)
