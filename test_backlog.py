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
    # 1. Register
    r = json.loads(await server.backlog_register("test-auth", "Authentication service", "auth-team", ["auth", "login"]))
    assert r["ok"], f"register failed: {r}"
    sid = r["service"]["id"]
    print(f"[PASS] registered service id={sid}")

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
    await server.backlog_update(tid3, status="in_progress")
    r = json.loads(await server.backlog_pull())
    assert r["ok"]
    assert r["ticket"]["id"] == tid, f"expected #{tid} (high), got #{r['ticket']['id']} — critical should be excluded (in_progress)"
    await server.backlog_update(tid3, status="open")  # restore for later tests
    print(f"[PASS] pull skips in_progress tickets")

    # 12. Pull returns None when nothing available
    # Move all tickets out of pullable states temporarily
    await server.backlog_update(tid, status="done")
    await server.backlog_update(tid2, status="done")
    await server.backlog_update(tid3, status="done")
    r = json.loads(await server.backlog_pull())
    assert r["ok"] and r["ticket"] is None
    print(f"[PASS] pull returns None when no tickets available")
    # Restore
    await server.backlog_update(tid, status="open")
    await server.backlog_update(tid2, status="todo")
    await server.backlog_update(tid3, status="open")

    # 13. Pull picks oldest when same severity
    r = json.loads(await server.backlog_submit(sid, "Another high ticket", severity="high", status="open"))
    tid_high2 = r["ticket"]["id"]
    r = json.loads(await server.backlog_pull(severity="high"))
    assert r["ok"]
    assert r["ticket"]["id"] == tid, f"expected older ticket #{tid}, got #{r['ticket']['id']}"
    await server.backlog_update(tid_high2, status="closed")  # clean up
    print(f"[PASS] pull picks oldest ticket at same severity")

    # 15. Update — change status through the lifecycle
    r = json.loads(await server.backlog_update(tid, status="todo"))
    assert r["ok"] and r["ticket"]["status"] == "todo"
    print(f"[PASS] updated ticket #{tid} to todo")

    r = json.loads(await server.backlog_update(tid, status="in_progress"))
    assert r["ok"] and r["ticket"]["status"] == "in_progress"
    print(f"[PASS] updated ticket #{tid} to in_progress")

    r = json.loads(await server.backlog_update(tid, status="done"))
    assert r["ok"] and r["ticket"]["status"] == "done"
    print(f"[PASS] updated ticket #{tid} to done")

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

    # 19. Update — close a ticket
    r = json.loads(await server.backlog_update(tid3, status="closed"))
    assert r["ok"] and r["ticket"]["status"] == "closed"
    print(f"[PASS] closed ticket #{tid3}")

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
    assert len(r["comments"]) >= 1
    assert r["comments"][0]["body"] == "Investigating root cause"
    assert r["comments"][0]["author"] == "debug-agent"
    print(f"[PASS] added comment to ticket #{tid}")

    # 28. Add another comment
    r = json.loads(await server.backlog_comment(tid, "Found the issue — bad config", author="debug-agent"))
    assert r["ok"]
    assert len(r["comments"]) >= 2
    print(f"[PASS] added second comment to ticket #{tid}")

    # 29. Read comments
    r = json.loads(await server.backlog_comments(tid))
    assert r["ok"]
    assert r["count"] == 2
    # Should be in chronological order
    assert r["comments"][0]["body"] == "Investigating root cause"
    assert r["comments"][1]["body"] == "Found the issue — bad config"
    print(f"[PASS] read {r['count']} comments on ticket #{tid}")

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
    await server.backlog_update(blocker_id, status="done")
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

    # 47. List all tickets
    r = json.loads(await server.backlog_list())
    assert r["ok"]
    assert r["total"] > 0
    assert r["page"] == 1
    assert len(r["tickets"]) <= r["page_size"]
    # Each entry should have id, title, type, severity, status, comment_count
    t0 = r["tickets"][0]
    assert all(k in t0 for k in ("id", "title", "type", "severity", "status", "comment_count", "service_name"))
    print(f"[PASS] list returns {r['total']} tickets, page 1 of {r['total_pages']}")

    # 48. List with filter
    r = json.loads(await server.backlog_list(status="done"))
    assert r["ok"]
    assert all(t["status"] == "done" for t in r["tickets"])
    print(f"[PASS] list filtered by status=done: {r['total']} tickets")

    # 49. Pagination
    r = json.loads(await server.backlog_list(page_size=2, page=1))
    assert r["ok"]
    assert len(r["tickets"]) == 2
    first_page_ids = [t["id"] for t in r["tickets"]]
    r2 = json.loads(await server.backlog_list(page_size=2, page=2))
    assert r2["ok"]
    second_page_ids = [t["id"] for t in r2["tickets"]]
    assert not set(first_page_ids) & set(second_page_ids), "pages should not overlap"
    assert r["total_pages"] == r2["total_pages"]
    print(f"[PASS] pagination works — page 1: {first_page_ids}, page 2: {second_page_ids}")

    # 50. Past last page returns empty
    r = json.loads(await server.backlog_list(page=999))
    assert r["ok"]
    assert len(r["tickets"]) == 0
    print(f"[PASS] past last page returns empty list")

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
        await server.backlog_update(excl_tid, status=excl_status)
        r = json.loads(await server.backlog_pull(assignee="", severity="critical"))
        # Should NOT return excl_tid
        if r["ticket"] is not None:
            assert r["ticket"]["id"] != excl_tid, f"pull should not return ticket in {excl_status} status"
    await server.backlog_update(excl_tid, status="closed")  # clean up
    print(f"[PASS] pull excludes to_review/under_review/to_test/testing")

    # 60. TTL for under_review → to_review
    r = json.loads(await server.backlog_submit(sid, "TTL review test", type="bug", severity="low"))
    ttl_review_tid = r["ticket"]["id"]
    await server.backlog_update(ttl_review_tid, status="under_review")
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
    await server.backlog_update(ttl_test_tid, status="testing")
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
    r = json.loads(await server.backlog_update(ttl_cr_tid, status="under_review"))
    ip1 = r["ticket"]["in_progress_since"]
    assert ip1 != ""
    await asyncio.sleep(0.1)
    r = json.loads(await server.backlog_comment(ttl_cr_tid, "Still reviewing", author="reviewer"))
    assert r["ticket"]["in_progress_since"] != ip1
    print(f"[PASS] comment resets TTL on under_review ticket")

    # 63. Comment resets TTL on testing ticket
    r = json.loads(await server.backlog_submit(sid, "TTL comment test", type="task", severity="low"))
    ttl_ct_tid = r["ticket"]["id"]
    r = json.loads(await server.backlog_update(ttl_ct_tid, status="testing"))
    ip1 = r["ticket"]["in_progress_since"]
    assert ip1 != ""
    await asyncio.sleep(0.1)
    r = json.loads(await server.backlog_comment(ttl_ct_tid, "Still testing", author="tester"))
    assert r["ticket"]["in_progress_since"] != ip1
    print(f"[PASS] comment resets TTL on testing ticket")

    print("\nALL TESTS PASSED")


asyncio.run(main())
