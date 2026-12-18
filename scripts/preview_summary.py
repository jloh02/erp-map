from __future__ import annotations

import json
import os
from pathlib import Path


def build_summary(manifest: dict, report: dict, gate_result: str, gate_detail: str) -> str:
    counts = ", ".join(f"{name}: {count}" for name, count in report["geometry_type_counts"].items())
    rings = report["polygon_ring_closure"]
    closed = sum(1 for ring in rings if ring["closed"])
    style = report["style_urls"]

    lines = [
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

    return "\n".join(lines) + "\n"


def main() -> None:
    bundle = Path("preview-bundle")
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    report = json.loads((bundle / "kml-validation-report.json").read_text(encoding="utf-8"))
    gate_result = os.environ.get("ICON_GATE_RESULT") or "unknown"
    gate_detail = os.environ.get("ICON_GATE_DETAIL") or ""

    summary = build_summary(manifest, report, gate_result, gate_detail)
    print(summary)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
        handle.write(summary)


if __name__ == "__main__":
    main()
