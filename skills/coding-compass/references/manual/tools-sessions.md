# Tool Calls and Session Operations Manual

This manual covers "how exactly to type commands and configure the environment": permissions for each execution channel, key lookup, temp directories, review and ticket commands, reading results, hook installation, auto-commit, stats, and progress board commands. Read it on demand only when preparing a dispatch, hand-assembling review commands, resuming sessions, troubleshooting hooks, or maintaining the progress board; normal compaction and resume do not reread it every time. It belongs to the on-demand reading layer and is not counted in the eight hot-layer files reread every turn; deciding when to dispatch whom and when to stop or resume still follows [backends.md](../backends.md) (channel and seat rules) and [worker-sessions.md](../worker-sessions.md) (dispatch and session flow).

## backend-setup

Read this section before using `opencode`, `zcode`, `commandcode`, `pi`, `claude`, or checking temp directory capability.

- **codex sandbox local communication limit**: The `codex` sandbox by default (without `--network`) forbids local socket communication; `a, b = socket.socketpair(); a.send(b'x')` reports `EPERM`, and TCP services on loopback addresses are also rejected. To start local services or run tests that use `TestClient` (such as Starlette or viewer interfaces), dispatch to `opencode`'s DeepSeek in default offline mode.

### opencode permissions and key pool

