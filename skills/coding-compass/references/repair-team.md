# Multi-model collaboration for stubborn fixes

**This mode currently covers only two steps, diagnosis and contract definition; the implementation phase is not built yet.** It treats a class of problems that resist repeated fixes: the same defect gets rejected two or three times, each fix changes only one spot, and the next round it surfaces from another entry point. Usually it is not a typo on one line, but that nobody first stated clearly "which inputs should get which behavior", so patches never finish the job. The approach is to have several models first diagnose the cause and write the required behavior into a contract; if anything in the contract cannot be settled, stop without changing code.

## When to use it, when not to

Start with two checks:

- A suggestion of the same B-class has been confirmed a second time; see [severity comparison](review-verdict.md) for the unified severity levels. At that point you must stop patching case by case and do a design-level fix instead (fix the design first, then touch code).
- The root cause spans multiple entry points, recovery, migration, or state combinations. Only then is it worth running the full mode; for a problem that goes wrong in one place with a clear root cause, an ordinary single worker is faster.

"Same class" is classified by failure mechanism, for example "saving again after migration loses a field", not by file or "the same entry point": different entry points making the same mechanism mistake still count as the same class.

Do not open this mode in these cases; use a single worker or stop and report: a local error with a clear root cause; a pure environment failure (dependency not installed, no network, insufficient permissions); a new product behavior not yet decided where nobody can say what it should be; no independent answer basis can be found; the original ticket's remaining budget is not enough to finish one run. An independent answer basis is an answer source that does not rely on model guessing, such as approved rules, hand calculation results, or an existing reference implementation.

## Roles and models

A seat is one independent piece of work owned by one model in a roundtable; a roundtable means several models first answer independently, then one seat synthesizes, with no peeking at each other's answers in between. The default three seats and synthesis seat for this mode are all read from the `repair_diagnosis` configuration entry in `agents/agents.json` (`repair_diagnosis.seats` maps to the three diagnosis seats, `repair_diagnosis.synthesis` to the synthesis seat); when you really need to change a target, explicitly specify registered model targets with `--seats` / `--synthesis` (purposes `repair_diagnose` / `repair_synthesis` respectively) and record the reason:

| Seat | Responsible for | Configuration entry |
|---|---|---|
| Structure and root cause | Which layer is broken, and why it breaks | `repair_diagnosis.seats[0]` (`task_role=repair_diagnose`) |
| Valid input and compatibility | Whether existing valid input is harmed, and what to do with old formats | `repair_diagnosis.seats[1]` (`task_role=repair_diagnose`) |
| Minimal implementation and consumers | What the minimal change is, and who calls it | `repair_diagnosis.seats[2]` (`task_role=repair_diagnose`) |
| Synthesis | Combine the three conclusions into a contract draft | `repair_diagnosis.synthesis` (`task_role=repair_synthesis`) |

The three seats start simultaneously in a thread pool, each writing its conclusion independently without referencing the others; after all finish, the synthesis seat synthesizes once, with no step-by-step voting. One seat failing does not prevent the other seats' results from being saved. Disagreements are listed as-is under unresolved items (things not yet decided), not smoothed over. Model scores on small samples are for reference only, not a guarantee of ability; before adjusting configuration or switching models, check qualification and fallback order with `agy-task.py models` / `agy-task.py roles` and [models and backends](backends.md).

Formal review takes the seat list for the change's risk tier from `agents/agents.json` (`roles.round1_reviewers` / `round1_reviewers_medium` / `round1_reviewers_low` / `round1_reviewers_structural`, visible via `agy-task.py roles`, and it passes only when all seats PASS). When needed you may add a second opinion from a different model, but a second opinion cannot substitute for a formal reviewer.

## Process

1. **Diagnose.** Read-only, no code changes. The three seats each write a diagnosis conclusion, then the synthesis seat (`repair_diagnosis.synthesis`) synthesizes once and produces a contract draft and an unresolved list.
2. **Define the contract.** A contract is a list that states clearly "which inputs, under what conditions, should produce what behavior, what the public error (the error users can see) is, and which states must change"; it is the sole basis for later acceptance. After writing it, immediately run validation.
3. **If anything is unresolved, stop.** If the contract has undecided items, or one of the three seats is missing an independent answer, stop at the diagnosis phase, hand over the unresolved items, and do not enter implementation.

Commands (replace angle brackets with actual values):

```text
python skills/coding-compass/scripts/agy-task.py repair-team diagnose --brief <file> --cwd <repo> --baseline <sha> --id <id> --why <text> [--seats agent/model,agent/model,agent/model] [--synthesis agent/model] [--network] [--runs-dir <path>] [--timeout 20m]

python skills/coding-compass/scripts/agy-task.py contract check <contract.json> --cwd <repo> [--json]
```

