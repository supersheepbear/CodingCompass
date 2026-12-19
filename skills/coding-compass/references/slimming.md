# Auditing and Slimming Existing Code

Gate existing code quality by the per-file line limit after formatting and the zero-new-exemption rule; totals and ratios only warn.

## Milestone closing audit

Run a full-repository audit at the close of each milestone, record the first five code metrics and compare with the last result, and also review item 6, the verification tool directory (each project implements its own statistics script and writes the command in its root `AGENTS.md`):

1. **Size**: line counts per file after automatic formatting and the number of over-limit files (hard limit); total business code and the tests/production code ratio are reminders only, used with item 5 to find duplicate tests; do not delete tests guarding independent risks or squeeze lines to pad numbers.
2. **Exemption count**: total and per-file counts of "check-disabling" markers such as line length, type, and complexity.
3. **Complexity**: number of functions and files exceeding branch count, parameter count, or statement count limits.
4. **Dead code**: modules, classes, and functions with no production caller.
5. **Duplicate code**: repeated logic or parallel implementations with overlapping functionality.
6. **Verification tool directory**: check three things against the [verification tool directory](verification.md): whether `expiring/` contains tools whose corresponding ticket is closed but that have not been deleted, whether total code volume exceeds the warning line, and whether `manifest.toml` contains entries not run for half a year.

If any item is worse than last time or stale residue appears, you must state the reason and clearly decide whether to immediately start a cleanup or slimming batch or register it as known debt with a cleanup point.

## Five-step slimming order

Build the safety net before cutting at every step; never skip the previous step and make big changes directly:

1. **Inventory**: based on the audit report, list items to delete, merge, un-squeeze, and split, divided by module into small independently shippable batches.
2. **Build the safety net**: first add real-path tests for the changed area; for modules needing a rewrite or major structural change, first build an old/new differential comparison tool and pin the comparison baseline.
3. **Delete dead code**: first delete code with no production caller and unreachable by both the full test suite and real-entry rehearsal, reducing noise for later refactoring.
4. **Merge and re-layout**: merge duplicate logic and expand squeezed code; files over the limit after expansion are split by real responsibility or redesigned, not hard-cut by line numbers.
5. **Lower the baseline and lock it**: adjust the project's exemption baseline and complexity baseline to the new post-slimming level and commit the lock, preventing rebound.

## Shipping and red lines

- Each batch opens an independent PR, and per [pre-PR review](verification.md) goes directly to formal review by risk tier; the pre-review capability is retained but not dispatched by default.
- Batches involving rewrites or structural replacement require old/new differential comparison to match bit-for-bit before merging.
- **No lost functionality**: do not use slimming to cancel approved behavior; whenever any protection logic or check is deleted, the receipt and review must state which check or upstream contract takes over (the successor requirement for deleted tests see [python-package-development §8](../../python-package-development/SKILL.md#8-tests)).
