# Git workflow

Default strategy: **GitHub Flow** (short-lived branches off `main`, merged by pull request).

## Branches
- `main` is always releasable and protected: no direct pushes, at least one approving review, CI green.
- Branch names: `<type>/<TASK-KEY>-<short-slug>`, e.g. `feature/TASK-12-login-form`, `fix/BUG-7-null-total`.
  Types: `feature`, `fix`, `chore`, `docs`, `refactor`, `test`, `hotfix`, `release`.
- Hotfixes branch from the release tag (`hotfix/1.2.1`) and merge back to `main`.

## Commits: Conventional Commits
`<type>(<scope>)!: <summary>` with types `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`,
`ci`, `chore`, `revert`. `!` or a `BREAKING CHANGE:` footer marks a breaking change.
Put the task key in the footer: `Refs: TASK-12`.
Version bumps are derived from these: `feat` → minor, `fix`/`perf` → patch, breaking → major.

## Pull requests
- One story or fix per PR; keep it reviewable (aim for under 400 changed lines).
- The description links the story, lists how it was tested, and notes migrations or config changes.
- Squash-merge, using the PR title as a Conventional Commit message.

## Tags and releases
- Releases are tagged `vMAJOR.MINOR.PATCH` (SemVer); release candidates `vX.Y.Z-rc.N`.
- Tags are created only by the release process, never by hand.
