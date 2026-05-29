# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "mcp[cli]>=1.0.0",
#     "aiosqlite>=0.20.0",
# ]
# ///
"""
Backlog MCP Server — inter-agent ticket system.

Tools:
  backlog_register  - Register a service/team in the system
  backlog_search    - Search for services to route tickets
  backlog_submit    - Submit a ticket to a specific service
  backlog_report    - One-shot report tool (search + submit combined, for sub-agents)

Run with all tools (for orchestrator agents):
  uv run --script server.py

Run in report-only mode (for sub-agents / dogfooding):
  uv run --script server.py --report-only
"""

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import aiosqlite
from mcp.server.fastmcp import FastMCP

log = logging.getLogger("backlog")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DATA_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "backlog")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "backlog.db")

# ---------------------------------------------------------------------------
# Parse args to decide which tools to expose
# ---------------------------------------------------------------------------

parser = argparse.ArgumentParser()
parser.add_argument(
    "--report-only",
    action="store_true",
    help="Only expose the backlog_report tool (for sub-agents)",
)
args, _unknown = parser.parse_known_args()

mcp = FastMCP("backlog")

# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

VALID_TYPES = ("bug", "feature", "task", "improvement", "question", "triage")
VALID_SEVERITIES = ("low", "medium", "high", "critical")
VALID_STATUSES = ("open", "todo", "in_progress", "to_review", "under_review", "to_test", "testing", "to_audit", "auditing", "done", "closed", "needs_input")
VALID_REQUESTERS = ("user", "service", "qa")

ACTIVE_TTL = timedelta(minutes=15)
# Active statuses and what they revert to when TTL expires
ACTIVE_STATUS_REVERT = {
    "in_progress":  "todo",
    "under_review": "to_review",
    "testing":      "to_test",
    "auditing":     "to_audit",
}

# Enforce the pipeline state machine — only these transitions are allowed.
# open→done is the staleness-check shortcut (triage finds it already fixed).
# Any active status can go to needs_input (agent requests user input).
# needs_input→todo returns the ticket to the queue after user responds.
VALID_TRANSITIONS = {
    "open":         ("todo", "done", "needs_input"),
    "todo":         ("in_progress", "open", "needs_input"),
    "in_progress":  ("to_review", "todo", "needs_input"),
    "to_review":    ("under_review", "needs_input"),
    "under_review": ("to_test", "todo", "needs_input"),
    "to_test":      ("testing", "needs_input"),
    "testing":      ("done", "to_audit", "todo", "needs_input"),
    "to_audit":     ("auditing", "needs_input"),
    "auditing":     ("done", "todo", "needs_input"),
    "done":         ("closed",),
    "closed":       (),
    "needs_input":  ("todo",),
}
DEFAULT_WAIT_TIMEOUT = 300  # 5 minutes
POLL_INTERVAL = 5  # seconds between checks when waiting


