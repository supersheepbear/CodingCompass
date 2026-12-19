# Where project knowledge goes

Every worker starts with no memory, and the repository is its only memory. This page sets out where knowledge goes, how to change it, and how to check whether it is useful. It only governs future tasks and does not go back to change existing project documents.

## Two kinds of documents

- **Living documents**: architecture, rule tables, contracts, glossary, `AGENTS.md`, and explanatory comments at the start of modules (docstring). Edit them in place and mark each section's state: `current`, `approved pending implementation`, `proposal`. Architecture docs keep an "approved vs implemented" table so you can see at a glance what is only approved but not done. Do not create `-v2`, `-v3` copies.
- **Record documents**: ADRs (why one decision was made this way), evidence (scores, golden answers, data builds, cross-engine calibration under `docs/evidence/`). Once written they are not changed; when the conclusion changes write a new one, and add a line at the top of the old one saying "superseded by <link>".

When documents disagree, trust in this order: code and tests > rule tables > contracts > architecture > notes in issues. When you find a disagreement, fix the one later in the order while you are there.

Each PR body writes one line `Docs: changed <which one>`, or `Docs: no change because <reason>`.

## Document lifecycle

Each document lives in only one place, and has birth, state changes, and an end. At the end there are only three destinations: merge into a living doc, freeze as a record, or delete. It must not stop halfway; a half-finished doc is worse than none, because later people cannot tell which one counts.

| Document | When created | State | How to change | When it ends, where it goes |
|---|---|---|---|---|
| `plan.md` (supervisor run record) | When a medium or large task starts | draft → executing → done | Edit in place, write one line of reason | Stays in the run directory at task end, never enters project knowledge |
| Roadmap (one per project: path set by project config `roadmap_path`, default `docs/roadmap.md`, see [Project config](project-config.md)) | When the project starts | One stage per line: pending spec → has spec (link requirement issue, and hang it as its sub-issue) → done (checked off) | Before the final full suite update this step's known state cell and ticket number; fill in the PR number after opening the PR (may open a separate doc PR; if added to the same PR re-verify per the new SHA, see [Retrospective at wrap-up](gates.md#retrospective-at-wrap-up)); change state only, not order; multiple sessions each change their own lines and open their own small PRs, agree on the split at the first check and write it into `plan.md` | Adding, deleting, or reordering first needs user approval, then change the body and post one change comment | Never closed; `AGENTS.md`'s "if you don't know what to do first" points to it |
| Requirement issue (spec) | When a requirement is confirmed | Open → split → closed; when a stage is too large you can split sub-requirements (such as #89 under #85) | Change the body, post one change comment | After closing, check off the corresponding stage on the roadmap; before closing, fold the target design (see [Retrospective at wrap-up](gates.md#retrospective-at-wrap-up)) |
| Ticket sub-issue | When the plan is split into slices | To do → claimed → closed by PR | Superseded tickets are closed directly, writing "superseded, not done" and linking the new ticket | At close move its `planned tests` into `existing tests` |
| Prototype issue | When an experiment is needed first to answer a question | Question (state the question and stop condition) → experiment → conclusion | Write the conclusion back into the issue | Conclusion goes into `docs/evidence/` (if hard to revert write an ADR as well), via a doc PR; code stays on the branch and never merges; tag the branch with a prototype label and push; to reuse later, reimplement per a ticket |
| Target design doc | When design is approved and ready to implement | Proposal → approved pending implementation → partially current → current | Change the body, write the corresponding requirement issue at the top | After everything is implemented merge into the architecture doc and delete this file; why it was done this way stays in an ADR |
| Living docs (architecture, rule tables, contracts, glossary) | Before or alongside the feature | Mark each section `current` / `approved pending implementation` / `proposal` | Edit in place in each PR | Delete the corresponding section when the feature is removed |
| ADR, evidence | An irreversible decision, or numbers to keep long term | Frozen once written | Do not change; when the conclusion changes write a new one | The old one is superseded by the new one, and the old doc is marked at the top "superseded by <link>" |
| PR body | Drafted before opening the PR | Draft → frozen at merge | Not changed after merge | Post one comment with the key points to the requirement issue |
| Retrospective comment | Single-PR wrap-up retrospective see [Retrospective at wrap-up](gates.md#retrospective-at-wrap-up); periodic retrospective see [Periodic retrospective](manual/process-qe.md) | One-off | Do not change | Long-term lessons are written into their single source: Compass, `block-contract.md`, or the pitfalls doc |
| brief, receipt, roundtable output | Each dispatch or discussion | One-off | Do not change | Conclusions must land on main: ADR, evidence, or issue comment |
| Claude memory | User preferences and pointers | Long term | Change when preference changes | Delete when written wrong |

## Test references

When a document mentions tests, split into two columns (or two labels): `existing tests` and `planned tests`. Anything written under `existing tests` must actually exist: the file exists, and if a function name is written that function exists too. Tests not yet written may only go under `planned tests`.

## Entry point: AGENTS.md

At the top of the project's `AGENTS.md` put a "red lines" list: rules where touching them causes trouble, such as not peeking at future data (look-ahead), holdout dates, frozen data directories, each with a link. Below it put a 5–8 line "route by task" table:

| Task type | Rule table to read first | Module | Tests |
|---|---|---|---|
| Example: change export format | `docs/rules/export.md` | `src/x/export.py` | `tests/test_export.py` |

Do not build a separate `docs/README` as an index page; the entry point is only `AGENTS.md`.

## Knowledge not on main must land on main

Roundtable discussion conclusions, prototypes, findings in still-open PRs, and user approvals (date, scope, the user's exact words) must all leave a trace on main: write an ADR, an evidence entry, or an issue comment stating the corresponding branch or PR and its current state. Evidence cannot live only in `%TEMP%` or unmerged branches.

Claude memory (memory) only holds user preferences and pointers; workers like codex and agy cannot see it, so put project facts in the repository.
When writing a brief, if you have to explain the project background all over again, it means one document is missing: add the background to the repository and keep only links in the brief.

## Cold-start spot check

After a big documentation cleanup, or after entry points or module boundaries change, do a spot check. It is not a gate and does not need to be done for every task.

1. Find a model that has not written these docs, and give it only `AGENTS.md`.
2. Invent about 5 questions for this project, one of which has a false premise (for example asking where a nonexistent rule is), and see whether it points out the false premise.
3. Record which files it opened and where it got stuck.
4. Fix the entry point and existing docs so the next run takes fewer detours; do not solve it by adding new docs.

## Automated checks

`scripts/doc_check.py` only looks at Markdown docs changed relative to the baseline: whether referenced repository paths exist, and whether files and functions written under `existing tests` exist. Function-name verification only recognizes Python `def`/`class` syntax; for other languages write only file paths without function names. The project decides whether to integrate it; by default it only warns, and reports errors only with `--strict`.

```text
python <compass>/scripts/doc_check.py --repo <project root> --base origin/main
```
