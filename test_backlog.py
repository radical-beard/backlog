# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "mcp[cli]>=1.0.0",
#     "aiosqlite>=0.20.0",
# ]
# ///
"""Quick functional test for the backlog MCP server tools."""

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

TEST_DB = "/tmp/backlog_test.db"

# Remove it if it exists so we start clean
try:
    os.unlink(TEST_DB)
except FileNotFoundError:
    pass

# We need to import the module's functions. Since server.py uses top-level
# argparse, we patch sys.argv first.
sys.argv = ["server.py"]

import importlib.util
spec = importlib.util.spec_from_file_location("server", os.path.join(os.path.dirname(__file__), "server.py"))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

# Point at the test DB instead of the real one
server.DB_PATH = TEST_DB


async def main():
    # Setup: create a temp git repo for test services
    import subprocess as _subprocess
    import tempfile as _tempfile
    _test_repo = _tempfile.mkdtemp(prefix="backlog_test_repo_")
    _subprocess.run(["git", "init", _test_repo], capture_output=True)
    _subprocess.run(["git", "-C", _test_repo, "commit", "--allow-empty", "-m", "init"], capture_output=True)
    _test_head = _subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=_test_repo, capture_output=True, text=True,
    ).stdout.strip()

    # 1. Register
    r = json.loads(await server.backlog_register("test-auth", "Authentication service", workdir=_test_repo, owner="auth-team", tags=["auth", "login"]))
    assert r["ok"], f"register failed: {r}"
    sid = r["service"]["id"]
    print(f"[PASS] registered service id={sid}")

    r = json.loads(await server.backlog_register("bad-concurrency", "Bad service", workdir=_test_repo, max_concurrency=0))
    assert not r["ok"] and "max_concurrency" in r["error"]
    print("[PASS] register rejects max_concurrency < 1")

    # 2. Search
    r = json.loads(await server.backlog_search("auth"))
    assert r["ok"] and len(r["results"]) > 0
    print(f"[PASS] search found {len(r['results'])} service(s)")

    # 3. Submit (default type=triage)
    r = json.loads(await server.backlog_submit(sid, "Login broken", "Returns 500", severity="high", reporter="test-agent", context="stack trace here"))
    assert r["ok"]
    tid = r["ticket"]["id"]
    assert r["ticket"]["type"] == "triage", f"expected type=triage, got {r['ticket']['type']}"
    assert r["ticket"]["status"] == "open"
    print(f"[PASS] submitted ticket #{tid} with type=triage")

    # 4. Submit with explicit type and status
    r = json.loads(await server.backlog_submit(sid, "Add OAuth2 support", "Need OAuth2 flow", type="feature", severity="medium", status="todo", assignee="auth-agent"))
    assert r["ok"]
    tid2 = r["ticket"]["id"]
    assert r["ticket"]["type"] == "feature"
    assert r["ticket"]["status"] == "todo"
    assert r["ticket"]["assignee"] == "auth-agent"
    print(f"[PASS] submitted ticket #{tid2} with type=feature, status=todo, assignee=auth-agent")

    # 5. Submit a bug
    r = json.loads(await server.backlog_submit(sid, "Token expiry off by one", type="bug", severity="critical", reporter="qa-agent"))
    assert r["ok"]
    tid3 = r["ticket"]["id"]
    assert r["ticket"]["type"] == "bug"
    print(f"[PASS] submitted ticket #{tid3} with type=bug")

    # 6. Pull returns single highest-severity oldest ticket
    #    We have: tid (high/open), tid2 (medium/todo), tid3 (critical/open)
    #    Should pull tid3 (critical)
    r = json.loads(await server.backlog_pull())
    assert r["ok"] and r["ticket"] is not None
    assert r["ticket"]["id"] == tid3, f"expected critical ticket #{tid3}, got #{r['ticket']['id']}"
    assert r["ticket"]["severity"] == "critical"
    print(f"[PASS] pull returns highest-severity ticket (critical)")

    # 7. Pull with type filter
    r = json.loads(await server.backlog_pull(type="feature"))
    assert r["ok"]
    assert r["ticket"]["id"] == tid2
    print(f"[PASS] pull filtered by type=feature")

    # 8. Pull with severity filter
    r = json.loads(await server.backlog_pull(severity="high"))
    assert r["ok"]
    assert r["ticket"]["id"] == tid
    print(f"[PASS] pull filtered by severity=high")

    # 9. Pull with assignee filter
    r = json.loads(await server.backlog_pull(assignee="auth-agent"))
    assert r["ok"]
    assert r["ticket"]["id"] == tid2
    print(f"[PASS] pull filtered by assignee")

    # 10. Pull with service_name filter
    r = json.loads(await server.backlog_pull(service_name="test-auth"))
    assert r["ok"]
    assert r["ticket"]["severity"] == "critical"
    print(f"[PASS] pull filtered by service_name returns highest severity")

    # 11. Pull excludes in_progress, done, closed
    await server.backlog_update(tid3, status="in_progress", force=True)
    r = json.loads(await server.backlog_pull())
    assert r["ok"]
    assert r["ticket"]["id"] == tid, f"expected #{tid} (high), got #{r['ticket']['id']} — critical should be excluded (in_progress)"
    await server.backlog_update(tid3, status="open", force=True)  # restore for later tests
    print(f"[PASS] pull skips in_progress tickets")

    # 12. Pull returns None when nothing available
    # Move all tickets out of pullable states temporarily
    await server.backlog_update(tid, status="done", force=True)
    await server.backlog_update(tid2, status="done", force=True)
    await server.backlog_update(tid3, status="done", force=True)
    r = json.loads(await server.backlog_pull())
    assert r["ok"] and r["ticket"] is None
    print(f"[PASS] pull returns None when no tickets available")
    # Restore
    await server.backlog_update(tid, status="open", force=True)
    await server.backlog_update(tid2, status="todo", force=True)
    await server.backlog_update(tid3, status="open", force=True)

    # 13. Pull picks oldest when same severity
    r = json.loads(await server.backlog_submit(sid, "Another high ticket", severity="high", status="open"))
    tid_high2 = r["ticket"]["id"]
    r = json.loads(await server.backlog_pull(severity="high"))
    assert r["ok"]
    assert r["ticket"]["id"] == tid, f"expected older ticket #{tid}, got #{r['ticket']['id']}"
    await server.backlog_update(tid_high2, status="closed", commit_hash="abc1234", force=True)  # clean up
    print(f"[PASS] pull picks oldest ticket at same severity")

    # 15. Update — change status through the lifecycle (valid transitions)
    r = json.loads(await server.backlog_update(tid, status="todo"))
    assert r["ok"] and r["ticket"]["status"] == "todo"
    print(f"[PASS] updated ticket #{tid} to todo")

    r = json.loads(await server.backlog_update(tid, status="in_progress"))
    assert r["ok"] and r["ticket"]["status"] == "in_progress"
    print(f"[PASS] updated ticket #{tid} to in_progress")

    # in_progress -> done is NOT valid (must go through review/test)
    r = json.loads(await server.backlog_update(tid, status="done"))
    assert not r["ok"] and "Invalid transition" in r["error"]
    print(f"[PASS] in_progress -> done rejected by state machine")

    # Follow valid pipeline: in_progress -> to_review -> ... -> done
    await server.backlog_update(tid, status="to_review")
    await server.backlog_update(tid, status="under_review")
    await server.backlog_update(tid, status="to_test")
    await server.backlog_update(tid, status="testing")
    r = json.loads(await server.backlog_update(tid, status="done"))
    assert r["ok"] and r["ticket"]["status"] == "done"
    print(f"[PASS] updated ticket #{tid} to done via full pipeline")

    # 16. Update — change type
    r = json.loads(await server.backlog_update(tid, type="bug"))
    assert r["ok"] and r["ticket"]["type"] == "bug"
    print(f"[PASS] updated ticket #{tid} type to bug")

    # 17. Update — change assignee
    r = json.loads(await server.backlog_update(tid2, assignee="new-agent"))
    assert r["ok"] and r["ticket"]["assignee"] == "new-agent"
    print(f"[PASS] updated ticket #{tid2} assignee")

    # 18. Update — change title
    r = json.loads(await server.backlog_update(tid, title="Login broken (confirmed)"))
    assert r["ok"] and r["ticket"]["title"] == "Login broken (confirmed)"
    print(f"[PASS] updated ticket #{tid} title")

    # 19. Update — close a ticket requires commit_hash
    # First move tid3 to done via staleness shortcut (open -> done is valid)
    await server.backlog_update(tid3, status="done")
    r = json.loads(await server.backlog_update(tid3, status="closed"))
    assert not r["ok"] and "commit_hash" in r["error"]
    print(f"[PASS] closing without commit_hash rejected")

    r = json.loads(await server.backlog_update(tid3, status="closed", commit_hash="deadbeef1234"))
    assert r["ok"] and r["ticket"]["status"] == "closed"
    assert r["ticket"]["commit_hash"] == "deadbeef1234"
    print(f"[PASS] closed ticket #{tid3} with commit_hash")

    # 21. Report (one-shot) with type
    r = json.loads(await server.backlog_report("auth", "Token refresh fails", "Tokens expire immediately", type="bug", severity="medium", reporter="dogfood-agent"))
    assert r["ok"]
    assert r["type"] == "bug"
    print(f"[PASS] report created ticket #{r['ticket_id']} with type=bug against {r['service']}")

    # 22. Report against unknown service
    r = json.loads(await server.backlog_report("nonexistent-xyz", "Something broke"))
    assert not r["ok"]
    assert "available_services" in r
    print(f"[PASS] report against unknown service returns available list")

    # 23. Search with tickets
    r = json.loads(await server.backlog_search("auth", include_tickets=True))
    assert r["ok"] and len(r["results"][0]["open_tickets"]) > 0
    print(f"[PASS] search with include_tickets works")

    # 24. Validation — invalid type
    r = json.loads(await server.backlog_submit(sid, "Bad type", type="invalid"))
    assert not r["ok"] and "type" in r["error"]
    print(f"[PASS] invalid type rejected")

    # 25. Validation — invalid status
    r = json.loads(await server.backlog_update(tid, status="invalid"))
    assert not r["ok"] and "status" in r["error"]
    print(f"[PASS] invalid status rejected")

    # --- Comments ---

    # 27. Add a comment to a ticket
    r = json.loads(await server.backlog_comment(tid, "Investigating root cause", author="debug-agent"))
    assert r["ok"]
    assert r["comment"]["body"] == "Investigating root cause"
    assert r["comment"]["author"] == "debug-agent"
    assert r["total_comments"] == 1
    print(f"[PASS] added comment to ticket #{tid}")

    # 28. Add another comment
    r = json.loads(await server.backlog_comment(tid, "Found the issue — bad config", author="debug-agent"))
    assert r["ok"]
    assert r["comment"]["body"] == "Found the issue — bad config"
    assert r["total_comments"] == 2
    print(f"[PASS] added second comment to ticket #{tid}")

    # 29. Read comments (paginated)
    r = json.loads(await server.backlog_comments(tid))
    assert r["ok"]
    assert r["total"] == 2
    # Should be in chronological order
    assert r["comments"][0]["body"] == "Investigating root cause"
    assert r["comments"][1]["body"] == "Found the issue — bad config"
    print(f"[PASS] read {r['total']} comments on ticket #{tid}")

    # 30. Comment on nonexistent ticket
    r = json.loads(await server.backlog_comment(9999, "Hello"))
    assert not r["ok"]
    print(f"[PASS] comment on nonexistent ticket rejected")

    # 31. Read comments on nonexistent ticket
    r = json.loads(await server.backlog_comments(9999))
    assert not r["ok"]
    print(f"[PASS] read comments on nonexistent ticket rejected")

    # 31b. Pull includes comment_count (tid is done, tid3 is closed, so pull returns tid2 which has 0 comments)
    # First add a comment to tid2 so we can verify
    await server.backlog_comment(tid2, "test comment for count", author="test")
    r = json.loads(await server.backlog_pull(assignee="new-agent"))
    assert r["ok"] and r["ticket"] is not None
    assert r["ticket"]["id"] == tid2
    assert r["ticket"]["comment_count"] == 1, f"expected 1 comment, got {r['ticket']['comment_count']}"
    print(f"[PASS] pull includes comment_count")

    # --- TTL for in_progress ---

    # 32. in_progress_since is set when moving to in_progress
    r = json.loads(await server.backlog_submit(sid, "TTL test ticket", type="bug", severity="low"))
    assert r["ok"]
    ttl_tid = r["ticket"]["id"]
    await server.backlog_update(ttl_tid, status="todo")
    r = json.loads(await server.backlog_update(ttl_tid, status="in_progress"))
    assert r["ok"]
    assert r["ticket"]["in_progress_since"] != ""
    ip_since = r["ticket"]["in_progress_since"]
    print(f"[PASS] in_progress_since set on transition to in_progress")

    # 33. Comment resets TTL on in_progress ticket
    r = json.loads(await server.backlog_comment(ttl_tid, "Still working on it", author="worker-agent"))
    assert r["ok"]
    assert r["ticket"]["in_progress_since"] != ip_since  # should be refreshed
    print(f"[PASS] comment reset TTL on in_progress ticket")

    # 34. in_progress_since cleared when moving away from in_progress
    # Move through pipeline to done (in_progress -> to_review -> ... -> done)
    await server.backlog_update(ttl_tid, status="to_review")
    await server.backlog_update(ttl_tid, status="under_review")
    await server.backlog_update(ttl_tid, status="to_test")
    await server.backlog_update(ttl_tid, status="testing")
    r = json.loads(await server.backlog_update(ttl_tid, status="done"))
    assert r["ok"]
    assert r["ticket"]["in_progress_since"] == ""
    print(f"[PASS] in_progress_since cleared on transition to done")

    # 35. TTL expiry: simulate a stale in_progress ticket
    #     Directly set in_progress_since to 20 minutes ago
    import aiosqlite as _aiosqlite
    _db = await _aiosqlite.connect(server.DB_PATH)
    stale_time = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    await _db.execute(
        "UPDATE tickets SET status = 'in_progress', in_progress_since = ? WHERE id = ?",
        (stale_time, ttl_tid),
    )
    await _db.commit()
    await _db.close()
    # Now any get_db() call should expire it — use backlog_update to read ticket state
    # (pull would work too, but let's directly verify the ticket)
    r = json.loads(await server.backlog_update(ttl_tid, body="check status after expiry"))
    assert r["ok"]
    assert r["ticket"]["status"] == "todo", f"expected todo, got {r['ticket']['status']}"
    assert r["ticket"]["in_progress_since"] == ""
    print(f"[PASS] stale in_progress ticket #{ttl_tid} reverted to todo by TTL")

    # 36. in_progress_since is set when submitting directly as in_progress
    r = json.loads(await server.backlog_submit(sid, "Direct IP ticket", type="task", status="in_progress", assignee="fast-agent"))
    assert r["ok"]
    assert r["ticket"]["in_progress_since"] != ""
    print(f"[PASS] in_progress_since set on direct submit with status=in_progress")

    # --- Blocked-by ---

    # 37. Submit a blocker ticket, then a ticket blocked by it
    r = json.loads(await server.backlog_submit(sid, "Blocker ticket", type="task", status="todo"))
    assert r["ok"]
    blocker_id = r["ticket"]["id"]

    r = json.loads(await server.backlog_submit(sid, "Blocked ticket", type="task", status="todo", blocked_by=blocker_id))
    assert r["ok"]
    blocked_id = r["ticket"]["id"]
    assert r["ticket"]["blocked_by"] == blocker_id
    print(f"[PASS] submitted ticket #{blocked_id} blocked by #{blocker_id}")

    # 38. Pull excludes blocked tickets
    #     Make blocker the only critical/high ticket so we can test pull skips blocked_id
    await server.backlog_update(blocker_id, severity="critical")
    await server.backlog_update(blocked_id, severity="critical")
    # Pull should return blocker (not blocked), since blocked_id is blocked
    r = json.loads(await server.backlog_pull(severity="critical"))
    assert r["ok"] and r["ticket"] is not None
    assert r["ticket"]["id"] == blocker_id, "pull should return the blocker, not the blocked ticket"
    print(f"[PASS] pull excludes blocked tickets")

    # 39. Complete the blocker — blocked ticket should now be pullable
    await server.backlog_update(blocker_id, status="done", force=True)
    r = json.loads(await server.backlog_pull(severity="critical"))
    assert r["ok"] and r["ticket"] is not None
    assert r["ticket"]["id"] == blocked_id, "blocked ticket should be pullable after blocker is done"
    print(f"[PASS] blocked ticket pullable after blocker completed")

    # 41. Set blocked_by via update
    r = json.loads(await server.backlog_submit(sid, "Another blocker", type="task", status="todo"))
    assert r["ok"]
    blocker2_id = r["ticket"]["id"]
    r = json.loads(await server.backlog_update(blocked_id, blocked_by=blocker2_id))
    assert r["ok"] and r["ticket"]["blocked_by"] == blocker2_id
    print(f"[PASS] set blocked_by via update")

    # 42. Clear blocked_by (set to 0)
    r = json.loads(await server.backlog_update(blocked_id, blocked_by=0))
    assert r["ok"] and r["ticket"]["blocked_by"] == 0
    print(f"[PASS] cleared blocked_by")

    # 43. Circular dependency: A blocked by B, try to set B blocked by A
    r = json.loads(await server.backlog_submit(sid, "Chain A", type="task", status="todo"))
    chain_a = r["ticket"]["id"]
    r = json.loads(await server.backlog_submit(sid, "Chain B", type="task", status="todo", blocked_by=chain_a))
    chain_b = r["ticket"]["id"]
    # Try to make A blocked by B (would create A->B->A cycle)
    r = json.loads(await server.backlog_update(chain_a, blocked_by=chain_b))
    assert not r["ok"]
    assert "Circular" in r["error"]
    print(f"[PASS] circular dependency A->B->A rejected")

    # 44. Longer chain: A->B->C, try to set C blocked by A
    r = json.loads(await server.backlog_submit(sid, "Chain C", type="task", status="todo", blocked_by=chain_b))
    chain_c = r["ticket"]["id"]
    r = json.loads(await server.backlog_update(chain_a, blocked_by=chain_c))
    assert not r["ok"]
    assert "Circular" in r["error"]
    print(f"[PASS] circular dependency A->B->C->A rejected")

    # 45. Self-block rejected
    r = json.loads(await server.backlog_update(chain_a, blocked_by=chain_a))
    assert not r["ok"]
    assert "cannot block itself" in r["error"]
    print(f"[PASS] self-block rejected")

    # 46. blocked_by nonexistent ticket rejected
    r = json.loads(await server.backlog_submit(sid, "Bad blocker", blocked_by=99999))
    assert not r["ok"]
    assert "does not exist" in r["error"]
    r = json.loads(await server.backlog_update(chain_a, blocked_by=99999))
    assert not r["ok"]
    assert "does not exist" in r["error"]
    print(f"[PASS] blocked_by nonexistent ticket rejected")

    # --- List (paginated) ---

    # 47. List all tickets (default take=10)
    r = json.loads(await server.backlog_list())
    assert r["ok"]
    assert r["total"] > 0
    assert r["skip"] == 0
    assert len(r["tickets"]) <= r["take"]
    assert len(r["tickets"]) <= 10  # default take
    # Each entry should have id, title, type, severity, status, comment_count
    t0 = r["tickets"][0]
    assert all(k in t0 for k in ("id", "title", "type", "severity", "status", "comment_count", "service_name"))
    print(f"[PASS] list returns {r['total']} tickets (showing {len(r['tickets'])})")

    # 48. List with filter
    r = json.loads(await server.backlog_list(status="done"))
    assert r["ok"]
    assert all(t["status"] == "done" for t in r["tickets"])
    print(f"[PASS] list filtered by status=done: {r['total']} tickets")

    # 49. Skip/take pagination
    r = json.loads(await server.backlog_list(take=2, skip=0))
    assert r["ok"]
    assert len(r["tickets"]) == 2
    first_ids = [t["id"] for t in r["tickets"]]
    r2 = json.loads(await server.backlog_list(take=2, skip=2))
    assert r2["ok"]
    second_ids = [t["id"] for t in r2["tickets"]]
    assert not set(first_ids) & set(second_ids), "skip/take windows should not overlap"
    assert r["total"] == r2["total"]
    print(f"[PASS] skip/take works — first: {first_ids}, next: {second_ids}")

    # 50. Skip past all results returns empty
    r = json.loads(await server.backlog_list(skip=9999))
    assert r["ok"]
    assert len(r["tickets"]) == 0
    print(f"[PASS] skip past end returns empty list")

    # --- Wait / polling ---

    # 51. Pull with wait=True returns immediately when a ticket is available
    r = json.loads(await server.backlog_pull(wait=True, wait_timeout=5))
    assert r["ok"] and r["ticket"] is not None
    print(f"[PASS] pull wait=True returns immediately when ticket available")

    # 52. Pull with wait=True times out when nothing matches
    t0 = datetime.now(timezone.utc)
    r = json.loads(await server.backlog_pull(severity="critical", assignee="nobody-has-this", wait=True, wait_timeout=3))
    elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
    assert r["ok"] and r["ticket"] is None
    assert elapsed >= 2.5, f"should have waited ~3s, only waited {elapsed:.1f}s"
    print(f"[PASS] pull wait=True times out after {elapsed:.1f}s when no match")

    # 53. Pull with wait=True picks up a ticket submitted while waiting
    async def _submit_delayed():
        await asyncio.sleep(2)
        await server.backlog_submit(sid, "Delayed ticket", type="bug", severity="critical", assignee="wait-test-agent", status="todo")

    task = asyncio.create_task(_submit_delayed())
    t0 = datetime.now(timezone.utc)
    r = json.loads(await server.backlog_pull(assignee="wait-test-agent", wait=True, wait_timeout=10))
    elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
    assert r["ok"] and r["ticket"] is not None
    assert r["ticket"]["title"] == "Delayed ticket"
    assert 1.5 < elapsed < 8, f"should have found ticket after ~2-3s, took {elapsed:.1f}s"
    await task
    print(f"[PASS] pull wait=True picks up ticket submitted after {elapsed:.1f}s")

    # 54. List with wait=True returns immediately when results exist
    r = json.loads(await server.backlog_list(wait=True, wait_timeout=5))
    assert r["ok"] and r["total"] > 0
    print(f"[PASS] list wait=True returns immediately when results exist")

    # 55. List with wait=True times out when nothing matches
    t0 = datetime.now(timezone.utc)
    r = json.loads(await server.backlog_list(assignee="nobody-has-this", wait=True, wait_timeout=3))
    elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
    assert r["ok"] and r["total"] == 0
    assert elapsed >= 2.5, f"should have waited ~3s, only waited {elapsed:.1f}s"
    print(f"[PASS] list wait=True times out after {elapsed:.1f}s when no match")

    # --- Pipeline statuses ---

    # 56. Status transitions through the full pipeline
    r = json.loads(await server.backlog_submit(sid, "Pipeline test", type="feature", severity="medium"))
    assert r["ok"]
    pipe_tid = r["ticket"]["id"]
    assert r["ticket"]["status"] == "open"

    for status in ["todo", "in_progress", "to_review", "under_review", "to_test", "testing", "done"]:
        r = json.loads(await server.backlog_update(pipe_tid, status=status))
        assert r["ok"] and r["ticket"]["status"] == status, f"failed to transition to {status}"
    print(f"[PASS] full pipeline status transitions: open→todo→in_progress→to_review→under_review→to_test→testing→done")

    # 57. Rejection loop: under_review → todo (reviewer rejects)
    r = json.loads(await server.backlog_submit(sid, "Rejection test", type="bug", severity="low"))
    assert r["ok"]
    rej_tid = r["ticket"]["id"]
    await server.backlog_update(rej_tid, status="todo")
    await server.backlog_update(rej_tid, status="in_progress")
    await server.backlog_update(rej_tid, status="to_review")
    await server.backlog_update(rej_tid, status="under_review")
    r = json.loads(await server.backlog_update(rej_tid, status="todo"))  # reviewer rejects
    assert r["ok"] and r["ticket"]["status"] == "todo"
    print(f"[PASS] rejection: under_review → todo")

    # 58. Rejection from testing → todo (tester rejects)
    await server.backlog_update(rej_tid, status="in_progress")
    await server.backlog_update(rej_tid, status="to_review")
    await server.backlog_update(rej_tid, status="under_review")
    await server.backlog_update(rej_tid, status="to_test")
    await server.backlog_update(rej_tid, status="testing")
    r = json.loads(await server.backlog_update(rej_tid, status="todo"))  # tester rejects
    assert r["ok"] and r["ticket"]["status"] == "todo"
    print(f"[PASS] rejection: testing → todo")

    # 59. Pull excludes pipeline intermediate statuses
    #     to_review, under_review, to_test, testing should NOT be returned by pull
    r = json.loads(await server.backlog_submit(sid, "Exclude test", type="task", severity="critical"))
    excl_tid = r["ticket"]["id"]
    for excl_status in ["to_review", "under_review", "to_test", "testing"]:
        await server.backlog_update(excl_tid, status=excl_status, force=True)
        r = json.loads(await server.backlog_pull(assignee="", severity="critical"))
        # Should NOT return excl_tid
        if r["ticket"] is not None:
            assert r["ticket"]["id"] != excl_tid, f"pull should not return ticket in {excl_status} status"
    await server.backlog_update(excl_tid, status="closed", commit_hash="cleanup123", force=True)  # clean up
    print(f"[PASS] pull excludes to_review/under_review/to_test/testing")

    # 60. TTL for under_review → to_review
    r = json.loads(await server.backlog_submit(sid, "TTL review test", type="bug", severity="low"))
    ttl_review_tid = r["ticket"]["id"]
    await server.backlog_update(ttl_review_tid, status="under_review", force=True)
    # Manually set stale timestamp
    _db = await _aiosqlite.connect(server.DB_PATH)
    stale_time = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    await _db.execute(
        "UPDATE tickets SET status = 'under_review', in_progress_since = ? WHERE id = ?",
        (stale_time, ttl_review_tid),
    )
    await _db.commit()
    await _db.close()
    # Trigger expiry via any DB access
    r = json.loads(await server.backlog_update(ttl_review_tid, body="check TTL"))
    assert r["ok"]
    assert r["ticket"]["status"] == "to_review", f"expected to_review, got {r['ticket']['status']}"
    print(f"[PASS] TTL: stale under_review reverts to to_review")

    # 61. TTL for testing → to_test
    r = json.loads(await server.backlog_submit(sid, "TTL test test", type="bug", severity="low"))
    ttl_test_tid = r["ticket"]["id"]
    await server.backlog_update(ttl_test_tid, status="testing", force=True)
    _db = await _aiosqlite.connect(server.DB_PATH)
    stale_time = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    await _db.execute(
        "UPDATE tickets SET status = 'testing', in_progress_since = ? WHERE id = ?",
        (stale_time, ttl_test_tid),
    )
    await _db.commit()
    await _db.close()
    r = json.loads(await server.backlog_update(ttl_test_tid, body="check TTL"))
    assert r["ok"]
    assert r["ticket"]["status"] == "to_test", f"expected to_test, got {r['ticket']['status']}"
    print(f"[PASS] TTL: stale testing reverts to to_test")

    # 62. Comment resets TTL on under_review ticket
    r = json.loads(await server.backlog_submit(sid, "TTL comment review", type="task", severity="low"))
    ttl_cr_tid = r["ticket"]["id"]
    r = json.loads(await server.backlog_update(ttl_cr_tid, status="under_review", force=True))
    ip1 = r["ticket"]["in_progress_since"]
    assert ip1 != ""
    await asyncio.sleep(0.1)
    r = json.loads(await server.backlog_comment(ttl_cr_tid, "Still reviewing", author="reviewer"))
    assert r["ticket"]["in_progress_since"] != ip1
    print(f"[PASS] comment resets TTL on under_review ticket")

    # 63. Comment resets TTL on testing ticket
    r = json.loads(await server.backlog_submit(sid, "TTL comment test", type="task", severity="low"))
    ttl_ct_tid = r["ticket"]["id"]
    r = json.loads(await server.backlog_update(ttl_ct_tid, status="testing", force=True))
    ip1 = r["ticket"]["in_progress_since"]
    assert ip1 != ""
    await asyncio.sleep(0.1)
    r = json.loads(await server.backlog_comment(ttl_ct_tid, "Still testing", author="tester"))
    assert r["ticket"]["in_progress_since"] != ip1
    print(f"[PASS] comment resets TTL on testing ticket")

    # --- Commit hash on close ---

    # 64. Submit with status=closed requires commit_hash
    r = json.loads(await server.backlog_submit(sid, "Close on submit", type="task", status="closed"))
    assert not r["ok"] and "commit_hash" in r["error"]
    print(f"[PASS] submit with status=closed without commit_hash rejected")

    r = json.loads(await server.backlog_submit(sid, "Close on submit", type="task", status="closed", commit_hash="abc1234567"))
    assert r["ok"] and r["ticket"]["status"] == "closed"
    assert r["ticket"]["commit_hash"] == "abc1234567"
    print(f"[PASS] submit with status=closed and commit_hash succeeds")

    # 65. Re-closing a ticket that already has a commit_hash doesn't require it again
    r = json.loads(await server.backlog_submit(sid, "Reclose test", type="task"))
    assert r["ok"]
    reclose_tid = r["ticket"]["id"]
    await server.backlog_update(reclose_tid, status="done", commit_hash="first_hash")
    r = json.loads(await server.backlog_update(reclose_tid, status="closed"))
    assert r["ok"] and r["ticket"]["status"] == "closed"
    assert r["ticket"]["commit_hash"] == "first_hash"
    print(f"[PASS] re-close with existing commit_hash does not require it again")

    r = json.loads(await server.backlog_update(reclose_tid, commit_hash=""))
    assert not r["ok"] and "commit_hash" in r["error"]
    print("[PASS] closed ticket commit_hash cannot be cleared")

    # 66. Updating commit_hash without closing is allowed
    r = json.loads(await server.backlog_submit(sid, "Hash update test", type="task"))
    assert r["ok"]
    hash_tid = r["ticket"]["id"]
    r = json.loads(await server.backlog_update(hash_tid, commit_hash="early_hash"))
    assert r["ok"] and r["ticket"]["commit_hash"] == "early_hash"
    print(f"[PASS] commit_hash can be set before closing")

    # --- Source hash (auto-captured on submit) ---

    # 67. source_hash captured from service workdir on submit
    r = json.loads(await server.backlog_submit(sid, "Source hash test", type="task"))
    assert r["ok"]
    assert r["ticket"]["source_hash"] == _test_head, (
        f"expected {_test_head}, got {r['ticket']['source_hash']!r}"
    )
    print(f"[PASS] source_hash captured from workdir ({_test_head[:8]})")

    # 68. backlog_report also captures source_hash
    r = json.loads(await server.backlog_report("test-auth", "Report source hash test", type="bug", reporter="test"))
    assert r["ok"]
    assert r["source_hash"] == _test_head
    print(f"[PASS] backlog_report captures source_hash ({_test_head[:8]})")

    # --- Register validation ---

    # 69. Register without workdir that is a git repo fails
    _no_git_dir = _tempfile.mkdtemp(prefix="backlog_test_nogit_")
    r = json.loads(await server.backlog_register("bad-svc", "No git", workdir=_no_git_dir))
    assert not r["ok"] and "git repository" in r["error"]
    print(f"[PASS] register with non-git workdir rejected")

    # 70. Register with nonexistent workdir fails
    r = json.loads(await server.backlog_register("bad-svc2", "Missing dir", workdir="/tmp/nonexistent_xyz_12345"))
    assert not r["ok"] and "does not exist" in r["error"]
    print(f"[PASS] register with nonexistent workdir rejected")

    # 70b. Register a second service with the same workdir fails
    r = json.loads(await server.backlog_register("duplicate-workdir-svc", "Duplicate workdir", workdir=_test_repo))
    assert not r["ok"], f"expected failure for duplicate workdir, got: {r}"
    assert "already registered" in r["error"]
    assert "test-auth" in r["error"]  # should mention existing service name
    assert f"id: {sid}" in r["error"]  # should mention existing service id
    print(f"[PASS] register with duplicate workdir rejected")

    # 70c. Re-registering the same service (upsert) with same workdir still works
    r = json.loads(await server.backlog_register("test-auth", "Authentication service (updated)", workdir=_test_repo, owner="auth-team-v2"))
    assert r["ok"], f"upsert with same workdir should succeed: {r}"
    assert r["service"]["description"] == "Authentication service (updated)"
    assert r["service"]["owner"] == "auth-team-v2"
    print(f"[PASS] re-register same service with same workdir succeeds (upsert)")

    # 70d. Register a different service with a different workdir succeeds
    _test_repo2 = _tempfile.mkdtemp(prefix="backlog_test_repo2_")
    _subprocess.run(["git", "init", _test_repo2], capture_output=True)
    _subprocess.run(["git", "-C", _test_repo2, "commit", "--allow-empty", "-m", "init"], capture_output=True)
    r = json.loads(await server.backlog_register("other-svc", "Other service", workdir=_test_repo2))
    assert r["ok"], f"register with different workdir should succeed: {r}"
    print(f"[PASS] register different service with different workdir succeeds")

    # 70e. After re-registering test-auth, the new workdir is still protected
    r = json.loads(await server.backlog_register("yet-another-svc", "Yet another", workdir=_test_repo))
    assert not r["ok"]
    assert "already registered" in r["error"]
    assert "test-auth" in r["error"]
    print(f"[PASS] workdir still protected after upsert")

    # 70f. Trailing-slash variant of an already-registered workdir is rejected
    r = json.loads(await server.backlog_register("trailing-slash-svc", "Trailing slash", workdir=_test_repo + "/"))
    assert not r["ok"], f"expected failure for trailing-slash workdir variant, got: {r}"
    assert "already registered" in r["error"]
    assert "test-auth" in r["error"]
    print(f"[PASS] register with trailing-slash workdir variant rejected")

    # 70g. Dot-component variant of an already-registered workdir is rejected
    r = json.loads(await server.backlog_register("dot-component-svc", "Dot component", workdir=_test_repo + "/."))
    assert not r["ok"], f"expected failure for dot-component workdir variant, got: {r}"
    assert "already registered" in r["error"]
    assert "test-auth" in r["error"]
    print(f"[PASS] register with dot-component workdir variant rejected")

    # --- Requester field ---

    # 71. Default requester is 'user'
    r = json.loads(await server.backlog_submit(sid, "Default requester", type="task"))
    assert r["ok"]
    assert r["ticket"]["requester"] == "user"
    print(f"[PASS] default requester is 'user'")

    # 72. Submit with requester='service'
    r = json.loads(await server.backlog_submit(sid, "Service requester", type="bug", requester="service", reporter="auth-agent"))
    assert r["ok"]
    assert r["ticket"]["requester"] == "service"
    print(f"[PASS] submit with requester='service'")

    # 73. Submit with requester='qa'
    r = json.loads(await server.backlog_submit(sid, "QA requester", type="bug", requester="qa", reporter="test-runner"))
    assert r["ok"]
    assert r["ticket"]["requester"] == "qa"
    print(f"[PASS] submit with requester='qa'")

    # 74. Invalid requester rejected
    r = json.loads(await server.backlog_submit(sid, "Bad requester", requester="robot"))
    assert not r["ok"] and "requester" in r["error"]
    print(f"[PASS] invalid requester rejected on submit")

    # 75. Update requester
    upd_tid = json.loads(await server.backlog_submit(sid, "Requester update test", type="task"))["ticket"]["id"]
    r = json.loads(await server.backlog_update(upd_tid, requester="qa"))
    assert r["ok"] and r["ticket"]["requester"] == "qa"
    print(f"[PASS] requester updated via backlog_update")

    # 76. Invalid requester rejected on update
    r = json.loads(await server.backlog_update(upd_tid, requester="robot"))
    assert not r["ok"] and "requester" in r["error"]
    print(f"[PASS] invalid requester rejected on update")

    # 77. backlog_report with requester='service'
    r = json.loads(await server.backlog_report("test-auth", "Cross-service issue", type="bug", requester="service", reporter="codesearch-agent"))
    assert r["ok"]
    print(f"[PASS] backlog_report with requester='service'")

    # 78. backlog_report invalid requester rejected
    r = json.loads(await server.backlog_report("test-auth", "Bad requester", requester="robot"))
    assert not r["ok"] and "requester" in r["error"]
    print(f"[PASS] invalid requester rejected on report")

    # --- State machine enforcement ---

    # 79. Invalid transition: in_progress -> done (must go through review/test)
    sm_r = json.loads(await server.backlog_submit(sid, "State machine test", type="task"))
    sm_tid = sm_r["ticket"]["id"]
    await server.backlog_update(sm_tid, status="todo")
    await server.backlog_update(sm_tid, status="in_progress")
    r = json.loads(await server.backlog_update(sm_tid, status="done"))
    assert not r["ok"] and "Invalid transition" in r["error"]
    print(f"[PASS] state machine rejects in_progress -> done")

    # 80. Invalid transition: todo -> done
    await server.backlog_update(sm_tid, status="todo")
    r = json.loads(await server.backlog_update(sm_tid, status="done"))
    assert not r["ok"] and "Invalid transition" in r["error"]
    print(f"[PASS] state machine rejects todo -> done")

    # 81. Valid shortcut: open -> done (staleness check)
    sm_r2 = json.loads(await server.backlog_submit(sid, "Staleness shortcut test", type="task"))
    sm_tid2 = sm_r2["ticket"]["id"]
    r = json.loads(await server.backlog_update(sm_tid2, status="done"))
    assert r["ok"] and r["ticket"]["status"] == "done"
    print(f"[PASS] state machine allows open -> done (staleness shortcut)")

    # 82. Invalid transition: closed -> open (no going back from closed)
    await server.backlog_update(sm_tid2, status="closed", commit_hash="abc")
    r = json.loads(await server.backlog_update(sm_tid2, status="open"))
    assert not r["ok"] and "Invalid transition" in r["error"]
    print(f"[PASS] state machine rejects closed -> open")

    # 83. force=True bypasses state machine
    sm_r3 = json.loads(await server.backlog_submit(sid, "Force test", type="task"))
    sm_tid3 = sm_r3["ticket"]["id"]
    await server.backlog_update(sm_tid3, status="todo")
    await server.backlog_update(sm_tid3, status="in_progress")
    r = json.loads(await server.backlog_update(sm_tid3, status="done", force=True))
    assert r["ok"] and r["ticket"]["status"] == "done"
    print(f"[PASS] force=True bypasses state machine")

    # --- needs_input / request_input ---

    # 84. Request input on an in_progress ticket
    ni_r = json.loads(await server.backlog_submit(sid, "Needs input test", type="feature"))
    ni_tid = ni_r["ticket"]["id"]
    await server.backlog_update(ni_tid, status="todo")
    await server.backlog_update(ni_tid, status="in_progress")
    r = json.loads(await server.backlog_request_input(
        ni_tid,
        "Which approach should I take?",
        [
            {"name": "approach", "type": "radio", "label": "Preferred approach", "options": ["Refactor existing", "New module"]},
            {"name": "scope", "type": "multiselect", "label": "Affected components", "options": ["auth", "api", "ui"]},
            {"name": "breaking_ok", "type": "checkbox", "label": "OK with breaking changes?"},
            {"name": "notes", "type": "textarea", "label": "Additional notes", "required": False},
        ],
    ))
    assert r["ok"]
    assert r["ticket_id"] == ni_tid
    print(f"[PASS] request_input moves ticket to needs_input")

    # Verify ticket status changed
    import aiosqlite as _aiosqlite2
    _db2 = await _aiosqlite2.connect(server.DB_PATH)
    _db2.row_factory = _aiosqlite2.Row
    cur = await _db2.execute("SELECT status FROM tickets WHERE id = ?", (ni_tid,))
    row = await cur.fetchone()
    assert row["status"] == "needs_input"
    # Verify user_request was created
    cur = await _db2.execute("SELECT * FROM user_requests WHERE ticket_id = ? AND status = 'pending'", (ni_tid,))
    req = await cur.fetchone()
    assert req is not None
    schema = json.loads(req["form_schema"])
    assert len(schema) == 4
    assert schema[0]["type"] == "radio"
    await _db2.close()
    print(f"[PASS] user_request record created with form schema")

    # 85. Request input with empty fields rejected
    r = json.loads(await server.backlog_request_input(ni_tid, "Why?", []))
    assert not r["ok"] and "at least one" in r["error"]
    print(f"[PASS] request_input with empty fields rejected")

    # 86. Request input with invalid field type rejected
    ni_r2 = json.loads(await server.backlog_submit(sid, "Bad field test", type="task"))
    ni_tid2 = ni_r2["ticket"]["id"]
    await server.backlog_update(ni_tid2, status="todo")
    await server.backlog_update(ni_tid2, status="in_progress")
    r = json.loads(await server.backlog_request_input(
        ni_tid2, "Bad", [{"name": "x", "type": "slider", "label": "Amount"}]
    ))
    assert not r["ok"] and "Field type" in r["error"]
    print(f"[PASS] request_input with invalid field type rejected")

    # 87. Request input from closed ticket rejected
    r = json.loads(await server.backlog_request_input(
        sm_tid2, "Can I?", [{"name": "x", "type": "text", "label": "Question"}]
    ))
    assert not r["ok"] and "Cannot request input" in r["error"]
    print(f"[PASS] request_input from closed ticket rejected")

    # 88. needs_input -> todo is valid (simulating user response)
    r = json.loads(await server.backlog_update(ni_tid, status="todo"))
    assert r["ok"] and r["ticket"]["status"] == "todo"
    print(f"[PASS] needs_input -> todo transition valid (user responded)")

    # --- Audit pipeline states ---

    # 89. Full pipeline with audit: testing -> to_audit is valid
    audit_r = json.loads(await server.backlog_submit(sid, "Audit pipeline test", type="task"))
    audit_tid = audit_r["ticket"]["id"]
    await server.backlog_update(audit_tid, status="todo")
    await server.backlog_update(audit_tid, status="in_progress")
    await server.backlog_update(audit_tid, status="to_review")
    await server.backlog_update(audit_tid, status="under_review")
    await server.backlog_update(audit_tid, status="to_test")
    await server.backlog_update(audit_tid, status="testing")
    r = json.loads(await server.backlog_update(audit_tid, status="to_audit"))
    assert r["ok"] and r["ticket"]["status"] == "to_audit"
    print(f"[PASS] testing -> to_audit transition valid")

    # 90. to_audit -> auditing is valid
    r = json.loads(await server.backlog_update(audit_tid, status="auditing"))
    assert r["ok"] and r["ticket"]["status"] == "auditing"
    print(f"[PASS] to_audit -> auditing transition valid")

    # 91. auditing -> done is valid (audit passed)
    r = json.loads(await server.backlog_update(audit_tid, status="done"))
    assert r["ok"] and r["ticket"]["status"] == "done"
    print(f"[PASS] auditing -> done transition valid (audit passed)")

    # 92. auditing -> todo is valid (audit rejected)
    audit_r2 = json.loads(await server.backlog_submit(sid, "Audit reject test", type="task"))
    audit_tid2 = audit_r2["ticket"]["id"]
    await server.backlog_update(audit_tid2, status="todo")
    await server.backlog_update(audit_tid2, status="in_progress")
    await server.backlog_update(audit_tid2, status="to_review")
    await server.backlog_update(audit_tid2, status="under_review")
    await server.backlog_update(audit_tid2, status="to_test")
    await server.backlog_update(audit_tid2, status="testing")
    await server.backlog_update(audit_tid2, status="to_audit")
    await server.backlog_update(audit_tid2, status="auditing")
    r = json.loads(await server.backlog_update(audit_tid2, status="todo"))
    assert r["ok"] and r["ticket"]["status"] == "todo"
    print(f"[PASS] auditing -> todo transition valid (audit rejected)")

    # 93. testing -> done still valid (no-audit path)
    audit_r3 = json.loads(await server.backlog_submit(sid, "No audit path test", type="task"))
    audit_tid3 = audit_r3["ticket"]["id"]
    await server.backlog_update(audit_tid3, status="todo")
    await server.backlog_update(audit_tid3, status="in_progress")
    await server.backlog_update(audit_tid3, status="to_review")
    await server.backlog_update(audit_tid3, status="under_review")
    await server.backlog_update(audit_tid3, status="to_test")
    await server.backlog_update(audit_tid3, status="testing")
    r = json.loads(await server.backlog_update(audit_tid3, status="done"))
    assert r["ok"] and r["ticket"]["status"] == "done"
    print(f"[PASS] testing -> done transition valid (no-audit path)")

    # 94. Invalid: to_audit -> done (must go through auditing)
    audit_r4 = json.loads(await server.backlog_submit(sid, "Skip audit test", type="task"))
    audit_tid4 = audit_r4["ticket"]["id"]
    await server.backlog_update(audit_tid4, status="todo", force=True)
    await server.backlog_update(audit_tid4, status="to_audit", force=True)
    r = json.loads(await server.backlog_update(audit_tid4, status="done"))
    assert not r["ok"] and "Invalid transition" in r["error"]
    print(f"[PASS] state machine rejects to_audit -> done (must go through auditing)")

    # 95. auditing -> needs_input is valid
    await server.backlog_update(audit_tid4, status="auditing")
    r = json.loads(await server.backlog_request_input(
        audit_tid4, "Need clarification on a rule",
        [{"name": "clarify", "type": "textarea", "label": "Please clarify"}]
    ))
    assert r["ok"]
    print(f"[PASS] auditing -> needs_input transition valid")

    # 96. TTL revert for auditing -> to_audit
    audit_ttl_r = json.loads(await server.backlog_submit(sid, "Audit TTL test", type="task"))
    audit_ttl_tid = audit_ttl_r["ticket"]["id"]
    await server.backlog_update(audit_ttl_tid, status="to_audit", force=True)
    await server.backlog_update(audit_ttl_tid, status="auditing")
    # Manually set in_progress_since to the past to trigger TTL
    _db3 = await _aiosqlite2.connect(server.DB_PATH)
    past = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    await _db3.execute("UPDATE tickets SET in_progress_since = ? WHERE id = ?", (past, audit_ttl_tid))
    await _db3.commit()
    await _db3.close()
    # Trigger TTL check via get_db
    db = await server.get_db()
    try:
        cursor = await db.execute("SELECT status FROM tickets WHERE id = ?", (audit_ttl_tid,))
        row = await cursor.fetchone()
        assert row["status"] == "to_audit", f"Expected to_audit, got {row['status']}"
    finally:
        await db.close()
    print(f"[PASS] auditing TTL reverts to to_audit")

    print("\nALL TESTS PASSED")


asyncio.run(main())
