# Verification and review

This file sets out how to choose tests, dispatch review, handle rejection feedback, and when to stop patching or redesign. Read the test design before writing code, follow the pre-PR review when sending work for review and after fixes, and check the full test suite and delivery evidence before merging. Use this together with the [main workflow](../SKILL.md), [task plan](plan-format.md), and [review verdict format](review-verdict.md); full commands are in the [operating manual](manual/verification-details.md).

## Test design

Production code means the code users actually run. The writer is responsible for implementation and local tests; the supervisor rules on review findings and runs the final full suite.
For test directories, naming, resource markers, and the successor rule when deleting or merging tests, Python projects take [python-package-development §8](../../python-package-development/SKILL.md#8-tests) as the single source of truth; other projects follow their own test framework.
Pure documentation changes do not add tests; existing documentation assertions are updated alongside requirement rewrites, and you must not remove protections that are still valid. When a [design card](plan-format.md) applies and behavior changes, the writer first turns the card's verification checklist into failing tests, then implements until they pass.
Expected numbers are derived by replaying real repository code, not by writing a separate simulation.

### Choosing tests in three stages

The final full test run for a batch flow is launched by `batch run`; for the check order see the [batch manual](manual/testing-planning.md).

1. During implementation and fixes, run only the tests corresponding to this change and the static checks on changed files, meaning checks that catch formatting, type, and similar problems without running the program. For fixes, reproduce the failure first, then run until green.
2. After formal review passes and the code is basically settled, widen to the changed module, downstream modules that depend on it, code that calls it directly, and the project's required test tiers. Fix only what fails; decide re-review scope by [How to re-review after a fix](#how-to-re-review-after-a-fix).
3. Before merging, commit the implementation, fixes, document sync that can be settled early, and the final integration, then pin the release SHA, the Git commit ID. First integrate same-batch branches into an integration branch, and have the supervisor run the final full suite once on the host outside the sandbox. Run the project's `exhaustive` tier only when the corresponding code is touched; the [real-entry rehearsal](#real-entry-rehearsal) also happens in this stage.

The smoke check before starting work only confirms that basic functionality can start; local tests cannot pass as the final full run either. With no tested baseline, you cannot delete tests just because of a timeout.
Select tests by the project's resource markers. Write unrun, excluded, and skipped checks and their reasons into the receipt, for example `file_io` excluded by default by pytest, which marks test categories that need file I/O.
The receipt must state which tests were actually selected, how many were skipped and why; you cannot claim there are no exclusions based only on the result report. Fields and how to gather evidence are in [Full-suite entry point and locks](manual/verification-details.md).

### Which entry point to use for the full suite

- Projects integrated with Compass that use the Python test tool pytest use `agy-task.py full-suite`; it appends `--junitxml` by default, so do not pass report arguments again in `--cmd`.
- To verify the Compass tool itself use `python3 skills/coding-compass/tests/run_full.py`; it uses unittest, does not accept `--junitxml`, and must not be wrapped in `full-suite`.
- For other projects first check the full-test command in the project rules; for non-pytest see the [integration checklist](project-config.md). Report format, the two kinds of locks, and examples are in [Full-suite entry point and locks](manual/verification-details.md) and the [testing manual](manual/testing-planning.md#heavy-job).

Both entry points leave full-suite evidence; a record does not equal a pass. For how to verify, see [Full-suite entry point and locks](manual/verification-details.md).
Tests all use temporary directories and never read or write the user's real `~/.agent-runs`. Runtime data and reports are not written into the source being verified.

### Timing and machine use for the full suite

When you need to run the full suite, checker self-tests, exhaustive tests, rehearsal long runs, golden answers, or performance/timing runs, acquire a lock or join the queue instead of waiting on messages from each other.
The pytest full-suite entry point takes the host lock automatically; for other heavy tasks that need queueing, idle detection, or isolated timing, use `agy-task.py heavy-job run`; for read-only status use `heavy-job status`.
Compass's own full-suite lock only blocks other full suites of the same kind; when you need mutual exclusion against other heavy tasks, put `run_full.py` inside `heavy-job run`; commands are in [Full-suite entry point and locks](manual/verification-details.md).
For projects with pytest-xdist installed, writers running local tests do not need the heavy-task lock, but keep parallelism modest, for example `-n 4`, not `-n auto` which fills the machine.
In the fix stage heavy tasks are rejected by default; if you truly need to run one, add `--allow-in-repair` and leave a reason. For scope, timing statistics, and the quality-first exception see [Full-suite entry point and locks](manual/verification-details.md).

### Linux timing and cleanup boundaries

Linux performance acceptance only recognizes baselines of the same specification that satisfy six conditions; for cache declarations, cross-machine limits, cleanup tests, and real-machine commands see [Linux timing and cleanup](manual/verification-details.md).

### Randomized invariant checker

A randomized invariant checker is a script that randomly generates initial states and operation sequences and checks at every step that rules that must always hold still hold, such as key uniqueness or that identities of distinct objects are not merged; these rules are called "invariants". When coverage or match rate has a threshold, each threshold must also be paired with a correctness invariant hard-checked by code.
When state machines (results depend on current state and events), protection logic, external callbacks, verification checks, restart recovery, persisted state records, merging from multiple sources, or replacing an old implementation are involved, build the checker under `checkers/` in the project [verification tools directory](#verification-tools-directory) before starting work.
If formal review has rejected due to "missed state combination" once, you must also add a checker; do not keep waiting for reviewers to hit combinations by hand.

The checker must do at least these six things:

1. Go through real program entry points; external dependencies use offline stand-ins so external systems are not actually affected.
2. Use an event table to list inputs, external callbacks, failures, and restart points that actually occur.
3. Check invariants at every step.
4. On failure, output the random seed, the number that replays this random process, and shrink to the shortest failing sequence.
5. Run it first on the old code or deliberately broken code to show it catches the bug.
6. Write the number of seeds and elapsed time in the receipt, and enlarge the sample per [Progressive scaling](#progressive-scaling).

Before writing the generator, hold a two-round read-only discussion per [Long-running fixes that stall: hold a roundtable](#long-running-fixes-that-stall-hold-a-roundtable) to settle the dimension catalog, meaning which features and values are combined in testing.
Follow the [randomized checker details](manual/verification-details.md) for random generation, coverage counting, and filling blind spots; you cannot replace coverage and independent assertions with hand-picked templates or seed counts.

A writer fixing production code must not also change the checker's invariants and skip conditions. When assertions truly need changing, hand that to a separate checker writer, whose receipt explains item by item what changed and which dimension catalog it is based on.
The supervisor and reviewers check the checker diff every round. Never use a boolean switch to skip the whole run; exemptions may only target directly affected objects and steps.
Projects may declare `self_checks`, self-check rules triggered by path. Use `self-check` to generate a credential; `ship` (the delivery check command) verifies it by commit ID and rejects on failure. For config, commands, and coverage limits see [Self-checks and long-term tools](manual/verification-details.md).

## Pre-PR review

A PR is a change request ready to merge. Formal reviewers give a verdict according to the configured seats; the first DeepSeek formal reviewer also covers the original pre-review angles; a "seat" is one independent review responsibility that must be completed in this session.
Writing and review must be separate sessions; even the same model cannot review its own work. Before starting review or re-review, wait for the writer to finish and the runner to commit the changes, then verify the worktree is clean and the commit ID is pinned.
During review the worktree must have no uncommitted changes and no writer may modify it concurrently; if either happens, this round's result is void and you must pin the commit again before re-reviewing.

### Judge risk first, then take seats

`roles` is the role-to-model config table; the repository default is in `agents/agents.json`, and the effective value after local overrides is read with the command below.
`review_class=strong` marks a strong review model responsible for full judgment, `executor` marks an executor model that tests concrete angles, and `none` means no formal review grade. `roles.strong_models` lists the strong models.

```bash
python3 skills/coding-compass/scripts/agy-task.py roles --json
```

Judge structural first, then high risk, then classify the rest as medium or low. Scripts, config, and checkers are graded by their actual effect, not by extension alone; anything that can delete data or change critical behavior must be raised to high risk.

| Tier | Criteria | Formal seat config |
|---|---|---|
| Structural `structural` | Deleting a core execution module, splitting modules, refactoring across at least 3 subpackages, or net change of at least 1500 lines | `roles.round1_reviewers_structural` |
| High risk `high` | Core state transitions, irreversible external results, core persistent data, external callbacks, pre-checks for timed triggers, permission security, or project-declared `high_risk_paths` | `roles.round1_reviewers` |
| Medium risk `medium` | Other production code | `roles.round1_reviewers_medium` |
| Low risk `low` | Only tool scripts, config, documentation, without touching runtime state, locks, credentials, or external actions; touching runtime state or concurrency counts as medium risk | `roles.round1_reviewers_low` |

`high_risk_paths` are high-risk files or directories listed by the project; for config see [Project config](project-config.md). The first formal round must dispatch all seats according to the corresponding list; list order is seat number order, and repeated models mean different sessions.
Low-risk formal review uses two DeepSeek reviewers and no Sol; medium-risk, high-risk, and structural use two DeepSeek plus one Sol final reviewer, in the order DeepSeek, DeepSeek, Sol; first let DeepSeek reviewers review until all PASS, then ask Sol for one final review. Except for low risk, the Sol seat must be `review_class=strong` and cannot be replaced by an executor or `none`; roundtables all use DeepSeek and do not require a strong model (milestone research tool blocks that do not touch core high-risk areas may still use `--allow-no-strong`).
If any strong seat ends with `ERROR` or `TIMEOUT` (including quota failure), fill that seat per the fallback order without waiting for other seats to fail. Formal review uses `spawn --replaces-seat` for seat replacement; for order, permission, and retaining the original activity see [Writers and review seats](backends.md#writers-and-review-seats); if still insufficient, queue and wait, never downgrade. Formal review seats use different sessions; for architecture review candidates and timing see [Architecture and size gatekeeping](#architecture-and-size-gatekeeping).
When the first seat (`k=1`) uses `--review-risk low` but the change involves systemd unit files (path contains `systemd`, or ends with `.service`, `.slice`, `.timer`), `spawn` only prints a reminder suggesting `--review-risk medium`, without changing the exit code or tier.

### Pre-review capability retained (not dispatched by default)

Structural, first high-risk submissions, and medium-risk changes of 300 lines or more go straight to formal review, with the first DeepSeek formal reviewer also checking the original pre-review angles; see [What reviewers must actually test](#what-reviewers-must-actually-test).
The `roles.pre_reviewers` config and `--group review --task-role pre_reviewer` dispatch capability are retained, used only for manual supplementary review or reading old records; pre-review does not create a formal activity snapshot or count as a formal seat, and run IDs are still read as `pre-check-*`.

### How to dispatch formal review

For formal review, first let DeepSeek reviewers review from non-overlapping angles; when they find problems the writer fixes them and DeepSeek rechecks, until DeepSeek all PASS; finally ask Sol for one final review as gatekeeper (no Sol for low risk). Sol's final review only reads code and runs related tests; it does not do deep faceted digging or large-scale probes.
Every seat submits results per the [review verdict format](review-verdict.md), findings with `file:line`, basis, and fix direction; `PASS` passes, `FAIL` fails, `BLOCK` is blocked, and only all PASS passes.
Verify review targets against the merged role config and `review_class`; `none` cannot pose as a strong seat; for purpose resolution see [Fallback and recovery](backends.md#fallback-and-recovery).

Formal review must pass `--group review --task-role reviewer --review k/m`. `k` is this seat's number, `m` is the total seat count of the corresponding config list.
The first seat `k=1` creates the activity snapshot, the record that pins this session's risk, seats, and seat-replacement rules. Explicitly pass the actual tier such as `--review-risk medium`; if the first seat forgets, it defaults to `high` and may be rejected or create a high-risk activity that afterwards cannot be delivered as medium or low risk.
Later seats bind the same activity and explicitly pass the same risk. `--review-activity` is this session's activity ID; you may pick a unique value in advance and share it across seats, but you cannot casually substitute a ticket number for an existing activity ID.
Full commands for medium-risk first seat, later seats, status query, reading receipts, and re-review are in [Formal review commands](manual/verification-details.md).

Formal reviewer candidates are fixed by config and cannot be temporarily downgraded to fill a seat. For replacement eligibility, evidence identity, and network verification requirements see [Seat recognition and replacement details](manual/verification-details.md).

### What reviewers must actually test

The executor brief must say to first look at the diff for its own angle and append findings to `findings.md` in the assigned temp directory as they go. Each seat is limited to 15–25 minutes; you cannot say "read-only, no test runs" to cancel actual testing.
One fixed seat (one DeepSeek reviewer) runs tests and the whole-module test group for the changed module against the pending commit (remove the default fast-tier filter, include `file_io` and the `slow` marker, and do not substitute the fast tier; for example tests/live), with commands and log paths written into this seat's brief; other seats run probes; the full suite is still run only once before merging. Split batches over 10 minutes with `timeout 600`. Each seat reads from the real entry point down the call chain to the change, for example the main loop, external callback, or migration entry point. Each DeepSeek seat runs at least 3 counterexample probes (exactly 3, each with `timeout 120`). Re-review after a fix only looks at the fix diff, but must trace all callers of changed functions.

The first DeepSeek formal reviewer also checks the two original pre-review angles: verify the writer receipt's wiring table, meaning who actually calls new interfaces; reject outright if a new public function has no production caller (public library external examples or tests count as callers); verify the change does not exceed the task card scope. Both kinds of problems are rejected as formal review verdicts.
A probe is a minimal test written temporarily to verify a suspicion. State the input, expected value, and actual value; at least 1 is a scenario claimed to be fixed, and at least 1 is derived from the call chain and not named by the supervisor.
You may additionally run related existing tests. Conclusions without actual test evidence are for reference only.
Timeouts are stopped by the supervisor and handled according to the existing `findings.md`; narrow the scope and re-dispatch on the first timeout, and on a second timeout of the same angle replace with a strong model qualified for formal review, not a non-review model.

Before submitting for review, the writer checks item by item against the approved boundary table and last round's feedback, writes "done" or "not done" in the receipt with file line numbers or test names, commands and actual outputs.
Tasks with a design card still must complete the card's checklist, the comparison review, and the requirement to rewrite the card after two rejections. Public interface boundary cases and exact internal import exceptions must be written before implementation for review.

### Coverage checklist

Check everything in one pass on the first round; you cannot report only one item per round. In the receipt's `## Review coverage`, mark each item below `checked`, `problem`, or `n/a`; for format see the [reply contract](reply-contract.md).

- Authorization: whether it exceeds user permission.
- Production callers: whether new public functions have production callers (public library external examples or tests count as callers), and whether the change exceeds the task card scope.
- Identity fingerprint: whether it truly checks the claimed object, build, or version.
- Access records: whether actual reads and writes match the agreement.
- Statistical sample and missing values: whether denominator, sampling, and missing-value handling are correct.
- Null values and error states: whether results are consistent or controlled refusals.
- Import boundaries: whether module dependencies and public/internal entry points match the agreement.
- Documentation: whether rules and implementation agree, and whether necessary explanations are synced.
- Simplicity: whether there are extra layers and duplicated code or duplicated tests with no value.
- Deletable code: name places that can be deleted and explain who takes over the original protection.
- Real-shape test fixtures: whether test data preserves the [actual data contract](#real-entry-rehearsal).
- Randomized checker: when there is a checker, specifically look for real events it has never generated; if none, mark `n/a`.

Check deleted or merged tests against the single source of truth for test design; you cannot substitute seed counts for independent assertions. Review Python code per [python-package-development](../../python-package-development/SKILL.md); a new test with the same entry point, conditions, and results and no extra value counts as duplication.
Data changes run at least one real-data invariant query, recording duplicate-key counts and multi-category object identity spot checks, and similar results.
Rule changes verify the decision table against the checks line by line. When an applicable cross-rule interaction exists, there must be a "composition with adjacent rules / calculation steps" section; a missing row, missing coverage, or a rule change without updating the table is FAIL. When no applicable composition exists, do not force one.
When several parallel high-risk tickets change the same batch of files, first integrate them into an integration branch; another ticket must merge the latest integration branch before its last formal review round.
For performance changes or when a speed budget is not met, provide a before/after performance profile, rerun representative timings before submitting each fix round for review; for report content and reminder wording see [Repair timing details](manual/verification-details.md).

When changing roadmaps, tickets, docs, or PR bodies, and for proposals and plan documents handed to the user for a decision, assign one seat to check opening readability, rejected only once (only the readability seat): whether the first sentence is the conclusion, whether first occurrences of codenames, abbreviations, and roles have plain-language explanations, whether AI-verification details are at the end under `## Details for AI`, and whether the same rule is stated in one place. For proposals and plan documents handed to the user for a decision, before each document first goes to the user, assign a reviewer with no project background to read only the body and list sentence by sentence what is unreadable; the writer revises accordingly and does not re-read; the supervisor's own read cannot substitute. In the first round this check blocks merging; re-review after one fix only checks the original problems. Later minor wording flaws are listed and do not block merging; factual errors still block as before.

### How the supervisor rules

The supervisor rules personally and does not blindly trust any writer or reviewer. All findings, receipts, and roundtable conclusions are evidence only. Severity, the P0–P3 comparison, known limitations, and the meaning of PASS/FAIL/BLOCK are defined uniformly in [Severity and verdicts](review-verdict.md); other files do not redefine them.
For each finding proposed as A-class, the supervisor first checks these three things before writing the ruling:

1. Whether real data and external systems can produce this input; claims that contradict actual test evidence are downgraded to known limitations.
2. Whether the old behavior being compared was itself correct; if the old behavior was wrong, fixing it is not a regression.
3. Whether the error falls on the safe side or the dangerous side, and how much code cost the fix takes.

Whether to fix and when to settle on conservative rules is judged uniformly by the four bottom lines in [Convergence rules and repair clock](#convergence-rules-and-repair-clock).
When a claim says "unreachable", try to break it using public entry points and concrete inputs. Checkers judge by the allowed set, rejecting anything outside the set; forbidden lists are only supplementary.
Findings must also be split into "introduced by this ticket" and "already present before the change". Old problems must be reproduced on the baseline and do not fail this ticket; those changing real results or touching red lines get a separate ticket, the rest go on the list. When this ticket makes an old problem reachable or worse, it counts as introduced by this ticket.
When the supervisor rules that a certain FAIL need not be fixed, write the evidence and reason into the brief's `## Approved decisions`, then have the original seat re-review to confirm. You cannot pass off a supervisor ruling as that seat's PASS; `ship` has no switch to skip a single ruling.

### How to re-review after a fix

The fix diff runs from the last reviewed commit to the new commit. First satisfy the [worktree isolation requirement](#pre-pr-review); when there is not yet a formal seat, open all seats per the risk tier using the [first formal review commands](manual/verification-details.md); you cannot `resume`. Fix rounds re-review the diff directly.
When a DeepSeek reviewer finds problems, the writer fixes first, DeepSeek re-reviews the diff and traces all callers of changed functions, until DeepSeek all PASS and then Sol final-reviews once. If Sol's final review fails, the writer fixes first, DeepSeek reviews the diff and traces callers, and Sol only rechecks the items it raised, at most once; if disagreement remains the supervisor rules to close it out. When a strong seat is non-PASS in the last two rounds, `resume` exits 2; re-review must add `--allow-strong-recheck` and write the reason in `--why` (ERROR/TIMEOUT do not count). After a fix, pin one seat (one DeepSeek reviewer) to run the whole-module test group for the changed module against the pending commit, with commands and log paths written into the brief.
When the commit ID is exactly the same and the comparison baseline is unchanged, existing DeepSeek executor-seat PASSes from before the rejection still count; if the baseline changed, they do not.

Formal-seat re-review prefers `agy-task.py resume` to continue the same seat session, without passing `--review-activity`/`--review-risk`; role and snapshot are inherited from the original `run.json`; when the re-review brief lacks "the previous round's verdict does not count", `resume` exits `2` and refuses to dispatch. The brief's `## Goal` keeps the original text without a commit ID; the latest pending commit is written on a separate line in `## Current state` as `HEAD: <sha>`, and `Baseline` is only the comparison baseline; changes and reasons go in `## Current state` and `## Why`. After pinning the commit, prepare a clean copy per [re-review commands](supervisor-style.md) and pass the original run ID and new `--cwd`; if the copy HEAD does not match, resuming exits `2`, and missing lines only warn; rules are in [Session rules](worker-sessions.md). Re-review attaches only the previous round's receipt and rule file locations; only the first round attaches the full text; diff re-review only looks at the diff and traces callers; when the whole ticket needs re-review, paste the [re-review requirement template](worker-brief-header.md); for Sol narrow recheck use the [Sol narrow-scope recheck template](worker-brief-header.md).

For run errors, target changes, and batch review see [Review commands](manual/verification-details.md). Merge findings for the same block into one ticket and write probes into acceptance; for 500 lines or more, first dispatch 1 strong seat and 2 executor seats to settle the approach.
There is also a new branch for test-only changes: test files under `test`/`tests`/`benchmarks` named like `test_*.py` (`run_full.py`, `conftest.py`, fixtures, `tools/` and other files do not count), total added and deleted lines no more than 300, comparison baseline unchanged, and every seat in the same review activity had a valid PASS on the same old commit; if additionally at least 1 DeepSeek executor seat PASSes on the new commit, then only that seat must re-review on the new commit and other seats reuse old PASSes. This branch only applies to new-format records with a review activity ID; if this session has even one seat with an old-format record without an activity ID, or mixes old and new records, do not take this new branch and handle it per the original rules. If any condition is unmet or someone rejected on the old commit, still follow the small-change reuse conditions above and the full-seat re-review.

### Convergence rules and repair clock

The four bottom lines are unified as follows:

- Whether to fix is decided by the user's real usage path.
- Do not over-defend; inputs that cannot be reached only require consistent results or controlled refusals. Keep existing checks; do not add protection layers, locks, retries, or compatibility branches for hand-crafted or corrupted inputs.
- Rare corners go on the list. When consecutive rounds leave only deliberately constructed cases, first align with the user on a stop rule.
- For the same corner, the supervisor stops on the second round, settling it into one conservative rule and stating which real uses must still be allowed; the writer runs the whole-module test group before submitting.

Each round looks at `repair_policy.mode` (how the repair policy converges) to see whether findings are shrinking, whether the root cause is stable, and whether remaining budget is enough; the ticket records one line of reason to continue.
"Shrinking" means serious problems disappear, the number of problems drops, or the impact boundary narrows. If there is no shrinking or the root cause changed, first add to the decision table, then rewrite; do not keep piling on patches.
The three triggers below handle different root causes separately; you cannot wait until the round cap is reached to execute them:

- When the same result is successively decided by two mechanisms, on the first rejection due to their composition, stop patching and hold a roundtable to settle on a single mechanism. It looks at duplicated decision sources; you cannot keep fixing because each round has a different combination.
- When derived state, meaning aggregate conclusions calculated from upstream records, is rejected for two consecutive rounds because "it missed some kind of evidence", switch to recognizing only evidence explicitly recorded upstream. You cannot keep inferring from indirect clues; give a conservative result when evidence is missing, and state the release conditions for real use.
- For other same-function or same-state judgments, on the second rejection due to state combination, stop patching and hold a roundtable to converge on a single entry point. Unlike the first two, the bottom line for rare combinations emphasizes narrowing the allowed range; duplicated mechanisms must unify the decision source, and evidence gaps must unify the evidence source.

For logic that interacts with external callbacks and has lots of state, if the first formal review rejects for missed state combinations, execute per [Long-running fixes that stall: hold a roundtable](#long-running-fixes-that-stall-hold-a-roundtable) and add a randomized checker, without patching first.
When the same class of B-class suggestion appears a second time, also stop first, hand over the root cause, full impact scope, and whether to keep the old bypass, and after review confirmation do a design-level fix in one go, rerunning probes across all normal public writing styles.
When redesign is needed, `roles.card_writer` (design card writer) splits the card and it is reviewed, then `roles.worker_hard` (hard implementation writer) lands it in one go. Fix rounds keep the same writer; when it reaches 10 rounds or more, remind the supervisor to consider rewriting the design card.
Checkers and review guard only normal writing styles and do not chase special tricks for deliberately bypassing them, such as `getattr`, `exec`, renaming, or concatenating imports.

Regular caps `hard_cap_rounds` and `hard_cap_hours` default to 8 rounds / 3 hours; if still converging they may be extended to `extended_cap_rounds` and `extended_cap_hours`, defaulting to 16 rounds / 6 hours, with the basis recorded in the plan's `Decisions` (approved decisions).
Still converging requires earlier problems to stay fixed, new findings to be only new combinations or boundaries, and the decision table to keep growing. If still converging at 16 rounds / 6 hours, the supervisor rules to continue and records it in the plan and ticket comments; the next round's fix brief requires searching mature open-source practice online first, and the receipt explains what was borrowed.
If there is no convergence at the regular cap, or an early-stop condition is hit, stop patching immediately and hold a roundtable or report. Caps and exception sources are recorded per [One-page plan](plan-format.md).

The repair clock is segmented by problem block; changing people or rewriting within the same segment does not reset it. After the first FAIL, `spawn`, `resume`, and `status` all show the clock; for timing scope, segmentation commands, and corrupted-record handling see [Repair timing details](manual/verification-details.md).
When stopping for non-convergence, if there is already authorization to push and open a PR, push the branch and use `gh pr create --draft` to open a draft PR listing unresolved findings. When the user is absent, the supervisor uses `agy-task.py notify --phone` to send a phone notification; writers do not send phone notifications, and then continue with independent tickets. Merging follows [Publishing operations](gates.md#creating-prs-merging-and-cleanup).

### Delivery gates and SHA invalidation

After checking evidence, `ship` pushes the branch and creates or updates the PR, without merging by default. The minimum check only requires at least one formal review PASS submitted; merging at any risk tier must use `--review` to list all records of this session one by one (two DeepSeek for low risk; compliant Sol included for medium/high/structural); if not merging, omit it; see [ship review requirements](manual/delivery.md).
After formal review is all PASS and before running the full suite, first use `ship --dry-run` to resolve blockers such as body text, test markers, `--spec`, and self-check credentials, then pin the commit ID and run the full suite; at this point continuing with only the full-suite credential missing still has the precheck exit `1` (#419).
When `--risk` is omitted it defaults to `high`. Medium, low, and structural must explicitly pass the corresponding tier, otherwise rejected for risk mismatch or insufficient seats; hitting high-risk paths also raises the tier, so judge the tier correctly before the session starts.
After the full suite, use `ship --dry-run` to confirm exit code `0` with no blockers, then remove it to create or update the PR; commands are in [Formal review commands](manual/verification-details.md) and [Delivery operations](manual/delivery.md#ship-usage).

Stop before publishing if pre-release full-suite, self-check, or review evidence is missing or failed. Each seat's eligibility is recognized by the activity snapshot; one session cannot count as two seats; when a run is incomplete, the latest round lacks a result, or it reports ERROR, you cannot pass off the previous round's PASS.
When the release SHA changes, old full-suite and self-check credentials are invalid; old reviews may only be retained per the [small-change reuse conditions](#how-to-re-review-after-a-fix). Fixes first rerun affected checks; after the commit is pinned the supervisor fills in full-suite credentials; you cannot hand-write old records to fake it.
For detailed mechanical verification see [Delivery checks](manual/testing-planning.md#ship-checks).

### Architecture and size gatekeeping

The architecture reviewer judges whether module division and code size are reasonable. Numbers only warn; you cannot fail simply because a file is short, has many lines, or has "only one implementation"; the project root `AGENTS.md` must state the check command; otherwise write it into `README.md`.
The following five items block merging:

1. Single-file line counts are calculated after processing by the automatic formatter and must not exceed the cap.
2. New line-packing and "disable checks" exemptions must be 0. Line-packing means cramming multiple lines into one hard line to dodge the cap; exemptions mean turning off style or type checks with `noqa`, `type: ignore`, and similar. For moving code that carries old exemptions, old file baselines, and slimming exceptions see [Size decision details](manual/verification-details.md).
3. Architecture review PASS, with reviewers arranged as below; the session that wrote the design card cannot self-review.
4. Stateful logic comes with a [randomized checker](#randomized-invariant-checker).
5. All tests green.

Before starting work, hand the [architecture card](plan-format.md) to a separate session `roles.architecture_reviewer` for review; do not start work until it passes. For manual review dispatch, low-risk architecture checks in the first round and the final pre-merge round are done alongside the four-line check by two DeepSeek formal seats; medium, high, and structural are done alongside by the Sol final-review seat; the supervisor verifies run IDs, pending HEAD, and PASS; intermediate fixes re-review architecture only when module structure changes. For batch dispatch see the [batch manual](manual/testing-planning.md).
Review module dependencies, duplicated code and tests, empty forwarding layers, over-budget files, line-packing exemptions, and deletable code; deletion/change suggestions name the location, give a smaller approach, and state who takes over the original protection.
Only three classes of architecture problems are A-class: boundary or dependency errors that block subsequent development, such as a lower layer depending on an upper layer or circular imports causing startup failure; violating hard thresholds for formatting, line-packing, or new exemptions; duplicated implementations with inconsistent definitions that may miscalculate results.
Other duplicated code, empty forwarding, and deletable code are B/C and go on the list or into slimming tickets, not blocking merging.
A test-to-production-code line ratio over the line only reminds the architecture seat to investigate duplication; you cannot delete tests protecting independent risks or pack lines to pad numbers. A ticket's net-add budget is only an estimate; over 1.5 times is checked against the architecture card.
Every reviewer receipt must report four items: net added production code lines vs budget, new exemption count, new functions with no production caller, and deletable or duplicated code. Writers also self-report new exemption counts.

### Long-running fixes that stall: hold a roundtable

A roundtable is a two-round read-only discussion where multiple independent sessions first analyze separately and then review each other's proposals, without changing code throughout. The trigger only looks at [Convergence rules](#convergence-rules-and-repair-clock); decision-making online discussions and tricky troubleshooting also go through these two rounds.
Stop repeating a call after the same call fails twice.
Participant config uses `roles.roundtable` (default all DeepSeek, no longer requiring a strong model), `agy-task.py roundtable` defaults to two rounds; for seats and failure handling see [Roundtable seat details](manual/verification-details.md). Each seat first searches mature open-source project practice online and runs probes when feasible.
Round 1 independently delivers all five: a vulnerability list with location, reproduction, and tier; root-cause judgment; verifiable open-source references and reasons for differences; a rework proposal including effort and deletable code; and acceptance criteria for passing in one review. Net added lines are only an estimate.
Round 2 first verifies others' citations online, then deduplicates vulnerabilities, reproduces the most suspicious items, and forms a joint proposal and mechanically checkable acceptance list.
The supervisor reads round 2 and rules personally, writes the ruling into `<ticket-number>-rulings.md` under the plan directory `~/.agent-runs/_plans/<session>/` (cleanup does not delete it), and posts it back to the ticket. Focus on key results of real paths, core state, and safety protection; corners go to known limitations; then dispatch fixes.

### Composition with adjacent rules / calculation steps

For the repair clock's composition inputs, expectations, and test names see [Repair timing details](manual/verification-details.md).

## Progressive scaling

A real-data long run means a run estimated to exceed 30 minutes or with multiple dimensions and full time spans over all data. It must scale up in three levels: small, medium, full; only advance to the next level after the previous one meets the target.
Small sample S uses a single dimension, short time, and small batch of objects, kept within a few tens of seconds; medium sample M uses a single dimension over the full time span, or all objects over a short time; only full L runs the entire config.
For each level record elapsed time and the multiplier vs the old implementation under the same conditions; for the first version's timing see the integration checklist. Measure at three points along the time span and object scale to see how elapsed time grows.
The new implementation may be at most 1x slower than the old one, meaning elapsed time at most 2x the old. L extrapolated from S and M must be within 60 minutes; if any level misses the target, stop and find the bottleneck.
For every run estimated to exceed 5 minutes, first write down what will run, how long, and which small sample it is based on. Samples must cover configs with large differences in elapsed time; you cannot only measure the cheapest config.
You must set a hard timeout of 2x the estimate; if actual exceeds 2x the estimate, stop and report. For Linux long-run background, logging, and exit code examples see [Long-run commands](manual/verification-details.md).
Long runs still choose timing per test design and record the commit ID at launch; if the code under test changes, old results are void.

## Real-entry rehearsal

When launching, deploying, or changing paths that affect critical external results, core persistent state, external sending, and similar, you must rehearse before delivery, meaning walking the production flow to the final artifact in an isolated environment.
Use a read-only copy of real data, the same config, and the complete production calculation chain; wire external writes to isolated accounts, sandboxes, or artifact capture endpoints; for the first version see the integration checklist. Verify magnitude, units, and key values with human eyes; read-only data or warm-up does not count as complete.
Real external operations still follow [publishing authorization](gates.md). For provenance and evidence requirements see [Sources](sources.md).
Test fixtures are data and dependencies used for testing. Auxiliary data must preserve the real contract, covering only boundaries actually hit this time; cross-boundary identifiers, table structures, and real conversions that change units or scales each need at least one real-shape verification.
You cannot use simplified fake identifiers, or the same wrong construction on both ends to produce symmetric data, to pass off as real verification.

## Branch evidence

For actual test evidence and receipt requirements for each kind of change see [Branch evidence details](manual/verification-details.md).

## Verification tools directory

Projects declare the verification tools directory and governance check command in `AGENTS.md`, otherwise in `README.md`. `verify_dir` is the config key for that directory and must match the declaration.
Under the directory root put only `README.md`, `manifest.toml` registering each entry, and seven kinds of folders: `_harness/` shared skeleton, `checkers/<name>/` long-term correctness tools, `rehearsal/` full-flow rehearsal, `realdata/` read-only real-data verification, `perf/` speed and memory benchmarks, `fixtures/` pure data, `expiring/<ticket-number>-<short-name>/` transitional tools with an expiry condition. Do not create kinds you do not use.
One-off investigation scripts and outputs go only in the assigned temp directory for this run or in Git-ignored `.scratch/`, not into the repository; when the `pi` backend has no temp directory, use `.scratch/`. Only checks that should hold long-term enter the corresponding category in the same PR.
Permanent conclusions are written into the project evidence document with the commit ID and reproduction commands; for how to write them see [Project knowledge](knowledge.md). Transitional tools reused across tickets go into `expiring/` and are deleted in the ticket that removes the old implementation; `ship` checks when closing a ticket.
Each runnable entry is registered one by one in `manifest.toml`, without wildcards. For the six required fields and config see [Self-checks and long-term tools](manual/verification-details.md); write measured overhead into the receipt or evidence document.

The governance check must prove it blocks six things using deliberately broken inputs:

1. Uncategorized files or folders scattered in the root.
2. A runnable entry not registered, or a manifest path that does not exist.
3. An `expiring/` folder without a ticket number, or `retire_when` not `issue:#N`; other long-term entries write `permanent`.
4. New file names with round numbers, such as `_round2`, `_v3`; old files go on a shrink-only cleanup list to avoid piling up scripts split by round.
5. Production code referencing the verification directory. Normal tests also do not borrow code from the verification directory; only the exception of a regular test wrapping a small-tier check run.
6. A tool that must be kept fails code style (lint) and type checks.

Each project implements its own governance check and declares it as `self_checks` for `ship` to verify. Each long-term checker keeps a small tier that finishes within 60 seconds and hooks into the slower category of regular tests so breakage is not left unnoticed.
Once the directory is settled, record the measured total code volume as a warning line; afterwards it only goes down, not up. Crossing the line warns without directly blocking merging; for the milestone review see [Stock take](slimming.md).
