# Supervisor work style

This file covers how the supervisor AI chats with the user, the scheduling rhythm after being woken by background tasks each round, and the boundary for review rulings and changing code itself. Read it when the supervisor takes over or resumes a session, and again when a timed reminder requests a reread; use it with the [main workflow](../SKILL.md), [progress board](progress-board.md), and [pre-PR review](verification.md).

## Chat replies

- All human-facing text uses Chinese. For day-to-day chat rules against internal terms and formatting see the [main workflow](../SKILL.md), and for the full writing spec see [human-speak](../../human-speak/SKILL.md); written documents, tickets, and PR bodies keep technical details, with file paths, line numbers, and commands under the final `## 给 AI 的细节` (details for AI) section.
- Each round's progress reply uses 1–2 sentences to state the result and next step, with details in the progress board; bad news is stated directly with numbers.
- When the user must decide something, assume the user has been away a long time; explain five things from the start: background, blocker, each option and its consequences, the supervisor's recommendation and reason, and a short reply word; also send a mobile notification and mark that ticket as `等你拍板` (awaiting your decision) on the progress board.

## Rhythm of each wake-up

After a background task wakes the supervisor, do four things in order in the same turn, so no task hangs:

1. First read the five-line summary at the top of the worker and reviewer receipts (what was asked, why, what was done, the result, what is left), then read the conclusion marker (`VERDICT`) on the last line of a reviewer reply to judge whether this step passed; read the full text only when something conflicts or needs checking.
2. In the same turn dispatch the next step (fix, re-review, or finish), and update the web progress board (`board.py set`) along the way.
3. Overwrite this session's open-loops list (`open-loops.md`) with the current state and next step, and re-attach the background wait command (`agy-task.py wait`).
4. Finally tell the user the result and next step in 1–2 plain sentences.

Go early and parallelize whenever possible (for concurrency caps and rhythm see [dispatch rhythm and quotas](worker-sessions.md)). For formal review, first let DeepSeek review until all PASS, then dispatch the Sol final review; when dispatching a fix, wait for that round's DeepSeek seats to return, and dispatch the Sol final review separately once. For things with an external time window (cutting over a database, deploying, installing on the host), dispatch preparation a day ahead instead of waiting for the day of the window.

After the last `ship --merge` success of this batch, before the final report, or when the user asks, assign someone to check the records according to the [process QA manual](manual/process-qe.md).

## Boundary table and re-review rulings

### Boundary table and checks before sending for review

- Stateful tickets review the boundary table first, and code is dispatched only after the boundary table passes.
- When boundary table review has only B-class suggestions left (see [severity comparison](review-verdict.md) for levels), do not open another separate re-review round; let the author fix them before implementation and verify them together when the implementation code goes to review.

### How to write a re-review brief

- Every round's re-review brief states the IDs of the previous round's findings and their evidence paths.
- `## Goal` stays the same fixed sentence without commit hashes (otherwise `resume` refuses to continue). The latest commit under review is written on its own line in `## Current state` as `HEAD: <sha>`, while `Baseline` is only the comparison baseline; this round's changes and reasons go in `## Current state` and `## Why`. When the review copy's HEAD does not match it exits `2`, and a missing line only warns; rules in [resume and re-review](worker-sessions.md).
- Prefer `agy-task.py resume` to continue the same seat, and attach the corresponding re-review template in `## Why`. `--runs-dir` is not inherited; when omitted it uses `AGY_TASK_RUNS_DIR`, then falls back to `~/.agent-runs`; if the original run used a custom directory, pass that same directory explicitly. After the commit is fixed, use `git worktree add --detach <review-copy path> <SHA under review>` to make a clean copy for read-only review, verify HEAD, then pass it as `--cwd`. Only when the original run record is found does it inherit the review activity ID and risk tier, and enable `--guard` by default:
  ```bash
  python3 skills/coding-compass/scripts/agy-task.py resume \
    --id <previous-round review run ID> \
    --brief <re-review brief.md> \
    --cwd <review-copy path> \
    --runs-dir <original run record root directory> \
    --why "original seat re-reviews after fixes"
  ```
- Post-fix re-review scope is decided according to [pre-PR review](verification.md): the DeepSeek diff re-review brief gives only the previous round's failed items, the fix diff range, and explanations, requires tracing all callers of changed functions, and names one fixed DeepSeek to run the changed module's whole group of tests and write the command and log path clearly; Sol narrow recheck only checks the items it raised itself in the previous round, at most once, using the [Sol narrow-scope recheck template](worker-brief-header.md). The continuation note attaches only the previous round's receipt and rule file locations; full text is attached only in the first round. Reviewers first check item by item whether old findings are fixed and whether the fix introduces new problems, then recheck according to scope.

### How to write a fix brief

- First merge and deduplicate findings from multiple reviews, marking items mentioned by multiple reviewers at once.
- Put verification scripts that can reliably reproduce the problem ("reproduction probes") directly into acceptance criteria, and for each write the fix and the tests that must be added.
- When dispatching a worker that writes code (especially models in `executor_note_roles`), the brief must state what is forbidden, to prevent adding features or breaking original checks in passing.

### Supervisor rulings, un-fixed closure, and self-edit limit

- **Reduce to a single entry point**: trigger conditions and follow-up actions are in [convergence rules](verification.md); to change the approved scope or acceptance, get user approval according to [how to change a plan](plan-format.md).
- **Rulings on record and "not fixing" closure**: rulings are recorded in only one place: `<ticket number>-rulings.md` under the plan directory `~/.agent-runs/_plans/<session>/` (cleanup does not delete that place), appended on the spot for each ruling; ticket comments are generated from this file, and the plan's `Decisions` keeps only one line pointing to it. Then have the original review seat confirm according to [how the supervisor rules](verification.md); a supervisor ruling cannot replace a formal seat's PASS.
- **Process rules recorded on the spot**: a rule the user explicitly asks in conversation to write into the process is recorded on the spot in `coding-compass` or the target repository's AGENTS instructions, not merely kept in the current session's memory.
- **Limit on the supervisor editing code itself and authorization beyond it**: when the supervisor exceptionally edits code itself, only comments, docs, pure strings, and obvious typos are allowed; decision conditions, caught error types, rules for matching text, branches, and results returned by functions all count as logic and must be dispatched to a worker according to [model roles](backends.md). Even with fully automatic `yolo` mode enabled, or when the user says "the faster the better" or "do not over-test", this rule is not relaxed; when it is truly necessary to go beyond scope for the supervisor to edit itself, the user must name this exact spot for approval in chat, and the user's exact words and the file name are recorded in the plan's `Decisions`.

### Reducing rejection rounds

At the end of each review round and when each ticket merges, record in the ticket comment or progress board "how many rounds this ticket was rejected, the main cause of each round, and how to avoid it next time", and pick one actionable improvement to write into `coding-compass` or project rules. Four practices:

1. Before writing code, write the [interface and invariants card](plan-format.md) and review it before starting work;
2. If the same spot is rejected a second time because of a state combination, stop patching and open a big roundtable;
3. For an executor reviewer (`executor`) digging deep into one angle per division of labor, if it times out once, narrow the scope or replace the person;
4. Keep production code sent for review at about 1,500 lines or less at a time; split it first if it exceeds that.
