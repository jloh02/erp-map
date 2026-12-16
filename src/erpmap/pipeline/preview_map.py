"""Generate the all-ERP preview map KML: one [ERP] badge per verified gantry.

    erp-preview-map            (also: python3 -m erpmap.pipeline.preview_map)

Reads the committed join and rates outputs and the icon manifest:

- ``data/erp/gantry-joined-2026-11-23.json`` - rates spine with match status
  and attached gantry-line geometry (rules: docs/erp-join-rules.md)
- ``data/erp/gantry-rates-2026-11-23.json`` - per-gantry rate schedules
- ``assets/erp-icons/manifest.json`` - the 16 compass [ERP] badge icons

Writes:

- ``examples/all-erp-preview.kml`` - the committed preview artifact: one Point
  Placemark per spine gantry that has verified geometry, at the midpoint of its
  attached gantry line, styled with the nearest compass [ERP] badge (blue-and-
  white badge, upright "ERP" label, white arrow along the assumed travel
  direction). Spine ids without geometry are NOT placed; they are listed in a
  deterministic gap report (stdout + a local markdown note under
  ``notes/research/``, which is gitignored). Unmatched rows are reported, never
  guessed.
- Standard library only; no network at generation time. Deterministic: same
  pinned inputs -> byte-identical KML and gap report. Placemarks are sorted by
  gantry id; nothing carries a timestamp or run id (the dates in the content
  are the pinned data's effective dates, not run times).

Icon hrefs
----------
Each badge href is a raw GitHub URL::

    https://raw.githubusercontent.com/jloh02/erp-map/dev/assets/erp-icons/<file>

The ``dev`` ref is a documented preview choice: it tracks the branch so the
icons stay in step with the repo, and it should be pinned to a release tag once
one exists. My Maps fetches the URL at import time, so the URL must stay
resolvable for an imported map to keep its icons.

Bearing convention (UNVERIFIED preview default)
-----------------------------------------------
Gantry lines are TRANSVERSE structures: the stored 2-point line crosses the
carriageway, it does not run along it. Which side of the line is the travel
direction is per-gantry curation work that has not been done. As a preview
default this module assumes the travel direction is perpendicular to the
stored line::

    travel bearing = (line bearing + 90 degrees) mod 360

where the line bearing runs from the first stored vertex to the last, and the
nearest of the 16 compass icons is selected by angular distance. Every placed
placemark repeats the caveat in its description; a curated gantry whose
direction is the opposite flips its icon by 180 degrees.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from xml.sax.saxutils import escape

from erpmap.paths import REPO_ROOT
from erpmap.pipeline.join import MATCH_THRESHOLD_M, TIE_WINDOW_M
from erpmap.vehicle_classes import (
    VehicleClassError,
    label_for,
    resolve_vehicle_class,
    scaled_rate,
    slug_for,
    vehicle_class_names,
    vehicle_factor,
)

# --------------------------------------------------------------------------- #
# Pins / defaults (repo-relative; the tool requires a checkout, like the rest
# of the pipeline)
# --------------------------------------------------------------------------- #
DEFAULT_JOINED = REPO_ROOT / "data" / "erp" / "gantry-joined-2026-11-23.json"
DEFAULT_RATES = REPO_ROOT / "data" / "erp" / "gantry-rates-2026-11-23.json"
DEFAULT_MANIFEST = REPO_ROOT / "assets" / "erp-icons" / "manifest.json"
DEFAULT_OUT = REPO_ROOT / "examples" / "all-erp-preview.kml"
GAP_DIR = REPO_ROOT / "notes" / "research"  # gitignored: notes/ is local-only

# Raw GitHub URL the badge icons are served from (see module docstring: the
# `dev` ref tracks the branch until a release tag exists).
ICON_URL_BASE = "https://raw.githubusercontent.com/jloh02/erp-map/dev/"

MATCHED = "matched"

BEARING_CAVEAT = (
    "Icon bearing is an UNVERIFIED preview default: travel direction assumed "
    "perpendicular to the transverse gantry line (line bearing + 90 degrees, "
    "mod 360); which side of the line is the travel direction needs "
    "per-gantry curation."
)


# --------------------------------------------------------------------------- #
# Geometry helpers
# --------------------------------------------------------------------------- #
def line_bearing_deg(line) -> float:
    """Bearing (degrees clockwise from north) from the first to the last vertex.

    Equirectangular approximation; gantry lines are tens of metres long, so
    the approximation error is far below a degree. Degenerate (zero-length)
    lines fail loudly instead of inventing a direction.
    """
    (lon1, lat1), (lon2, lat2) = line[0], line[-1]
    dx = (lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2.0))
    dy = lat2 - lat1
    if dx == 0.0 and dy == 0.0:
        raise SystemExit(f"fatal: degenerate gantry line (zero length): {line}")
    return math.degrees(math.atan2(dx, dy)) % 360.0


def travel_bearing_deg(line) -> float:
    """Assumed travel direction along the charged carriageway.

    UNVERIFIED preview default: perpendicular to the transverse gantry line
    (see module docstring). The stored vertex order fixes one of the two
    perpendicular directions; curation may flip it by 180 degrees.
    """
    return (line_bearing_deg(line) + 90.0) % 360.0


def midpoint(line):
    """Midpoint of the gantry line (mean of first and last vertex)."""
    (lon1, lat1), (lon2, lat2) = line[0], line[-1]
    return (lon1 + lon2) / 2.0, (lat1 + lat2) / 2.0


def nearest_icon(icons, bearing_deg):
    """The manifest icon whose bearing is angularly nearest (ties: smaller bearing)."""

    def separation(icon):
        delta = abs(float(icon["bearing_degrees"]) - bearing_deg) % 360.0
        return min(delta, 360.0 - delta)

    return min(icons, key=lambda icon: (separation(icon), float(icon["bearing_degrees"])))


# --------------------------------------------------------------------------- #
# Content builders
# --------------------------------------------------------------------------- #
def rate_summary(entry, effective_date, vehicle_class=None, factors=None) -> str:
    """Compact one-line schedule summary: consecutive equal-rate slots merged.

    With ``vehicle_class`` set, every slot shows that class's rate (the published
    base rate x its PDF multiplier - see erpmap.vehicle_classes) and the summary
    names the class and its multiplier instead of "1PCU rates".
    """
    schedule = entry.get("schedule") or []
    if not schedule:
        raise SystemExit(f"fatal: rates entry has an empty schedule: {entry.get('location', '?')}")
    key = resolve_vehicle_class(vehicle_class) if vehicle_class is not None else None
    factor = vehicle_factor(key, factors) if key is not None else None
    runs = []  # [rate, start, end] merged runs
    for slot in schedule:
        rate = float(slot["base_rate"])
        if factor is not None:
            rate = scaled_rate(rate, factor)
        if runs and runs[-1][0] == rate:
            runs[-1][2] = slot["end"]
        else:
            runs.append([rate, slot["start"], slot["end"]])
    parts = [f"S${rate:.2f} {start}-{end}" for rate, start, end in runs]
    day_type = entry.get("day_type", "unknown")
    if key is None:
        return f"{day_type} 1PCU rates (effective {effective_date}): " + "; ".join(parts)
    multiplier = "1PCU base" if factor == 1.0 else f"\u00d7{factor:g} of 1PCU base"
    return f"{day_type} {label_for(key)} rates ({multiplier}, effective {effective_date}): " + "; ".join(parts)


def position_line(row) -> str:
    source = row.get("match_source") or "?"
    if source == "crosswalk":
        return f"position: verified (crosswalk, record {row.get('shp_record')})"
    distance = row.get("distance_m")
    if distance is None:
        return f"position: verified ({source})"
    return f"position: verified ({source}, {distance:.3f} m)"


def gap_reason(row) -> str:
    """Why a spine row has no verified geometry. Reported, never guessed."""
    status = row["status"]
    source = row.get("match_source") or ""
    if status == MATCHED:
        record = row.get("shp_record")
        return (
            f"crosswalk-approved (shapefile record {record}) but the published joined "
            "data does not embed that record's geometry (join-stage gap); not placed"
        )
    if status == "unplaced":
        return f"no gantry line within the {MATCH_THRESHOLD_M:g} m match threshold; unplaced"
    if status == "ambiguous":
        if source == "mirror:duplicate":
            return "duplicate gantry number across mirror features (join rule 1); ambiguous, awaiting crosswalk"
        return (
            f"tie within {TIE_WINDOW_M:g} m of the nearest shapefile line (join rule 2); ambiguous, awaiting crosswalk"
        )
    if status == "crosswalked":
        return "no data.gov.sg mirror feature with this gantry number (join rule 3); crosswalked, awaiting curation"
    return f"join status {status}; not placed"


def archive_geometry_map(joined) -> dict:
    """shp_record -> coordinates, so crosswalk-approved rows can resolve geometry."""
    out = {}
    for rec in joined.get("archive") or []:
        record = rec.get("shp_record")
        coords = rec.get("coordinates")
        if record is not None and coords:
            out[record] = coords
    return out


def resolve_geometry(row, archive_map):
    """Verified geometry for a spine row: attached, else crosswalk record lookup."""
    geom = row.get("geometry")
    if geom:
        return geom
    if row.get("status") == MATCHED and row.get("match_source") == "crosswalk":
        return archive_map.get(row.get("shp_record"))
    return None


def split_rows(spine, archive_map):
    """(placed, gaps): matched rows with resolvable geometry vs every other spine row."""
    placed = []
    for row in spine:
        geom = resolve_geometry(row, archive_map) if row["status"] == MATCHED else None
        if geom:
            placed.append({**row, "geometry": geom})
    placed_ids = {r["gantry_id"] for r in placed}
    gaps = [r for r in spine if r["gantry_id"] not in placed_ids]
    placed.sort(key=lambda r: r["gantry_id"])
    gaps.sort(key=lambda r: r["gantry_id"])
    return placed, gaps


def document_description(placed_count, gap_rows, spine_total, effective_date, attribution, rate_basis=None) -> str:
    unmatched = sum(1 for r in gap_rows if r["status"] != MATCHED)
    crosswalk_no_geom = len(gap_rows) - unmatched
    parts = [
        "All-ERP product preview: every ERP gantry the verified data can place, shown as the "
        "[ERP] badge (blue-and-white badge, upright ERP label, white arrow along the assumed "
        "travel direction).",
    ]
    if rate_basis is not None:
        parts.append(
            f"Rates shown are {rate_basis}: the published 1PCU base rate multiplied by this "
            "vehicle class's factor from the LTA 1PCU rate table."
        )
    parts.extend(
        [
            f"Placed: {placed_count} of {spine_total} rates-spine gantries with verified geometry "
            f"(rates effective {effective_date}).",
            f"Not placed (no verified geometry): {len(gap_rows)} spine ids "
            f"({unmatched} unmatched/ambiguous per the join rules, "
            f"{crosswalk_no_geom} crosswalk-matched without attached geometry). They are reported "
            "in the gap report, never guessed onto the map.",
            "Icon bearings are an unverified preview default: travel assumed perpendicular to the "
            "transverse gantry line; see each placemark description.",
            attribution,
        ]
    )
    return " ".join(parts)


# --------------------------------------------------------------------------- #
# KML assembly
# --------------------------------------------------------------------------- #
def _placemark_xml(row, rates_by_id, icons, effective_date, vehicle_class=None, factors=None) -> str:
    gid = row["gantry_id"]
    line = row["geometry"]
    if not isinstance(line, list) or len(line) < 2:
        raise SystemExit(f"fatal: spine row {gid} has malformed geometry: {line!r}")
    lon, lat = midpoint(line)
    icon = nearest_icon(icons, travel_bearing_deg(line))
    icon_file = icon["file"]
    if not (REPO_ROOT / icon_file).is_file():
        raise SystemExit(f"fatal: manifest icon missing from assets: {icon_file}")
    href = ICON_URL_BASE + icon_file

    entry = rates_by_id.get(gid)
    if entry is None:
        raise SystemExit(f"fatal: spine gantry {gid} has no rates schedule entry")
    description = "\n".join(
        [
            rate_summary(entry, effective_date, vehicle_class, factors),
            position_line(row),
            BEARING_CAVEAT,
        ]
    )

    name = escape(f"{gid} \u00b7 {row['location']}")
    return "\n".join(
        [
            "    <Placemark>",
            f"      <name>{name}</name>",
            f"      <description>{escape(description)}</description>",
            "      <Style>",
            "        <IconStyle>",
            "          <Icon>",
            f"            <href>{escape(href)}</href>",
            "          </Icon>",
            "        </IconStyle>",
            "      </Style>",
            "      <Point>",
            f"        <coordinates>{lon!r},{lat!r}</coordinates>",
            "      </Point>",
            "    </Placemark>",
        ]
    )


def build_kml(
    placed, gap_rows, rates_by_id, icons, effective_date, attribution, vehicle_class=None, factors=None
) -> str:
    key = resolve_vehicle_class(vehicle_class, factors) if vehicle_class is not None else None
    if key is None:
        doc_name = f"All ERP gantries | [ERP] badge preview (rates {effective_date})"
        rate_basis = None
    else:
        label = label_for(key)
        factor = vehicle_factor(key, factors)
        multiplier = "1PCU base" if factor == 1.0 else f"\u00d7{factor:g} of 1PCU base"
        rate_basis = f"{label} rates ({multiplier})"
        doc_name = f"All ERP gantries | [ERP] badge preview ({label} rates, {effective_date})"
    doc_desc = escape(
        document_description(
            len(placed), gap_rows, len(placed) + len(gap_rows), effective_date, attribution, rate_basis
        )
    )
    placemarks = "\n".join(
        _placemark_xml(row, rates_by_id, icons, effective_date, vehicle_class, factors) for row in placed
    )
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<kml xmlns="http://www.opengis.net/kml/2.2">',
        "  <Document>",
        f"    <name>{doc_name}</name>",
        f"    <description>{doc_desc}</description>",
        placemarks,
        "  </Document>",
        "</kml>",
    ]
    return "\n".join(lines) + "\n"


def gap_report_md(gap_rows, placed_count, spine_total, effective_date) -> str:
    def md_cell(text):
        return str(text).replace("|", "\\|")

    lines = [
        f"# All-ERP preview map: placement gaps (rates effective {effective_date})",
        "",
        "**Local working note.** Lives under `notes/` (gitignored); never committed.",
        "",
        f"Spine ids with no verified geometry - NOT placed on the preview map. "
        f"Placed: {placed_count}. Gaps: {len(gap_rows)}. Spine total: {spine_total}.",
        "",
        "| gantry_id | location | reason |",
        "|---|---|---|",
    ]
    for row in gap_rows:
        lines.append(f"| {row['gantry_id']} | {md_cell(row['location'])} | {md_cell(gap_reason(row))} |")
    lines.append("")
    lines.append("Regenerate with `erp-preview-map`; the report is rewritten deterministically.")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def _load_json(path: Path):
    if not path.is_file():
        raise SystemExit(f"fatal: input not found: {path}")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _display_path(path: Path) -> str:
    """Repo-relative when possible: never print home-directory paths."""
    try:
        return str(path.resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="erp-preview-map",
        description=(
            "Generate the all-ERP preview map KML: one [ERP] badge marker per spine "
            "gantry with verified geometry; gaps are reported, never placed."
        ),
    )
    ap.add_argument("--joined", default=str(DEFAULT_JOINED), help="joined spine JSON (erp-join output)")
    ap.add_argument("--rates", default=str(DEFAULT_RATES), help="rates JSON (spine schedules)")
    ap.add_argument("--manifest", default=str(DEFAULT_MANIFEST), help="icon manifest JSON")
    ap.add_argument(
        "--out",
        default=None,
        help=(
            "KML output path (default: examples/all-erp-preview.kml, or "
            "examples/all-erp-preview-<class>.kml with --vehicle-class; committed artifact)"
        ),
    )
    ap.add_argument(
        "--vehicle-class",
        default=None,
        metavar="NAME",
        help=(
            "render rates for one vehicle class (base rate x its PDF multiplier) instead of the car "
            "base rate; one of: "
            + ", ".join(vehicle_class_names())
            + " (or a short alias: car, moto, hgv, vhg). One layer per class gives per-class layers."
        ),
    )
    ap.add_argument(
        "--gaps-out",
        default=None,
        help="gap report path (default: notes/research/all-erp-gaps-<effective-date>.md, gitignored)",
    )
    args = ap.parse_args(argv)

    joined = _load_json(Path(args.joined))
    rates_data = _load_json(Path(args.rates))
    icons = _load_json(Path(args.manifest))

    effective_date = joined["metadata"]["effective_date"]
    if rates_data.get("effective_date") != effective_date:
        raise SystemExit(
            f"fatal: effective-date mismatch: joined={effective_date} rates={rates_data.get('effective_date')}"
        )
    if not isinstance(icons, list) or not icons:
        raise SystemExit("fatal: icon manifest is empty or malformed")

    spine = joined["spine"]
    if not spine:
        raise SystemExit("fatal: joined spine is empty")
    rates_by_id = {int(gid): entry for gid, entry in rates_data["gantries"].items()}

    factors = rates_data.get("vehicle_factors")
    vehicle_class = args.vehicle_class
    if vehicle_class is not None:
        try:
            key = resolve_vehicle_class(vehicle_class)
            vehicle_factor(key, factors)  # catch a missing/invalid factor here, not inside build_kml
            vehicle_class = key
        except VehicleClassError as error:
            raise SystemExit(f"fatal: {error}") from error

    placed, gaps = split_rows(spine, archive_geometry_map(joined))
    attribution = joined["metadata"].get("attribution", "")

    kml = build_kml(placed, gaps, rates_by_id, icons, effective_date, attribution, vehicle_class, factors)
    if args.out is not None:
        if not args.out:
            raise SystemExit("fatal: --out must not be empty")
        out_path = Path(args.out)
    elif vehicle_class is not None:
        out_path = REPO_ROOT / "examples" / f"all-erp-preview-{slug_for(vehicle_class)}.kml"
    else:
        out_path = DEFAULT_OUT
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(kml)

    gaps_path = Path(args.gaps_out) if args.gaps_out else GAP_DIR / f"all-erp-gaps-{effective_date}.md"
    gaps_path.parent.mkdir(parents=True, exist_ok=True)
    with open(gaps_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(gap_report_md(gaps, len(placed), len(spine), effective_date))

    print(f"erp-preview-map: placed={len(placed)} gaps={len(gaps)} spine={len(spine)}")
    for row in gaps:
        print(f"gap: {row['gantry_id']} | {row['location']} | {gap_reason(row)}")
    print(f"wrote {_display_path(out_path)}")
    print(f"wrote {_display_path(gaps_path)}")


if __name__ == "__main__":
    main()
