# Usage

Operational detail for ERP Map. Judgement rules and local checks: [CODING_STANDARDS.md](CODING_STANDARDS.md) · join match rules: [erp-join-rules.md](erp-join-rules.md) · gantry design and the planned standalone app: [directional-gantries.md](directional-gantries.md).

## Install

Requires Python 3.11 or newer: `python3 -m venv .venv`, then `.venv/bin/pip install -e .`.

This provides the `erpmap` CLI (also runnable as `python3 -m erpmap`), the pipeline commands (`erp-fetch`, `erp-join`, `erp-curate`, `erp-validate`, `erp-pdf-rates`, `erp-preview-map`), `erpmap-sync` and `generate-erp-icons`. Pillow is pinned exactly (`Pillow==13.0.0`) because the committed icons are only byte-reproducible with the pinned release; rasterizer/encoder drift between versions changes rendering slightly.

Tests are stdlib `unittest` only (no extra dependencies): run `.venv/bin/python -m unittest discover -s tests` from the repo root with the editable install active.

## My Maps prototype

`erpmap` inspects an editable map and checks or updates one existing `current_rate` field (or the description field). Use a map you have permission to edit. The tools depend on the editor's internal format and may need updates if it changes.

Before using `--browser` on macOS: sign in to Google Chrome with an account that can edit the map, open the map in its editor, enable Chrome's **View > Developer > Allow JavaScript from Apple Events**, and if macOS asks for Automation access, allow your terminal app to control Chrome.

```sh
erpmap --browser inspect MAP_ID
erpmap --browser set-rate MAP_ID \
  --layer LAYER_ID --marker MARKER_ID --from '$2' --to '$3'
```

Use the map ID from the editor URL; get layer and marker IDs from `inspect`. `set-rate` previews the change by default and writes only with `--apply`, then fetches the saved rate.

`--browser` drives `python3 -m erpmap.browser`, the Apple Events transport underneath: it finds an open editor tab or opens the requested map, injects the snippet and runs one phase (`inspect` / `change` / `field`). Chrome handles the authenticated requests; no credentials are stored. The snippet is `src/erpmap/web/rate.js`, a Chrome DevTools snippet providing `erpMyMaps.inspect()` (list layers and markers) and `erpMyMaps.setRate()` (check the current rate before writing). The transport can also be driven directly:

```sh
python3 -m erpmap.browser inspect --map-id MAP_ID
python3 -m erpmap.browser change --map-id MAP_ID \
  --layer LAYER_ID --marker MARKER_ID --from '$0' --to '$2'
```