- **Channel run and directory**: `opencode` by default first checks `PATH` and `~/.opencode/bin/opencode`; each run writes temp config only into the run directory (`OPENCODE_CONFIG`) and leaves no files in the repository. The concurrency cap `max_parallel` is read from `agents/agents.json`. On `resume`, only when this turn's `--cwd` equals the original session directory (`run.json.session_cwd`, old records fall back to `run.json.project`) does it continue with `-s` as usual; otherwise it does not resume the original session, but starts a new OpenCode session in the new `--cwd`, and puts the previous turn's reply (truncated to a reasonable length) as "your conclusion last turn" before this turn's brief; `run.json.resume_new_sessions` records this directory change and `status` shows `resume: new-session`. This way it neither hangs nor runs the command in the wrong directory.
- To let OpenCode read read-only data directories outside the repository, use the project-configured `read_only_dirs`; for syntax and effective conditions on Linux see [project config](../project-config.md).
- **opencode minimal permission block (auto-injected into the run directory's `opencode-config.json` on every run, deleted when the run ends)**: `--auto` alone is not enough; edits must be restricted to the current worktree, and dangerous commands, out-of-bounds writes, and unauthorized network access must be denied (with `spawn --network`, open `webfetch` and `curl`/`wget`):

```json
{
  "permission": {
    "edit": {
      "*": "allow",
      "/*": "deny",
      "/**": "deny",
      "../*": "deny",
      "../**": "deny",
      "<worktree>/*": "allow",
      "<worktree>/**": "allow"
    },
    "bash": {
      "*": "allow",
      "git commit*": "deny", "*git commit*": "deny",
      "git push*": "deny", "*git push*": "deny",
      "git reset --hard*": "deny", "*git reset --hard*": "deny",
      "git clean*": "deny", "*git clean*": "deny",
      "git add*": "deny", "*git add*": "deny",
      "git branch -D*": "deny", "*git branch -D*": "deny",
      "git checkout -- *": "deny", "*git checkout -- *": "deny",
      "gh pr merge*": "deny", "*gh pr merge*": "deny",
      "sudo *": "deny", "*sudo *": "deny",
      "rm -rf /*": "deny", "*rm -rf /*": "deny",
      "rm -rf ~*": "deny", "*rm -rf ~*": "deny",
      "rm -rf ..*": "deny", "*rm -rf ..*": "deny",
      "rm -rf <worktree>/*": "allow", "rm -rf <worktree>/**": "allow",
      "curl*": "deny", "*curl*": "deny",
      "wget*": "deny", "*wget*": "deny"
    },
    "webfetch": "deny",
    "external_directory": {
      "*": "deny",
      "<Temp dir>/*": "allow",
      "<Temp dir>/**": "allow"
    }
  }
}
```

- **Key pool lookup and account-add red line**: The key directory is `~/.config/opencode/keys/` (keys for multiple accounts stored in separate files and rotated by status), managed by the external `odkey` tool (a command-line program that manages key files outside the repository, including `odkey_add`, `odkey_status`, `odkey_use`, `odkey_next`, and its own test `test_odkey.py`). When starting `opencode`, compass looks up `odkey` in a fixed order: ① the command given by the environment variable `ODKEY_BIN` (an empty value counts as absent); ② `odkey` in `PATH`; ③ the legacy desktop path `~/.local/bin/odkey`, used only if that file exists and is executable — this item has no corresponding local config key, so do not expect a config change to relocate it on another machine. If none of the three is found, no key is injected and `opencode`'s own config takes over (for example the `relay` channel and `MY_API_KEY` environment variable configured in `~/.config/opencode/opencode.json`). The user adds a new account by running `odkey_add <name>` in their own terminal and pasting (input is not echoed); **the supervisor is forbidden to ask the user to send keys in chat, and forbidden to print, copy, or commit any `.key` file content.**
- **Checking status and picking an account**: `odkey_status` checks for free whether a key is valid; `odkey_status --probe` sends one minimal real request per key to see whether it connects and shows the consumed tokens, costs quota, and is used only when a real check is needed. Each `opencode` worker picks the "least recently used" non-cooling key at startup, and concurrent workers naturally spread across accounts; the temp config writes only key paths, never key plaintext.
- **Cooling and error calibration**: Default cooling is 5 hours for exhausted quota and 24 hours for an invalid key, recovering automatically on expiry; a 429 concurrency-limit error containing `concurrency` counts as "busy", with no cooling and no account switch; `odkey add <name> --force` replacing the key clears the old cooling.
  - 402 quota exhausted: `APIError (402): [code=insufficient_balance] Coding Plan quota is exhausted ... Coding Plan quota resets at <ISO time>`. When the reset time can be read, cool until that time (round up to the hour, at least 1 hour); only when it cannot be read use the default 5 hours.
  - 400 content rejection: `APIError (400): [code=upstream_error] The request could not be completed.` is the relay service rejecting by request content; switching keys, opening a new session, or compacting context cannot bypass it; no cooling is marked, no key is switched, and it does not enter the quota fallback chain. The run ends directly with "relay service rejected by content" and writes the last command in the error, so the supervisor can locate and modify the triggering text. Related keywords are collected at the top of `skills/coding-compass/scripts/agy_task/backends/opencode.py` and in `odkey`.
  - Known limit: when all keys are cooling, a new task's first turn still reads the cooled key pointed to by the symlink and wastes one run, then falls back to the backup channel; `--group review` does not auto-fallback when all keys are cooling (constrained by `formal_reviewer_fixed`).

### zcode channel installation and switching

`zcode` is a DeepSeek execution backend parallel to `opencode` that can be switched to. Its registered model name is `ds-flash-eco`, and the provider config maps it to upstream `deepseek-v4.1-flash-eco`; reasoning effort maps low→low, medium→high, high→high, xhigh→max, max→max to ZCode's `reasoningLevel`, and invalid tiers are rejected before startup.

- **Installation**: Fixed at `~/.local/share/compass/zcode/<tag>-<short commit>/`, containing standalone Node 24.14.0 and the built `dist/zcode.cjs`; the `current` symlink points to the version in use, and the launcher reads only `current`, giving one line of install guidance if it is missing. Build according to the official quickstart:
  ```sh
  VER=~/.local/share/compass/zcode/v4.0.0-a4b4445
  BUILD=/tmp/zcode-build
  mkdir -p "$BUILD/node"
  cd "$BUILD"
  curl -fsSLO https://nodejs.org/dist/v24.14.0/node-v24.14.0-linux-x64.tar.xz
  tar -xf node-v24.14.0-linux-x64.tar.xz -C "$BUILD/node" --strip-components=1
  export HOME="$BUILD" PATH="$BUILD/node/bin:$PATH"
  npm install -g pnpm@10.33.2 --prefix "$BUILD/node"
  git clone --branch v4.0.0 --depth 1 https://github.com/zai-org/ZCode.git "$BUILD/src"
  cd "$BUILD/src"
  pnpm install --frozen-lockfile
  pnpm --filter @zcode/cli... build
  mkdir -p "$VER"
  cp -R apps/zcode-cli/packages/cli/dist "$VER/dist"
  mv "$BUILD/node" "$VER/node"
  ln -sfn "$(basename "$VER")" "$(dirname "$VER")/current"
  ```
- **Auto-update**: Each round's maintenance (`preflight --round`) updates automatically and keeps the old version on failure. It only recognizes release tags `vX.Y.Z`, compiles per the steps above only when newer than current, and atomically switches `current` after installing into a new directory; on build or self-check failure it keeps the old version and sends a notification, retaining only current and the previous version. If never installed, it does not auto first-install; offline it prints one line and skips, without affecting other tools' upgrades and smoke tests. During compilation, third-party install scripts run with the full environment, with the same risk as a manual install. When `ZCODE_BIN` or `ZCODE_INSTALL_DIR` fixes a version, auto-update is skipped.
- **Switching**: In the local `~/.config/compass/local.json`, point the role at `zcode/ds-flash-eco`, e.g. `"roles": {"worker": "zcode/ds-flash-eco"}`; or dispatch explicitly with `--agent zcode --model ds-flash-eco --task-role <role>`. Existing roles and fallback chains stay unchanged by default; without switching, it stays the original `opencode`.
- **Run mode**: Before each round starts, it gets `key_file` from `odkey pick --json`, writes the key into `$XDG_RUNTIME_DIR/compass-zcode/<short hash of runs_dir>/<run-id>/provider_config.json` (directory 0700, file created 0600); the sandbox first covers the entire key root with `--tmpfs`, then bind-mounts back only the current run's own directory read-only; after each round's child process exits, it deletes this round's key in `finally`. Isolated HOME and ZCode data directories are stored separately in `$XDG_RUNTIME_DIR/compass-zcode-state/<run-id hash>/` and kept across resume. Key directories left when the host was forcibly killed are cleaned up by the next zcode startup with the same `runs_dir` or the corresponding `stop`, touching only runs no longer running and never other `runs_dir` directories.
- **Sandbox**: Requires `bwrap`; if missing, refuse startup with one line of reason. It covers the whole machine with `--ro-bind / /`, then `--tmpfs` over real HOME and `/tmp`, then bind-mounts back as needed the worktree (read-only roles do not mount writable), the assigned `run.json.temp_dir`, the isolated HOME and ZCode data directories, the fixed install directory, and the `odkey` key directory; the worktree's `.git`, the Git common directory, and the repository's `read_only_dirs` are layered read-only. It also adds `--unshare-pid`, `--die-with-parent`, `--new-session`; timeout or `stop` kills bwrap and collects the whole process tree.
- **Extra read-only directories**: `spawn --read-dir <dir>` (repeatable, effective only for zcode) bind-mounts the named directory read-only together with the repository's `read_only_dirs`; resume reuses `run.json.read_dirs`. A named HOME subdirectory is readable but not writable; unnamed HOME content is still covered by `--tmpfs`. HOME itself or its parent (including `/`), the ZCode key root and its parents and interior, and nonexistent paths all exit 2 before dispatch. Multiple read-dirs containing each other or being identical, or a named directory inside the working directory, are also rejected.
- **Resume**: Pass `--resume` with the saved `conversation_id`; the original working directory must be used. When `resume --cwd` differs from the original directory, exit 2 before writing the new turn. Startup is rejected when `run.json.temp_dir` falls inside the worktree (including being equal to the worktree).
- **Protocol terminal state**: stream-json counts as success only when the exit code is 0, there is exactly one trailing `result` with no other events after it, `sessionId` matches the main session and the requested resume session, `response` is non-empty, and there is no main-session `turn.failed`; non-zero exit code, missing `result` or empty `response`, `turn.completed` with `resultType=error`, `turn.failed` that cannot be proven to belong to a sub-session (including having no `sessionId`), and resuming a mismatched session are all judged ERROR, do not write back the session ID, and are not upgraded to SUCCESS by success normalization.
- **Known limits**: ZCode shares the host network, so `curl` and web fetch are no longer blocked by permissions; keys are handled only by the launcher as above, and when a worker actively prints a key to output the launcher does not intercept it (`opencode` is the same). ZCode has no path-level permissions; directory boundaries rely entirely on bwrap. Residual key cleanup relies on `XDG_RUNTIME_DIR` at cleanup time; when creation and cleanup environments differ, the old root is cleaned only on the next startup in the same environment or `stop`.

### commandcode and pi channel details

- **`commandcode` fallback**: The channel hard cap is 8, with a daily max of 6 dispatched leaving 2 slots for supplementary dispatches. `agy-task` writes and restores `.commandcode/settings.local.json` in the working directory, and only one `commandcode` can run in the same directory at a time (for parallel runs each must open its own read-only `git worktree add --detach`). Formal review recognizes seats by the activity snapshot `evidence_identities` (`review_identity`); a backup seat with a different `review_identity` from `opencode` does not count as a formal seat `PASS`.
- **`pi` channel**: Roles, strong seat eligibility, and local overrides are handled per [models and backends](../backends.md), sharing the same purpose-resolution rules with other channels.

### Claude Code channel and sandbox permissions

- **Execution entry**: `agy-task` runs Claude Code seats through the local `claude` command (`~/.local/bin/claude`, non-interactive `-p` mode); `spawn`, `resume`, `status`, `wait`, `receipt`, `stop`, `dismiss`, receipt format, repair clock, and run records are the same as other channels. Writer changes are committed uniformly by `agy-task` after the turn ends; the three read-only seat types — review, roundtable, and investigation — cannot write even the worktree.
- **Linux sandbox dependencies**: `bubblewrap` and `socat` must be installed before use (`sudo apt-get install -y bubblewrap socat`); if either dependency is missing, startup errors out immediately (stderr contains `sandbox required but unavailable ... socat not installed`) and does not continue without a sandbox.
- **Two-layer permission boundary**: Constrained jointly by Claude Code's built-in OS sandbox and the permission rules written into the run directory's `claude-settings.json` each run:
  - Sandbox Bash allows writing in only three places: ① the worktree (except read-only seats); ② this seat's temp directory (taken in order from the brief's `Temp dir:` line, `run.json.temp_dir`, or else creating `<system temp dir>/compass/<ticket or _unlinked>/<run-id>/`; the whole `/tmp` is not opened); ③ the receipt directory explicitly named in the brief; plus the `uv` cache directory `<system temp dir>/coding-compass-uv-cache`.
  - Roundtable round 2 reads only the round 1 answer directory and cannot write; `~/.agent-runs` is not in the writable scope.
  - The Claude worker's write-denial scope is fixed by backend code: the `/data` root (built-in default for the old data layout, not equal to project config), `.git` in the worktree, and the real Git directories found by `git rev-parse --git-common-dir` and `--git-dir` (a linked worktree's `.git` is only a pointer; the real directories are the main repository's `.git` and `.git/worktrees/<name>`). Local config `hooks.frozen_paths` is **not** automatically added to this deny list; that key is currently consumed only by the user-level `guard` hook ([user_hooks/guard.py](../../user_hooks/guard.py)), and Claude workers do not execute it (setting source is [backends/claude.py](../../scripts/agy_task/backends/claude.py)). Do not assume dispatched Claude writers get the same freeze protection just because `hooks.frozen_paths` is configured. Commits are executed uniformly by `agy-task` after the turn ends.
  - Commands such as `git commit`, `git push`, `git add`, `git reset --hard`, and `sudo` are directly denied; operations requiring human confirmation are all auto-denied without blocking and listed in the receipt warning.
  - Network access is denied by default; `spawn --network` only opens web fetch and search tools, and Bash inside the sandbox still cannot reach the external network.
  - User `~/.claude/settings.json` is not read; only project `.claude` settings are read; `resume --allow-dir` has no effect on Claude seats.

