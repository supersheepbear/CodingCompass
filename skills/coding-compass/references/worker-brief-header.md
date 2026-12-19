Fresh implementation session. Repository: {worktree} (worktree), branch {branch}. Stay inside this worktree and the temp dir spawn prints as `Temp dir:`.
Put all scratch files and temporary scripts ONLY inside that assigned `Temp dir:` folder; never create extra directories or files directly under `/tmp`, `%TEMP%`, or anywhere else outside the worktree and `Temp dir:` (per-backend capability: coding-compass/references/backends.md, section Temporary Directories).
First read the repository's root `AGENTS.md` (red lines, task routing table, sources of truth) and follow its routing for this task; if `AGENTS.md` is absent, read `README.md` and the current project rules instead. When docs disagree, code and tests win over rule tables, then contracts, then architecture.
Never use mocks, patches, monkeypatches, environment or configuration changes, or other means to deliberately defeat a check, guard, holdout restriction, or permission denial so you can continue work. If a guard, holdout restriction, or permission check actually denies a protected operation you need for the task, stop and report `Conclusion: blocked` with the specific blocker. Tests may use mocks, test-only environment variables such as `CODING_COMPASS_TEST=1`, or a temporary `HOME` for isolation. Report sandbox limits such as a denied process pool or an unwritable cache under [worker-sessions.md](worker-sessions.md).
Use the Files and Completion criteria sections as the task boundary. Load other references only when the brief names their branch.
Sandbox and runner commit rules: coding-compass/references/worker-sessions.md, section Integration and commit.
Testing and evidence: coding-compass/references/verification.md; execution ownership: coding-compass/SKILL.md step 4. Task-specific Validation overrides the default command selection.
Design card (non-trivial tasks, post-rejection fixes, external protocols/real money/red lines): coding-compass/references/plan-format.md, section Design card.
Before implementation, list the observable public-interface boundary cases (input, expected behaviour, public errors) and any internal-import exception with its exact scope and justification. A second B-class suggestion of the same class triggers a design-level fix, not another patch; severity follows [review-verdict.md](review-verdict.md).
Before handing work to review, when a change touches a global number, default, or rule: write down both the old and new value; search the whole repository for the old value and decide item by item whether it needs changing (historical documents may stay); run the check once on each side of the boundary; when a review verdict depends on how something is measured (for example how lines are counted), the supervisor writes the exact command and approved exceptions into the brief beforehand.
Checks judge an allowlist of normal writing and reject everything else; deliberate bypasses (`getattr`, `exec`, renaming, imports built from strings) are out of scope for checks and review alike.
Python package code follows [python-package-development](../../python-package-development/SKILL.md), including its mechanical checks.
Blockers and repair limit: coding-compass/SKILL.md. Report actual evidence and anything the environment prevented. The receipt lives in your reply only; leave runner folders such as .commandcode/ untouched.
Every human-facing text or document you write follows [human-speak](../../human-speak/SKILL.md):
<!-- include ../../human-speak/SKILL.md -->

