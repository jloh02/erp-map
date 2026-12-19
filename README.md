# ERP Map

ERP Map is a prototype for displaying Singapore's Electronic Road Pricing (ERP) gantries and updating their rate labels, tested with Google My Maps. It carries a deterministic public LTA/data.gov.sg/OSM data pipeline that turns the published rate table and gantry geometry into curated datasets.

```sh
python3 -m venv .venv
.venv/bin/pip install -e .   # Python 3.11+
```

Key commands: `erpmap` (inspect/set-rate/create-map/trash-map a My Maps layer), `erpmap-sync` (plan/apply a layer from a spec), and the public data pipeline: `erp-fetch`, `erp-pdf-rates`, `erp-join`, `erp-curate`, `erp-validate`, `erp-preview-map`, `generate-erp-icons`. Tests: `.venv/bin/python -m unittest discover -s tests`.

Operations detail: [docs/USAGE.md](docs/USAGE.md) (install, My Maps workflow, sync pipeline, data pipeline, CI previews, repo layout) · match rules: [docs/erp-join-rules.md](docs/erp-join-rules.md) · gantry design: [docs/directional-gantries.md](docs/directional-gantries.md) · standards: [docs/CODING_STANDARDS.md](docs/CODING_STANDARDS.md)

This repo is public: local-only material — working notes, session material, map IDs — never belongs here; see [.gitignore](.gitignore) and CODING_STANDARDS.
