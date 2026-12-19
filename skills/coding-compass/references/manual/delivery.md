# Delivery manual

This manual covers how changes finally get shipped: how `ship` is called, how the PR body is assembled, how self-check credentials are generated, and how working trees and disk space are cleaned up after merge. Read it on demand only before preparing a PR, running `ship`, manually cleaning up a ticket, or running disk checks; it belongs to the on-demand layer and does not count toward the eight hot layer files reread each round. Rules for deciding whether something can be merged and when to ask the user are still in the [main workflow](../../SKILL.md) and [release operations](../gates.md). Here, `ship` is this tool's shipping entry point: it checks gates, pushes the branch, and creates or updates a PR; by default it does not merge.

## ship-usage

### ship arguments and read-only preflight

`agy-task.py ship` only pushes and creates/updates a PR by default; merging always uses `--merge`, following the merge permission rules in [release operations](../gates.md). Every run also tries to turn on the "automatically delete branch after merge" setting for the current repository (no permission or no network only warns and does not block shipping).

Below are complete examples in three steps: preflight, actual shipping, merge. The examples use `medium` risk and 3 review seats (2 DeepSeek + 1 Sol final review); in practice replace the number of seats and run IDs according to `agy-task.py roles` and the current ticket; do not copy `--risk medium` to run high-risk tickets.

```bash
# 1. Read-only preflight before shipping (lists all blockers; does not push, create/modify a PR, or change repository settings)
python3 skills/coding-compass/scripts/agy-task.py ship \
  --cwd <worktree path> --runs-dir <runs root directory> \
  --ticket owner/repo#N --risk medium \
  --review <seat-1-run-id> --review <seat-2-run-id> --review <seat-3-run-id> \
  --body-file <PR-body.md> --title "<PR title>" \
  --base main --branch <branch name> --dry-run --why "offline delivery gate check"

# 2. Actually ship the PR (run directly when push/PR is already authorized; same arguments, just drop --dry-run)
python3 skills/coding-compass/scripts/agy-task.py ship \
  --cwd <worktree path> --runs-dir <runs root directory> \
  --ticket owner/repo#N --risk medium \
  --review <seat-1-run-id> --review <seat-2-run-id> --review <seat-3-run-id> \
  --body-file <PR-body.md> --title "<PR title>" \
  --base main --branch <branch name> --why "create or update PR"

# 3. Run after obtaining permission per the merge permission rules in release operations (same arguments, plus --merge)
python3 skills/coding-compass/scripts/agy-task.py ship \
  --cwd <worktree path> --runs-dir <runs root directory> \
  --ticket owner/repo#N --risk medium \
  --review <seat-1-run-id> --review <seat-2-run-id> --review <seat-3-run-id> \
  --body-file <PR-body.md> --title "<PR title>" \
  --base main --branch <branch name> --merge --why "confirmed merge according to merge permission rules"
```

Here `ship --review <run-id>` takes each seat's run ID; `spawn --review k/m` at review dispatch takes the seat index and total seat count; they are not interchangeable.

