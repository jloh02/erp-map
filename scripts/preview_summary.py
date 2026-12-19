from __future__ import annotations

import json
import os
from pathlib import Path


def build_summary(
    manifest: dict | None,
    report: dict | None,
    gate_result: str,
    gate_detail: str,
    full_manifest: dict | None = None,
    full_report: dict | None = None,
    map_status: dict | None = None,
) -> str:
    lines: list[str] = []
    if manifest and report:
        counts = ", ".join(f"{name}: {count}" for name, count in report["geometry_type_counts"].items())
        rings = report["polygon_ring_closure"]
        closed = sum(1 for ring in rings if ring["closed"])
        style = report["style_urls"]
        lines += [
            "## ERP preview bundle",
            "",
            f"Deterministic offline preview generated from `{manifest['source_kml']}` "
            "by `python -m erpmap.preview`. Download the **erp-preview** artifact "
            "from this run and open `directional-gantry.svg` in any browser.",
            "",
            "### Bundle contents",
            "",
            "| File | Bytes | SHA-256 |",
            "| --- | ---: | --- |",
        ]
        for entry in manifest["files"]:
            lines.append(f"| `{entry['path']}` | {entry['bytes']} | `{entry['sha256']}` |")
        lines += [
            "",
            "### KML validation",
            "",
            f"- Features: {report['feature_count']} ({counts})",
            f"- Polygon rings closed: {closed}/{len(rings)}",
            f"- styleUrl references: {len(style['referenced'])} referenced, {len(style['unresolved'])} unresolved",
            f"- Result: {'OK' if report['ok'] else 'FAILED'}",
            "",
            "### Icon determinism gate",
            "",
        ]
        if gate_result == "pass":
            lines.append(
                "- PASS - regeneration is byte-identical across two runs on "
                "this machine, and matches the committed `assets/erp-icons/` "
                "within the pixel-similarity threshold (cross-machine system-"
                "font drift is expected to stay small)."
            )
        elif gate_result == "fail":
            lines.append("- FAIL (non-blocking; the Tests job enforces this) - " + gate_detail)
            print("::warning::Icon determinism gate failed on this runner: " + gate_detail)
        else:
            lines.append(f"- {gate_result} - {gate_detail}")

    if full_manifest and full_report:
        svg = next((entry for entry in full_manifest["files"] if entry["path"].endswith(".svg")), None)
        bounds = full_report.get("bounds") or {}
        lines += [
            "",
            "## Full-ERP preview map (per PR)",
            "",
            "Rendered from `examples/all-erp-preview.kml`, regenerated this run from the committed "
            "joined spine, rates, and icon manifest (no labels, point radius 4).",
            "",
            f"- Features: {full_report['feature_count']}",
        ]
        if bounds:
            lines.append(
                f"- Bounds: lon {bounds['min_lon']:.5f}..{bounds['max_lon']:.5f}, "
                f"lat {bounds['min_lat']:.5f}..{bounds['max_lat']:.5f}"
            )
        if svg:
            lines.append(f"- SVG: `{svg['path']}` ({svg['bytes']} bytes, SHA-256 `{svg['sha256']}`)")
        if map_status:
            if map_status.get("up_to_date"):
                lines.append("- Committed copy is up to date with the committed inputs.")
            else:
                lines.append(
                    "- Committed copy is **stale**: this run's inputs change the map; the render uses the "
                    f"regenerated KML (committed `{map_status.get('committed_sha256')}`, "
                    f"regenerated `{map_status.get('regenerated_sha256')}`)."
                )
        lines += [
            "",
            "Download the **erp-preview** artifact from this run and open `erp-full-map.svg`, "
            "or import `examples/all-erp-preview.kml` into Google My Maps for a live view.",
        ]

    return "\n".join(lines) + "\n"


def main() -> None:
    bundle = Path("preview-bundle")
    manifest = None
    report = None
    if (bundle / "manifest.json").is_file():
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        report = json.loads((bundle / "kml-validation-report.json").read_text(encoding="utf-8"))
    gate_result = os.environ.get("ICON_GATE_RESULT") or "unknown"
    gate_detail = os.environ.get("ICON_GATE_DETAIL") or ""

    full_manifest = None
    full_report = None
    map_status = None
    if (bundle / "manifest-full.json").is_file():
        full_manifest = json.loads((bundle / "manifest-full.json").read_text(encoding="utf-8"))
        full_report = json.loads((bundle / "erp-full-map-report.json").read_text(encoding="utf-8"))
        if (bundle / "full-map-status.json").is_file():
            map_status = json.loads((bundle / "full-map-status.json").read_text(encoding="utf-8"))

    summary = build_summary(
        manifest,
        report,
        gate_result,
        gate_detail,
        full_manifest=full_manifest,
        full_report=full_report,
        map_status=map_status,
    )
    print(summary)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
        handle.write(summary)


if __name__ == "__main__":
    main()
