# Project configuration: one entry point reads two files

This file covers how a project connects to coding-compass, what each configuration key is called, what its default is, and who reads it. Read it when connecting a project, checking how to configure a key, or finding out why an automated check is not taking effect; during normal dispatch and shipping, the relevant commands read it themselves, so you do not need to start a service by hand. coding-compass is the tool that handles dispatch, review, checks, and shipping; this file is the single source of truth for project configuration keys, and other documents only point here when they mention these keys instead of repeating them.

A few terms up front: the verification directory is where a project keeps verification tools so compass can check whether they are stale or missing; self-check rules are a project's rules saying "changing these files means you must run that command"; repair thresholds are the limits that trigger reminders in repair rounds about "tests are taking too long" or "the code change is too large".

## Checklist for onboarding a new repository

When using Compass on another repository for the first time, prepare according to this checklist before dispatching work. Below, `<compass>` means the directory where this skill set lives (for example `~/SampleRepo/skills/coding-compass`), and `<repo>` means the target repository's working tree.

### Prepare these first

- The repository is on GitHub, and `gh` (the GitHub CLI) is installed locally and already logged in with `gh auth login`.
- The repository has at least one commit, and `git status` shows no uncommitted changes.
- The root `.gitignore` must cover test and build artifacts (for example `node_modules/`, `.venv/`, `dist/`, test reports). If anything is missing, the working tree becomes dirty after the first test run and `spawn` refuses to start.
- To let `spawn --new-ticket` create tickets directly, the repository needs a `ready-for-agent` label first: run `gh label create ready-for-agent` in the target repository directory, or add `--repo owner/repo`.
- When the default branch is not `main`, pass `--base <branch name>` to `ship`.

### Call commands from the Compass install directory

The scripts are installed in Compass, not in the target repository. Commands must use Compass's path; commands that read the target repository also add `--cwd <repo>` to point at it:

```bash
python3 <compass>/scripts/agy-task.py roles
python3 <compass>/scripts/agy-task.py models
```

Dispatch, full test suite, and ship also take `--cwd`, for example `spawn --cwd <repo>`, `full-suite --cwd <repo>`, `ship --cwd <repo>`. Running `roles` and `models` first shows the roles and models, confirming that the paths and configuration work.

Other rules and manual commands written as `python3 skills/coding-compass/scripts/...` are in the form used inside Compass's own repository; when using it in a target repository, replace the leading `skills/coding-compass/` with `<compass>/`.

### When there is no AGENTS.md or roadmap

When the target repository has no `AGENTS.md`, read `README.md` first and follow the scope and test commands it specifies; if neither exists, ask the user and do not make up your own set of rules. `AGENTS.md` is not a prerequisite for onboarding.

When there is no roadmap (the default `docs/roadmap.md` does not exist and `roadmap_path` is not set in configuration), `roadmap-audit` still runs; it also checks whether tickets have gone stale for a long time; it only skips sync steps that need to read the roadmap file, such as roadmap status sync. Milestone wrap-up still happens: close or move the remaining open tickets for that phase from the ticket list. Dispatch, review, full test suite, and ship work as usual.

### Full test records for non-pytest projects

`full-suite` relies on a JUnit report to read pass, fail, and skip counts. When a project does not use pytest, declare `test_report_format = "junit"` and `test_command` in project configuration; Compass passes the path of this run's dedicated report in the `COMPASS_TEST_REPORT` environment variable, and the project's own command is responsible for writing to that path.

JUnit is a machine-readable test report format. A Node project can write it like this (Node 20.8 or newer, or 18.19 or newer in the 18.x line, includes a JUnit reporter):

```toml
test_report_format = "junit"
test_command = "node --test --test-reporter=junit --test-reporter-destination=\"$COMPASS_TEST_REPORT\""
```

For other stacks, replace `test_command` with your own test command, as long as the command writes JUnit to the location in `$COMPASS_TEST_REPORT`.

### Batch flow must pass the full test command

`batch run` uses Compass's own `run_full.py` as the final full-test command by default, and other repositories do not have that file. External repositories must explicitly pass the project's own full test command:

```bash
python3 <compass>/scripts/agy-task.py batch run <manifest.json> \
  --worktree <integration-branch worktree> --into <integration-branch> --spec <owner/repo#N> \
  --full-test-cmd "<the project's own full test command>"
```

