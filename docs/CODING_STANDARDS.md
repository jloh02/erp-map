# Coding standards

How this repository keeps its code tidy, its outputs reproducible, and its
public surface private. The mechanical rules are enforced by tooling (ruff,
ESLint, pre-commit, the `lint` workflow); the judgement rules are here.

## Purpose

ERP Map is a public repository with two working surfaces: a My Maps
rate-label prototype and a public-data pipeline. The standards below exist
to protect three things in order of priority:

1. **Privacy** — nothing private ever enters the repository.
2. **Determinism** — same inputs always produce byte-identical outputs.
3. **Readability** — one consistent style, checked by machines, not debates.

## Determinism

- **No timestamps or randomness in committed outputs.** Everything under
  `data/erp/` and `assets/` must be reproducible from pinned inputs alone.
  Timestamps belong in provenance logs (`data/erp/fetch-ledger.jsonl`,
  which records when fetches happened) or in local-only artefacts
  (`cache/`, `notes/`) — never inside a dataset or asset.
- **Pin dependencies exactly.** `Pillow==13.0.0` in `pyproject.toml` is not
  a suggestion: the committed icons are only byte-reproducible with that
  release. Dev tools are pinned too (ruff and pre-commit versions in the
  `lint` workflow and `.pre-commit-config.yaml`; ESLint via `package.json`
  and the committed `package-lock.json`).
- **Assets are generated, then committed, then verified.** Change the
  generator (`generate-erp-icons`), rerun it, and let the test suite prove
  the new bytes are still deterministic and explain any diff. Never edit
  `assets/erp-icons/` PNGs by hand.
- **Period datasets are versioned by date, not edited in place.** Rate
  tables and geometry snapshots carry their effective date in the filename
  (e.g. `gantry-rates-2026-11-23.json`). A new revision of LTA data is a
  new dated file plus updated pins; the old file stays as history. The
  current spine expires with the gantries on 1 Jan 2027 (ERP 2 / GNSS).
- **Fetched artefacts are hash-pinned.** `erp-fetch` verifies sha256 before
  use; a new hash is accepted only explicitly via `--promote`.

## Pipeline code: stdlib first

The pipeline (`src/erpmap/pipeline/`) is deliberately standard-library-only:
`csv`, `json`, `hashlib`, `urllib`, `struct`, `zipfile`, `math`. That is a
feature — the tools run anywhere Python runs, with no supply chain to audit.
The single sanctioned exception is `icons.py`, which uses pinned Pillow for
raster work. Adding any dependency (pipeline or tests) requires a written
justification in the PR: what it saves, what it adds, and why the stdlib
cannot do the job.

## Error handling

- **Fail loudly.** A wrong or missing input must stop the run with an
  actionable message, not produce a plausible wrong answer. Pipeline tools
  exit non-zero with `fatal:`/verdict messages; `erp-fetch` distinguishes
  recoverable (retry, exit 2) from broken (exit 3) failures.
- **Type your errors.** Library code raises domain errors (`MyMapsError`,
  `BrowserTestError`) that CLI boundaries translate into messages; do not
  leak raw tracebacks, cookie-jar contents, or private paths into output.
- **No silent fallbacks.** If a source is unavailable, say so and stop —
  never substitute a cached guess, an empty default, or a guessed match.
  Ambiguity is reported (`ambiguous`, `unplaced`), never resolved by
  fiat. Crosswalk rows are human evidence: tools may seed blanks, but only
  a person fills `evidence` and `reviewed_on`.
- **Validate after mutating.** `erp-validate` re-runs the join in a scratch
  directory and compares against the previous report; invariants that break
  are reasons to stop, not warnings to ignore.

## Privacy hygiene

This repository is public. Before pushing, run the repo privacy grep over
tracked files (excluding `.gitignore`) and confirm it returns nothing. It
looks for three classes of leak:

1. **Reverse-engineering material** — anything derived from analysing the
   Maps app: its packages, resources, or internal code. The local-only
   directories are exactly the ones `.gitignore` excludes (the `maps-*`
   analysis directories, `notes/` for working notes, raw observation data,
   and `cache/`); treat that file as the authoritative list and never move
   any of it into the repo, even temporarily.
2. **Map and account identifiers** — My Maps IDs (the `mid=` values from
   editor URLs), layer/marker IDs tied to a real map, account emails,
   device identifiers, cookies, or session material. Examples in docs and
   tests use placeholders only.
3. **Private absolute paths** — home-directory or maintainer-specific
   paths in code, docs, or committed data. Use repo-relative paths or
   documented `/tmp` scratch locations instead.

If a leak is found, stop: remove it, and if it was ever committed, treat
the history as compromised and rotate whatever the material exposes.

## Testing

- **Standard-library `unittest` only** (same dependency rule as the
  pipeline). Run from the repo root with the editable install active:

      .venv/bin/python -m unittest discover -s tests

- The suite is a smoke net, not a luxury: every module imports and
  compiles, data files parse, paths resolve, icon generation is
  deterministic and matches the committed assets byte-for-byte, and every
  console entry point answers `--help` without side effects.
- New behaviour gets a test in the same PR. Determinism claims (byte-stable
  outputs) are tested, not asserted in comments.
- **Map-facing changes are validated end to end on the test layer.** The unit
  suite proves the logic; it cannot prove a change lands correctly in the
  editor. Anything that affects what appears on a map is deployed start to
  finish before it counts as done: `erpmap-sync plan` (the read-only diff)
  against a disposable My Maps test layer, then `apply`, then confirm the real
  markers and descriptions. The test layer's map/layer IDs are session
  material — local-only, never committed (see Privacy hygiene) — and `apply`
  stays human-gated.

## Naming and style

- Python: `snake_case` modules and functions, `UPPER_CASE` constants,
  `_leading_underscore` for internals. Module docstrings state purpose and
  determinism/public-safety notes; functions get docstrings where the
  contract is not obvious from the signature.
- Line length 120, enforced by ruff (`pyproject.toml`); ruleset
  `E,F,W,I,UP,B,SIM`. `ruff format` is the canonical formatter — do not
  hand-format against it. The one standing exception is `browser.py`'s
  AppleScript templates (line-length ignore; see `per-file-ignores`).
- JavaScript: only `src/erpmap/web/rate.js`, linted by ESLint's
  recommended rules (flat config in `eslint.config.js`), no plugins, no
  build step, no runtime dependencies.
- Comments explain *why* (pins, thresholds, protocol quirks), not *what*.

## Running the checks locally

```sh
# One-time setup
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/pip install ruff==0.17.7 pre-commit==4.7.0
.venv/bin/pre-commit install        # hooks on every commit
npm ci                              # ESLint pin (needs Node 20.19+/22.13+/24+)

# Before every push
.venv/bin/ruff check .
.venv/bin/ruff format --check .
npm run lint
.venv/bin/pre-commit run --all-files
.venv/bin/python -m unittest discover -s tests
# plus the privacy grep described above — the CI lint workflow does not
# repeat it, because the patterns themselves must not be committed.
```

The `lint` workflow (`.github/workflows/lint.yml`) runs the same tool
versions on every pull request to `dev`, so a green local run should mean
a green PR.
