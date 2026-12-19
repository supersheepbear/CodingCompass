# Coding Compass

**Turn Claude Code into a tech lead that plans, delegates, reviews and ships — instead of a single agent that writes and merges its own code.**

> One-time snapshot, shared as-is. Not maintained; issues and PRs won't be answered.

## How it works

```
You: "add feature X"
  │
  ▼
Lead (Claude Code)      splits the work into small tickets
  │
  ▼
Workers (cheap models)  write the code in separate git worktrees
  │
  ▼
Reviewers (other models) review independently — the writer never reviews itself
  │
  ▼
Full test suite         must pass on the exact commit
  │
  ▼
Merge
```

Cheap models do most of the writing and reviewing. The expensive model only plans, makes calls, and does a final review on risky changes.

## Skills

| Skill | What it does |
|---|---|
| `coding-compass` | The main workflow: tickets, dispatching background agents, review rules, test gates, shipping PRs |
| `human-speak` | Writing style for anything a human reads: chat, tickets, PR descriptions |
| `grilling` | Asks hard questions about a plan before any code is written |
| `python-package-development` | Coding and testing conventions for Python code |

## Install

Requirements: Claude Code, Python 3, Git, GitHub CLI (`gh`), and at least one coding agent CLI (`opencode`, `codex`, …).

```bash
git clone https://github.com/supersheepbear/Coding-compass.git
cp -R Coding-compass/skills/* ~/.claude/skills/
```

Set your own models in `~/.config/compass/local.json` (the model names in this repo are examples), then check:

```bash
python3 ~/.claude/skills/coding-compass/scripts/agy-task.py roles
```

Optional hooks that remind the lead of the rules (edits `~/.claude/settings.json`, read it first):

```bash
python3 ~/.claude/skills/coding-compass/user_hooks/install.py
```

## Usage

In Claude Code:

```
Use coding-compass to add <feature> to this repo.
```

## Notes

- Built for one person's setup; expect to tweak roles, models and rules.
- Script output and code comments are still in Chinese.
- Some tests were removed or fail in this snapshot because private files were stripped.

## License

MIT
