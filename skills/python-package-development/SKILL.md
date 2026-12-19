---
name: python-package-development
description: "Python package and CLI code: writing, changing, refactoring, testing, or reviewing it. Speed-first design, deep modules, mandatory type hints, lean pytest, logging, ruff/pyright setup."
---

# Python Package Development

Goal: fast code that a newcomer understands in minutes. Speed is designed in first; simplicity governs everything else.

## 1. Before coding: ask, speed first

Read the code and find every fact you can yourself. Then ask the human in one round, each question with your recommended answer, in this order, skipping what the conversation or an approved design already answers:

1. **Data size**: items per call and in total (e.g. 2000 points per frame, 50 000 frames).
2. **Hot path and speed target**: the step that runs most often, how fast it must be (e.g. one recording in 10 s), and its complexity $O(\cdot)$.
3. **Public interface**: inputs and outputs.
4. **Scope**: what this change leaves out.

Then stop and wait for the answers; when the conversation already answers all four, start directly. Ask once per new task, and again when data size, hot path, interface, or scope changes. When the task touches neither speed nor interface (e.g. an error message text), write "No questions" and start. When no human can answer (full-auto run, sub-agent), write your recommended answers as stated assumptions and proceed.

## 2. Principles

- **Think first**: state assumptions; when the request has two readings, ask.
- **Simple**: the minimum code that solves the problem. No speculative features, options, or abstractions. If your 200 lines could be 50, rewrite them.
- **Surgical**: touch only what the task needs; match the existing style; report unrelated problems instead of fixing them.
- **Checkable goal**: turn the task into a test or benchmark number and work until it holds.

### Roadmap seam

Before designing or coding a module, read the project's named roadmap steps. Where a named next step adds a second implementation, leave one minimal connection point (a parameter, small protocol, or data-driven rule table) only for that named step—do not build a general extension framework for arbitrary unscheduled variants, and implement only the current step. For example, when more intraday strategies are named, pass strategy parameters and the execution kernel into the backtest rather than fixing both to today's strategy.

## 3. Speed-first design

Speed is decided by data layout, before code exists.

- **Batch-first**: functions take and return whole arrays (e.g. `(N, k)` for one frame), one call per batch.
- **Columns**: records live in one 2-D array `(N, k)` with named column-index constants (module constants, or a constants class like `RdiDefinition`), or in a dict of 1-D arrays. Dataclasses hold config and small results.
- **One dtype per quantity** through the hot path: `float64`/`complex128` (CIR and FFT data stay complex), or `float32`/`complex64` when memory-bound; integer and boolean arrays where the data is integer or a mask. Watch for hidden copies: fancy indexing, `astype`, non-contiguous arrays passed to numba, large broadcast temporaries.

Hot-path implementation order:

1. An existing numpy/scipy function (`scipy.signal`, `scipy.spatial.cKDTree`, ...).
2. numpy vectorization: boolean masks, broadcasting, `np.einsum`.
3. numba `@njit(cache=True)` when each step depends on the previous one (tracking, recursion) and the loop is pure numeric (no strings, dicts, or objects). Plain loops inside `@njit` are idiomatic.
4. Cython or C: ask the human first.

On the hot path, preallocate arrays and work on views. Outside `@njit`, a Python loop over elements, `iterrows`/`apply`, `np.append` in a loop, or an `object` array each needs a one-line comment saying why vectorization is impossible. Outside the hot path, readability wins.

**Measure**: `benchmarks/` holds plain scripts that time 2-5 hot-path functions on the agreed realistic sizes with `time.perf_counter`, report the minimum of 5 runs, and call numba functions once before timing (the first call compiles). Same inputs before and after a change. When slow, profile (`py-spy`, `cProfile`) before optimizing.

## 4. Modules

