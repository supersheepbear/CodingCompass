# In-repository progress board

The progress board's maintenance script and static page are now in the repository. The maintenance script [`../scripts/board.py`](../scripts/board.py) imports [`compass_local.py`](../scripts/compass_local.py), [`board_gh.py`](../scripts/board_gh.py), [`board_timeline.py`](../scripts/board_timeline.py), and [`board_storage.py`](../scripts/board_storage.py) from the same directory, and `board_gh.py` and `board_timeline.py` also import the repository's `agy_task` package; copying a single script file will fail on import. When changing machines or deploying, prefer calling the repository's `scripts/board.py` directly; if you must copy the scripts to a separate directory, you must bring all four scripts together and add the repository's `skills/coding-compass/scripts/` directory to `PYTHONPATH`; copying only the `agy_task/` subdirectory still lacks top-level modules such as `git_remotes`. Then put [`index.html`](index.html) in the directory specified by local configuration, and use `~/.config/compass/local.json` to fill in the data directory, display address, and ticket-repository mapping; neither scripts nor pages hardcode a specific machine or repository anymore.

## Files

- [`../scripts/board.py`](../scripts/board.py): the only script that maintains data; subcommands are `set <id> <JSON>`, `remove <id>`, `note <text>`, `build`, and `sync`. It imports `compass_local.py`, `board_gh.py`, `board_timeline.py`, and `board_storage.py` via `sys.path` in the same directory, and they must be brought along when copying.
- [`index.html`](index.html): static page that reads `data/board.json` in the same directory; the page uses only the row data's full `url` / `pr_url`, and shows text when a link is missing.
- `README.md`: this deployment description.

Data still lives in the board root directory specified by local configuration: `data/rows/<id>.json`, `data/meta/note.json`, the aggregated `data/board.json`, and the lock file is `data/.board.lock`. The script does not create or read data from the source directory. The stage timeline is written in the run directory at `runs_dir/_panel/board_timelines/<owner>__<repo>__<num>.json`, separate from the row file, and remains readable after the row is deleted; the run directory defaults to `~/.agent-runs` and can be overridden with `AGY_TASK_RUNS_DIR`.

## Local configuration

Fill in under `board` in `~/.config/compass/local.json`:

```json
{
  "schema_version": 1,
  "board": {
    "directory": "~/progress-board",
    "url": "http://example.test:8443/",
    "ticket_repositories": {
      "#": "owner/repo-a",
      "APP#": "owner/repo-b"
    }
  }
}
```

- `directory` accepts an absolute path or a `~/` path; the script uses it as the single data root directory.
- `url` is only for pointing people in the right direction; the script does not use it to send requests or guess the data directory from it.
- Keys in `ticket_repositories` must end with `#` and match by longest prefix; numeric ticket numbers must have a `#` mapping. Full GitHub issue/pull links are not looked up in the mapping, and an explicit link conflicting with a short name is rejected.
- When the main configuration is absent but the installation snapshot `legacy-local.json` exists, continue per the snapshot; when both are absent, the command reports not configured and skips without creating an empty board. A bad configuration or unwritable directory returns 1 without changing the old path.

## Deployment and recovery

1. First back up the old machine's maintenance scripts, page, `data/`, and the run directory's `_panel/board_timelines/`; keep data in place without renaming or rebuilding.
2. Configure `board.directory`, `board.url` (optional), and `ticket_repositories` in `~/.config/compass/local.json`.
3. Copy the repository's [`index.html`](index.html) to `board.directory` (the same directory as `data/board.json`); to call the script, run `python3 <repo>/skills/coding-compass/scripts/board.py <subcommand>` directly. If you really must copy scripts to an independent directory to run, you must put `compass_local.py`, `board_gh.py`, `board_timeline.py`, and `board_storage.py` in the same directory and add the repository's `skills/coding-compass/scripts/` directory to `PYTHONPATH`; otherwise it fails when importing `agy_task` or its top-level dependencies (such as `git_remotes`).
4. When changing to a new machine or when local data is lost, besides copying `data/` back, also copy the old run directory's `_panel/board_timelines/` to the new machine's `runs_dir/_panel/board_timelines/` (default `~/.agent-runs/_panel/board_timelines/`, or the corresponding directory when `AGY_TASK_RUNS_DIR` is set), otherwise the timeline is empty after a rebuild.
5. **After the switch, run the new `board.py build` once**, so the new script fills in complete `url` / `pr_url` for old data in `data/board.json` per `ticket_repositories`.
6. Before going live, try `note ""`, `set`, `remove`, and `build` with a temporary HOME and temporary board directory, confirming writes go to the configured directory; on failure restore the original launcher and original page.
7. The script uses only POSIX `fcntl` file locks; Windows locking is not ported in this ticket, and the page and configuration themselves have no platform binding.

## Maintenance

`set` only accepts the three statuses `进行中` (in progress), `等你拍板` (awaiting your decision), and `排队` (queued); all three must carry a parseable ticket; JSON merges into the row file, keeps unknown fields, fills in `milestone`, `updated`, and `last_activity_at`, fills in `started_at` the first time it is in progress, and appends one timeline entry when the stage or status changes. `summary` is a supervisor override (`null`/blank clears it, at most 120 characters); `issue_summary` and `milestone` are maintained by sync and ignored in `set` patches. `remove` deletes the row file and rebuilds the aggregate table, keeping the timeline. `build` only fills in old-row links in the aggregate output, does not batch-rewrite real rows, and attaches to each row a stage bar, timeline, in-progress/standby determination, time since last activity, project identity, and current people. The page tabs by project, groups by milestone within a project, and pins "awaiting your decision" cards above the tab.

`sync` uses read-only `gh issue view` (through the repository's existing `get_gh_cmd`, overridable with `AGY_TASK_GH_BIN`), with a 15-second timeout and at most six concurrent; inside the lock it rereads the current row and skips if the row changed during the wait. Closed tickets delete the row file and the aggregate row, then best-effort remove the label with `gh issue edit --remove-label 进行中` (in progress); open tickets refresh in the same query the first 40 characters of the title, the milestone, and the default summary `issue_summary` (the first sentence of the ticket body's first body paragraph or list item, at most 120 characters; when `body` is missing keep the old value and warn). A failed gh query does not delete the row; failures removing the label, writing the timeline, or writing the board only print `WARNING` and do not block the local row deletion. Old status row files are kept without migration; the page only hides them without deleting.

Do not run tests against the real board. Tests use a temporary HOME, temporary board directory, and temporary run directory; page functions run offline with local Node, and are listed as unverified when Node is not installed.