### Temp directory capability comparison table

`spawn` recognizes only the value on the same line as `Temp dir:` (for per-rule judgment see [backends.md](../backends.md)):

| Backend | Windows writable temp directory | Linux writable temp directory |
|---|---|---|
| Codex | `%TEMP%/compass/<owner>-<repo>-<N>/<run-id>/` | `$TMPDIR/compass/<owner>-<repo>-<N>/<run-id>/` (`/tmp/work/...` when unset) |
| agy | `%TEMP%/compass/<owner>-<repo>-<N>/<run-id>/` | Same as Codex |
| opencode | `%TEMP%/compass/<owner>-<repo>-<N>/<run-id>/` | Same as Codex |
| zcode | Not verified on Windows | Same as Codex; resume always reuses the saved `run.json.temp_dir`, and the brief cannot change the mount directory |
| claude | Not verified on Windows | Same as Codex; on `resume` if the brief has no `Temp dir:` line it reuses `run.json.temp_dir` |
| pi | No temp directory; append `Temp dir: none. Do not create scratch files or temporary scripts; write any file you need inside the worktree at a path named in the brief.`; needed files are written only into the worktree path named in the brief | Same as Windows |

Things the `codex`, `opencode`, and `claude` sandboxes all cannot do (installing dependencies online, `git worktree add`, starting another `bwrap`, UDP sockets, systemd session bus) are listed separately in the [sandbox limits list](../sandbox-limits.md); when dispatching writers for these backends, the brief automatically attaches it and requires checks that must run on the host to be written as scripts under `Temp dir:` and handed back.

## session-commands

Read this section when hand-assembling dispatch review commands, creating new tickets, sending mid-run `send`, reading `receipt`, running `roundtable`, or troubleshooting `user_hooks`.

- **No-output notice (`wait` / `status`)**: When a run exceeds 5 minutes with no `stream.ndjson` output, `wait` (including non-`--watch`) and `status` write one line to stderr: `[<id>] suspected stuck: <N> minutes without output`, without polluting stdout for batch parsing. It is a notice only; exit code and terminal state are unchanged, and the process is not killed automatically.

### Pre-dispatch composite validation and temp directory probe

Pre-writer checks look only at what the project explicitly declares and do not guess the tech stack: only when the project writes `preflight_command` in its config does the writer group run it before startup; read-only groups and resume (`resume`) do not run it. Without a declaration, no environment probe is done (key definitions see [project config](../project-config.md)).

- **`tests/test_spawn_checks.py` composite behavior**:

| Composite input | Result | Corresponding test |
|---|---|---|
| Brief, project-declared preflight command, and quota all fail together | List all at once, reject with exit code 2 | `test_spawn_collects_brief_preflight_and_quota_failures` |
| Quota probe exception or format error while the brief has an error | Warn that the probe failed, still aggregate brief errors and reject | `test_malformed_quota_warns_and_other_cli_errors_are_collected` |
| Standard header has no directory line | `pi` only appends the no-temp-directory note; other backends append one directory line and preference note | `test_standard_header_gets_exactly_one_backend_temp_assignment` |
| Read-only task declares `preflight_command` | Skip preflight, do not reject because of it | `test_read_only_groups_skip_declared_preflight` |
| Declared preflight command times out | Record warning and continue startup | `test_spawn_continues_after_declared_preflight_timeout` |

- **`NUMBA_CACHE_DIR` probe**: Only do this step when the project really uses Numba (a Python acceleration library). Backends with a temp directory should set `NUMBA_CACHE_DIR=<Temp dir>/numba-cache` in the sandbox shim or worker environment before the smoke test (`<Temp dir>` is the `Temp dir:` assigned by `spawn`), create the directory and write then delete a probe file to confirm it is writable, and confirm the variable is passed to the test process; `pi` does not perform this probe. An unwritable cache or a denied process pool is listed separately as an environment failure, and the receipt writes `partial`, code check results, and unfinished validation, rather than calling the code `BLOCKED`.

### Complete command examples for manual review dispatch and re-review

The complete commands for formal seats, queries, and re-reviews are written in full only in [formal review commands](verification-details.md); read that section first to prepare this session's parameters. If any strong seat ends with `ERROR` or `TIMEOUT` (including quota failure), supplement only the failed seats in `roles.seat_fallbacks` order, keeping successful seat results, without waiting for other strong seats to fail. Below is only a complete example of cross-model seat replacement, continuing the medium-risk 3-seat scenario, here replacing the Sol final review seat (`3/3`); actual `k/m` follows the seat order and total seat count in the activity snapshot, replace all `<...>`, the activity ID must equal the original activity, and a new session cannot be created to replace a failed seat.

```bash
# Seat replacement (a different model/tool takes the original seat, reuses the original k without increasing m, must include --replaces-seat and be permitted by the activity snapshot's release rules; when a same-model ERROR cannot resume, directly open a new run with the same k and same model, without passing --replaces-seat)
python3 skills/coding-compass/scripts/agy-task.py spawn --id manual-swap --brief <absolute path to review brief> --cwd <absolute path to clean worktree> --runs-dir <absolute path to run records root> --why "original seat unavailable, replacing with Sol final review seat" --ticket owner/repo#901 --title "model config review" --group review --review 3/3 --review-risk medium --review-activity <original activity ID> --task-role reviewer --agent <swap-agent> --model <swap-model> --replaces-seat <orig-agent>/<orig-model>

```

A re-review brief's `## Current state` must have a separate line `HEAD: <sha>` (7–40 hex): if the review group is inconsistent it exits 2; a missing line or wrong format only reminds you to add it; the writer group only warns when the line is present and inconsistent, and `Baseline` is only the comparison baseline.

