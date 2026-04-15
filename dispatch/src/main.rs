use rusqlite::{Connection, OpenFlags};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::PathBuf;
use std::process::{Command, ExitCode, Stdio};
use std::thread;
use std::time::Duration;

const DB_PATH: &str = ".local/share/backlog/backlog.db";
const LOG_DIR: &str = ".local/share/backlog/logs";
const WORKTREE_DIR: &str = ".local/share/backlog/worktrees";
const MAX_REJECTIONS: usize = 10;
const MAX_ACTIVE_WAITS: usize = 40; // 40 * 30s = 20 min, separate from rejections
const SETTLE_DELAY: Duration = Duration::from_secs(5);
const STALE_CHECK_DELAY: Duration = Duration::from_secs(30);

// MCP tool names shared across all roles
const BACKLOG_TOOLS: &str = "mcp__backlog__backlog_update,mcp__backlog__backlog_comment,mcp__backlog__backlog_comments,mcp__backlog__backlog_list,mcp__backlog__backlog_pull,mcp__backlog__backlog_search";
const REMEMBER_TOOLS: &str = "mcp__remember__session_context,mcp__remember__session_list,mcp__remember__session_search";

struct Ticket {
    id: i64,
    title: String,
    body: String,
    ticket_type: String,
    severity: String,
    status: String,
    reporter: String,
    assignee: String,
    context: String,
}

struct Service {
    name: String,
    workdir: String,
}

struct Comment {
    author: String,
    body: String,
    created_at: String,
}

fn db_path() -> PathBuf {
    let home = env::var("HOME").expect("HOME not set");
    PathBuf::from(home).join(DB_PATH)
}

fn log_path(ticket_id: i64) -> PathBuf {
    let home = env::var("HOME").expect("HOME not set");
    let dir = PathBuf::from(home).join(LOG_DIR);
    let _ = fs::create_dir_all(&dir);
    dir.join(format!("ticket-{ticket_id}.log"))
}

fn load_ticket(conn: &Connection, id: i64) -> Option<(Ticket, Service)> {
    let mut stmt = conn
        .prepare(
            r#"
            SELECT t.id, t.title, t.body, t."type", t.severity, t.status,
                   t.reporter, t.assignee, t.context,
                   s.name, s.workdir
            FROM tickets t
            JOIN services s ON t.service_id = s.id
            WHERE t.id = ?1
            "#,
        )
        .ok()?;

    stmt.query_row([id], |row| {
        Ok((
            Ticket {
                id: row.get(0)?,
                title: row.get(1)?,
                body: row.get(2)?,
                ticket_type: row.get(3)?,
                severity: row.get(4)?,
                status: row.get(5)?,
                reporter: row.get(6)?,
                assignee: row.get(7)?,
                context: row.get(8)?,
            },
            Service {
                name: row.get(9)?,
                workdir: row.get(10)?,
            },
        ))
    })
    .ok()
}

fn load_comments(conn: &Connection, ticket_id: i64) -> Vec<Comment> {
    let mut stmt = match conn.prepare(
        "SELECT author, body, created_at FROM comments WHERE ticket_id = ?1 ORDER BY created_at ASC",
    ) {
        Ok(s) => s,
        Err(_) => return vec![],
    };

    stmt.query_map([ticket_id], |row| {
        Ok(Comment {
            author: row.get(0)?,
            body: row.get(1)?,
            created_at: row.get(2)?,
        })
    })
    .map(|rows| rows.filter_map(|r| r.ok()).collect())
    .unwrap_or_default()
}

