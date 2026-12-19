# Local machine configuration

This file governs "where this machine's own private settings live, how they are read, and what happens when they break". Whenever a run needs to read account, notification, hook, alert, progress board, or host process settings, every consumer reads it through the same reader; it belongs only to the local machine layer, is not a project rule, and does not override project TOML or repository-registered model attributes. For project configuration see [project-config.md](project-config.md); for hook installation and migration steps see the [tool manual](manual/tools-sessions.md).

## File selection

The reader judges by the same HOME:

| State | Behavior |
|---|---|
| `local.json` exists | Use the main file as a whole; do not look at the compatibility snapshot |
| Main file absent, `legacy-local.json` exists | Use the installation-time compatibility snapshot as a whole; the reader prints "still in snapshot mode" to stderr, once per process for the same snapshot path |
| Both absent, no install marker | Return empty configuration: the new machine is not yet configured, and optional facilities stay disabled |
| Both absent, `.local/lib/compass/local-required` marker present | Installed configuration lost: controlled error, not treated as a new machine |
| Main file exists but is unreadable, JSON is broken, root shape or `schema_version` is bad | Controlled error; falling back to the snapshot is forbidden |

The main file and the snapshot are never merged. The snapshot is a fixed copy left by the installation transaction, not an editable overlay, and cannot be refreshed from current values on each startup. Real installation, migration, and recovery follow the steps in the [tool manual](manual/tools-sessions.md) in a separately approved environment; this file only describes runtime reading rules.

When the selected document exists it must write the integer `schema_version: 1`. Unknown sections are not interpreted by the reader; consumers read and validate only their own fields.

## Top-level keys

The key names in the table below are fixed; values do not write real accounts, topics, internal addresses, or frozen absolute paths into the repository, logs, or receipts.

| Top-level key | Content and consumers |
|---|---|
| `schema_version` | Integer 1; required when the selected document exists |
| `codex_channel` | Default channel for codex dispatch and resume: `relay`, `official`, or `auto`; takes effect when `--codex-channel` is not passed, default `auto`; a bad value exits `2` as a field error |
| `max_parallel_tickets` | Positive integer; upper limit of tickets implemented simultaneously, defaults to the repository's `agents/agents.json` value `5`, overridable locally; card writing, card review, investigation, and review runs do not count; a wrong value exits `2` as a field error; run `agy-task.py roles` to see the current value |
| `agents` / `connections` | Local profiles, account, channel, default_model, and each model's effort; `roles`, `task_fallbacks`, `call_aliases`, `smoke_targets`, and `repair_diagnosis` can also be configured at top level, overriding by key and replacing lists as a whole, taking effect on the next dispatch; only models already registered in the repository can be referenced, and seats requiring a strong model must use `review_class=strong` |
| `accounts.premium_accounts` | Non-empty list of identity strings, may explicitly be an empty list; keeps the existing case normalization, and model tier is still determined by `account_tier` |
| `notify.topic_file` | Path to the ntfy topic file; stores only the path, does not copy topic content; when the key is missing, uses the existing standard topic file entry under HOME |
| `hooks.state_dir` / `hooks.present_file` | Locations of reminder state and the human-presence marker; when the key is missing, keeps the existing HOME-relative general locations |
| `hooks.reread_minutes` / `hooks.reread_idle_minutes` | A7 periodic reread interval (minutes): `reread_minutes` defaults to `60`; `reread_idle_minutes` defaults to `reread_minutes` and is used only when it is set larger and the current session has no running worker or reviewer; an invalid value or unreadable configuration falls back to the default `60`; the environment variable `COMPASS_REREAD_MINUTES` has highest priority |
| `hooks.frozen_paths` | List of frozen path strings, absolute paths or HOME-relative paths; checked across repositories, an empty list explicitly disables it; when existing configuration lacks the key, guard refuses writes and allows read-only only |
| `hooks.supervisor_code_roots` | List of source roots that should remind the supervisor to dispatch a worker; migrated old machines must add their original source roots; a missing key or empty list does not remind |
| `hooks.wait_commands` | Non-empty list of extra wait commands, may be script names or full paths. G11 skips the Bash heredoc body, strips single and double quotes and backslash line continuations from the command, then matches substrings. Searching for or outputting these words also triggers the reminder. When the key is missing, the list is empty, or the field type is wrong, only matches the built-in `agy-task.py wait` |
| `ops.state_dir` / `seen_dir` | Directory for `latest.json` and each session's read alert records |
| `board.directory` / `url` / `ticket_repositories` | Board root directory, display address, and mapping from ticket prefix to `owner/repo` |
| `host.resident_process_names` / `resident_process_prefixes` | Two string lists; only determine process candidates, while CPU deduction still depends on actual measurement |
| `retro.every_merged` | Non-negative integer, default `8`; counts are recorded separately per repository, `ship --merge` records the same ticket only once, and bare ticket numbers are completed with the target repository. When the current repository's count reaches this value, normal `receipt` and `--response` show a one-line reminder, and the next `spawn`/`ship`/`finish --ship` is blocked once by the guard. When 24 hours have passed since the last `retro-done` and a ticket merged in the meantime, only the guard blocks once before the next `spawn`/`ship`/`finish --ship`, and the receipt shows no reminder. `retro-done` must run in the corresponding repository's checkout directory and clears only that repository's merge records. `0` turns off reminders and blocking; a wrong threshold only warns, and the `receipt` exit code does not change |

