# Definition of Ready and Definition of Done

## Definition of Ready (a story can enter a sprint when)
- It is written as "As a … I want … so that …" and linked to at least one requirement.
- It has acceptance criteria in Given/When/Then form that a tester could run.
- It is estimated, and small enough to finish within one sprint.
- Dependencies, designs and open questions are resolved or explicitly listed.

## Definition of Done (a story is done when)
- Code is merged to the main branch through a reviewed pull request.
- Lint, format and type checks pass with no new warnings.
- Unit tests cover the new behaviour; overall coverage stays at or above the project minimum (default 80%).
- Integration or end-to-end tests cover each acceptance criterion.
- Database changes ship as reviewed Alembic migrations with a working downgrade, or a written reason why not.
- No new critical or high findings from dependency audit, SAST or secret scan (or each one is triaged).
- API changes are reflected in the OpenAPI spec and the generated frontend client.
- User-facing changes have a changelog entry; docs are updated where behaviour changed.
- The change is deployed to staging and passes the smoke test.
