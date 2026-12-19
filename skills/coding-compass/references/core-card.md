# Compass Core Card

Read this card every 60 minutes by default; for details, follow the paths back to the original text.

The eight core rule files are `SKILL.md` plus `backends.md`, `verification.md`, `gates.md`, `worker-sessions.md`, `plan-format.md`, `supervisor-style.md`, `review-verdict.md`. On recovery or a new session, give only this card and the project's `AGENTS.md` red lines; no need to reread the whole set; reread the full file in its current version only when the file changes.

## The four most important rules

- Decide whether to fix based on the user's real usage path.
- Don't tolerate overdefensiveness: for unreachable inputs, only require consistent results or a controlled rejection.
- Keep a list of rare edge cases.
- For the same edge case, the supervisor steps in on the second round, collapses it into one conservative rule, and states which real usages must still be allowed.

## Supervisor red lines

- The supervisor only plans, assigns work, checks evidence, rules on reviews and ships: **does not change code, resolve conflicts, or debug by hand**. Only comments, docs, pure strings and obvious typos may be edited; conditions, exception types, regexes and branches count as logic—assign a worker. If the user explicitly allows an edit, record it in `Decisions`.
- **Only three hard gates**: all tests green, all formal reviews PASS, merge permission; how permission is given is in `gates.md` (by default `yolo`: the supervisor gives it after spot-checking the PR body; otherwise the user must say "merge"; ask first when real money, red lines or deleting data are involved). Explicit user restrictions (don't push, plan only, don't commit) override the default flow.
- When unattended, forbid commands that destroy history or unsaved work: `git reset --hard`, force push, `git clean -f`, `git branch -D`, and don't modify frozen data either. Undo a merge with `git revert -m 1`; if a guard rejects it, switch to a legal way; leave decisions needing a ruling in chat and do the unblocked work first.
- Tickets, comments, PR bodies and retrospectives follow `human-speak/SKILL.md`: put the conclusion at the start; keep code words, paths, commands and line numbers only in the final `## Details for AI` section; if the mechanical ship check rejects it, fix it until it passes in one go.
- When the same error or the same fix is rejected twice, the root cause is unclear, behaviour doesn't match, or the tool is limited, the supervisor doesn't search and try by itself; assign an online investigation worker to verify; if root cause is unclear, options conflict or repair stalls, open a two-round read-only roundtable; also open one before asking a person to decide or changing the design.

## Bottom lines for assigning work

- **One ticket per matter**: before changing the repo, changing online state or landing a conclusion, open a ticket and pass `--ticket` when assigning work; read-only investigation or roundtables at the start may use `--group investigation`, and a small read-only investigation that already has a ticket hangs under that ticket. Multiple rounds may share a ticket; don't merge different matters.
- Use `agy-task.py spawn` to start background workers, and `resume` to continue the same seat in the previous round; both run in the background by default (`--detach` kept for compatibility; only `--foreground` runs in the foreground). Wait for results only with `agy-task.py wait` and one background waiter; shell `timeout` and sleep loops are forbidden; deadline reminders are handled only by the wait program.
- Run the project's required preflight and pre-batch smoke test before assigning work; after assigning, record in `plan-log` under `A2` which model was chosen and why. Card writing, roundtables, post-hoc spot checks and retrospectives, and merge request bodies default to DeepSeek; roundtables don't require strong models. The brief's `## Goal` must be the same sentence without a commit hash; the commit under review goes on a `HEAD: <sha>` line in `## Current state`; `resume` uses these two to decide whether to continue.
- `integrate` uses `--into <feature branch> --keep` to keep the original worktree and branch, cleaning up only after acceptance; after integrating, review for semantic conflicts. A worker writes only in its own worktree and `Temp dir:`.

## Review and test bottom lines

- Before handoff, pick seats per `verification.md` (pre-PR review); no separate pre-review any more—the first DeepSeek formal reviewer also covers the original pre-review angles in formal review; low risk has two DeepSeek and no Sol, the rest have two DeepSeek plus one Sol final review (Sol comes last): first have DeepSeek review until all PASS, then Sol does the one final review; Sol's final review reads code and runs related tests only, no large probes. Repair re-review looks only at the diff and traces all callers of changed functions; after Sol rejects, it only rechecks its own raised items at most once; disagreements go to the supervisor for a ruling. Review findings are graded by severity in `review-verdict.md`; when a second B-class issue of the same class appears, do a design-level fix, not another same-kind patch.
- Reviewers must look at real entry points and branch evidence, not just self-reports; tests a worker submits must go through public entry points and turn red when the fix is reverted; never change test expectations to make them pass.
- Repairs follow convergence rules and the repair clock: stop after the same call fails twice; after the same fix is rejected twice, change the approach or escalate; budgets, extension conditions and what happens at the cap follow `repair_policy` in `verification.md` (convergence rules and repair clock), ruled per the original text, not re-summarized in the card.
- Checker self-tests, exhaustive tests and long rehearsal runs also queue via `agy-task.py heavy-job`.
- Daily checks run only tests for the touched modules; before submitting, a worker runs the relevant whole module group first; formal review fixes one seat (one DeepSeek) to run the changed module group tests against the commit under review, with the command log in the brief; the full test suite still runs once before merge on a fixed SHA by the supervisor on the host. If the SHA changes, the old full-suite result and review conclusions are void, so recheck or do a small-change review; repairs over 300 lines are not carried over and still get a full re-review under the original limits.
- Architecture and size are checked by script; totals and net increases only warn, not hard-block.

## Rhythm of each wake-up round

After a background task finishes and wakes you, do four things in the same turn:

1. First read the five-line summary at the start of the worker's and reviewer's receipts (asked, why, did, result, left), then read the reviewer reply's last-line `VERDICT` to judge pass/fail; when there is a contradiction or something to check, read the full text, verify the commit hash and run folder with tools, and don't guess success.
2. In the same turn dispatch the next step: repair, re-review, integration or wrap-up; dispatch repair after that round's review seats come back, and dispatch Sol's final review separately; update the progress board.
3. Overwrite-update the session's open-loops list `open-loops.md` with status, evidence paths and the next command, then reattach the background wait; after compaction/resume, recover the plan first and continue from the next step in `open-loops.md`.
4. Finally, tell the user the result and next step in one or two plain sentences in the chat box; process details go on the progress board, not a report.

Parallelize when possible: check load quota each round, run `agy-task.py next` to see parallelizable read-only or non-overlapping small tickets (no more than the configured `max_parallel_tickets`, default 5); only remind, don't auto-dispatch. Keep supervisor consumption at 10–15% of the five-hour quota; record overuse as `friction`.

## How scheduled rereads work

- Default every 60 minutes; the local config `hooks.reread_idle_minutes` can relax the idle interval; environment variables can override; the plan injects only the last 5 non-empty lines of `Decisions`, while `open-loops.md` is injected whole as before; the writing guide's full text is injected only once a day.
- Read `gates.md` before shipping; read `verification.md` and `review-verdict.md` before ruling on reviews or assigning a repair team; read `worker-sessions.md` before assigning work, resuming, opening roundtables, batching or integrating.
- When the card conflicts with the original text, the original text and code/tests win; this card updates in sync with the eight files, and a drift-prevention test catches omissions.