During diagnosis all seats and synthesis run read-only, and the brief states read-only; after the run, check that the working area was not modified; any change counts as a violation and downgrades the whole result to partial. If a Command Code seat's guard kept only `.git/info/exclude` written by the runner itself, that is not a seat failure: note it in the seat record and still use that seat's reply as usual; other edits kept by the guard still count as failure. `--seats` specifies the three seats; `--synthesis` separately specifies the synthesis model, defaulting to `repair_diagnosis.synthesis` in `agents/agents.json`, and does not change with the order of the three seats. Both first validate whether targets are registered; unknown targets are all listed at once and startup is refused with exit code `2`. The purpose is explicitly specified by the diagnosis and synthesis entry points, not by an old model allowlist; for general purpose resolution see [models and backends](backends.md). `--timeout` is the timeout for each dispatch.

`--network` requests network access only from Codex backends that support the switch. Each seat and synthesis records the requested value; actual network access is recorded as true/false only when the backend reports it explicitly, otherwise unknown with the reason written. agy and commandcode have no switch, which does not mean they have no network. Historical offline replay needs separate actual network blocking measures. `--json` makes contract validation output machine-readable results.

Three later phases — test qualification check, isolated integration and implementation, and exit-path acceptance — are not implemented yet; see the outline at the end.

## Contract format v1

The baseline is the commit fixed before the fix; all later statements about "how old code behaves" use it as the reference. Public entries are functions, commands, or interfaces callable from outside, not internal implementation details. "Serialized fields" are fields that appear in the data format when saved to disk or transmitted.

| Field | Meaning |
|---|---|
| `schema_version` | Format version; currently only 1; reject unknown versions |
| `issue` | Ticket source: repository, number, source version (comment link or update time at approval), saying which version of the requirement this contract is written against |
| `baseline_sha` | Baseline commit ID |
| `allowed_paths` | Paths allowed to change |
| `public_entries` | List of public entries |
| `rows[]` | One behavior per row, see the table below |
| `field_sources[]` | Per-field source table: field, source, how to check the new format, what to do when the old format is missing |
| `unresolved[]` | Unresolved items: things not yet decided in the diagnosis phase |

Each row of `rows[]`:

| Subfield | Meaning |
|---|---|
| `id`, `kind`, `entry`, `given`, `when`, `then` | Row ID, kind (accept / reject / tamper), which public entry it goes through, input, condition, expected result |
| `public_error` | Error users can see; accept rows must be empty |
| `state_change` | What the state should become after this step |
| `fields` | Tampered fields; required for tamper rows |
| `oracle` | Basis for judgment; `type` is one of approved_rule (approved rule), hand_calc (hand calculation), reference_impl (reference implementation), plus `source` |
| `compat_exception` | Compatibility exception; treat as none if omitted |

All top-level fields are required. `issue` is an object requiring `repo` (non-empty text), `number` (positive integer), and `source_version` (non-empty source version text). `allowed_paths`, `public_entries`, and `unresolved` are arrays of text; paths and entries are expressed as repository-relative paths and entry names.

Each row requires the fields in the table above; only `fields` (non-tamper rows) and `compat_exception` may be omitted. `id`, `kind`, `entry` are non-empty text; `given`, `when`, `then` accept non-empty text, object, or array; `state_change` accepts non-empty text or object. `public_error` is null or non-empty text; `fields` is an array of non-empty field names. `oracle` must have non-empty text `type` and `source`. `compat_exception` accepts null, non-empty text, or object.

Each item in `field_sources[]` must be an object containing non-empty text `field` (field name), `source` (source), `new_format` (how to check the new format), and `legacy_missing` (what to do when the old format is missing). `legacy_missing` is one of three: fill, reject, or undecidable (cannot decide, automatically goes to unresolved). First check types and required fields of all fields, then check rules; bad types are also all listed at once, without throwing exceptions.

Validation lists all problems at once and then refuses (exit code 2), instead of dripping them out one at a time. It checks at least: unknown version; stale baseline (not HEAD of `--cwd` or an ancestor of it, or files in `allowed_paths` changed after the baseline); reject and tamper rows missing `public_error`; accept rows whose `public_error` is not empty; duplicate `id`; `entry` not in `public_entries`; tamper rows missing `fields`; missing `oracle` or source; when `unresolved` is non-empty, marks "cannot leave the diagnosis phase"; paths outside the repository.

Two things it does not do: it does not automatically generate business expectations from serialized fields, only hints which field might be missing; it does not judge semantic correctness, which people or reviewers must rule on according to the basis.

## Four terminal states

A terminal state is the final conclusion of a run, one of four, **and none of them enters implementation**:

| Terminal state | When |
|---|---|
| `diagnosed` | Contract validation passes, contract, synthesis text, and seat disagreements all have no unresolved items, call records are complete, and models did not change |
| `unresolved` | Contract has unresolved items, synthesis unresolved text is non-empty, or seats kept disagreements; content in any of the three places blocks diagnosed |
| `partial` | A seat failed, missing or corrupted artifacts, model fallback, incomplete call evidence, or read-only violated; other artifacts are kept as usual |
| `rejected` | Argument or contract format errors, problems all listed at once |

