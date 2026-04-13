Run the full backlog test suite and build the dispatch binary.

Steps:
1. Run `uv run test_backlog.py` from the project root
2. Run `cd dispatch && cargo build` to verify the Rust dispatch binary compiles
3. Report any failures with the exact error output

If tests fail, read the failing assertion and the relevant code in server.py to diagnose the issue before attempting a fix.