### Creating a new ticket (`--new-ticket` / `--spec`)

- Use `--new-ticket "<title>" --ticket-body <body file> --spec owner/repo#N` instead of `--ticket`. When the project enables `require_milestone`, you must also add `--milestone "<milestone name>"`; if there is no suitable milestone, first add a roadmap stage; missing this parameter exits 2. The ticket body is written separately by `roles.pr_writer` per [human-speak](../../../human-speak/SKILL.md) and placed in the file given by `--ticket-body`, no longer copied from the brief; missing body rejects dispatch. The body cannot be empty, and before `## Details for AI` there must be human-readable body text; start with what people should see; code words in backticks, file paths, and command lines go only in the final `## Details for AI`. A mermaid flowchart may be placed in the human-readable part at the start; paths and backticks inside diagrams are also checked, commands in nodes are not checked (commands go in the checklist); other code blocks go only at the end. The same check function blocks these contents in the beginning before publishing. The ticket is created only after all dispatch checks pass.
- An explicit `Parent: #N` goes before the copied body, so other specs mentioned in it are not parsed as the parent ticket first; add the `ready-for-agent` label, then attach it to the spec's sub-issue with `gh api`. When body material is missing, explicitly mark it as to be filled in, do not invent it.
- When `--spec` is not passed, use the current supervisor session's known spec; if still not found, warn and reject creation with exit code 2. If `gh` is unavailable or creation fails, exit without starting the worker; if the ticket is created but the sub-issue API fails, print the ticket number and association-failure warning, keep the body's Parent reference and continue dispatch, to avoid retrying and creating a duplicate ticket.

### Adding mid-run instructions with `send` and the `steer/` mechanism

- Command: `agy-task.py send --id <id> (--message <file> | --text <str>) --why "<reason>" [--mode interrupt|queue]` (`--message` is read as UTF-8 without BOM, default `--mode interrupt`).
- Only supported for running `agy` tasks whose scheduler process is alive; non-`agy`, already terminal, nonexistent run, or dead scheduler process all rejected with exit code 2 and a hint to use `resume`. When writing a message, if the run just became terminal and the file still exists, the message is deleted and exit code 2 hints to use `resume` (already taken by the runner counts as success).
- `interrupt` sends `SIGINT` to the current turn's independent child process group (if in the same group as the scheduler process or the process group number cannot be obtained, only the worker pid) so the turn wraps up quickly before the next turn; available only on Linux/macOS, Windows supports only `--mode queue`.
- Persistence and consumption: each `send` writes `<run_dir>/steer/<time_ns>-<pid>-<seq>.md`; when the next turn consumes it, it claims the file by atomic move then sends by filename order concatenated with blank lines; `wait` first recursively checks `steer/` (including claimed pending-start staging) before scanning turn directories, and as long as any `.md` remains and the scheduler process is alive it does not consider the run finished.

### `receipt`, `stdin` transfer, and `roundtable` details

- **Reading results (`agy-task.py receipt --id <id>`)**: `--response` shows the full text (UTF-8 output; when full text exists it prints a complete command that can be copied directly, with a `--runs-dir` reference). Results are read from the latest turn's `turns/<n>/result.json`: after reading a terminal result it atomically writes `receipt_read.json` marking this turn as read, and `worktree gc` and wait programs no longer treat it as unread (in-progress state does not write the read marker); when the latest turn has not written a result yet, it exits 1 stating in progress or interrupted and does not write the read marker, and does not substitute the previous turn's top-level copy; only old runs with no `turns/` at all read the top-level `result.json`. A corrupt result or nonexistent run likewise exits 1; terminal ERROR or BLOCKED with empty receipt and reply, with or without `--response`, prints the status, `error`, and `error_details` fields and the stderr tail, still writes the read marker, keeps exit code 1, and attaches the current Python and `agy-task.py` absolute paths plus a copyable dismiss command with `--runs-dir`; other states with an empty reply still exit 1, giving the reason and path without printing an empty success body. `receipt` also scans the system temp directory root for out-of-bounds entries newly appeared during this run, named with or containing the run id (excluding managed `compass/`), and prints a reminder to stderr when found; runs with tickets also write back to the board, and print the current `next_step` and a copyable `board.py set` command.
- **Reading results (`receipt`)**: First run `agy-task.py receipt --id <id>` to see five fields; only when fields conflict add `--response` to read the full text; if the same command call fails twice in a row, stop and use another approach or investigate ([SKILL.md](../../SKILL.md)).
  - When the brief requires a receipt, dispatch stores this requirement in `run.json.receipt_required`, carried on every later turn. For old runs without this field, first judge from the first turn's brief (first read `turns/001/brief.md`, then the old-version root `brief.md`); do not skip checking the receipt just because the resume brief of this turn did not re-post the requirement.
  - A normal ending reply that requires a receipt, if empty or lacking a valid conclusion line, is marked `PARTIAL` for each turn (exit code `6`, not counted as success); without a heading, the conclusion line must come after the last fence marker line, start with `- `, and have a value in the vocabulary. Startup failure, timeout, or needing authorization keeps its state and is not changed to `PARTIAL` due to a missing receipt; `partial` / `blocked` in a full receipt are recorded as `BLOCKED` per existing rules and must not be confused with a missing receipt.