/// Format ticket data as human-readable text for injection into prompts.
fn format_ticket(ticket: &Ticket, service: &Service, comments: &[Comment]) -> String {
    let mut out = format!(
        "## Ticket #{id}\n\
         - **Service**: {service}\n\
         - **Title**: {title}\n\
         - **Type**: {typ}\n\
         - **Severity**: {severity}\n\
         - **Status**: {status}\n\
         - **Reporter**: {reporter}\n\
         - **Assignee**: {assignee}\n",
        id = ticket.id,
        service = service.name,
        title = ticket.title,
        typ = ticket.ticket_type,
        severity = ticket.severity,
        status = ticket.status,
        reporter = if ticket.reporter.is_empty() {
            "unknown"
        } else {
            &ticket.reporter
        },
        assignee = if ticket.assignee.is_empty() {
            "unassigned"
        } else {
            &ticket.assignee
        },
    );

    if !ticket.body.is_empty() {
        out.push_str(&format!("\n### Description\n{}\n", ticket.body));
    }
    if !ticket.context.is_empty() {
        out.push_str(&format!("\n### Context\n{}\n", ticket.context));
    }

    if !comments.is_empty() {
        out.push_str(&format!("\n### Comments ({} total)\n", comments.len()));
        for (i, c) in comments.iter().enumerate() {
            let author = if c.author.is_empty() {
                "anonymous"
            } else {
                &c.author
            };
            out.push_str(&format!(
                "**[{}] {}** ({}): {}\n",
                i + 1,
                author,
                c.created_at,
                c.body
            ));
            if i < comments.len() - 1 {
                out.push_str("---\n");
            }
        }
        out.push('\n');
    }

    out
}

// ---------------------------------------------------------------------------
// Role-specific prompt builders
// ---------------------------------------------------------------------------

enum Role {
    Implementer,
    Reviewer,
    Tester,
    Auditor,
}

impl Role {
    fn name(&self) -> &'static str {
        match self {
            Role::Implementer => "implementer",
            Role::Reviewer => "reviewer",
            Role::Tester => "tester",
            Role::Auditor => "auditor",
        }
    }

    /// Allowed tools for this role when invoking claude.
    fn allowed_tools(&self) -> String {
        let base = match self {
            Role::Implementer => format!("Edit,Write,Read,Bash,Glob,Grep,WebFetch,WebSearch"),
            // Reviewers/testers/auditors: read-only file tools + restricted Bash patterns
            Role::Reviewer | Role::Tester | Role::Auditor => {
                format!("Read,Glob,Grep,WebFetch,WebSearch,Bash(git diff:*),Bash(git log:*),Bash(git show:*),Bash(git status:*),Bash(npm test:*),Bash(npx:*),Bash(cargo test:*),Bash(pytest:*),Bash(python -m pytest:*),Bash(python -m unittest:*),Bash(uv run:*),Bash(make test:*),Bash(go test:*),Bash(cat:*),Bash(head:*),Bash(tail:*),Bash(wc:*),Bash(ls:*),Bash(find:*)")
            }
        };

        format!("{base},{BACKLOG_TOOLS},{REMEMBER_TOOLS}")
    }
}

/// Look for an audit.md file in the service's repo. Checks:
///   .claude/commands/audit.md
///   docs/rules/audit.md
/// Returns the file contents if found, None otherwise.
fn find_audit_prompt(workdir: &str) -> Option<String> {
    let base = PathBuf::from(workdir);
    let candidates = [
        base.join(".claude/commands/audit.md"),
        base.join("docs/rules/audit.md"),
    ];
    for path in &candidates {
        if path.is_file() {
            if let Ok(content) = fs::read_to_string(path) {
                if !content.trim().is_empty() {
                    eprintln!(
                        "backlog-dispatch: found audit prompt at {}",
                        path.display()
                    );
                    return Some(content);
                }
            }
        }
    }
    None
}