- A **subpackage is a deep module**: one complete capability behind a few entries, hiding the internal complexity. A public subpackage's `__init__.py` is its manual and usually exports 1-5 real business names; never create a behaviour-free wrapper class or namespace just to shrink the count. Existing compatibility interfaces are registered separately.
- No unified hard cap on folder depth. A new folder states its current responsibility, members, consumers, the public capability it belongs to, and its allowed dependencies; a folder does not by itself create a new public interface.
- An internal organising package starts with `_` and declares `__all__ = []`; its `__init__.py` holds only the responsibility note and that declaration. Inside one owning public capability you may import the concrete implementation absolutely; across public capabilities use only the declared interface. The private boundary is a project convention and must be guarded by import checks.
- Dependency direction follows the actual code and the approved design record. New public capabilities avoid cycles; internal mutual references need a look at initialisation and shared responsibility; do not merge mechanically on "there is a cycle".
- Name a file by its responsibility. File-length hard limits come only from explicit project config (`max_file_lines`, counting blank lines, comments and docstrings); when none is set, 350 physical lines is advisory only (warn, do not block). Do not compress layout to dodge a limit, and do not split files by line number.
- No minimum line count or file count. A short file that holds complete rules, a platform boundary, or a compatibility duty may stay; pure forwarding, arbitrary process fragments, and the same rule edited time and again across files need review. A merge still has to meet the line limit; otherwise organise by explicable sub-responsibilities.
- Over the limit, look for mixed responsibilities first. A named exception needs the exact path, limit, reason, approval source and verification method; folder, suffix or wildcard exemptions are forbidden. A declared exception must show it holds no behaviour (execution checks, default factories); a file name or an AST node category is not enough. The first exception lands in the same ticket as checker support; build no empty config mechanism before it is used.
- A public facade may re-export directly once; keep the existing compatible entries. Do not add multi-hop forwarding for a move. Deleting an old entry checks the consumers and the persisted contracts first.
- Code that changes together stays together. Code shared across real capabilities is named by its content; no `utils.py` or `common/`, and no new layer, protocol or config for possible reuse.
- One name per concept; internal functions follow the project's naming, and callers call the real implementation directly.

## 5. Code style

