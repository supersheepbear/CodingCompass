---
name: grilling
description: Grill the user relentlessly about a plan, decision, or idea (default: grill-all mode). Use when the user wants to stress-test their thinking, or uses any 'grill' / 'grill-all' trigger phrases.
---

## grill-all

**Default mode.** Unless the user explicitly asks for the old flow or the decision is tiny enough to settle in one round, run these three steps in order:

1. **Dispatch `roles.pr_writer` to write the plan document and publish the Artifact.** The supervisor does not write it itself; dispatch `roles.pr_writer` (look up the target via `agents/agents.json` or `agy-task.py roles`) to generate a single-file HTML plan document (inline styles, Mermaid rendered via CDN with a body readable offline). For the legend and wording inside boxes, follow [plan-diagram-example.html](assets/plan-diagram-example.html) and [Plan diagrams](#plan-diagrams). The dispatch brief must include:
   - **Explain from the start**: The default reader knows nothing, so start from the project background, what is already done, and why the change is being made; pair key mechanisms with concrete numeric examples.
   - **Detail level (middle setting)**: Explain each capability clearly without piling every low-level detail into the body; do not compress it into a one-item-per-row table, and do not write an overlong document that is hard to understand. Size guide: the body is about 8–12 phone screens, with trivia in a collapsible appendix.
   - **Body structure**:
     1. Open with a few sentences of background (the "explain from the start" rule above), immediately followed by a first section on "what it looks like when done", stating in a few plain sentences what the system can do after completion.
     2. Give each piece of work its own paragraph, not a one-row table: what it is (concept first, then approach), what does not work now, how to use it once done (with one concrete example), how to verify it is right, roughly how much work it takes, and which item it depends on.
     3. Diagrams and numbering: which diagrams to draw and what goes in the boxes, per [Plan diagrams](#plan-diagrams).
     4. Each point the user has raised before: three to five sentences per point stating the user's original words and how it was handled (quote the user's words verbatim; this does not count as review comments that must not be exposed in the writing prompt). For accepted points, say how it will be implemented and where; for rejected points, give the reason; for undecided points, turn them into questions awaiting a ruling.
     5. Questions awaiting the user's ruling: for each, first explain the background (if the body already covered it, summarize in one or two sentences and point back to that section), then the consequences of each option, plus the supervisor's recommendation and reasons (mark it with a dashed box in the diagram).
     6. Things explicitly not being done, each with a one-sentence reason; also attach a decided-decisions table (with reason and source), risks and known limitations, and a glossary.
     7. Collapsible appendix: file line numbers, line-count details, rejection reasons, and other verification details, so they do not crowd the body.
   - **Writing requirements**: Write the whole plan document (including diagrams and text in boxes) following the writing prompt in [human-speak](../human-speak/SKILL.md), and write the body for a lay reader as before; put files, commands, and verification material in the "details for AI" section at the end, while conditions the user must know before deciding (for example, an option requires data to be complete before it can be used) stay in the body next to the options, so AI readers can still implement and verify from it (when dispatching `roles.pr_writer` to write the brief, attach this writing prompt from that file via tool or manually).
   - **Publication done criteria**: After the supervisor reads the full text and verifies it, publish with the Artifact tool (reuse the original link if the file path is unchanged), paste the link in chat, and explain the main storyline in a few plain lines. Before sending to the user, per the readability item in [verification.md](../coding-compass/references/verification.md), dispatch a reviewer with no project background to read it once; the supervisor reading it does not substitute for that.
2. **The user asks questions first.** After pasting the link, ask the user to read it and ask questions. This step answers only the user's questions and does not jump ahead to a Round of grilling; enter step 3 only when the user explicitly says they are done asking (or asks the AI to start asking).
3. **The AI grills round by round.** Grill round by round per the design tree and Round rules below (the Round format stays the same); when a new decision changes the diagrams, update the document and republish the Artifact, saying in one chat line what changed; republishing does not repeat the review read.

**Direct grilling (optional old mode)**: Use only when the user explicitly asks for the old flow or the decision is tiny enough to settle in one round — skip steps 1–2 and start asking per the flow below; when expecting two or more rounds or 5 or more items, still draw diagrams per [Plan diagrams](#plan-diagrams).

Interview the user relentlessly until you reach a shared understanding. Map this as a **design tree**: every decision branches into the decisions that hang off it.

Work the tree in **rounds**. The **frontier** is every decision whose prerequisites are already settled: the questions you can ask _now_ without guessing at answers you haven't heard yet. In round 1, first settle what ships and what is out of scope, and for data size, speed target, or inputs/outputs ask only the items that would change the design (cite answers already on record instead of re-asking); for Python design topics, use the round-1 questions in [python-architecture-design](../python-architecture-design/SKILL.md#1-ask-first). Ask the whole frontier in one round: number each question and give your recommended answer. Then wait for the user's answers before the next round.

## Question format

Lead each round with a fixed header, then emit every frontier question in one shape. Use emoji as **structure anchors** and **question-type signals** — not decoration in every sentence.

**Round header:**

```
🔥 **Round N** · K questions
```

**Questions** (one type emoji before each number, separated by a horizontal rule):

```
<type> **Q1** - **<question title>**
<body — prose and/or multiple choices>

💡 <your recommended answer>

---

<type> **Q2** - **<question title>**
<body — prose and/or multiple choices>

💡 <your recommended answer>
```

**Round footer** (after the last question):

```
👇 Reply by number: `1) …  2) …  3) …`
```

