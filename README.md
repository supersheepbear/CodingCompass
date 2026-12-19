# Coding Compass

A Claude Code skill for running a team of AI coding agents, with Claude acting as the technical lead.

When a single agent plans, writes, reviews and merges its own code, quality problems accumulate: tests are skipped, the agent approves its own work, and the same defect is patched repeatedly. Coding Compass assigns Claude the role of lead instead. Claude divides the work into tickets, delegates each ticket to lower-cost agents running in the background, has the result reviewed independently, and merges only after the full test suite passes.

> [!NOTE]
> This repository is a one-time snapshot, provided as-is. Development continues privately, so this repository will not be updated, and issues and pull requests will not be answered.

## Installation

### 1. Install the skills

```bash
git clone https://github.com/supersheepbear/Coding-compass.git
cp -R Coding-compass/skills/* ~/.claude/skills/
```

Requirements: Python 3, Git, the GitHub CLI (`gh`), and at least one coding agent CLI for the worker agents, such as `opencode` or `codex`.

### 2. Configure models

Define your models and API endpoints in `~/.config/compass/local.json`. The model names in this repository are examples only. To verify which model each role resolves to:

```bash
python3 ~/.claude/skills/coding-compass/scripts/agy-task.py roles
```

### 3. Install the hooks (optional)

```bash
python3 ~/.claude/skills/coding-compass/user_hooks/install.py
```

The hooks remind the lead of the relevant rules before it dispatches, reviews or merges. The installer modifies `~/.claude/settings.json`; review it before running.

### 4. Start

In Claude Code, request a task through the skill, for example: *"Use coding-compass to add &lt;feature&gt; to this repository."*

## Design Rationale

### 1. Independent review

**Problem**: An agent reviewing its own code tends to confirm its own assumptions.

**Approach**: The author and the reviewers always run in separate sessions, usually on different models. Every change requires independent review before merge, and the lead decides which findings must be addressed.

### 2. Verified test results

**Problem**: Agents often report success after running only a few tests, or none.

**Approach**: The full test suite must pass on the exact commit being merged. The shipping script refuses to merge without that record.

### 3. Bounded repair cycles

**Problem**: Repeated patching of the same area tends to produce new edge cases rather than a stable fix.

**Approach**: Convergence rules. When the same area fails review a second time, patching stops and the issue is resolved with a single conservative rule or a redesign.

### 4. Cost-aware model allocation

**Problem**: Using the most capable model for every step consumes quota quickly.

**Approach**: Lower-cost models write the code and perform most reviews. The most capable model is reserved for planning, decisions, and final review of higher-risk changes.

## Reference

- **[coding-compass](./skills/coding-compass/SKILL.md)**: The main workflow: ticket planning, dispatching background agents in separate git worktrees, formal review, test gates, and pull request delivery.
- **[human-speak](./skills/human-speak/SKILL.md)**: Writing guidelines for human-facing text such as chat replies, tickets and pull request descriptions.
- **[grilling](./skills/grilling/SKILL.md)**: A structured interview that clarifies a plan before implementation begins.
- **[python-package-development](./skills/python-package-development/SKILL.md)**: Coding and testing conventions for Python code.

## Limitations

- The defaults reflect a single user's environment; roles, models and rules will likely need adjustment.
- Script output messages and code comments are in Chinese.
- Some tests were removed, and some fail, because private files were excluded from this snapshot.

## License

MIT