/// Get a git diff of the ticket branch against the main branch.
/// This scopes the audit to only the changes made by agents.
fn get_branch_diff(workdir: &str, ticket_id: i64) -> String {
    let main = get_main_branch(workdir);
    let branch = worktree_branch(ticket_id);

    // Try diff against main branch
    let output = Command::new("git")
        .args(["diff", &format!("{main}...{branch}"), "--stat"])
        .current_dir(workdir)
        .output();

    let stat = match &output {
        Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout).to_string(),
        _ => String::new(),
    };

    // Get the full diff (limited to reasonable size)
    let full_output = Command::new("git")
        .args(["diff", &format!("{main}...{branch}")])
        .current_dir(workdir)
        .output();

    let full_diff = match &full_output {
        Ok(o) if o.status.success() => {
            let raw = String::from_utf8_lossy(&o.stdout).to_string();
            // Limit diff to ~50k chars to avoid blowing up the prompt
            if raw.len() > 50_000 {
                format!("{}\n\n... diff truncated at 50k chars (full diff is {} bytes) ...", &raw[..50_000], raw.len())
            } else {
                raw
            }
        }
        _ => String::new(),
    };

    if stat.is_empty() && full_diff.is_empty() {
        // Fallback: diff against last few commits
        let fallback = Command::new("git")
            .args(["diff", "HEAD~5", "--stat"])
            .current_dir(workdir)
            .output();
        let fallback_stat = match &fallback {
            Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout).to_string(),
            _ => "No diff available.".to_string(),
        };
        return format!("## Changes Summary (last 5 commits)\n```\n{fallback_stat}\n```\n");
    }

    format!(
        "## Changes Summary (branch {branch} vs {main})\n```\n{stat}\n```\n\n## Full Diff\n```diff\n{full_diff}\n```\n"
    )
}

