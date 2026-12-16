# ERP Map

ERP Map is a prototype for displaying Singapore's Electronic Road Pricing (ERP) gantries and updating their rate labels. It currently uses Google My Maps to test how rate changes appear on the map, and carries a public LTA/data.gov.sg/OSM data pipeline that turns the published rate table and gantry geometry into curated, deterministic datasets.

## Install

Requires Python 3.11 or newer.

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
```

This provides the `erpmap` CLI (also runnable as `python3 -m erpmap`), the pipeline commands (`erp-fetch`, `erp-join`, `erp-curate`, `erp-validate`, `erp-pdf-rates`, `erp-preview-map`), `erpmap-sync` and `generate-erp-icons`. Pillow is pinned exactly because the committed icons are only byte-reproducible with the pinned release.

## My Maps prototype

- `erpmap` inspects an editable map and checks or updates one existing `current_rate` field (or the description field). Use `--browser` with your signed-in Chrome on macOS. `set-rate` previews the change by default and writes it only with `--apply`, then fetches the saved rate.
- `python3 -m erpmap.browser` is the Apple Events transport underneath `--browser`: it finds an open editor tab or opens the requested map, injects the snippet and runs one phase (`inspect` / `change` / `field`). It requires Chrome's View > Developer > "Allow JavaScript from Apple Events" toggle.
- `src/erpmap/web/rate.js` is a Chrome DevTools snippet for the My Maps editor. It provides `erpMyMaps.inspect()` to list layers and markers and `erpMyMaps.setRate()` to check the current rate before writing a change.
- `generate-erp-icons` writes the directional badge set to `assets/erp-icons/`: a blue-and-white ERP badge with an upright label and an arrow for each of 16 compass bearings. Rerun it to change the design; `manifest.json` maps each file to its bearing.

Use a map you have permission to edit. Keep account and session data, private map and device identifiers, and measurement artifacts local. The My Maps tools depend on the editor's internal format and may need updates if it changes.

### Python session on macOS

Sign in to Google Chrome with an account that can edit the map. Open the map in its editor and enable Chrome's **View > Developer > Allow JavaScript from Apple Events**. If macOS asks for Automation access, allow your terminal app to control Chrome.

```sh
erpmap --browser inspect MAP_ID
erpmap --browser set-rate MAP_ID \
  --layer LAYER_ID --marker MARKER_ID --from '$2' --to '$3'
```

Use the map ID from the editor URL and get the layer and marker IDs from `inspect`. Add `--apply` to the `set-rate` command to save the rate. The runner uses Apple Events to execute the snippet in the editor tab. Chrome handles the authenticated requests. The transport can also be driven directly:

```sh
python3 -m erpmap.browser inspect --map-id MAP_ID
python3 -m erpmap.browser change --map-id MAP_ID \
  --layer LAYER_ID --marker MARKER_ID --from '$0' --to '$2'
```

### Session limits

The legacy `--cookies` option accepts a private Netscape cookie jar. In local testing, the editor rejected copied session cookies over `urllib`, `curl`, and `curl_cffi` with Chrome impersonation. A dedicated Chrome profile reopened via Playwright and stock Chrome CDP landed on Google sign-in in both headed and headless mode. The test did not establish why the dedicated browser lost access. Chrome 136 and later restrict remote debugging of the default Chrome profile. [Chrome remote debugging documentation](https://developer.chrome.com/blog/remote-debugging-port)

## Public data pipeline

The pipeline reads public LTA DataMall datasets, the data.gov.sg mirror and OpenStreetMap, and writes curated outputs to `data/erp/`. All steps are standard-library-only and deterministic: same pinned inputs produce byte-identical outputs.

```sh
# Verify or fetch pinned source artefacts (ledger: data/erp/fetch-ledger.jsonl)
erp-fetch --mode check
erp-fetch --mode fetch --promote      # accept new hashes explicitly
erp-fetch --mode offline              # verify cached copies only

# Parse the LTA 1PCU rate PDF into per-gantry schedules
erp-pdf-rates --out data/erp/gantry-rates-2026-11-23.json

# Join the rates spine onto gantry geometry (rules: docs/erp-join-rules.md)
erp-join --fetch
erp-curate --sf-dir /path/to/ERPGantry_Sep2026

