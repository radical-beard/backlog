# Skill: Add a New MCP Tool

## When to Use

When adding a new tool to the backlog MCP server.

## Steps

### 1. Define the Tool Function in server.py

All tools live in `server.py`. Add your tool inside the `if not args.report_only:` block (for full-mode tools) or outside it (for tools available in both modes like `backlog_report`).

Follow this pattern:

```python
@mcp.tool()
async def backlog_yourtool(
    required_param: str,
    optional_param: str = "",
) -> str:
    """One-line description for the MCP tool listing.

    Longer description of what this tool does and when to use it.

    Args:
        required_param: What this parameter does
        optional_param: What this parameter does (default: "")
    """
    # Validate inputs against VALID_TYPES / VALID_SEVERITIES / VALID_STATUSES as needed
    db = await get_db()
    try:
        # ... your logic ...
        return json.dumps({"ok": True, "data": result}, indent=2, default=str)
    finally:
        await db.close()
```

Key rules:
- Return type is always `str` (JSON string)
- Always return `{"ok": True/False, ...}` — error responses include an `"error"` field
- Always use `get_db()` in try/finally with `await db.close()`
- Use `now_iso()` for all timestamps
- Validate enum fields before any DB operation

### 2. Add Tests in test_backlog.py

Add test cases in the `main()` async function of `test_backlog.py`. Tests call the tool functions directly (no MCP protocol):

```python
# Test your new tool
r = json.loads(await server.backlog_yourtool("value"))
assert r["ok"], f"yourtool failed: {r}"
print(f"[PASS] yourtool works")

# Test error cases
r = json.loads(await server.backlog_yourtool("invalid"))
assert not r["ok"]
print(f"[PASS] yourtool rejects invalid input")
```

### 3. Update CLAUDE.md

Add the new tool to the "MCP Tools Reference" section with all parameters, types, and defaults.

### 4. Update MCP Configuration (if needed)

If the tool should be available in report-only mode, place it outside the `if not args.report_only:` block. Update the tool table in CLAUDE.md to indicate which mode it belongs to.

### 5. Run Tests

```bash
uv run test_backlog.py
```

## Checklist

- [ ] Tool function follows the `get_db()` try/finally pattern
- [ ] Returns `{"ok": True/False, ...}` JSON in all code paths
- [ ] Input validation for any enum fields (type, severity, status)
- [ ] Tests cover both success and error cases
- [ ] CLAUDE.md updated with full parameter reference
- [ ] Placed in correct mode block (full-only vs. both modes)