fn build_prompt(
    role: &Role,
    ticket: &Ticket,
    service: &Service,
    comments: &[Comment],
    audit_enabled: bool,
    audit_context: &str,
) -> String {
    let ticket_data = format_ticket(ticket, service, comments);

    let stages = if audit_enabled {
        "implement → review → test → audit"
    } else {
        "implement → review → test"
    };
    let pipeline_context = format!(
        "## Pipeline Context\n\
         This ticket flows through a multi-stage pipeline: **{stages}**.\n\
         Each stage is handled by a different agent. If a reviewer, tester, or auditor rejects the work, \
         the ticket returns to the implementer with comments explaining what needs to change.\n\
         You are the **{}** in this pipeline.\n\n",
        role.name()
    );

    let tool_reference = format!(
        "## Tool Reference\n\
         - `backlog_update(ticket_id={id}, status=\"...\")` — change ticket status\n\
         - `backlog_comment(ticket_id={id}, body=\"...\", author=\"{role}\")` — add a comment\n\
         - `backlog_comments(ticket_id={id})` — read all comments\n\
         - `session_context(action=\"recall\", query=\"...\")` — recall session memories\n\
         - `session_context(action=\"save\", content=\"...\")` — save session memories\n\n",
        id = ticket.id,
        role = role.name(),
    );

    let instructions = match role {
        Role::Implementer => format!(
            "## Instructions — Implementer\n\n\
             **FIRST**: Set ticket status to claim it:\n\
             `backlog_update(ticket_id={id}, status=\"in_progress\")`\n\n\
             Then:\n\
             1. Recall any relevant session memories.\n\
             2. Read the ticket comments carefully — if there are review/test rejection comments, \
                address **every** issue raised. Do not ignore any feedback.\n\
             3. Read the codebase to understand the current state before making changes.\n\
             4. Implement the fix or feature described in the ticket.\n\
             5. Find and run the project's tests (look for Makefile, package.json scripts, pytest, cargo test, etc.).\n\
             6. When all tests pass and the work is complete:\n\
                `backlog_update(ticket_id={id}, status=\"to_review\")`\n\
             7. If you get stuck or need more information:\n\
                `backlog_comment(ticket_id={id}, body=\"<explain what's blocking you>\", author=\"implementer\")`\n\
                `backlog_update(ticket_id={id}, status=\"todo\")`\n\
             8. Save any important context about the codebase or your changes for future sessions.\n\n\
             **NEVER** skip directly to \"done\" — all work must go through review and testing.\n\
             **NEVER** delete tests to make them pass.\n\
             **NEVER** remove functionality to fix a build.\n",
            id = ticket.id,
        ),
        Role::Reviewer => format!(
            "## Instructions — Code Reviewer\n\n\
             You do NOT have Edit or Write permissions. You cannot modify files. \
             Your job is to **find problems**, not to implement fixes.\n\n\
             **FIRST**: Set ticket status to claim it:\n\
             `backlog_update(ticket_id={id}, status=\"under_review\")`\n\n\
             Then:\n\
             1. Recall any relevant session memories.\n\
             2. Use `git log --oneline -20` and `git diff HEAD~5` (adjust range as needed) to identify \
                what the implementer changed. Focus your review on these changes.\n\
             3. For each changed file, also read surrounding code and related files to check that \
                the changes are consistent with the broader codebase.\n\
             4. Check for:\n\
                - Does the implementation actually address the ticket description?\n\
                - Correctness: logic errors, off-by-one, missing null/error handling\n\
                - Security: injection, auth bypass, data leaks\n\
                - Edge cases: empty inputs, concurrent access, large data\n\
                - Were tests added or updated for the new behavior?\n\
             5. **If the implementation is correct and complete:**\n\
                `backlog_comment(ticket_id={id}, body=\"Approved. [brief summary of what you verified]\", author=\"reviewer\")`\n\
                `backlog_update(ticket_id={id}, status=\"to_test\")`\n\
             6. **If there are issues:**\n\
                For each issue, comment with the file, line, and specific problem:\n\
                `backlog_comment(ticket_id={id}, body=\"Issue: [file:line] [description]\", author=\"reviewer\")`\n\
                Then reject:\n\
                `backlog_update(ticket_id={id}, status=\"todo\")`\n\
             7. Save any important context for future sessions.\n\n\
             **You MUST find and report real issues.** Do not rubber-stamp. \
             If you approve, explain specifically what you verified and why it's correct.\n",
            id = ticket.id,
        ),
        Role::Tester => {
            let success_status = if audit_enabled { "to_audit" } else { "done" };
            let success_note = if audit_enabled { " (proceeds to audit)" } else { "" };
            format!(
                "## Instructions — Tester\n\n\
                 You do NOT have Edit or Write permissions. You cannot modify files. \
                 Your job is to **verify the implementation works**, not to implement fixes.\n\n\
                 **FIRST**: Set ticket status to claim it:\n\
                 `backlog_update(ticket_id={id}, status=\"testing\")`\n\n\
                 Then:\n\
                 1. Recall any relevant session memories.\n\
                 2. Read the ticket description and all comments to understand what was implemented.\n\
                 3. Find the project's test suite. Look for:\n\
                    - `Makefile` (try `make test`)\n\
                    - `package.json` (try `npm test`)\n\
                    - `Cargo.toml` (try `cargo test`)\n\
                    - `pytest.ini` / `setup.cfg` / `pyproject.toml` (try `pytest` or `uv run pytest`)\n\
                    - Test files matching `test_*`, `*_test.*`, `*_spec.*`\n\
                 4. **Run the full test suite** and capture the output. Do NOT skip this step. \
                    Do NOT claim tests pass without actually running them.\n\
                 5. Read the code paths relevant to the ticket to verify the logic is sound.\n\
                 6. **If all tests pass and the implementation is correct{success_note}:**\n\
                    `backlog_comment(ticket_id={id}, body=\"All tests pass. [N tests run, N passed]. [brief verification summary]\", author=\"tester\")`\n\
                    `backlog_update(ticket_id={id}, status=\"{success_status}\")`\n\
                 7. **If tests fail or you find issues:**\n\
                    Include the exact test output and failure message:\n\
                    `backlog_comment(ticket_id={id}, body=\"FAIL: [test name] — [error message]. [how to reproduce]\", author=\"tester\")`\n\
                    `backlog_update(ticket_id={id}, status=\"todo\")`\n\
                 8. Save any important context for future sessions.\n\n\
                 **You MUST actually run tests.** Reading test files is not sufficient. \
                 Report exact pass/fail counts from the test runner output.\n",
                id = ticket.id,
            )
        },
        Role::Auditor => format!(
            "## Instructions — Auditor\n\n\
             You do NOT have Edit or Write permissions. You cannot modify files. \
             Your job is to **audit the changes against the project's rules and standards**, \
             not to implement fixes.\n\n\
             **FIRST**: Set ticket status to claim it:\n\
             `backlog_update(ticket_id={id}, status=\"auditing\")`\n\n\
             Then:\n\
             1. Recall any relevant session memories.\n\
             2. Read the audit rules below carefully — these are the project's own conventions.\n\
             3. Review ONLY the changes shown in the diff below. Do NOT audit the entire repo.\n\
             4. For each rule, check whether the recent changes violate it.\n\
             5. **If the changes comply with all rules:**\n\
                `backlog_comment(ticket_id={id}, body=\"Audit passed. [list which rules were checked and how they passed]\", author=\"auditor\")`\n\
                `backlog_update(ticket_id={id}, status=\"done\")`\n\
             6. **If there are violations:**\n\
                For each violation, comment with the file, line, rule violated, and description:\n\
                `backlog_comment(ticket_id={id}, body=\"AUDIT VIOLATION: [rule name] — [file:line] [description]\", author=\"auditor\")`\n\
                Then reject:\n\
                `backlog_update(ticket_id={id}, status=\"todo\")`\n\
             7. Save any important context for future sessions.\n\n\
             **Focus on the diff, not the whole codebase.** Only flag violations in changed code.\n\
             **Be specific.** Every violation must cite a file path, line number, and which rule it breaks.\n\n\
             ---\n\n\
             {audit_context}\n",
            id = ticket.id,
            audit_context = audit_context,
        ),
    };

    format!("{ticket_data}\n{pipeline_context}{tool_reference}{instructions}")
}