Only non-empty path strings can be expanded; paths accept only absolute paths and `~/`, and relative working-directory paths are explicitly rejected, so the same hook does not land elsewhere after switching repositories. Paths expand only relative to the passed HOME; they do not read target content or create directories.

## How model placement and fallbacks are overridden

`~/.config/compass/local.json` can override all model placements and fallbacks. A model target is written as `<tool-name>/<registered-model-name>`; first look up the name with `agy-task.py models`; models tested and registered in the repository can be placed in any position, and only strong review seats (including architecture review and strong-seat fallbacks) must use `review_class=strong`. Local settings change only who is picked, the order, and supported connection parameters, not model strength attributes. When changing, merge only the keys to change into the existing `local.json`; do not replace the whole file with an example; existing keys (such as `hooks.frozen_paths`) must all be kept.

A new model not yet registered in the repository can use local `agents.<tool>.models.<model>.copy_from` to copy all attributes of a registered model for the same tool, then override fields such as `effort` as needed; `copy_from` is only allowed for new models, and the target must be a registered model of the same tool: `{"agents": {"opencode": {"models": {"relay/new-model": {"copy_from": "relay/old-model"}}}}}`.

| Key | What can be adjusted |
|---|---|
| `roles` | Card writing, implementation, documentation, and architecture roles, formal review and roundtable rosters, and seat fallbacks specified by `roles.seat_fallbacks` |
| `task_fallbacks` | Ordered fallback lists for each purpose |
| `call_aliases` | Model a call alias points to |
| `smoke_targets` | Smoke test target for each tool |
| `repair_diagnosis` | Diagnosis seat and summary model |
| `agents` / `connections` | Supported local connection settings such as accounts, channels, default model, and thinking effort |
| `agents.<tool>.max_parallel` | Simultaneous run limit for that tool; positive integer (bool does not count), omitted uses the repository default (codex is 12), a wrong value exits `2` as a field error |

Objects override by key; lists replace as a whole. After changing `roles.seat_fallbacks`, the allow rules are derived from the new fallback list and model strength attributes and updated together; kept candidates keep their original permission, and new candidates are allowed as substitutes by default but must state the basis (`require_basis=true`). Loading is refused if `replacement_rules` appears in local configuration; a separate override is not accepted. A weak model written in a strong seat's `seat_fallbacks` also errors on load, naming the corresponding field and model. A formal review's already-saved opening snapshot does not change with later configuration changes; for seat replacement rules see [models and backends](backends.md).

Dispatch purpose takes `--task-role` first, then a known `--group` (`smoke` counts as smoke), and only if still undetermined matches the merged `roles` against the model, with `worker` and `worker_hard` counted as one purpose. If only one purpose matches, use it; if several match and exactly one is a non-review purpose, use that one. If still undetermined it reports `ambiguous task_role` and rejects with exit code `2`. The old model `task_roles` allowlist no longer restricts dispatch; for the full order and default dispatch handling see [role and model resolution](backends.md).

When `--agent`/`--model` are not named, pick the model registered in the merged `roles` for this purpose: single-value keys are used directly and list keys take the first item; if the purpose is not registered, fall back to `roles.worker`. Within `--group review`, only pre-review (purpose `pre_reviewer`) picks a model by purpose; other review purposes take the old path; an explicit `--task-role reviewer` also takes the old path and must specify a model. When a formal review (`--review k/m`) does not specify a model: for an empty seat not yet registered in this activity, take the model at position k in that risk tier's list (or in the frozen snapshot if the activity is already open), and `m` must equal the list length, otherwise reject before startup with exit code `2`; reopening an already-registered seat and seat replacement (`--replaces-seat`) keep the old behavior of taking `roles.worker`, and both cases must explicitly pass `--agent`/`--model`.

## Profile candidate priority

`get_agent_limits("codex", config_path=None)` is the only entry for the codex final candidate list:

1. Non-empty `CODEX_FAILOVER_FALLBACK_PROFILES` environment value; comma parse, drop empties, preserve order and deduplicate.
2. Local `agents.codex.profiles` explicit value (including an explicit `[]`; judged by "key exists", not backfilled by truthiness).
3. `fallback_profiles` in old `CODEX_HOME/failover.toml`, read only when the previous level is not declared.
4. No candidates `[]`.

An explicit local empty list never falls back to the old file. The shared production `agents.json` no longer provides a private profile list. Normal dispatch, relay, batch dispatch, and resume injection all consume the same candidate result and must not each override it again.

## Field errors

- When the CLI encounters a local configuration or repository model configuration error, the unified entry prints one line with the reason to `stderr`, exits with code `2`, and prints no stack trace.
- A whole-JSON decode error affects the entire document and is handled by the bad-configuration rule under "File selection".
- A field error in one section only stops the consumer that uses it, and reports the field name; for example, a bad board address does not block frozen checks.
- If the account premium list is missing or bad, it is rejected under control only when an account actually must be chosen; it must not guess all accounts are low tier.
- A missing, empty, or unreadable ntfy topic file is skipped silently; a bad configuration syntax writes one warning and then skips, without printing the topic or retrying in a spam loop.
- When host resident-process fields are bad, no formal timing conclusion is produced, following the existing "cannot produce formal timing" path.

## Boundaries

`compass_local` depends only on the standard library. Reading configuration does not execute commands, fetch keys, traverse HOME, or cache results across tests or installations. Project TOML is still handled by the same reader function from #400; local JSON does not override project preflight, risk rules, or model eligibility.

Hooks, accounts, notifications, host timing, and the board each validate their own fields. Reading source paths, snapshot files, and install markers is only for judging the above file states; it does not scan backup history.
