# Coding standards

How this repository keeps its code tidy, its outputs reproducible, and its
public surface private. The mechanical rules are enforced by tooling (ruff,
ESLint, ast-grep, the comment-ban checker, pre-commit, the `lint` workflow);
the judgement rules are here.

## Purpose

ERP Map is a public repository with two working surfaces: a My Maps
rate-label prototype and a public-data pipeline. The standards below exist
to protect three things in order of priority:

1. **Privacy** — nothing private ever enters the repository.
2. **Determinism** — same inputs always produce byte-identical outputs.
3. **Readability** — one consistent style, checked by machines, not debates.

## The comment ban

**No comments and no docstrings in any tracked file.** Python `#`,
JavaScript `//`, YAML/TOML `#`, markdown HTML comments, `.gitignore` `#`,
shebangs — all banned, with no exceptions and no allowlist.

Why: self-documenting code. Names, structure, and tests carry the meaning;
comments rot and eventually lie. When code is not clear enough to explain
itself, the code gets made simpler — it does not get annotated. Rationale
lives in four places, never in the file itself:

- the PR description (what & why),
- GitHub issues (follow-ups — there are no TODO/FIXME comments),
- this document (policy-level why),
- tests (behavioural invariants).

Enforcement, three layers:

| Gate | Covers | Where it runs |
| --- | --- | --- |
| `scripts/check_no_comments.py` (stdlib: `tokenize` + `ast`) | Python comments and docstrings, TOML, `.gitignore`, markdown/KML/XML | pre-commit hook `no-comments`; CI lint job; unittest `tests/test_no_comments.py` |
| ast-grep (`sgconfig.yml` + `rules/`, `kind: comment`) | Python, JavaScript, YAML comments | CI lint job (`npx ast-grep scan --error --no-ignore hidden`) |
| review | comments inside YAML block scalars (inline shell/python in workflow `run:` steps) — invisible to both gates above | PR review |

ast-grep needs the Node toolchain, so like ESLint it is CI-enforced rather
than a pre-commit hook; locally run it after `npm ci`.

Suppression policy: `# noqa` comments are banned. When a lint rule must be
silenced in a file, use `[tool.ruff.lint.per-file-ignores]` in
`pyproject.toml` and record the reason in this document. Current entries:

- `src/erpmap/browser.py` → `E501`: the file embeds AppleScript templates in
  f-strings; wrapping a line would insert newlines into the generated
  AppleScript and change behaviour.

## Determinism

- **No timestamps or randomness in committed outputs.** Everything under
  `data/erp/` and `assets/` must be reproducible from pinned inputs alone.
  Timestamps belong in provenance logs (`data/erp/fetch-ledger.jsonl`) or in
  local-only artefacts (`cache/`, `notes/`), never in a dataset or asset.
- **Pin dependencies exactly.** `Pillow==13.0.0` in `pyproject.toml` is not
  a suggestion: the committed icons are only byte-reproducible with that
  release, and Dependabot is configured to never bump it. Dev tools are
  pinned too (ruff and pre-commit versions in the `lint` workflow and
  `.pre-commit-config.yaml`; ESLint and ast-grep via `package.json` and the
  committed `package-lock.json`).
- **Assets are generated, then committed, then verified.** Change the
  generator (`generate-erp-icons`), rerun it, and let the test suite prove
  the new bytes are still deterministic. Never edit `assets/erp-icons/`
  PNGs by hand.
- **The preview basemap is generated, pinned, and verified.**
  `assets/preview/sg-basemap.geojson` is produced by
  `scripts/clip_basemap.py` from a Natural Earth release whose SHA-256 is
  recorded in the asset's own properties; regenerate it by rerunning the
  tool against the same pinned source. Never hand-edit the clip.
- **Period datasets are versioned by date, not edited in place.** A new
  revision of LTA data is a new dated file plus updated pins; the old file
  stays as history. The current spine expires with the gantries on 1 Jan
  2027 (ERP 2 / GNSS).
- **Fetched artefacts are hash-pinned.** `erp-fetch` verifies sha256 before
  use; a new hash is accepted only explicitly via `--promote`.

## Pipeline code: stdlib first

The pipeline (`src/erpmap/pipeline/`) is deliberately standard-library-only:
`csv`, `json`, `hashlib`, `urllib`, `struct`, `zipfile`, `math`. The single
sanctioned exception is `icons.py` (pinned Pillow for raster work). Adding
any runtime dependency requires a written justification in the PR: what it
saves, what it adds, and why the stdlib cannot do the job. Dev tools follow
the same pin-and-justify rule: ruff, pre-commit, ESLint, and ast-grep are
pinned exactly, and ast-grep earns its place as the only syntax-aware
comment-ban gate.

## Error handling

- **Fail loudly.** A wrong or missing input must stop the run with an
  actionable message, not produce a plausible wrong answer. Pipeline tools
  exit non-zero with `fatal:`/verdict messages; `erp-fetch` records a
  per-source status (recoverable, broken, mismatch) in its ledger and
  exits 3 whenever any source is not ok.
- **Type your errors.** Library code raises domain errors (`MyMapsError`,
  `BrowserTestError`, `SyncError`) that CLI boundaries translate into
  messages; do not leak raw tracebacks, cookie-jar contents, or private
  paths into output.
- **No silent fallbacks.** If a source is unavailable, say so and stop —
  never substitute a cached guess, an empty default, or a guessed match.
  Ambiguity is reported (`ambiguous`, `unplaced`), never resolved by fiat.
  Crosswalk rows are human evidence: tools may seed blanks, but only a
  person fills `evidence` and `reviewed_on`.