### Type emoji (pick one that fits the decision)

| Type | Emoji | Use when |
|---|---|---|
| Scope / in-or-out | 🎯 | Boundary, YAGNI, what ships now |
| Trade-off | ⚖️ | A vs B, pick one path |
| Risk / failure | ⚠️ | What breaks, abuse cases, rollback |
| Naming / language | 🏷️ | Terms, glossary, how we say it |
| UX / UI | 👀 | What someone sees or clicks |
| Data / state | 🧩 | Model shape, transitions, schema |
| Cost / perf | ⚡ | Latency, money, scale |
| Auth / trust | 🔐 | Permissions, tenancy, secrets |
| Timing | ⏱️ | When, sequencing, milestones |
| Challenge | 🪞 | "Do you actually need this?" |
| Dependency | 🔗 | Blockers, prerequisites |
| Open / foggy | 💭 | Still ill-formed; need a direction |

Fixed skeleton (do not invent alternatives each round): `🔥` round · type emoji + `QN` · `💡` recommendation · `👇` reply prompt.

Keep the body text clean — at most one optional mood emoji in the round header line if it helps (e.g. a long session), never a spray of emoji inside the question body.

Word each question so "yes" accepts your recommended answer.

### Explain from zero (hard rule)

Write every round following [human-speak](../human-speak/SKILL.md), while keeping all technical details so AI readers can still implement and verify from the decisions (explain each term in plain language on first use; keep code names, file names, and numbers intact). Before the first round, tell the story from the start in a few short paragraphs: what the project is, what is already done, who does what, and what this decision is about. In every question, first say what the thing is and why it needs a decision, then give the options and the recommendation.

## Round loop

Each round the user answers reshapes the tree — settled decisions push the frontier outward and unblock questions that depended on them. Recompute the frontier and ask the next round. A question whose answer depends on another question still open in this round belongs to a _later_ round, not this one.

Finding _facts_ is your job, never the user's. When a frontier question needs a fact from the environment (filesystem, tools, etc.), dispatch a sub-agent to find it; don't ask the user for anything you could look up yourself. Don't block on it: a running exploration is an unsettled prerequisite, so only the questions downstream of it wait for the sub-agent to report; ask the rest of the frontier now. The _decisions_ are the user's: put each to them and wait.

The session is done when the frontier is empty: every branch of the design tree visited, nothing left silently assumed. Do not act on it until the user confirms you have reached a shared understanding.

## Plan diagrams

A plan diagram set contains one flowchart (in what order things happen) and one architecture diagram (which parts it consists of, and who hands what to whom), helping the user understand at a glance how the finished thing runs. Draw flowcharts top to bottom; in the overall roadmap and the construction-order diagrams, every box where someone does hands-on work states "uses: which role/purpose" (pure judgment or skip boxes do not need it; flowcharts explaining system runtime logic, like the example below, do not need it); when the plan is split into several larger stages, add a construction-order diagram for each stage, making clear what goes first, what runs in parallel, and who waits for whom. Under `grill-all` mode, `roles.pr_writer` writes them into the single-file HTML plan document; under direct grilling mode, a tiny matter that can be settled in one round needs no diagram, and diagrams are drawn only when expecting two or more rounds or 5 or more items to settle. If the nature of the plan truly calls for only one, draw one; usually draw two.

Write every box clearly per the writing requirements above: what it is, what it is responsible for, what it receives, what it hands off, and why it is defined this way. On the first appearance of a term, follow it immediately with a plain-language explanation; err on the side of detail rather than omitting it, but do not put file paths or code in boxes. Decided items use solid boxes, undecided items use dashed boxes (with `classDef pending stroke-dasharray` styling) and state the recommended option and this round's question number in the box. Decision numbers `D01`, `D02` stay unchanged throughout; question numbers `Q1`, `Q2` are renumbered each round.

Follow the template [plan-diagram-example.html](assets/plan-diagram-example.html) for style and level of detail. Publish the finished HTML with the Artifact tool (as long as the file path is unchanged, republishing uses the same link), then paste the link in chat. Publish the first version before round 1 begins, and afterwards update only when a new decision changes the diagrams, saying in one chat line what changed. Diagrams cannot be seen in a terminal or over SSH, so when publishing the first version and the final version, explain the diagram's main storyline in a few lines in chat; if drawing fails, do not let it block the Q&A; keep going as usual. Diagrams only aid understanding; the user-confirmed decisions and the spec body are authoritative.