# Re-run the join in a scratch dir and compare against the previous report
erp-validate
```

Fetched artefacts and validation reports are cached under `cache/` (regenerable, gitignored). Match rules live in [docs/erp-join-rules.md](docs/erp-join-rules.md); the rates spine expires with the gantries on 1 Jan 2027 (ERP 2 / GNSS).

## All-ERP preview map

[examples/all-erp-preview.kml](examples/all-erp-preview.kml) previews the product at scale: one [ERP] badge marker (blue-and-white badge, upright "ERP" label, white arrow along the assumed travel direction) per rates-spine gantry with verified geometry, placed at the midpoint of its gantry line, with the rate schedule and position evidence in each placemark. Regenerate it with `erp-preview-map` (deterministic; spine ids without verified geometry are never placed — they go to a local gap report under `notes/research/`, gitignored). To preview in Google My Maps, import the KML via **Create map > Import** in a map you own — the import is a separate manual step and nothing here touches a live map. Icon bearings are an unverified preview default (travel assumed perpendicular to the transverse gantry line); see the module docstring in `src/erpmap/pipeline/preview_map.py`.

## Sync pipeline

`erpmap-sync` keeps one My Maps layer in sync with a desired-feature spec, through the signed-in Chrome tab (Apple Events + in-tab authenticated fetch; no credentials stored, no cookie jar):

```sh
# Plan (default mode): read the live model, print the diff, write nothing.
erpmap-sync plan --map-id MAP_ID --layer LAYER_ID --from-kml FILE
erpmap-sync plan --map-id MAP_ID --layer LAYER_ID --from-joined

# Apply: canary gate, then the diff in batches of at most 25 features,
# each batch followed by a model re-read asserted against the plan.
erpmap-sync apply --map-id MAP_ID --layer LAYER_ID --from-kml FILE --protect ICON_LAYER_ID
```

- **Spec sources (points-only).** `--from-joined` builds one point per placed rates-spine gantry at its line midpoint (the production refresh): every feature carries the approved E|R|P sign-plate icon (`assets/erp-icons/erp-sign-plate.png`) at scale 0.15 with a display-space-center anchor and a compact base-rate description (charged windows only, consecutive same-rate bands collapsed into one range, weekday-only "no ERP on Sat, Sun & public holidays" footer); `--icon-file`/`--icon-scale` override the plate look. `--from-kml` builds features from a KML's point placemarks (design test); LineString placemarks are skipped with a counted note — lines are not a product requirement, and the KML importer remains the manual path for any line geometry. Point features get their per-feature custom-icon style entries (base64 PNG without a `data:` prefix, anchor, scale) written through the same pipeline. `erpmap-sync wire-test --experiment point-single|points-batch` runs the contained probes on an empty test layer with cleanup and verdict notes.
- **Canary gate (always before any write).** A fresh xsrf token per write batch, the mutate protocol version derived per map from the model (never hardcoded), target-layer shape checks (marker slot 17, style slot 6), and containment: writes go only to `--layer`, every other layer is untouched, and `--protect` names layers that must exist and keep their marker counts. Any drift aborts loudly before the POST.
- **Readback.** Every batch is followed by a full model re-read asserted against the plan (ids, names, descriptions, rates, geometry, icon hashes/anchor/scale, protected-layer counts, exact marker set), plus one KML export diff at the end (freshly written features may lag the export — recorded, not failed).
- **Automation posture.** The scheduled, unattended job is `plan` only (read-only canary). `apply` is human-gated: run it yourself after reviewing the plan. The tools use the My Maps editor's internal mutate format and may need updates if it changes; keep write volume at human-edit scale.

## Vehicle-class layers (multipliers)

The LTA 1PCU base-rate table publishes one base rate per gantry plus a multiplier for each other vehicle class: **Motorcycle ×0.5**, **Passenger car / taxi / light goods vehicle ×1.0** (the base rate itself), **Heavy goods vehicle ×1.5**, **Very heavy goods vehicle ×2.0**. `--vehicle-class` renders rates for one class — base rate × that class's factor — so you can run one My Maps layer per class:

```sh
# Per-class preview KML. With --vehicle-class and no --out, the KML is written to
# examples/all-erp-preview-<class>.kml, so the committed car-rate preview is never
# overwritten; pass --out to choose the path.
erp-preview-map --vehicle-class motorcycle
erp-preview-map --vehicle-class hgv --out /tmp/erp-hgv.kml

