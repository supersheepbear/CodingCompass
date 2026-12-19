# Coding Compass: Agent Supervision

How a main agent delegates work to CLI workers and records those runs locally.

## Language

### Participants

**Supervisor session**:
_Plain_: The main AI coordinator that plans the work, assigns tasks to worker agents, and checks their results.
One Claude Code session acting as the main agent: it writes briefs, starts worker runs and verifies their results.
_Avoid_: main thread, parent agent, orchestrator

**Worker run**:
_Plain_: A helper AI session started to complete a specific task and report back with its results.
One agy conversation started through `agy-task`, from its first brief to its last reply, possibly spanning several turns.
_Avoid_: subagent, sub session, job, task

**Nested run**:
_Plain_: A helper AI run started by another worker agent rather than directly by the main coordinator.
A worker run whose parent is another worker run rather than a supervisor session.
_Avoid_: sub-subagent, child task

**Agent config**:
_Plain_: A local settings file declaring which AI models are available, which role each plays (worker, reviewer, fallback), and how each scored in the benchmark.
The local configuration (`skills/coding-compass/agents/agents.json`) declaring available models, their backend parameters, channels, benchmark results, and the roles (`roles`) that pick the default worker, reviewers and fallback worker.
_Avoid_: model manifest, agent registry, agent settings

**Model pool**:
_Plain_: The group of approved AI models available to be chosen for tasks, reviews, and comparisons.
The collection of vetted models declared in the agent config available for worker execution, review, and roundtables.
_Avoid_: model zoo, llm farm, model catalog

**Channel**:
_Plain_: The route a model is reached through (official, or a cheaper reseller line); the same model name on two channels can perform very differently.
The provider route (and its tier, e.g. tier 1 / tier 2) behind a model name in the agent config. Two channels serving "the same" model are treated as different until a benchmark shows they match.
_Avoid_: provider (when meaning the quality tier), mirror

**Roundtable**:
_Plain_: Asking the exact same question to multiple AI models in parallel to compare their answers.
An independent evaluation where the supervisor poses the exact same design or architecture question to multiple models in parallel and compares their answers.
_Avoid_: committee, council, multi-model debate

### Conversation

**Turn**:
_Plain_: A single exchange consisting of an instruction sent to a worker and the reply it produces.
One spawn or resume of a worker run: a brief and the reply it produced.
_Avoid_: run, invocation, round

**Brief**:
_Plain_: A self-contained instruction note that gives a worker agent its goal, rules, and boundaries.
The self-contained instruction a supervisor session (or parent worker run) sends to start or continue a worker run.
_Avoid_: prompt, task description

**Reply**:
_Plain_: The final result and summary report returned by a worker agent at the end of a turn.
The final result a worker run returns at the end of a turn; its tool steps belong to it but are not separate messages.
_Avoid_: output, response log

**Run link**:
_Plain_: A stored pointer recording which supervisor session or worker started a given worker run.
The recorded relationship from a worker run to the supervisor session or worker run that started it.
_Avoid_: parent pointer, association

### Records

**Run history**:
_Plain_: A saved local record of all supervisor sessions and worker runs organized by turns.
The local, permanent record of all supervisor sessions that started worker runs, with their worker runs as threads of turns.
_Avoid_: logs, dashboard, board

**Ticket link**:
_Plain_: A recorded connection between a worker run and the issue tracker ticket it implements.
A recorded relationship from a worker run to the tracker ticket it implements.
_Avoid_: ticket tag, issue reference

### Planning

**Step plan**:
_Plain_: The human-approved step-by-step checklist of planned tasks for an entire project.
The supervisor session's ordered list of steps for one whole task, each naming its skill, execution location and backend, done signal, and whether it is a gate; steps up to the first gate are ready, later ones are pending and re-planned on evidence after each step. The human approves it once, and it is kept as a local file outside the repository so work can resume after context loss.
_Avoid_: next-step card, recommendation, roadmap, prompt

**Decision log**:
_Plain_: A local file recording every key decision made by the supervisor along with its reason.
The append-only log (`decisions.jsonl`) under the session's plan folder recording every supervisor decision, its reason (`--why`), and related runs or tickets.
_Avoid_: audit trail, rationale history, action log

**Batch**:
_Plain_: A group of related tasks or bug fixes that are delivered together and tested once.
A group of tickets or fixes the supervisor session delivers together and verifies once, such as one spec or one set of related bug fixes.
_Avoid_: round, wave, sprint

**Verification pass**:
_Plain_: A single comprehensive check running the full test suite and real-world validations after all batch tasks merge.
The single full check of a batch after all its work is merged: the full test suite plus the real checks (browser, real runs). Workers run only the tests related to their own files before handing over; problems found in a verification pass are collected first and fixed together.
_Avoid_: smoke round, regression run, QA

**Auto-merge mode**:
_Plain_: The authorized delivery workflow where push, PR creation or update, and post-merge cleanup run without re-asking, while merge permission follows [gates.md](references/gates.md).
The current authorized way a supervisor session finishes a batch: after a clean verification pass and review, authorized push and PR creation or update run without re-asking, and branch/worktree cleanup runs automatically once `ship --merge` finishes; merging to the default branch follows the merge-permission rules in [gates.md](references/gates.md). The human turns these defaults off by saying so.
_Avoid_: unattended mode, yolo mode

**Gate**:
_Plain_: A sensitive or irreversible action that the AI will never run without explicit human approval.
A step the supervisor session never runs without the human's explicit go-ahead: an outward-facing or irreversible action, such as merging to the default branch (unless covered by the declared `yolo` merge-permission rule in [gates.md](references/gates.md)), deploy, changing or closing remote issues, deleting unmerged work, writing outside the repository or working folders, changing global configuration, or resolving an unfixable test failure or merge conflict that requires human judgement. (Pre-authorized push, PR creation/update, and post-merge branch/worktree cleanup after merge approval run without re-asking unless disabled by the human.) A gate is pre-approved only when the human approves that specific step in the step plan; it then runs without asking and is reported afterwards.
_Avoid_: checkpoint, approval step, pause