// ---------------------------------------------------------------------------
// Subcommands
// ---------------------------------------------------------------------------

fn run_dump(ticket_id: i64) -> ExitCode {
    let db = db_path();
    let conn = match Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("error: cannot open {}: {e}", db.display());
            return ExitCode::from(1);
        }
    };

    let (ticket, service) = match load_ticket(&conn, ticket_id) {
        Some(pair) => pair,
        None => {
            eprintln!("error: ticket #{ticket_id} not found");
            return ExitCode::from(1);
        }
    };

    let comments = load_comments(&conn, ticket_id);
    let _ = io::stdout().write_all(format_ticket(&ticket, &service, &comments).as_bytes());
    ExitCode::SUCCESS
}

fn spawn_agent(role: &Role, prompt: &str, workdir: &str, log_file: &PathBuf) -> bool {
    eprintln!(
        "backlog-dispatch: spawning {} agent in {}",
        role.name(),
        workdir
    );

    let file = match OpenOptions::new().create(true).append(true).open(log_file) {
        Ok(f) => f,
        Err(e) => {
            eprintln!("backlog-dispatch: cannot open log file: {e}");
            // Fall back to inherited stderr
            let status = Command::new("claude")
                .arg("-p")
                .arg(prompt)
                .arg("--output-format")
                .arg("stream-json")
                .arg("--verbose")
                .arg("--allowedTools")
                .arg(role.allowed_tools())
                .current_dir(workdir)
                .stdin(Stdio::null())
                .stdout(Stdio::inherit())
                .stderr(Stdio::inherit())
                .status();
            return matches!(status, Ok(s) if s.success());
        }
    };
    let stderr_file = file.try_clone().unwrap_or_else(|_| {
        OpenOptions::new()
            .create(true)
            .append(true)
            .open(log_file)
            .expect("log file")
    });

    let status = Command::new("claude")
        .arg("-p")
        .arg(prompt)
        .arg("--output-format")
        .arg("stream-json")
        .arg("--verbose")
        .arg("--allowedTools")
        .arg(role.allowed_tools())
        .current_dir(workdir)
        .stdin(Stdio::null())
        .stdout(Stdio::from(file))
        .stderr(Stdio::from(stderr_file))
        .status();

    match status {
        Ok(s) if s.success() => {
            eprintln!("backlog-dispatch: {} agent finished successfully", role.name());
            true
        }
        Ok(s) => {
            eprintln!(
                "backlog-dispatch: {} agent exited with {}",
                role.name(),
                s.code().map_or("signal".to_string(), |c| c.to_string()),
            );
            false
        }
        Err(e) => {
            eprintln!("backlog-dispatch: failed to launch claude: {e}");
            false
        }
    }
}