# One layer per class: create a layer for each class in the editor, then sync it with
# that class's rates. plan is the read-only canary; apply is human-gated.
erpmap-sync plan  --map-id MAP_ID --layer MOTORCYCLE_LAYER --from-joined --vehicle-class motorcycle
erpmap-sync apply --map-id MAP_ID --layer MOTORCYCLE_LAYER --from-joined --vehicle-class motorcycle
```

The four classes and their short aliases (`car`, `pcu`/`taxi`/`lgv`, `moto`/`motorbike`, `hgv`/`truck`/`lorry`, `vhg`/`bigbus`) live in [`src/erpmap/vehicle_classes.py`](src/erpmap/vehicle_classes.py), which canaries the rates artefact's `vehicle_factors` block — a future PDF that adds, renames or drops a class fails loudly instead of being silently dropped or guessed. Class rates are base × factor, exact to the cent for the published $0.50-step base rates; tap cards and placemarks name the class and state its multiplier, so a scaled number is never misread as the published base rate. With no `--vehicle-class`, every surface renders the car base rate exactly as before. `--vehicle-class` applies to `--from-joined` specs only.

## Tests

Standard-library `unittest` only, no extra dependencies; run from the repo root with the editable install active:

```sh
.venv/bin/python -m unittest discover -s tests
```

The suite checks that every module imports and compiles, the example KML parses, path constants resolve, icon generation is deterministic and reproduces the committed `assets/erp-icons/` byte-for-byte, and every entry point answers `--help`.

## Code standards

Style and hygiene are machine-checked: ruff (check + format, 120 columns) for Python, ESLint's recommended rules for the one browser snippet, and pre-commit hooks (including a ~1 MiB large-file guard) for everyone committing. The `lint` workflow runs the same tools on every pull request to `dev`. [docs/CODING_STANDARDS.md](docs/CODING_STANDARDS.md) covers the judgement calls: determinism rules, stdlib-first pipeline code, loud error handling, privacy hygiene, and how to run every check locally.

## Repo layout

```
src/erpmap/            Python package (installed by pip install -e .)
  cli.py               erpmap CLI: subcommands, flags, JSON output
  client.py            My Maps editor client: session, parsing, writes
  browser.py           Apple Events transport (python3 -m erpmap.browser)
  sync.py              erpmap-sync: points-only plan/apply sync pipeline for a My Maps layer
  web/rate.js          browser snippet for the My Maps editor
  icons.py             generate-erp-icons: directional badge set
  paths.py             repo-root resolution for repo-local data paths
  pipeline/            public-data pipeline: fetch, pdf_rates, join,
                       curate, curation_candidates, validate
tests/                 stdlib unittest smoke suite
docs/                  design notes, join rules, coding standards
examples/              example KML
data/erp/              published public-data outputs (CSV/JSON/ledger)
assets/erp-icons/      generated icons + manifest.json
cache/                 local pipeline scratch (gitignored, regenerable)
```

## Privacy

This repository is public. Local-only material never belongs here: working notes (`notes/`), app-analysis and reverse-engineering artifacts, raw observation data, and anything derived from signed-in Google sessions are kept out of the repo and covered by `.gitignore`. Never commit map IDs, account or session material, device identifiers, or private absolute paths. The pipeline tools touch no live My Maps map and store no credentials.

## Planned app

The planned standalone map will show the direction each gantry applies to alongside its rate. Start with the [directional gantry design](docs/directional-gantries.md) and [example KML](examples/directional-gantry.kml). The standalone app and deployment configuration are still to be built.

## CI and previews

Every pull request targeting `dev` and every push to `dev` runs the [CI workflow](.github/workflows/ci.yml):

- **Tests** — installs the package on Python 3.12 and runs the full `unittest` suite, including the icon determinism tests. Determinism claim: icon generation is byte-identical across runs on the same machine, `manifest.json` is byte-identical everywhere, and the PNG assets match the committed icons within a pixel-similarity threshold (mean per-channel difference ≤ 8/255) because system-font rendering drifts slightly between OS builds. The macOS system font used for the badges is proprietary and deliberately not vendored; Pillow is pinned exactly.
- **Preview bundle** — regenerates a deterministic, offline preview of [examples/directional-gantry.kml](examples/directional-gantry.kml) with `python3 -m erpmap.preview` (standard library only: no network, no map tiles, no external services). The bundle contains a static SVG of every feature, a copy of the icon contact sheet, a KML validation report (feature count, geometry types, polygon ring closure, styleUrl resolution) and a SHA-256 manifest. The same commit always produces a byte-identical bundle; the job summary lists the contents with their hashes plus the validation and icon-gate results.

To preview a PR: open the run in the **Actions** tab, download the **erp-preview** artifact under **Artifacts** at the bottom of the preview job, unzip it and open `directional-gantry.svg` in a browser. The SVG uses a schematic projection (each axis scaled to the bounding box, north up): it shows feature layout and styling, not geographic proportions.

The generator also runs locally:

```sh
.venv/bin/python -m erpmap.preview --out cache/preview
```
