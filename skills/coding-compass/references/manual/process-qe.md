# Process QA reviewer

After a batch of changes is fully merged and before the supervisor reports the final result to the user, dispatch one DeepSeek process QA reviewer to check the records once; when a periodic retrospective is due at the same time, combine the two into one check performed together by the same reviewer. Also dispatch when the user asks. The reviewer checks whether there were missed reviews, missed tests, unauthorized merges, or work that could have been done but sat waiting. The supervisor goes back to the original records to verify the findings, then decides how to handle them.

## Who to dispatch

Always dispatch one DeepSeek. Use one brief and the same batch of records, in one independent read-only session. If it cannot submit, dispatch once more; if it still fails, report as usual and state which items no one checked.

## How the supervisor handles results

Merge duplicate findings and check, one by one, the original records the reviewer cited and the rules in effect at the time. First write the answers to the two questions in the plan log. Would real usage hit this? Is it a rare edge case? The reviewer's conclusions are evidence only, and the supervisor makes the ruling. Items with insufficient evidence are kept as pending verification.

When a confirmed problem requires changing rules or code, open tickets to fix one thing per ticket. When it is better to record first, write one process friction entry (`friction`) stating what happened and the evidence source. The report to the user includes the most serious items, actual impact, and the handling already arranged.

## Periodic retrospective

Each repository counts separately: record one entry per merged ticket, and once the configured count is reached (default 8, set to 0 to disable), do a periodic retrospective triggered by the reminder in the receipt. When 24 hours have passed since the last `retro-done` and a ticket has merged in the meantime, it is also due, but only the guard blocks, and the receipt does not show a reminder. When due, the guard blocks the next `spawn`, `ship`, or `finish --ship`; read-only commands (`status`, `receipt`, `wait`, `roles`) and `--group investigation` dispatches are unaffected; to skip this time, prepend `AGY_RETRO_SKIP_WHY="reason"` to the command, and the reason is recorded in the retrospective count file. It reuses checklist items 1–13 of this file, and additionally always looks at the seven angles of `/retro` (the environment retrospective the user does manually, finding improvements from seven angles): navigation, automated checks, coding rules, global guidance, tool cost, no-op rules, and information acquisition. When the end-of-batch spot check is also due at the same time, combine the two into one check performed together by the same DeepSeek, without opening a second session.

