# Scenario routing

Read this only when the default implementation flow lacks input or needs a specialized skill. After choosing, load that skill's original text; its steps are not copied here.
When a skill is missing, report it and give the currently executable approach with the same scope.

| Gap | Choice | Completion evidence |
|---|---|---|
| Behavior or scope not made clear | grilling (default grill-all mode); check project material first if available | Only trade-offs the user must decide remain |
| Unfamiliar library, API, or version limits | research, preferring official docs and source code | Facts have sources; unknowns are marked |
| Design debate needs measurement | prototype, with explicit logic or UI branch | Experiment record for the specified question |
| Repeated repair fails, root cause unclear | diagnosing-bugs | Comparison of the original failure and minimal reproduction |
| New Python repository or package, or changing cross-module contracts, persistent formats, or hard-to-reverse boundaries | python-architecture-design (not needed for local implementation within an existing design) | Minimal boundaries, interfaces, and implementation order |
| Other module responsibilities or interfaces need a trade-off | codebase-design; for multiple interface options read its DESIGN-IT-TWICE.md | Candidate differences, costs, and preferred choice |
| Domain term meanings conflict | domain-modeling | Names, meanings, and boundaries agree |
| Requirements need saving across sessions | to-spec (if available) | Faithfully records settled decisions and open items |
| Tool, directory, or personnel switch | handoff (if available) | The successor can find evidence and the next step |
| User asks for a process retrospective | retro (if available) | Improvement suggestions supported by first-hand records |
| User explicitly asks for long-term learning | guided-learning | Learning goal and first exercise are clear |

Ready tasks return to the [task map](plan-format.md).
When the user only wants a copyable prompt, provide the goal, known inputs, scope, validation, and completion criteria, and add the loading sentence only for the chosen skill.
