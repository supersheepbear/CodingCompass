# Coding Compass

This repository is a one-time public snapshot of Coding Compass, shared at
`supersheepbear/Coding-compass`. It is not maintained, and PRs or issues will not
be followed up. The author continues development in a private repository.

Coding Compass is a set of Claude Code skills and Python scripts that let a
supervisor AI split work into tickets, dispatch background AI workers to write
code and review it, run tests, and merge pull requests. The supervisor session
keeps track of the board, hands out briefs, checks receipts, and decides when
work is ready to ship.

## What is in this repository

- `skills/coding-compass/` — the main skill: supervisor workflow, references,
  model and backend configuration, scripts, user-level hooks, the local progress
  board, and the test suite.
- `skills/grilling/` — a skill for round-by-round design discussions that can
  publish plan diagrams.
- `skills/human-speak/` — the writing style guide used for human-facing text,
  tickets, PR bodies, and comments.
- `skills/python-package-development/` — mechanical checks and conventions for
  Python package code.

Inside `skills/coding-compass/`:

- `SKILL.md` is the supervisor entry point.
- `references/` holds the on-demand rules and manuals. `references/worker-brief-header.md`
  is the header prepended to worker and reviewer briefs.
- `scripts/agy-task.py` is the main command-line entry point for spawning,
  resuming, reviewing, waiting, building tickets, and shipping.
- `scripts/agy_task/` contains the implementation modules.
- `user_hooks/` contains the Claude Code user-level hooks and their installer.
- `board/` contains the local progress-board page.
- `tests/` contains the test suite.

## Requirements

Coding Compass itself runs on Python 3 (standard library only for most
commands) and expects a supervisor session in Claude Code. Depending on which
backends you configure, you also need some of these external tools:

- Claude Code (`claude`)
- `opencode`
- `codex`
- `agy`
- `pi`
- `zcode`
- Command Code (`command-code`)
- GitHub CLI (`gh`), authenticated with `gh auth login`
- `git`

The board and some optional tests use Node when it is available.

## Installation

Copy the skill folders into your user-level Claude Code skills directory:

```bash
mkdir -p ~/.claude/skills
cp -R skills/coding-compass ~/.claude/skills/
cp -R skills/human-speak ~/.claude/skills/
cp -R skills/grilling ~/.claude/skills/
cp -R skills/python-package-development ~/.claude/skills/
```

The user-level hooks install separately. The installer copies the hook files
into `~/.claude/hooks` and the two POSIX shell waiters into `~/.local/bin`,
registers them in `~/.claude/settings.json`, and writes environment variables
that stop git and GitHub CLI from opening editors or prompting:

```bash
python3 ~/.claude/skills/coding-compass/user_hooks/install.py --home "$HOME"
```

The installer is idempotent and backs up files it replaces. Review the script
before running it on a machine where you already have Claude Code hooks.

## Configure your models and relays

Repository defaults live in `skills/coding-compass/agents/agents.json`. Put
machine-local choices in `~/.config/compass/local.json`. The file must contain
an integer `schema_version: 1`. Keys you do not write keep their defaults;
objects are merged key by key and lists are replaced as a whole.

The model names below are examples. Replace them with the tools and endpoints
you actually use. To add a new model under a tool, give it a `copy_from` that
points at an already registered model of the same tool, then override fields
such as `effort` or `channel`:

```json
{
  "schema_version": 1,
  "max_parallel_tickets": 5,
  "roles": {
    "worker": "opencode/my-relay/my-model",
    "worker_hard": "opencode/my-relay/my-model",
    "reviewer": "codex/my-relay/strong-model"
  },
  "agents": {
    "opencode": {
      "models": {
        "my-relay/my-model": {
          "copy_from": "relay/deepseek-v4.1-flash-1214",
          "channel": "my relay (URL and API key in ~/.config/opencode/opencode.json)"
        }
      }
    }
  }
}
```

For OpenCode relay endpoints, configure the base URL and API key in
`~/.config/opencode/opencode.json` and export the key through `MY_API_KEY`.
Other tools have their own local configuration files and environment variables.
Use `agy-task.py models` and `agy-task.py roles` to see the merged model list
and role assignment. Only models marked `review_class=strong` can serve strong
reviewer seats.

The hook suite also reads machine-local paths and board settings from the same
`local.json` (for example `hooks.frozen_paths`, `hooks.state_dir`,
`board.directory`, `board.ticket_repositories`, and `notify.topic_file`). See
`skills/coding-compass/references/local-config.md` for the full key list.

## Basic use

From a repository where you want Coding Compass to help, point commands at that
worktree with `--cwd`:

```bash
python3 ~/.claude/skills/coding-compass/scripts/agy-task.py roles
python3 ~/.claude/skills/coding-compass/scripts/agy-task.py spawn \
  --id example --brief brief.md --cwd /path/to/repo --why "example task"
python3 ~/.claude/skills/coding-compass/scripts/agy-task.py receipt --id example --response
```

A project can add a `pyproject.toml` `[tool.coding-compass]` table or a
`.coding-compass.toml` file for project-specific settings such as test
commands, high-risk paths, and self-checks.

## Known limitations

- Runtime messages printed by scripts, code comments, docstrings, and the
  bundled progress-board UI still contain Chinese. The Markdown documentation
  is translated to English; Python code and test strings were not translated.
- Some tests and fixtures from the original private repository asserted
  specific Chinese wording in the documentation, hashes of the rule files
  (`CORE_HASHES`), or sentences from the removed `docs_policy` rule fixtures.
  Those tests and fixtures were removed from this public snapshot.
- This is a snapshot, not a supported distribution. Expect rough edges around
  private-repository conventions that no longer apply.
- Hook installation and shell waiters assume POSIX paths; Windows is only
  partially covered by the original test suite.

## License

MIT. See `LICENSE`.
