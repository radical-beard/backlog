# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "flask>=3.0.0",
# ]
# ///
"""
Backlog Dashboard — real-time pipeline monitor.

Run:
  uv run --script dashboard.py
  uv run --script dashboard.py --port 8080
"""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, jsonify, request

app = Flask(__name__)

DATA_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "backlog")
DB_PATH = os.path.join(DATA_DIR, "backlog.db")
LOG_DIR = os.path.join(DATA_DIR, "logs")

PIPELINE_STAGES = [
    "open", "todo", "in_progress", "to_review",
    "under_review", "to_test", "testing", "to_audit", "auditing", "done", "closed",
]
ACTIVE_STAGES = ("in_progress", "to_review", "under_review", "to_test", "testing", "to_audit", "auditing")
ACTIVE_STATUS_REVERT = {
    "in_progress": "todo",
    "under_review": "to_review",
    "testing": "to_test",
    "auditing": "to_audit",
}
ACTIVE_TTL = timedelta(minutes=15)
NUDGE_INTERVAL = 300  # 5 minutes

# Nudge state
nudge_state = {
    "last_run": None,
    "last_results": [],
    "running": False,
}


def get_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    for stmt in [
        "ALTER TABLE services ADD COLUMN dispatch_enabled INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE services ADD COLUMN max_concurrency INTEGER NOT NULL DEFAULT 1",
        """CREATE TABLE IF NOT EXISTS user_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL REFERENCES tickets(id),
            reason TEXT NOT NULL DEFAULT '',
            form_schema TEXT NOT NULL DEFAULT '[]',
            response TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL DEFAULT '',
            answered_at TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX IF NOT EXISTS idx_user_requests_ticket ON user_requests(ticket_id)",
        "CREATE INDEX IF NOT EXISTS idx_user_requests_status ON user_requests(status)",
    ]:
        try:
            db.execute(stmt)
            db.commit()
        except Exception:
            pass
    return db


# ---------------------------------------------------------------------------
# Nudge logic
# ---------------------------------------------------------------------------

def _do_nudge():
    """Find top actionable ticket per dispatch-enabled service, respecting max_concurrency."""
    binary = shutil.which("backlog-dispatch")
    if not binary:
        return [{"error": "backlog-dispatch not on PATH"}]

    db = get_db()
    results = []
    try:
        services = db.execute(
            "SELECT * FROM services WHERE dispatch_enabled = 1 AND workdir != ''"
        ).fetchall()
        for svc in services:
            max_conc = svc["max_concurrency"] if "max_concurrency" in svc.keys() else 1
            # Count currently active tickets (agents running) for this service
            active_count = db.execute("""
                SELECT COUNT(*) FROM tickets
                WHERE service_id = ? AND status IN ('in_progress', 'under_review', 'testing', 'auditing')
            """, (svc["id"],)).fetchone()[0]
            if active_count >= max_conc:
                results.append({"service": svc["name"], "skipped": True,
                                "reason": f"at capacity ({active_count}/{max_conc})"})
                continue

            slots = max_conc - active_count
            rows = db.execute("""
                SELECT t.id, t.title, t.severity, t.status FROM tickets t
                WHERE t.service_id = ? AND t.status IN ('todo', 'to_review', 'to_test', 'to_audit')
                    AND (t.blocked_by = 0
                    OR EXISTS (SELECT 1 FROM tickets b WHERE b.id = t.blocked_by AND b.status IN ('done','closed')))
                ORDER BY
                    CASE t.status WHEN 'to_audit' THEN 0 WHEN 'to_test' THEN 1 WHEN 'to_review' THEN 2
                    WHEN 'todo' THEN 3 END,
                    CASE t.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                    WHEN 'medium' THEN 2 WHEN 'low' THEN 3 END,
                    t.created_at ASC
                LIMIT ?
            """, (svc["id"], slots)).fetchall()
            for row in rows:
                try:
                    log_dir = os.path.join(DATA_DIR, "logs")
                    os.makedirs(log_dir, exist_ok=True)
                    log_file = open(os.path.join(log_dir, f"dispatch-{row['id']}.log"), "a")
                    subprocess.Popen(
                        [binary, str(row["id"])],
                        stdout=log_file, stderr=log_file,
                        start_new_session=True,
                    )
                    results.append({"service": svc["name"], "ticket_id": row["id"], "title": row["title"]})
                except Exception as e:
                    results.append({"service": svc["name"], "error": str(e)})
    finally:
        db.close()
    return results


def nudge_loop():
    """Background thread: nudge every NUDGE_INTERVAL seconds."""
    while True:
        time.sleep(NUDGE_INTERVAL)
        nudge_state["running"] = True
        nudge_state["last_results"] = _do_nudge()
        nudge_state["last_run"] = datetime.now(timezone.utc).isoformat()
        nudge_state["running"] = False


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@app.route("/api/pipeline")
def api_pipeline():
    db = get_db()
    try:
        rows = db.execute("""
            SELECT t.*, s.name AS service_name,
                   (SELECT COUNT(*) FROM comments c WHERE c.ticket_id = t.id) AS comment_count
            FROM tickets t
            JOIN services s ON t.service_id = s.id
            WHERE t.status NOT IN ('open', 'done', 'closed')
            ORDER BY
                CASE t.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                WHEN 'medium' THEN 2 WHEN 'low' THEN 3 END,
                t.created_at ASC
        """).fetchall()
        tickets = [dict(r) for r in rows]
        now = datetime.now(timezone.utc)
        for t in tickets:
            if t["status"] in ACTIVE_STATUS_REVERT and t.get("in_progress_since"):
                try:
                    since = datetime.fromisoformat(t["in_progress_since"])
                    remaining = (since + ACTIVE_TTL - now).total_seconds()
                    t["ttl_remaining"] = max(0, int(remaining))
                except (ValueError, TypeError):
                    t["ttl_remaining"] = None
            else:
                t["ttl_remaining"] = None

        stages = {s: [] for s in PIPELINE_STAGES if s not in ("open", "done", "closed")}
        for t in tickets:
            if t["status"] in stages:
                stages[t["status"]].append(t)
        return jsonify({"stages": stages, "total": len(tickets)})
    finally:
        db.close()


@app.route("/api/tickets/open")
def api_tickets_open():
    db = get_db()
    try:
        rows = db.execute("""
            SELECT t.*, s.name AS service_name,
                   (SELECT COUNT(*) FROM comments c WHERE c.ticket_id = t.id) AS comment_count
            FROM tickets t
            JOIN services s ON t.service_id = s.id
            WHERE t.status = 'open'
            ORDER BY s.name,
                CASE t.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                WHEN 'medium' THEN 2 WHEN 'low' THEN 3 END,
                t.created_at ASC
        """).fetchall()
        tickets = [dict(r) for r in rows]
        grouped = {}
        for t in tickets:
            grouped.setdefault(t["service_name"], []).append(t)
        return jsonify({"groups": grouped, "total": len(tickets)})
    finally:
        db.close()


@app.route("/api/tickets/closed")
def api_tickets_closed():
    db = get_db()
    try:
        rows = db.execute("""
            SELECT t.*, s.name AS service_name,
                   (SELECT COUNT(*) FROM comments c WHERE c.ticket_id = t.id) AS comment_count
            FROM tickets t
            JOIN services s ON t.service_id = s.id
            WHERE t.status IN ('done', 'closed')
            ORDER BY s.name, t.updated_at DESC
        """).fetchall()
        tickets = [dict(r) for r in rows]
        grouped = {}
        for t in tickets:
            grouped.setdefault(t["service_name"], []).append(t)
        return jsonify({"groups": grouped, "total": len(tickets)})
    finally:
        db.close()


@app.route("/api/tickets/<int:ticket_id>/promote", methods=["POST"])
def api_promote(ticket_id):
    db = get_db()
    try:
        row = db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Ticket not found"}), 404
        if row["status"] != "open":
            return jsonify({"ok": False, "error": f"Ticket is '{row['status']}', not 'open'"}), 400
        now = datetime.now(timezone.utc).isoformat()
        db.execute("UPDATE tickets SET status = 'todo', updated_at = ? WHERE id = ?", (now, ticket_id))
        db.commit()
        return jsonify({"ok": True, "ticket_id": ticket_id})
    finally:
        db.close()


@app.route("/api/activity")
def api_activity():
    db = get_db()
    try:
        comments = db.execute("""
            SELECT c.*, t.title AS ticket_title, s.name AS service_name
            FROM comments c
            JOIN tickets t ON c.ticket_id = t.id
            JOIN services s ON t.service_id = s.id
            ORDER BY c.created_at DESC
            LIMIT 50
        """).fetchall()
        return jsonify({"comments": [dict(r) for r in comments]})
    finally:
        db.close()


@app.route("/api/services")
def api_services():
    db = get_db()
    try:
        services = db.execute("""
            SELECT s.*,
                   (SELECT COUNT(*) FROM tickets t WHERE t.service_id = s.id) AS total_tickets,
                   (SELECT COUNT(*) FROM tickets t WHERE t.service_id = s.id AND t.status NOT IN ('done', 'closed')) AS active_tickets,
                   (SELECT COUNT(*) FROM tickets t WHERE t.service_id = s.id AND t.status = 'open') AS open_tickets,
                   (SELECT COUNT(*) FROM tickets t WHERE t.service_id = s.id AND t.status = 'todo') AS todo_tickets
            FROM services s
            ORDER BY s.name
        """).fetchall()
        return jsonify({"services": [dict(r) for r in services]})
    finally:
        db.close()


@app.route("/api/services/<int:service_id>/dispatch", methods=["POST"])
def api_toggle_dispatch(service_id):
    db = get_db()
    try:
        svc = db.execute("SELECT * FROM services WHERE id = ?", (service_id,)).fetchone()
        if not svc:
            return jsonify({"ok": False, "error": "Service not found"}), 404
        new_val = 0 if svc["dispatch_enabled"] else 1
        db.execute("UPDATE services SET dispatch_enabled = ? WHERE id = ?", (new_val, service_id))
        db.commit()
        return jsonify({"ok": True, "dispatch_enabled": bool(new_val), "service": svc["name"]})
    finally:
        db.close()


@app.route("/api/services/<int:service_id>/concurrency", methods=["POST"])
def api_set_concurrency(service_id):
    data = request.get_json()
    val = max(1, min(10, int(data.get("max_concurrency", 1))))
    db = get_db()
    try:
        svc = db.execute("SELECT * FROM services WHERE id = ?", (service_id,)).fetchone()
        if not svc:
            return jsonify({"ok": False, "error": "Service not found"}), 404
        db.execute("UPDATE services SET max_concurrency = ? WHERE id = ?", (val, service_id))
        db.commit()
        return jsonify({"ok": True, "max_concurrency": val, "service": svc["name"]})
    finally:
        db.close()


@app.route("/api/logs/<int:ticket_id>")
def api_logs(ticket_id):
    dispatch_log = Path(LOG_DIR) / f"dispatch-{ticket_id}.log"
    ticket_log = Path(LOG_DIR) / f"ticket-{ticket_id}.log"
    result = {}
    if dispatch_log.exists():
        result["dispatch"] = dispatch_log.read_text()
    if ticket_log.exists():
        raw = ticket_log.read_text()
        events = _parse_agent_log(raw)
        if events:
            result["agent_events"] = events
        else:
            result["ticket"] = raw
    return jsonify(result)


def _parse_agent_log(raw: str) -> list[dict] | None:
    """Parse stream-json JSONL log into structured events. Returns None if not JSONL."""
    lines = raw.strip().splitlines()
    if not lines:
        return None
    # Check if first line is valid JSON (stream-json format)
    try:
        json.loads(lines[0])
    except (json.JSONDecodeError, ValueError):
        return None

    events = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        evt_type = obj.get("type", "")
        if evt_type == "assistant":
            msg = obj.get("message", {})
            for block in msg.get("content", []):
                if block.get("type") == "text" and block.get("text", "").strip():
                    events.append({"type": "text", "text": block["text"]})
                elif block.get("type") == "tool_use":
                    evt = {"type": "tool_use", "tool": block.get("name", ""), "id": block.get("id", "")}
                    inp = block.get("input", {})
                    # Show key details without dumping huge content
                    if "file_path" in inp:
                        evt["detail"] = inp["file_path"]
                    elif "command" in inp:
                        evt["detail"] = inp["command"][:200]
                    elif "pattern" in inp:
                        evt["detail"] = inp["pattern"]
                    elif "query" in inp:
                        evt["detail"] = inp["query"][:200]
                    elif "prompt" in inp:
                        evt["detail"] = inp["prompt"][:200]
                    elif "description" in inp:
                        evt["detail"] = inp["description"][:200]
                    else:
                        keys = list(inp.keys())[:4]
                        evt["detail"] = ", ".join(f"{k}={str(inp[k])[:50]}" for k in keys) if keys else ""
                    events.append(evt)
                elif block.get("type") == "tool_result":
                    # Abbreviated result
                    content = block.get("content", "")
                    if isinstance(content, list):
                        content = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
                    events.append({"type": "tool_result", "id": block.get("tool_use_id", ""), "ok": not block.get("is_error", False)})
        elif evt_type == "result":
            events.append({
                "type": "result",
                "result": (obj.get("result") or "")[:500],
                "cost": obj.get("total_cost_usd"),
                "turns": obj.get("num_turns"),
                "duration_ms": obj.get("duration_ms"),
                "stop_reason": obj.get("stop_reason", ""),
            })
    return events if events else None


@app.route("/api/comments/<int:ticket_id>")
def api_ticket_comments(ticket_id):
    db = get_db()
    try:
        rows = db.execute(
            "SELECT * FROM comments WHERE ticket_id = ? ORDER BY created_at ASC",
            (ticket_id,),
        ).fetchall()
        return jsonify({"comments": [dict(r) for r in rows]})
    finally:
        db.close()


@app.route("/api/stats")
def api_stats():
    db = get_db()
    try:
        total_services = db.execute("SELECT COUNT(*) FROM services").fetchone()[0]
        total_tickets = db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        status_counts = {}
        for row in db.execute("SELECT status, COUNT(*) as cnt FROM tickets GROUP BY status"):
            status_counts[row["status"]] = row["cnt"]
        severity_counts = {}
        for row in db.execute("""
            SELECT severity, COUNT(*) as cnt FROM tickets
            WHERE status NOT IN ('done', 'closed') GROUP BY severity
        """):
            severity_counts[row["severity"]] = row["cnt"]
        type_counts = {}
        for row in db.execute("""
            SELECT type, COUNT(*) as cnt FROM tickets
            WHERE status NOT IN ('done', 'closed') GROUP BY type
        """):
            type_counts[row["type"]] = row["cnt"]
        recent_comments = db.execute(
            "SELECT COUNT(*) FROM comments WHERE created_at > datetime('now', '-1 hour')"
        ).fetchone()[0]
        active_agents = db.execute(
            "SELECT COUNT(*) FROM tickets WHERE status IN ('in_progress', 'under_review', 'testing', 'auditing')"
        ).fetchone()[0]
        return jsonify({
            "total_services": total_services, "total_tickets": total_tickets,
            "status_counts": status_counts, "severity_counts": severity_counts,
            "type_counts": type_counts, "recent_comments_1h": recent_comments,
            "active_agents": active_agents,
        })
    finally:
        db.close()


@app.route("/api/nudge", methods=["POST"])
def api_nudge():
    if nudge_state["running"]:
        return jsonify({"ok": False, "error": "Nudge already running"})
    nudge_state["running"] = True
    results = _do_nudge()
    nudge_state["last_results"] = results
    nudge_state["last_run"] = datetime.now(timezone.utc).isoformat()
    nudge_state["running"] = False
    return jsonify({"ok": True, "results": results})


@app.route("/api/nudge/status")
def api_nudge_status():
    return jsonify({**nudge_state, "interval": NUDGE_INTERVAL})


# ---------------------------------------------------------------------------
# Agents API
# ---------------------------------------------------------------------------

@app.route("/api/agents")
def api_agents():
    """Active + recent agent runs. Active = in_progress/under_review/testing/auditing. Recent = last 20 done/closed."""
    db = get_db()
    try:
        # Active agents
        active_rows = db.execute("""
            SELECT t.*, s.name AS service_name
            FROM tickets t JOIN services s ON t.service_id = s.id
            WHERE t.status IN ('in_progress', 'under_review', 'testing', 'auditing')
            ORDER BY t.updated_at DESC
        """).fetchall()
        active = []
        for r in active_rows:
            t = dict(r)
            log_file = Path(LOG_DIR) / f"ticket-{t['id']}.log"
            t["has_log"] = log_file.exists()
            t["log_size"] = log_file.stat().st_size if log_file.exists() else 0
            active.append(t)

        # Recent completed runs (tickets that have log files and are done/closed)
        recent_rows = db.execute("""
            SELECT t.*, s.name AS service_name
            FROM tickets t JOIN services s ON t.service_id = s.id
            WHERE t.status IN ('done', 'closed')
            ORDER BY t.updated_at DESC
            LIMIT 20
        """).fetchall()
        recent = []
        for r in recent_rows:
            t = dict(r)
            log_file = Path(LOG_DIR) / f"ticket-{t['id']}.log"
            t["has_log"] = log_file.exists()
            t["log_size"] = log_file.stat().st_size if log_file.exists() else 0
            recent.append(t)

        # Also include tickets waiting for agents (to_review, to_test, todo)
        queued_rows = db.execute("""
            SELECT t.*, s.name AS service_name
            FROM tickets t JOIN services s ON t.service_id = s.id
            WHERE t.status IN ('todo', 'to_review', 'to_test', 'to_audit')
            ORDER BY
                CASE t.status WHEN 'to_audit' THEN 0 WHEN 'to_test' THEN 1 WHEN 'to_review' THEN 2 WHEN 'todo' THEN 3 END,
                CASE t.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 WHEN 'low' THEN 3 END,
                t.created_at ASC
            LIMIT 20
        """).fetchall()
        queued = [dict(r) for r in queued_rows]

        return jsonify({"active": active, "queued": queued, "recent": recent})
    finally:
        db.close()


@app.route("/api/agents/<int:ticket_id>/events")
def api_agent_events(ticket_id):
    """Parse agent log for a ticket. Supports offset for tailing."""
    offset = request.args.get("offset", 0, type=int)
    ticket_log = Path(LOG_DIR) / f"ticket-{ticket_id}.log"
    dispatch_log = Path(LOG_DIR) / f"dispatch-{ticket_id}.log"

    result = {"ticket_id": ticket_id, "events": [], "offset": offset, "new_offset": offset}

    if dispatch_log.exists():
        result["dispatch"] = dispatch_log.read_text()

    if not ticket_log.exists():
        return jsonify(result)

    raw = ticket_log.read_text()
    result["new_offset"] = len(raw)
    result["total_size"] = len(raw)

    # If client has offset, only parse new content
    content = raw[offset:] if offset > 0 else raw

    # Try parsing as JSONL (stream-json format)
    events = _parse_agent_log(content)
    if events:
        result["events"] = events
        result["format"] = "stream-json"
    else:
        result["raw"] = content
        result["format"] = "text"

    # Also parse the full log to build a run history (each "system/init" event starts a new run)
    if offset == 0:
        runs = _parse_agent_runs(raw)
        if runs:
            result["runs"] = runs

    return jsonify(result)


def _parse_agent_runs(raw: str) -> list[dict]:
    """Split a log into separate agent runs based on system init events."""
    lines = raw.strip().splitlines()
    runs = []
    current_run = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if obj.get("type") == "system" and obj.get("subtype") == "init":
            if current_run:
                runs.append(current_run)
            tools = obj.get("tools", [])
            # Infer role from tools
            role = "unknown"
            if "Edit" in tools or "Write" in tools:
                role = "implementer"
            elif "Edit" not in tools and "Write" not in tools and any("backlog" in t for t in tools):
                role = "reviewer"
            current_run = {
                "role": role,
                "session_id": obj.get("session_id", ""),
                "model": obj.get("model", ""),
                "started": None,
                "events": [],
                "result": None,
            }
        if current_run is None:
            continue
        evt_type = obj.get("type", "")
        if evt_type == "assistant":
            msg = obj.get("message", {})
            for block in msg.get("content", []):
                if block.get("type") == "text" and block.get("text", "").strip():
                    current_run["events"].append({"type": "text", "text": block["text"]})
                elif block.get("type") == "tool_use":
                    evt = {"type": "tool_use", "tool": block.get("name", "")}
                    inp = block.get("input", {})
                    if "file_path" in inp:
                        evt["detail"] = inp["file_path"]
                    elif "command" in inp:
                        evt["detail"] = inp["command"][:200]
                    elif "pattern" in inp:
                        evt["detail"] = inp["pattern"]
                    elif "query" in inp:
                        evt["detail"] = inp["query"][:200]
                    elif "description" in inp:
                        evt["detail"] = inp["description"][:200]
                    else:
                        keys = list(inp.keys())[:4]
                        evt["detail"] = ", ".join(f"{k}={str(inp[k])[:50]}" for k in keys) if keys else ""
                    current_run["events"].append(evt)
        elif evt_type == "result":
            current_run["result"] = {
                "text": (obj.get("result") or "")[:500],
                "cost": obj.get("total_cost_usd"),
                "turns": obj.get("num_turns"),
                "duration_ms": obj.get("duration_ms"),
                "stop_reason": obj.get("stop_reason", ""),
            }
    if current_run:
        runs.append(current_run)
    return runs


@app.route("/api/tickets/needs_input")
def api_tickets_needs_input():
    """Tickets in needs_input status with their pending user_requests."""
    db = get_db()
    try:
        rows = db.execute("""
            SELECT t.*, s.name AS service_name,
                   (SELECT COUNT(*) FROM comments c WHERE c.ticket_id = t.id) AS comment_count
            FROM tickets t
            JOIN services s ON t.service_id = s.id
            WHERE t.status = 'needs_input'
            ORDER BY t.updated_at DESC
        """).fetchall()
        tickets = []
        for r in rows:
            t = dict(r)
            req = db.execute(
                "SELECT * FROM user_requests WHERE ticket_id = ? AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
                (t["id"],),
            ).fetchone()
            t["user_request"] = dict(req) if req else None
            if t["user_request"]:
                t["user_request"]["form_schema"] = json.loads(t["user_request"]["form_schema"] or "[]")
            tickets.append(t)
        return jsonify({"tickets": tickets, "total": len(tickets)})
    finally:
        db.close()


@app.route("/api/tickets/needs_input/count")
def api_needs_input_count():
    db = get_db()
    try:
        count = db.execute("SELECT COUNT(*) FROM tickets WHERE status = 'needs_input'").fetchone()[0]
        return jsonify({"count": count})
    finally:
        db.close()


@app.route("/api/user_requests/<int:request_id>/respond", methods=["POST"])
def api_respond(request_id):
    """Submit a user response to a user_request. Moves ticket back to todo."""
    data = request.get_json()
    if not data or "response" not in data:
        return jsonify({"ok": False, "error": "Missing 'response' in body"}), 400

    db = get_db()
    try:
        req = db.execute("SELECT * FROM user_requests WHERE id = ?", (request_id,)).fetchone()
        if not req:
            return jsonify({"ok": False, "error": "Request not found"}), 404
        if req["status"] != "pending":
            return jsonify({"ok": False, "error": "Request already answered"})

        now = datetime.now(timezone.utc).isoformat()
        response_json = json.dumps(data["response"])
        db.execute(
            "UPDATE user_requests SET response = ?, status = 'answered', answered_at = ? WHERE id = ?",
            (response_json, now, request_id),
        )
        db.execute(
            "UPDATE tickets SET status = 'todo', updated_at = ? WHERE id = ?",
            (now, req["ticket_id"]),
        )
        # Add a comment with the user's responses for the agent to see
        form_schema = json.loads(req["form_schema"] or "[]")
        response_data = data["response"]
        lines = ["User responded to input request:"]
        for field in form_schema:
            val = response_data.get(field["name"], "")
            if isinstance(val, list):
                val = ", ".join(val)
            if isinstance(val, bool):
                val = "yes" if val else "no"
            lines.append(f"  {field['label']}: {val}")
        comment_body = "\n".join(lines)
        db.execute(
            "INSERT INTO comments (ticket_id, author, body, created_at) VALUES (?, 'user', ?, ?)",
            (req["ticket_id"], comment_body, now),
        )
        db.commit()
        return jsonify({"ok": True, "ticket_id": req["ticket_id"]})
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Frontend
# ---------------------------------------------------------------------------

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Backlog</title>
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<style>
:root {
  --bg: #0d1117; --surface: #161b22; --surface2: #1c2129; --border: #30363d;
  --text: #e6edf3; --text-dim: #8b949e; --text-faint: #484f58;
  --accent: #58a6ff; --green: #3fb950; --yellow: #d29922;
  --red: #f85149; --orange: #db6d28; --purple: #bc8cff;
  --radius: 8px; --nav-w: 56px;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.5;
}

/* --- Nav dock --- */
.nav {
  position: fixed; left: 0; top: 0; bottom: 0; width: var(--nav-w);
  background: var(--surface); border-right: 1px solid var(--border);
  display: flex; flex-direction: column; align-items: center;
  padding: 12px 0; gap: 4px; z-index: 150;
}
.nav-btn {
  width: 40px; height: 40px; border-radius: 8px; border: none;
  background: transparent; color: var(--text-dim); cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  font-size: 18px; transition: all 0.15s; position: relative;
}
.nav-btn:hover { background: var(--border); color: var(--text); }
.nav-btn.active { background: var(--accent); color: #fff; }
.nav-btn .nav-label {
  display: none; position: absolute; left: 52px; top: 50%; transform: translateY(-50%);
  background: var(--surface2); border: 1px solid var(--border); border-radius: 6px;
  padding: 4px 10px; font-size: 12px; white-space: nowrap; color: var(--text);
  pointer-events: none;
}
.nav-btn:hover .nav-label { display: block; }
.nav-spacer { flex: 1; }
.nav-btn svg { width: 20px; height: 20px; }
.nav-badge {
  position: absolute; top: 2px; right: 2px; min-width: 16px; height: 16px;
  background: var(--red); color: #fff; font-size: 10px; font-weight: 700;
  border-radius: 8px; display: flex; align-items: center; justify-content: center;
  padding: 0 4px; line-height: 1; pointer-events: none;
}

/* --- Main content --- */
.main { margin-left: var(--nav-w); min-height: 100vh; }
.page { display: none; }
.page.active { display: block; }

/* --- Header --- */
.header {
  display: flex; align-items: center; justify-content: space-between;
  padding: 14px 24px; border-bottom: 1px solid var(--border);
  background: var(--surface); position: sticky; top: 0; z-index: 100;
}
.header h1 { font-size: 16px; font-weight: 600; }
.header-right { display: flex; align-items: center; gap: 16px; font-size: 13px; color: var(--text-dim); }
.header-right .stat-val { color: var(--text); font-weight: 600; }
.pulse { display: inline-block; width: 8px; height: 8px; border-radius: 50%;
  background: var(--green); margin-right: 8px; animation: pulse 2s ease-in-out infinite; }
@keyframes pulse { 0%,100%{opacity:1} 50%{opacity:0.3} }

/* --- Stats bar --- */
.stats-bar {
  display: flex; gap: 8px; padding: 10px 24px; border-bottom: 1px solid var(--border);
  overflow-x: auto; flex-wrap: wrap;
}
.stat-chip {
  display: flex; align-items: center; gap: 5px; padding: 3px 10px;
  background: var(--surface); border: 1px solid var(--border); border-radius: 20px;
  font-size: 11px; white-space: nowrap;
}
.stat-chip .dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }

/* --- Pipeline kanban --- */
.pipeline {
  display: flex; gap: 8px; padding: 16px; overflow-x: auto;
  min-height: 200px;
}
.stage {
  flex: 1; min-width: 160px; max-width: 240px;
  background: var(--surface); border-radius: var(--radius);
  display: flex; flex-direction: column; max-height: calc(100vh - 200px);
}
.stage-header {
  padding: 10px 12px; border-bottom: 1px solid var(--border);
  display: flex; align-items: center; justify-content: space-between;
  font-size: 11px; font-weight: 600; text-transform: uppercase;
  letter-spacing: 0.05em; color: var(--text-dim); flex-shrink: 0;
}
.stage-count {
  background: var(--border); border-radius: 10px; padding: 1px 7px;
  font-size: 11px; font-weight: 600; color: var(--text);
}
.stage-body { padding: 8px; overflow-y: auto; display: flex; flex-direction: column; gap: 6px; }
.stage.st-active .stage-header { color: var(--yellow); border-bottom-color: var(--yellow); }

/* --- Ticket card --- */
.ticket {
  background: var(--bg); border: 1px solid var(--border); border-radius: 6px;
  padding: 10px; cursor: pointer; transition: border-color 0.15s;
}
.ticket:hover { border-color: var(--accent); }
.ticket-id { font-size: 11px; color: var(--text-faint); font-weight: 600; }
.ticket-title {
  font-size: 13px; margin: 3px 0; line-height: 1.3;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}
.ticket-meta { display: flex; gap: 5px; flex-wrap: wrap; margin-top: 5px; }
.badge {
  font-size: 10px; padding: 1px 6px; border-radius: 4px; font-weight: 600;
  text-transform: uppercase; letter-spacing: 0.03em;
}
.badge-bug { background: #f8514922; color: var(--red); }
.badge-feature { background: #58a6ff22; color: var(--accent); }
.badge-task { background: #8b949e22; color: var(--text-dim); }
.badge-improvement { background: #bc8cff22; color: var(--purple); }
.badge-question { background: #d2992222; color: var(--yellow); }
.badge-triage { background: #8b949e22; color: var(--text-dim); }
.badge-critical { background: var(--red); color: #fff; }
.badge-high { background: #f8514944; color: var(--red); }
.badge-medium { background: #d2992233; color: var(--yellow); }
.badge-low { background: #8b949e22; color: var(--text-dim); }
.badge-done { background: #3fb95033; color: var(--green); }
.badge-closed { background: #8b949e22; color: var(--text-dim); }
.ticket-svc { font-size: 11px; color: var(--text-faint); margin-top: 3px; }
.ticket-ttl { font-size: 10px; color: var(--yellow); margin-top: 3px; font-weight: 600; }
.ticket-comments { font-size: 11px; color: var(--text-faint); margin-top: 2px; }

/* --- Activity panel --- */
.activity-panel {
  background: var(--surface); border-radius: var(--radius); margin: 0 16px 16px;
  overflow: hidden;
}
.panel-header {
  padding: 10px 16px; font-size: 13px; font-weight: 600;
  border-bottom: 1px solid var(--border); display: flex; justify-content: space-between;
  align-items: center; background: var(--surface);
}
.panel-body { max-height: 350px; overflow-y: auto; }
.activity-item {
  padding: 8px 16px; border-bottom: 1px solid var(--border); font-size: 13px; line-height: 1.4;
}
.activity-item:last-child { border-bottom: none; }
.activity-author { font-weight: 600; color: var(--accent); }
.activity-time { font-size: 11px; color: var(--text-faint); float: right; }
.activity-ticket { color: var(--text-dim); font-size: 12px; }
.activity-body {
  color: var(--text-dim); font-size: 12px; margin-top: 3px;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden; white-space: pre-wrap;
}

/* --- Grouped ticket list (open/closed pages) --- */
.group-section { margin: 16px; }
.group-header {
  font-size: 14px; font-weight: 600; padding: 10px 16px;
  background: var(--surface); border-radius: var(--radius) var(--radius) 0 0;
  border-bottom: 1px solid var(--border); display: flex; justify-content: space-between;
  align-items: center;
}
.group-header .group-count { font-size: 12px; color: var(--text-dim); font-weight: 400; }
.group-body {
  background: var(--surface); border-radius: 0 0 var(--radius) var(--radius);
}
.ticket-row {
  display: flex; align-items: center; padding: 10px 16px;
  border-bottom: 1px solid var(--border); gap: 12px; font-size: 13px;
  cursor: pointer; transition: background 0.1s;
}
.ticket-row:hover { background: var(--surface2); }
.ticket-row:last-child { border-bottom: none; }
.ticket-row .ticket-id { min-width: 50px; }
.ticket-row .ticket-title { flex: 1; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ticket-row .ticket-meta { margin-top: 0; }
.ticket-row .ticket-time { font-size: 11px; color: var(--text-faint); min-width: 60px; text-align: right; }

/* Promote button */
.btn-sm {
  font-size: 11px; padding: 3px 10px; border-radius: 4px; border: 1px solid var(--border);
  background: var(--surface2); color: var(--text-dim); cursor: pointer; white-space: nowrap;
  transition: all 0.15s;
}
.btn-sm:hover { border-color: var(--accent); color: var(--accent); }
.btn-sm.btn-green:hover { border-color: var(--green); color: var(--green); }

/* --- Services page --- */
.service-card {
  background: var(--surface); border-radius: var(--radius); margin: 16px;
  overflow: hidden;
}
.service-card-header {
  padding: 14px 20px; border-bottom: 1px solid var(--border);
  display: flex; align-items: center; justify-content: space-between;
}
.service-card-header h3 { font-size: 15px; }
.service-card-body { padding: 14px 20px; display: flex; gap: 24px; flex-wrap: wrap; }
.service-stat { font-size: 12px; color: var(--text-dim); }
.service-stat span { color: var(--text); font-weight: 600; display: block; font-size: 20px; }
.service-detail { font-size: 12px; color: var(--text-dim); padding: 0 20px 14px; }

/* Toggle switch */
.toggle { position: relative; display: inline-block; width: 36px; height: 20px; flex-shrink: 0; }
.toggle input { opacity: 0; width: 0; height: 0; }
.toggle .slider {
  position: absolute; cursor: pointer; inset: 0; background: var(--border);
  border-radius: 20px; transition: 0.2s;
}
.toggle .slider::before {
  content: ""; position: absolute; height: 14px; width: 14px; left: 3px; bottom: 3px;
  background: var(--text-dim); border-radius: 50%; transition: 0.2s;
}
.toggle input:checked + .slider { background: var(--green); }
.toggle input:checked + .slider::before { transform: translateX(16px); background: #fff; }
.dispatch-ctrl { display: flex; align-items: center; gap: 8px; }
.dispatch-label { font-size: 12px; color: var(--text-dim); }
.conc-select { background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 4px; padding: 2px 4px; font-size: 12px; }

/* Nudge bar */
.nudge-bar {
  padding: 10px 24px; border-bottom: 1px solid var(--border);
  display: flex; align-items: center; gap: 12px; font-size: 12px; color: var(--text-dim);
}
.nudge-btn {
  font-size: 12px; padding: 4px 14px; border-radius: 6px; border: 1px solid var(--border);
  background: var(--surface2); color: var(--text); cursor: pointer; font-weight: 500;
}
.nudge-btn:hover { border-color: var(--green); color: var(--green); }
.nudge-btn:disabled { opacity: 0.4; cursor: not-allowed; }

/* --- Modal --- */
.modal-overlay {
  display: none; position: fixed; inset: 0; background: #000a; z-index: 200;
  align-items: center; justify-content: center; padding: 24px;
}
.modal-overlay.open { display: flex; }
.modal {
  background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
  max-width: 900px; width: 100%; max-height: 80vh; display: flex; flex-direction: column;
}
.modal-header {
  padding: 14px 20px; border-bottom: 1px solid var(--border);
  display: flex; justify-content: space-between; align-items: center;
}
.modal-header h2 { font-size: 15px; }
.modal-close { background: none; border: none; color: var(--text-dim); cursor: pointer;
  font-size: 20px; padding: 4px 8px; }
.modal-close:hover { color: var(--text); }
.modal-body { overflow-y: auto; flex: 1; }
.modal-section { padding: 14px 20px; border-bottom: 1px solid var(--border); }
.modal-section:last-child { border-bottom: none; }
.modal-section h3 { font-size: 12px; font-weight: 600; color: var(--text-dim);
  text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 8px; }
.log-block {
  font-family: 'SF Mono', Monaco, 'Cascadia Code', monospace;
  font-size: 12px; line-height: 1.6; color: var(--text-dim); white-space: pre-wrap;
  background: var(--bg); padding: 12px; border-radius: 6px; max-height: 300px; overflow-y: auto;
}
.log-block .log-step { color: var(--accent); }
.log-block .log-spawn { color: var(--green); }
.log-block .log-error { color: var(--red); }
.log-block .log-done { color: var(--green); font-weight: 600; }

/* Agent activity timeline */
.agent-timeline { max-height: 500px; overflow-y: auto; background: var(--bg); border-radius: 6px; padding: 8px; }
.at-text { padding: 8px 12px; font-size: 13px; color: var(--text); line-height: 1.5; border-left: 2px solid var(--accent); margin: 4px 0; white-space: pre-wrap; }
.at-tool { display: flex; align-items: center; gap: 8px; padding: 4px 12px; font-size: 12px; font-family: 'SF Mono', Monaco, monospace; }
.at-icon { font-size: 14px; width: 20px; text-align: center; flex-shrink: 0; }
.at-tool-name { color: var(--accent); font-weight: 600; flex-shrink: 0; }
.at-tool-detail { color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.at-result { font-size: 11px; padding: 1px 12px 1px 40px; }
.at-ok { color: var(--green); }
.at-err { color: var(--red); }
.at-final { margin-top: 8px; padding: 10px 12px; border-top: 1px solid var(--border); }
.at-final-meta { font-size: 12px; color: var(--text-faint); margin-bottom: 6px; }
.at-final-text { font-size: 13px; color: var(--text); white-space: pre-wrap; line-height: 1.5; max-height: 200px; overflow-y: auto; }

.detail-grid { display: flex; flex-wrap: wrap; gap: 8px; }
.detail-card {
  background: var(--surface2); border-radius: 8px; padding: 8px 12px;
  display: flex; flex-direction: column; min-width: 90px;
}
.detail-card .detail-label { font-size: 10px; text-transform: uppercase; letter-spacing: 0.5px; color: var(--text-faint); margin-bottom: 3px; }
.detail-card .detail-val { font-size: 13px; color: var(--text); font-weight: 500; }
.detail-card .detail-val .badge { font-size: 11px; }
.body-full { white-space: pre-wrap; font-size: 13px; color: var(--text-dim);
  background: var(--bg); padding: 12px; border-radius: 6px; margin-top: 8px;
  max-height: 200px; overflow-y: auto; }
.comment-item { padding: 8px 0; border-bottom: 1px solid var(--border); }
.comment-item:last-child { border-bottom: none; }
.comment-author { font-weight: 600; color: var(--accent); font-size: 13px; }
.comment-time { font-size: 11px; color: var(--text-faint); margin-left: 8px; }
.comment-body { font-size: 13px; color: var(--text-dim); white-space: pre-wrap; margin-top: 3px;
  max-height: 150px; overflow-y: auto; }

/* --- Empty state --- */
/* --- Empty state --- */
.empty { padding: 40px; text-align: center; color: var(--text-faint); font-size: 14px; }

/* --- Needs Input cards & forms --- */
.ni-card {
  background: var(--surface); border-radius: var(--radius); margin: 16px;
  border-left: 3px solid var(--red); overflow: hidden;
}
.ni-card-header {
  padding: 14px 20px; border-bottom: 1px solid var(--border);
  display: flex; align-items: center; justify-content: space-between; cursor: pointer;
}
.ni-card-header:hover { background: var(--surface2); }
.ni-card-header h3 { font-size: 14px; }
.ni-card-header .ni-meta { display: flex; gap: 8px; align-items: center; }
.ni-reason { padding: 12px 20px; font-size: 13px; color: var(--text-dim); background: var(--bg);
  border-bottom: 1px solid var(--border); }
.ni-form { padding: 16px 20px; }
.ni-field { margin-bottom: 16px; }
.ni-field label { display: block; font-size: 13px; font-weight: 600; margin-bottom: 6px; }
.ni-field label .req { color: var(--red); }
.ni-field input[type="text"], .ni-field textarea, .ni-field select {
  width: 100%; padding: 8px 12px; background: var(--bg); border: 1px solid var(--border);
  border-radius: 6px; color: var(--text); font-size: 13px; font-family: inherit;
}
.ni-field textarea { min-height: 80px; resize: vertical; }
.ni-field input:focus, .ni-field textarea:focus, .ni-field select:focus {
  outline: none; border-color: var(--accent);
}
.ni-field select[multiple] { min-height: 100px; }
.ni-radio-group, .ni-check-group { display: flex; flex-direction: column; gap: 6px; }
.ni-radio-group label, .ni-check-group label {
  font-weight: 400; display: flex; align-items: center; gap: 8px; cursor: pointer;
  padding: 6px 10px; border-radius: 6px; border: 1px solid var(--border);
  transition: border-color 0.15s;
}
.ni-radio-group label:hover, .ni-check-group label:hover { border-color: var(--accent); }
.ni-radio-group input, .ni-check-group input { accent-color: var(--accent); }
.ni-checkbox-single { display: flex; align-items: center; gap: 8px; }
.ni-checkbox-single input { accent-color: var(--accent); width: 16px; height: 16px; }
.ni-submit {
  padding: 8px 24px; border-radius: 6px; border: none;
  background: var(--accent); color: #fff; font-size: 13px; font-weight: 600;
  cursor: pointer; transition: opacity 0.15s;
}
.ni-submit:hover { opacity: 0.85; }
.ni-submit:disabled { opacity: 0.4; cursor: not-allowed; }

/* Agents page */
.agent-section { margin: 16px 24px; }
.agent-section h3 { font-size: 12px; font-weight: 600; color: var(--text-dim); text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; }
.agent-card {
  background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
  margin-bottom: 8px; cursor: pointer; transition: border-color 0.15s;
}
.agent-card:hover { border-color: var(--accent); }
.agent-card-header { display: flex; align-items: center; justify-content: space-between; padding: 10px 14px; gap: 12px; }
.agent-card-header .agent-id { font-size: 12px; color: var(--text-faint); min-width: 40px; }
.agent-card-header .agent-title { flex: 1; font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.agent-card-header .agent-meta { display: flex; gap: 6px; align-items: center; flex-shrink: 0; }
.agent-card-header .agent-role { font-size: 11px; padding: 2px 8px; border-radius: 10px; font-weight: 500; }
.agent-card-header .agent-role.implementer { background: var(--accent); color: #fff; }
.agent-card-header .agent-role.reviewer { background: var(--purple); color: #fff; }
.agent-card-header .agent-role.tester { background: var(--yellow); color: #000; }
.agent-card-header .agent-role.auditor { background: var(--red); color: #fff; }
.agent-card-preview { padding: 0 14px 10px 14px; font-size: 12px; color: var(--text-dim); max-height: 60px; overflow: hidden; }
.agent-pulse { display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: var(--green); margin-right: 6px; animation: pulse 2s ease-in-out infinite; }

.agent-detail-overlay {
  position: fixed; top: 0; left: var(--nav-w); right: 0; bottom: 0;
  background: var(--bg); z-index: 200; overflow-y: auto;
}
.agent-detail-panel { max-width: 900px; margin: 0 auto; }
.agent-detail-header {
  display: flex; align-items: center; justify-content: space-between;
  padding: 14px 24px; border-bottom: 1px solid var(--border);
  position: sticky; top: 0; background: var(--bg); z-index: 201;
}
.agent-detail-header h2 { font-size: 15px; font-weight: 600; }
.agent-detail-body { padding: 16px 24px; }
.agent-run { border: 1px solid var(--border); border-radius: 8px; margin-bottom: 12px; overflow: hidden; }
.agent-run-header {
  display: flex; align-items: center; justify-content: space-between;
  padding: 10px 14px; background: var(--surface); cursor: pointer; gap: 12px;
}
.agent-run-header:hover { background: var(--surface2); }
.agent-run-role { font-size: 11px; padding: 2px 8px; border-radius: 10px; font-weight: 500; }
.agent-run-role.implementer { background: var(--accent); color: #fff; }
.agent-run-role.reviewer { background: var(--purple); color: #fff; }
.agent-run-role.tester { background: var(--yellow); color: #000; }
.agent-run-role.auditor { background: var(--red); color: #fff; }
.agent-run-meta { font-size: 12px; color: var(--text-faint); }
.agent-run-body { display: none; }
.agent-run-body.open { display: block; }

/* Markdown rendered content */
.md-body { font-size: 13px; line-height: 1.6; color: var(--text); }
.md-body h1,.md-body h2,.md-body h3 { font-size: 14px; font-weight: 600; margin: 12px 0 6px; color: var(--text); }
.md-body p { margin: 6px 0; }
.md-body code { background: var(--surface2); padding: 1px 4px; border-radius: 3px; font-size: 12px; }
.md-body pre { background: var(--bg); border: 1px solid var(--border); border-radius: 6px; padding: 10px; overflow-x: auto; }
.md-body pre code { background: none; padding: 0; }
.md-body ul,.md-body ol { padding-left: 20px; margin: 6px 0; }
.md-body li { margin: 2px 0; }
.md-body blockquote { border-left: 3px solid var(--accent); padding-left: 12px; color: var(--text-dim); margin: 8px 0; }
</style>
</head>
<body>

<!-- Nav dock -->
<nav class="nav">
  <button class="nav-btn active" data-page="pipeline" onclick="go('pipeline')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>
    <span class="nav-label">Pipeline</span>
  </button>
  <button class="nav-btn" data-page="open" onclick="go('open')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="12" x2="16" y2="12"/></svg>
    <span class="nav-label">Open</span>
  </button>
  <button class="nav-btn" data-page="closed" onclick="go('closed')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>
    <span class="nav-label">Closed</span>
  </button>
  <button class="nav-btn" data-page="needs_input" onclick="go('needs_input')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/><line x1="12" y1="8" x2="12" y2="12"/><circle cx="12" cy="15" r="0.5" fill="currentColor"/></svg>
    <span class="nav-badge" id="nav-badge" style="display:none">0</span>
    <span class="nav-label">Needs Input</span>
  </button>
  <button class="nav-btn" data-page="agents" onclick="go('agents')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2a4 4 0 0 1 4 4v2a4 4 0 0 1-8 0V6a4 4 0 0 1 4-4z"/><path d="M6 21v-2a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v2"/><circle cx="19" cy="8" r="2" fill="var(--green)" stroke="none"/></svg>
    <span class="nav-badge" id="nav-badge-agents" style="display:none">0</span>
    <span class="nav-label">Agents</span>
  </button>
  <button class="nav-btn" data-page="services" onclick="go('services')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><circle cx="6" cy="6" r="1" fill="currentColor"/><circle cx="6" cy="18" r="1" fill="currentColor"/></svg>
    <span class="nav-label">Services</span>
  </button>
  <div class="nav-spacer"></div>
</nav>

<div class="main">
  <!-- ===== Pipeline page ===== -->
  <div id="page-pipeline" class="page active">
    <div class="header">
      <h1><span class="pulse"></span>Pipeline</h1>
      <div class="header-right">
        <span><span class="stat-val" id="h-active">-</span> in flight</span>
        <span style="font-size:11px;color:var(--text-faint)" id="h-ago">-</span>
      </div>
    </div>
    <div class="stats-bar" id="stats-bar"></div>
    <div class="nudge-bar">
      <button class="nudge-btn" id="nudge-btn" onclick="doNudge()">Nudge</button>
      <span id="nudge-countdown" style="font-size:12px;color:var(--text-faint);min-width:50px"></span>
      <span id="nudge-status">Auto-nudge every 5m</span>
    </div>
    <div class="pipeline" id="pipeline"></div>
    <div class="activity-panel">
      <div class="panel-header">Activity <span id="feed-count" style="font-size:11px;color:var(--text-faint)"></span></div>
      <div class="panel-body" id="activity-feed"></div>
    </div>
  </div>

  <!-- ===== Open tickets page ===== -->
  <div id="page-open" class="page">
    <div class="header">
      <h1>Open Tickets</h1>
      <div class="header-right">
        <span><span class="stat-val" id="h-open-count">-</span> tickets</span>
        <button class="nudge-btn" onclick="promoteAll()" style="margin-left:8px" title="Promote highest-severity open ticket per service to todo">Promote Top Per Service</button>
      </div>
    </div>
    <div id="open-list"></div>
  </div>

  <!-- ===== Closed tickets page ===== -->
  <div id="page-closed" class="page">
    <div class="header">
      <h1>Closed Tickets</h1>
      <div class="header-right">
        <span><span class="stat-val" id="h-closed-count">-</span> tickets</span>
      </div>
    </div>
    <div id="closed-list"></div>
  </div>

  <!-- ===== Services page ===== -->
  <div id="page-services" class="page">
    <div class="header">
      <h1>Services</h1>
      <div class="header-right">
        <span><span class="stat-val" id="h-svc-count">-</span> registered</span>
      </div>
    </div>
    <div id="services-list"></div>
  </div>

  <!-- ===== Needs Input page ===== -->
  <div id="page-needs_input" class="page">
    <div class="header">
      <h1 style="color:var(--red)">Needs Input</h1>
      <div class="header-right">
        <span><span class="stat-val" id="h-ni-count">-</span> waiting</span>
      </div>
    </div>
    <div id="needs-input-list"></div>
  </div>

  <!-- ===== Agents page ===== -->
  <div id="page-agents" class="page">
    <div class="header">
      <h1>Agents</h1>
      <div class="header-right">
        <span><span class="stat-val" id="h-agents-active">0</span> running</span>
        <span style="font-size:11px;color:var(--text-faint)" id="h-agents-queued">0 queued</span>
      </div>
    </div>
    <div id="agents-content"></div>
  </div>

  <!-- Agent detail panel (overlay within agents page) -->
  <div class="agent-detail-overlay" id="agent-detail-overlay" style="display:none">
    <div class="agent-detail-panel">
      <div class="agent-detail-header">
        <h2 id="agent-detail-title">Agent</h2>
        <button class="modal-close" onclick="closeAgentDetail()">&times;</button>
      </div>
      <div class="agent-detail-body" id="agent-detail-body"></div>
    </div>
  </div>
</div>

<!-- Modal -->
<div class="modal-overlay" id="modal-overlay" onclick="if(event.target===this)closeModal()">
  <div class="modal">
    <div class="modal-header">
      <h2 id="modal-title">Ticket</h2>
      <button class="modal-close" onclick="closeModal()">&times;</button>
    </div>
    <div class="modal-body" id="modal-body"></div>
  </div>
</div>

<script>
/* ---- Constants ---- */
const STAGES = ["todo","in_progress","to_review","under_review","to_test","testing","to_audit","auditing"];
const STAGE_LABELS = {
  todo:"Todo", in_progress:"In Progress", to_review:"To Review",
  under_review:"Under Review", to_test:"To Test", testing:"Testing",
  to_audit:"To Audit", auditing:"Auditing",
};
const ACTIVE_SET = new Set(["in_progress","under_review","testing","auditing"]);
const POLL_MS = 3000;
let lastUpdate = null;
let allTicketsCache = {};

/* ---- Helpers ---- */
function esc(s) { const d = document.createElement("div"); d.textContent = s||""; return d.innerHTML; }
function relTime(iso) {
  if (!iso) return "";
  const d = new Date(iso.endsWith("Z")||iso.includes("+")?iso:iso+"Z");
  const s = Math.floor((Date.now()-d)/1000);
  if (s<60) return s+"s ago"; if (s<3600) return Math.floor(s/60)+"m ago";
  if (s<86400) return Math.floor(s/3600)+"h ago"; return Math.floor(s/86400)+"d ago";
}
function formatTTL(sec) { if (sec==null) return ""; const m=Math.floor(sec/60),s=sec%60; return m+":"+String(s).padStart(2,"0"); }
function colorizeLog(t) {
  return t.replace(/^(.*pipeline step.*)/gm,'<span class="log-step">$1</span>')
    .replace(/^(.*spawning.*)/gm,'<span class="log-spawn">$1</span>')
    .replace(/^(.*error.*)/gim,'<span class="log-error">$1</span>')
    .replace(/^(.*pipeline complete.*)/gm,'<span class="log-done">$1</span>')
    .replace(/^(.*finished successfully.*)/gm,'<span class="log-done">$1</span>');
}
function renderAgentEvents(events) {
  let html = '<div class="modal-section"><h3>Agent Activity</h3><div class="agent-timeline">';
  for (const e of events) {
    if (e.type === "text") {
      html += `<div class="at-text md-body">${md(e.text)}</div>`;
    } else if (e.type === "tool_use") {
      const icon = {Read:"\u{1F4C4}",Edit:"\u{270F}\u{FE0F}",Write:"\u{1F4DD}",Bash:"\u{1F4BB}",Grep:"\u{1F50D}",Glob:"\u{1F4C2}",Agent:"\u{1F916}"}[e.tool]||"\u{1F527}";
      html += `<div class="at-tool"><span class="at-icon">${icon}</span><span class="at-tool-name">${esc(e.tool)}</span>${e.detail?`<span class="at-tool-detail">${esc(e.detail)}</span>`:""}</div>`;
    } else if (e.type === "tool_result") {
      html += `<div class="at-result ${e.ok?"at-ok":"at-err"}">${e.ok?"\u2713":"\u2717"}</div>`;
    } else if (e.type === "result") {
      const dur = e.duration_ms ? (e.duration_ms/1000).toFixed(1)+"s" : "";
      const cost = e.cost ? "$"+e.cost.toFixed(2) : "";
      const meta = [dur, cost, e.turns?e.turns+" turns":"", e.stop_reason].filter(Boolean).join(" \u00B7 ");
      html += `<div class="at-final"><div class="at-final-meta">${esc(meta)}</div>${e.result?`<div class="at-final-text">${esc(e.result)}</div>`:""}</div>`;
    }
  }
  html += '</div></div>';
  return html;
}
function ticketCard(t, extra="") {
  return `<div class="ticket" onclick="openTicket(${t.id})">
    <div class="ticket-id">#${t.id}</div>
    <div class="ticket-title">${esc(t.title)}</div>
    <div class="ticket-meta">
      <span class="badge badge-${t.type}">${t.type}</span>
      <span class="badge badge-${t.severity}">${t.severity}</span>
    </div>
    <div class="ticket-svc">${esc(t.service_name)}</div>
    ${t.ttl_remaining!=null?`<div class="ticket-ttl">TTL ${formatTTL(t.ttl_remaining)}</div>`:""}
    ${t.comment_count?`<div class="ticket-comments">${t.comment_count} comment${t.comment_count>1?"s":""}</div>`:""}
    ${extra}
  </div>`;
}

/* ---- Navigation ---- */
function go(page) {
  location.hash = page;
  document.querySelectorAll(".page").forEach(p => p.classList.remove("active"));
  document.getElementById("page-"+page).classList.add("active");
  document.querySelectorAll(".nav-btn[data-page]").forEach(b => {
    b.classList.toggle("active", b.dataset.page === page);
  });
  poll();
}
window.addEventListener("hashchange", () => {
  const h = location.hash.slice(1) || "pipeline";
  if (document.getElementById("page-"+h)) go(h);
});

/* ---- Render: Pipeline ---- */
function renderPipeline(data) {
  const el = document.getElementById("pipeline");
  el.innerHTML = STAGES.map(stage => {
    const tickets = data.stages[stage] || [];
    const cls = ACTIVE_SET.has(stage) ? "stage st-active" : "stage";
    return `<div class="${cls}">
      <div class="stage-header">${STAGE_LABELS[stage]} <span class="stage-count">${tickets.length}</span></div>
      <div class="stage-body">${tickets.length ? tickets.map(t=>ticketCard(t)).join("") : '<div style="color:var(--text-faint);font-size:12px;padding:8px;text-align:center">empty</div>'}</div>
    </div>`;
  }).join("");
  const total = Object.values(data.stages).reduce((a,b)=>a+b.length, 0);
  document.getElementById("h-active").textContent = total;
}

function renderActivity(data) {
  const el = document.getElementById("activity-feed");
  const items = data.comments.slice(0, 25);
  document.getElementById("feed-count").textContent = items.length ? `(${items.length})` : "";
  el.innerHTML = items.map(c => `
    <div class="activity-item" style="cursor:pointer" onclick="openTicket(${c.ticket_id})">
      <span class="activity-time">${relTime(c.created_at)}</span>
      <span class="activity-author">${esc(c.author||"anon")}</span>
      <span class="activity-ticket">on #${c.ticket_id} ${esc(c.ticket_title)}</span>
      <div class="activity-body">${esc(c.body)}</div>
    </div>
  `).join("") || '<div class="activity-item" style="color:var(--text-faint)">No activity yet</div>';
}

function renderStats(data) {
  const bar = document.getElementById("stats-bar");
  const sevC = {critical:"var(--red)",high:"#f85149",medium:"var(--yellow)",low:"var(--text-faint)"};
  const typC = {bug:"var(--red)",feature:"var(--accent)",task:"var(--text-dim)",improvement:"var(--purple)",question:"var(--yellow)",triage:"var(--text-faint)"};
  let chips = "";
  for (const [k,v] of Object.entries(data.severity_counts||{})) chips+=`<div class="stat-chip"><span class="dot" style="background:${sevC[k]||"var(--text-faint)"}"></span>${v} ${k}</div>`;
  for (const [k,v] of Object.entries(data.type_counts||{})) chips+=`<div class="stat-chip"><span class="dot" style="background:${typC[k]||"var(--text-faint)"}"></span>${v} ${k}</div>`;
  if (data.recent_comments_1h) chips+=`<div class="stat-chip"><span class="dot" style="background:var(--green)"></span>${data.recent_comments_1h} comments (1h)</div>`;
  bar.innerHTML = chips;
  // Update agents badge from stats (runs on every poll regardless of page)
  const agBadge = document.getElementById("nav-badge-agents");
  const ac = data.active_agents || 0;
  if (ac > 0) { agBadge.style.display = "flex"; agBadge.textContent = ac; }
  else { agBadge.style.display = "none"; }
}

/* ---- Render: Open tickets ---- */
function renderOpen(data) {
  document.getElementById("h-open-count").textContent = data.total;
  const el = document.getElementById("open-list");
  const names = Object.keys(data.groups).sort();
  if (!names.length) { el.innerHTML = '<div class="empty">No open tickets</div>'; return; }
  el.innerHTML = names.map(svc => {
    const tickets = data.groups[svc];
    return `<div class="group-section">
      <div class="group-header">${esc(svc)} <span class="group-count">${tickets.length} open</span></div>
      <div class="group-body">${tickets.map(t => `
        <div class="ticket-row" onclick="openTicket(${t.id})">
          <span class="ticket-id">#${t.id}</span>
          <span class="ticket-title">${esc(t.title)}</span>
          <span class="ticket-meta">
            <span class="badge badge-${t.type}">${t.type}</span>
            <span class="badge badge-${t.severity}">${t.severity}</span>
          </span>
          <span class="ticket-time">${relTime(t.created_at)}</span>
          <button class="btn-sm btn-green" onclick="event.stopPropagation();promote(${t.id},this)">Todo</button>
        </div>
      `).join("")}</div>
    </div>`;
  }).join("");
}

/* ---- Render: Closed tickets ---- */
function renderClosed(data) {
  document.getElementById("h-closed-count").textContent = data.total;
  const el = document.getElementById("closed-list");
  const names = Object.keys(data.groups).sort();
  if (!names.length) { el.innerHTML = '<div class="empty">No closed tickets</div>'; return; }
  el.innerHTML = names.map(svc => {
    const tickets = data.groups[svc];
    return `<div class="group-section">
      <div class="group-header">${esc(svc)} <span class="group-count">${tickets.length}</span></div>
      <div class="group-body">${tickets.map(t => `
        <div class="ticket-row" onclick="openTicket(${t.id})">
          <span class="ticket-id">#${t.id}</span>
          <span class="ticket-title">${esc(t.title)}</span>
          <span class="ticket-meta">
            <span class="badge badge-${t.status}">${t.status}</span>
            <span class="badge badge-${t.type}">${t.type}</span>
            <span class="badge badge-${t.severity}">${t.severity}</span>
          </span>
          <span class="ticket-time">${relTime(t.updated_at)}</span>
        </div>
      `).join("")}</div>
    </div>`;
  }).join("");
}

/* ---- Render: Services ---- */
function renderServices(data) {
  document.getElementById("h-svc-count").textContent = data.services.length;
  const el = document.getElementById("services-list");
  el.innerHTML = data.services.map(s => `
    <div class="service-card">
      <div class="service-card-header">
        <h3>${esc(s.name)}</h3>
        <div class="dispatch-ctrl">
          <span class="dispatch-label">Dispatch</span>
          <label class="toggle">
            <input type="checkbox" ${s.dispatch_enabled?"checked":""} onchange="toggleDispatch(${s.id},this)">
            <span class="slider"></span>
          </label>
          <span class="dispatch-label" style="margin-left:12px">Max</span>
          <select class="conc-select" onchange="setConcurrency(${s.id},this.value)">
            ${[1,2,3,4,5].map(n=>`<option value="${n}" ${(s.max_concurrency||1)===n?"selected":""}>${n}</option>`).join("")}
          </select>
        </div>
      </div>
      <div class="service-card-body">
        <div class="service-stat"><span>${s.open_tickets}</span>open</div>
        <div class="service-stat"><span>${s.todo_tickets}</span>todo</div>
        <div class="service-stat"><span>${s.active_tickets}</span>active</div>
        <div class="service-stat"><span>${s.total_tickets}</span>total</div>
      </div>
      <div class="service-detail">
        ${esc(s.description)}<br>
        <span style="color:var(--text-faint)">Owner:</span> ${esc(s.owner||"-")}
        &nbsp;&middot;&nbsp;
        <span style="color:var(--text-faint)">Path:</span> <code style="font-size:11px">${esc(s.workdir)}</code>
      </div>
    </div>
  `).join("") || '<div class="empty">No services registered</div>';
}

/* ---- Render: Needs Input ---- */
function renderNeedsInput(data) {
  document.getElementById("h-ni-count").textContent = data.total;
  // Update nav badge
  const badge = document.getElementById("nav-badge");
  if (data.total > 0) { badge.style.display = "flex"; badge.textContent = data.total; }
  else { badge.style.display = "none"; }

  const el = document.getElementById("needs-input-list");
  if (!data.tickets.length) { el.innerHTML = '<div class="empty">No tickets need input right now</div>'; return; }
  el.innerHTML = data.tickets.map(t => {
    const req = t.user_request;
    if (!req) return '';
    const formId = `form-${req.id}`;
    return `<div class="ni-card">
      <div class="ni-card-header" onclick="openTicket(${t.id})">
        <h3><span style="color:var(--text-faint)">#${t.id}</span> ${esc(t.title)}</h3>
        <div class="ni-meta">
          <span class="badge badge-${t.type}">${t.type}</span>
          <span class="badge badge-${t.severity}">${t.severity}</span>
          <span style="font-size:12px;color:var(--text-faint)">${esc(t.service_name)}</span>
        </div>
      </div>
      <div class="ni-reason">${esc(req.reason)}</div>
      <div class="ni-form" id="${formId}">
        ${renderFormFields(req.form_schema, formId)}
        <button class="ni-submit" onclick="submitForm(${req.id}, '${formId}')">Submit Response</button>
      </div>
    </div>`;
  }).join("");
}

function renderFormFields(fields, formId) {
  return fields.map(f => {
    const reqMark = (f.required !== false) ? ' <span class="req">*</span>' : '';
    const nameAttr = `${formId}-${f.name}`;
    let input = '';
    switch (f.type) {
      case 'text':
        input = `<input type="text" name="${nameAttr}" data-field="${f.name}">`;
        break;
      case 'textarea':
        input = `<textarea name="${nameAttr}" data-field="${f.name}"></textarea>`;
        break;
      case 'radio':
        input = `<div class="ni-radio-group">${(f.options||[]).map(opt =>
          `<label><input type="radio" name="${nameAttr}" value="${esc(opt)}" data-field="${f.name}"> ${esc(opt)}</label>`
        ).join("")}</div>`;
        break;
      case 'select':
        input = `<select name="${nameAttr}" data-field="${f.name}">
          <option value="">-- select --</option>
          ${(f.options||[]).map(opt => `<option value="${esc(opt)}">${esc(opt)}</option>`).join("")}
        </select>`;
        break;
      case 'multiselect':
        input = `<div class="ni-check-group">${(f.options||[]).map(opt =>
          `<label><input type="checkbox" name="${nameAttr}" value="${esc(opt)}" data-field="${f.name}" data-multi="1"> ${esc(opt)}</label>`
        ).join("")}</div>`;
        break;
      case 'checkbox':
        input = `<div class="ni-checkbox-single"><input type="checkbox" name="${nameAttr}" data-field="${f.name}" data-bool="1"> <span>${esc(f.label)}</span></div>`;
        return `<div class="ni-field">${input}</div>`;
    }
    return `<div class="ni-field"><label>${esc(f.label)}${reqMark}</label>${input}</div>`;
  }).join("");
}

async function submitForm(requestId, formId) {
  const container = document.getElementById(formId);
  const btn = container.querySelector(".ni-submit");
  btn.disabled = true; btn.textContent = "Submitting...";

  const response = {};
  // Collect text/textarea/select
  container.querySelectorAll("input[type=text], textarea, select").forEach(el => {
    const field = el.dataset.field;
    if (field) response[field] = el.value;
  });
  // Collect radio
  container.querySelectorAll("input[type=radio]:checked").forEach(el => {
    const field = el.dataset.field;
    if (field) response[field] = el.value;
  });
  // Collect multiselect checkboxes
  const multiFields = {};
  container.querySelectorAll("input[data-multi]:checked").forEach(el => {
    const field = el.dataset.field;
    if (!multiFields[field]) multiFields[field] = [];
    multiFields[field].push(el.value);
  });
  for (const [k,v] of Object.entries(multiFields)) response[k] = v;
  // Collect boolean checkboxes
  container.querySelectorAll("input[data-bool]").forEach(el => {
    const field = el.dataset.field;
    if (field) response[field] = el.checked;
  });

  try {
    const res = await fetch(`/api/user_requests/${requestId}/respond`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({response}),
    }).then(r => r.json());
    if (res.ok) { btn.textContent = "Submitted!"; btn.style.background = "var(--green)"; poll(); }
    else { btn.textContent = "Error: " + (res.error||""); btn.disabled = false; }
  } catch(e) { btn.textContent = "Error"; btn.disabled = false; }
}

/* ---- Actions ---- */
async function promote(ticketId, btn) {
  btn.disabled = true; btn.textContent = "...";
  try {
    const res = await fetch(`/api/tickets/${ticketId}/promote`, {method:"POST"}).then(r=>r.json());
    if (res.ok) { btn.textContent = "Done"; poll(); }
    else { btn.textContent = "Err"; }
  } catch(e) { btn.textContent = "Err"; }
}

async function promoteAll() {
  const res = await fetch("/api/tickets/open").then(r=>r.json());
  const groups = res.groups||{};
  for (const [svc, tickets] of Object.entries(groups)) {
    if (tickets.length) {
      await fetch(`/api/tickets/${tickets[0].id}/promote`, {method:"POST"});
    }
  }
  poll();
}

async function toggleDispatch(serviceId, el) {
  try {
    const res = await fetch("/api/services/"+serviceId+"/dispatch",{method:"POST"}).then(r=>r.json());
    if (!res.ok) el.checked = !el.checked;
  } catch(e) { el.checked = !el.checked; }
}
async function setConcurrency(serviceId, val) {
  try {
    await fetch("/api/services/"+serviceId+"/concurrency",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({max_concurrency:parseInt(val)})});
  } catch(e) {}
}

async function doNudge() {
  const btn = document.getElementById("nudge-btn");
  btn.disabled = true; btn.textContent = "Nudging...";
  try {
    const res = await fetch("/api/nudge", {method:"POST"}).then(r=>r.json());
    if (res.ok && res.results.length) {
      document.getElementById("nudge-status").textContent =
        "Nudged: " + res.results.map(r => r.error ? r.error : `#${r.ticket_id} (${r.service})`).join(", ");
    } else {
      document.getElementById("nudge-status").textContent = "No actionable tickets to nudge";
    }
    nudgeLastRun = new Date();
  } catch(e) {
    document.getElementById("nudge-status").textContent = "Nudge failed";
  }
  btn.disabled = false; btn.textContent = "Nudge";
  setTimeout(poll, 2000);
}

/* ---- Modal ---- */
async function openTicket(id) {
  const overlay = document.getElementById("modal-overlay");
  const title = document.getElementById("modal-title");
  const body = document.getElementById("modal-body");
  title.textContent = `Ticket #${id}`;
  body.innerHTML = '<div style="padding:20px;color:var(--text-faint)">Loading...</div>';
  overlay.classList.add("open");

  const [pipeRes, openRes, closedRes, logRes, commRes] = await Promise.all([
    fetch("/api/pipeline").then(r=>r.json()),
    fetch("/api/tickets/open").then(r=>r.json()),
    fetch("/api/tickets/closed").then(r=>r.json()),
    fetch(`/api/logs/${id}`).then(r=>r.json()),
    fetch(`/api/comments/${id}`).then(r=>r.json()),
  ]);

  // Find ticket across all endpoints
  let ticket = null;
  for (const st of Object.values(pipeRes.stages||{})) { const f=st.find(t=>t.id===id); if(f){ticket=f;break;} }
  if (!ticket) for (const g of Object.values(openRes.groups||{})) { const f=g.find(t=>t.id===id); if(f){ticket=f;break;} }
  if (!ticket) for (const g of Object.values(closedRes.groups||{})) { const f=g.find(t=>t.id===id); if(f){ticket=f;break;} }
  if (!ticket) { body.innerHTML='<div style="padding:20px">Ticket not found</div>'; return; }

  title.textContent = `#${id} — ${ticket.title}`;
  let html = '<div class="modal-section"><div class="detail-grid">';
  const badged = new Set(["Status","Type","Severity"]);
  const fields = [
    ["Status",ticket.status],["Type",ticket.type],["Severity",ticket.severity],
    ["Service",ticket.service_name],["Reporter",ticket.reporter||"-"],
    ["Requester",ticket.requester||"-"],["Assignee",ticket.assignee||"-"],
    ["Blocked By",ticket.blocked_by?`#${ticket.blocked_by}`:"none"],
    ["Source Hash",ticket.source_hash?ticket.source_hash.substring(0,10):"-"],
    ["Commit Hash",ticket.commit_hash||"-"],
    ["Created",relTime(ticket.created_at)],["Updated",relTime(ticket.updated_at)],
  ];
  if (ticket.ttl_remaining!=null) fields.push(["TTL",formatTTL(ticket.ttl_remaining)]);
  for (const [l,v] of fields) {
    const val = badged.has(l) ? `<span class="badge badge-${v}">${esc(String(v))}</span>` : esc(String(v));
    html+=`<div class="detail-card"><span class="detail-label">${esc(l)}</span><span class="detail-val">${val}</span></div>`;
  }
  html+='</div></div>';
  if (ticket.body) html+=`<div class="modal-section"><div class="body-full md-body">${md(ticket.body)}</div></div>`;

  if (logRes.dispatch) html+=`<div class="modal-section"><h3>Dispatch Log</h3><div class="log-block">${colorizeLog(esc(logRes.dispatch))}</div></div>`;
  if (logRes.agent_events) html+=renderAgentEvents(logRes.agent_events);
  else if (logRes.ticket) html+=`<div class="modal-section"><h3>Agent Output</h3><div class="log-block">${colorizeLog(esc(logRes.ticket))}</div></div>`;

  const comments = commRes.comments||[];
  if (comments.length) {
    html+=`<div class="modal-section"><h3>Comments (${comments.length})</h3>`;
    for (const c of comments) html+=`<div class="comment-item"><span class="comment-author">${esc(c.author||"anon")}</span><span class="comment-time">${relTime(c.created_at)}</span><div class="comment-body md-body">${md(c.body)}</div></div>`;
    html+='</div>';
  }
  body.innerHTML = html;
}

function closeModal() { document.getElementById("modal-overlay").classList.remove("open"); }
document.addEventListener("keydown", e => { if (e.key==="Escape") { closeModal(); closeAgentDetail(); } });

/* ---- Markdown helper ---- */
function md(text) {
  if (!text) return "";
  try { return typeof marked !== "undefined" ? marked.parse(text) : esc(text); }
  catch(e) { return esc(text); }
}

/* ---- Render: Agents ---- */
let agentTailInterval = null;
let agentTailOffset = 0;
let agentTailTicketId = null;

function renderAgents(data) {
  document.getElementById("h-agents-active").textContent = data.active.length;
  document.getElementById("h-agents-queued").textContent = data.queued.length + " queued";
  // Update nav badge
  const badge = document.getElementById("nav-badge-agents");
  if (data.active.length > 0) { badge.style.display = "flex"; badge.textContent = data.active.length; }
  else { badge.style.display = "none"; }

  const el = document.getElementById("agents-content");
  let html = "";

  // Active agents
  if (data.active.length) {
    html += '<div class="agent-section"><h3>Running</h3>';
    for (const t of data.active) {
      const roleMap = {in_progress:"implementer",under_review:"reviewer",testing:"tester",auditing:"auditor"};
      const role = roleMap[t.status] || t.status;
      html += `<div class="agent-card" onclick="openAgentDetail(${t.id})">
        <div class="agent-card-header">
          <span class="agent-id"><span class="agent-pulse"></span>#${t.id}</span>
          <span class="agent-title">${esc(t.title)}</span>
          <span class="agent-meta">
            <span class="badge badge-${t.severity}">${t.severity}</span>
            <span class="agent-role ${role}">${role}</span>
            <span style="font-size:11px;color:var(--text-faint)">${esc(t.service_name)}</span>
          </span>
        </div>
        ${t.log_size ? `<div class="agent-card-preview">${(t.log_size/1024).toFixed(1)}KB log</div>` : ""}
      </div>`;
    }
    html += "</div>";
  }

  // Queued
  if (data.queued.length) {
    html += '<div class="agent-section"><h3>Queued</h3>';
    for (const t of data.queued) {
      html += `<div class="agent-card" onclick="openAgentDetail(${t.id})" style="opacity:0.7">
        <div class="agent-card-header">
          <span class="agent-id">#${t.id}</span>
          <span class="agent-title">${esc(t.title)}</span>
          <span class="agent-meta">
            <span class="badge badge-${t.status}">${t.status}</span>
            <span class="badge badge-${t.severity}">${t.severity}</span>
            <span style="font-size:11px;color:var(--text-faint)">${esc(t.service_name)}</span>
          </span>
        </div>
      </div>`;
    }
    html += "</div>";
  }

  // Recent
  if (data.recent.length) {
    html += '<div class="agent-section"><h3>Recent</h3>';
    for (const t of data.recent) {
      html += `<div class="agent-card" onclick="openAgentDetail(${t.id})">
        <div class="agent-card-header">
          <span class="agent-id">#${t.id}</span>
          <span class="agent-title">${esc(t.title)}</span>
          <span class="agent-meta">
            <span class="badge badge-${t.status}">${t.status}</span>
            <span class="badge badge-${t.severity}">${t.severity}</span>
            <span style="font-size:11px;color:var(--text-faint)">${esc(t.service_name)} &middot; ${relTime(t.updated_at)}</span>
          </span>
        </div>
        ${t.has_log ? `<div class="agent-card-preview">${(t.log_size/1024).toFixed(1)}KB log</div>` : ""}
      </div>`;
    }
    html += "</div>";
  }

  if (!data.active.length && !data.queued.length && !data.recent.length) {
    html = '<div class="empty">No agent activity yet</div>';
  }
  el.innerHTML = html;
}

async function openAgentDetail(ticketId) {
  const overlay = document.getElementById("agent-detail-overlay");
  const title = document.getElementById("agent-detail-title");
  const body = document.getElementById("agent-detail-body");
  overlay.style.display = "block";
  title.textContent = `Agent — Ticket #${ticketId}`;
  body.innerHTML = '<div style="padding:20px;color:var(--text-faint)">Loading...</div>';

  // Stop any existing tail
  if (agentTailInterval) { clearInterval(agentTailInterval); agentTailInterval = null; }
  agentTailTicketId = ticketId;
  agentTailOffset = 0;

  try {
    const res = await fetch(`/api/agents/${ticketId}/events`).then(r => r.json());
    agentTailOffset = res.new_offset || 0;
    renderAgentDetail(res, body);

    // Start live tailing if this ticket is active
    agentTailInterval = setInterval(async () => {
      try {
        const tail = await fetch(`/api/agents/${agentTailTicketId}/events?offset=${agentTailOffset}`).then(r => r.json());
        if (tail.new_offset > agentTailOffset) {
          agentTailOffset = tail.new_offset;
          appendAgentEvents(tail.events, body);
        }
      } catch(e) {}
    }, 2000);
  } catch(e) {
    body.innerHTML = '<div style="padding:20px;color:var(--red)">Failed to load agent data</div>';
  }
}

function renderAgentDetail(res, body) {
  let html = "";

  // Dispatch log
  if (res.dispatch) {
    html += `<div class="agent-run" style="margin-bottom:16px">
      <div class="agent-run-header" onclick="this.nextElementSibling.classList.toggle('open')">
        <span><span class="agent-run-role" style="background:var(--surface2);color:var(--text)">dispatch</span> Pipeline orchestrator</span>
        <span class="agent-run-meta">&#9660;</span>
      </div>
      <div class="agent-run-body"><div style="padding:12px"><div class="log-block">${colorizeLog(esc(res.dispatch))}</div></div></div>
    </div>`;
  }

  // Runs (full history)
  if (res.runs && res.runs.length) {
    for (let i = 0; i < res.runs.length; i++) {
      const run = res.runs[i];
      const isLast = i === res.runs.length - 1;
      const roleCls = run.role || "unknown";
      const meta = [];
      if (run.result) {
        if (run.result.duration_ms) meta.push((run.result.duration_ms/1000).toFixed(1) + "s");
        if (run.result.cost) meta.push("$" + run.result.cost.toFixed(2));
        if (run.result.turns) meta.push(run.result.turns + " turns");
        if (run.result.stop_reason) meta.push(run.result.stop_reason);
      }
      html += `<div class="agent-run">
        <div class="agent-run-header" onclick="this.nextElementSibling.classList.toggle('open')">
          <span><span class="agent-run-role ${roleCls}">${esc(run.role)}</span> Run ${i+1}${run.model ? " &middot; " + esc(run.model) : ""}</span>
          <span class="agent-run-meta">${meta.join(" &middot; ")} &#9660;</span>
        </div>
        <div class="agent-run-body${isLast ? " open" : ""}">
          <div style="padding:12px" id="agent-run-events-${i}">
            ${renderRunEvents(run.events)}
            ${run.result ? renderRunResult(run.result) : '<div style="color:var(--green);font-size:12px;padding:8px">&#9679; Running...</div>'}
          </div>
        </div>
      </div>`;
    }
  } else if (res.events && res.events.length) {
    // No runs parsed, show flat events
    html += '<div class="agent-run"><div class="agent-run-header" onclick="this.nextElementSibling.classList.toggle(\'open\')"><span>Agent Activity</span><span class="agent-run-meta">&#9660;</span></div>';
    html += `<div class="agent-run-body open"><div style="padding:12px" id="agent-events-flat">${renderRunEvents(res.events)}</div></div></div>`;
  } else if (res.raw) {
    // Plain text log
    html += `<div class="log-block">${colorizeLog(esc(res.raw))}</div>`;
  } else {
    html += '<div class="empty">No agent output yet. Waiting for agent to start...</div>';
  }

  body.innerHTML = html;
}

function renderRunEvents(events) {
  if (!events || !events.length) return "";
  let html = '<div class="agent-timeline">';
  for (const e of events) {
    if (e.type === "text") {
      html += `<div class="at-text md-body">${md(e.text)}</div>`;
    } else if (e.type === "tool_use") {
      const icon = {Read:"\u{1F4C4}",Edit:"\u{270F}\u{FE0F}",Write:"\u{1F4DD}",Bash:"\u{1F4BB}",Grep:"\u{1F50D}",Glob:"\u{1F4C2}",Agent:"\u{1F916}"}[e.tool]||"\u{1F527}";
      html += `<div class="at-tool"><span class="at-icon">${icon}</span><span class="at-tool-name">${esc(e.tool)}</span>${e.detail?`<span class="at-tool-detail">${esc(e.detail)}</span>`:""}</div>`;
    } else if (e.type === "tool_result") {
      html += `<div class="at-result ${e.ok?"at-ok":"at-err"}">${e.ok?"\u2713":"\u2717"}</div>`;
    }
  }
  html += "</div>";
  return html;
}

function renderRunResult(result) {
  const meta = [];
  if (result.duration_ms) meta.push((result.duration_ms/1000).toFixed(1) + "s");
  if (result.cost) meta.push("$" + result.cost.toFixed(2));
  if (result.turns) meta.push(result.turns + " turns");
  if (result.stop_reason) meta.push(result.stop_reason);
  let html = `<div class="at-final"><div class="at-final-meta">${esc(meta.join(" \u00B7 "))}</div>`;
  if (result.text) html += `<div class="at-final-text md-body">${md(result.text)}</div>`;
  html += "</div>";
  return html;
}

function appendAgentEvents(events, body) {
  if (!events || !events.length) return;
  // Find the last open run-body events container, or flat container
  let container = body.querySelector(".agent-run-body.open .agent-timeline:last-child");
  if (!container) {
    container = body.querySelector("#agent-events-flat .agent-timeline");
  }
  if (!container) {
    // Create a new timeline section
    const wrapper = document.createElement("div");
    wrapper.className = "agent-run";
    wrapper.innerHTML = '<div class="agent-run-body open"><div style="padding:12px"><div class="agent-timeline" id="agent-tail-timeline"></div></div></div>';
    body.appendChild(wrapper);
    container = wrapper.querySelector(".agent-timeline");
  }
  const fragment = document.createElement("div");
  fragment.innerHTML = renderRunEvents(events);
  const timeline = fragment.querySelector(".agent-timeline");
  if (timeline) {
    while (timeline.firstChild) container.appendChild(timeline.firstChild);
  }
  // Auto-scroll to bottom
  const overlay = document.getElementById("agent-detail-overlay");
  overlay.scrollTop = overlay.scrollHeight;
}

function closeAgentDetail() {
  document.getElementById("agent-detail-overlay").style.display = "none";
  if (agentTailInterval) { clearInterval(agentTailInterval); agentTailInterval = null; }
  agentTailTicketId = null;
  agentTailOffset = 0;
}

/* ---- Polling ---- */
async function poll() {
  try {
    const page = location.hash.slice(1) || "pipeline";
    // Always fetch stats + badge count
    const fetches = [
      fetch("/api/stats").then(r=>r.json()),
      fetch("/api/tickets/needs_input/count").then(r=>r.json()),
    ];
    if (page === "pipeline") {
      fetches.push(fetch("/api/pipeline").then(r=>r.json()));
      fetches.push(fetch("/api/activity").then(r=>r.json()));
    } else if (page === "open") {
      fetches.push(fetch("/api/tickets/open").then(r=>r.json()));
    } else if (page === "closed") {
      fetches.push(fetch("/api/tickets/closed").then(r=>r.json()));
    } else if (page === "services") {
      fetches.push(fetch("/api/services").then(r=>r.json()));
    } else if (page === "needs_input") {
      fetches.push(fetch("/api/tickets/needs_input").then(r=>r.json()));
    } else if (page === "agents") {
      fetches.push(fetch("/api/agents").then(r=>r.json()));
    }
    const results = await Promise.all(fetches);
    renderStats(results[0]);
    // Update badge from count endpoint
    const niCount = results[1].count || 0;
    const badge = document.getElementById("nav-badge");
    if (niCount > 0) { badge.style.display = "flex"; badge.textContent = niCount; }
    else { badge.style.display = "none"; }

    if (page === "pipeline") { renderPipeline(results[2]); renderActivity(results[3]); }
    else if (page === "open") { renderOpen(results[2]); }
    else if (page === "closed") { renderClosed(results[2]); }
    else if (page === "services") { renderServices(results[2]); }
    else if (page === "needs_input") { renderNeedsInput(results[2]); }
    else if (page === "agents") { renderAgents(results[2]); }
    lastUpdate = new Date();
    document.getElementById("h-ago").textContent = "just now";
  } catch(e) {
    document.getElementById("h-ago").textContent = "error";
  }
}

// Nudge countdown state
let nudgeLastRun = null;
let nudgeInterval = 300;

async function fetchNudgeStatus() {
  try {
    const res = await fetch("/api/nudge/status").then(r=>r.json());
    if (res.last_run) nudgeLastRun = new Date(res.last_run.endsWith("Z")||res.last_run.includes("+")?res.last_run:res.last_run+"Z");
    if (res.interval) nudgeInterval = res.interval;
  } catch(e) {}
}

function updateNudgeCountdown() {
  const el = document.getElementById("nudge-countdown");
  if (!nudgeLastRun) { el.textContent = ""; return; }
  const elapsed = Math.floor((Date.now() - nudgeLastRun) / 1000);
  const remaining = Math.max(0, nudgeInterval - elapsed);
  const m = Math.floor(remaining / 60);
  const s = remaining % 60;
  el.textContent = remaining <= 0 ? "nudging..." : m + ":" + String(s).padStart(2, "0");
}

setInterval(() => {
  if (lastUpdate) {
    const s = Math.floor((Date.now()-lastUpdate)/1000);
    document.getElementById("h-ago").textContent = s<5?"just now":s+"s ago";
  }
  updateNudgeCountdown();
}, 1000);

// Init
(function() {
  const h = location.hash.slice(1);
  if (h && document.getElementById("page-"+h)) go(h); else go("pipeline");
  fetchNudgeStatus();
  setInterval(fetchNudgeStatus, 30000);
})();
setInterval(poll, POLL_MS);
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return DASHBOARD_HTML


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backlog Pipeline Dashboard")
    parser.add_argument("--port", type=int, default=5555)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    # Start nudge background thread
    t = threading.Thread(target=nudge_loop, daemon=True)
    t.start()

    print(f"Dashboard: http://{args.host}:{args.port}")
    print(f"Nudge interval: {NUDGE_INTERVAL}s")
    app.run(host=args.host, port=args.port, debug=False)