If you omit it, the wrong command runs after the frozen commit. The full-test record written by `batch run` is valid only for the frozen commit inside the batch, not the one ship recognizes; after the final `integrate` commit, the supervisor also runs `full-suite` once on the final commit, and `ship` checks that record.

### Verification directory and status checker

Before creating a long-lived status checker (randomized invariant checker) for the first time, the supervisor decides two things first: write `verify_dir` in configuration, and determine the governance check command for that verification directory and register it in `self_checks`; only then dispatch a worker. Writing `verify_dir` alone is not enough: `ship` checks governance commands only through `self_checks`, so without registration nobody checks categories, entry lists, or expiring items.

```toml
verify_dir = "verify_tools"

[[self_checks]]
name = "verify-tools-governance"
paths = ["verify_tools/**"]
command = "<the project's own governance check command>"
```

When writing this into `pyproject.toml`, change `[[self_checks]]` to `[[tool.coding-compass.self_checks]]`. Checkers always go in `<verify_dir>/checkers/`. When `verify_dir` is not declared, `ship` skips verification tool checks.

### Timing for a first version with no old implementation

When a first version has neither an old version nor historical data, do not do new-vs-old ratio comparisons. First find a representative sample with a clear source, state where it came from and which configurations with large timing differences it covers; then run against the absolute time budget approved in the plan. Keep the first measured result as the comparison baseline for later versions, and do not let the worker estimate its own budget.

### Three steps for high-risk paths

`high_risk_paths` controls "which changes must be reviewed as high risk", in three steps:

1. The project lists relative files or directories in configuration. Directories end with `/`; absolute paths, `..`, `*`, `?`, and similar wildcards are not allowed. On a mistake, `ship` reports `Refusal:` with the key name and refuses.
2. When dispatching work, if the brief states high risk, or the files in the brief hit declared paths, dispatch is flagged as high risk; `ship` checks the actual diff between this change and the baseline branch, and deleted files and files moved out of a declared directory also count as hits.
3. On a hit, promote low and medium risk to `high`; anything originally `structural` stays structural review and is not downgraded.

Example:

```toml
high_risk_paths = ["db/migrations/", "scripts/delete_data.sh"]
```

## How to connect (current entry point)

Project configuration has no separate install command, and you do not need to change the model list in the repository. Do these three steps:

1. Put a `pyproject.toml` in the root of the project's Git working tree with a `[tool.coding-compass]` table; or put a `.coding-compass.toml` and write keys directly at the top level of the file. Having either file or both is fine.
2. Write only the keys the project actually needs. A key you do not write is undeclared, and the corresponding optional feature is not enabled; writing an empty list means the project explicitly declares "it is empty", and it will not fall back to a default. When the same key is written on both sides, `pyproject.toml` wins and the same key in the other file does not participate.
3. Commit the configuration file into the project. The relevant commands then read it automatically without re-registering or restarting: `preflight_command` is read before dispatching a worker, `review_rules` before assembling review briefs, `read_only_dirs` when starting and resuming OpenCode; `full-suite` reads `test_command` and `test_report_format`; `ship` reads `verify_dir`, `self_checks`, and `high_risk_paths`, and the opening of seat 1 of a formal review reads `high_risk_paths`; repair round accounting reads the group of repair threshold keys below.

The configuration root is the Git working tree root. When a project runs from a subdirectory of the repository, the reader still goes back to the working tree root to find configuration; a `pyproject.toml` or `.coding-compass.toml` in a repository subdirectory is not independent configuration and is not read. Only for a temporary directory that is not a Git repository does the reader search upward from the invocation directory to the nearest ancestor directory with a project configuration file.

## Reading rules

**Per-key precedence**: when both files have the same key, use `pyproject.toml`; only fall back to `.coding-compass.toml` when it is absent. The two lists are not mixed or merged, and there is no inheritance layer.

**A missing key and an empty value are not the same**: if the file has no such key, it is undeclared and the optional feature is not enabled; if the key exists but its value is an empty list, the project explicitly declares "it is empty". Consumers must not treat an empty list as unconfigured and fill in a default.

**Standalone files only accept top-level keys**: in `.coding-compass.toml`, keys must be written directly at the top level of the file. Writing a `[tool.coding-compass]` table is a mistake; the reader reports an explicit error and tells you to put it at the top level, rather than silently treating it as unconfigured.