- **Concurrency timeline (`timeline`)**: `agy-task.py timeline --session <session ID> [--since ISO] [--min-minutes 10] [--format text|json] [--runs-dir DIR]` read-only summarizes this supervisor session's run turns matching `parent_session_id`, computes the concurrent count by `[started_at, ended_at]`, and lists periods lasting ≥ `--min-minutes` with only 0 or 1 worker (including run IDs at that time); running turns are recorded as ending now per existing interruption judgment, and bad or missing-field records are skipped and counted at the end. If no session runs are found, exit 1 with explanation; choosing `json` returns structured results.
- **stdin transfer**: Codex new sessions and explicit `resume` read the full UTF-8 body from stdin via `-` until EOF, not placed in command-line arguments; each failover startup reopens input and passes the continuation or handoff prompt generated for that attempt, without concatenating the old body back; transfer failure reports an explicit error and does not create a new session because of it. `agy` and `opencode` also automatically switch to stdin when the body exceeds 32KB (`agy` uses `--input-format stream-json`, `opencode` omits the positional argument and reads stdin), avoiding command-line length limits (`E2BIG`). Archival conventions see [run-folder-contract.md](../run-folder-contract.md).
- **codex channel selection (`--codex-channel`)**: `spawn` and `resume` can use `--codex-channel auto|official|relay` to specify whether this turn uses an official account or an API relay, with the model unchanged. When omitted, first take the top-level `codex_channel` from local config (default `auto`; a bad value exits 2 as a local config field error), then choose the channel by value: `auto` keeps the original official-first then relay on failure; `relay` skips official and directly picks a relay from the existing relay list and per-tier quota, switching to the next relay when one's quota or rate-limit fails, and reporting an error exit only when all are unavailable, never secretly going official; on resume, if the previous turn was on a relay, it first reserves a slot per the relay list and quota and resumes the original session on the same relay; if the original relay is not in the list or no slot can be reserved, treat it as unresumable and open a new relay session with handoff, reporting an explicit error only if no relay can be reserved at all; resuming an official session while switching to relay and the original session cannot resume also opens a new relay session with handoff; `official` runs only when the failover service is available — `CODEX_FAILOVER=0` or service initialization failure exits with one line of reason, neither launching official directly nor starting a relay; the official codex command explicitly writes `model_provider=openai` and does not fall to relay. Each turn counts one overall deadline from the start, including time waiting for relay slot locks; each later child process startup uses only the remaining time, ending as timeout without starting another if insufficient. The option is valid only for `codex`; passing it to other tools exits 2 with reason. The chosen value is written to `run.json.codex_channel`; `resume` without the option prefers the previous turn's record, and if the record has no channel takes local config; passing it overrides. When `spawn` and `resume` are without `--timeout`, a line warning is printed to stderr reminding to add it.
- **Network access and roundtable (`roundtable`)**: `spawn --network` keeps sandbox limits and only opens network; `resume` automatically carries it over, and run records and `receipt` show the toggle state. `roundtable` opens network for every seat by default, automatically opening network in `codex` and `opencode` sandboxes (`--network` is kept for compatibility and no longer required), while other backends keep their own default network capability; round 2 first persists round 1's valid answers to `_roundtables/<id>/r1/position-*.md`, and the brief passes only the file path list and marks failed or absent seats (does not inline full text; the `opencode` sandbox automatically allows that directory read-only). `answers.md` and `roundtable.json` record requested and observed values by seat/round; after writing the summary, write `receipt_read.json` for each seat of this roundtable marking them read, without touching other runs. Uniformly parse records with `run_history.parse_tool_steps_from_stream`: explicit fetch errors are recorded as `failed`; when the public parser does not return a verifiable fetch body it is recorded as `not_verified`, not producing `succeeded`; exit code, model claim, title, or URL cannot prove fetch success, and generic shell/browser actions are not guessed from strings; parse exceptions affect only that seat with a reason attached. If any seat directory for the same roundtable ID already exists, refuse startup before creating files (default ID has a random suffix; later rounds of the same discussion using `rN` directories do not count as duplicate); if rejected at startup, the answer file states the reason. Web fetch uses Python `urllib.request`, not `curl.exe` (Windows schannel may report `SEC_E_NO_CREDENTIALS`); built-in search and browsers are restricted by approval and unavailable during non-interactive execution.

### User-level hooks (`user_hooks/`) and file editing details

