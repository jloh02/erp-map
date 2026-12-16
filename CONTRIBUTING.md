# Contributing

Content rules (determinism, privacy, error handling, testing) live in
[docs/CODING_STANDARDS.md](docs/CODING_STANDARDS.md). This file covers process.

## Before you open a PR

Run the local checks and make them all pass:

```sh
.venv/bin/ruff check .
.venv/bin/ruff format --check .
npm run lint
.venv/bin/pre-commit run --all-files
.venv/bin/python -m unittest discover -s tests
```

CI enforces the comment ban: no comments or docstrings in any file. Put
rationale in commit messages and PR descriptions instead.

## PR discipline

- Keep PRs small and focused on one change.
- Fill in the pull request template completely.
- Commit subjects are imperative and match repo history, e.g.
  `erpmap-sync: shrink default plate icon 25% on markers`.

## Review conventions

- Reviewers prefix findings with severity: `Nit:`, `Optional:`, `FYI:`.
  The prefixes separate blocking feedback from non-blocking suggestions.
- If a reviewer does not understand the code, the author simplifies the
  code first — never responds by adding a comment.

## TODO policy

No `TODO`/`FIXME` comments — GitHub Issues are the only place for follow-ups.

## Dependencies

- Exact pins only; no version ranges.
- Pillow must never be auto-bumped; dependabot ignores it.
- Adding a dependency requires written justification in the PR (stdlib-first).
