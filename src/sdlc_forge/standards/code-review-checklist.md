# Code review checklist

**Correctness**
- Does the change do what the story's acceptance criteria say, including edge cases and error paths?
- Are inputs validated at the boundary (API schemas, form validation)?
- Are database writes transactional where they need to be? Any N+1 queries?

**Design**
- Does it follow the layering: router → service → repository → model? No business logic in routers.
- Is new code in the right module, with no duplication of existing helpers?

**Security**
- No secrets, tokens or credentials in code, tests or logs.
- Authorization is checked for every new endpoint, not only authentication.
- No string-built SQL, no unsafe HTML rendering, no shell commands from user input.

**Tests**
- New behaviour has unit tests; acceptance criteria have integration or e2e tests.
- Tests are deterministic (no sleeps or real network calls; time and randomness are controlled).

**Operations**
- Migrations are reversible or the PR explains why not; large tables are migrated safely.
- New config has defaults and is documented; logs are structured and useful; errors are observable.

**Docs**
- Changelog entry for user-facing changes; README/API docs updated if behaviour changed.