**Bad configuration never falls back to defaults**: if the file cannot be read, TOML parsing fails, or the project table has the wrong shape, the reader returns `Refusal:` with the source file and key name. The repair guard entry point raises `ValueError` directly on such an error; it does not merge defaults first and then report success.

## Configuration keys

### General keys and repair threshold keys

This group of keys existed before and now all take effect through the same reading entry point. When a repair threshold key is not declared in the project, use the defaults in `agents/agents.json`'s `repair_enforcement`; the table lists the current default values directly.

| Key | Type | When undeclared | Where it is read |
|---|---|---|---|
| `verify_dir` | non-empty relative path string | skip stale verification tool checks | verification directory check in `ship` |
| `self_checks` | list of rule tables | no self-check rules, skipped | project self-check commands and `ship` self-check gate |
| `long_test_seconds` | positive integer (seconds) | default `120` | repair round long-test reminder and accounting |
| `src_net_warn_lines` | positive integer (lines) | default `150` | repair round source net line addition reminder |
| `test_time_warn_ratio` | decimal in `(0, 1]` | default `0.5` | repair round test time share reminder |
| `path_prefixes` | table mapping names to lists of strings | default `src=["src/"]`, `tests=["tests/"]`, `tools=["benchmarks/"]` | repair round change accounting categories |
| `test_command_patterns` | non-empty list of strings | default `["pytest", "unittest", "rehearsal"]` | which commands count as test commands |

`path_prefixes` overrides by group: writing only `src` replaces only the `src` group, and the other groups keep their defaults.

### Auto-onboarding and execution keys

This group of keys is read by dispatch, review, full-suite, and ship commands.

| Key | Type | When undeclared | Where it is read |
|---|---|---|---|
| `preflight_command` | non-empty command string | no environment preflight check and no stack guessing | check before `spawn` dispatches a worker |
| `host_prepare_command` | non-empty command string | do not run a host preparation command | `spawn` runs it once on the host before dispatching a `codex`, `opencode`, or `claude` worker; a non-zero exit or timeout refuses this dispatch and writes the reason |
| `review_rules` | list of relative file paths inside the repository | no extra review rules loaded | review brief assembly (`spawn` and `resume`) |
| `read_only_dirs` | list of absolute directory path strings | no extra directories allowed | OpenCode permission configuration (`spawn` and `resume`) |
| `high_risk_paths` | list of relative paths inside the repository, directories ending with `/` | do not raise the risk tier automatically by path | risk tier calculation in `ship` and at the opening of seat 1 of formal review (`spawn --review 1/m`) |
| `require_milestone` | boolean | `false` | milestone checks in `spawn` ticket creation, `ship` merge, and `roadmap-audit` |
| `test_command` | non-empty command string | `full-suite` must receive the command explicitly via `--cmd`, otherwise it refuses to start | `full-suite` |
| `test_report_format` | `pytest` or `junit` | default `pytest` | how `full-suite` reads report counts |
| `allowed_skips` | list of test name strings, shell wildcards supported | empty list, any skip is rejected | `full-suite` records which skips the project allows |
| `roadmap_path` | non-empty relative file path string | `docs/roadmap.md` | which roadmap `roadmap-audit` reads and names in re-read reminders |

Specific behavior:

- `preflight_command` runs only when `spawn` dispatches a worker (non-read-only group); it does not run for read-only groups or when `resume` continues the same working tree. A command timeout only logs a warning and then continues starting; a non-zero exit refuses before starting.
- `review_rules` is loaded each time a review brief is assembled, including `spawn` and `resume`; if a declared file is missing, is a directory, or resolves outside the repository boundary, the review is refused outright rather than silently skipped.
- `read_only_dirs` is used for OpenCode. Codex and Claude can read files outside the repository by default. On Linux, both `spawn` and `resume` start OpenCode with `bubblewrap` (command name `bwrap`), and the operating system makes the declared directories and their subdirectories read-only. OpenCode's editing tools and Bash commands are both subject to this layer. On non-Linux systems or when `bwrap` is not found, each directory is reported and skipped. A `bwrap` startup failure makes this turn report an error, and the run record keeps the error message.
- `read_only_dirs` accepts only a list of strings. A malformed value during dispatch reports `Refusal:`. When a normal `resume` encounters a read error for this configuration key, it reports it and continues, skipping this list. If a path is written as a relative path, the directory is unavailable, or the directory name contains `*`, `?`, or a backslash that OpenCode cannot match literally, that item is skipped with a notice and the other directories still take effect.
- `high_risk_paths` is used when `ship` calculates the risk tier for this commit and at the opening of seat 1 of formal review; on a hit it promotes `low`/`medium` to `high`, and `structural` is not downgraded. Seat 1's opening judges the diff under review from the `Baseline: <sha>` that can be parsed from the brief; when it is missing or unparseable, it uses the common ancestor of HEAD and the main branch (preferring `origin/main`, otherwise `main`), and skips only when neither can be found; batch review dispatch (run IDs starting with `batch-`) is still skipped and left to `ship` as a fallback. If the declared tier is lower than the effective tier, it exits `2` and names the matching files. See [How high risk is determined](#how-high-risk-is-determined) for matching rules.
- When `require_milestone` is `true`, `spawn --new-ticket` must include `--milestone`, and `ship --merge` (as well as `--dry-run`) checks the milestone of every `--ticket` and refuses if one is missing; projects that have not enabled it behave as before.
- `test_command` is the default command for `full-suite --cwd <directory>` when `--cmd` is not passed; when neither is present, it refuses to start.
- `test_report_format` decides how `full-suite` gets real counts: the default `pytest` appends `--junitxml`; `junit` passes this run's dedicated report path to the project command through the `COMPASS_TEST_REPORT` environment variable.
- `allowed_skips` lists test names the project allows skipping, using `classname.name` from the JUnit report, with shell-style wildcards (for example `test_login*`); parameterized tests can be covered by a single wildcard. `full-suite` only records tests that are skipped in the report and match the list; skips outside the list still make `ship` refuse and name the test. When this key is not written, behavior is as before: any skip is rejected; writing `*` allows all skips, so only write that when you clearly know the consequences.

### Ticket selection keys (`agy-task.py next`)

`next` is a read-only command: it makes one GitHub query only, and does not write the progress board, write the ticket cache, change labels, or post comments. The keys below control its behavior; missing keys use defaults, and a bad value reports `Refusal:` with the key name.

| Key | Type | When undeclared | Effect |
|---|---|---|---|
| `issue_workflow_enabled` | boolean | on when there is a GitHub `origin`, off otherwise | when explicitly `false`, `next` does not read GitHub and directly prints "manual mode" and exits 0 |
| `milestone_order` | non-empty list of strings | empty list | milestone order, earlier is higher priority; ones not in the list go last |
| `priority_labels` | non-empty list of strings | `["P0", "P1", "P2", "P3"]` | priority labels, earlier is higher priority; tickets without these labels go last |
| `state_labels` | table mapping names to non-empty strings | `{ in_progress = "进行中", needs_decision = "等你拍板", triage = "待分诊" }` (in progress / waiting for your decision / awaiting triage) | ticket state labels; a partial set of keys merges with the defaults, and unknown keys report an error |
| `next_skip_labels` | non-empty list of strings | empty list | tickets bearing any of these labels are also not listed |
| `parallel_patrol` | boolean | `true` | background patrol (`agy-task.py patrol`); results are written only to `patrol.json` and the run log, and no longer wake the waiter |

`next` looks only at the GitHub repository that the current directory's `origin` points to; when it is not a GitHub project, it likewise prints "manual mode" and exits 0. Tickets blocked by unclosed tickets, already closed tickets, and tickets carrying any `state_labels` state label are not listed; tickets bearing any label in `next_skip_labels` are not listed either. Phases are determined only by milestones, not by same-named labels.

When `parallel_patrol` is `false`, `agy-task.py patrol` is skipped outright and writes no result file; not writing it means on. Patrol results are recorded only in `patrol.json`, and the waiter does not exit or wake because of patrol results. This patrol applies only to GitHub projects with issue workflow enabled.

## Minimal examples by feature

Each block below covers only one kind of feature and uses top-level `.coding-compass.toml` syntax; when putting it in `pyproject.toml`, put regular keys under `[tool.coding-compass]` and change `[[self_checks]]` to `[[tool.coding-compass.self_checks]]`. Replace every `<...>` with the project's own real value, and delete unused blocks entirely.

