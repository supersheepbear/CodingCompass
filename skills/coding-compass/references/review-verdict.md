# Review standards and verdict format

This document sets out how reviewers investigate, grade, rule, and format their verdicts; when `--group review` dispatches a review, the full text is attached at the end of the brief, and reviewers grade each item by actual testing, the supervisor double-checks, and this works together with [pre-PR review rules](verification.md) and [ship gates](gates.md).

[Adversarial regression review (nitpicking re-check): hard requirement for review seats] Start from the assumption that this code change "definitely has a defect hidden in it" and investigate accordingly. A coding AI running the tests green on its own does not prove there is no problem; report only problems that real use would hit, and do not invent rare combinations nobody can reach.

1. **Set the standard first**: Read the ticket rulings, project rules, and operations manual, and write down "what must be blocked, what must be allowed, and which step counts as success"; judge right and wrong by the rules, use the old version only to compare changes, and when rules conflict, list their sources and hand them to the supervisor for a ruling.
2. **Find where to dig**: Enter from real entry points (callers, external callbacks, manual commands), and focus on changes to allow/deny conditions, changes to the read-write order of two-step operations, and the same rule being read separately in several places; trace all the way through pre-checks, external requests, callbacks, persistence, and recovery, verifying when state is updated and whether context IDs / correlation batches reach the decision point.
3. **Compare the old version before the change against the new version after the change by actually running both**: Use the command below to create a read-only copy of the pre-change code in the assigned temporary directory (`Temp dir`), run the same operation completely on both the new version under review and the old baseline until it produces real external results, writes key business data/state, or the service starts and allows traffic, and paste the actual results side by side; if a first version has no old entry point, state that in the receipt and test only the new version. Also review the affected old code, e.g. whether old-field checks still hold after a data format upgrade:
   ```bash
   git worktree add --detach <temp dir> <baseline commit>
   ```
   - When state-check conditions changed: first complete one normal business flow, then construct the two states "condition holds" and "condition does not hold" separately and do the same thing, comparing how both sides behave.
   - When block or allow conditions changed: on both sides of the allow/deny boundary, test one case each of "just barely should be allowed" and "just barely should be blocked" right next to the boundary.
   - For features that write data in multiple steps (such as failure recovery, switching storage backends, cleanup and shutdown): in the write gap at each step that changes the restart outcome, deliberately interrupt the program and check the behavior on restart or early forced shutdown.
   - When the old version is also wrong: check whether the new version widened the trigger range or the loss; a widening counts as introduced by this ticket.
4. **Check rule by rule**: Compare ticket/brief rules against actual test results item by item (rule says X, test observes Y, consistent/inconsistent); any inconsistency counts as a finding.
5. **Go through the last step**: Follow the manual or command all the way to the service actually starting, the external request being sent, and the check/persistence completing; stopping halfway does not count as passing.
6. **Try to refute yourself**: For each "no problem" conclusion, change one prerequisite state or hook up the next step and verify that it still holds.
7. **Severity grading and closing items the supervisor rules will not be fixed**:
   - Grade each finding according to [Severity and verdict](#severity-and-verdict) below; do not judge FAIL merely because it is labeled P2 or described as a "known limitation".
   - Each finding must state the real call chain, shortest reproduction steps, rule source, old and new results, and business consequence; for the same corner issue, by the second round the supervisor calls a halt, condenses it into one conservative rule, and spells out which normal usages must still be allowed. After a Sol final review sends work back, DeepSeek reviewers examine only the fix diff and trace callers, while Sol re-checks only the items Sol raised, at most once; disagreements are settled by the supervisor with a final ruling.
   - **Items the supervisor has ruled will not be fixed**: when the supervisor has verified and written a ruling that an old finding will not be changed in this ticket (putting the reason and the archive source `<ticket-number>-rulings.md` under `~/.agent-runs/_plans/<session>/` into the re-review brief's `## Approved decisions`), the reviewer no longer judges `FAIL` on that item; only a new real-path risk not covered by the ruling or a red-line issue still gets `FAIL`, otherwise after checking that the rest is fine give `VERDICT: PASS`.
8. **State old-behavior changes at the end**: In a separate closing section, list "which previously correct behaviors this change altered" (if none changed, state what you checked); when a high-risk path lacks key evidence, state what is missing and hand it to the supervisor for a ruling.
9. **Four mandatory questions**: List them separately in the receipt, giving the investigation method and conclusion for each; if not applicable, write "not applicable" with a reason. The four questions are not about heaping up combined test cases; a randomized checker only adds event types, and a real-path bug only adds one regression test that enters through a public entry point and asserts the final state:
   - State combinations: day rollover, restart, reconnect, duplicate, late, out-of-order failures.
   - The same thing is also being computed somewhere else: find the other place and compare the two definitions (most important).
   - What happens when an external system or test double misbehaves realistically (rejects, misses fields, arrives late).
   - Whether state recovers correctly after a crash and restart.

## Severity and verdict

Review findings uniformly use grades A/B/C, compatible with P0–P3 labels, with the only mapping as follows:

- Grade A corresponds to P0/P1 and must be fixed before passing. P0 is a severe failure requiring immediate handling; P1 is any other must-fix problem: in real use it changes a key result, core data, or state, disables a safety protection, or violates a mechanical hard gate. Documentation factual errors that would cause readers to run the wrong command or omit a required condition also fall in this grade.
- Grade B corresponds to P2 and is a medium suggestion; grade C corresponds to P3 and is a minor suggestion. Both are recorded in the list and do not block merging on their own; items the ticket explicitly requires fixing must still be completed, and acceptance criteria may not be dropped on one's own.
- "Known limitation" is a record status, not a fourth severity. An item triggered only by hand-crafted low-level inputs or rare combinations unreachable in real projects gets grade B/C and the note "known limitation"; a real-path grade A issue cannot be waved through by relabeling it.

`FAIL` means an A-grade problem introduced by this ticket, unfixed and without a written ruling not to fix, still exists, or this ticket's explicit acceptance criteria are not yet complete. Give `PASS` when only B/C suggestions or known limitations remain, while listing the items. When key evidence is missing and judgment is impossible, give `BLOCK` and state what is missing; unverified cannot be treated as PASS. Old issues and supervisor rulings not to fix follow items 3 and 7.

Verification tools (differential comparison, checkers) only block three things: normal paths agree, planted errors are caught, and empty or missing inputs are rejected in a controlled way; everything else is grade C.

## What each seat focuses on

- **Sol final review seat (`review_class=strong`)**: handles only final gating and narrow-scope re-checks; reads the full code and runs relevant tests, does not do facet-by-facet deep dives or large-scale probes (leave those to DeepSeek); when also serving as architecture seat, additionally checks module boundaries, dependency direction, duplicated implementations, and deletable code.
- **DeepSeek review seat (`review_class=executor`)**: dives deep by angle according to items 1–9 (including "should block / should allow" boundaries, recovery/restart, old-behavior changes, simplicity and deletable code), with at least 3 counterexample probes per seat, turning conventions into repeatable small checks and trying to refute themselves.

On its own separate line at the end of the reply, copy exactly one verdict; a verdict written in the middle of the body does not count:

End every review reply with exactly one final line: VERDICT: PASS, VERDICT: FAIL, or VERDICT: BLOCK. Ship reads this line; a verdict word elsewhere in the reply does not count.
