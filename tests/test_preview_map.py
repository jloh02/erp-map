"""The all-ERP preview map KML is deterministic, complete, and honest about gaps.

Every count is derived from the committed data (never hardcoded): the KML must
place exactly the spine rows that are matched with geometry, and every spine row
without geometry must appear in the gap report instead. Icon selection is
recomputed here independently of the generator (bearing math + manifest lookup)
so the test checks the mapping, not just the module's own claims.
"""

import contextlib
import io
import json
import math
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from erpmap import paths
from erpmap.pipeline import preview_map

REPO = paths.REPO_ROOT
JOINED = REPO / "data" / "erp" / "gantry-joined-2026-11-23.json"
RATES = REPO / "data" / "erp" / "gantry-rates-2026-11-23.json"
MANIFEST = REPO / "assets" / "erp-icons" / "manifest.json"
KML = REPO / "examples" / "all-erp-preview.kml"


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


def child(node, name):
    for candidate in node:
        if local_name(candidate.tag) == name:
            return candidate
    return None


def child_text(node, name):
    candidate = child(node, name)
    if candidate is None or candidate.text is None:
        return ""
    return candidate.text.strip()


def load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def expected_split():
    """(placed, gaps) derived from the committed joined data."""
    joined = load_json(JOINED)
    spine = joined["spine"]
    archive = {rec.get("shp_record"): rec.get("coordinates") for rec in joined.get("archive") or []}

    def resolvable(row):
        if row.get("geometry"):
            return row["geometry"]
        if row.get("status") == "matched" and row.get("match_source") == "crosswalk":
            return archive.get(row.get("shp_record"))
        return None

    placed = sorted(
        (row for row in spine if row["status"] == "matched" and resolvable(row)),
        key=lambda row: row["gantry_id"],
    )
    placed_ids = {row["gantry_id"] for row in placed}
    gaps = sorted((row for row in spine if row["gantry_id"] not in placed_ids), key=lambda row: row["gantry_id"])
    return placed, gaps


def independent_travel_bearing(line):
    """Bearing clockwise from north, first->last vertex, plus the +90 preview convention."""
    (lon1, lat1), (lon2, lat2) = line[0], line[-1]
    dx = (lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2.0))
    dy = lat2 - lat1
    line_bearing = math.degrees(math.atan2(dx, dy)) % 360.0
    return (line_bearing + 90.0) % 360.0


def independent_icon_for(bearing, icons):
    """Nearest manifest icon by angular distance (ties: smaller bearing)."""

    def separation(icon):
        delta = abs(float(icon["bearing_degrees"]) - bearing) % 360.0
        return min(delta, 360.0 - delta)

    return min(icons, key=lambda icon: (separation(icon), float(icon["bearing_degrees"])))


def parse_placemarks(root):
    placemarks = []
    for node in root.iter():
        if local_name(node.tag) != "Placemark":
            continue
        style = child(node, "Style")
        icon_style = child(style, "IconStyle") if style is not None else None
        icon = child(icon_style, "Icon") if icon_style is not None else None
        href = child_text(icon, "href") if icon is not None else ""
        point = child(node, "Point")
        coordinates = child_text(point, "coordinates") if point is not None else ""
        placemarks.append(
            {
                "name": child_text(node, "name"),
                "description": child_text(node, "description"),
                "href": href,
                "coordinates": coordinates,
            }
        )
    return placemarks


def merged_runs(schedule):
    """Consecutive equal-rate slots merged, independent of the generator."""
    runs = []
    for slot in schedule:
        rate = float(slot["base_rate"])
        if runs and runs[-1][0] == rate:
            runs[-1][2] = slot["end"]
        else:
            runs.append([rate, slot["start"], slot["end"]])
    return runs