async def get_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA foreign_keys=ON")
    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS services (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            name             TEXT    NOT NULL UNIQUE,
            description      TEXT    NOT NULL DEFAULT '',
            owner            TEXT    NOT NULL DEFAULT '',
            tags             TEXT    NOT NULL DEFAULT '[]',
            workdir          TEXT    NOT NULL DEFAULT '',
            dispatch_enabled INTEGER NOT NULL DEFAULT 1,
            max_concurrency  INTEGER NOT NULL DEFAULT 1,
            created_at       TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tickets (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            service_id  INTEGER NOT NULL REFERENCES services(id),
            title       TEXT    NOT NULL,
            body        TEXT    NOT NULL DEFAULT '',
            "type"      TEXT    NOT NULL DEFAULT 'triage',
            severity    TEXT    NOT NULL DEFAULT 'medium',
            status      TEXT    NOT NULL DEFAULT 'open',
            reporter    TEXT    NOT NULL DEFAULT '',
            requester   TEXT    NOT NULL DEFAULT 'user',
            assignee    TEXT    NOT NULL DEFAULT '',
            context     TEXT    NOT NULL DEFAULT '',
            blocked_by  INTEGER NOT NULL DEFAULT 0,
            commit_hash TEXT    NOT NULL DEFAULT '',
            source_hash TEXT    NOT NULL DEFAULT '',
            created_at  TEXT    NOT NULL,
            updated_at  TEXT    NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_tickets_service  ON tickets(service_id);
        CREATE INDEX IF NOT EXISTS idx_tickets_status   ON tickets(status);
        CREATE INDEX IF NOT EXISTS idx_tickets_type     ON tickets("type");
        CREATE INDEX IF NOT EXISTS idx_tickets_severity ON tickets(severity);

        CREATE TABLE IF NOT EXISTS comments (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id   INTEGER NOT NULL REFERENCES tickets(id),
            author      TEXT    NOT NULL DEFAULT '',
            body        TEXT    NOT NULL,
            created_at  TEXT    NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_comments_ticket ON comments(ticket_id);

        CREATE TABLE IF NOT EXISTS user_requests (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id   INTEGER NOT NULL REFERENCES tickets(id),
            reason      TEXT    NOT NULL DEFAULT '',
            form_schema TEXT    NOT NULL DEFAULT '[]',
            response    TEXT    NOT NULL DEFAULT '',
            status      TEXT    NOT NULL DEFAULT 'pending',
            created_at  TEXT    NOT NULL,
            answered_at TEXT    NOT NULL DEFAULT ''
        );

        CREATE INDEX IF NOT EXISTS idx_user_requests_ticket ON user_requests(ticket_id);
        CREATE INDEX IF NOT EXISTS idx_user_requests_status ON user_requests(status);
        """
    )
    # Migrate existing DBs: add columns that may not exist yet
    for col, default in [('"type"', "triage"), ("assignee", ""), ("in_progress_since", "")]:
        try:
            await db.execute(f"ALTER TABLE tickets ADD COLUMN {col} TEXT NOT NULL DEFAULT '{default}'")
            await db.commit()
        except Exception:
            pass  # column already exists
    try:
        await db.execute("ALTER TABLE tickets ADD COLUMN blocked_by INTEGER NOT NULL DEFAULT 0")
        await db.commit()
    except Exception:
        pass
    try:
        await db.execute("ALTER TABLE tickets ADD COLUMN commit_hash TEXT NOT NULL DEFAULT ''")
        await db.commit()
    except Exception:
        pass
    try:
        await db.execute("ALTER TABLE tickets ADD COLUMN source_hash TEXT NOT NULL DEFAULT ''")
        await db.commit()
    except Exception:
        pass
    try:
        await db.execute("ALTER TABLE tickets ADD COLUMN requester TEXT NOT NULL DEFAULT 'user'")
        await db.commit()
    except Exception:
        pass
    try:
        await db.execute("ALTER TABLE services ADD COLUMN workdir TEXT NOT NULL DEFAULT ''")
        await db.commit()
    except Exception:
        pass
    try:
        await db.execute("ALTER TABLE services ADD COLUMN dispatch_enabled INTEGER NOT NULL DEFAULT 1")
        await db.commit()
    except Exception:
        pass
    try:
        await db.execute("ALTER TABLE services ADD COLUMN max_concurrency INTEGER NOT NULL DEFAULT 1")
        await db.commit()
    except Exception:
        pass

    # Expire stale active tickets back to their queue status
    cutoff = (datetime.now(timezone.utc) - ACTIVE_TTL).isoformat()
    ts = now_iso()
    for active_status, revert_status in ACTIVE_STATUS_REVERT.items():
        await db.execute(
            """
            UPDATE tickets
            SET status = ?, in_progress_since = '', updated_at = ?
            WHERE status = ?
              AND in_progress_since != ''
              AND in_progress_since < ?
            """,
            (revert_status, ts, active_status, cutoff),
        )
    await db.commit()
    return db


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def row_to_dict(row: aiosqlite.Row) -> dict:
    return dict(row)


async def _check_cycle(db: aiosqlite.Connection, ticket_id: int, blocked_by: int) -> str | None:
    """Walk the blocked_by chain from `blocked_by` to see if it leads back to `ticket_id`.

    Returns an error string describing the cycle, or None if no cycle.
    """
    seen = [ticket_id]
    current = blocked_by
    while current:
        if current == ticket_id:
            return f"Circular dependency: {' -> '.join(str(x) for x in seen)} -> {current}"
        seen.append(current)
        cursor = await db.execute("SELECT blocked_by FROM tickets WHERE id = ?", (current,))
        row = await cursor.fetchone()
        if not row:
            break
        current = row["blocked_by"]
    return None


def _is_git_repo(path: str) -> bool:
    """Check whether a directory is inside a git repository."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False


def _resolve_source_hash(workdir: str) -> str:
    """Get the current HEAD commit hash for a service's git repo.

    Returns empty string on failure (e.g. repo has no commits yet).
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Tools — admin / orchestrator
# ---------------------------------------------------------------------------

if not args.report_only:

    @mcp.tool()
    async def backlog_register(
        name: str,
        description: str,
        workdir: str,
        owner: str = "",
        tags: list[str] | None = None,
        max_concurrency: int = 1,
    ) -> str:
        """Register a service or team in the backlog system.

        Before registering, use backlog_search to check if the service already
        exists. Duplicate registrations for the same project will cause tickets
        to be filed against the wrong service. Uses ON CONFLICT(name) DO UPDATE,
        so re-registering with the same name updates the existing entry.

        Args:
            name: Unique service name (e.g. "auth-service", "payment-api")
            description: What this service does — used for search matching
            workdir: Absolute path to the service's working directory — must be inside a git repository
            owner: Who owns this service (person, team, or agent name)
            tags: Optional list of tags for categorization
            max_concurrency: Max dispatch agents running simultaneously for this service (default: 1)
        """
        workdir = os.path.realpath(workdir)
        if not os.path.isdir(workdir):
            return json.dumps({"ok": False, "error": f"workdir does not exist or is not a directory: {workdir}"})
        if not _is_git_repo(workdir):
            return json.dumps({"ok": False, "error": f"workdir is not inside a git repository: {workdir}. A service must be backed by a git repo to be registered."})
        if max_concurrency < 1:
            return json.dumps({"ok": False, "error": "max_concurrency must be at least 1"})
        db = await get_db()
        try:
            # Check if another service already uses this workdir
            cursor = await db.execute(
                "SELECT id, name FROM services WHERE workdir = ? AND name != ?",
                (workdir, name),
            )
            existing = await cursor.fetchone()
            if existing:
                return json.dumps({
                    "ok": False,
                    "error": f"Registration failed: service '{existing['name']}' (id: {existing['id']}) is already registered for {workdir}",
                })

            ts = now_iso()
            await db.execute(
                """
                INSERT INTO services (name, description, owner, tags, workdir, max_concurrency, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    description     = excluded.description,
                    owner           = excluded.owner,
                    tags            = excluded.tags,
                    workdir         = excluded.workdir,
                    max_concurrency = excluded.max_concurrency
                """,
                (name, description, owner, json.dumps(tags or []), workdir, max_concurrency, ts),
            )
            await db.commit()

            cursor = await db.execute(
                "SELECT * FROM services WHERE name = ?", (name,)
            )
            row = await cursor.fetchone()
            return json.dumps(
                {"ok": True, "service": row_to_dict(row)}, indent=2, default=str
            )
        finally:
            await db.close()

    @mcp.tool()
    async def backlog_search(
        query: str,
        include_tickets: bool = False,
        skip: int = 0,
        take: int = 10,
    ) -> str:
        """Search for services registered in the backlog system.

        Use this to find the right service before submitting a ticket.

        Args:
            query: Search term — matched against service name, description, owner, and tags
            include_tickets: If true, also return open tickets for each matched service (limited by take)
            skip: Number of results to skip (default: 0)
            take: Max number of results to return (default: 10)
        """
        take = min(max(take, 1), 100)
        skip = max(skip, 0)
        db = await get_db()
        try:
            like = f"%{query}%"
            count_cursor = await db.execute(
                """
                SELECT COUNT(*) FROM services
                WHERE name LIKE ? OR description LIKE ? OR owner LIKE ? OR tags LIKE ?
                """,
                (like, like, like, like),
            )
            total = (await count_cursor.fetchone())[0]

            cursor = await db.execute(
                """
                SELECT * FROM services
                WHERE name LIKE ? OR description LIKE ? OR owner LIKE ? OR tags LIKE ?
                ORDER BY name
                LIMIT ? OFFSET ?
                """,
                (like, like, like, like, take, skip),
            )
            services = [row_to_dict(r) for r in await cursor.fetchall()]

            if include_tickets:
                for svc in services:
                    tc = await db.execute(
                        "SELECT * FROM tickets WHERE service_id = ? AND status IN ('open', 'todo') ORDER BY created_at DESC LIMIT ?",
                        (svc["id"], take),
                    )
                    svc["open_tickets"] = [row_to_dict(r) for r in await tc.fetchall()]

            return json.dumps({"ok": True, "results": services, "total": total, "skip": skip, "take": take}, indent=2, default=str)
        finally:
            await db.close()

    @mcp.tool()
    async def backlog_submit(
        service_id: int,
        title: str,
        body: str = "",
        type: str = "triage",
        severity: str = "medium",
        status: str = "open",
        reporter: str = "",
        requester: str = "user",
        assignee: str = "",
        blocked_by: int = 0,
        context: str = "",
        commit_hash: str = "",
    ) -> str:
        """Submit a ticket to a specific service by ID.

        Use backlog_search first to find the right service_id. Verify the
        returned service matches the project you intend — submitting against
        the wrong service_id will misroute the ticket.

        Args:
            service_id: The ID of the service to file the ticket against
            title: Short summary of the issue
            body: Detailed description of the issue
            type: Ticket type — one of: bug, feature, task, improvement, question, triage (default: triage)
            severity: One of: low, medium, high, critical (default: medium)
            status: Initial status — one of: open, todo, in_progress, done, closed (default: open)
            reporter: Who is reporting this (agent name, user, etc.)
            requester: Who requested the fix — one of: user, service, qa (default: user). Use 'service' when an agent working on another service files the ticket, 'qa' for tester agents.
            assignee: Who should work on this (agent name, user, etc.)
            blocked_by: Ticket ID that must be completed before this one can be worked on (0 = not blocked)
            context: Additional context — e.g. error messages, stack traces, reproduction steps
            commit_hash: Git commit hash — required when status is 'closed'
        """
        if type not in VALID_TYPES:
            return json.dumps({"ok": False, "error": f"type must be one of: {', '.join(VALID_TYPES)}"})
        if severity not in VALID_SEVERITIES:
            return json.dumps({"ok": False, "error": f"severity must be one of: {', '.join(VALID_SEVERITIES)}"})
        if status not in VALID_STATUSES:
            return json.dumps({"ok": False, "error": f"status must be one of: {', '.join(VALID_STATUSES)}"})
        if requester not in VALID_REQUESTERS:
            return json.dumps({"ok": False, "error": f"requester must be one of: {', '.join(VALID_REQUESTERS)}"})
        if status == "closed" and not commit_hash:
            return json.dumps({"ok": False, "error": "commit_hash is required when closing a ticket"})

        db = await get_db()
        try:
            cursor = await db.execute(
                "SELECT * FROM services WHERE id = ?", (service_id,)
            )
            svc = await cursor.fetchone()
            if not svc:
                return json.dumps({"ok": False, "error": f"No service with id={service_id}"})

            if blocked_by:
                cursor = await db.execute("SELECT id FROM tickets WHERE id = ?", (blocked_by,))
                if not await cursor.fetchone():
                    return json.dumps({"ok": False, "error": f"blocked_by ticket #{blocked_by} does not exist"})

            ts = now_iso()
            ip_since = ts if status in ACTIVE_STATUS_REVERT else ""
            source_hash = _resolve_source_hash(svc["workdir"])
            cursor = await db.execute(
                """
                INSERT INTO tickets (service_id, title, body, "type", severity, status, reporter, requester, assignee, blocked_by, context, commit_hash, source_hash, in_progress_since, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (service_id, title, body, type, severity, status, reporter, requester, assignee, blocked_by, context, commit_hash, source_hash, ip_since, ts, ts),
            )
            await db.commit()
            ticket_id = cursor.lastrowid

            tc = await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
            ticket = row_to_dict(await tc.fetchone())

            return json.dumps(
                {
                    "ok": True,
                    "ticket": ticket,
                    "service": row_to_dict(svc),
                    "message": f"Ticket #{ticket_id} created against {svc['name']}",
                },
                indent=2,
                default=str,
            )
        finally:
            await db.close()

    async def _pull_one(
        db: aiosqlite.Connection,
        service_name: str | None,
        type: str | None,
        severity: str | None,
        assignee: str | None,
    ) -> dict | None:
        """Query for the single best ticket. Returns dict or None."""
        conditions = [
            "t.status IN ('open', 'todo')",
            "(t.blocked_by = 0 OR EXISTS (SELECT 1 FROM tickets b WHERE b.id = t.blocked_by AND b.status IN ('done', 'closed')))",
        ]
        params: list = []

        if service_name:
            conditions.append("s.name = ?")
            params.append(service_name)
        if type:
            conditions.append('t."type" = ?')
            params.append(type)
        if severity:
            conditions.append("t.severity = ?")
            params.append(severity)
        if assignee:
            conditions.append("t.assignee = ?")
            params.append(assignee)

        where = f"WHERE {' AND '.join(conditions)}"

        cursor = await db.execute(
            f"""
            SELECT t.*, s.name as service_name, s.owner as service_owner,
                   (SELECT COUNT(*) FROM comments c WHERE c.ticket_id = t.id) as comment_count
            FROM tickets t
            JOIN services s ON t.service_id = s.id
            {where}
            ORDER BY
                CASE t.severity
                    WHEN 'critical' THEN 0
                    WHEN 'high' THEN 1
                    WHEN 'medium' THEN 2
                    WHEN 'low' THEN 3
                END ASC,
                t.created_at ASC
            LIMIT 1
            """,
            params,
        )
        row = await cursor.fetchone()
        return row_to_dict(row) if row else None

    @mcp.tool()
    async def backlog_pull(
        service_name: str | None = None,
        type: str | None = None,
        severity: str | None = None,
        assignee: str | None = None,
        wait: bool = False,
        wait_timeout: int = DEFAULT_WAIT_TIMEOUT,
    ) -> str:
        """Pull the next ticket to work on.

        Returns a single ticket: the highest-severity, oldest ticket that is
        ready to be worked on (status is open or todo, not blocked).

        All filter parameters are optional — use them to narrow the pool.
        Set wait=True to block until a matching ticket appears (useful for
        worker agents polling a queue).

        Args:
            service_name: Only consider tickets for this service
            type: Only consider this ticket type: bug, feature, task, improvement, question, triage
            severity: Only consider this severity: low, medium, high, critical
            assignee: Only consider tickets assigned to this agent/user
            wait: If true, block until a ticket is available or timeout is reached (default: false)
            wait_timeout: Max seconds to wait when wait=True (default: 300 = 5 minutes)
        """
        if type and type not in VALID_TYPES:
            return json.dumps({"ok": False, "error": f"type must be one of: {', '.join(VALID_TYPES)}"})
        if severity and severity not in VALID_SEVERITIES:
            return json.dumps({"ok": False, "error": f"severity must be one of: {', '.join(VALID_SEVERITIES)}"})

        deadline = datetime.now(timezone.utc) + timedelta(seconds=wait_timeout) if wait else None

        while True:
            db = await get_db()
            try:
                ticket = await _pull_one(db, service_name, type, severity, assignee)
            finally:
                await db.close()

            if ticket:
                return json.dumps({"ok": True, "ticket": ticket}, indent=2, default=str)

            if not wait or datetime.now(timezone.utc) >= deadline:
                return json.dumps({"ok": True, "ticket": None, "message": "No tickets available"})

            await asyncio.sleep(POLL_INTERVAL)

    async def _list_tickets(
        db: aiosqlite.Connection,
        service_name: str | None,
        status: str | None,
        type: str | None,
        severity: str | None,
        assignee: str | None,
        skip: int,
        take: int,
    ) -> dict:
        """Run the list query and return the result dict."""
        conditions: list[str] = []
        params: list = []

        if service_name:
            conditions.append("s.name = ?")
            params.append(service_name)
        if status:
            conditions.append("t.status = ?")
            params.append(status)
        if type:
            conditions.append('t."type" = ?')
            params.append(type)
        if severity:
            conditions.append("t.severity = ?")
            params.append(severity)
        if assignee:
            conditions.append("t.assignee = ?")
            params.append(assignee)

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        count_cursor = await db.execute(
            f"SELECT COUNT(*) FROM tickets t JOIN services s ON t.service_id = s.id {where}",
            params,
        )
        total = (await count_cursor.fetchone())[0]

        query_params = params + [take, skip]

        cursor = await db.execute(
            f"""
            SELECT t.id, t.title, t."type", t.severity, t.status, t.assignee, t.blocked_by,
                   s.name as service_name,
                   (SELECT COUNT(*) FROM comments c WHERE c.ticket_id = t.id) as comment_count
            FROM tickets t
            JOIN services s ON t.service_id = s.id
            {where}
            ORDER BY
                CASE t.severity
                    WHEN 'critical' THEN 0
                    WHEN 'high' THEN 1
                    WHEN 'medium' THEN 2
                    WHEN 'low' THEN 3
                END ASC,
                t.created_at ASC
            LIMIT ? OFFSET ?
            """,
            query_params,
        )
        tickets = [row_to_dict(r) for r in await cursor.fetchall()]

        return {
            "ok": True,
            "tickets": tickets,
            "skip": skip,
            "take": take,
            "total": total,
        }

    @mcp.tool()
    async def backlog_list(
        service_name: str | None = None,
        status: str | None = None,
        type: str | None = None,
        severity: str | None = None,
        assignee: str | None = None,
        skip: int = 0,
        take: int = 10,
        wait: bool = False,
        wait_timeout: int = DEFAULT_WAIT_TIMEOUT,
    ) -> str:
        """Get a paginated list of ticket IDs and titles.

        Use this to browse the backlog. Use backlog_pull to get the next
        ticket to work on. Set wait=True to block until at least one
        matching ticket exists.

        Args:
            service_name: Filter by service name
            status: Filter by status: open, todo, in_progress, done, closed
            type: Filter by ticket type: bug, feature, task, improvement, question, triage
            severity: Filter by severity: low, medium, high, critical
            assignee: Filter by assignee (exact match)
            skip: Number of results to skip (default: 0)
            take: Max number of results to return (default: 10, max: 100)
            wait: If true, block until at least one matching ticket exists or timeout is reached (default: false)
            wait_timeout: Max seconds to wait when wait=True (default: 300 = 5 minutes)
        """
        if status and status not in VALID_STATUSES:
            return json.dumps({"ok": False, "error": f"status must be one of: {', '.join(VALID_STATUSES)}"})
        if type and type not in VALID_TYPES:
            return json.dumps({"ok": False, "error": f"type must be one of: {', '.join(VALID_TYPES)}"})
        if severity and severity not in VALID_SEVERITIES:
            return json.dumps({"ok": False, "error": f"severity must be one of: {', '.join(VALID_SEVERITIES)}"})
        take = min(max(take, 1), 100)
        skip = max(skip, 0)

        deadline = datetime.now(timezone.utc) + timedelta(seconds=wait_timeout) if wait else None

        while True:
            db = await get_db()
            try:
                result = await _list_tickets(db, service_name, status, type, severity, assignee, skip, take)
            finally:
                await db.close()

            if result["total"] > 0 or not wait or datetime.now(timezone.utc) >= deadline:
                return json.dumps(result, indent=2, default=str)

            await asyncio.sleep(POLL_INTERVAL)

    @mcp.tool()
    async def backlog_update(
        ticket_id: int,
        status: str | None = None,
        type: str | None = None,
        severity: str | None = None,
        requester: str | None = None,
        assignee: str | None = None,
        blocked_by: int | None = None,
        title: str | None = None,
        body: str | None = None,
        commit_hash: str | None = None,
        force: bool = False,
    ) -> str:
        """Update any field on a ticket.

        Status transitions are enforced by the pipeline state machine.
        Invalid transitions (e.g. in_progress -> done) will be rejected.

        Args:
            ticket_id: The ticket to update
            status: New status — must be a valid transition from the current status
            type: New type: bug, feature, task, improvement, question, triage
            severity: New severity: low, medium, high, critical
            requester: Who requested the fix: user, service, qa
            assignee: New assignee (agent name, user, etc.)
            blocked_by: Ticket ID that blocks this one (0 to clear). Circular dependencies are rejected.
            title: Replace the ticket title
            body: Append to existing body (adds a timestamped --- separator)
            commit_hash: Git commit hash — required when setting status to 'closed'
        """
        db = await get_db()
        try:
            cursor = await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
            ticket = await cursor.fetchone()
            if not ticket:
                return json.dumps({"ok": False, "error": f"No ticket with id={ticket_id}"})

            updates = []
            params = []

            if status:
                if status not in VALID_STATUSES:
                    return json.dumps({"ok": False, "error": f"status must be one of: {', '.join(VALID_STATUSES)}"})
                current = ticket["status"]
                allowed = VALID_TRANSITIONS.get(current, ())
                if not force and status != current and status not in allowed:
                    return json.dumps({"ok": False, "error": f"Invalid transition: '{current}' -> '{status}'. Allowed: {', '.join(allowed) or 'none'}"})
                if status == "closed" and not commit_hash and not ticket["commit_hash"]:
                    return json.dumps({"ok": False, "error": "commit_hash is required when closing a ticket"})
                if status == "closed" and commit_hash is not None and not commit_hash.strip():
                    return json.dumps({"ok": False, "error": "commit_hash cannot be empty when closing a ticket"})
                updates.append("status = ?")
                params.append(status)
                if status in ACTIVE_STATUS_REVERT:
                    updates.append("in_progress_since = ?")
                    params.append(now_iso())
                else:
                    updates.append("in_progress_since = ?")
                    params.append("")

            if type:
                if type not in VALID_TYPES:
                    return json.dumps({"ok": False, "error": f"type must be one of: {', '.join(VALID_TYPES)}"})
                updates.append('"type" = ?')
                params.append(type)

            if severity:
                if severity not in VALID_SEVERITIES:
                    return json.dumps({"ok": False, "error": f"severity must be one of: {', '.join(VALID_SEVERITIES)}"})
                updates.append("severity = ?")
                params.append(severity)

            if requester:
                if requester not in VALID_REQUESTERS:
                    return json.dumps({"ok": False, "error": f"requester must be one of: {', '.join(VALID_REQUESTERS)}"})
                updates.append("requester = ?")
                params.append(requester)

            if assignee is not None:
                updates.append("assignee = ?")
                params.append(assignee)

            if blocked_by is not None:
                if blocked_by:
                    blocker = await db.execute("SELECT id FROM tickets WHERE id = ?", (blocked_by,))
                    if not await blocker.fetchone():
                        return json.dumps({"ok": False, "error": f"blocked_by ticket #{blocked_by} does not exist"})
                    if blocked_by == ticket_id:
                        return json.dumps({"ok": False, "error": "A ticket cannot block itself"})
                    cycle = await _check_cycle(db, ticket_id, blocked_by)
                    if cycle:
                        return json.dumps({"ok": False, "error": cycle})
                updates.append("blocked_by = ?")
                params.append(blocked_by)

            if title:
                updates.append("title = ?")
                params.append(title)

            if body:
                new_body = ticket["body"] + f"\n\n---\n{now_iso()}\n{body}" if ticket["body"] else body
                updates.append("body = ?")
                params.append(new_body)

            if commit_hash is not None:
                if ticket["status"] == "closed" and not commit_hash.strip():
                    return json.dumps({"ok": False, "error": "commit_hash cannot be cleared on a closed ticket"})
                updates.append("commit_hash = ?")
                params.append(commit_hash.strip())

            if not updates:
                return json.dumps({"ok": False, "error": "Nothing to update — provide at least one field to change"})

            updates.append("updated_at = ?")
            params.append(now_iso())
            params.append(ticket_id)

            await db.execute(
                f"UPDATE tickets SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            await db.commit()

            cursor = await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
            updated = row_to_dict(await cursor.fetchone())
            return json.dumps({"ok": True, "ticket": updated}, indent=2, default=str)
        finally:
            await db.close()

    @mcp.tool()
    async def backlog_comment(
        ticket_id: int,
        body: str,
        author: str = "",
    ) -> str:
        """Add a comment to a ticket.

        If the ticket is in_progress, this resets its TTL (the 15-minute timer
        before it gets reverted to todo).

        Args:
            ticket_id: The ticket to comment on
            body: The comment text
            author: Who is commenting (agent name, user, etc.)
        """
        db = await get_db()
        try:
            cursor = await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
            ticket = await cursor.fetchone()
            if not ticket:
                return json.dumps({"ok": False, "error": f"No ticket with id={ticket_id}"})

            ts = now_iso()
            await db.execute(
                "INSERT INTO comments (ticket_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                (ticket_id, author, body, ts),
            )

            # Reset TTL if ticket is in_progress
            if ticket["status"] in ACTIVE_STATUS_REVERT:
                await db.execute(
                    "UPDATE tickets SET in_progress_since = ?, updated_at = ? WHERE id = ?",
                    (ts, ts, ticket_id),
                )

            await db.commit()

            # Return the new comment and current ticket state
            count_cursor = await db.execute(
                "SELECT COUNT(*) FROM comments WHERE ticket_id = ?", (ticket_id,),
            )
            total_comments = (await count_cursor.fetchone())[0]
            cursor = await db.execute(
                "SELECT * FROM comments WHERE ticket_id = ? ORDER BY created_at DESC LIMIT 1",
                (ticket_id,),
            )
            new_comment = row_to_dict(await cursor.fetchone())
            cursor = await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
            updated_ticket = row_to_dict(await cursor.fetchone())

            return json.dumps(
                {
                    "ok": True,
                    "ticket": updated_ticket,
                    "comment": new_comment,
                    "total_comments": total_comments,
                    "message": f"Comment added to ticket #{ticket_id}",
                },
                indent=2,
                default=str,
            )
        finally:
            await db.close()

    @mcp.tool()
    async def backlog_comments(
        ticket_id: int,
        skip: int = 0,
        take: int = 10,
    ) -> str:
        """Get comments on a ticket.

        Args:
            ticket_id: The ticket to get comments for
            skip: Number of comments to skip (default: 0)
            take: Max number of comments to return (default: 10)
        """
        take = min(max(take, 1), 100)
        skip = max(skip, 0)
        db = await get_db()
        try:
            cursor = await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
            ticket = await cursor.fetchone()
            if not ticket:
                return json.dumps({"ok": False, "error": f"No ticket with id={ticket_id}"})

            count_cursor = await db.execute(
                "SELECT COUNT(*) FROM comments WHERE ticket_id = ?",
                (ticket_id,),
            )
            total = (await count_cursor.fetchone())[0]

            cursor = await db.execute(
                "SELECT * FROM comments WHERE ticket_id = ? ORDER BY created_at ASC LIMIT ? OFFSET ?",
                (ticket_id, take, skip),
            )
            comments = [row_to_dict(r) for r in await cursor.fetchall()]
            return json.dumps(
                {"ok": True, "ticket_id": ticket_id, "comments": comments, "total": total, "skip": skip, "take": take},
                indent=2,
                default=str,
            )
        finally:
            await db.close()

    @mcp.tool()
    async def backlog_request_input(
        ticket_id: int,
        reason: str,
        fields: list[dict],
    ) -> str:
        """Request input from the user on a ticket.

        Sets the ticket to 'needs_input' status and creates a form for the user
        to fill out in the dashboard. Use this when you need a decision, clarification,
        or approval before proceeding.

        Args:
            ticket_id: The ticket that needs user input
            reason: Why you need input — shown as the form header
            fields: List of form field definitions. Each field is a dict with:
                - name (str, required): field identifier
                - type (str, required): one of: text, textarea, radio, select, multiselect, checkbox
                - label (str, required): question or label shown to the user
                - options (list[str]): choices for radio, select, multiselect
                - required (bool, default true): whether the field must be filled
        """
        if not fields:
            return json.dumps({"ok": False, "error": "fields must contain at least one field definition"})

        valid_field_types = ("text", "textarea", "radio", "select", "multiselect", "checkbox")
        for f in fields:
            if not isinstance(f, dict):
                return json.dumps({"ok": False, "error": "Each field must be a dict"})
            for k in ("name", "type", "label"):
                if k not in f:
                    return json.dumps({"ok": False, "error": f"Field missing required key: '{k}'"})
            if f["type"] not in valid_field_types:
                return json.dumps({"ok": False, "error": f"Field type must be one of: {', '.join(valid_field_types)}"})
            if f["type"] in ("radio", "select", "multiselect") and not f.get("options"):
                return json.dumps({"ok": False, "error": f"Field '{f['name']}' of type '{f['type']}' requires 'options'"})

        db = await get_db()
        try:
            cursor = await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
            ticket = await cursor.fetchone()
            if not ticket:
                return json.dumps({"ok": False, "error": f"No ticket with id={ticket_id}"})

            current = ticket["status"]
            allowed = VALID_TRANSITIONS.get(current, ())
            if "needs_input" not in allowed:
                return json.dumps({"ok": False, "error": f"Cannot request input from status '{current}'. Allowed transitions: {', '.join(allowed)}"})

            ts = now_iso()
            await db.execute(
                "UPDATE tickets SET status = 'needs_input', in_progress_since = '', updated_at = ? WHERE id = ?",
                (ts, ticket_id),
            )
            await db.execute(
                "INSERT INTO user_requests (ticket_id, reason, form_schema, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
                (ticket_id, reason, json.dumps(fields), ts),
            )
            await db.execute(
                "INSERT INTO comments (ticket_id, author, body, created_at) VALUES (?, 'system', ?, ?)",
                (ticket_id, f"User input requested: {reason}", ts),
            )
            await db.commit()

            return json.dumps(
                {"ok": True, "ticket_id": ticket_id, "message": f"Ticket #{ticket_id} moved to needs_input. Waiting for user response."},
                indent=2,
                default=str,
            )
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Tools — report (always available, designed for sub-agents)
# ---------------------------------------------------------------------------

@mcp.tool()
async def backlog_report(
    service_hint: str,
    title: str,
    body: str = "",
    type: str = "triage",
    severity: str = "medium",
    reporter: str = "",
    requester: str = "user",
    context: str = "",
) -> str:
    """Report an issue with a service. This is the primary tool for sub-agents.

    Combines search + submit in one call. Finds the best matching service
    and files a ticket against it.

    Args:
        service_hint: Name or keyword to identify the service (e.g. "auth", "payment-api")
        title: Short summary of the issue
        body: Detailed description — what happened, what you expected
        type: Ticket type — one of: bug, feature, task, improvement, question, triage (default: triage)
        severity: One of: low, medium, high, critical (default: medium)
        reporter: Who is reporting (your agent name or role)
        requester: Who requested the fix — one of: user, service, qa (default: user)
        context: Error messages, stack traces, reproduction steps, etc.
    """
    if type not in VALID_TYPES:
        return json.dumps({"ok": False, "error": f"type must be one of: {', '.join(VALID_TYPES)}"})
    if severity not in VALID_SEVERITIES:
        return json.dumps({"ok": False, "error": f"severity must be one of: {', '.join(VALID_SEVERITIES)}"})
    if requester not in VALID_REQUESTERS:
        return json.dumps({"ok": False, "error": f"requester must be one of: {', '.join(VALID_REQUESTERS)}"})

    db = await get_db()
    try:
        like = f"%{service_hint}%"
        # Try exact match first, then fuzzy
        cursor = await db.execute(
            "SELECT * FROM services WHERE name = ?", (service_hint,)
        )
        svc = await cursor.fetchone()

        if not svc:
            cursor = await db.execute(
                """
                SELECT * FROM services
                WHERE name LIKE ? OR description LIKE ? OR tags LIKE ?
                ORDER BY
                    CASE WHEN name LIKE ? THEN 0 ELSE 1 END,
                    name
                LIMIT 1
                """,
                (like, like, like, like),
            )
            svc = await cursor.fetchone()

        if not svc:
            # List available services to help the agent
            cursor = await db.execute("SELECT name, description FROM services ORDER BY name")
            available = [row_to_dict(r) for r in await cursor.fetchall()]
            return json.dumps(
                {
                    "ok": False,
                    "error": f"No service matching '{service_hint}'",
                    "available_services": available,
                    "hint": "Try again with one of the available service names",
                },
                indent=2,
                default=str,
            )

        ts = now_iso()
        source_hash = _resolve_source_hash(svc["workdir"])
        cursor = await db.execute(
            """
            INSERT INTO tickets (service_id, title, body, "type", severity, status, reporter, requester, context, source_hash, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'todo', ?, ?, ?, ?, ?, ?)
            """,
            (svc["id"], title, body, type, severity, reporter, requester, context, source_hash, ts, ts),
        )
        await db.commit()
        ticket_id = cursor.lastrowid

        return json.dumps(
            {
                "ok": True,
                "ticket_id": ticket_id,
                "service": svc["name"],
                "type": type,
                "source_hash": source_hash,
                "message": f"Ticket #{ticket_id} ({type}) filed against '{svc['name']}'. The {svc['owner'] or 'team'} will see it.",
            },
            indent=2,
            default=str,
        )
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