- **Use**: plain functions, `@dataclass`, `Enum`, stdlib (`pathlib`, `argparse`, `tomllib`, `logging`), numpy masks, early return, explicit named parameters, nesting depth <= 3.
- **Only with a concrete need**: a class (it holds state), ABC/Protocol (2+ real implementations, or the named next step under [Roadmap seam](#roadmap-seam)), inheritance (1 level), `async` (I/O bound), a new dependency (it removes a lot of code).
- **Avoid**: metaclasses, descriptors, `__getattr__` magic, monkeypatching, plugin registries, dynamic imports, `*args/**kwargs` pass-through, `TypeVar`/`Generic`/`@overload`, global mutable state, singletons, nested comprehensions.
- **Type hints are mandatory** on every function signature (public and `_`) and class attribute in `src/`. Arrays: `npt.NDArray[np.float64]`. Write `list[int]`, `X | None`; the Python floor comes from `pyproject.toml`.
- Make ruff and pyright pass by fixing the code. `# noqa`, `# type: ignore`, and `cast` need the human's OK.
- Put units in names where it helps: `range_m`, `speed_mps`.

## 6. Docstrings and comments

Docstrings are the day-to-day documentation; README and API docs are release work.

- **Subpackage `__init__.py` and main entry modules** (10-30 lines): the manual of the deep module, read instead of the internals. Purpose, processing steps, key terms, data shapes and units, a short usage example, what it does not do.
- **Internal module**: 1-3 lines on its one job.
- **Class** (5-15 lines): what it represents, the state it holds, lifecycle, invariants. Public fields whose name and type do not carry the meaning (unit, valid range) go in an `Attributes:` section.
- **Public function**: one line; Args with units, shape, valid range (types are in the signature); Returns; Raises only when callers handle it. The main entry point adds a 2-3 line example.
- **`_` function**: one line, or none.
- Comments state why, never what. Write stable facts, not implementation details or history.

## 7. Errors and logging

- Validate once, at the **system boundary** (user input, file contents, external data). Raise a built-in exception with a clear message: `ValueError(f"expected (N, 6), got {arr.shape}")`.
- Inside, trust the data and the type checker; let exceptions propagate, the traceback is the diagnosis. Skip isinstance checks on typed parameters, None checks on non-optional values, defensive copies, fallback defaults.
- `try/except` only to recover (skip a bad frame, log a WARNING) or to add context and re-raise. Custom exception classes only when callers tell them apart.

Logging is Swiss-army-knife sized:

- `logger = logging.getLogger(__name__)` per module; the top package `__init__.py` adds `logging.getLogger(__name__).addHandler(logging.NullHandler())`.
- One `setup_logging(level, log_file=None)`, called once at the entry point; a run with an output folder writes `run.log` there, otherwise logs go to stderr.
- INFO: stage start/end, counts, paths, durations. DEBUG: per-item detail, shown with `-v`. WARNING: recoverable data problems. For errors, raise.
- Hot loops log nothing; log one summary after the loop. Write `logger.info("n=%d", n)`, not f-strings.
- Library code logs; only the CLI entry point prints.

## 8. Tests

Tests guard long-lived behaviour; add a function for a risk gap, never for a change, a ticket, a review round or a red-then-green step.

- Before implementing, list the entry point, trigger conditions, expected result or public error, the nearest existing test and the must-run scope.
- Choose keep, extend parameters, strengthen, add or replace for each item; a new test names its independent gap.
- New behaviour, a key rule, or a real component boundary without an effective check must get a test.
- A bug fix leaves a durable check that catches that defect; it does not force a new function.
- When it can be replayed, show it fails before the fix and passes after; when it is not verified, say so.
- Pure docs, formatting, and refactors with sufficient checks need no new product-behaviour test; a gap you find may be filled.
- Test a subpackage through its public entry by default; testing a complex internal algorithm directly states the reason and the exact scope.
- Rejection conditions, public errors, empty-value causes and the state after a failure are behaviour too.
- Functional tests check a whole task; integration tests cross a declared real component boundary; the two may overlap.
- When the first executable path or boundary connects, fill in the contract's normal, rejection and related recovery checks.
- One test keeps one clear purpose; parametrize the same class of input first, and never merge unrelated risks.
- More than two new functions for one acceptance item means naming each independent risk; that is a reminder, not a quota.
- Check function count, expanded parameters and run cost together; fewer functions do not stand in for less execution.
- `tests/` is organised by domain and behaviour; folder depth follows the project's convention, with no forced single-level mirror.
- No containers named after a review round, an author or a temporary patch; real business names are not banned by keyword.
- A test name states the condition and the result; arrange, act and assert stay apart, and arrays use the fitting comparison tool.
- Smallest synthetic input by default; expectations come from the approved rules, hand calculation or an independent reference, never a copy of the algorithm under test.
- Real data and its small slices keep the project's authorisation, holdout period and access record; a small sample is not an exemption.
- Clock and data come in from the outer layer; no dependence on the current system time or on undeclared external state.
- Real path reads and writes are marked `file_io` and build tiny files with `tmp_path`; the project lists the static-read exceptions.
- Markers are registered and checked with `--strict-markers`; the project states the default scope, when to run the extra set, the command and the executor.
- Replace dependencies only outside this verification's scope; never mock away a component boundary claimed as verified.
- A native test checks the source under test, the build and the identity actually loaded; a missing dependency or a stale build does not pass.
- Replacing or rewriting code that must match an old implementation scales verification to risk: state what is compared and prefer reusing existing tools; simple replacements state why existing evidence suffices, whereas complex or high-risk replacements (a new engine, a port, a speed-up) start with a differential random tester before the first slice (shrinking failures to a fixed-seed minimal reproducer, kept in benchmarks until the old implementation is deleted). Stricter project rules prevail (such as SampleProject's random differential requirement).
- Before implementing an equivalence replacement, list the comparison surface: what counts as a result (state, fills, ledger, reasons, order) and what is internal (counters, memory layout); any comparator or differential tester checks exactly that list.
- When using a differential tester or comparator, prove it catches planted target faults and exercises every real entry path (batched, retry, failure) as called in production. An exclusion names an exact signature and carries per-row proof that an audit re-runs.
- A widened recognizer or exclusion reports accepted counts before and after, with adversarial neighbours that must stay rejected.
- Run acceptance in tiers: small seed ranges and the exclusion audit first, the long run on frozen code once those are clean, so a late finding costs a small rerun.
- A tester shows the two implementations agree, not that either is right: check correctness separately with invariants inside the tester and independently computed answers. An old bug found on the way is copied, recorded with its minimal reproducer in a known-deviations list, and fixed in its own ticket after the switch, listing which past results the fix changes.
- Exact, bit-for-bit, tolerance and file-byte comparisons each follow the contract; never relax a requirement or re-record an answer to get through.
- Keep a builder local while it serves one file; extract a domain helper only when sharing is real, and fixtures default to function scope.
- Tests and helper modules never import helper objects from test files; `conftest.py` hides no business flow.
- A merge or a deletion lists the original entry, conditions, parameters, the replacement location and where each unique observation goes.
- An as-is move (same content, even across files or folders) shows the checks did not shrink; reducing a high-risk check adds defect replay or targeted fault injection.
- A bulk move or deletion plants the same faults in the moved tests and in the pre-move version, and shows both catch them.
- Fault injection runs on an isolated copy; native code is rebuilt, and the failure must come from the target defect.
- A still-valid behaviour with no replacement is not deleted; dropping a requirement needs approved grounds and follows the project's authorisation.
- Coverage only helps find gaps; no universal coverage, function-count or test/source-ratio quota. A configured `max_test_ratio` is advisory only (warn, do not block); when exceeded, architecture review checks for duplicate tests—never delete a test guarding an independent risk or pack statements onto one line to hit a ratio; quality and architecture matter more than a hard quota.
- Measure a time budget before approving it; over budget, locate the cause first and never trade a necessary check for speed.
- A one-off investigation does not automatically join the long-lived suite; temporary artefacts follow the project's temp-folder convention.
- The receipt records the actual command, scope, result, exclusions and skip reasons; final full verification follows the project's division of labour.

## 9. Example

A main entry module of a `proc` subpackage:

```python
"""Point-cloud filters.

Each filter takes an (N, 6) float64 array with columns RdiDefinition.COL_*
and returns the rows that pass. Filters are pure and vectorized.
Not here: reading recordings (see mypkg.reader).

Usage:
    kept = range_filter(points, min_range_m=1.0, max_range_m=50.0)
"""

import numpy as np
import numpy.typing as npt

from mypkg.reader import RdiDefinition


def range_filter(
    points: npt.NDArray[np.float64], min_range_m: float = 0.0, max_range_m: float = np.inf
) -> npt.NDArray[np.float64]:
    """Keep points whose range lies in [min_range_m, max_range_m].

    Args:
        points: (N, 6) array, columns RdiDefinition.COL_*; range in metres.
        min_range_m: Lower bound in metres, inclusive.
        max_range_m: Upper bound in metres, inclusive; >= min_range_m.

    Returns:
        The passing rows, same columns.
    """
    range_m = points[:, RdiDefinition.COL_RANGE]
    return points[(range_m >= min_range_m) & (range_m <= max_range_m)]
```

## 10. Tools and done

Tools: ruff (lint and format), pyright (standard mode), pytest, all through `uv run`. When `pyproject.toml` lacks their config, merge in [pyproject-snippet.toml](pyproject-snippet.toml); when the project already lists dev tools elsewhere, add them there instead of a second group.

Mechanical rules: `scripts/check_package.py --root <repo>` checks subpackage `__init__`, `utils.py`/`common/`, file length, and `file_io` on module-level test functions (tests inside a class are not checked); opt in by adding `[tool.python-package-development]` (`package = "<name>"`) to `pyproject.toml`, and `compass ship` then runs the same check. File length has no built-in hard cap across `src`, `tests`, `benchmarks` and `apps` (`.py`, `.pyi`, `.rs`): it blocks only when the project sets `max_file_lines`, and otherwise warns above 350 physical lines. Folder depth has no built-in limit: it is checked only when the project sets `max_depth`. An `_`-prefixed internal package's `__init__.py` holds only the responsibility note and exactly `__all__ = []`; a public package exports 1-5 names. The test-ratio check has no built-in limit and never blocks: when the project sets `max_test_ratio`, exceeding it prints a warning only (architecture review checks for duplicate tests; never delete tests guarding independent risks to meet a ratio ; quality and architecture matter more than a hard quota).

Verify once, at the end, with your own targeted checks, in this order (`<files>` = the files you touched):

1. `uv run pytest -x <affected test paths>`: the affected domain, the tests that call or replace the changed entry, and the resource markers they need (§8 and the project's conventions)
2. `uv run ruff check --fix --output-format concise <files>`, then `uv run ruff format <files>`
3. `uv run pyright`
4. `uv run pytest`, the project's default command; a reader or writer changed: also `uv run pytest -m file_io`
5. Hot path changed: `uv run python benchmarks/<script>.py`

When all five pass: done. A check fails: fix it, then rerun steps 2-4. Run each command once per code change and trust the result: a reported edit is written, a passing test passes. Smoke scripts, hash checks, and re-reading files you just wrote are for data-integrity tasks only.

Final full verification is not the writer's step: it follows the project's division of labour (in this setup the supervisor runs the full suite once). Do not repeat the full suite for every change, and never report a passing default run as the final full verification.

Report in a few lines: what changed, check results, benchmark before -> after, redundant tests spotted.