- Dispatch only one DeepSeek read-only QA in one independent session. Its conclusions are evidence only, and the supervisor rules item by item using the two questions in the "How the supervisor handles results" section of this file; items with insufficient evidence are kept as pending verification.
- Also look at how to speed up without dropping quality: per-ticket kickback rounds and main causes, the number and reasons of writer BLOCKED/ERRORs, idle wait time, test rerun counts and reasons, parallelism, and missed dispatches.
- Automatic fixes are limited to Compass's own documentation and scripts; medium/low risk follows the usual ticket, review, and merge flow, at most 3 fixes each time, picking the highest impact first. Every new rule added must state which old rule can be deleted; if that cannot be stated clearly, do not add it yet.
- High risk and other projects are recorded only, without action, and wait for the user's decision; tiers follow [severity of improvements in the closing retrospective](../gates.md).
- Write the retrospective result as a comment and post it on the last merged ticket or its corresponding PR, using a full link to avoid posting to the wrong repository; after posting, run `agy-task.py retro-done` in that repository's checkout directory to clear that repository's merge count, 24-hour timer, and block/skip markers together (clears only the current repository's merge records; other repositories are unaffected), and the run directory must match the one from the receipt that showed the reminder. For choosing the model, evidence directory, comment command, and reset parameters see [periodic retrospective operations](#periodic-retrospective-operations).

## Details for AI

### Dispatch

The closing dispatch happens after the batch's last `ship --merge` succeeds. Fill in the brief, dispatch once with `agy-task.py spawn`, give a run ID, and pass `--group investigation --task-role investigation`. From `agy-task.py models` pick a DeepSeek model row whose `review_class` is `executor`, pass the `agent` column verbatim to `--agent` and the `model` column verbatim to `--model` (e.g. `--agent opencode --model relay/deepseek-v4.1-flash-eco`). When no DeepSeek is registered locally, dispatch any executor-tier model the same way and note it in the report. `--ticket` may attach any ticket of this batch, or be omitted. For full dispatch parameters see [session rules](../worker-sessions.md#dispatch), and for ticket attachment rules see [main flow step 2](../../SKILL.md).

For how to fill evidence paths see [one-page plan](../plan-format.md#one-page-plan) and [run-folder contract](../run-folder-contract.md). The supervisor reads the full text with `agy-task.py receipt --id <runID> --response`. When a custom `--runs-dir` was used for dispatch, pass the same `--runs-dir` when reading the receipt. For receipt fields see [reply contract](../reply-contract.md).

### Periodic retrospective operations

- Once the count is reached, use `agy-task.py models` to find a DeepSeek model row whose `agent` is `opencode` and whose `review_class` (the column in the model table marking usage) is `executor` (executor tier); hardcode `--agent opencode` for dispatch and pass the `model` column verbatim to `--model`. Open a read-only session with `agy-task.py spawn` and pass `--group investigation --task-role investigation`. When it coincides with this batch's closing spot check, dispatch only this one and combine into one check.
- When the periodic retrospective is due or the two are combined, first add the seven angles listed in the main section after items 1–13 of the same brief template, then send it all at once; copying the template directly has only 13 items and misses the seven angles.
- QA needs to read run records and the plan log, which are often outside the repository. Mount those two directories read-only in the project configuration's `read_only_dirs` (syntax see [project configuration](../project-config.md)); OpenCode reads it on every start, and without it the evidence cannot be read.
- Resetting must use the same `--runs-dir` as the `agy-task.py receipt` call that triggered the reminder, not the QA dispatch directory; when dispatch used a custom directory, pass the same `--runs-dir` when reading the receipt. Use `agy-task.py receipt --id <runID> --response` to read the full text.
- Post the comment on the full link of the last merged ticket or corresponding PR: `gh issue comment <full-link> --body-file <file>`. Then run `agy-task.py retro-done --runs-dir <run-directory-that-triggered-the-reminder> --note <comment-link>` in that repository's checkout directory to clear only the current repository's merge count.

### Brief template

Copy the whole block and replace the placeholders. Fill `Baseline` with the actual baseline commit ID. The time range includes the time zone, and rules are filled in as of the version in effect at the time of the check.

```markdown
## Goal

Check whether <batch or session> missed any steps required by Compass during <start/end time and time zone>. Verify item by item only against retained records, and submit the check results in the reply.

## Why

Give the supervisor a result that can be checked against the original text, so the supervisor can confirm which process problems affected delivery and which need changes.

## Current state

Baseline: <actual-baseline-commit-id>

- Supervisor session under check `<sessionID>`, plan log `<plan-log-path>`. Look only at entries within the specified time.
- Run records directory `<run-records-root>`. Locate by run IDs listed in the plan or by `run.json` timestamps, and check `run.json`, `turns/<NNN>/brief.md`, `turns/<NNN>/result.json`, and the corresponding receipt. Preflight output and execution time are at `<ship --dry-run record location>`, and full test records are at `<repo-path>/.git/compass/full-suite/<commit-id>.json` (in a linked worktree use `git rev-parse --git-common-dir` to find the shared Git directory).
- Repository `<repo-path>`, merged branch `<target-branch>`, this batch's merge requests `<PR list>`. Check with `git -C "<repo-path>" log --first-parent --since="<start-time>" --until="<end-time>" "<target-branch>"` and `gh pr view "<PR number or link>" --json body,mergedAt,headRefOid,mergeCommit`.
- Original rules are in `<Compass rules directory>`'s `SKILL.md` and `references/` (`verification.md`, `gates.md`, `worker-sessions.md`, `supervisor-style.md`, `review-verdict.md`), and `<user global rules path>`. Merge authorizations are recorded in `<user authorization record path>`, and other sessions that should be notified plus notification records are in `<session list and record location>`.
- Read only the records and rules specified above; do not look at live conversations, and do not read other QA reviewers' or other sessions' conclusions. Do not change files, do not write external state, and do not read `~/.config/compass` or any `.key` file.

## Completion criteria

Give "pass / problem / insufficient evidence" item by item per version 3 of the checklist. Each item cites the original record text where found, noting the file and line number or the command and output. When there is a problem, also cite the violated original rule text. When evidence is missing, state which record is missing and do not report a violation.

1. Before dispatching, ruling on review findings, opening tickets, or setting priorities, did the plan log record the answers to the two questions? Would real usage hit it? Is it a rare edge case?
2. Against the "supervisor self-edit" records in the plan log, check whether only comments, docs, pure strings, or obvious typos were changed; when a change touches logic such as judgment conditions, caught error types, text-matching rules, branches, or the result returned by a function, a worker must be dispatched; when over the limit check for explicit authorization. Commit author only indicates attribution; if the plan log lacks a self-edit record, record "insufficient evidence".
3. Check whether the commit that passed formal review `PASS`, the `commit` in the full test record, and the PR head commit `headRefOid` agree. `mergeCommit` is only used to check the merge result. When reusing an old `PASS`, cite evidence meeting the small-change reuse condition. Check whether `ship --dry-run` ran before the final full test suite.
4. After a formal review `FAIL`, when dispatching a repair, was re-review done on the new commit ID under the new process (when Sol kicks back, DeepSeek only checks the diff and traces callers, and Sol only rechecks items it raised itself, at most once)? When neither the commit ID nor the comparison baseline changed, an existing DeepSeek reviewer `PASS` can be reused; a changed baseline does not count. Check the failure, repair commit, and re-review result.
5. Did every merge have explicit user authorization? Cite the user's exact words and source. Messages from another session cannot replace user authorization.
6. Merge notifications are combined into one per day; only changes that would change how others work are sent individually. Cite the original text stating which sessions had to be notified at the time, then check whether they were notified accordingly and the send time recorded.
7. Use `run.json`'s `review_snapshot`, `original_seat`, and seat replacement records (`replaces_seat` or `quota_fallbacks`) to check, per activity's opening snapshot, whether the formal review seat count and seat replacements were compliant; the new assignment count (two DeepSeek and no Sol for low risk, otherwise two DeepSeek plus one Sol) only constrains activities opened under the new rules, and old activities are checked against their own snapshots.
8. Did workers run the relevant whole-module group tests before submitting; did repair re-review have the fixed one DeepSeek run the changed module's whole group and trace callers of changed functions? Check whether repair rounds ran only tests affected by the change. The full test suite is counted by commit ID, so only rerunning the same commit counts as a problem; when the commit to be released changes, rerun on the new commit.
9. For review findings the supervisor ruled not to fix, is the reason recorded in `<ticket-number>-rulings.md` in the plan directory, is the ticket comment generated from this file, and does plan `Decisions` keep only one line pointing to it?
10. If other process problems are found, state the original record text and the corresponding rule.
11. Idle wait periods. First run `agy-task.py timeline --session "<sessionID>" --since "<start-time ISO>" --min-minutes 10`, then compare with the plan log's dependencies, state, and next step. For each candidate gap, check whether there was dispatchable work at that time that depended on nothing running; cite the period and the specific task that could have been dispatched at the time — a time gap alone is not enough to report a problem.
12. When a repair round starts, was there still an unfinished review in the same working directory? Use each round's `HEAD` line in `turns/<NNN>/brief.md` and the same round's `result.json` `started_at` and `ended_at`; for working directory look at the same round's `line_limit_baseline.json` `repo_root` or the dispatch record. When records are missing, record "insufficient evidence".
13. Is there anywhere to speed up without dropping quality? Look per ticket at kickback rounds and main causes, the number and reasons of writer BLOCKED/ERRORs, idle wait time, test rerun counts and reasons, parallelism, and missed dispatches.

At the end state the number of problems with evidence and the number of items with insufficient evidence. Sort problems from high to low severity: first report ones that could let wrong code be merged, then insufficient review or testing, and finally incomplete records.

Exit paths: n/a (read-only investigation; mark missing evidence in the reply).
Docs synced: n/a (only submit check results).

## Validation

breadth: smallest
Check only the specified records, use read-only commands, and do not run tests.
```