**Verification directory and review supplement rules**. Prerequisite: `verify_dir` points to a verification directory that really exists in the repository; every file listed in `review_rules` must already be in the repository, and if one is missing the whole review is refused.

```toml
verify_dir = "<in-repo verification directory>"
review_rules = ["<existing in-repo review rule file>"]
```

**Project preflight**. Prerequisite: the command is provided by the project itself, and the tools it needs are already installed on this machine; if undeclared, do no preflight and do not write someone else's environment check.

```toml
preflight_command = "<the project's own preflight command>"
```

**Read-only directories and high-risk paths**. Prerequisite: read-only directories are absolute paths outside the repository; high-risk paths are relative paths inside the repository, with directories ending in `/`.

```toml
read_only_dirs = ["<absolute directory outside the repo>"]
high_risk_paths = ["<in-repo relative directory>/", "<in-repo relative file>"]
```

**Full test (pytest project)**. Prerequisite: the command is the project's own pytest command, and the project really uses pytest.

```toml
test_command = "<the project's own pytest command>"
test_report_format = "pytest"
```

**Full test (other frameworks)**. Prerequisite: the project command must write the JUnit report to the file in `$COMPASS_TEST_REPORT`, and quote the variable so paths with spaces do not break.

```toml
# The command must write JUnit to the quoted "$COMPASS_TEST_REPORT"
test_command = "<the project's own test command>"
test_report_format = "junit"
```

**Self-checks and repair thresholds**. Prerequisite: write self-checks as "changing these files means you must run that command"; override default thresholds based on the project's own test duration and change size.

```toml
long_test_seconds = <seconds>
src_net_warn_lines = <line count>
test_time_warn_ratio = <decimal between 0.5 and 1>
path_prefixes = { src = ["<source directory>/"], tests = ["<test directory>/"], tools = ["<tool directory>/"] }
test_command_patterns = ["<test command keyword>"]

[[self_checks]]
name = "<check name>"
paths = ["<trigger path>"]
command = "<check command>"
```

## Node / JUnit reports

`test_report_format` accepts only `pytest` and `junit`; no runner plugins are added. When undeclared, it is `pytest`: `full-suite` appends `--junitxml` after the project command. When `test_report_format = "junit"` is declared, `full-suite` picks an absolute path dedicated to this run's report and passes it to the project command through the `COMPASS_TEST_REPORT` environment variable; the project command writes the tool's report to that path itself, and the project command decides where the argument goes. Using the old `full-suite --cmd "...pytest..."` directly without declaring the format still takes the old path of appending `--junitxml`.

## How high risk is determined

High risk is about real consequences: changing critical business data, changing irreversible external state, risking data loss, or touching permissions or security. People state business consequences in the brief and in `--risk`; the machine only adds a bump when `high_risk_paths` matches, and does not guess business consequences from file extensions.

Path matching uses `/`: a file declaration matches the whole path exactly; a directory ending in `/` matches by full directory prefix. Absolute paths, `..`, empty strings, wildcards, and references pointing outside the repository are forbidden. On a hit, `low`/`medium` is promoted to `high`, `high` stays, and `structural` remains structural review and is not downgraded.

## Details for AI

- Single reading entry point: `skills/coding-compass/scripts/agy_task/compass_config.py`'s `load_compass_config_value(repo_path, key, *, commit_sha=None) -> (value, source, error)`.
- Repair guard consumer: `skills/coding-compass/scripts/agy_task/repair_guard.py`'s `load_repair_enforcement_config(cwd=None)`. Without `cwd` it returns only the default configuration; only when given a project directory does it read project overrides.
- The reader only locates, reads files, decodes TOML, and takes keys. `verify_dir`, `self_checks`, repair threshold keys, and so on each validate their own values and do not parse TOML again themselves.
- The package check's `[tool.python-package-development]` is a separate protocol and is not merged into this entry point.
- The fixed reference for reader behavior is in `skills/coding-compass/tests/fixtures/project_compat/config-baseline.json`. Current behavior: `long_test_seconds = 17` in a standalone file reads as `17` from both general reading and the repair entry point; the `120` in `agents.json` is only the default when the project does not declare the key.