fn worktree_dir(ticket_id: i64) -> PathBuf {
    let home = env::var("HOME").expect("HOME not set");
    PathBuf::from(home).join(WORKTREE_DIR).join(format!("ticket-{ticket_id}"))
}

fn worktree_branch(ticket_id: i64) -> String {
    format!("ticket-{ticket_id}")
}

/// Create or update the worktree for a ticket. Returns the worktree path.
fn setup_worktree(ticket_id: i64, repo_dir: &str) -> Result<PathBuf, String> {
    let wt_path = worktree_dir(ticket_id);
    let branch = worktree_branch(ticket_id);

    if wt_path.is_dir() {
        // Worktree exists — update it by rebasing on the main branch
        eprintln!("backlog-dispatch: updating existing worktree at {}", wt_path.display());
        // Fetch latest from the main repo's current branch
        let main_branch = get_main_branch(repo_dir);
        let status = Command::new("git")
            .args(["rebase", &main_branch])
            .current_dir(&wt_path)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        match status {
            Ok(s) if s.success() => {
                eprintln!("backlog-dispatch: worktree rebased on {main_branch}");
            }
            _ => {
                // Rebase failed — abort and continue with current state
                let _ = Command::new("git")
                    .args(["rebase", "--abort"])
                    .current_dir(&wt_path)
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status();
                eprintln!("backlog-dispatch: rebase failed, continuing with current worktree state");
            }
        }
        return Ok(wt_path);
    }

    // Create parent dir
    if let Some(parent) = wt_path.parent() {
        let _ = fs::create_dir_all(parent);
    }

    eprintln!("backlog-dispatch: creating worktree at {} (branch: {branch})", wt_path.display());

    // Check if branch already exists (from a previous run that was cleaned up partially)
    let branch_exists = Command::new("git")
        .args(["rev-parse", "--verify", &branch])
        .current_dir(repo_dir)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false);

    let status = if branch_exists {
        Command::new("git")
            .args(["worktree", "add", &wt_path.to_string_lossy(), &branch])
            .current_dir(repo_dir)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .status()
    } else {
        Command::new("git")
            .args(["worktree", "add", "-b", &branch, &wt_path.to_string_lossy()])
            .current_dir(repo_dir)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .status()
    };

    match status {
        Ok(s) if s.success() => {
            eprintln!("backlog-dispatch: worktree created");
            Ok(wt_path)
        }
        Ok(s) => Err(format!("git worktree add exited with {}", s.code().unwrap_or(-1))),
        Err(e) => Err(format!("failed to run git: {e}")),
    }
}

/// Get the main branch name (main or master) for a repo.
fn get_main_branch(repo_dir: &str) -> String {
    for candidate in ["main", "master"] {
        let ok = Command::new("git")
            .args(["rev-parse", "--verify", candidate])
            .current_dir(repo_dir)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        if ok {
            return candidate.to_string();
        }
    }
    // Fallback: use HEAD
    "HEAD".to_string()
}

/// Merge the worktree branch into main and clean up.
fn merge_worktree(ticket_id: i64, repo_dir: &str) {
    let wt_path = worktree_dir(ticket_id);
    let branch = worktree_branch(ticket_id);
    let main_branch = get_main_branch(repo_dir);

    if !wt_path.is_dir() {
        eprintln!("backlog-dispatch: no worktree to merge for ticket #{ticket_id}");
        return;
    }

    eprintln!("backlog-dispatch: merging {branch} into {main_branch}");

    // Merge in the main repo
    let status = Command::new("git")
        .args(["merge", &branch, "--no-edit"])
        .current_dir(repo_dir)
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .status();

    match status {
        Ok(s) if s.success() => {
            eprintln!("backlog-dispatch: merge successful");
        }
        _ => {
            eprintln!("backlog-dispatch: merge failed — leaving worktree in place for manual resolution");
            return;
        }
    }

    // Remove worktree
    let _ = Command::new("git")
        .args(["worktree", "remove", &wt_path.to_string_lossy()])
        .current_dir(repo_dir)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();

    // Delete the branch
    let _ = Command::new("git")
        .args(["branch", "-d", &branch])
        .current_dir(repo_dir)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();

    eprintln!("backlog-dispatch: worktree cleaned up");
}