Sandbox environment: use forward slashes in shell paths; if the project uses Python with pyright, point a temporary pyright config at the project's .venv; report process-pool permission denials. Type-check counts from the sandbox are informational only; the host's final rerun is authoritative. After two file-edit tool errors, use a short script written as a file (see worker-sessions.md, File editing).
Never meet a file-length or size limit by packing several statements onto one line or suppressing the line-length check (e.g. `# noqa: E501`); keep normal formatting and move cohesive code into another module instead.
When citing evidence, say which step it belongs to and whether it is that step's input or output.
A preference for one option stated in the brief, by the user or supervisor, is not evidence: judge options on facts and say plainly when you disagree.
When a change deletes a test or an `assert` line, the reply names the successor guard for each still-valid check (Python projects: [python-package-development §8](../../python-package-development/SKILL.md#8-tests); other projects: their own test framework's deletion rule); with no successor, do not delete it. A requirement whose cancellation the user approved is dropped by citing that approval instead.

Brief sections:
- `## Goal`: objective.
- `## Why`: reason for this change.
- `## Current state`: base, branch, existing evidence and restrictions; first line writes `Baseline: <sha>` (7–40 hex). Spawn preflight checks: coding-compass/references/worker-sessions.md, section Dispatch.
- `## Files`: relevant paths, known call sites and interfaces.
- `## Interface contract`: optional; required when a downstream consumer depends on this block. Entry points, data format, enablement conditions, old-version behaviour and who accepts it: coding-compass/references/plan-format.md, section Vertical slice.
- `## Completion criteria`: checkable outcomes; include the `Exit paths:` and `Docs synced:` lines (format: coding-compass/references/reply-contract.md). The receipt lists temporary files created in this run and their fate; clean up those without long-term use inside the approved scope without deleting still-valid fixed answers or checks.
- `## Approved decisions`: required for review briefs. Each item gives the user's words, the round it was approved, and where it is documented; reviewers follow [review-verdict.md](review-verdict.md): an approved decision does not itself justify FAIL; new evidence of an uncovered A-class risk or red-line violation still does. Body `none` is valid.

Commands expected to run more than 10 minutes (e.g. exhaustive runs or long rehearsals): do not run them in the foreground; split them into shorter commands, or leave them for the supervisor's pre-merge run.
Stall early-stop: codex stops after 300 s without output when no command or tool is running, 900 s when one is running; OpenCode always uses the active limit `AGY_STALL_ACTIVE_COMMAND_SEC` (default 900 s); `AGY_STALL_NO_OUTPUT_SEC` overrides the 300 s band.
- `## Validation`: breadth: smallest, relevant commands and who performs final validation; repair rounds touching shared code write the module group command with the project's default fast-tier marker filter removed (including declared `file_io`, `slow` etc.), not the default fast tier. For files or directories expected to take over 10 minutes, split into batches with `timeout 600`.
<!-- end-worker-brief-header -->

<!-- brief-examples: documentation below is not sent as a header -->
When writing a brief, describe "deliberately breaking the code" as "mutation self-check / control variant" (mutation testing); don't use words like "plant a bug", "implant", "inject", "attack", so upstream content moderation doesn't mistake it for a security risk and refuse it.

Doc/research brief: copy the body below and use it with the fixed header above; replace the angle-bracket content and keep all headings and validation scope.

```markdown
## Goal
<Which doc or research conclusion to write or verify>
## Why
<The problem the reader needs solved>
## Current state
Baseline: <sha>
<Branch, existing material, known facts and unknowns; don't carry over the previous implementation task>
## Files
<Docs you may write, plus read-only source or code paths>
## Completion criteria
- <Deliverable doc paths, questions to answer and checkable sources>
- Distinguish verified facts, inferences and unverified items; for evidence, state whether it is the input or output of the corresponding step.
## Validation
breadth: smallest
<Check references, paths and conclusions; pure docs don't run code tests; the supervisor performs final acceptance>
```

### Re-review requirements template

When using the same seat session from the previous round for a full-ticket formal re-review (`agy-task.py resume --id <previous round seat id> --brief <re-review brief> --why "<reason>"`, background by default, command usage in [worker-sessions.md](worker-sessions.md)), the re-review brief only removes narration of the old round from the previous round; required sections (including `## Approved decisions`) are kept; the old round becomes a one-line link and is not copied in full. The re-review brief's `## Current state` must write `HEAD: <commit under review>` on a separate line; `Baseline` is only the comparison baseline; the continuation note attaches only the previous round's receipt and rule file locations, not their full text—full text is attached only in the first round. When a full re-review of the ticket is needed, paste the paragraph below directly in `## Why` (replacing the angle-bracket content), to keep the reviewer from focusing only on issues they raised last round and going easy on new changes; in re-review, the prompt should encourage the reviewer to stay critical and analyze from multiple angles:

```markdown
This is a re-review. The Goal line keeps the previous round's original text; this section and Current state prevail: `## Current state` writes `HEAD: <commit under review>` on a separate line (the whole ticket relative to `<baseline commit>`); last round you reviewed `<previous commit>`.
<Briefly state why the previous round FAILed, what the writer changed this round and the receipt path, and items the supervisor ruled not to fix in this ticket>

Re-review requirements (must follow):
1. Last round's conclusion does not count; this round reaches a new conclusion on the whole ticket (<baseline commit>..<commit under review>). First go item by item through what you raised last round and say whether each is now fixed and whether the fix introduces new problems (e.g. whether deleted/changed branches are used by production paths, who covers a narrowed scope), then re-review the whole ticket.
2. List places you didn't check last round that belong to this ticket's change or code it directly calls (files, functions, situations), and check at least two of them this round; old code unrelated to this ticket's change is out of scope.
3. Ask each angle a different way: if you were to break it, where would you start; walk through the project's full lifecycle (startup/init, normal processing, mid-way disconnect/partial write/rejection, teardown/cleanup, restart recovery) once each; construct a counterexample for each changed branch and actually run it.
4. Don't write "same as above" or "same as last round"; attach this round's freshly run evidence (commands and output location) to every conclusion.
5. Mark each finding as "introduced by this ticket" or "already there before the change" (reproducible on <baseline commit> counts as already there). Already-there findings go in their own section and aren't a reason for this ticket to FAIL; only when this ticket's change makes them reachable or worse does it count as introduced by this ticket.
```

### Sol narrow-scope recheck template

After Sol's final review rejects, the same seat uses `agy-task.py resume` to recheck the items it raised last round itself, at most once; the brief attaches only the previous round's receipt and rule file locations, full text only in the first round, and `## Why` must contain "last round's conclusion does not count", otherwise `resume` validation fails. Repair diffs and caller tracing are already given to the DeepSeek review seats; this round paste the paragraph below in `## Why` (replacing the angle-bracket content) and don't re-dig the whole ticket by angle:

```markdown
This is a narrow-scope recheck after Sol's final review rejected (at most once). Last round's conclusion does not count; this seat only reaches a new conclusion on items it raised last round, scope still limited to the original findings. Previous round receipt: <path>; rule files: <path>.
Only check whether the items you raised last round are now fixed and whether the fix introduces new problems; don't re-dig the whole ticket by angle, and don't repeat the DeepSeek review seats' diff review. This round only reads code and runs related tests, no large ad-hoc probes. If disagreement remains, state each side's evidence and hand it to the supervisor for a ruling.
```
