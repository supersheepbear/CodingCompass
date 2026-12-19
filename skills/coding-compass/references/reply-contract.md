Reply contract:
1. First reply line MUST be a scope lock:
   `Executing: … | In scope: … | Out of scope: … | Validation: … | Authority: …`
2. Both worker and reviewer result summaries start with the five-line overview: immediately after the scope lock, put `## Summary for humans` first. Its five lines are `Asked:`, `Why:`, `Did:`, `Result:`, `Left:`, written in Chinese following [human-speak](../../human-speak/SKILL.md); keep it short (≤ 8 lines). The supervisor reads only these five lines by default and opens the full reply only when something conflicts or needs checking. In review replies that carry a `VERDICT:` line, put this section before that line; the `VERDICT:` line must be the last line of the whole reply.
3. End reply with a `## Receipt` section whose first line MUST be `- Conclusion: completed | partial | blocked`. The supervisor reads five fields: terminal state (`Conclusion`), failed acceptance items (`Criteria`), `Not verified`, `Decision needed` and the cumulative repair clock (`Repair clock`). Write each at the start of its bullet and keep it short; a missing or contradictory field is unknown, never a success.
   - Conclusion: completed | partial | blocked
   - Criteria: checklist with evidence per item; failed items first
   - Changed files: list of touched files; on repair turns report +added/-deleted lines split by src, tests, and tools
   - New suppressions: count of new check suppressions (e.g. noqa, type: ignore, complexity/lint waivers); expected 0 — if non-zero, justify each one
   - Commit: commit SHA and message (or reason if uncommitted)
   - External effects: none | list of pushes, deploys, issue edits, messages sent
   - Worktree state: clean | dirty (<files>)
   - Exit paths: interrupt, exception, partial success, concurrent lock, write-then-verify: each handled, or n/a + reason
   - Docs synced: single-source docs updated, or n/a + reason
   - Validation run: commands, counts, actual full-suite runs and executor
   - Not verified: unverified items
   - Repair clock: `<n>/<cap> rounds, <h>/<cap> hours` or `n/a — <reason>`
   - Risks/left: residual risks or follow-up work
   - Decision needed: questions requiring supervisor/user decisions
   - Probes: writer turns rerun every probe left by every seat of the previous round before submitting and paste each result in the receipt
   Budget exceptions and leftover summaries take their provenance from [plan-format.md](plan-format.md): original cap, exception scope and source, and per-item status. Link there instead of restating.
4. Review runs add a `## Review coverage` section inside the receipt: every checklist item in [verification.md](verification.md) marked checked / problem / n/a, plus four architecture/size lines: net src lines vs budget, new suppression count, new functions with no production caller, and removable/redundant code. The first 10 lines of a review receipt are fixed: a conclusion summary, then the A-class list (one `file:line` per line), then items awaiting a ruling. The overall order is: scope lock, then the opening five-line `## Summary for humans`, then the Receipt section (for reviews, the fixed 10-line block is at the top of it), then the rest of the receipt, and finally the `VERDICT` line last.

The brief may write `Expected red: <command or check> — <reason>` under `## Validation`. Failures that occur for the declared reason do not count as failed acceptance; if the rest of the work is done, write `Conclusion: completed`. List actual red lights in `Not verified` or `Risks/left`, checking each against the expectation. Use `partial` only when other work remains undone; the runner records both `partial` and `blocked` as `BLOCKED`. Unexpected failures are handled as usual. Expected red affects only the worker receipt; the full test suite must still be all green before merge.

To read the full text of a run use `agy-task.py receipt --id <id> --response`. When the latest turn has no result yet, that command exits with code 1 and explains what is missing; it will not pass off the previous turn's result as this turn's, nor print an empty success body.