- **Validate after mutating.** `erp-validate` re-runs the join in a scratch
  directory and compares against the previous report; invariants that break
  are reasons to stop, not warnings to ignore.

## Privacy hygiene

This repository is public. Before pushing, run the repo privacy grep over
tracked files (excluding `.gitignore`) and confirm it returns nothing. It
looks for three classes of leak:

1. **Reverse-engineering material** — anything derived from analysing the
   Maps app. The local-only directories are exactly the ones `.gitignore`
   excludes (`maps-*` analysis directories, `notes/`, raw observation data,
   `cache/`); treat that file as the authoritative list and never move any
   of it into the repo, even temporarily.
2. **Map and account identifiers** — My Maps IDs (the `mid=` values from
   editor URLs), layer/marker IDs tied to a real map, account emails,
   device identifiers, cookies, or session material. Examples in docs and
   tests use placeholders only.
3. **Private absolute paths** — home-directory or maintainer-specific paths
   in code, docs, or committed data.

If a leak is found, stop: remove it, and if it was ever committed, treat the
history as compromised and rotate whatever the material exposes.

## Testing

- **Standard-library `unittest` only** (same dependency rule as the
  pipeline). Run from the repo root with the editable install active:

      .venv/bin/python -m unittest discover -s tests

- The suite is a smoke net: every module imports and compiles, data files
  parse, paths resolve, icon generation is deterministic and matches the
  committed assets, every console entry point answers `--help`, and
  `tests/test_no_comments.py` runs the ban checker over the whole repo.
- New behaviour gets a test in the same PR. Determinism claims (byte-stable
  outputs) are tested, not asserted in prose.
- **Map-facing changes are validated end to end on the test layer.** The unit
  suite proves the logic; it cannot prove a change lands correctly in the
  editor. Anything that affects what appears on a map is deployed start to
  finish before it counts as done: `erpmap-sync plan` (the read-only diff)
  against a dedicated My Maps test map, then `apply`, then confirm the real
  markers and descriptions. The test map's map/layer IDs are session
  material — local-only, never committed (see Privacy hygiene) — and `apply`
  stays human-gated.

## Naming and style

- Python: `snake_case` modules and functions, `UPPER_CASE` constants,
  `_leading_underscore` for internals. With docstrings banned, the module
  name and the public function signatures carry the contract; module purpose
  and caveats go in `docs/USAGE.md` or this document.
- Line length 120, enforced by ruff (`pyproject.toml`); ruleset
  `E,F,W,I,UP,B,SIM`. `ruff format` is the canonical formatter — do not
  hand-format against it.
- JavaScript: only `src/erpmap/web/rate.js` and `eslint.config.js`, linted
  by ESLint's recommended rules (flat config), no plugins, no build step,
  no runtime dependencies.

## Running the checks locally

```sh
# One-time setup
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/pip install ruff==0.17.7 pre-commit==4.7.0
.venv/bin/pre-commit install        # hooks on every commit, incl. the comment ban
npm ci                              # ESLint + ast-grep pins (needs Node 20.19+/22.13+/24+)

# Before every push
.venv/bin/ruff check .
.venv/bin/ruff format --check .
npm run lint
npx ast-grep scan --error --no-ignore hidden
.venv/bin/pre-commit run --all-files
.venv/bin/python -m unittest discover -s tests
# plus the privacy grep described above — the CI lint workflow does not
# repeat it, because the patterns themselves must not be committed.
```

The `lint` workflow (`.github/workflows/lint.yml`) runs the same tool
versions on every pull request to `dev`, so a green local run should mean a
green PR.

## Known caveats

Wire-protocol and rendering facts that used to live in comments; they are
collected here and asserted in tests where possible.

- My Maps mutate protocol: the protocol version is read from
  `metadata[5][6]` of the editor payload (`data[0][5][6]`), defaulting to 1
  when absent; never hardcode it per map — derive it (see `src/erpmap/sync.py`
  and `src/erpmap/web/rate.js`).
- Icon rendering: `icons.py` draws with the macOS system font
  (`/System/Library/Fonts/Supplemental/Arial Bold.ttf`), which Linux runners
  lack; single-machine generation is byte-identical, cross-machine rendering
  drifts slightly and is gated by a pixel-similarity threshold in
  `tests/test_icons.py`.
- Preview map icon bearings assume travel perpendicular to the transverse
  gantry line; this is an unverified preview default, not survey data
  (see `docs/USAGE.md` and `docs/directional-gantries.md`).
- The My Maps editor endpoint redirects non-browser clients to sign-in, so
  `client.py` spoofs a Chrome User-Agent; the Apple Events transport in
  `browser.py` reads and stores no credentials, and a rate change is
  restored by re-running the same command with `--from`/`--to` swapped.
- Pipeline tools need a source checkout: `paths.REPO_ROOT` resolves from
  the checkout or an editable install; a wheel in site-packages has no
  repo around it.
- My Maps applies custom-icon anchors in display space (post-scale); at
  scale ≠ 1 a native-space center clamps to the icon edge and reads as
  "the point shifts on zoom", so the default anchor is the display-space
  center (empirically derived 2026-12-15).
- Wire operations proven for geometry are add + delete only;
  `updatefeatures` is proven for fields only, so geometry drift is applied
  as a delete+add pair (`sync.py`).
- `icons.py` draws at a 4× supersample and LANCZOS-downscales for smooth
  edges; `BADGE_BLUE` (#1967D2) is Google blue and `PLATE_BLUE` is the
  sign blue of the reference gantry plate.