- **Wait and alert hooks**: The wait program registered by the installer rescans run directories on each poll of the current session, including running, queued (`WAITING_QUOTA` / `DISPATCHED` / `QUEUED` etc.), and finished runs with unread receipts; after `receipt` writes `receipt_read.json` or `dismiss`, they no longer count as unread. The Stop hook, besides running or queued, also blocks finished unread receipts of this session; the unread definition and expiry time use the same set as the wait program; for how this session is deemed to have a wait attached, see [user-level hooks](../worker-sessions.md) uniformly. New config uses [local config](../local-config.md)'s `ops.state_dir`.
  - Only when an alert directory is configured and there is a `session_id` do the wait program and `reread.py` read `latest.json.open_incidents`; without configuration alerts are not checked. Read records are stored in `ops.seen_dir`, keyed by alert `key` and level: escalations wake again, downgrades do not wake.
  - Alerts not seen by this session first print `[ops-alert] <key> <tier> <summary>`, then exit 0 to wake the supervisor; unread worker receipts are reported first, alerts from the same round follow. On missing or corrupt files, wait for workers as usual.
  - After receipt and alert checks, the wait program also runs `agy-task.py patrol` periodically: if the startup result is older than 5 minutes it runs once first, then once every 30 minutes; if the default 1800-second deadline lands right on a patrol point, patrol first then exit. Patrol has its own 12-second deadline, and the wait program kills the process only at 18 seconds, leaving time for failure results to persist; the wait program only recognizes results newly written by this patrol, the patrol result itself does not wake the supervisor, and if the switch is off it does not run patrol. Writer receipts and ops alerts arriving during patrol take priority: check again after patrol ends, and if any, report them in original order first without recording a patrol notification. If the Compass script directory, session ID, or repository is not found, skip; wait behavior is unchanged; `gh` failures only mark the claimable-tickets, roadmap, in-progress-without-runner, and blocker-ticket-closed items as failed; missing board rows are checked locally and recorded as usual. Results are written to `~/.agent-runs/_plans/<session ID>/patrol.json`, reporting only claimable-ticket gaps in running implementation writers of this session, roadmap differences, and missing board rows; query failures are recorded as failures, not reported as zero difference. It also reports tickets marked "In progress" for more than 4 hours with no session running them, and tickets whose blocker ticket is closed but nobody has picked up. For unblock reminders, use GitHub native "blocked by" links; dependencies written in the body do not count.
  - When the result has new differences (compared by category plus repository ticket number), the wait program only writes the `patrol-gaps` list into the run log and `patrol-notified.json`, without exiting or waking the supervisor. Wake conditions are only when this session's worker reaches terminal state, there are unread receipts, there is an ops alert to report, or the wait times out. Previously reported differences exist per session and project in `patrol-notified.json`; the same state is reported only once, and reappears after disappearing it is reported again.
  - Stop-check composite judgment:
    | This session running/queued | This session unread | This session waiting | Result |
    |---|---|---|---|
    | None | None | Any | Allow |
    | Yes | None | None | Block, hint to attach wait first |
    | Yes | None | per-run wait, roundtable, or live watch-all | Allow |
    | None | Yes | live watch-all | Allow |
    | None | Yes | None or per-run wait | Block, hint to read receipt or write reason and mark handled |
    | Yes | Yes | live watch-all | Allow |
    | Yes | Yes (only this live roundtable's own seats) | Same roundtable process alive | Allow |
    | Yes | Yes (including unrelated unread) | Same roundtable process alive | Block, hint to handle unrelated unread |
    | Yes | Yes | per-run wait, roundtable process exited, or no matching roundtable | Block, hint to handle unread |
    | Yes | Yes | None | Block, handle unread first then attach wait last |
    - `roundtable` refers to a foreground or background roundtable command of this session currently running; it summarizes this round's seats itself and marks them read; while alive it exempts only unread seats belonging to its own event (judged by `run.json`'s roundtable group and the command's `--id`, or when there is no `--id` by still-running seats of the same group); when the roundtable exits or unread does not belong to it, it blocks as usual. `live watch-all` refers to a running `compass-watch-all` of this session, which rescans unread and covers both categories; the deadline wake is also handled by it (`agy-task.py wait` does not handle deadlines); when `stop_hook_active=true` it only warns and does not block. Runs that are read, `dismiss`ed, `STOPPED`, expired, or belonging to another session do not count as unread. In mixed states, read receipts or mark handled first, then attach wait last; attaching wait is the last step of the turn, otherwise the wait script sees existing unread and exits first.
  - The same formal review (same non-empty `review_activity_id` under the same session) and the same `batch` of runs wait as a group: if any in the group is still running, do not wake first; wake together when the whole group ends; if any seat in the group ends with `ERROR` / `TIMEOUT` / `INTERRUPTED` / `NEEDS_APPROVAL`, wake immediately. Roundtable seats are finished by the `agy-task.py roundtable` command itself: when the command ends it writes `answers.md` / `roundtable.json` summary and marks this roundtable's seats read; the supervisor reads the command output or summary, not relying on the wait script to report seat by seat; the wait program only ensures it does not wake early because one seat ended while the round is unfinished, and at the last round's wrap-up it may directly scan read state and no longer print seat by seat. When waking, for each finished run print `Conclusion`, `Criteria` (failed items first), `Not verified`, `Decision needed`, `Repair clock` together, and for review briefs print the final-line `VERDICT` as well; these fields are redacted by the same rules as `receipt`.
- **Reread hooks (`reread.py` and `after.py`)**:
  - [reread.py](../../user_hooks/reread.py) is registered as `SessionStart` (`matcher` `startup|resume|compact|clear`): `compact`/`resume` gives only the brief core card and the project's `AGENTS.md` red lines, not requiring rereading the whole set; only when files changed does it reread the whole current version and attach the full [SKILL.md](../../SKILL.md) text, the eight core rule files complete reread list, and the four most critical rules (missing files only hint the path, no error). On resume the plan injects only the last 5 non-empty lines of `Decisions`, while the open-loops list `open-loops.md` is still injected whole; the writing guidelines full text is injected only once per session per day, afterwards only a one-line reminder and the guidelines path. Timed reread defaults to every 60 minutes; local config `hooks.reread_idle_minutes` can widen the idle interval, and the environment variable takes priority (`COMPASS_REREAD_MINUTES=0` disables). Unhandled alerts of the current time are attached at the end of context (max 10, extra written as "M more", seen not written); `startup`/`clear` only inject a short reminder; JSON uses `ensure_ascii=True`, exceptions are silently allowed with exit code 0.
  - [after.py](../../user_hooks/after.py) (`PostToolUse`, `matcher` `*`) triggers A1–A3, A5–A6 for `Bash|PowerShell|Write|Edit|MultiEdit`. A7's start point and error behavior ([user-level hooks](../worker-sessions.md)) are handled by the pre-execution hook. It keeps the session marker in local `hooks.state_dir` (default `~/.claude/hooks/state/<session_id>.reread`), and on expiry updates the marker's modification time; non-regular files such as FIFOs or symlinks are treated as unavailable. On the first expiry with no content summary, the reminder attaches a parallel patrol; when system disk usage exceeds 70% it also suggests running `agy-task.py disk-check`.
  - To disable: delete the `reread.py` entry from `~/.claude/settings.json`'s `hooks.SessionStart` to stop startup/compaction reread; set `COMPASS_REREAD_MINUTES=0` to disable A7.

### Installing and upgrading user hooks

`user_hooks/install.py` is the only install entry for these user-level Claude Code hooks: it copies `guard.py`, `after.py`, `permission.py`, `write_checks.py`, `reread.py`, and their dependency `platform_ops.py` etc. to `~/.claude/hooks`, copies the two shell wait scripts (source is in `user_hooks/`) to `~/.local/bin` (POSIX only), and registers hooks in `~/.claude/settings.json` plus writes environment variables disabling editors/pagers and exposing credential hints. It backs up any file as `<name>.bak-<timestamp>` before overwriting; rerunning the same config does not register another set of hooks and is idempotent. The three cases below apply in order.

1. **Fresh install** (this machine has no `~/.config/compass/local.json` and no old hook scripts):

```bash
python3 skills/coding-compass/user_hooks/install.py --home "$HOME"
```

On Windows replace `python3` with `python`. The installer writes an empty config `local.json` plus a compatibility snapshot at install time `legacy-local.json`; in the empty config `hooks.frozen_paths` and `hooks.supervisor_code_roots` are both empty lists, meaning these optional protections are disabled by default. After install, rerunning the same command only outputs `already up to date`.

2. **Existing valid main config** (`~/.config/compass/local.json` exists and passes validation):

Still run the command above; **do not pass** `--legacy-input`. The installer first validates that the existing `local.json`'s `schema_version` is integer `1`, then keeps its values as-is, updating only hook files and `settings.json`; even if old hook scripts remain on the machine, no migration input is needed.

Migrated old machines also need to check `hooks`: when `frozen_paths` is missing, add the original frozen directory list; to explicitly disable, write `[]`; otherwise guard treats it as a field error and refuses writes while allowing reads only. To keep the old source reminder, also add the original source root to `supervisor_code_roots`; missing key or empty list does not remind, and the installer does not automatically restore old paths.

3. **Old hook migration** (`~/.claude/hooks` already has old copied scripts, but no usable `local.json`):

When the installer detects old hooks, if there is neither a validatable `local.json` nor `--legacy-input`, it rejects with exit code 1, to avoid silently discarding an old machine's private settings. The migration input is a complete local config JSON, requiring at least `schema_version`, `hooks.frozen_paths` (list of strings, each element non-empty; write an empty list `[]` to explicitly disable freeze protection), and `ops.state_dir` (non-empty absolute path or `~/` path to the old alert state directory). Write it to a file, for example:

```json
{
  "schema_version": 1,
  "hooks": {
    "frozen_paths": ["/your/frozen-data-root", "~/another/protected-dir"],
    "supervisor_code_roots": []
  },
  "ops": {"state_dir": "~/old-alert-state-dir"}
}
```

Then run:

```bash
python3 skills/coding-compass/user_hooks/install.py --home "$HOME" --legacy-input /path/to/legacy-local-values.json
```

There are only three required fields: `schema_version` must be integer `1`; the key `hooks.frozen_paths` must exist and its value must be a list of strings (each element non-empty, empty list meaning explicitly disabled); when old hooks exist, `ops.state_dir` is also required (counts whether written in migration input or already present in existing `local.json`). Other top-level sections may be omitted, but if present must be objects. The installer merges migration input with existing `local.json`: existing values take priority, missing keys are filled from migration input; lists are not mixed, only adopted whole. After the merge passes runtime read validation, it writes the compatibility snapshot and `local.json`, then replaces hooks. No config values are printed throughout.

- **File editing and sandbox memory limit**: Use the file editing tool for multiline changes, backslashes, non-ASCII, or regex content; for patch scripts write the file first then run, keep shell commands on a single line; for `gh` writing Chinese titles or bodies, call from Python `subprocess` or use `--body-file` to read a UTF-8 file, do not pass Chinese arguments directly on the Git Bash command line; the body file pointed to by `--body-file` must first be written with a separate command; writing the same path with `>`, `>>`, or `tee` in the same command and then publishing is directly blocked; with a relative path and `cd`/`pushd` before gh the hook cannot determine it and warns while allowing; to be checked use an absolute path or one starting with `~/`; in the sandbox when `systemd-run --user` cannot connect to the session bus, read large data using `prlimit --as=<bytes> --` or Python `resource.setrlimit` to limit memory and do only small reads; read as text, normalize newlines then write back as UTF-8 without BOM, explicitly specify encoding for JSON; keep running scripts as-is, copy them first to modify.

## worktree-commit

Read this section when integrating parallel branches, cleaning up ticket worktrees, running `worktree gc`, or troubleshooting auto-commit results.

- **Integration preserving the scene (`integrate`)**: `agy-task.py integrate --worktree <feature branch worktree> --branch <task branch> --into <feature branch> --keep --test-cmd "<project integration check command>" --why "<reason>"` runs the merge in the directory checked out to `--into`; `--keep` keeps the original task worktree, cleaned up after all acceptance checks. External repositories pass the project command explicitly, check the affected scope per [integration and commit](../worker-sessions.md), and the supervisor runs the full suite after the last integration. After parallel branches merge, check for semantic conflicts; shipping commands see [delivery.md#ship-usage](delivery.md#ship-usage).
- **Single-ticket cleanup (`cleanup`)**: `agy-task.py cleanup --ticket owner/repo#N` (preview by default; `--apply` deletes merged and clean worktrees, `--abandon` archives first then deletes (unmerged creates `archive/<branch name>`, modified ones are packed into `~/.agent-runs/_worktree-archive`), unmerged or modified ones are also handled; `ship --merge` cleans per abandon behavior, while `--keep-ticket-open` deletes only merged and clean ones). Besides worktrees registered in `run.json`, it also finds unregistered worktrees in the ticket's temp directory or whose branch/directory name contains the ticket number (≥100, matched by numeric boundaries), skipping ones occupied by other ticket runs or other ticket temp directories; never touches `claude/*` or `.claude/worktrees`, and reuses the safety judgment of `worktree gc` below. `_worktree-archive` entries are deleted on expiry at 30 days when gc or cleanup applies, `archive/*` branch refs are kept.
- **Backlog cleanup (`worktree gc`)**: `agy-task.py worktree gc --dry-run` (preview judgment, reasons, reclaimable space, and ignored files to archive) and `--apply [--repo PATH] [--target BRANCH]`:
  - Uses only `git worktree remove` (not `prune`) to delete directories satisfying all five conditions: registered, HEAD already merged into the target branch, working tree clean (including untracked files), no live process in the directory, not occupied by queued/dispatched/running or unread-receipt workers (default prefers judging merge by `origin/<base>`, `--apply` rechecks each directory before deleting; roundtable runs are not blocked by unread receipts).
  - By default keeps directories whose names contain `deploy` or `shadow`, `.claude/worktrees`, and `claude/*` branches (extendable with `--keep` or `--keep-config`).
  - Common build caches (`.venv`/`target`/`__pycache__`/`.pytest_cache`/`.ruff_cache`/`node_modules`/`.mypy_cache`) are deleted directly with the directory; other ignored files are first copied as-is into `~/.agent-runs/_worktree-archive/<repo name>/<directory name>/`, verified, then deleted.
  - Branches prefer `git branch -d`; only when local HEAD is behind but verified merged into the target branch use `git update-ref -d` with old-value verification for safe deletion.
- **Shared auto-commit (`auto-commit`)**: All writing backends (including `pi`, `opencode`) use the same shared auto-commit routine when a turn ends (workers do not run `git add`/`commit`/`merge`/`stash` themselves):
  - Only stages and commits this turn's changes, excluding guard files and preexisting untracked and modified files recorded in `start_dirty.json` at turn startup; preexisting staged changes are preserved as-is via `git commit --only`.
  - If a tracked file that was already dirty before the turn is modified again in this turn, it is still excluded from the commit; meanwhile compare the turn-start fingerprint and state in the `auto-commit:` output line, `result.json` (`auto_commit_skipped_preexisting_modified` / `auto_commit_warning`), and `receipt` the uncommitted filenames, reason, and the supervisor's manual handling via `git diff`.
  - A truncated reply lacking `Conclusion` (`PARTIAL`) is still committed only when all changes fall within the allowed scope of the brief's `## Files`, and marks "incomplete receipt" in the commit message and `result.json`'s `receipt_incomplete` / `receipt_incomplete_note`; out-of-scope changes are not committed.
  - On success prints `auto-commit: <sha>`, when nothing to commit prints `auto-commit: none (<reason>)`; commit failure is marked `ERROR` with the reason, no `--no-verify`, and no auto retry.

## agent-stats

Read this section for environment diagnosis, counting remaining checklist items, or viewing run-stat definitions.

- **Environment diagnosis**: `scripts/doctor.py`.
- **Checklist count**: `python skills/coding-compass/scripts/agy-task.py leftovers-summary --file <checklist.md>`, counts only rows of checklist tables outside code fences; body text, code examples, and handwritten totals do not count; column names and status formats see `--help`.
- **Run log stats (`agent-stats.py`)**: `python skills/coding-compass/scripts/agent-stats.py` (read-only on local logs, missing fields show `none`, adding `--json` outputs JSON): `runs` shows per-run, `requests` shows per model request, `usage --by day,model` summarizes usage, `summary` shows median and P90, `report` gives a one-screen overview, all support `--since/--until/--agent/--model/--channel/--run`.
- **Token stat normalization**: `codex`, `commandcode`, and `zcode` raw logs' `input_tokens` already include cache; `agy` raw stream and result `input_tokens` are only newly added input missing cache (excluding `cache_read_tokens`), and `opencode` raw `step_finish`'s `tokens.input` also excludes `cache.read` (and `tokens.output` excludes `reasoning`). The script uniformly converts `agy` and `opencode` input to "input + cache read" (and counts `opencode` output as `output + reasoning`), so every channel satisfies `cache <= input` and hit rate is uniformly computed as `cache / input`.

## board-commands

Read this section when maintaining or deploying the supervisor progress board (rules see [progress-board.md](../progress-board.md), deployment steps and config requirements see [board/README.md](../../board/README.md)).

### Subcommands and locking behavior

All commands run through the repository's `python3 skills/coding-compass/scripts/board.py`, reading `board.directory`, `board.url`, and `board.ticket_repositories` from local `~/.config/compass/local.json` (when `board.directory` is not configured, prompt and skip; each write takes the `data/.board.lock` file lock, reads back to verify after writing, and atomically replaces).

`spawn`, `resume`, `receipt`, `full-suite`, `ship` best-effort update the board only when `board.directory` is configured and the project enables issue workflow. `review`, `pre_reviewer`, `architecture_reviewer`, and `pr_writer` do not create rows, only record current personnel and stage on existing rows; `investigation`, `roundtable`, `docs`, `smoke`, and `self-check` neither create nor modify. Board or GitHub failures only print `Warning:`, and the main command's return code is unchanged.

- `agy-task.py ask --ticket owner/repo#N --question "<question>" --recommend "<recommendation>"`: requires `board.directory` configured first; changes the row to waiting for your decision, writes the blocker and supervisor recommendation, adds the "Waiting for your decision" label and pushes a phone notification.
- `agy-task.py answered --ticket owner/repo#N [--stage <stage>]`: removes the "Waiting for your decision" label, clears the blocker, restores the stage before ask; without `--stage` uses the original stage saved in the row.

- `board.py set <id> '<json>'`: merges fields into `data/rows/<id>.json` (`<id>` limited to a single filename, forbidden to contain `/`, `\`, or start with `.`). `status` accepts only `In progress`, `Waiting for your decision`, `Queued`, all three must carry a parseable ticket number (full link preferred, otherwise mapped by `ticket_repositories` prefix, plain numbers require a configured `#` mapping); `milestone` and `issue_summary` are filled only by `sync` from GitHub by ticket, requiring one `sync` after creating a new row to display; if a `set` patch includes them they are also ignored; `summary` is a supervisor override, `null`, blank, or empty string removes the override, non-string or over 120 characters returns 1 without changing the row; when a manual patch includes both `stage` and `stage_key`, recompute `stage_key` from the `stage` text; automatically writes `updated` and `last_activity_at` (`board.py` fixed to generate in `America/New_York` timezone), and adds `started_at` on first entry into `In progress`. When status or `stage` changes, appends a record to the timeline by ticket number (not the display PR link), then rebuilds `data/board.json`.
- `board.py remove <id>`: deletes the row file and rebuilds the master table, keeping the timeline file; returns 1 if the row does not exist.
- `board.py note '<text>'`: updates `data/meta/note.json` and rebuilds the master table (leave empty to hide the top notice).
- `board.py build`: regenerate `data/board.json` after manually adding, deleting, or merging row files, or on first switching to the new script and page. Aggregated output fills old rows' complete `url` / `pr_url` (without rewriting original row files), and adds `stage_bar`, `timeline`, `stalled`, and top-level `mode` (`github` or `legacy`; `github` when `ticket_repositories` mapping exists).
- `board.py sync`: parallel read-only query of GitHub ticket status for `In progress` and `Waiting for your decision` rows. Closed tickets delete the row file and master-table row, then best-effort removes the label with `gh issue edit --remove-label In progress`, and appends a close record to the local timeline; gh query failure does not delete the row, label removal or board write failure only prints `WARNING` without blocking local row deletion. Open tickets refresh in the same `gh issue view` the first 40 chars of title, milestone, and default summary `issue_summary`; default summary takes first body paragraph or first sentence of first list item, max 120 chars, missing `body` or wrong type keeps old value and warns, valid empty body clears default summary. Old status row files are kept without migration; the page hides them only in GitHub mode without deleting.

### Row data field table

| Field | Type | Purpose and format |
|---|---|---|
| `status` | string | Only `In progress`, `Waiting for your decision` (the latter pinned to top and marked red on the page) |
| `ticket` | string | Ticket number (e.g. `#101`, `ABC#405` when prefix mapping is configured in `board.ticket_repositories`, or full issue link); required for both active states; placeholder words like `no-ticket`/`none` are rejected. Before using prefixed syntax, first map that prefix to `owner/repo` in [local config](../local-config.md) |
| `milestone` | string | Automatically read milestone number from GitHub by ticket; when the repo has no milestones it is the repo name, when milestones exist but the ticket has none it is `"Unassigned"`; query failure keeps the original value |
| `url` | string | Optional, custom ticket link; when empty generated from `ticket` and `ticket_repositories` |
| `title` | string | Plain-language description of what this ticket is doing |
| `stage` | string | Current stage or round, e.g. `Review round 1`, `Fix round 2`; text source of the stage bar |
| `stage_key` | string | Optional, directly specifies the stage bar's current step: `Plan`, `Code`, `Review`, `Full test`, `Open PR`, `Merge`; when empty inferred from `stage` text. The page merges the last three steps into "Full test → Merge" |
| `summary` | string | Optional, one-sentence summary overridden by the supervisor; takes priority over `issue_summary`, non-string or over 120 chars rejected |
| `issue_summary` | string | Default summary extracted by `sync` from ticket body; ignored in `set` patches |
| `active_workers` | array | Currently running personnel, elements contain `role`, `model`, internal `id`; written by `spawn`/`resume`, cleared by `receipt`, updated only on existing rows |
| `owner_session` | string | Most recent dispatching supervisor session ID; copied by `spawn`/`resume` from `run.json`'s `parent_session_id` |
| `review_verdict` | string | `PASS`/`FAIL`/`BLOCK` written back by the latest review receipt; compatible with old single-seat rows |
| `review_active_activity` | string | Activity ID of the current formal review; the page computes state only from all seats' conclusions in this event |
| `review_activity_total` | number | Number of seats in the current formal review |
| `review_verdicts` | array | One `{activity, seat, total, verdict}` per seat; rereading old receipts does not overwrite the current event |
| `full_suite_running` | boolean | True while `full-suite` / `finish` runs the full test suite; page shows in-progress "running full test suite" |
| `model` | string | Currently responsible role or model |
| `round` | string or number | Current round number |
| `action` | string | What is being done; fallback for the page when `next_step` is empty |
| `next_step` | string | The only next step the supervisor handwrites; when waiting for your decision it is "supervisor recommendation" |
| `pr` | string or number | Optional, PR number or full PR link |
| `result` | string | Result of the latest finished round (plain language) |
| `blocker` | string | Blocker or blocking reason; `""` when none |
| `started_at` | string | Auto-written on first entry into In progress, also accepts manual entry (ISO 8601 with timezone) |
| `last_activity_at` | string | Auto-generated by `set`/`sync`; page uses it to judge more than 5 hours without activity |
| `done_at` | string | Optional, merge or close time (ISO 8601 with timezone), leave empty if not done |
| `tests_passed` | string or number | Number of passing full-test items |
| `tests_sha` | string | Commit SHA corresponding to the full test suite |
| `review_ok` | string or number | Number of passing review seats |
| `review_rejected` | string or number | Number of review seats that rejected |
| `review_note` | string | One-sentence latest review conclusion |
| `updated` | string | Last update time, auto-generated by `set`/`sync` (ISO 8601 with timezone), manual entry ignored |

The aggregated `data/board.json` also adds `row_id`, `project`, `issue_number`, `issue_label`, and six-cell `stage_bar` to each row; the page groups project tabs by `project`, then by milestone, and the top of the project tab shows waiting-for-decision cards globally with the project name.

Besides the fields listed in the table, `set` preserves unknown fields as-is for later tools or old rows to keep using.

### Common command examples

```bash
# Create or update an in-progress ticket (no need to pass updated manually)
# milestone is automatically read by script from ticket's actual milestone, no manual fill
python3 skills/coding-compass/scripts/board.py set t101 '{"ticket":"#101","title":"Export command silently skipped on missing config; now errors explicitly","stage":"Code","model":"worker","status":"In progress","next_step":"Wait for formal review after changes are committed."}'

# Enter waiting for your decision, write the question and supervisor recommendation
python3 skills/coding-compass/scripts/board.py set t101 '{"status":"Waiting for your decision","blocker":"Should the old field be kept here?","next_step":"Recommend keeping one version, delete in the next version."}'

# Deadline reminder is only handled by the wait program; agy-task.py wait ignores deadlines
# --due only works on rows with owner_session; write owner_session in JSON when creating a row manually
python3 skills/coding-compass/scripts/board.py set t101 '{"ticket":"#101","title":"Waiting for external reply","status":"In progress","owner_session":"<supervisor session ID>","next_step":"Continue after reply arrives"}' --due 2026-12-13T13:00:00-05:00

# Delete a row (timeline kept)
python3 skills/coding-compass/scripts/board.py remove t101

# Top notice, rebuild master table, and align with GitHub
python3 skills/coding-compass/scripts/board.py note "Nothing waiting for you to handle"
python3 skills/coding-compass/scripts/board.py build
python3 skills/coding-compass/scripts/board.py sync
```

Deadline reminders are only handled by the wait program (the supervisor uses it for background tasks too, see `live watch-all` above), and `agy-task.py wait` ignores deadlines. `set --due` only works on rows with `owner_session`; when creating a row manually write `"owner_session":"<supervisor session ID>"` in JSON, or first add this field to an existing row.
