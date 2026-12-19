# Maintenance scope and basis

Compass is frozen after this slimming; fix a point only when a real project is blocked. For scope judgments see [SCOPE.md](../SCOPE.md).
When changing skills, only remove, do not add; delete duplicated rules and sentences that do not change behavior; material only for a branch goes behind an explicit pointer.
When changing Compass rules or tools, they must hold for all integrated projects' directory layouts and configs, not just this repository; during review verify with at least two layouts.

This version's basis is the settled vertical slice and dependency graph conclusions.

## Compatibility on this branch

D13 ruling has repealed the old `scripts/agy_task/batch_lib/local.py` manually reused compatibility operation instructions (the module implementation itself stays, per the code line, and is no longer a current operation rule).

## On-demand tool manual index

Tool call arguments, internal formats, and statistical wording have moved to the on-demand manual layer (read them before using the corresponding tool, not counted against the reread budget):

- Delivery and publishing commands (`ship` / `ship --dry-run` / PR assembly): see [delivery.md#ship-usage](manual/delivery.md#ship-usage) (from [gates.md](gates.md)).
- Testing and planning tools (`heavy-job` vs Linux timing cleanup comparison, internal `ship` gate determination, `batch` / `plan-summary` format): see [testing-planning.md#heavy-job](manual/testing-planning.md#heavy-job), [#ship-checks](manual/testing-planning.md#ship-checks), [#batch-plan-summary](manual/testing-planning.md#batch-plan-summary) (from [verification.md](verification.md) and [plan-format.md](plan-format.md)).
- Backends, sessions, worktrees, and statistics (`opencode` permissions/`odkey`/`claude` sandbox/temp directory table, manual review dispatch CLI/`send`/`receipt`/`roundtable`/hooks, `integrate`/`cleanup`/`worktree gc`/`auto-commit`, `doctor`/`leftovers-summary`/`agent-stats`): see [tools-sessions.md#backend-setup](manual/tools-sessions.md#backend-setup), [#session-commands](manual/tools-sessions.md#session-commands), [#worktree-commit](manual/tools-sessions.md#worktree-commit), [#agent-stats](manual/tools-sessions.md#agent-stats) (from [backends.md](backends.md) and [worker-sessions.md](worker-sessions.md)).