class PreviewMapTests(unittest.TestCase):
    def generate(self, out_dir):
        kml_path = out_dir / "all-erp-preview.kml"
        gaps_path = out_dir / "gaps.md"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            preview_map.main(["--out", str(kml_path), "--gaps-out", str(gaps_path)])
        return kml_path, gaps_path, stdout.getvalue()

    def test_two_runs_are_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_kml, first_gaps, _ = self.generate(root / "a")
            second_kml, second_gaps, _ = self.generate(root / "b")
            self.assertEqual(first_kml.read_bytes(), second_kml.read_bytes(), "KML differs between runs")
            self.assertEqual(first_gaps.read_bytes(), second_gaps.read_bytes(), "gap report differs between runs")

    def test_committed_artifact_is_up_to_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            kml_path, _, _ = self.generate(Path(tmp))
            self.assertEqual(
                kml_path.read_bytes(),
                KML.read_bytes(),
                "examples/all-erp-preview.kml is stale; rerun erp-preview-map",
            )

    def test_kml_parses(self):
        root = ET.parse(KML).getroot()
        self.assertEqual(local_name(root.tag), "kml")
        document = next(node for node in root.iter() if local_name(node.tag) == "Document")
        self.assertTrue(child_text(document, "name"))

    def test_placemark_count_equals_matched_with_geometry(self):
        placed, gaps = expected_split()
        self.assertGreater(len(placed), 0, "no matched-with-geometry rows in the data; test is vacuous")
        root = ET.parse(KML).getroot()
        placemarks = parse_placemarks(root)
        self.assertEqual(len(placemarks), len(placed))
        ids = [int(name.split(" \u00b7 ")[0]) for name in (pm["name"] for pm in placemarks)]
        self.assertEqual(ids, sorted(ids), "placemarks are not sorted by gantry id")
        self.assertEqual(ids, [row["gantry_id"] for row in placed])
        # Gap ids must not appear as placemarks.
        gap_ids = {row["gantry_id"] for row in gaps}
        self.assertFalse(gap_ids & set(ids))

    def test_point_is_midpoint_of_gantry_line(self):
        placed, _ = expected_split()
        placemarks = parse_placemarks(ET.parse(KML).getroot())
        for row, placemark in zip(placed, placemarks, strict=True):
            with self.subTest(gantry_id=row["gantry_id"]):
                (lon1, lat1), (lon2, lat2) = row["geometry"][0], row["geometry"][-1]
                expected = f"{(lon1 + lon2) / 2.0!r},{(lat1 + lat2) / 2.0!r}"
                self.assertEqual(placemark["coordinates"], expected)

    def test_icon_hrefs_exist_and_match_manifest_bucket(self):
        icons = load_json(MANIFEST)
        self.assertEqual(len(icons), 16)
        by_filename = {Path(entry["file"]).name: entry for entry in icons}
        placed, _ = expected_split()
        placemarks = parse_placemarks(ET.parse(KML).getroot())
        for row, placemark in zip(placed, placemarks, strict=True):
            with self.subTest(gantry_id=row["gantry_id"]):
                href = placemark["href"]
                self.assertTrue(href.startswith(preview_map.ICON_URL_BASE), href)
                filename = Path(href).name
                self.assertIn(filename, by_filename)
                self.assertTrue((REPO / "assets" / "erp-icons" / filename).is_file())
                expected_icon = independent_icon_for(independent_travel_bearing(row["geometry"]), icons)
                self.assertEqual(filename, Path(expected_icon["file"]).name)
                self.assertEqual(href, preview_map.ICON_URL_BASE + expected_icon["file"])

    def test_description_contains_schedule_for_known_id(self):
        placed, _ = expected_split()
        rates = load_json(RATES)["gantries"]
        placemarks = parse_placemarks(ET.parse(KML).getroot())
        by_id = {int(pm["name"].split(" \u00b7 ")[0]): pm for pm in placemarks}
        # Pick a placed gantry whose schedule actually charges something, computed from the data.
        known = next(
            row
            for row in placed
            if max(float(slot["base_rate"]) for slot in rates[str(row["gantry_id"])]["schedule"]) > 0.0
        )
        runs = merged_runs(rates[str(known["gantry_id"])]["schedule"])
        entry = rates[str(known["gantry_id"])]
        effective_date = load_json(JOINED)["metadata"]["effective_date"]
        expected_summary = f"{entry['day_type']} 1PCU rates (effective {effective_date}): " + "; ".join(
            f"S${rate:.2f} {start}-{end}" for rate, start, end in runs
        )
        description = by_id[known["gantry_id"]]["description"]
        self.assertIn(expected_summary, description)
        self.assertIn(f"position: verified ({known['match_source']}, {known['distance_m']:.3f} m)", description)
        self.assertIn("UNVERIFIED preview default", description)

    def test_gap_report_consistency(self):
        placed, gaps = expected_split()
        spine = load_json(JOINED)["spine"]
        self.assertEqual(len(placed) + len(gaps), len(spine))
        with tempfile.TemporaryDirectory() as tmp:
            _, gaps_path, stdout = self.generate(Path(tmp))
            report = gaps_path.read_text(encoding="utf-8")
        table_ids = []
        for line in report.splitlines():
            if line.startswith("| ") and not line.startswith("| gantry_id") and not line.startswith("|---"):
                table_ids.append(int(line.split("|")[1].strip()))
        self.assertEqual(table_ids, [row["gantry_id"] for row in gaps])
        # The stdout report carries the same counts and gap lines.
        self.assertIn(f"placed={len(placed)} gaps={len(gaps)} spine={len(spine)}", stdout)
        self.assertEqual(sum(1 for line in stdout.splitlines() if line.startswith("gap: ")), len(gaps))
        for row in gaps:
            self.assertIn(f"gap: {row['gantry_id']} | {row['location']} |", stdout)

    def test_document_description_states_counts(self):
        placed, gaps = expected_split()
        root = ET.parse(KML).getroot()
        document = next(node for node in root.iter() if local_name(node.tag) == "Document")
        description = child_text(document, "description")
        self.assertIn(f"Placed: {len(placed)} of {len(placed) + len(gaps)}", description)
        self.assertIn(f"{len(gaps)} spine ids", description)

    def test_empty_out_is_rejected(self):
        # --out "" must not silently fall back to the default artifact path.
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit):
            preview_map.main(["--out", "", "--gaps-out", str(Path(tmp) / "gaps.md")])


