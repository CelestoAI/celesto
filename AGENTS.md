# Celesto

Celesto gives AI agents disposable computers. Each sandbox is a lightweight
virtual machine that starts in seconds, can run code, browse the web, and
perform system-level tasks, then disappears without affecting the host.

## Development

See [contributor checks](CONTRIBUTING.md#core-package) for local verification.

### Testing rules

- Never write unit tests after you write code. If an isolated test is needed,
  design it before implementing the behavior.
- Highly prefer end-to-end tests as the sole testing mechanism. Use them to
  verify complex features through the real user path. At the end of each
  end-to-end test, produce a verifiable, repeatable artifact of the result.
- If you must test a system in isolation, first write down all the ways it
  could fail, then write the code. Keep an isolated test only when it catches
  a real bug the end-to-end tests would miss.

For guest-agent or image changes, follow the
[image release checklist](CONTRIBUTING.md#guest-agent-and-published-images).

### CLI design

Choose command names that identify the resource and then the action, as in
`celesto browser start`. Discuss proposed top-level aliases with maintainers.

## Writing

- Use progressive disclosure: begin with the essential information and add
  complexity only when the reader needs it.
- Lead with what the user can do and why it matters, not implementation
  details.
- Write the first paragraph of every page in plain English without jargon.
- Assume no prior knowledge. The reader may be a beginner engineer or a
  non-developer.
- Introduce only concepts the page needs. Explain technical terms immediately
  in simple language.
- Prefer short, concrete sentences over dense explanations.

### Errors and warnings

Treat every user-facing error or warning as product copy, including CLI output,
panels, JSON `error` payloads, and JSON `warnings` entries.

Each message must:

- State the fact in plain English. Avoid internal terms such as "mount",
  "host", "tap device", and "validator", even when they appear in flag names.
- Give the exact recovery command with the actual sandbox name, not a
  placeholder.
- Stay short. Prefer one sentence; use two only when necessary.
- Avoid state-dependent consequences you cannot guarantee. State the problem
  and recovery, then let the user judge the impact.
- Be self-contained. Do not put recovery guidance only in human output or a
  separate hint that JSON consumers will not receive.

Bad—uses internal vocabulary and gives no recovery path:

```text
workspace mount missing on host: /Users/aniket/conductor/workspaces/Celesto/lome
```

Bad—too long and incorrectly claims that a running sandbox cannot start:

```text
This sandbox was set up to share the folder '...' with you, but that
folder no longer exists on your machine. The sandbox cannot start
until you put the folder back, or delete the sandbox with
'celesto sandbox delete sbx-einstein'.
```

Good—short, always true, and actionable:

```text
Shared folder is missing on your machine:
'/Users/aniket/conductor/workspaces/Celesto/lome'. Restore it, or run
'celesto sandbox delete sbx-einstein' to remove the sandbox.
```

## Skill routing

Choose a skill from the current session's available catalog when it matches
this task. Invoke it through the agent's skill interface when provided;
otherwise read its listed `SKILL.md` and follow the applicable instructions.
Do not assume a slash command or a skill from another installation is available.

- Product ideas/brainstorming → `office-hours`
- Strategy/scope → `plan-ceo-review`
- Architecture → `plan-eng-review`
- Design system/plan review → `design-consultation`; use `plan-design-review` when available
- Full review pipeline → `autoplan` when available; otherwise apply the relevant available planning and review skills
- Bugs/errors → `investigate`
- QA/testing site behavior → `qa` or `qa-only`
- Code review/diff check → `review`
- Visual polish → `design-review`
- Ship/deploy/PR → `ship` or `land-and-deploy`
- Save/resume progress → `context-save` / `context-restore` when available; otherwise use a concise handoff and read that handoff when resuming
- Backlog-ready spec/issue → `spec`

If a listed skill is unavailable, use the repository's documented workflow
within the user's scope. Do not install or modify gstack as an implicit fallback.
