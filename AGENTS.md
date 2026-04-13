# AGENTS.md — Backlog Development Guide

## Mandatory Reading

Before making any changes, read:
1. `CLAUDE.md` in this directory — architecture, tool reference, state machine, dispatch pipeline
2. `server.py` — the entire MCP server is one file; understand the tool you are modifying and its callers
3. `test_backlog.py` — see how tests are structured before adding new ones

## Commands

```bash
# Run the MCP server (full mode — all 9 tools)
uv run --script server.py

# Run the MCP server (report-only — just backlog_report)
uv run --script server.py --report-only

# Run the test suite (uses /tmp/backlog_test.db, safe to run anytime)
uv run test_backlog.py

# Build the dispatch binary
cd dispatch && cargo build --release

# Build dispatch in debug mode (faster compilation)
cd dispatch && cargo build

# Run dispatch for a specific ticket (must be on PATH or use full path)
./dispatch/target/release/backlog-dispatch <ticket-id>

# Dump ticket data without running the pipeline
./dispatch/target/release/backlog-dispatch --dump <ticket-id>
```

## Testing Requirements

- Run `uv run test_backlog.py` before declaring any change complete
- Tests use `/tmp/backlog_test.db` — the real DB at `~/.local/share/backlog/backlog.db` is never touched
- Every new MCP tool must have corresponding test cases in `test_backlog.py`
- Every new ticket field or status transition must be tested
- Tests import `server.py` directly and call the async tool functions — no MCP protocol involved

## Project Structure

```
server.py          Python MCP server (single file, all tools + DB logic)
test_backlog.py    Functional test suite
dispatch/          Rust crate (backlog-dispatch binary)
  Cargo.toml       Dependencies: rusqlite (bundled)
  src/main.rs      Pipeline orchestrator + prompt builder
```

- **Python side**: all server logic stays in `server.py`. Do not split into modules.
- **Rust side**: the dispatch binary only reads the DB. It never writes — all mutations go through MCP tools called by the spawned agents.
- **No shared code** between Python and Rust. They communicate only through the SQLite database.

## Code Style

### Python (server.py)
- All tool functions return `json.dumps({"ok": True/False, ...})` strings
- DB connections: always `db = await get_db()` in try/finally with `await db.close()`
- Validate inputs against `VALID_TYPES`, `VALID_SEVERITIES`, `VALID_STATUSES` before any DB write
- Use `now_iso()` for all timestamps
- Follow existing patterns — look at nearby tools for structure

### Rust (dispatch/)
- Read-only DB access via rusqlite with `OpenFlags::SQLITE_OPEN_READ_ONLY`
- `eprintln!` for all logging (goes to dispatch log files)
- Follow the existing Role enum pattern when adding roles or modifying prompts

## Boundaries

### Always
- Run `uv run test_backlog.py` after changes
- Store all data under `~/.local/share/backlog/`
- Return JSON with `ok` field from every tool function
- Test blocked-by cycle detection when modifying the blocked_by system
- Check TTL behavior when modifying active status transitions

### Ask First
- Adding new ticket statuses (affects the state machine, TTL system, and dispatch pipeline)
- Adding new MCP tools (affects both server modes and MCP client configurations)
- Changing the dispatch pipeline stages or role permissions
- Modifying the database schema (requires migration logic in `get_db()`)

### Never
- Split `server.py` into multiple files
- Write to the DB from the Rust dispatch binary
- Use environment variables for configuration (hardcode `~/.local/share/` convention)
- Store data files next to source code
- Remove or weaken input validation
- Skip the try/finally pattern for DB connections