Arguments and limits:
- `--ticket`: pass once for each issue to close; no default, repeatable.
- `--spec`: fill the parent spec issue when there is a separate parent spec. When omitted, use the value of the first `--ticket`, suitable for an independent ticket with no parent spec. Omitting both reports an error. For splitting into child tickets see [task graph](../plan-format.md).
- `--risk`: review risk tier; values `high`, `medium`, `low`, `structural`, **default `high`**. It must match the opening review activity snapshot; medium, low, or structural review sessions must explicitly pass the corresponding tier, otherwise `ship` checks against the `high` seat count and they do not match. When the project configures `high_risk_paths` and this commit hits one, the machine promotes `low`/`medium` to `high`, and `structural` keeps structural review (see [project configuration](../project-config.md#how-high-risk-is-determined)).
- `--review`: pass each formal review seat's latest run ID once, repeatable, not passed by default; for any risk tier a merge must list all records for this session seat by seat; only shipping without merge may omit it, see [ship review requirements](#ship-review-requirements).
- `--threshold`: line threshold for large changes, default `300`.
- `--base`: baseline branch for the PR, default `main`; `--branch` is the branch to ship, default current branch; `--remote` default `origin`; when `--title` is not passed, prefer the ticket title of the first `--ticket`, and if not found use the commit message; when an automatic title starts with `w-` or `Merge `, `ship` refuses and requires `--title` to give a human title; when the branch already has an open PR, keep its title, neither changing the title nor refusing.
- `--dry-run`: only evaluate all gates and do one read-only repository settings check, listing all blockers at once; does not push, create/modify a PR, or change repository settings; combining with `--merge` is refused; off by default.
- PR body HEAD line: `ship` only recognizes the short commit hash immediately after `HEAD:` or `HEAD：`; when that hash does not match the commit being shipped, it refuses by default and gives the corrected full line in the error; only when `--fix-body-head` is explicitly passed does it automatically replace it with the current short commit hash and continue, keeping other commit hashes on the same line (such as first version, baseline) as they are; when the body has no HEAD line it does not add one and continues as before.
- `--merge`: merge the PR, used according to the merge permission rules in [release operations](../gates.md); off by default. Before merging it first queries the remote for the latest commit on the target branch (without changing local remote-tracking branches) to confirm it is an ancestor of the commit being shipped; if the branch is behind, or the existing PR's target branch differs from this `--base`, passing `--merge` refuses to merge without pushing or creating a PR; a failed query or missing target branch also refuses and states why, suggesting rebasing or merging the latest mainline first and then rerunning the full test suite on the new commit; without `--merge` (including `--dry-run`), being behind only prints the same reminder to stderr and does not block shipping. After a successful merge it also looks up `<ticket number>-rulings.md` in this session's plan directory for each `--ticket`; if present it posts it as a comment on the corresponding ticket (body goes through `--body-file`); if there is no file it only prints a notice, and a failed post only logs a warning and does not affect merging. When the project enables `require_milestone`, before merging it checks that every `--ticket` has a milestone and refuses with the missing tickets listed if any is missing; `--dry-run` also lists that as a blocker; after a successful merge it reminds: if this ticket changed phase status, update the status sentence on that roadmap line; write child ticket progress into the parent ticket. After success, count at most one retrospective per ticket (counted separately per repository; threshold is local configuration `retro.every_merged`, default 8, `0` disables); after a retrospective run `agy-task.py retro-done --note <comment link> --runs-dir <runs root directory>` in the checkout directory of the corresponding repository to clear only that repository's count.
- `--skip-retro "<reason>"`: when `ship` detects this PR has more than 3 rounds or a review rejection and the body has no `## Retrospective` section, it prints a retrospective reminder but does not block shipping; if you confirm no retrospective is needed, pass this argument to skip the reminder and record the reason in `decisions.jsonl`.
- `--pr-writer-run`: run-id of the body writer. `ship` only verifies that it is a `pr_writer` run linked to this `--ticket`; `finish` uses it to continue when the body needs rework.
- `--no-cleanup`: when used with `--merge`, skip automatic cleanup after merge (cleanup is on by default, i.e. not skipped).
- `--keep-ticket-open`: supported by both `ship` and `finish`; when a multi-card ticket is merged across several times, the body may use `Refs #N` instead, and after merge keep that ticket's temporary directory (remote branch, worktree, and merged local branch are still cleaned up as usual).

### Finishing command finish

After all formal reviews PASS, use `finish` as one command to run the whole wrap-up: first run the same preflight as `ship --dry-run`, and whether review passes is judged only by the review gate here; after preflight passes, if the body is only missing subsections or has code words at the start, continue the body writer worker to fix it (up to 2 times); if only the full-test record is missing, the program runs the full test suite; finally run preflight once more and report whether it can ship.

```bash
python3 skills/coding-compass/scripts/agy-task.py finish \
  --cwd <worktree path> --runs-dir <runs root directory> \
  --ticket owner/repo#N --risk medium \
  --review <seat-1-run-id> --review <seat-2-run-id> --review <seat-3-run-id> \
  --body-file <PR-body.md> --base main \
  --pr-writer-run <body-writer run-id>
```

By default it does not push, create a PR, or merge. `--review` is required, at least one seat; omitting it directly reports an argument error and exits. Before running the full test suite it checks whether the `--cwd` working tree is clean, and stops if there are uncommitted changes, so a full-test record attached to a commit SHA does not test uncommitted code; after continuing body writing, before the full test suite, and before printing "ready to ship" it also verifies HEAD has not changed. `--pr-writer-run` must be a run with `task_role=pr_writer` linked to this `--ticket`, otherwise continuation is refused. With `--ship`, after the full test suite passes and before opening the PR, it replaces test placeholders in the evidence line with this run's "N tests all passed (K skipped), short commit SHA". The evidence line is a line that starts with `完整测试` or `全测` (both mean "full test"), optionally followed by `结果` ("result"); if the line contains any of `<全测数字>` ("full-test number"), `待补` ("to be filled"), or `待主管` ("to be filled by supervisor"), replace the whole line. Other lines containing these words are left alone and not blocked. The full-test command does not accept a command line argument: the Compass repository always uses `skills/coding-compass/tests/run_full.py`, and other projects read `test_command` from project configuration and execute it through `full-suite`. Any failing step prints the reason and the original file location and exits non-zero; on all green, the summary gives HEAD, the full-test record, the body path, and "ready to ship".

To continue opening the PR after printing "ready to ship" and run pre-ship smoke dispatch, add `--ship`, then use the repeatable `--smoke-cwd <project directory>` to specify projects to smoke-dispatch:

```bash
python3 skills/coding-compass/scripts/agy-task.py finish \
  --cwd <worktree path> --runs-dir <runs root directory> \
  --ticket owner/repo#N --risk medium \
  --review <seat-1-run-id> --review <seat-2-run-id> --review <seat-3-run-id> \
  --body-file <PR-body.md> --base main \
  --pr-writer-run <body-writer run-id> \
  --ship --smoke-cwd <project A> --smoke-cwd <project B>
```

`--ship` reuses the same arguments to invoke `ship`, push the branch, and open the PR, without merging; merging is still decided separately by the supervisor. Then each `--smoke-cwd` dispatches a read-only task using the current working tree's `agy-task.py`, runs `git log --oneline -1` and `ls | head -5`, and waits for them all to finish (at most 15 minutes), confirming one by one that the terminal state is `SUCCESS` and the receipt's `Conclusion` is `completed`. When all succeed, the last line prints "PR opened and smoke dispatch passed: <PR link>" and exits 0; when only `--ship` is passed and no `--smoke-cwd`, the last line is "PR opened (no smoke dispatch): <PR link>", also exits 0. If any step fails, it names whether it got stuck opening the PR, which smoke dispatch, or waiting timeout, includes the run ID, and exits 1. Passing only `--smoke-cwd` without `--ship` reports an argument error.

### ship review requirements

**The command minimum check is not the same as the merge requirement.** Regardless of the size of the change, `ship` requires at least one formal review PASS seat on the commit being shipped; when `--review` is not passed and the change is small, it only automatically finds one current formal PASS seat from the run records by ticket, which satisfies only the command minimum check and does not mean merge is allowed.

The merge requirement is: medium-risk, high-risk, and structural releases cannot omit `--review`, and must pass all formal review records for that session one by one with `--review` (2 DeepSeek + 1 compliant Sol final review; structural also only 1 Sol), and there must be a compliant Sol PASS among them; low-risk merges likewise must pass `--review` with both DeepSeek formal seats one by one (no Sol), and cannot rely only on the one seat PASS found automatically. Only when pushing and opening a PR without merging may `--review` be omitted and take the command minimum check.

When total additions and deletions reach `--threshold` (default 300 lines), when `--large` is passed, or when any `--review` is passed, `ship` checks the full lineup and must receive the latest run ID of every seat; seats that meet the [small-change carry-over conditions](../verification.md) may carry over an old PASS. Test-only changes also have a new branch that looks only at `test_*.py` and is no more than 300 lines; conditions and handling are in [small-change carry-over conditions](../verification.md). If a small change hits a project-declared `high_risk_paths`, `ship` does not accept the one-seat PASS found automatically; pass the full lineup according to the calculated risk tier, with `low`/`medium` promoted to `high` and `structural` still structural review.

How many seats to dispatch is decided by [verification and review](../verification.md). When a PASS is missing, dispatch review with the [formal review commands](verification-details.md). See [ship gate checks](testing-planning.md#ship-checks) for seat-by-seat acceptance details.

### Self-check credentials and verification directory commands

`ship` (including `--dry-run`) and `self-check` prefer the locally recorded `origin/<target branch>` to compute the changes involved in self-checks. If that record is not found, they print a notice and use the local target branch. If neither reference is found, the self-check credential check reports an error. To refresh the remote branch record, run `git fetch origin` first.

Before shipping, if the project declares `self_checks` in `pyproject.toml` (`[tool.coding-compass].self_checks`) or `.coding-compass.toml`, when a change hits a declared path generate credentials for the SHA being shipped with the following command:

```bash
python3 skills/coding-compass/scripts/agy-task.py self-check --cwd <directory> --name <rule name>
```

Credentials are written to `<git-common-dir>/compass/self-check/<sha>/<rule name>.json`. When a rule already configures `command`, `--cmd` override is not allowed, and `ship` checks the command matches; after the SHA being shipped changes, it must be rerun. If one of those two config locations declares `verify_dir`, `ship` also checks whether `<verify_dir>/expiring/<N>-*` folders for every `--ticket` in the commit being shipped and for every `--spec` closed by `Closes` in the body have been deleted; if not deleted it refuses to ship and prints the paths to delete; when `verify_dir` is not configured it skips this (see [verification tools directory](../verification.md) for details).

### PR and ticket body templates and report assembly

PR titles and the sections above, ticket and requirement issue bodies, issue comments, and retrospective comments are all written according to [human-speak](../../../human-speak/SKILL.md): put the human-facing part first, with the conclusion in the first sentence, and collect details for AI to check (file paths, line numbers, commands, etc.) under the final `## 给 AI 的细节` (details for AI) section (ticket bodies use the same structure).

- 每个 ticket 写 (write for each ticket): `Closes #N` for each ticket; for cross-repository tickets write `Refs owner/repo#N`; for a spec write `Closes #N` or `Refs #N`, and one `Closes` on the same issue can cover both; when shipping a non-final card of a multi-card ticket with `--keep-ticket-open`, change it to `Refs #N`, and do not write any closing word for that ticket (such as `Closes`, `Fixes`, `Resolves`); do not put backticks around closing words.
- When the target repository differs from the ticket repository, `ship` refuses to ship and prints a directly runnable `gh pr create` command instead of silently dropping the ticket association.
- Non-empty fixed section template (the heading `## 给 AI 的细节` means "details for AI" and is matched literally by the human-speak check):

```markdown
## Plain Language
<opening paragraph written for humans; first sentence is the conclusion, saying what is going on now, what this solves, what people need to know or decide; do not mix in paths, line numbers, or commands>
## Summary
<explain the change scope and issue links in plain language>
Docs: changed <which one> (or: Docs: no change needed because <reason>)
## Evidence
<explain in plain language what was tested and the result>
## Merge Danger
<one-way door (hard to undo) or two-way door (reversible) and the reason; impact radius: affected features and users>
## 给 AI 的细节
<details for AI to check: file paths, line numbers, commands, SHA being shipped, full test command and counts, review records, etc.>
```

Report assembly details:
- Draft and final: when review starts, dispatch `roles.pr_writer` to draft in the run directory (you cannot reassign to a model without `pr_writer` qualification; see [models and backends](../backends.md)); during the full test suite it is available for user review; after full-test evidence is frozen, only fill in final numbers to finalize, reusing evidence and numbers already checked during implementation and review, and do not rerun commands just to write the report. After the PR is opened, post one comment with the key points (conclusion, numbers, items awaiting a decision) to the requirement issue.
- For a PR that does not need its own retrospective, write a 3-line summary in the body (what was done, how it was verified, anything unexpected).
- Outside the fixed sections, write as needed: what was done and why; structure diagrams (code module relationships, data or file layout); the process and review findings for each slice; actual result numbers; how to use it; things the user needs to decide; glossary.
- Run the "how to use" example once against the current public interface before writing it.
- For memory numbers use USS or private (process-exclusive amount); RSS double-counts shared mappings and is only a side note; when judging memory limits, state the measurement basis.
- Use mermaid for process and structure diagrams, top to bottom, with each box saying "uses: which model/tool/module".
- Long-term evidence boundary: for where one-off investigation scripts and temporary run outputs go, see [verification tools directory](../verification.md); only evidence to keep long term (benchmarks, golden answers, data builds, cross-engine comparisons) goes into the target repository's `docs/evidence/`, keeping only conclusions, reproduction conditions (commands, commits, data fingerprints, machine conditions), and limits. Large historical outputs may move into an existing reliable archive, but the default tests must still be able to obtain the needed fixed inputs locally; facts newly discovered and rules changed by this PR are written into the corresponding living docs, and the PR body only references them.

### Cleanup and disk check commands

After `ship --merge` succeeds, it automatically deletes the PR's remote branch and runs `cleanup` for each `--ticket`: archive first, then delete that ticket's working tree (create an `archive/<branch name>` ref for unmerged work, package changes with modifications into `~/.agent-runs/_worktree-archive`), and do the same even when unmerged or modified; with `--keep-ticket-open` it only deletes working trees that are merged and clean. Besides working trees registered in `run.json`, it also finds unregistered working trees in ticket temporary directories or whose branch/directory name contains the ticket number (≥100, matched on numeric boundaries), skipping those occupied by runs for other tickets or other ticket temporary directories; it does not touch `claude/*` or `.claude/worktrees`, and the summary lists what was deleted or kept. `_worktree-archive` entries expire and are deleted after 30 days; `archive/*` branch refs are kept. When directly using `gh pr merge` or closing or abandoning a ticket, run this manually right away:

```bash
# Preview entries to clean up (fetch first and judge merge against origin/<base>)
python3 skills/coding-compass/scripts/agy-task.py cleanup --ticket owner/repo#N

# Clean up a merged ticket for real
python3 skills/coding-compass/scripts/agy-task.py cleanup --ticket owner/repo#N --apply

# Clean up an abandoned ticket (first save unmerged commits to archive/<branch name>, package changes into ~/.agent-runs/_worktree-archive, then delete the working tree)
python3 skills/coding-compass/scripts/agy-task.py cleanup --ticket owner/repo#N --abandon --apply

# Read-only disk check (run at milestone wrap-up or when the system disk is > 70%: check usage of both disks, working trees, temporary directories, >1G logs, and >7-day orphan test processes; report only, do not delete; warn additionally when working trees > 30, compass temp > 20G, or _worktree-archive > 5G)
python3 skills/coding-compass/scripts/agy-task.py disk-check
```

When `status` finds leftovers for merged or closed tickets it reminds you (handled ones are not reminded again and have a cooldown so it does not spam). For batch cleaning of backlog working trees see [worktree-commit](tools-sessions.md#worktree-commit) and [session rules](../worker-sessions.md).