class PreviewMapVehicleClassTests(unittest.TestCase):
    """erp-preview-map --vehicle-class renders one class's rates (base x factor).

    The committed base preview stays the car (1PCU) table; a per-class run is a
    separate artifact. Scaling is checked here against the schedule recomputed
    independently, so the test verifies the multiplier, not the module's claims.
    """

    def generate(self, out_dir, vehicle_class):
        kml_path = out_dir / f"all-erp-preview-{vehicle_class}.kml"
        gaps_path = out_dir / "gaps.md"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            preview_map.main(["--out", str(kml_path), "--gaps-out", str(gaps_path), "--vehicle-class", vehicle_class])
        return kml_path, gaps_path, stdout.getvalue()

    def _charged_gantry(self):
        placed, _ = expected_split()
        rates = load_json(RATES)["gantries"]
        return next(
            row
            for row in placed
            if max(float(slot["base_rate"]) for slot in rates[str(row["gantry_id"])]["schedule"]) > 0.0
        )

    def test_motorcycle_rates_are_half_the_base(self):
        known = self._charged_gantry()
        rates = load_json(RATES)["gantries"]
        runs = merged_runs(rates[str(known["gantry_id"])]["schedule"])
        expected_parts = "; ".join(f"S${rate * 0.5:.2f} {start}-{end}" for rate, start, end in runs)
        with tempfile.TemporaryDirectory() as tmp:
            kml_path, _, _ = self.generate(Path(tmp), "motorcycle")
            placemarks = parse_placemarks(ET.parse(kml_path).getroot())
        by_id = {int(pm["name"].split(" \u00b7 ")[0]): pm for pm in placemarks}
        description = by_id[known["gantry_id"]]["description"]
        self.assertIn("Motorcycle rates (\u00d70.5 of 1PCU base", description)
        self.assertIn(expected_parts, description)

    def test_document_names_the_class_and_multiplier(self):
        with tempfile.TemporaryDirectory() as tmp:
            kml_path, _, _ = self.generate(Path(tmp), "hgv")
            document = next(node for node in ET.parse(kml_path).getroot().iter() if local_name(node.tag) == "Document")
            name = child_text(document, "name")
            description = child_text(document, "description")
        self.assertIn("Heavy goods vehicle rates", name)
        self.assertIn("\u00d71.5 of 1PCU base", description)

    def test_unknown_vehicle_class_fails_loudly(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit):
            self.generate(Path(tmp), "spacecraft")

    def test_two_class_runs_are_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, _, _ = self.generate(Path(tmp) / "a", "motorcycle")
            second, _, _ = self.generate(Path(tmp) / "b", "motorcycle")
            self.assertEqual(first.read_bytes(), second.read_bytes(), "per-class KML differs between runs")


if __name__ == "__main__":
    unittest.main()