### Combinations with adjacent rules / calculation steps

| Combination input | Result | Corresponding test |
|---|---|---|
| Contract has no unresolved items, synthesis text has unresolved items | unresolved | `test_real_contract_boundary` |
| Contract has no unresolved items, seats keep disagreement | unresolved | `test_contract_outcomes_and_budget` |
| Contract valid, runner retried and model unchanged | diagnosed, counts 5 attempts | `test_runner_attempt_evidence` |
| Contract valid, runner fell back to another model or missing attempt records | partial, records model or unknown reason | `test_runner_attempt_evidence` |
| Multiple contract fields bad type or missing, baseline valid | rejected, all listed at once | `test_real_contract_boundary`, `test_multi_error_contract_lists_everything` |
| One seat fails, other seats and synthesis succeed | partial, other artifacts kept | `test_partial_outputs_survive` |
| Interrupted while concurrent seats running | partial, saves last state, does not start synthesis | `test_interrupt_leaves_last_state` |

## Where artifacts go

An approved contract is written into the GitHub ticket; that is the long-term basis. Run artifacts keep only a snapshot with the source version, with no separate hand-copied copy. The final printed JSON includes `artifact_dir`, which is the absolute path of the synthesis directory:

```text
<runs>/_repair/<id>/
  state.json        latest state, per-seat records, terminal state, and errors
  seats/<number>-<model name>/diagnosis.json   each seat's independent conclusion, including requested and actual model
  contract.json     contract draft
  unresolved.md     unresolved items and disagreements
  budget.json       call counts for this phase
```

Characters such as slashes in model names are replaced with underscores in directory names. Underlying runner artifacts live in `<runs>/repair-<id>-<number>-<model name>/` and `<runs>/repair-<id>-synthesis/`, containing `run.json`, `result.json`, and `turns/<round>/`. The synthesis directory is created exclusively to avoid overwriting the same ID, and the state file is replaced atomically with a complete temporary file. Interruption first saves partial and the last known state, waits for already started seats to finish and keeps their results, and does not start synthesis; the wait time is bounded by the per-dispatch timeout.

## Budget

A single trial is 90 minutes and 10 model calls, and must not exceed the original ticket's remaining budget (user-approved decision 6). A normal diagnosis is 4 calls: 1 for each of the three seats, 1 for synthesis; continuations, retries, and model fallbacks all count extra. At most one design implementation plus one fix-and-recheck across the whole run.

`budget.json` records separately `runner_dispatches` (number of times the runner was called), `model_calls_used` (actual number of attempts), `model_calls_lower_bound` (known lower bound), and per-attempt `attempts` (model, state, evidence source). Counts are read from runner rounds and the quota fallback and account switching records in `run.json`; model fallbacks overwritten in the same round also count. The actual model is taken from the run record; do not treat the requested model as the actual model; if the model changed, record partial. When rounds are missing, identity is missing, or a Codex service switch does not expose internal attempt history, write unknown for the count and keep the reason in `accounting_gaps`, and do not claim the budget is complete. The runner's model selection record cannot prove which model the vendor routed to internally again; internal vendor calls that are not reported cannot be counted.

If the same kind of problem reappears after a design fix, a contract disagreement remains unresolved, or any budget is exhausted, stop and keep the scene and draft handoff materials instead of forcing everything to pass. When there is no measured bill, write unknown for cost and do not estimate a number.

## Who approves new semantics in the contract

Within the authorized scope the supervisor decides (user-approved decision 8). New behavior tradeoffs beyond authorization go to the user, not to a model vote. All three seats saying the same sentence does not count as approval; consensus is not a basis.

## Approaches not adopted

- Several workers editing at the same time and then choosing one: not adopted. The same batch of models easily misses the same condition together. To get independent implementations, you can only compare whole patches, not splice several changes into one.
- Free debate, majority voting: not adopted. Consensus does not equal correctness; disagreements must be ruled on by evidence.
- Treating "format right, error classification right, old code red and new code green" as proof of correctness: not adopted. These only filter out some bad tests and do not prove the expectations themselves are right.

## Not yet implemented

This file describes the complete design; currently only diagnosis and contract are implemented. The following three sections are scheduled after #118 historical replay results and user agreement:

- **Test qualification check.** The same test bytes must fail on the old implementation due to the target behavior and pass on valid control cases; distinguish target failure, preserved behavior, environment error, and dispute; the answer basis is required.
- **Isolated integration and single worker.** Tests and implementation are in different workspaces; the worker changes only production code; lock during integration; budget and repair clock carry over; formal review still follows the seat list for the corresponding risk tier in `agents/agents.json`.
- **Exit-path acceptance.** Interruption, exception, partial success, concurrent lock, patch applied but verification interrupted (pending verification, a state waiting for verification), and stale evidence each have an explicit outcome.