fn run_dispatch(ticket_id: i64) -> ExitCode {
    let db = db_path();
    let log_file = log_path(ticket_id);

    // Initial validation
    {
        let conn = match Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY) {
            Ok(c) => c,
            Err(e) => {
                eprintln!("error: cannot open {}: {e}", db.display());
                return ExitCode::from(1);
            }
        };

        let (_, service) = match load_ticket(&conn, ticket_id) {
            Some(pair) => pair,
            None => {
                eprintln!("error: ticket #{ticket_id} not found");
                return ExitCode::from(1);
            }
        };

        if service.workdir.is_empty() {
            eprintln!(
                "error: service '{}' has no workdir — register it with a workdir to enable dispatch",
                service.name
            );
            return ExitCode::from(1);
        }

        let workdir = PathBuf::from(&service.workdir);
        if !workdir.is_dir() {
            eprintln!(
                "error: workdir '{}' for service '{}' does not exist",
                service.workdir, service.name
            );
            return ExitCode::from(1);
        }
    }

    // Set up worktree for isolated work
    let agent_workdir = match setup_worktree(ticket_id, &{
        let conn = Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
        let (_, svc) = load_ticket(&conn, ticket_id).unwrap();
        svc.workdir
    }) {
        Ok(path) => path,
        Err(e) => {
            eprintln!("backlog-dispatch: failed to set up worktree: {e}");
            eprintln!("backlog-dispatch: falling back to main workdir");
            let conn = Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
            let (_, svc) = load_ticket(&conn, ticket_id).unwrap();
            PathBuf::from(svc.workdir)
        }
    };

    // Check for audit.md in the service's repo (use main workdir, not worktree)
    let service_workdir = {
        let conn = Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
        let (_, svc) = load_ticket(&conn, ticket_id).unwrap();
        svc.workdir
    };
    let audit_prompt = find_audit_prompt(&service_workdir);
    let audit_enabled = audit_prompt.is_some();
    if audit_enabled {
        eprintln!("backlog-dispatch: audit step enabled for this service");
    } else {
        eprintln!("backlog-dispatch: no audit.md found — audit step will be skipped");
    }

    // Pipeline loop — rejections counts how many times the ticket bounces back to todo.
    // Spawns is just for logging. The cap is on rejections, not total agent spawns.
    let mut rejections = 0;
    let mut spawns = 0;
    let mut advanced_past_todo = false;
    let mut active_waits = 0;

    loop {
        if rejections >= MAX_REJECTIONS {
            eprintln!(
                "backlog-dispatch: ticket #{} rejected {} times — aborting",
                ticket_id, rejections
            );
            return ExitCode::from(1);
        }
        if active_waits >= MAX_ACTIVE_WAITS {
            eprintln!(
                "backlog-dispatch: waited too long for active status to clear on ticket #{} — aborting",
                ticket_id
            );
            return ExitCode::from(1);
        }

        // Re-read ticket fresh each loop (status may have changed)
        let conn = match Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY) {
            Ok(c) => c,
            Err(e) => {
                eprintln!("error: cannot open {}: {e}", db.display());
                return ExitCode::from(1);
            }
        };

        let (ticket, service) = match load_ticket(&conn, ticket_id) {
            Some(pair) => pair,
            None => {
                eprintln!("error: ticket #{ticket_id} disappeared from DB");
                return ExitCode::from(1);
            }
        };

        let comments = load_comments(&conn, ticket_id);
        drop(conn);

        let status = ticket.status.as_str();

        eprintln!(
            "backlog-dispatch: spawn {} (rejections {}/{}) — ticket #{} status: {}",
            spawns + 1,
            rejections,
            MAX_REJECTIONS,
            ticket_id,
            status
        );

        let role = match status {
            "open" | "todo" => {
                if advanced_past_todo {
                    rejections += 1;
                    eprintln!(
                        "backlog-dispatch: ticket #{} rejected (back to {}) — rejection {}/{}",
                        ticket_id, status, rejections, MAX_REJECTIONS
                    );
                    if rejections >= MAX_REJECTIONS {
                        eprintln!(
                            "backlog-dispatch: ticket #{} rejected {} times — aborting",
                            ticket_id, rejections
                        );
                        return ExitCode::from(1);
                    }
                }
                Role::Implementer
            }
            "to_review" => { advanced_past_todo = true; Role::Reviewer }
            "to_test" => { advanced_past_todo = true; Role::Tester }
            "to_audit" => { advanced_past_todo = true;
                if !audit_enabled {
                    // Shouldn't happen (tester only sets to_audit when audit is enabled)
                    // but handle gracefully by skipping to done
                    eprintln!(
                        "backlog-dispatch: ticket #{} is to_audit but no audit.md found — skipping to done",
                        ticket_id
                    );
                    return ExitCode::SUCCESS;
                }
                Role::Auditor
            }
            "done" | "closed" => {
                eprintln!(
                    "backlog-dispatch: ticket #{} is {} — pipeline complete",
                    ticket_id, status
                );
                // Merge worktree branch into main and clean up
                merge_worktree(ticket_id, &service.workdir);
                return ExitCode::SUCCESS;
            }
            // Active statuses mean an agent is (or was) working.
            // Wait for TTL to revert it — does NOT count as a rejection.
            "in_progress" | "under_review" | "testing" | "auditing" => {
                eprintln!(
                    "backlog-dispatch: ticket #{} is in active status '{}' — waiting for TTL revert ({}/{})",
                    ticket_id, status, active_waits + 1, MAX_ACTIVE_WAITS
                );
                active_waits += 1;
                thread::sleep(STALE_CHECK_DELAY);
                continue;
            }
            other => {
                eprintln!(
                    "backlog-dispatch: ticket #{} has unknown status '{}' — aborting",
                    ticket_id, other
                );
                return ExitCode::from(1);
            }
        };

        spawns += 1;
        active_waits = 0; // reset wait counter after a successful spawn

        // Build audit context for auditor: rules from audit.md + diff of changes
        let audit_context = if matches!(role, Role::Auditor) {
            let rules = audit_prompt.as_deref().unwrap_or("");
            let diff = get_branch_diff(
                agent_workdir.to_str().unwrap_or(&service.workdir),
                ticket_id,
            );
            format!("## Project Audit Rules\n\n{rules}\n\n---\n\n{diff}")
        } else {
            String::new()
        };

        let prompt = build_prompt(
            &role,
            &ticket,
            &service,
            &comments,
            audit_enabled,
            &audit_context,
        );
        spawn_agent(&role, &prompt, agent_workdir.to_str().unwrap_or(&service.workdir), &log_file);

        // Let DB writes from the agent settle before re-reading
        thread::sleep(SETTLE_DELAY);
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().collect();

    match args.len() {
        2 => {
            let ticket_id: i64 = match args[1].parse() {
                Ok(id) => id,
                Err(_) => {
                    eprintln!("error: ticket-id must be an integer");
                    return ExitCode::from(1);
                }
            };
            run_dispatch(ticket_id)
        }
        3 if args[1] == "--dump" => {
            let ticket_id: i64 = match args[2].parse() {
                Ok(id) => id,
                Err(_) => {
                    eprintln!("error: ticket-id must be an integer");
                    return ExitCode::from(1);
                }
            };
            run_dump(ticket_id)
        }
        _ => {
            eprintln!("usage: backlog-dispatch <ticket-id>");
            eprintln!("       backlog-dispatch --dump <ticket-id>");
            ExitCode::from(1)
        }
    }
}