**Session limits (tested findings).** The legacy `--cookies` option accepts a private Netscape cookie jar. In local testing, the editor rejected copied session cookies over `urllib`, `curl`, and `curl_cffi` with Chrome impersonation. A dedicated Chrome profile reopened via Playwright and stock Chrome CDP both landed on Google sign-in, headed and headless; why the dedicated browser lost access was not established. Chrome 136 and later restrict remote debugging of the default profile ([Chrome remote debugging documentation](https://developer.chrome.com/blog/remote-debugging-port)).

**Lifecycle commands.** `erpmap --browser create-map` opens (or reuses) the My Maps dashboard (profile `u/0` only), brings a dashboard tab to the front, and waits while you click **Create a new map** — in that tab or any dashboard tab; it watches every tab, refuses ambiguous or existing-map detections, corroborates the new editor against the dashboard card list, and prints the map's ID, URL, and corroboration status. `erpmap --browser trash-map MAP_ID` lists the dashboard cards (exact `data-mid` match), requires positive evidence the target is listed, waits while you choose **Move to Trash**, and verifies removal with `readyState` and card counts plus an evidence-tab rule. Google's dashboard handlers ignore untrusted synthetic clicks, so the click is always human; the tool owns tab management, polling, and verification. The CLI streams status to stderr during the wait.

## Sync pipeline

`erpmap-sync` keeps one My Maps layer in sync with a desired-feature spec, through the signed-in Chrome tab (Apple Events + in-tab authenticated fetch; no credentials stored, no cookie jar):

```sh
# Plan (default mode): read the live model, print the diff, write nothing.
erpmap-sync plan --map-id MAP_ID --layer LAYER_ID --from-kml FILE
erpmap-sync plan --map-id MAP_ID --layer LAYER_ID --from-joined

# Apply: canary gate, then the diff in batches of at most 10 features
# (the mutate server silently acks but drops larger add batches), each batch
# followed by a model re-read asserted against the plan.
erpmap-sync apply --map-id MAP_ID --layer LAYER_ID --from-kml FILE --protect ICON_LAYER_ID
```

**Spec sources (points-only).** `--from-joined` builds one point per placed rates-spine gantry at its line midpoint (the production refresh): every feature carries the approved E|R|P sign-plate icon (`assets/erp-icons/erp-sign-plate.png`) at scale 0.09 with a display-space-center anchor and a compact base-rate description (charged windows only, consecutive same-rate bands collapsed into one range, weekday-only "no ERP on Sat, Sun & public holidays" footer); `--icon-file`/`--icon-scale` override the plate look. `--from-kml` builds features from a KML's point placemarks (design test); LineString placemarks are skipped with a counted note — lines are not a product requirement, and the KML importer remains the manual path for any line geometry. Point features get their per-feature custom-icon style entries (base64 PNG without a `data:` prefix, anchor, scale) written through the same pipeline. `erpmap-sync wire-test --experiment point-single|points-batch` runs the contained probes on an empty test layer with cleanup and verdict notes.

**Canary gate (always before any write).** A fresh xsrf token per write batch, the mutate protocol version derived per map from the model (never hardcoded), target-layer shape checks (marker slot 17, style slot 6), and containment: writes go only to `--layer`, every other layer is untouched, and `--protect` names layers that must exist and keep their marker counts. Any drift aborts loudly before the POST.

**Readback.** Every batch is followed by a full model re-read asserted against the plan (ids, names, descriptions, rates, geometry, icon hashes/anchor/scale, protected-layer counts, exact marker set), plus one KML export diff at the end (freshly written features may lag the export — recorded, not failed).

**Automation posture.** The scheduled, unattended job is `plan` only (read-only canary). `apply` is human-gated: run it yourself after reviewing the plan. Keep write volume at human-edit scale.

## Public data pipeline

Reads public LTA DataMall datasets, the data.gov.sg mirror and OpenStreetMap, and writes curated outputs to `data/erp/`. All steps are standard-library-only and deterministic: same pinned inputs produce byte-identical outputs.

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

Fetched artefacts and validation reports are cached under `cache/` (regenerable, gitignored). The rates spine expires with the gantries on 1 Jan 2027 (ERP 2 / GNSS).

`generate-erp-icons` writes the directional badge set to `assets/erp-icons/`: a blue-and-white ERP badge with an upright label and an arrow for each of 16 compass bearings. Rerun it to change the design; `manifest.json` maps each file to its bearing.

## All-ERP preview map

[examples/all-erp-preview.kml](../examples/all-erp-preview.kml) previews the product at scale: one [ERP] badge marker (blue-and-white badge, upright "ERP" label, white arrow along the assumed travel direction) per rates-spine gantry with verified geometry, placed at the midpoint of its gantry line, with the rate schedule and position evidence in each placemark. Regenerate it with `erp-preview-map` (deterministic; spine ids without verified geometry are never placed — they go to a local gap report under `notes/research/`, gitignored). Icon bearings are an unverified preview default (travel assumed perpendicular to the transverse gantry line). To preview in Google My Maps, import the KML via **Create map > Import** in a map you own — the import is a separate manual step and nothing here touches a live map.

## Vehicle-class layers

The LTA 1PCU base-rate table publishes one base rate per gantry — the car / taxi / light-goods-vehicle rate (×1.0) — plus a multiplier for every other class: **Motorcycle ×0.5**, **Heavy goods vehicle ×1.5**, **Very heavy goods vehicle ×2.0**. `--vehicle-class` renders every rate at one class (base × that class's factor) and names the class and its multiplier in each description, so a scaled number is never misread as the published base. The four classes, their multipliers and the short aliases (`moto`/`motorbike`, `car`/`pcu`/`taxi`/`lgv`, `hgv`, `vhg`/`bigbus`) live in `src/erpmap/vehicle_classes.py`, which canaries the rates artefact's `vehicle_factors` block — a future PDF that adds, renames or drops a class fails loudly instead of being silently dropped or guessed. Ambiguous terms like `truck`, `lorry` and `bus` are deliberately not aliases: each fits either the heavy or the very-heavy class, and guessing low would understate the charge.

```sh
# Per-class preview KML. With --vehicle-class and no --out, the KML is written
# to examples/all-erp-preview-<class>.kml, so the committed car-rate preview is
# never overwritten; pass --out to choose the path.
erp-preview-map --vehicle-class motorcycle
erp-preview-map --vehicle-class hgv --out /tmp/erp-hgv.kml

# One layer per class. With --from-joined --vehicle-class and no --layer, the
# target layer is derived by name (ERP · Motorcycles, ERP · Cars, ERP · Heavy
# goods, ERP · Very heavy) and created on apply if missing. plan is the
# read-only canary; apply is human-gated.
erpmap-sync plan  --map-id MAP_ID --from-joined --vehicle-class motorcycle
erpmap-sync apply --map-id MAP_ID --from-joined --vehicle-class motorcycle
```

With no `--vehicle-class`, every surface renders the car base rate exactly as before; `--vehicle-class` applies to `--from-joined` specs only. Once all four class layers are in place, `erpmap-sync --retire-base` — a standalone, human-gated step that refuses until every class layer exists — deletes the legacy base-preview layer.

## CI and preview bundles

Every pull request targeting `dev` and every push to `dev` runs the [CI workflow](../.github/workflows/ci.yml):

- **Tests** — installs the package on Python 3.12 and runs the full `unittest` suite, including the icon determinism tests. Icon generation is byte-identical across runs on the same machine and `manifest.json` is byte-identical everywhere; the PNG assets match the committed icons within a pixel-similarity threshold (mean per-channel difference ≤ 8/255) because the proprietary macOS system font (deliberately not vendored) renders with slight drift between OS builds. Pillow is pinned exactly.
- **Preview bundle** — regenerates a deterministic, offline preview of [examples/directional-gantry.kml](../examples/directional-gantry.kml) with `python3 -m erpmap.preview` (standard library only: no network, no map tiles, no external services). The bundle contains a static SVG of every feature, a copy of the icon contact sheet, a KML validation report (feature count, geometry types, polygon ring closure, styleUrl resolution) and a SHA-256 manifest. When the KML bounds intersect the committed clip box, the SVGs draw a public-domain Natural Earth land basemap (`assets/preview/sg-basemap.geojson`, clipped and simplified by `scripts/clip_basemap.py` from a SHA-256-pinned source) over the water background, beneath the features; renders outside the box keep the plain white canvas. The same commit always produces a byte-identical bundle; the job summary lists the contents with their hashes plus the validation and icon-gate results. The bundle also carries the full-ERP city-scale map: `erpmap.preview` regenerates [examples/all-erp-preview.kml](../examples/all-erp-preview.kml) from the committed joined spine, rates and icon manifest into the bundle (`all-erp-preview.kml`, `erp-full-map.svg` rendered without labels at point radius 4, `erp-full-map-report.json`, `manifest-full.json`) and records in `full-map-status.json` whether the committed copy is up to date with those inputs.

To preview a PR: open the run in the **Actions** tab, download the **erp-preview** artifact under **Artifacts** at the bottom of the preview job, unzip it and open `directional-gantry.svg` in a browser. For the city-scale view, open `erp-full-map.svg` from the same artifact; the job summary flags when the committed all-ERP KML is stale relative to the committed inputs. The SVG uses a schematic projection (each axis scaled to the bounding box, north up): it shows feature layout and styling, not geographic proportions; the basemap, when drawn, is projected through the same function, so features stay aligned with the coastline. The generator also runs locally: `.venv/bin/python -m erpmap.preview --out cache/preview`.

## Per-PR live preview map (local watcher)

`erpmap-watch` maintains one live My Maps map per dev-bound PR and comments the link on each PR. It runs on the machine with the signed-in Chrome session (your Mac) and never stores or uploads credentials: it drives the local browser via Apple Events and posts comments through your local `gh` auth. Hosted CI cannot do this — the My Maps editor only accepts a signed-in browser session.

```sh
erpmap-watch --once            # single pass (cron/launchd)
erpmap-watch --interval 120    # or loop in a terminal
```

Per pass it: polls open PRs against `dev`; for new PRs it fires a macOS notification and waits up to `--wait-seconds` (default 600) for you to click **Create a new map**, regenerates `examples/all-erp-preview.kml`, syncs the map, and posts the link comment; for existing PRs it re-syncs; for merged or closed PRs it waits for you to click **Move to Trash** and drops the ledger entry. The ledger (PR → map id) lives in `~/.config/erp-map/watch-state.json`, local only.

Known limit: new My Maps maps are private by default, so the link opens for you and for anyone you grant access; making preview maps publicly viewable for every reviewer needs a sharing step that is not automated yet.

## Repo layout

```
src/erpmap/            Python package (installed by pip install -e .)
  cli.py               erpmap CLI: subcommands, flags, JSON output
  client.py            My Maps editor client: session, parsing, writes
  browser.py           Apple Events transport (python3 -m erpmap.browser)
  sync.py              erpmap-sync: points-only plan/apply sync pipeline
  web/rate.js          browser snippet for the My Maps editor
  icons.py             generate-erp-icons: directional badge set
  paths.py             repo-root resolution for repo-local data paths
  pipeline/            public-data pipeline: fetch, pdf_rates, join,
                       curate, curation_candidates, validate
tests/                 stdlib unittest smoke suite
docs/                  usage, join rules, coding standards, design notes
examples/              example KML
data/erp/              published public-data outputs (CSV/JSON/ledger)
assets/erp-icons/      generated icons + manifest.json
cache/                 local pipeline scratch (gitignored, regenerable)
```
