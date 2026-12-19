# Coding Compass

A set of instructions and scripts that turn Claude Code into a "team lead" for coding work.

You tell Claude what you want. Claude splits it into small tasks, hands each task to cheaper AI coding agents running in the background, has other agents review the code, runs the tests, and only then merges the pull request.

This is a one-time snapshot shared as-is. It is not maintained, and issues or pull requests will not be answered.

## Why it exists

Letting one AI write and merge code on its own goes wrong in predictable ways: it skips tests, reviews its own work, and keeps patching the same bug. Coding Compass adds simple rules to stop that:

- the AI that writes the code never reviews it
- every change gets independent reviewers before it can merge
- the full test suite must pass on the exact commit being merged
- expensive models are used only where they matter; cheap models do most of the work

## What's inside

- `skills/coding-compass/` – the main skill: the rules (`SKILL.md`, `references/`) and the Python scripts that start, watch and collect background agents (`scripts/agy-task.py`)
- `skills/human-speak/`, `skills/grilling/`, `skills/python-package-development/` – small writing and coding-style skills the main skill refers to

## Quick start

You need Claude Code, Python 3, Git, the GitHub CLI (`gh`), and at least one coding agent CLI such as `opencode` or `codex`.

```bash
mkdir -p ~/.claude/skills
cp -R skills/* ~/.claude/skills/
python3 ~/.claude/skills/coding-compass/scripts/agy-task.py roles
```

Tell it which models to use in `~/.config/compass/local.json`. The model names in this repo are only examples.

Optional: `python3 ~/.claude/skills/coding-compass/user_hooks/install.py` adds Claude Code hooks that remind the lead AI of the rules. Read the script before running it, because it edits `~/.claude/settings.json`.

Then ask Claude Code to use the `coding-compass` skill for a coding task.

## Good to know

- The rules were written for one person's setup, so expect to adjust them for yours.
- Messages printed by the scripts and the code comments are still in Chinese.
- Some tests were removed or fail in this snapshot because private files were taken out.

## License

MIT
