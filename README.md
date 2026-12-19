# Coding Compass

My Claude Code skill for running a small team of AI coding agents, with Claude as the tech lead.

Letting one agent plan, write, review and merge its own code is fast until it isn't. It skips tests, approves its own work, and patches the same bug five times. Coding Compass makes Claude act like a lead instead: it splits the work, hands it to cheaper agents running in the background, gets the code reviewed by someone else, and only merges when the tests pass.

> [!NOTE]
> This is a one-time snapshot, shared as-is. I keep developing it privately, so this repo won't be updated and issues or PRs won't be answered. Take what's useful and make it your own.

## Installation

### 1. Get the skills

```bash
git clone https://github.com/supersheepbear/Coding-compass.git
cp -R Coding-compass/skills/* ~/.claude/skills/
```

You also need Python 3, Git, the GitHub CLI (`gh`), and at least one coding agent CLI for the workers, such as `opencode` or `codex`.

### 2. Pick your models

Put your own models and relays in `~/.config/compass/local.json`. The model names in this repo are just what I happened to use. Check what each role resolves to with:

```bash
python3 ~/.claude/skills/coding-compass/scripts/agy-task.py roles
```

### 3. (Optional) Install the hooks

```bash
python3 ~/.claude/skills/coding-compass/user_hooks/install.py
```

These remind the lead of the rules before it dispatches, reviews or merges. The script edits `~/.claude/settings.json`, so read it first.

### 4. Go

In Claude Code: *"Use coding-compass to add &lt;feature&gt; to this repo."*

## Why This Exists

### #1: The agent reviews its own work

**The Problem**: An agent that wrote the code is the worst reviewer of it. It already believes the code is right.

**The Fix**: The writer and the reviewers are always different sessions, and usually different models. Every change gets independent reviewers before it can merge, and the lead decides which findings actually matter.

### #2: "Done" but the tests never ran

**The Problem**: Agents happily report success after running two tests, or none.

**The Fix**: The full test suite must pass on the exact commit being merged. The shipping script refuses to merge without that record.

### #3: Fixing the same bug forever

**The Problem**: An agent keeps patching symptoms, each round creating a new edge case.

**The Fix**: Convergence rules. If the same spot fails review twice, stop patching and settle it with one conservative rule, or step back and redesign.

### #4: Expensive models doing cheap work

**The Problem**: Using the best model for everything burns through your quota fast.

**The Fix**: Cheap models write the code and do most reviews. The expensive model only plans, makes judgment calls, and gives a final review on risky changes.

## Reference

- **[coding-compass](./skills/coding-compass/SKILL.md)**: The main workflow. Plan tickets, dispatch background agents in separate git worktrees, run formal reviews, gate on tests, and ship PRs.
- **[human-speak](./skills/human-speak/SKILL.md)**: How to write anything a human reads (chat, tickets, PR descriptions) in plain language.
- **[grilling](./skills/grilling/SKILL.md)**: Get interviewed hard about a plan before any code is written.
- **[python-package-development](./skills/python-package-development/SKILL.md)**: Coding and testing conventions for Python code.

## Good to Know

- It was built around one person's setup, so expect to adjust roles, models and rules.
- Messages printed by the scripts and the code comments are still in Chinese.
- Some tests were removed or fail in this snapshot because private files were taken out.

## License

MIT
