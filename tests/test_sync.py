import base64
import contextlib
import hashlib
import io
import json
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from erpmap.paths import REPO_ROOT
from erpmap.sync import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_ICON_FILE,
    DEFAULT_ICON_SCALE,
    DESCRIPTION_KEY,
    GEO_KEY,
    META_KEY,
    NAME_KEY,
    PLACE_REF_KEY,
    RATE_KEY,
    RATES_VALIDITY_WINDOW,
    READ_JS,
    WIRE_TEST_EXPERIMENTS,
    WRITE_JS,
    WRITE_MAX_RETRIES,
    Batch,
    BrowserTransport,
    Feature,
    IconSpec,
    LiveModel,
    SyncError,
    SyncPlan,
    _addlayer_landed,
    _batch_landed,
    _icon_matches,
    _icon_pin,
    _require_model,
    _wire_test_features,
    base_rate_table,
    batch_request,
    build_batches,
    build_parser,
    canary_errors,
    delete_layers,
    encode_add_feature,
    encode_request,
    encode_style_rule,
    encode_update_feature,
    ensure_layer,
    features_from_joined,
    features_from_kml,
    find_base_layer,
    find_layer_by_name,
    id_owner_conflicts,
    lv_addlayer,
    lv_deletefeatures,
    lv_deletelayer,
    lv_updatefeatures,
    lv_updatelayer,
    main,
    parse_addlayer_ack,
    parse_mutate_ack,
    plan_diff,
    png_size,
    r7,
    resolve_icon_bytes,
    retire_base,
    run_apply,
    run_delete_layers,
    run_retire_base,
    run_wire_test,
    verify_readback,
    wire_test_stages,
)
from erpmap.vehicle_classes import VehicleClassError, layer_name, vehicle_class_names

MID = "map-123"
LAYER = "layer-target"
ICON_LAYER = "layer-protected"

VEHICLE_FACTORS = {
    "motorcycle": 0.5,
    "passenger_car_light_good_taxi": 1.0,
    "heavy_good_vehicle_small_bus": 1.5,
    "very_heavy_good_vehicle_big_bus": 2.0,
}

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def fake_png(width, height):
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height) + b"\x00" * 9


FAKE_PNG_128 = fake_png(128, 128)


def make_model(layers, proto=2, http_status=200, errors=None):
    read = {
        "httpStatus": http_status,
        "tokenPresent": True,
        "tokenLen": 48,
        "mapIdOk": True,
        "proto": proto,
        "errors": errors or [],
        "layers": layers,
    }
    return LiveModel.from_read(read)


def target_layer(marker_count=0, markers=None, icons=None, style_ok=True):
    return {
        "id": LAYER,
        "name": "Test",
        "marker_count": marker_count if markers is None else len(markers),
        "style_ok": style_ok,
        "style_icon_count": len(icons or {}),
        "markers": markers or [],
        "icons": icons or {},
    }


def protected_layer(marker_count=55, style_icon_count=55):
    return {
        "id": ICON_LAYER,
        "name": "Protected",
        "marker_count": marker_count,
        "style_ok": True,
        "style_icon_count": style_icon_count,
    }


def live_marker(marker_id, name="n", description="d", rate=None, geo=None, slots=12):
    return {
        "id": marker_id,
        "slots": slots,
        "name": name,
        "description": description,
        "rate": rate,
        "geo": geo,
    }


def point_geo(lat, lon):
    return {"type": "point", "coords": [[lat, lon]]}


class PngSizeTests(unittest.TestCase):
    def test_reads_ihdr(self):
        self.assertEqual(png_size(PNG_1X1), (1, 1))

    def test_rejects_non_png(self):
        with self.assertRaises(SyncError):
            png_size(b"not a png at all........")


class R7Tests(unittest.TestCase):
    def test_rounds_like_the_client_serializer(self):
        self.assertEqual(r7(103.84839999999998), 103.8484)
        self.assertEqual(r7(1.3057999999999998), 1.3058)
        self.assertEqual(r7(1.0), 1.0)


class IconSpecAnchorTests(unittest.TestCase):
    def test_native_center_at_scale_one(self):
        self.assertEqual(IconSpec.from_png(PNG_1X1, "x.png").anchor, (0, 0))
        self.assertEqual(IconSpec.from_png(FAKE_PNG_128, "x.png", scale=1.0).anchor, (64, 64))

    def test_display_space_center_at_other_scales(self):
        self.assertEqual(IconSpec.from_png(FAKE_PNG_128, "x.png", scale=0.5).anchor, (32, 32))
        plate = (REPO_ROOT / DEFAULT_ICON_FILE).read_bytes()
        self.assertEqual(png_size(plate), (384, 100))
        self.assertEqual(IconSpec.from_png(plate, DEFAULT_ICON_FILE, scale=0.1125).anchor, (22, 6))

    def test_anchor_clamps_to_at_least_one_pixel(self):
        self.assertEqual(IconSpec.from_png(fake_png(2, 3), "x.png", scale=0.15).anchor, (1, 1))

    def test_explicit_anchor_wins(self):
        icon = IconSpec.from_png(FAKE_PNG_128, "x.png", scale=0.5, anchor=(5, 7))
        self.assertEqual(icon.anchor, (5, 7))


class BaseRateTableTests(unittest.TestCase):
    def test_charged_bands_collapse_and_get_the_footer(self):
        entry = {
            "day_type": "weekdays",
            "schedule": [
                {"start": "07:30", "end": "08:00", "slot": "07:30 - 08:00", "base_rate": 1.5},
                {"start": "08:00", "end": "08:30", "slot": "08:00 - 08:30", "base_rate": 1.5},
                {"start": "08:30", "end": "09:00", "slot": "08:30 - 09:00", "base_rate": 0.0},
                {"start": "11:00", "end": "11:05", "slot": "11:00 - 11:05", "base_rate": 0.5},
                {"start": "11:05", "end": "11:25", "slot": "11:05 - 11:25", "base_rate": 0.5},
            ],
        }
        self.assertEqual(
            base_rate_table(entry),
            "Weekdays · base rate per gantry (car)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "07:30 - 08:30  $1.50\n"
            "11:00 - 11:25  $0.50\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )

    def test_differing_rates_and_non_adjacent_bands_stay_separate(self):
        entry = {
            "schedule": [
                {"start": "08:00", "end": "09:00", "slot": "08:00 - 09:00", "base_rate": 1.0},
                {"start": "09:00", "end": "10:00", "slot": "09:00 - 10:00", "base_rate": 2.0},
                {"start": "11:00", "end": "12:00", "slot": "11:00 - 12:00", "base_rate": 1.0},
            ],
        }
        self.assertEqual(
            base_rate_table(entry),
            "All days · base rate per gantry (car)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "08:00 - 09:00  $1.00\n"
            "09:00 - 10:00  $2.00\n"
            "11:00 - 12:00  $1.00\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )

    def test_band_without_times_falls_back_to_its_slot_text(self):
        entry = {"schedule": [{"slot": "08:00 - 09:00", "base_rate": 1.0}]}
        self.assertEqual(
            base_rate_table(entry),
            "All days · base rate per gantry (car)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "08:00 - 09:00  $1.00\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )

    def test_free_gantry_reads_as_status_statement_plus_window(self):
        entry = {
            "day_type": "weekdays",
            "schedule": [{"start": "07:30", "end": "09:00", "slot": "07:30 - 09:00", "base_rate": 0.0}],
        }
        self.assertEqual(base_rate_table(entry), "No ERP charge at this gantry\n" + RATES_VALIDITY_WINDOW)


class BaseRateTableVehicleClassTests(unittest.TestCase):
    ENTRY = {
        "day_type": "weekdays",
        "schedule": [
            {"start": "08:00", "end": "09:00", "slot": "08:00 - 09:00", "base_rate": 2.5},
            {"start": "09:00", "end": "10:00", "slot": "09:00 - 10:00", "base_rate": 0.0},
        ],
    }

    def test_motorcycle_halves_the_base_rate(self):
        self.assertEqual(
            base_rate_table(self.ENTRY, "motorcycle", VEHICLE_FACTORS),
            "Weekdays · Motorcycle rate per gantry (×0.5 of car base rate)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "08:00 - 09:00  $1.25\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )

    def test_heavy_goods_vehicle_raises_the_base_rate(self):
        self.assertEqual(
            base_rate_table(self.ENTRY, "hgv", VEHICLE_FACTORS),
            "Weekdays · Heavy goods vehicle rate per gantry (×1.5 of car base rate)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "08:00 - 09:00  $3.75\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )

    def test_very_heavy_goods_vehicle_doubles_the_base_rate(self):
        self.assertEqual(
            base_rate_table(self.ENTRY, "vhg", VEHICLE_FACTORS),
            "Weekdays · Very heavy goods vehicle rate per gantry (×2 of car base rate)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "08:00 - 09:00  $5.00\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )

    def test_car_class_states_the_base_multiplier(self):
        self.assertEqual(
            base_rate_table(self.ENTRY, "car", VEHICLE_FACTORS),
            "Weekdays · Passenger car / taxi / light goods vehicle rate per gantry (car base rate)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "08:00 - 09:00  $2.50\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )

    def test_adjacent_same_rate_bands_still_collapse_after_scaling(self):
        entry = {
            "day_type": "weekdays",
            "schedule": [
                {"start": "08:00", "end": "09:00", "slot": "08:00 - 09:00", "base_rate": 1.5},
                {"start": "09:00", "end": "10:00", "slot": "09:00 - 10:00", "base_rate": 1.5},
            ],
        }
        self.assertEqual(
            base_rate_table(entry, "motorcycle", VEHICLE_FACTORS),
            "Weekdays · Motorcycle rate per gantry (×0.5 of car base rate)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "08:00 - 10:00  $0.75\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )

    def test_free_gantry_is_class_independent(self):
        entry = {"day_type": "weekdays", "schedule": [{"slot": "08:00 - 09:00", "base_rate": 0.0}]}
        self.assertEqual(
            base_rate_table(entry, "motorcycle", VEHICLE_FACTORS),
            "No ERP charge at this gantry\n" + RATES_VALIDITY_WINDOW,
        )

    def test_unknown_class_fails_loudly(self):
        with self.assertRaises(VehicleClassError):
            base_rate_table(self.ENTRY, "spacecraft", VEHICLE_FACTORS)

    def test_class_missing_from_factors_fails_loudly(self):
        with self.assertRaises(VehicleClassError):
            base_rate_table(self.ENTRY, "motorcycle", {"passenger_car_light_good_taxi": 1.0})

    def test_class_without_factors_fails_loudly(self):
        with self.assertRaises(VehicleClassError):
            base_rate_table(self.ENTRY, "motorcycle", None)


class RatesSourceCanaryTests(unittest.TestCase):
    RATES_PATH = REPO_ROOT / "data" / "erp" / "gantry-rates-2026-11-23.json"

    def test_source_declares_weekdays_only(self):
        data = json.loads(self.RATES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(data["day_types_covered"], ["weekdays"])

    def test_every_gantry_entry_is_weekdays(self):
        data = json.loads(self.RATES_PATH.read_text(encoding="utf-8"))
        day_types = {entry.get("day_type") for entry in data["gantries"].values()}
        self.assertEqual(day_types, {"weekdays"})

    def test_validity_window_matches_the_committed_revision(self):
        data = json.loads(self.RATES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(data["effective_date"], "2026-11-23")
        self.assertIn("23 Nov", RATES_VALIDITY_WINDOW)


class ResolveIconTests(unittest.TestCase):
    def test_prefers_git_show_of_the_href_ref(self):
        calls = []

        def fake_git_show(repo_root, ref, path):
            calls.append((str(repo_root), ref, path))
            return PNG_1X1

        href = "https://raw.githubusercontent.com/jloh02/erp-map/representations-test/assets/erp-icons/x.png"
        data = resolve_icon_bytes(href, repo_root=Path("/repo"), git_show=fake_git_show)
        self.assertEqual(data, PNG_1X1)
        self.assertEqual(calls, [("/repo", "representations-test", "assets/erp-icons/x.png")])

    def test_falls_back_to_working_tree(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        path = tmp / "assets" / "erp-icons" / "x.png"
        path.parent.mkdir(parents=True)
        path.write_bytes(PNG_1X1)
        href = "https://raw.githubusercontent.com/jloh02/erp-map/dev/assets/erp-icons/x.png"
        data = resolve_icon_bytes(href, repo_root=tmp, git_show=lambda *args: None)
        self.assertEqual(data, PNG_1X1)

    def test_unresolvable_repo_icon_fails_loudly(self):
        href = "https://raw.githubusercontent.com/jloh02/erp-map/nope/assets/missing.png"
        with self.assertRaises(SyncError):
            resolve_icon_bytes(href, repo_root=Path("/nonexistent"), git_show=lambda *args: None)


KML_FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <Placemark>
      <name>V1 · 1 · Victoria Street</name>
      <description>plate</description>
      <Style><IconStyle><Icon>
        <href>https://raw.githubusercontent.com/jloh02/erp-map/representations-test/assets/erp-icons/erp-plate-96x36.png</href>
      </Icon></IconStyle></Style>
      <Point><coordinates>103.8484,1.3058</coordinates></Point>
    </Placemark>
    <Placemark>
      <name>V2 · 1 · Victoria Street</name>
      <description>line</description>
      <LineStyle><color>ff1967d2</color><width>4</width></LineStyle>
      <LineString><coordinates>103.8484475,1.3029581 103.8483524,1.3030418</coordinates></LineString>
    </Placemark>
    <Placemark>
      <name>V1 · 1 · Victoria Street</name>
      <description>duplicate name</description>
      <Point><coordinates>103.85,1.3058</coordinates></Point>
    </Placemark>
  </Document>
</kml>
"""


class KmlSpecTests(unittest.TestCase):
    def write_kml(self, text=KML_FIXTURE):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        path = tmp / "fixture.kml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_points_only_with_counted_line_skips(self):
        with mock.patch("erpmap.sync.resolve_icon_bytes", return_value=PNG_1X1):
            features, skipped = features_from_kml(self.write_kml())
        self.assertEqual(skipped, ["V2 · 1 · Victoria Street"])
        self.assertEqual(len(features), 2)
        point, dup = features
        self.assertEqual(point.point, (103.8484, 1.3058))
        self.assertEqual(point.name, "V1 · 1 · Victoria Street")
        self.assertEqual(point.description, "plate")
        self.assertEqual(point.id, "v1-1-victoria-street")
        self.assertIsNotNone(point.icon)
        self.assertEqual(point.icon.anchor, (0, 0))
        self.assertEqual(dup.id, "v1-1-victoria-street-2")
        self.assertIsNone(dup.icon)
        self.assertEqual(len({f.id for f in features}), 2)

    def test_missing_file_fails_loudly(self):
        with self.assertRaises(SyncError):
            features_from_kml(Path("/nonexistent/x.kml"))

    def test_placemark_without_point_geometry_fails_loudly(self):
        kml = (
            '<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2">'
            "<Document><Placemark><name>p</name>"
            "<Polygon><outerBoundaryIs><LinearRing><coordinates>0,0 1,1 2,2 0,0</coordinates>"
            "</LinearRing></outerBoundaryIs></Polygon></Placemark></Document></kml>"
        )
        with self.assertRaises(SyncError):
            features_from_kml(self.write_kml(kml))


JOIN_FIXTURE = {
    "archive": [
        {"shp_record": 527, "coordinates": [[103.855, 1.300], [103.856, 1.301]]},
    ],
    "metadata": {"effective_date": "2026-11-23", "attribution": "test attribution"},
    "spine": [
        {
            "gantry_id": 1,
            "location": "Victoria Street",
            "status": "matched",
            "match_source": "auto",
            "distance_m": 0.0,
            "shp_record": 527,
            "stale": False,
            "geometry": [[103.8558, 1.30036], [103.8557, 1.30045]],
        },
        {
            "gantry_id": 2,
            "location": "Ambiguous Street",
            "status": "ambiguous",
            "match_source": "mirror:duplicate",
            "distance_m": None,
            "shp_record": None,
            "stale": False,
        },
        {
            "gantry_id": 3,
            "location": "King Alberts Avenue",
            "status": "matched",
            "match_source": "auto",
            "distance_m": 1.2,
            "shp_record": None,
            "stale": False,
            "geometry": [[103.8568, 1.30036], [103.8567, 1.30045]],
        },
    ],
}
RATES_FIXTURE = {
    "effective_date": "2026-11-23",
    "gantries": {
        "1": {
            "day_type": "weekdays",
            "location": "Victoria Street",
            "schedule": [
                {"start": "08:00", "end": "08:05", "slot": "08:00 - 08:05", "base_rate": 1.0},
                {"start": "08:05", "end": "09:00", "slot": "08:05 - 09:00", "base_rate": 0.5},
            ],
        },
        "3": {
            "day_type": "weekdays",
            "location": "King Alberts Avenue",
            "schedule": [
                {"start": "07:30", "end": "09:00", "slot": "07:30 - 09:00", "base_rate": 0.0},
            ],
        },
    },
    "vehicle_factors": {
        "motorcycle": 0.5,
        "passenger_car_light_good_taxi": 1.0,
        "heavy_good_vehicle_small_bus": 1.5,
        "very_heavy_good_vehicle_big_bus": 2.0,
    },
}


class JoinedSpecTests(unittest.TestCase):
    def build(self, joined=JOIN_FIXTURE, rates=RATES_FIXTURE, **kwargs):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        paths = {}
        for name, payload in (("joined", joined), ("rates", rates)):
            path = tmp / f"{name}.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            paths[name] = path
        return features_from_joined(paths["joined"], paths["rates"], **kwargs)

    def test_midpoint_points_with_plate_and_compact_descriptions(self):
        features, gaps = self.build()
        self.assertEqual([f.id for f in features], ["erp-gantry-1", "erp-gantry-3"])
        one, three = features
        self.assertEqual(one.point, ((103.8558 + 103.8557) / 2, (1.30036 + 1.30045) / 2))
        self.assertEqual(one.name, "1 · Victoria Street")
        self.assertEqual(
            one.description,
            "Weekdays · base rate per gantry (car)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "08:00 - 08:05  $1.00\n"
            "08:05 - 09:00  $0.50\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )
        self.assertEqual(three.description, "No ERP charge at this gantry\n" + RATES_VALIDITY_WINDOW)
        self.assertEqual([g["gantry_id"] for g in gaps], [2])
        plate = (REPO_ROOT / DEFAULT_ICON_FILE).read_bytes()
        width, height = png_size(plate)
        self.assertEqual((width, height), (384, 100))
        for feature in features:
            self.assertEqual(feature.icon.source, DEFAULT_ICON_FILE)
            self.assertEqual(feature.icon.scale, DEFAULT_ICON_SCALE)
            self.assertEqual(feature.icon.scale, 0.1125)
            self.assertEqual(
                feature.icon.anchor, (max(1, round(width * 0.1125 / 2)), max(1, round(height * 0.1125 / 2)))
            )
            self.assertEqual(feature.icon.b64, base64.b64encode(plate).decode("ascii"))

    def test_icon_file_override_applies_to_every_feature(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        override = tmp / "custom-marker.png"
        override.write_bytes(FAKE_PNG_128)
        features, _ = self.build(icon_override=override)
        self.assertEqual(len(features), 2)
        for feature in features:
            self.assertEqual(feature.icon.source, "custom-marker.png")
            self.assertEqual(feature.icon.b64, base64.b64encode(FAKE_PNG_128).decode("ascii"))
            self.assertEqual(feature.icon.scale, DEFAULT_ICON_SCALE)

    def test_icon_scale_override(self):
        features, _ = self.build(icon_scale=0.3)
        width, height = png_size((REPO_ROOT / DEFAULT_ICON_FILE).read_bytes())
        for feature in features:
            self.assertEqual(feature.icon.scale, 0.3)
            self.assertEqual(feature.icon.anchor, (max(1, round(width * 0.3 / 2)), max(1, round(height * 0.3 / 2))))

    def test_effective_date_mismatch_fails(self):
        bad = json.loads(json.dumps(RATES_FIXTURE))
        bad["effective_date"] = "2026-01-01"
        with self.assertRaises(SyncError):
            self.build(rates=bad)

    def test_missing_rates_entry_fails(self):
        joined = json.loads(json.dumps(JOIN_FIXTURE))
        joined["spine"][0]["gantry_id"] = 99
        with self.assertRaises(SyncError):
            self.build(joined=joined)

    def test_vehicle_class_renders_scaled_rates(self):
        features, _ = self.build(vehicle_class="motorcycle")
        one, three = features
        self.assertEqual(
            one.description,
            "Weekdays · Motorcycle rate per gantry (×0.5 of car base rate)\n"
            "Effective 23 Nov - 31 Dec 2026\n"
            "08:00 - 08:05  $0.50\n"
            "08:05 - 09:00  $0.25\n"
            "free otherwise · no ERP on Sat, Sun & public holidays",
        )
        self.assertEqual(three.description, "No ERP charge at this gantry\n" + RATES_VALIDITY_WINDOW)

    def test_vehicle_class_namespaces_feature_ids(self):
        id_sets = {}
        for slug in ("motorcycle", "car", "hgv", "vhg"):
            features, _ = self.build(vehicle_class=slug)
            ids = [f.id for f in features]
            self.assertEqual(ids, [f"{slug}-erp-gantry-1", f"{slug}-erp-gantry-3"], ids)
            id_sets[slug] = set(ids)
        self.assertEqual(len(set().union(*id_sets.values())), 8)
        plain, _ = self.build()
        plain_ids = {f.id for f in plain}
        self.assertEqual(plain_ids, {"erp-gantry-1", "erp-gantry-3"})
        self.assertFalse(set().union(*id_sets.values()) & plain_ids)

    def test_vehicle_class_unknown_fails_loudly(self):
        with self.assertRaises(VehicleClassError):
            self.build(vehicle_class="spacecraft")

    def test_vehicle_class_without_factors_fails_loudly(self):
        rates = json.loads(json.dumps(RATES_FIXTURE))
        del rates["vehicle_factors"]
        with self.assertRaises(VehicleClassError):
            self.build(rates=rates, vehicle_class="motorcycle")


class PlanDiffTests(unittest.TestCase):
    def feature(self, fid, name="n", description="d", point=(103.85, 1.30), icon=None, rate=None):
        return Feature(id=fid, name=name, description=description, point=point, icon=icon, rate=rate)

    def test_adds_updates_deletes_and_unchanged(self):
        live = {
            "keep": live_marker("keep", name="n", description="d", geo=point_geo(1.3, 103.85)),
            "update": live_marker("update", name="old", description="d", geo=point_geo(1.3, 103.85)),
            "drop": live_marker("drop", name="n", description="d", geo=point_geo(1.3, 103.85)),
        }
        features = [
            self.feature("keep"),
            self.feature("update", name="new"),
            self.feature("added"),
        ]
        plan = plan_diff(live, {}, features)
        self.assertEqual([f.id for f in plan.adds], ["added"])
        self.assertEqual([(f.id, list(c)) for f, c in plan.updates], [("update", ["name"])])
        self.assertEqual(plan.updates[0][1]["name"], ("old", "new"))
        self.assertEqual(plan.deletes, ["drop"])
        self.assertEqual(plan.unchanged, 1)

    def test_geometry_drift_is_delete_plus_add(self):
        live = {"m1": live_marker("m1", geo=point_geo(1.3, 103.85))}
        moved = self.feature("m1", point=(103.9, 1.4))
        plan = plan_diff(live, {}, [moved])
        self.assertEqual(plan.deletes, ["m1"])
        self.assertEqual([f.id for f in plan.adds], ["m1"])
        self.assertEqual(plan.updates, [])

    def test_icon_drift_needs_style_but_matching_icon_is_unchanged(self):
        icon = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        sha = hashlib.sha256(icon.b64.encode()).hexdigest()
        live_icons = {"m1": {"len": len(icon.b64), "sha": sha, "anchor": [0, 0], "scale": 1.0}}
        live = {"m1": live_marker("m1", geo=point_geo(1.3, 103.85))}

        plan = plan_diff(live, live_icons, [self.feature("m1", icon=icon)])
        self.assertEqual(plan.styles, [])
        self.assertEqual(plan.unchanged, 1)

        stale = {"m1": {"len": len(icon.b64), "sha": "0" * 64, "anchor": [0, 0], "scale": 1.0}}
        plan = plan_diff(live, stale, [self.feature("m1", icon=icon)])
        self.assertEqual([fid for fid, _ in plan.styles], ["m1"])


class CanaryTests(unittest.TestCase):
    def test_pass(self):
        model = make_model([target_layer(), protected_layer()])
        self.assertEqual(canary_errors(model, MID, LAYER, [ICON_LAYER]), [])

    def test_http_status_and_token(self):
        model = make_model([target_layer()], http_status=500)
        self.assertTrue(any("HTTP 500" in e for e in canary_errors(model, MID, LAYER, [])))

        model = make_model([target_layer()])
        model.token_present = False
        self.assertTrue(any("xsrf" in e for e in canary_errors(model, MID, LAYER, [])))

    def test_bad_protocol_version(self):
        for proto in (True, "2", 0, None, 1.5):
            model = make_model([target_layer()], proto=proto)
            self.assertTrue(
                any("protocol version" in e for e in canary_errors(model, MID, LAYER, [])),
                f"proto {proto!r} should fail the canary",
            )

    def test_missing_target_or_protected_layer(self):
        model = make_model([protected_layer()])
        self.assertTrue(any("target layer" in e for e in canary_errors(model, MID, LAYER, [ICON_LAYER])))

        model = make_model([target_layer()])
        self.assertTrue(any("protected" in e for e in canary_errors(model, MID, LAYER, [ICON_LAYER])))

    def test_marker_slot_shape(self):
        markers = [live_marker("m1", slots=11)]
        model = make_model([target_layer(markers=markers)])
        self.assertTrue(any("expected 12" in e for e in canary_errors(model, MID, LAYER, [])))

    def test_style_slot_shape(self):
        model = make_model([target_layer(style_ok=False)])
        self.assertTrue(any("style slot (6)" in e for e in canary_errors(model, MID, LAYER, [])))


class WireEncoderTests(unittest.TestCase):
    def test_envelope_carries_derived_protocol_version(self):
        request = encode_request(MID, 2, [["lv"]])
        self.assertEqual(len(request), 31)
        self.assertEqual(request[0], MID)
        self.assertEqual(request[2], 2)
        self.assertEqual(request[30], [["lv"]])
        for proto in (True, "2", 0, None):
            with self.assertRaises(SyncError):
                encode_request(MID, proto, [])

    def test_addfeatures_point_shape_matches_proven_test1_wire(self):
        feature = Feature(id="feat-1", name="N", description="D", point=(103.85, 1.30))
        lv = [MID, [None, [encode_add_feature(feature)], None, LAYER]]
        request = encode_request(MID, 2, [lv])
        self.assertEqual(request[30][0][0], MID)
        xu = request[30][0][1]
        self.assertEqual(xu[3], LAYER)
        gps = xu[1]
        self.assertEqual(len(gps), 1)
        gp = gps[0]
        self.assertEqual(len(gp), 12)
        self.assertEqual(gp[0], "feat-1")
        attrs = {a[9]: a for a in gp[11]}
        self.assertEqual(set(attrs), {GEO_KEY, PLACE_REF_KEY, META_KEY, NAME_KEY, DESCRIPTION_KEY})
        geo_attr = attrs[GEO_KEY]
        self.assertEqual(geo_attr[6], [[[1.3, 103.85]]])
        self.assertIsNone(geo_attr[4])
        self.assertEqual(attrs[NAME_KEY][4], "N")
        self.assertEqual(attrs[DESCRIPTION_KEY][4], "D")
        for attr in gp[11]:
            self.assertEqual(attr[7], 1)
            self.assertEqual(len(attr), 10)

    def test_updatefeatures_shape_matches_proven_client_wire(self):
        feature = Feature(id="m1", name="new", description="d", point=(103.85, 1.3))
        lv = lv_updatefeatures(MID, LAYER, [(feature, {"name": ("old", "new")})])
        self.assertEqual(lv[0], MID)
        self.assertEqual(lv[1:4], [None, None, None])
        iv = lv[4]
        self.assertEqual(iv[1][0][0], "m1")
        self.assertEqual(iv[3], LAYER)
        attrs = iv[1][0][11]
        self.assertEqual(len(attrs), 1)
        self.assertEqual(attrs[0][9], NAME_KEY)
        self.assertEqual(attrs[0][4], "new")
        with self.assertRaises(SyncError):
            encode_update_feature(feature, {})

    def test_updatefeatures_includes_rate_when_changed(self):
        feature = Feature(id="m1", name="n", description="d", point=(103.85, 1.3), rate="$2")
        gp = encode_update_feature(feature, {"rate": ("$1", "$2")})
        attrs = gp[11]
        self.assertEqual(attrs[0][9], RATE_KEY)
        self.assertEqual(attrs[0][4], "$2")

    def test_setstylerule_shape_matches_proven_test2b_wire(self):
        icon = IconSpec(b64="QUJDREVG", anchor=(16, 16), scale=0.25, source="erp-sign-plate.png")
        lv = encode_style_rule(MID, LAYER, "feat-1", icon)
        self.assertEqual(lv[0], MID)
        self.assertEqual(len(lv), 30)
        self.assertEqual(lv[1:29], [None] * 28)
        mm = lv[29]
        self.assertEqual(mm[0], LAYER)
        self.assertEqual(mm[1:3], [None, None])
        om = mm[3]
        self.assertEqual(om[0], "feat-1")
        self.assertEqual(om[1], [[[[2, None, [["QUJDREVG", 0.25], [16, 16]]]]]])

    def test_setstylerule_without_anchor_omits_vp_field2(self):
        icon = IconSpec(b64="QUJD", anchor=None, scale=1.0, source="x.png")
        lv = encode_style_rule(MID, LAYER, "f1", icon)
        vp = lv[29][3][1][0][0][0][2]
        self.assertEqual(vp, [["QUJD", 1.0]])

    def test_deletefeatures_shape_matches_proven_test2d_wire(self):
        lv = lv_deletefeatures(MID, LAYER, ["f1", "f2"])
        self.assertEqual(lv, [MID, None, [None, ["f1", "f2"], LAYER]])

    def test_no_data_prefix_ever_embedded(self):
        icon = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        lv = encode_style_rule(MID, LAYER, "f1", icon)
        self.assertNotIn("data:", json.dumps(lv))


class WireTestTests(unittest.TestCase):
    def test_experiment_catalog(self):
        self.assertEqual(WIRE_TEST_EXPERIMENTS, ("point-single", "points-batch"))
        for experiment in WIRE_TEST_EXPERIMENTS:
            features = _wire_test_features(experiment)
            self.assertTrue(features)
            self.assertTrue(all(f.id.startswith("_sync_wt_") for f in features))

    def test_unknown_experiment_raises(self):
        with self.assertRaises(SyncError):
            wire_test_stages("nope", MID, 2, LAYER)
        with self.assertRaises(SyncError):
            _wire_test_features("nope")

    def test_point_single_wires(self):
        stages = wire_test_stages("point-single", MID, 2, LAYER)
        self.assertEqual([label for label, _ in stages], ["add", "cleanup-delete"])
        add = stages[0][1]
        self.assertEqual(add[30][0][1][1][0][0], "_sync_wt_pt_single")
        self.assertEqual(len(add[30][0][1][1]), 1)
        cleanup = stages[1][1]
        self.assertEqual(cleanup[30][0][2], [None, ["_sync_wt_pt_single"], LAYER])

    def test_points_batch_is_one_request_with_three_gps(self):
        stages = wire_test_stages("points-batch", MID, 2, LAYER)
        add = stages[0][1]
        gps = add[30][0][1][1]
        self.assertEqual(len(gps), 3)
        self.assertEqual([gp[0] for gp in gps], ["_sync_wt_pt_batch_1", "_sync_wt_pt_batch_2", "_sync_wt_pt_batch_3"])


class RunWireTestTests(unittest.TestCase):
    POINT_ID = "_sync_wt_pt_single"

    def transport(self, reads, writes):
        class FakeTransport:
            def __init__(self):
                self._reads = list(reads)
                self._writes = list(writes)
                self.write_calls = []

            def read_model(self, target):
                return self._reads.pop(0)

            def write(
                self,
                wire,
                target_layer,
                expect_target,
                expect_protected,
                landed=None,
                expect_names=None,
                expect_inventory=None,
                expect_attrs=None,
                expect_icons=None,
                expect_marker_ids=None,
            ):
                self.write_calls.append({"expect_target": expect_target, "expect_protected": expect_protected})
                return self._writes.pop(0)

        return FakeTransport()

    def run_probe(self, reads, writes):
        transport = self.transport(reads, writes)
        args = SimpleNamespace(experiment="point-single", map_id=MID, layer=LAYER, protect=[ICON_LAYER])
        with mock.patch("erpmap.sync._append_wire_test_note") as note_mock, contextlib.redirect_stdout(io.StringIO()):
            code = run_wire_test(args, transport)
        return code, transport, note_mock

    def ok(self):
        return {
            "httpStatus": 200,
            "bytes": 87,
            "body": ')]}\'\n\n[[["mp.m",0,null,[["mp.s",0]],null,[1797243432,289314000]],["e",2,null,null,87]]]',
        }

    def not_ok(self):
        return {
            "httpStatus": 200,
            "bytes": 87,
            "body": ')]}\'\n\n[[["mp.m",1,null,null,null,null,[0,0]],["e",2,null,null,87]]]',
        }

    def model(self, markers):
        return make_model([target_layer(markers=markers), protected_layer()])

    def marker(self):
        return [
            live_marker(
                self.POINT_ID,
                name="SYNC-WT-PT-SINGLE",
                description="erpmap-sync wire-test point - safe to delete",
                geo=point_geo(1.301, 103.849),
            )
        ]

    def test_clean_run_passes(self):
        reads = [
            self.model([]),
            self.model(self.marker()),
            self.model(self.marker()),
            self.model([]),
        ]
        writes = [self.ok(), self.ok()]
        code, transport, note_mock = self.run_probe(reads, writes)
        self.assertEqual(code, 0)
        self.assertEqual(note_mock.call_args[0][1], "PASS")
        self.assertEqual(len(transport.write_calls), 2)

    def test_failed_add_fails_the_verdict(self):
        reads = [
            self.model([]),
            self.model([]),
            self.model([]),
            self.model([]),
        ]
        writes = [self.not_ok()]
        code, transport, note_mock = self.run_probe(reads, writes)
        self.assertEqual(code, 1)
        self.assertEqual(note_mock.call_args[0][1], "FAIL")
        self.assertEqual(len(transport.write_calls), 1)

    def test_non_empty_test_layer_fails_the_canary(self):
        reads = [self.model(self.marker())]
        writes = []
        code, transport, _ = self.run_probe(reads, writes)
        self.assertEqual(code, 1)
        self.assertEqual(len(transport.write_calls), 0)

    def test_dropped_add_fails_even_with_ok_ack(self):
        reads = [
            self.model([]),
            self.model([]),
            self.model([]),
            self.model([]),
        ]
        writes = [self.ok()]
        code, transport, note_mock = self.run_probe(reads, writes)
        self.assertEqual(code, 1)
        self.assertEqual(note_mock.call_args[0][1], "FAIL")
        self.assertEqual(len(transport.write_calls), 1)

    def test_failed_verification_skips_cleanup_and_reports_ids(self):
        drifted = make_model(
            [
                target_layer(markers=self.marker()),
                {"id": ICON_LAYER, "name": "Protected", "marker_count": 99, "style_ok": True, "style_icon_count": 55},
            ]
        )
        reads = [self.model([]), drifted, drifted, drifted]
        writes = [self.ok()]
        code, transport, note_mock = self.run_probe(reads, writes)
        self.assertEqual(code, 1)
        self.assertEqual(note_mock.call_args[0][1], "FAIL")
        self.assertEqual(len(transport.write_calls), 1)

    def test_partial_add_skips_cleanup_with_exactly_one_post(self):
        partial = make_model([target_layer(markers=[live_marker("_sync_wt_pt_batch_1")]), protected_layer()])
        reads = [self.model([]), partial, partial, partial]
        writes = [self.ok()]
        transport = self.transport(reads, writes)
        args = SimpleNamespace(experiment="points-batch", map_id=MID, layer=LAYER, protect=[ICON_LAYER])
        with (
            mock.patch("erpmap.sync._append_wire_test_note") as note_mock,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = run_wire_test(args, transport)
        self.assertEqual(code, 1)
        self.assertEqual(note_mock.call_args[0][1], "FAIL")
        self.assertEqual(len(transport.write_calls), 1)

    def test_protect_defaults_cover_every_other_layer(self):
        reads = [self.model([]), self.model([]), self.model([]), self.model([])]
        writes = [self.ok()]
        transport = self.transport(reads, writes)
        args = SimpleNamespace(experiment="point-single", map_id=MID, layer=LAYER, protect=[])
        with mock.patch("erpmap.sync._append_wire_test_note") as note_mock, contextlib.redirect_stdout(io.StringIO()):
            code = run_wire_test(args, transport)
        self.assertEqual(code, 1)
        self.assertEqual(note_mock.call_args[0][1], "FAIL")
        self.assertEqual(transport.write_calls[0]["expect_protected"], {ICON_LAYER: 55})

    def test_final_read_rejects_extra_layer_after_cleanup(self):
        extra = {"id": "EXTRA", "name": "newcomer", "marker_count": 0, "style_ok": True, "style_icon_count": 0}
        final_model = make_model([target_layer(), protected_layer(), extra])
        reads = [self.model([]), self.model(self.marker()), self.model(self.marker()), final_model]
        writes = [self.ok(), self.ok()]
        code, transport, note_mock = self.run_probe(reads, writes)
        self.assertEqual(code, 1)
        self.assertEqual(note_mock.call_args[0][1], "FAIL")
        self.assertEqual(len(transport.write_calls), 2)

    def test_cleanup_failure_is_not_labelled_skipped(self):
        reads = [
            self.model([]),
            self.model(self.marker()),
            self.model(self.marker()),
            self.model(self.marker()),
        ]
        writes = [self.ok(), self.not_ok()]
        transport = self.transport(reads, writes)
        args = SimpleNamespace(experiment="point-single", map_id=MID, layer=LAYER, protect=[ICON_LAYER])
        with (
            mock.patch("erpmap.sync._append_wire_test_note"),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = run_wire_test(args, transport)
        self.assertEqual(code, 1)
        self.assertIn("not empty after cleanup", out.getvalue())
        self.assertNotIn("cleanup skipped", out.getvalue())


class BatchingTests(unittest.TestCase):
    def feature(self, fid):
        return Feature(id=fid, name=fid, description="d", point=(103.85, 1.3))

    def test_order_and_caps(self):
        cap = 4
        plan = SyncPlan(
            deletes=[f"d{i}" for i in range(10)],
            adds=[self.feature(f"a{i}") for i in range(6)],
            updates=[(self.feature(f"u{i}"), {"name": ("o", "n")}) for i in range(2)],
            styles=[(f"s{i}", IconSpec(b64="QUJD", anchor=None, scale=1.0, source="x")) for i in range(5)],
        )
        batches = build_batches(plan, cap)
        ops = [b.op for b in batches]
        self.assertEqual(ops, ["add", "add", "update", "style", "style", "delete", "delete", "delete"])
        self.assertTrue(all(len(b.items) <= cap for b in batches))
        self.assertEqual([len(b.items) for b in batches if b.op == "delete"], [4, 4, 2])
        self.assertEqual([len(b.items) for b in batches if b.op == "add"], [4, 2])
        self.assertEqual([len(b.items) for b in batches if b.op == "style"], [4, 1])

    def test_migration_orders_replacements_before_legacy_deletes(self):
        plan = SyncPlan(deletes=["erp-gantry-1"], adds=[self.feature("car-erp-gantry-1")])
        self.assertEqual([b.op for b in build_batches(plan)], ["add", "delete"])

    def test_overlapping_ids_keep_delete_before_add(self):
        plan = SyncPlan(deletes=["m1"], adds=[self.feature("m1")])
        self.assertEqual([b.op for b in build_batches(plan)], ["delete", "add"])

    def test_batch_size_bounds(self):
        for size in (0, DEFAULT_BATCH_SIZE + 1, -1):
            with self.assertRaises(SyncError):
                build_batches(SyncPlan(), size)

    def test_default_batch_size_stays_below_proven_noop_threshold(self):
        self.assertLessEqual(DEFAULT_BATCH_SIZE, 15)
        self.assertGreaterEqual(DEFAULT_BATCH_SIZE, 1)

    def test_batch_request_shapes(self):
        request = batch_request(MID, 2, LAYER, Batch("delete", ["f1"]))
        self.assertEqual(request[30], [[MID, None, [None, ["f1"], LAYER]]])


class AckTests(unittest.TestCase):
    def test_ok_ack(self):
        body = ')]}\'\n\n[[["mp.m",0,null,[["mp.s",0]],null,[1797163710,392729000]],["e",2,null,null,87]]]'
        ok, detail = parse_mutate_ack(body)
        self.assertTrue(ok)
        self.assertIn("mp.m status 0", detail)

    def test_error_and_garbage(self):
        ok, _ = parse_mutate_ack(')]}\'\n\n[[["mp.m",1,null,null,null,null,[0,0]]]]')
        self.assertFalse(ok)
        ok, _ = parse_mutate_ack("<html>nope</html>")
        self.assertFalse(ok)


class ReadbackTests(unittest.TestCase):
    def test_add_readback_ok(self):
        feature = Feature(id="f1", name="N", description="D", point=(103.85, 1.3))
        marker = live_marker("f1", name="N", description="D", geo=point_geo(1.3, 103.85))
        model = make_model([target_layer(markers=[marker]), protected_layer()])
        errors = verify_readback(model, LAYER, Batch("add", [feature]), {"f1"}, {ICON_LAYER: 55})
        self.assertEqual(errors, [])

    def test_add_readback_detects_missing_and_drift(self):
        feature = Feature(id="f1", name="N", description="D", point=(103.85, 1.3))
        wrong_geo = live_marker("f1", name="N", description="D", geo=point_geo(9.9, 9.9))
        model = make_model([target_layer(markers=[wrong_geo])])
        errors = verify_readback(model, LAYER, Batch("add", [feature]), {"f1"}, {})
        self.assertTrue(any("geometry mismatch" in e for e in errors))

        empty = make_model([target_layer()])
        errors = verify_readback(empty, LAYER, Batch("add", [feature]), {"f1"}, {})
        self.assertTrue(any("missing after add" in e for e in errors))

    def test_style_readback(self):
        icon = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        sha = hashlib.sha256(icon.b64.encode()).hexdigest()
        good = make_model(
            [target_layer(icons={"f1": {"len": len(icon.b64), "sha": sha, "anchor": [0, 0], "scale": 1.0}})]
        )
        self.assertEqual(verify_readback(good, LAYER, Batch("style", [("f1", icon)]), set(), {}), [])

        bad_sha = make_model([target_layer(icons={"f1": {"len": 4, "sha": "0" * 64, "anchor": [0, 0], "scale": 1.0}})])
        errors = verify_readback(bad_sha, LAYER, Batch("style", [("f1", icon)]), set(), {})
        self.assertTrue(any("hash mismatch" in e for e in errors))

        missing = make_model([target_layer()])
        errors = verify_readback(missing, LAYER, Batch("style", [("f1", icon)]), set(), {})
        self.assertTrue(any("no icon entry" in e for e in errors))

    def test_delete_readback_and_containment(self):
        marker = live_marker("f1")
        model = make_model([target_layer(markers=[marker]), protected_layer(marker_count=54)])
        errors = verify_readback(model, LAYER, Batch("delete", ["f1"]), set(), {ICON_LAYER: 55})
        self.assertTrue(any("still present" in e for e in errors))
        self.assertTrue(any("drifted" in e for e in errors))

    def test_marker_set_mismatch_reported(self):
        model = make_model([target_layer(markers=[live_marker("f1"), live_marker("extra")])])
        errors = verify_readback(model, LAYER, Batch("add", []), {"f1"}, {})
        self.assertTrue(any("extra=['extra']" in e for e in errors))


class CliTests(unittest.TestCase):
    def test_help_and_defaults(self):
        parser = build_parser()
        args = parser.parse_args(["--map-id", MID, "--layer", LAYER, "--from-kml", "x.kml"])
        self.assertEqual(args.mode, "plan")
        self.assertFalse(args.apply)
        self.assertEqual(args.batch_size, DEFAULT_BATCH_SIZE)
        args = parser.parse_args(["apply", "--map-id", MID, "--layer", LAYER, "--from-joined"])
        self.assertEqual(args.mode, "apply")

    def test_wire_test_mode_and_experiment(self):
        parser = build_parser()
        args = parser.parse_args(["wire-test", "--map-id", MID, "--layer", LAYER, "--experiment", "points-batch"])
        self.assertEqual(args.mode, "wire-test")
        self.assertEqual(args.experiment, "points-batch")

    def test_icon_file_parsed_and_refused_without_from_joined(self):
        parser = build_parser()
        args = parser.parse_args(["--map-id", MID, "--layer", LAYER, "--from-joined", "--icon-file", "icon.png"])
        self.assertEqual(args.icon_file, "icon.png")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["--map-id", MID, "--layer", LAYER, "--from-kml", "x.kml", "--icon-file", "icon.png"])
        self.assertEqual(code, 1)
        self.assertIn("--from-joined", err.getvalue())

    def test_vehicle_class_parsed_and_refused_without_from_joined(self):
        parser = build_parser()
        args = parser.parse_args(["--map-id", MID, "--layer", LAYER, "--from-joined", "--vehicle-class", "moto"])
        self.assertEqual(args.vehicle_class, "moto")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["--map-id", MID, "--layer", LAYER, "--from-kml", "x.kml", "--vehicle-class", "moto"])
        self.assertEqual(code, 1)
        self.assertIn("--from-joined", err.getvalue())

    def test_vehicle_class_typo_fails_before_any_io(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["--map-id", MID, "--layer", LAYER, "--from-joined", "--vehicle-class", "spacecraft"])
        self.assertEqual(code, 1)
        self.assertIn("spacecraft", err.getvalue())

    def test_vehicle_class_empty_string_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["--map-id", MID, "--layer", LAYER, "--from-joined", "--vehicle-class", ""])
        self.assertEqual(code, 1)
        self.assertIn("empty", err.getvalue())

    def test_layer_optional_with_vehicle_class(self):
        parser = build_parser()
        args = parser.parse_args(["--map-id", MID, "--from-joined", "--vehicle-class", "moto"])
        self.assertIsNone(args.layer)
        self.assertFalse(args.retire_base)

    def test_missing_layer_without_class_or_retire_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["--map-id", MID, "--from-joined"])
        self.assertEqual(code, 1)
        self.assertIn("--layer is required", err.getvalue())

    def test_retire_base_must_run_alone(self):
        for extra in (
            ["--layer", LAYER],
            ["--from-joined"],
            ["--from-kml", "x.kml"],
            ["--from-joined", "--vehicle-class", "car"],
        ):
            with self.subTest(extra=extra):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    code = main(["--map-id", MID, "--retire-base", *extra])
                self.assertEqual(code, 1)
                self.assertIn("standalone", err.getvalue())

    def test_retire_base_alone_parses_without_layer(self):
        parser = build_parser()
        args = parser.parse_args(["--map-id", MID, "--retire-base"])
        self.assertTrue(args.retire_base)
        self.assertIsNone(args.layer)

    def test_delete_layer_must_run_alone(self):
        for extra in (
            ["--layer", LAYER],
            ["--from-joined"],
            ["--retire-base"],
            ["--from-joined", "--vehicle-class", "car"],
        ):
            with self.subTest(extra=extra):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    code = main(["--map-id", MID, "--delete-layer", "Test", *extra])
                self.assertEqual(code, 1)
                self.assertIn("alone", err.getvalue())

    def test_delete_layer_alone_parses_without_layer(self):
        parser = build_parser()
        args = parser.parse_args(["--map-id", MID, "--delete-layer", "Test", "--delete-layer", "Untitled layer"])
        self.assertEqual(args.delete_layer, ["Test", "Untitled layer"])
        self.assertIsNone(args.layer)

    def test_line_surface_is_gone(self):
        parser = build_parser()
        args = parser.parse_args(["--map-id", MID, "--layer", LAYER, "--from-joined"])
        for gone in ("allow_lines", "skip_lines", "manifest"):
            self.assertFalse(hasattr(args, gone), f"--{gone.replace('_', '-')} must be gone from the surface")
        for bad in (
            ["--map-id", MID, "--layer", LAYER, "--from-joined", "--allow-lines"],
            ["--map-id", MID, "--layer", LAYER, "--from-joined", "--skip-lines"],
            ["--map-id", MID, "--layer", LAYER, "--from-joined", "--manifest", "x.json"],
            ["linestring-test", "--map-id", MID, "--layer", LAYER],
        ):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(bad)


class LayerOpEncoderTests(unittest.TestCase):
    MID = "map-123"

    def test_addlayer_payload_at_field_10(self):
        lv = lv_addlayer(self.MID, 1)
        self.assertEqual(len(lv), 10)
        self.assertEqual(lv[0], self.MID)
        self.assertEqual(lv[9], [None, 1])
        self.assertTrue(all(x is None for x in lv[1:9]))

    def test_deletelayer_payload_at_field_11(self):
        lv = lv_deletelayer(self.MID, "layer-abc")
        self.assertEqual(len(lv), 11)
        self.assertEqual(lv[0], self.MID)
        self.assertEqual(lv[10], ["layer-abc"])
        self.assertTrue(all(x is None for x in lv[1:10]))

    def test_updatelayer_payload_at_field_12(self):
        lv = lv_updatelayer(self.MID, "layer-abc", "ERP · Cars")
        self.assertEqual(len(lv), 12)
        self.assertEqual(lv[0], self.MID)
        self.assertEqual(lv[11], ["layer-abc", "ERP · Cars"])
        self.assertTrue(all(x is None for x in lv[1:11]))

    def test_layer_ops_ride_the_same_envelope_as_feature_ops(self):
        req = encode_request(self.MID, 2, [lv_addlayer(self.MID, 1)])
        self.assertEqual(req[0], self.MID)
        self.assertEqual(req[2], 2)
        self.assertEqual(req[30], [[self.MID] + [None] * 8 + [[None, 1]]])


def _real_addlayer_ack() -> str:
    layer = ["P_Z0E69B0ww", "Untitled layer"]
    mp_s = ["mp.s", 0, None, None, None, None, [layer]]
    node = ["mp.m", 0, None, [mp_s]]
    return ")]}'\n\n" + json.dumps([[node]])


class ParseAddlayerAckTests(unittest.TestCase):
    def test_extracts_new_layer_id(self):
        ok, layer_id, detail = parse_addlayer_ack(_real_addlayer_ack())
        self.assertTrue(ok, detail)
        self.assertEqual(layer_id, "P_Z0E69B0ww")

    def test_nonzero_status_is_failure(self):
        bad = ")]}'\n" + json.dumps([[["mp.m", 2, None, []]]])
        ok, layer_id, _ = parse_addlayer_ack(bad)
        self.assertFalse(ok)
        self.assertEqual(layer_id, "")

    def test_malformed_or_unexpected_ack_fails_without_guessing(self):
        cases = (
            "",
            "not json",
            ")]}'\n[]",
            ")]}'\n" + json.dumps([[["mp.m", 0, None, []]]]),
            ")]}'\n" + json.dumps([[["x", 0]]]),
            ")]}'\n" + json.dumps([[["mp.m", 0, None, [["mp.s", 0, None, None, None, None, []]]]]]),
        )
        for bad in cases:
            with self.subTest(bad=bad[:24]):
                ok, layer_id, _ = parse_addlayer_ack(bad)
                self.assertFalse(ok)
                self.assertEqual(layer_id, "")

    def test_inner_status_nonzero_is_failure(self):
        bad = ")]}'\n" + json.dumps(
            [[["mp.m", 0, None, [["mp.s", 5, None, None, None, None, [["P_X", "Untitled layer"]]]]]]]
        )
        ok, layer_id, detail = parse_addlayer_ack(bad)
        self.assertFalse(ok)
        self.assertEqual(layer_id, "")
        self.assertIn("inner status", detail)

    def test_non_mp_s_inner_node_is_failure(self):
        bad = ")]}'\n" + json.dumps(
            [[["mp.m", 0, None, [["mp.x", 0, None, None, None, None, [["P_X", "Untitled layer"]]]]]]]
        )
        ok, layer_id, _ = parse_addlayer_ack(bad)
        self.assertFalse(ok)
        self.assertEqual(layer_id, "")

    def test_id_failing_id_re_is_failure(self):
        bad = ")]}'\n" + json.dumps(
            [[["mp.m", 0, None, [["mp.s", 0, None, None, None, None, [["bad id!", "Untitled layer"]]]]]]]
        )
        ok, layer_id, detail = parse_addlayer_ack(bad)
        self.assertFalse(ok)
        self.assertEqual(layer_id, "")
        self.assertIn("bare id token", detail)


class _FakeTransport:
    def __init__(self, models, acks=()):
        self._models = list(models)
        self.acks = list(acks)
        self.write_calls = []
        self.write_meta = []

    @property
    def model(self):
        return self._models[-1]

    def read_model(self, target):
        if len(self._models) > 1:
            return self._models.pop(0)
        return self._models[0]

    def write_layer(
        self,
        wire,
        expect_protected,
        landed=None,
        expect_names=None,
        expect_inventory=None,
        post_names=None,
        post_inventory=None,
        expect_pre_counts=None,
    ):
        self.write_calls.append((wire, expect_protected, landed))
        self.write_meta.append(
            {
                "expect_names": expect_names,
                "expect_inventory": expect_inventory,
                "post_names": post_names,
                "post_inventory": post_inventory,
                "expect_pre_counts": expect_pre_counts,
            }
        )
        body = self.acks.pop(0) if self.acks else _ok_ack()
        return {"aborted": None, "httpStatus": 200, "bytes": len(body), "body": body}


def _ok_ack():
    return ")]}'\n" + json.dumps([[["mp.m", 0, None, [["mp.s", 0]]]]])


def _addlayer_ack(layer_id):
    layer = [layer_id, "Untitled layer"]
    mp_s = ["mp.s", 0, None, None, None, None, [layer]]
    return ")]}'\n" + json.dumps([[["mp.m", 0, None, [mp_s]]]])


def _model(layers, proto=2):
    return LiveModel(
        http_status=200,
        token_present=True,
        map_id_ok=True,
        proto=proto,
        errors=[],
        layers={lid: {"name": nm, "marker_count": mc} for lid, nm, mc in layers},
    )


def _raw_transport(side_effect):
    t = BrowserTransport.__new__(BrowserTransport)
    t.map_id = "m"
    t.timeout = 1
    t._run = mock.Mock(side_effect=side_effect)
    return t


def _layer_read(layers):
    return {
        "httpStatus": 200,
        "tokenPresent": True,
        "mapIdOk": True,
        "proto": 2,
        "errors": [],
        "layers": layers,
    }


class LayerEnsureRetireTests(unittest.TestCase):
    MID = "map-123"
    CAR = "passenger_car_light_good_taxi"

    def test_ensure_existing_returns_id_without_writing(self):
        transport = _FakeTransport([_model([("L1", "ERP · Cars", 0)])])
        layer_id, _ = ensure_layer(transport, self.MID, self.CAR, apply=True)
        self.assertEqual(layer_id, "L1")
        self.assertEqual(transport.write_calls, [])

    def test_ensure_missing_plan_writes_nothing(self):
        transport = _FakeTransport([_model([("L1", "other", 0)])])
        layer_id, _ = ensure_layer(transport, self.MID, self.CAR, apply=False)
        self.assertIsNone(layer_id)
        self.assertEqual(transport.write_calls, [])

    def test_ensure_missing_apply_creates_then_names(self):
        before = _model([("BASE", "All ERP gantries | preview", 55)])
        after_add = _model([("BASE", "All ERP gantries | preview", 55), ("NEW1", "Untitled layer", 0)])
        after_rename = _model([("BASE", "All ERP gantries | preview", 55), ("NEW1", "ERP · Cars", 0)])
        transport = _FakeTransport([before, after_add, after_rename], acks=[_addlayer_ack("NEW1"), _ok_ack()])
        layer_id, _ = ensure_layer(transport, self.MID, self.CAR, apply=True)
        self.assertEqual(layer_id, "NEW1")
        self.assertEqual(len(transport.write_calls), 2)
        add_wire, add_prot, _ = transport.write_calls[0]
        self.assertEqual(add_wire[30][0][9], [None, 1])
        self.assertIn("BASE", add_prot)
        ren_wire, _, _ = transport.write_calls[1]
        self.assertEqual(ren_wire[30][0][11], ["NEW1", "ERP · Cars"])
        add_meta, ren_meta = transport.write_meta
        self.assertEqual(add_meta["post_names"], {"BASE": "All ERP gantries | preview"})
        self.assertIsNone(add_meta["post_inventory"])
        self.assertEqual(ren_meta["post_inventory"], ["BASE", "NEW1"])
        self.assertEqual(ren_meta["post_names"], {"BASE": "All ERP gantries | preview", "NEW1": "ERP · Cars"})

    def test_ensure_rename_drop_reports_orphan_layer(self):
        before = _model([("BASE", "All ERP gantries | preview", 55)])
        after_add = _model([("BASE", "All ERP gantries | preview", 55), ("NEW1", "Untitled layer", 0)])
        transport = _FakeTransport([before, after_add, after_add], acks=[_addlayer_ack("NEW1"), _ok_ack()])
        with self.assertRaises(SyncError) as ctx:
            ensure_layer(transport, self.MID, self.CAR, apply=True)
        self.assertIn("orphan", str(ctx.exception))

    def test_ensure_stale_ack_id_is_rejected(self):
        before = _model([("BASE", "All ERP gantries | preview", 55)])
        transport = _FakeTransport([before, before, before], acks=[_addlayer_ack("BASE"), _ok_ack()])
        with self.assertRaises(SyncError) as ctx:
            ensure_layer(transport, self.MID, self.CAR, apply=True)
        self.assertIn("ack id", str(ctx.exception))

    def test_addlayer_ack_failure_reports_orphaned_layers(self):
        before = _model([("BASE", "All ERP gantries | preview", 55)])
        after_add = _model([("BASE", "All ERP gantries | preview", 55), ("NEW1", "Untitled layer", 0)])
        transport = _FakeTransport([before, after_add], acks=["unparseable ack"])
        with self.assertRaises(SyncError) as ctx:
            ensure_layer(transport, self.MID, self.CAR, apply=True)
        message = str(ctx.exception)
        self.assertIn("ack not ok", message)
        self.assertIn("orphaned", message)
        self.assertIn("NEW1", message)

    def test_ensure_ack_without_new_layer_in_readback_is_rejected(self):
        before = _model([("BASE", "All ERP gantries | preview", 55)])
        after_add = _model([("BASE", "All ERP gantries | preview", 55), ("NEW1", "Untitled layer", 3)])
        after_rename = _model([("BASE", "All ERP gantries | preview", 55), ("NEW1", "ERP · Cars", 3)])
        transport = _FakeTransport([before, after_add, after_rename], acks=[_addlayer_ack("NEW1"), _ok_ack()])
        with self.assertRaises(SyncError) as ctx:
            ensure_layer(transport, self.MID, self.CAR, apply=True)
        self.assertIn("expected integer 0", str(ctx.exception))

    def test_retire_plan_reports_without_writing(self):
        model = _model([("BASE", "All ERP gantries | [ERP] badge preview (rates 2026-11-23)", 55)])
        transport = _FakeTransport([model])
        layer_id, _ = retire_base(transport, self.MID, apply=False)
        self.assertEqual(layer_id, "BASE")
        self.assertEqual(transport.write_calls, [])

    def test_retire_apply_deletes_and_protects_others(self):
        layers = [("BASE", "All ERP gantries | preview", 55), ("L1", "keep", 3)]
        layers.extend((f"L-{key}", layer_name(key), 7) for key in vehicle_class_names())
        model = _model(layers)
        after = _model([layer for layer in layers if layer[0] != "BASE"])
        transport = _FakeTransport([model, after], acks=[_ok_ack()])
        layer_id, _ = retire_base(transport, self.MID, apply=True)
        self.assertEqual(layer_id, "BASE")
        del_wire, prot, _ = transport.write_calls[0]
        self.assertEqual(del_wire[30][0][10], ["BASE"])
        self.assertNotIn("BASE", prot)
        self.assertEqual(prot.get("L1"), 3)

    def test_retire_apply_rechecks_gate_on_its_own_read(self):
        fresh = _class_layer_model(missing=[layer_name("very_heavy_good_vehicle_big_bus")])
        transport = _FakeTransport([fresh])
        with self.assertRaises(SyncError) as ctx:
            retire_base(transport, self.MID, apply=True)
        self.assertIn("gate closed", str(ctx.exception))
        self.assertEqual(transport.write_calls, [])

    def test_retire_apply_refuses_when_base_id_changed_between_reads(self):
        model = _class_layer_model()
        transport = _FakeTransport([model])
        with self.assertRaises(SyncError) as ctx:
            retire_base(transport, self.MID, apply=True, expect_base_id="SOME_OTHER_ID")
        self.assertIn("changed between reads", str(ctx.exception))
        self.assertEqual(transport.write_calls, [])

    def test_retire_readback_drift_raises(self):
        layers = [("BASE", "All ERP gantries | preview", 55), ("L1", "keep", 3)]
        layers.extend((f"L-{key}", layer_name(key), 7) for key in vehicle_class_names())
        model = _model(layers)
        drifted = _model([layer for layer in layers if layer[0] != "BASE" and layer[0] != "L1"] + [("L1", "keep", 9)])
        transport = _FakeTransport([model, drifted], acks=[_ok_ack()])
        with self.assertRaises(SyncError) as ctx:
            retire_base(transport, self.MID, apply=True)
        self.assertIn("drifted", str(ctx.exception))

    def test_retire_readback_rejects_retained_rename(self):
        layers = [("BASE", "All ERP gantries | preview", 55)]
        layers.extend((f"L-{key}", layer_name(key), 7) for key in vehicle_class_names())
        model = _model(layers)
        renamed = [layer for layer in layers if layer[0] != "BASE"]
        renamed[0] = (renamed[0][0], "something else", renamed[0][2])
        after = _model(renamed)
        transport = _FakeTransport([model, after], acks=[_ok_ack()])
        with self.assertRaises(SyncError) as ctx:
            retire_base(transport, self.MID, apply=True)
        self.assertIn("renamed", str(ctx.exception))

    def test_retire_stops_when_base_count_changed(self):
        layers = [
            {"id": "BASE", "name": "All ERP gantries | preview", "marker_count": 55},
        ]
        layers.extend({"id": f"L-{key}", "name": layer_name(key), "marker_count": 7} for key in vehicle_class_names())
        initial = _layer_read(layers)
        grown = _layer_read([{**layer, "marker_count": 56} if layer["id"] == "BASE" else layer for layer in layers])
        t = _raw_transport(
            [
                initial,
                {"aborted": None, "httpStatus": 429},
                grown,
            ]
        )
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError) as ctx:
            retire_base(t, self.MID, apply=True)
        self.assertIn("could not confirm", str(ctx.exception))
        self.assertEqual(t._run.call_count, 3)

    def test_ensure_layer_rename_429_retries_then_completes(self):
        base = {"id": "BASE", "name": "All ERP gantries | preview", "marker_count": 55}
        new_untitled = {"id": "NEW1", "name": "Untitled layer", "marker_count": 0}
        new_named = {"id": "NEW1", "name": "ERP · Cars", "marker_count": 0}
        t = _raw_transport(
            [
                _layer_read([base]),
                {"aborted": None, "httpStatus": 200, "bytes": 2, "body": _addlayer_ack("NEW1")},
                _layer_read([base, new_untitled]),
                {"aborted": None, "httpStatus": 429},
                _layer_read([base, new_untitled]),
                {"aborted": None, "httpStatus": 200, "bytes": 2, "body": _ok_ack()},
                _layer_read([base, new_named]),
            ]
        )
        with mock.patch("erpmap.sync.time.sleep") as sleep:
            layer_id, note = ensure_layer(t, self.MID, self.CAR, apply=True)
        self.assertEqual(layer_id, "NEW1")
        self.assertIn("created and named", note)
        self.assertEqual(t._run.call_count, 7)
        sleep.assert_called_once()

    def test_retire_absent_is_a_noop(self):
        transport = _FakeTransport([_model([("L1", "x", 0)])])
        layer_id, _ = retire_base(transport, self.MID, apply=True)
        self.assertIsNone(layer_id)
        self.assertEqual(transport.write_calls, [])


def _class_layer_model(base_present=True, missing=(), empty=()):
    layers = []
    if base_present:
        layers.append(("BASE", "All ERP gantries | [ERP] badge preview (rates 2026-11-23)", 55))
    for key in vehicle_class_names():
        nm = layer_name(key)
        if nm not in missing:
            layers.append((f"L-{key}", nm, 0 if nm in empty else 55))
    return _model(layers)


class RunRetireBaseTests(unittest.TestCase):
    MID = "map-123"

    def _args(self, mode):
        return SimpleNamespace(mode=mode, map_id=self.MID)

    def test_gate_refuses_while_a_class_layer_is_missing(self):
        missing_name = layer_name("motorcycle")
        model = _class_layer_model(missing=[missing_name])
        for mode in ("plan", "apply"):
            with self.subTest(mode=mode):
                transport = _FakeTransport([model])
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    code = run_retire_base(self._args(mode), transport)
                self.assertEqual(code, 1)
                self.assertIn(missing_name, err.getvalue())
                self.assertEqual(transport.write_calls, [])

    def test_plan_reports_and_writes_nothing(self):
        transport = _FakeTransport([_class_layer_model()])
        code = run_retire_base(self._args("plan"), transport)
        self.assertEqual(code, 0)
        self.assertEqual(transport.write_calls, [])

    def test_apply_deletes_base_and_verifies_readback(self):
        before = _class_layer_model(base_present=True)
        after = _class_layer_model(base_present=False)
        transport = _FakeTransport([before, before, after], acks=[_ok_ack()])
        code = run_retire_base(self._args("apply"), transport)
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.write_calls), 1)
        wire, prot, _ = transport.write_calls[0]
        self.assertEqual(wire[30][0][10], ["BASE"])
        self.assertNotIn("BASE", prot)
        self.assertEqual(len(prot), 4)

    def test_apply_readback_failure_raises(self):
        before = _class_layer_model()
        transport = _FakeTransport([before, before], acks=[_ok_ack()])
        with self.assertRaises(SyncError) as ctx:
            run_retire_base(self._args("apply"), transport)
        self.assertIn("still present", str(ctx.exception))

    def test_gate_refuses_when_a_class_layer_is_empty(self):
        empty_name = layer_name("motorcycle")
        model = _class_layer_model(empty=[empty_name])
        for mode in ("plan", "apply"):
            with self.subTest(mode=mode):
                transport = _FakeTransport([model])
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    code = run_retire_base(self._args(mode), transport)
                self.assertEqual(code, 1)
                self.assertIn(empty_name, err.getvalue())
                self.assertEqual(transport.write_calls, [])

    def test_no_base_is_a_clean_noop(self):
        transport = _FakeTransport([_class_layer_model(base_present=False)])
        code = run_retire_base(self._args("apply"), transport)
        self.assertEqual(code, 0)
        self.assertEqual(transport.write_calls, [])


class WriteBackoffTests(unittest.TestCase):
    def _transport(self):
        t = BrowserTransport.__new__(BrowserTransport)
        t.map_id = "m"
        t.timeout = 1
        return t

    def _read_result(self, layers):
        return {
            "httpStatus": 200,
            "tokenPresent": True,
            "mapIdOk": True,
            "proto": 2,
            "errors": [],
            "layers": [{"id": lid, "name": nm, "marker_count": mc} for lid, nm, mc in layers],
        }

    def test_write_retries_on_gate_429_then_succeeds(self):
        t = self._transport()
        t._run = mock.Mock(
            side_effect=[
                {"aborted": "editor page returned HTTP 429", "pageStatus": 429},
                {"httpStatus": 200, "body": "ok"},
            ]
        )
        with mock.patch("erpmap.sync.time.sleep") as sleep:
            result = t.write([1, 2], None, None, {})
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(t._run.call_count, 2)
        sleep.assert_called_once()

    def test_write_gives_up_after_max_retries(self):
        t = self._transport()
        t._run = mock.Mock(return_value={"aborted": "editor page returned HTTP 429", "pageStatus": 429})
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write([1, 2], None, None, {})
        self.assertEqual(t._run.call_count, WRITE_MAX_RETRIES + 1)

    def test_write_non_429_abort_raises_immediately(self):
        t = self._transport()
        t._run = mock.Mock(return_value={"aborted": "target marker count drifted"})
        with mock.patch("erpmap.sync.time.sleep") as sleep, self.assertRaises(SyncError):
            t.write([1, 2], None, None, {})
        self.assertEqual(t._run.call_count, 1)
        sleep.assert_not_called()

    def test_abort_text_containing_429_without_page_status_raises_immediately(self):
        t = self._transport()
        t._run = mock.Mock(return_value={"aborted": "protected layer drifted: P_429 3 != 2"})
        with mock.patch("erpmap.sync.time.sleep") as sleep, self.assertRaises(SyncError):
            t.write([1, 2], None, None, {})
        self.assertEqual(t._run.call_count, 1)
        sleep.assert_not_called()

    def test_post_429_feature_write_without_predicate_raises(self):
        t = self._transport()
        t._run = mock.Mock(return_value={"aborted": None, "httpStatus": 429})
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write([1, 2], "L", 0, {})
        self.assertEqual(t._run.call_count, 1)

    def test_post_429_feature_write_reconciles_when_landed(self):
        t = self._transport()
        model = self._read_result([("L", "Test", 1)])
        t._run = mock.Mock(side_effect=[{"aborted": None, "httpStatus": 429}, model])
        with mock.patch("erpmap.sync.time.sleep") as sleep:
            result = t.write([1, 2], "L", 1, {}, landed=lambda after: True)
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(t._run.call_count, 2)
        sleep.assert_not_called()

    def test_post_429_feature_write_retries_when_not_landed(self):
        t = self._transport()
        t._run = mock.Mock(
            side_effect=[
                {"aborted": None, "httpStatus": 429},
                self._read_result([("L", "Test", 0)]),
                {"aborted": None, "httpStatus": 200, "body": "ok"},
            ]
        )
        with mock.patch("erpmap.sync.time.sleep"):
            result = t.write([1, 2], "L", 0, {}, landed=lambda after: False)
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(t._run.call_count, 3)

    def test_post_429_layer_op_reconciles_when_landed(self):
        t = self._transport()
        landed_model = self._read_result([("NEW1", "Untitled layer", 0), ("KEEP", "k", 4)])
        seen = []

        def run(js):
            seen.append(js)
            if len(seen) == 1:
                return {"aborted": None, "httpStatus": 429}
            return landed_model

        t._run = run
        with mock.patch("erpmap.sync.time.sleep") as sleep:
            result = t.write([1, 2], None, None, {"KEEP": 4}, landed=lambda after: "NEW1" in after.layers)
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(len(seen), 2)
        self.assertIn("TARGET = null", seen[1])
        sleep.assert_not_called()

    def test_post_429_layer_op_retries_when_not_landed(self):
        t = self._transport()
        t._run = mock.Mock(
            side_effect=[
                {"aborted": None, "httpStatus": 429},
                self._read_result([("KEEP", "k", 4)]),
                {"aborted": None, "httpStatus": 200, "body": "ok"},
            ]
        )
        with mock.patch("erpmap.sync.time.sleep") as sleep:
            result = t.write([1, 2], None, None, {}, landed=lambda after: "NEW1" in after.layers)
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(t._run.call_count, 3)
        sleep.assert_called_once()

    def test_post_429_layer_op_raises_when_reconcile_inconclusive(self):
        t = self._transport()
        bad = {"httpStatus": 500, "tokenPresent": False, "mapIdOk": False, "proto": 1, "errors": ["x"], "layers": []}
        t._run = mock.Mock(side_effect=[{"aborted": None, "httpStatus": 429}, bad])
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write([1, 2], None, None, {}, landed=lambda after: True)
        self.assertEqual(t._run.call_count, 2)

    def test_post_429_layer_op_without_predicate_raises(self):
        t = self._transport()
        t._run = mock.Mock(return_value={"aborted": None, "httpStatus": 429})
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write([1, 2], None, None, {})
        self.assertEqual(t._run.call_count, 1)

    def test_reconcile_stops_replay_when_protected_drifted(self):
        t = self._transport()
        drifted = self._read_result([("NEW1", "Untitled layer", 0), ("KEEP", "k", 9)])
        t._run = mock.Mock(side_effect=[{"aborted": None, "httpStatus": 429}, drifted])
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write([1, 2], None, None, {"KEEP": 4}, landed=lambda after: "NEW1" in after.layers)
        self.assertEqual(t._run.call_count, 2)

    def test_reconcile_stops_when_predicate_inconclusive(self):
        t = self._transport()
        intact = self._read_result([("KEEP", "k", 4)])
        t._run = mock.Mock(side_effect=[{"aborted": None, "httpStatus": 429}, intact])
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write([1, 2], None, None, {"KEEP": 4}, landed=lambda after: None)
        self.assertEqual(t._run.call_count, 2)

    def _target_read_result(self, layer_id, markers=(), extra_layers=()):
        return {
            "httpStatus": 200,
            "tokenPresent": True,
            "mapIdOk": True,
            "proto": 2,
            "errors": [],
            "layers": [
                {
                    "id": layer_id,
                    "name": "Test",
                    "marker_count": len(markers),
                    "markers": list(markers),
                    "icons": {},
                },
                *[{"id": lid, "name": nm, "marker_count": mc} for lid, nm, mc in extra_layers],
            ],
        }

    def test_reconcile_feature_write_reads_target_details(self):
        t = self._transport()
        feature = Feature(id="f1", name="N", description="D", point=(103.85, 1.3))
        pred = _batch_landed(Batch("add", [feature]), "L", set())
        marker = live_marker("f1", name="N", description="D", geo=point_geo(1.3, 103.85))
        seen = []

        def run(js):
            seen.append(js)
            if len(seen) == 1:
                return {"aborted": None, "httpStatus": 429}
            return self._target_read_result("L", markers=[marker], extra_layers=[("KEEP", "k", 4)])

        t._run = run
        with mock.patch("erpmap.sync.time.sleep"):
            result = t.write([1, 2], "L", 1, {"KEEP": 4}, landed=pred)
        self.assertTrue(result["reconciled"])
        self.assertIn('TARGET = "L"', seen[1])

    def test_reconcile_feature_write_unlanded_add_replays(self):
        t = self._transport()
        feature = Feature(id="f1", name="N", description="D", point=(103.85, 1.3))
        pred = _batch_landed(Batch("add", [feature]), "L", set())
        seen = []

        def run(js):
            seen.append(js)
            if len(seen) == 1:
                return {"aborted": None, "httpStatus": 429}
            if len(seen) == 2:
                return self._target_read_result("L")
            return {"aborted": None, "httpStatus": 200, "body": "ok"}

        t._run = run
        with mock.patch("erpmap.sync.time.sleep"):
            result = t.write([1, 2], "L", 0, {}, landed=pred)
        self.assertEqual(result["httpStatus"], 200)
        self.assertNotIn("reconciled", result)
        self.assertIn('TARGET = "L"', seen[1])
        self.assertEqual(len(seen), 3)

    def test_reconcile_update_divergent_value_stops(self):
        t = self._transport()
        feature = Feature(id="f1", name="n2", description="d", point=(103.85, 1.3))
        pred = _batch_landed(Batch("update", [(feature, {"name": ("n1", "n2")})]), "L", {"f1"})
        seen = []

        def run(js):
            seen.append(js)
            if len(seen) == 1:
                return {"aborted": None, "httpStatus": 429}
            return self._target_read_result(
                "L",
                markers=[live_marker("f1", name="n3")],
            )

        t._run = run
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write([1, 2], "L", 1, {}, landed=pred)
        self.assertEqual(len(seen), 2)

    def test_reconcile_update_pending_value_replays(self):
        t = self._transport()
        feature = Feature(id="f1", name="n2", description="d", point=(103.85, 1.3))
        pred = _batch_landed(Batch("update", [(feature, {"name": ("n1", "n2")})]), "L", {"f1"})
        seen = []

        def run(js):
            seen.append(js)
            if len(seen) == 1:
                return {"aborted": None, "httpStatus": 429}
            if len(seen) == 2:
                return self._target_read_result(
                    "L",
                    markers=[live_marker("f1", name="n1")],
                )
            return {"aborted": None, "httpStatus": 200, "body": "ok"}

        t._run = run
        with mock.patch("erpmap.sync.time.sleep"):
            result = t.write([1, 2], "L", 1, {}, landed=pred)
        self.assertEqual(result["httpStatus"], 200)
        self.assertNotIn("reconciled", result)
        self.assertEqual(len(seen), 3)

    def test_reconcile_style_divergent_icon_stops(self):
        t = self._transport()
        icon = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        pred = _batch_landed(Batch("style", [("f1", icon)]), "L", {"f1"})
        seen = []
        divergent = self._target_read_result("L", markers=[live_marker("f1")])
        divergent["layers"][0]["icons"] = {"f1": {"len": 4, "sha": "1" * 64, "anchor": [0, 0], "scale": 1.0}}

        def run(js):
            seen.append(js)
            if len(seen) == 1:
                return {"aborted": None, "httpStatus": 429}
            return divergent

        t._run = run
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write([1, 2], "L", 1, {}, landed=pred)
        self.assertEqual(len(seen), 2)

    def test_reconcile_style_pending_icon_replays(self):
        t = self._transport()
        icon = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        old_icon = {"len": 4, "sha": "0" * 64, "anchor": [0, 0], "scale": 1.0}
        pred = _batch_landed(Batch("style", [("f1", icon)]), "L", {"f1"}, pre_icons={"f1": old_icon})
        seen = []

        def run(js):
            seen.append(js)
            if len(seen) == 1:
                return {"aborted": None, "httpStatus": 429}
            if len(seen) == 2:
                read = self._target_read_result("L", markers=[live_marker("f1")])
                read["layers"][0]["icons"] = {"f1": dict(old_icon)}
                return read
            return {"aborted": None, "httpStatus": 200, "body": "ok"}

        t._run = run
        with mock.patch("erpmap.sync.time.sleep"):
            result = t.write([1, 2], "L", 1, {}, landed=pred)
        self.assertEqual(result["httpStatus"], 200)
        self.assertNotIn("reconciled", result)
        self.assertEqual(len(seen), 3)

    def test_reconcile_vanished_target_is_indeterminate(self):
        t = self._transport()
        model_without_target = {
            "httpStatus": 200,
            "tokenPresent": True,
            "mapIdOk": True,
            "proto": 2,
            "errors": [],
            "layers": [{"id": "KEEP", "name": "k", "marker_count": 4}],
        }
        feature = Feature(id="f1", name="N", description="D", point=(103.85, 1.3))
        add_pred = _batch_landed(Batch("add", [feature]), "L", set())
        t._run = mock.Mock(side_effect=[{"aborted": None, "httpStatus": 429}, model_without_target])
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write([1, 2], "L", 0, {"KEEP": 4}, landed=add_pred)
        self.assertEqual(t._run.call_count, 2)

        t2 = self._transport()
        delete_pred = _batch_landed(Batch("delete", ["f1"]), "L", {"f1"})
        t2._run = mock.Mock(side_effect=[{"aborted": None, "httpStatus": 429}, model_without_target])
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t2.write([1, 2], "L", 0, {"KEEP": 4}, landed=delete_pred)
        self.assertEqual(t2._run.call_count, 2)

    def test_reconcile_stops_on_protected_rename(self):
        t = self._transport()
        feature = Feature(id="f1", name="N", description="D", point=(103.85, 1.3))
        pred = _batch_landed(Batch("add", [feature]), "L", set())
        marker = live_marker("f1", name="N", description="D", geo=point_geo(1.3, 103.85))
        read = self._target_read_result("L", markers=[marker], extra_layers=[("KEEP", "renamed", 4)])
        t._run = mock.Mock(side_effect=[{"aborted": None, "httpStatus": 429}, read])
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write(
                [1, 2],
                "L",
                1,
                {},
                expect_names={"KEEP": "k"},
                expect_inventory=["L", "KEEP"],
                landed=pred,
            )
        self.assertEqual(t._run.call_count, 2)

    def test_reconcile_unlanded_rename_retries_on_exact_pre_state(self):
        t = self._transport()
        t._run = mock.Mock(
            side_effect=[
                {"aborted": None, "httpStatus": 429},
                self._read_result([("NEW1", "Untitled layer", 0), ("KEEP", "k", 4)]),
                {"aborted": None, "httpStatus": 200, "body": "ok"},
            ]
        )
        with mock.patch("erpmap.sync.time.sleep") as sleep:
            result = t.write(
                [1, 2],
                None,
                None,
                {},
                landed=lambda after: (after.layers.get("NEW1") or {}).get("name") == "ERP · Cars",
                expect_names={"NEW1": "Untitled layer", "KEEP": "k"},
                expect_inventory=["KEEP", "NEW1"],
                post_names={"NEW1": "ERP · Cars", "KEEP": "k"},
                post_inventory=["KEEP", "NEW1"],
            )
        self.assertEqual(result["httpStatus"], 200)
        self.assertNotIn("reconciled", result)
        self.assertEqual(t._run.call_count, 3)
        sleep.assert_called_once()

    def test_reconcile_divergent_rename_is_indeterminate(self):
        t = self._transport()
        t._run = mock.Mock(
            side_effect=[
                {"aborted": None, "httpStatus": 429},
                self._read_result([("NEW1", "someone-elses-name", 0), ("KEEP", "k", 4)]),
            ]
        )
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write(
                [1, 2],
                None,
                None,
                {},
                landed=lambda after: (after.layers.get("NEW1") or {}).get("name") == "ERP · Cars",
                expect_names={"NEW1": "Untitled layer", "KEEP": "k"},
                expect_inventory=["KEEP", "NEW1"],
                post_names={"NEW1": "ERP · Cars", "KEEP": "k"},
                post_inventory=["KEEP", "NEW1"],
            )
        self.assertEqual(t._run.call_count, 2)

    def test_reconcile_unlanded_delete_retries_on_exact_pre_state(self):
        t = self._transport()
        t._run = mock.Mock(
            side_effect=[
                {"aborted": None, "httpStatus": 429},
                self._read_result([("T1", "Test", 3), ("B", "base", 5)]),
                {"aborted": None, "httpStatus": 200, "body": "ok"},
            ]
        )
        with mock.patch("erpmap.sync.time.sleep"):
            result = t.write(
                [1, 2],
                None,
                None,
                {},
                landed=lambda after: "T1" not in after.layers,
                expect_names={"T1": "Test", "B": "base"},
                expect_inventory=["B", "T1"],
                post_names={"B": "base"},
                post_inventory=["B"],
            )
        self.assertEqual(result["httpStatus"], 200)
        self.assertNotIn("reconciled", result)
        self.assertEqual(t._run.call_count, 3)

    def test_reconcile_landed_delete_reconciles_on_exact_post_state(self):
        t = self._transport()
        t._run = mock.Mock(
            side_effect=[
                {"aborted": None, "httpStatus": 429},
                self._read_result([("B", "base", 5)]),
            ]
        )
        with mock.patch("erpmap.sync.time.sleep"):
            result = t.write(
                [1, 2],
                None,
                None,
                {},
                landed=lambda after: "T1" not in after.layers,
                expect_names={"T1": "Test", "B": "base"},
                expect_inventory=["B", "T1"],
                post_names={"B": "base"},
                post_inventory=["B"],
            )
        self.assertTrue(result["reconciled"])
        self.assertEqual(t._run.call_count, 2)

    def test_reconcile_landed_delete_with_extra_layer_is_indeterminate(self):
        t = self._transport()
        t._run = mock.Mock(
            side_effect=[
                {"aborted": None, "httpStatus": 429},
                self._read_result([("B", "base", 5), ("EXTRA", "x", 0)]),
            ]
        )
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError):
            t.write(
                [1, 2],
                None,
                None,
                {},
                landed=lambda after: "T1" not in after.layers,
                post_names={"B": "base"},
                post_inventory=["B"],
            )
        self.assertEqual(t._run.call_count, 2)

    def test_write_fills_attr_pins(self):
        t = self._transport()
        seen = []

        def run(js):
            seen.append(js)
            return {"aborted": None, "httpStatus": 200, "body": "ok"}

        t._run = run
        t.write(
            [1],
            "L",
            0,
            {},
            expect_attrs={"f1": [["str:key", "old"]]},
            expect_icons={"f1": {"sha": None, "anchor": None, "scale": None}},
            expect_marker_ids=["m1"],
        )
        self.assertIn('"f1": [["str:key", "old"]]', seen[0])
        self.assertIn('"sha": null', seen[0])
        self.assertIn('["m1"]', seen[0])

    def test_write_fills_name_and_inventory_gates(self):
        t = self._transport()
        seen = []

        def run(js):
            seen.append(js)
            return {"aborted": None, "httpStatus": 200, "body": "ok"}

        t._run = run
        t.write([1, 2], "L", 0, {}, expect_names={"X": "n"}, expect_inventory=["A", "B"])
        self.assertIn('"X": "n"', seen[0])
        self.assertIn('["A", "B"]', seen[0])


class DeleteLayersTests(unittest.TestCase):
    MID = "map-123"

    def test_resolve_by_name_and_id(self):
        model = _model([("T1", "Test", 0), ("T2", "Untitled layer", 0), ("M", "ERP · Cars", 0)])
        transport = _FakeTransport([model])
        resolved, not_found = delete_layers(transport, self.MID, ["Test", "M"], apply=False)
        self.assertEqual(resolved, [("Test", "T1"), ("ERP · Cars", "M")])
        self.assertEqual(not_found, [])
        self.assertEqual(transport.write_calls, [])

    def test_unknown_target_is_not_found(self):
        model = _model([("T1", "Test", 0)])
        transport = _FakeTransport([model])
        resolved, not_found = delete_layers(transport, self.MID, ["Ghost"], apply=False)
        self.assertEqual(resolved, [])
        self.assertEqual(not_found, ["Ghost"])

    def test_plan_writes_nothing(self):
        model = _model([("T1", "Test", 3)])
        transport = _FakeTransport([model])
        resolved, _ = delete_layers(transport, self.MID, ["Test"], apply=False)
        self.assertEqual(resolved, [("Test", "T1")])
        self.assertEqual(transport.write_calls, [])

    def test_apply_deletes_with_containment_and_readback(self):
        initial = _model([("T1", "Test", 3), ("T2", "Untitled layer", 0), ("B", "All ERP gantries x", 55)])
        after = _model([("T2", "Untitled layer", 0), ("B", "All ERP gantries x", 55)])
        transport = _FakeTransport([initial, initial, after], acks=[_ok_ack()])
        resolved, not_found = delete_layers(transport, self.MID, ["Test"], apply=True)
        self.assertEqual(resolved, [("Test", "T1")])
        self.assertEqual(not_found, [])
        self.assertEqual(len(transport.write_calls), 1)
        wire, prot, _ = transport.write_calls[0]
        self.assertEqual(wire[30][0][10], ["T1"])
        self.assertNotIn("T1", prot)
        self.assertEqual(prot.get("B"), 55)
        self.assertEqual(prot.get("T2"), 0)

    def test_stops_before_next_delete_when_previous_damaged_others(self):
        initial = _model([("T1", "Test", 0), ("T2", "Two", 0), ("B", "base", 5)])
        damaged = _model([("T2", "Two", 0), ("B", "base", 9)])
        transport = _FakeTransport([initial, initial, damaged], acks=[_ok_ack()])
        with self.assertRaises(SyncError) as ctx:
            delete_layers(transport, self.MID, ["Test", "Two"], apply=True)
        self.assertIn("drifted", str(ctx.exception))
        self.assertEqual(len(transport.write_calls), 1)

    def test_readback_rejects_retained_rename(self):
        initial = _model([("T1", "Test", 3), ("B", "base", 5)])
        renamed = _model([("B", "renamed", 5)])
        transport = _FakeTransport([initial, initial, renamed], acks=[_ok_ack()])
        with self.assertRaises(SyncError) as ctx:
            delete_layers(transport, self.MID, ["Test"], apply=True)
        self.assertIn("renamed", str(ctx.exception))

    def test_readback_rejects_extra_layer(self):
        initial = _model([("T1", "Test", 3), ("B", "base", 5)])
        extra = _model([("B", "base", 5), ("NEW", "newcomer", 0)])
        transport = _FakeTransport([initial, initial, extra], acks=[_ok_ack()])
        with self.assertRaises(SyncError) as ctx:
            delete_layers(transport, self.MID, ["Test"], apply=True)
        self.assertIn("inventory", str(ctx.exception))

    def test_delete_layers_retries_unlanded_429(self):
        initial = _layer_read(
            [
                {"id": "T1", "name": "Test", "marker_count": 3},
                {"id": "B", "name": "base", "marker_count": 5},
            ]
        )
        after = _layer_read([{"id": "B", "name": "base", "marker_count": 5}])
        t = _raw_transport(
            [
                initial,
                initial,
                {"aborted": None, "httpStatus": 429},
                initial,
                {"aborted": None, "httpStatus": 200, "bytes": 2, "body": _ok_ack()},
                after,
            ]
        )
        with mock.patch("erpmap.sync.time.sleep") as sleep:
            resolved, not_found = delete_layers(t, self.MID, ["Test"], apply=True)
        self.assertEqual(resolved, [("Test", "T1")])
        self.assertEqual(not_found, [])
        self.assertEqual(t._run.call_count, 6)
        sleep.assert_called_once()

    def test_delete_layers_stops_on_renamed_retained_layer(self):
        initial = _layer_read(
            [
                {"id": "T1", "name": "Test", "marker_count": 3},
                {"id": "B", "name": "base", "marker_count": 5},
            ]
        )
        renamed = _layer_read(
            [
                {"id": "T1", "name": "Test", "marker_count": 3},
                {"id": "B", "name": "renamed", "marker_count": 5},
            ]
        )
        t = _raw_transport(
            [
                initial,
                initial,
                {"aborted": None, "httpStatus": 429},
                renamed,
            ]
        )
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError) as ctx:
            delete_layers(t, self.MID, ["Test"], apply=True)
        self.assertIn("could not confirm", str(ctx.exception))
        self.assertEqual(t._run.call_count, 4)

    def test_delete_layers_stops_when_target_count_changed(self):
        initial = _layer_read(
            [
                {"id": "T1", "name": "Test", "marker_count": 3},
                {"id": "B", "name": "base", "marker_count": 5},
            ]
        )
        grown = _layer_read(
            [
                {"id": "T1", "name": "Test", "marker_count": 4},
                {"id": "B", "name": "base", "marker_count": 5},
            ]
        )
        t = _raw_transport(
            [
                initial,
                initial,
                {"aborted": None, "httpStatus": 429},
                grown,
            ]
        )
        with mock.patch("erpmap.sync.time.sleep"), self.assertRaises(SyncError) as ctx:
            delete_layers(t, self.MID, ["Test"], apply=True)
        self.assertIn("could not confirm", str(ctx.exception))
        self.assertEqual(t._run.call_count, 4)

    def test_apply_skips_already_gone_layer(self):
        initial = _model([("T1", "Test", 0), ("B", "base", 5)])
        gone = _model([("B", "base", 5)])
        transport = _FakeTransport([initial, gone, gone], acks=[_ok_ack()])
        resolved, _ = delete_layers(transport, self.MID, ["Test"], apply=True)
        self.assertEqual(resolved, [("Test", "T1")])
        self.assertEqual(transport.write_calls, [])

    def test_apply_readback_failure_raises(self):
        initial = _model([("T1", "Test", 0), ("B", "base", 5)])
        transport = _FakeTransport([initial, initial, initial], acks=[_ok_ack()])
        with self.assertRaises(SyncError):
            delete_layers(transport, self.MID, ["Test"], apply=True)

    def test_apply_readback_drift_raises(self):
        initial = _model([("T1", "Test", 0), ("B", "base", 5)])
        drifted = _model([("B", "base", 9)])
        transport = _FakeTransport([initial, initial, drifted], acks=[_ok_ack()])
        with self.assertRaises(SyncError):
            delete_layers(transport, self.MID, ["Test"], apply=True)


class AmbiguousLookupTests(unittest.TestCase):
    def test_duplicate_layer_name_refuses(self):
        model = _model([("A", "Dup", 1), ("B", "Dup", 2)])
        with self.assertRaises(SyncError) as ctx:
            find_layer_by_name(model, "Dup")
        self.assertIn("ambiguous", str(ctx.exception))

    def test_duplicate_base_prefix_refuses(self):
        model = _model([("A", "All ERP gantries | one", 1), ("B", "All ERP gantries | two", 2)])
        with self.assertRaises(SyncError) as ctx:
            find_base_layer(model)
        self.assertIn("ambiguous", str(ctx.exception))

    def test_delete_target_matching_name_and_other_id_refuses(self):
        model = _model([("X", "Named", 1), ("Named", "Other", 2)])
        transport = _FakeTransport([model])
        with self.assertRaises(SyncError) as ctx:
            delete_layers(transport, "map-123", ["Named"], apply=False)
        self.assertIn("ambiguous", str(ctx.exception))


class IdOwnerConflictTests(unittest.TestCase):
    def feature(self, fid):
        return Feature(id=fid, name=fid, description="d", point=(103.85, 1.3))

    def test_conflict_with_other_layer_id_reported(self):
        other = {
            "id": "L1",
            "name": "a",
            "marker_count": 1,
            "style_ok": True,
            "style_icon_count": 0,
            "ids": ["car-erp-gantry-1"],
        }
        model = make_model([target_layer(), other])
        problems = id_owner_conflicts(model, LAYER, [self.feature("car-erp-gantry-1")])
        self.assertEqual(len(problems), 1)
        self.assertIn("already owned by layer L1", problems[0])

    def test_free_ids_have_no_conflict(self):
        other = {"id": "L1", "name": "a", "marker_count": 1, "style_ok": True, "style_icon_count": 0, "ids": ["other"]}
        model = make_model([target_layer(), other])
        self.assertEqual(id_owner_conflicts(model, LAYER, [self.feature("car-erp-gantry-1")]), [])

    def test_layers_without_ids_key_are_ignored(self):
        model = make_model([target_layer(), protected_layer()])
        self.assertEqual(id_owner_conflicts(model, LAYER, [self.feature("car-erp-gantry-1")]), [])


class RunApplyTests(unittest.TestCase):
    def transport(self, reads, writes=()):
        class FakeTransport:
            def __init__(self):
                self._reads = list(reads)
                self._writes = list(writes)
                self.write_calls = []

            def read_model(self, target):
                return self._reads.pop(0) if len(self._reads) > 1 else self._reads[-1]

            def write(
                self,
                wire,
                target_layer,
                expect_target,
                expect_protected,
                landed=None,
                expect_names=None,
                expect_inventory=None,
                expect_attrs=None,
                expect_icons=None,
                expect_marker_ids=None,
            ):
                self.write_calls.append(
                    {
                        "expect_target": expect_target,
                        "expect_protected": expect_protected,
                        "inventory": expect_inventory,
                        "landed": landed,
                        "expect_attrs": expect_attrs,
                        "expect_icons": expect_icons,
                        "expect_marker_ids": expect_marker_ids,
                    }
                )
                if self._writes:
                    return self._writes.pop(0)
                body = _ok_ack()
                return {"aborted": None, "httpStatus": 200, "bytes": len(body), "body": body}

            def export(self):
                return {"httpStatus": 200, "bytes": 0, "placemarkCount": 0, "dataUriCount": 0, "names": []}

        return FakeTransport()

    def args(self, protect=None):
        return SimpleNamespace(map_id=MID, layer=LAYER, protect=protect or [], batch_size=DEFAULT_BATCH_SIZE)

    def feature(self):
        return Feature(id="f1", name="N", description="D", point=(103.85, 1.3))

    def after_add_model(self, extra_layers=()):
        marker = live_marker("f1", name="N", description="D", geo=point_geo(1.3, 103.85))
        return make_model([target_layer(markers=[marker]), protected_layer(), *extra_layers])

    def test_protect_defaults_to_every_other_layer(self):
        initial = make_model([target_layer(), protected_layer()])
        transport = self.transport([initial, self.after_add_model()])
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_apply(self.args(), transport, [self.feature()])
        self.assertEqual(code, 0)
        self.assertEqual(transport.write_calls[0]["expect_protected"], {ICON_LAYER: 55})
        self.assertIsNotNone(transport.write_calls[0]["landed"])

    def test_explicit_protect_does_not_narrow_containment(self):
        other = {"id": "OTHER", "name": "o", "marker_count": 9, "style_ok": True, "style_icon_count": 0}
        initial = make_model([target_layer(), protected_layer(), other])
        transport = self.transport([initial, self.after_add_model([other])])
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_apply(self.args(protect=[ICON_LAYER]), transport, [self.feature()])
        self.assertEqual(code, 0)
        self.assertEqual(transport.write_calls[0]["expect_protected"], {ICON_LAYER: 55, "OTHER": 9})
        self.assertEqual(transport.write_calls[0]["inventory"], sorted([LAYER, ICON_LAYER, "OTHER"]))

    def test_id_owned_by_other_layer_fails_before_writing(self):
        other = {
            "id": "OTHER",
            "name": "o",
            "marker_count": 1,
            "style_ok": True,
            "style_icon_count": 0,
            "ids": ["f1"],
        }
        initial = make_model([target_layer(), other])
        transport = self.transport([initial])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = run_apply(self.args(), transport, [self.feature()])
        self.assertEqual(code, 1)
        self.assertIn("already owned by layer OTHER", err.getvalue())
        self.assertEqual(transport.write_calls, [])

    def test_final_read_rejects_protected_drift(self):
        initial = make_model([target_layer(), protected_layer()])
        drifted = make_model(
            [
                target_layer(markers=[live_marker("f1", name="N", description="D", geo=point_geo(1.3, 103.85))]),
                {"id": ICON_LAYER, "name": "Protected", "marker_count": 99, "style_ok": True, "style_icon_count": 55},
            ]
        )
        transport = self.transport([initial, self.after_add_model(), drifted])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = run_apply(self.args(), transport, [self.feature()])
        self.assertEqual(code, 1)
        self.assertIn("drifted", err.getvalue())

    def test_style_pin_survives_unrelated_batch_refresh(self):
        icon = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        old_sha = "0" * 64
        concurrent = {"len": 4, "sha": "1" * 64, "anchor": [0, 0], "scale": 1.0}
        f1_marker = live_marker("f1", name="f1", description="d", geo=point_geo(1.3, 103.85))
        f2_marker = live_marker("f2", name="f2", description="d", geo=point_geo(1.3, 103.85))
        initial = make_model(
            [
                target_layer(
                    markers=[f1_marker],
                    icons={"f1": {"len": 4, "sha": old_sha, "anchor": [0, 0], "scale": 1.0}},
                ),
                protected_layer(),
            ]
        )
        after_add = make_model(
            [target_layer(markers=[f1_marker, f2_marker], icons={"f1": concurrent}), protected_layer()]
        )
        after_style = make_model(
            [
                target_layer(
                    markers=[f1_marker, f2_marker],
                    icons={"f1": {"len": len(icon.b64), "sha": icon.sha256, "anchor": [0, 0], "scale": 1.0}},
                ),
                protected_layer(),
            ]
        )
        feature1 = Feature(id="f1", name="f1", description="d", point=(103.85, 1.3), icon=icon)
        feature2 = Feature(id="f2", name="f2", description="d", point=(103.85, 1.3))
        transport = self.transport([initial, after_add, after_style, after_style])
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_apply(self.args(), transport, [feature1, feature2])
        self.assertEqual(code, 0)
        calls = transport.write_calls
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["expect_marker_ids"], ["f1"])
        self.assertEqual(calls[1]["expect_icons"], {"f1": {"sha": old_sha, "anchor": [0, 0], "scale": 1.0}})

    def test_update_batch_pins_pre_write_attr_values(self):
        initial = make_model(
            [
                target_layer(markers=[live_marker("f1", name="old", description="D", geo=point_geo(1.3, 103.85))]),
                protected_layer(),
            ]
        )
        feature = Feature(id="f1", name="new", description="D", point=(103.85, 1.3))
        updated = make_model(
            [
                target_layer(markers=[live_marker("f1", name="new", description="D", geo=point_geo(1.3, 103.85))]),
                protected_layer(),
            ]
        )
        transport = self.transport([initial, updated, updated])
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_apply(self.args(), transport, [feature])
        self.assertEqual(code, 0)
        call = transport.write_calls[0]
        self.assertEqual(call["expect_attrs"], {"f1": [[NAME_KEY, "old"]]})
        self.assertEqual(call["expect_marker_ids"], ["f1"])
        self.assertIsNotNone(call["landed"])

    def test_style_batch_pins_pre_write_icons(self):
        icon = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        old_sha = "0" * 64
        initial = make_model(
            [
                target_layer(
                    markers=[live_marker("f1", name="f1", description="d", geo=point_geo(1.3, 103.85))],
                    icons={"f1": {"len": 4, "sha": old_sha, "anchor": [0, 0], "scale": 1.0}},
                ),
                protected_layer(),
            ]
        )
        feature = Feature(id="f1", name="f1", description="d", point=(103.85, 1.3), icon=icon)
        after_style = make_model(
            [
                target_layer(
                    markers=[live_marker("f1", name="f1", description="d", geo=point_geo(1.3, 103.85))],
                    icons={"f1": {"len": len(icon.b64), "sha": icon.sha256, "anchor": [0, 0], "scale": 1.0}},
                ),
                protected_layer(),
            ]
        )
        transport = self.transport([initial, after_style, after_style])
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_apply(self.args(), transport, [feature])
        self.assertEqual(code, 0)
        call = transport.write_calls[0]
        self.assertEqual(call["expect_icons"], {"f1": {"sha": old_sha, "anchor": [0, 0], "scale": 1.0}})
        self.assertEqual(call["expect_marker_ids"], ["f1"])
        self.assertIsNone(call["expect_attrs"])

    def test_style_pins_refresh_after_geometry_drift_readd(self):
        icon = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        old_sha = "0" * 64
        old_marker = live_marker("f1", name="f1", description="d", geo=point_geo(1.3, 103.85))
        new_marker = live_marker("f1", name="f1", description="d", geo=point_geo(1.4, 103.9))
        initial = make_model(
            [
                target_layer(
                    markers=[old_marker],
                    icons={"f1": {"len": 4, "sha": old_sha, "anchor": [0, 0], "scale": 1.0}},
                ),
                protected_layer(),
            ]
        )
        after_delete = make_model([target_layer(), protected_layer()])
        after_add = make_model([target_layer(markers=[new_marker]), protected_layer()])
        after_style = make_model(
            [
                target_layer(
                    markers=[new_marker],
                    icons={"f1": {"len": len(icon.b64), "sha": icon.sha256, "anchor": [0, 0], "scale": 1.0}},
                ),
                protected_layer(),
            ]
        )
        feature = Feature(id="f1", name="f1", description="d", point=(103.9, 1.4), icon=icon)
        transport = self.transport([initial, after_delete, after_add, after_style, after_style])
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_apply(self.args(), transport, [feature])
        self.assertEqual(code, 0)
        calls = transport.write_calls
        self.assertEqual(len(calls), 3)
        self.assertIsNone(calls[0]["expect_icons"])
        self.assertIsNone(calls[1]["expect_icons"])
        self.assertEqual(calls[2]["expect_icons"], {"f1": {"sha": None, "anchor": None, "scale": None}})


class RunDeleteLayersTests(unittest.TestCase):
    MID = "map-123"

    def _args(self, mode, targets):
        return SimpleNamespace(mode=mode, map_id=self.MID, delete_layer=targets)

    def test_plan_reports_and_writes_nothing(self):
        model = _model([("T1", "Test", 3)])
        transport = _FakeTransport([model])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = run_delete_layers(self._args("plan", ["Test"]), transport)
        self.assertEqual(code, 0)
        self.assertIn("would delete", out.getvalue())
        self.assertEqual(transport.write_calls, [])

    def test_apply_deletes_and_returns_zero(self):
        initial = _model([("T1", "Test", 0), ("B", "base", 5)])
        after = _model([("B", "base", 5)])
        transport = _FakeTransport([initial, initial, after], acks=[_ok_ack()])
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_delete_layers(self._args("apply", ["Test"]), transport)
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.write_calls), 1)

    def test_apply_unknown_target_returns_nonzero(self):
        model = _model([("T1", "Test", 0)])
        transport = _FakeTransport([model])
        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            code = run_delete_layers(self._args("apply", ["Ghost"]), transport)
        self.assertEqual(code, 1)
        self.assertIn("Ghost", err.getvalue())
        self.assertEqual(transport.write_calls, [])


class RequireModelTests(unittest.TestCase):
    def _read(self, **overrides):
        base = {
            "httpStatus": 200,
            "tokenPresent": True,
            "mapIdOk": True,
            "proto": 2,
            "errors": [],
            "layers": [{"id": "A", "name": "a", "marker_count": 0}],
        }
        base.update(overrides)
        return LiveModel.from_read(base)

    def test_valid_model_passes(self):
        _require_model(self._read())

    def test_http_and_map_id(self):
        with self.assertRaises(SyncError):
            _require_model(self._read(httpStatus=500))
        with self.assertRaises(SyncError):
            _require_model(self._read(mapIdOk=False))

    def test_missing_token_rejects(self):
        with self.assertRaises(SyncError):
            _require_model(self._read(tokenPresent=False))

    def test_model_errors_reject(self):
        with self.assertRaises(SyncError):
            _require_model(self._read(errors=["layers is not a list"]))

    def test_bad_proto_rejects(self):
        for proto in (None, 0, True, "2", -1):
            with self.subTest(proto=proto), self.assertRaises(SyncError):
                _require_model(self._read(proto=proto))

    def test_zero_layers_reject(self):
        with self.assertRaises(SyncError):
            _require_model(self._read(layers=[]))

    def test_duplicate_layer_ids_reject(self):
        read = {
            "httpStatus": 200,
            "tokenPresent": True,
            "mapIdOk": True,
            "proto": 2,
            "errors": [],
            "layers": [
                {"id": "A", "name": "a", "marker_count": 0},
                {"id": "A", "name": "b", "marker_count": 0},
            ],
        }
        with self.assertRaises(SyncError):
            LiveModel.from_read(read)

    def test_layer_record_without_id_rejects(self):
        read = {
            "httpStatus": 200,
            "tokenPresent": True,
            "mapIdOk": True,
            "proto": 2,
            "errors": [],
            "layers": [{"name": "no id", "marker_count": 0}],
        }
        with self.assertRaises(SyncError):
            LiveModel.from_read(read)

    def test_non_object_layer_record_rejects(self):
        read = {
            "httpStatus": 200,
            "tokenPresent": True,
            "mapIdOk": True,
            "proto": 2,
            "errors": [],
            "layers": ["not-an-object"],
        }
        with self.assertRaises(SyncError):
            LiveModel.from_read(read)

    def test_layers_not_a_list_rejects(self):
        read = {
            "httpStatus": 200,
            "tokenPresent": True,
            "mapIdOk": True,
            "proto": 2,
            "errors": [],
            "layers": {"A": {}},
        }
        with self.assertRaises(SyncError):
            LiveModel.from_read(read)


class EnsureAdoptTests(unittest.TestCase):
    MID = "map-123"
    CAR = "passenger_car_light_good_taxi"

    def test_reconciled_add_never_adopts_unattributed_layer(self):
        before = _model([("BASE", "All ERP gantries | preview", 55)])
        after_add = _model([("BASE", "All ERP gantries | preview", 55), ("NEW1", "Untitled layer", 0)])

        class ReconcilingTransport(_FakeTransport):
            def write_layer(
                self,
                wire,
                expect_protected,
                landed=None,
                expect_names=None,
                expect_inventory=None,
                post_names=None,
                post_inventory=None,
                expect_pre_counts=None,
            ):
                self.write_calls.append((wire, expect_protected, landed))
                return {"aborted": None, "httpStatus": 200, "bytes": 0, "body": "", "reconciled": True}

        transport = ReconcilingTransport([before, after_add])
        with self.assertRaises(SyncError) as ctx:
            ensure_layer(transport, self.MID, self.CAR, apply=True)
        self.assertIn("attribute", str(ctx.exception))
        self.assertEqual(len(transport.write_calls), 1)

    def test_rename_transport_error_reports_orphan(self):
        before = _model([("BASE", "All ERP gantries | preview", 55)])
        after_add = _model([("BASE", "All ERP gantries | preview", 55), ("NEW1", "Untitled layer", 0)])

        class FailingRenameTransport(_FakeTransport):
            def write_layer(
                self,
                wire,
                expect_protected,
                landed=None,
                expect_names=None,
                expect_inventory=None,
                post_names=None,
                post_inventory=None,
                expect_pre_counts=None,
            ):
                self.write_calls.append((wire, expect_protected, landed))
                if len(self.write_calls) == 1:
                    body = _addlayer_ack("NEW1")
                    return {"aborted": None, "httpStatus": 200, "bytes": len(body), "body": body}
                raise SyncError("write gate aborted before POST: simulated")

        transport = FailingRenameTransport([before, after_add, after_add])
        with self.assertRaises(SyncError) as ctx:
            ensure_layer(transport, self.MID, self.CAR, apply=True)
        self.assertIn("orphan", str(ctx.exception))
        self.assertIn("NEW1", str(ctx.exception))


class GateParameterTests(unittest.TestCase):
    def test_retire_pins_class_names_and_inventory(self):
        layers = [("BASE", "All ERP gantries | preview", 55), ("L1", "keep", 3)]
        layers.extend((f"L-{key}", layer_name(key), 7) for key in vehicle_class_names())
        model = _model(layers)
        after = _model([layer for layer in layers if layer[0] != "BASE"])
        transport = _FakeTransport([model, after], acks=[_ok_ack()])
        retire_base(transport, "map-123", apply=True)
        meta = transport.write_meta[0]
        for key in vehicle_class_names():
            self.assertEqual(meta["expect_names"][f"L-{key}"], layer_name(key))
        self.assertEqual(meta["expect_names"]["BASE"], "All ERP gantries | preview")
        self.assertEqual(meta["expect_inventory"], sorted(lid for lid, _, _ in layers))
        self.assertEqual(meta["post_inventory"], sorted(lid for lid, _, _ in layers if lid != "BASE"))
        self.assertEqual(meta["post_names"], {lid: nm for lid, nm, _ in layers if lid != "BASE"})
        self.assertEqual(meta["expect_pre_counts"], {"BASE": 55})

    def test_delete_pins_target_name_and_inventory(self):
        initial = _model([("T1", "Test", 3), ("B", "base", 5)])
        after = _model([("B", "base", 5)])
        transport = _FakeTransport([initial, initial, after], acks=[_ok_ack()])
        delete_layers(transport, "map-123", ["Test"], apply=True)
        meta = transport.write_meta[0]
        self.assertEqual(meta["expect_names"], {"T1": "Test", "B": "base"})
        self.assertEqual(meta["expect_inventory"], ["B", "T1"])
        self.assertEqual(meta["post_inventory"], ["B"])
        self.assertEqual(meta["post_names"], {"B": "base"})
        self.assertEqual(meta["expect_pre_counts"], {"T1": 3})


class EmbeddedJsGuardTests(unittest.TestCase):
    def test_read_js_reports_missing_protocol(self):
        self.assertIn("no protocol version in page data", READ_JS)

    def test_write_js_reports_missing_protocol(self):
        self.assertIn("no protocol version in page data", WRITE_JS)

    def test_write_js_gates_names_and_inventory(self):
        self.assertIn("EXPECT_NAMES", WRITE_JS)
        self.assertIn("EXPECT_INVENTORY", WRITE_JS)
        self.assertIn("layer inventory drifted", WRITE_JS)
        self.assertIn("layer renamed", WRITE_JS)

    def test_write_js_validates_marker_slots_before_comparing(self):
        self.assertIn("target marker slot (17) is not a list", WRITE_JS)
        self.assertIn("protected marker slot (17) is not a list", WRITE_JS)
        self.assertNotIn("(tl[17] || []).length", WRITE_JS)
        self.assertNotIn("(pl[17] || []).length", WRITE_JS)

    def test_write_js_rejects_markers_without_id(self):
        self.assertIn("marker without id", WRITE_JS)

    def test_write_js_pins_update_attr_values(self):
        self.assertIn("EXPECT_ATTRS", WRITE_JS)
        self.assertIn("pinned marker missing", WRITE_JS)
        self.assertIn("pinned attribute drifted", WRITE_JS)

    def test_write_js_pins_icons_and_marker_ids(self):
        self.assertIn("EXPECT_ICONS", WRITE_JS)
        self.assertIn("pinned icon drifted", WRITE_JS)
        self.assertIn("EXPECT_MARKER_IDS", WRITE_JS)
        self.assertIn("target marker id set drifted", WRITE_JS)

    def test_write_js_pins_pre_counts(self):
        self.assertIn("EXPECT_PRE_COUNTS", WRITE_JS)
        self.assertIn("pre-count drifted", WRITE_JS)
        self.assertIn("pre-count layer missing", WRITE_JS)


class BatchLandedTests(unittest.TestCase):
    def feature(self, fid, name=None):
        return Feature(id=fid, name=name or fid, description="d", point=(103.85, 1.3))

    def marker_for(self, feature, **overrides):
        values = {
            "name": feature.name,
            "description": feature.description,
            "rate": feature.rate,
            "geo": point_geo(1.3, 103.85),
        }
        values.update(overrides)
        return live_marker(feature.id, **values)

    def test_add_landed_is_three_way(self):
        f1 = self.feature("f1")
        pred = _batch_landed(Batch("add", [f1]), LAYER, set())
        self.assertTrue(pred(make_model([target_layer(markers=[self.marker_for(f1)])])))
        self.assertFalse(pred(make_model([target_layer()])))
        diverged = make_model([target_layer(markers=[live_marker("f1", name="someone-else")])])
        self.assertIsNone(pred(diverged))
        extra = make_model([target_layer(markers=[self.marker_for(f1), live_marker("extra")])])
        self.assertIsNone(pred(extra))
        f2 = self.feature("f2")
        pred2 = _batch_landed(Batch("add", [f1, f2]), LAYER, set())
        partial = make_model([target_layer(markers=[self.marker_for(f1)])])
        self.assertIsNone(pred2(partial))

    def test_add_landed_unrelated_id_drift_is_indeterminate(self):
        f1 = self.feature("f1")
        pred = _batch_landed(Batch("add", [f1]), LAYER, {"keep"})
        self.assertTrue(pred(make_model([target_layer(markers=[live_marker("keep"), self.marker_for(f1)])])))
        self.assertFalse(pred(make_model([target_layer(markers=[live_marker("keep")])])))
        self.assertIsNone(pred(make_model([target_layer()])))
        self.assertIsNone(pred(make_model([target_layer(markers=[live_marker("extra")])])))

    def test_delete_landed_is_three_way(self):
        pred = _batch_landed(Batch("delete", ["f1", "f2"]), LAYER, {"f1", "f2", "keep"})
        all_gone = make_model([target_layer(markers=[live_marker("keep")])])
        self.assertTrue(pred(all_gone))
        all_present = make_model([target_layer(markers=[live_marker("f1"), live_marker("f2"), live_marker("keep")])])
        self.assertFalse(pred(all_present))
        mixed = make_model([target_layer(markers=[live_marker("f2"), live_marker("keep")])])
        self.assertIsNone(pred(mixed))

    def test_delete_landed_unrelated_id_drift_is_indeterminate(self):
        pred = _batch_landed(Batch("delete", ["f1"]), LAYER, {"f1", "keep"})
        self.assertTrue(pred(make_model([target_layer(markers=[live_marker("keep")])])))
        self.assertFalse(pred(make_model([target_layer(markers=[live_marker("f1"), live_marker("keep")])])))
        self.assertIsNone(pred(make_model([target_layer(markers=[live_marker("f2")])])))
        substituted = make_model([target_layer(markers=[live_marker("f1"), live_marker("keep"), live_marker("extra")])])
        self.assertIsNone(pred(substituted))

    def test_update_landed_is_three_way(self):
        pred = _batch_landed(Batch("update", [(self.feature("f1", name="n2"), {"name": ("n1", "n2")})]), LAYER, {"f1"})
        applied = make_model([target_layer(markers=[live_marker("f1", name="n2")])])
        self.assertTrue(pred(applied))
        pending = make_model([target_layer(markers=[live_marker("f1", name="n1")])])
        self.assertFalse(pred(pending))
        diverged = make_model([target_layer(markers=[live_marker("f1", name="n3")])])
        self.assertIsNone(pred(diverged))
        self.assertIsNone(pred(make_model([target_layer()])))
        multi = _batch_landed(
            Batch("update", [(self.feature("f1"), {"name": ("n1", "n2"), "description": ("d1", "d2")})]),
            LAYER,
            {"f1"},
        )
        mixed = make_model([target_layer(markers=[live_marker("f1", name="n2", description="d1")])])
        self.assertIsNone(multi(mixed))

    def test_style_landed_is_three_way(self):
        icon = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        old_icon = {"len": 4, "sha": "0" * 64, "anchor": [0, 0], "scale": 1.0}
        markers = [live_marker("f1")]
        pred = _batch_landed(Batch("style", [("f1", icon)]), LAYER, {"f1"}, pre_icons={"f1": old_icon})
        intended = make_model(
            [
                target_layer(
                    markers=markers,
                    icons={"f1": {"len": len(icon.b64), "sha": icon.sha256, "anchor": [0, 0], "scale": 1.0}},
                )
            ]
        )
        self.assertTrue(pred(intended))
        pending = make_model([target_layer(markers=markers, icons={"f1": dict(old_icon)})])
        self.assertFalse(pred(pending))
        diverged = make_model(
            [target_layer(markers=markers, icons={"f1": {"len": 4, "sha": "1" * 64, "anchor": [0, 0], "scale": 1.0}})]
        )
        self.assertIsNone(pred(diverged))
        icon_removed = make_model([target_layer(markers=markers)])
        self.assertIsNone(pred(icon_removed))
        pred_nopre = _batch_landed(Batch("style", [("f1", icon)]), LAYER, {"f1"})
        self.assertFalse(pred_nopre(make_model([target_layer(markers=markers)])))
        id_drift = make_model([target_layer(markers=[live_marker("other")])])
        self.assertIsNone(pred(id_drift))

    def test_style_mixed_states_are_indeterminate(self):
        icon1 = IconSpec(b64=base64.b64encode(PNG_1X1).decode(), anchor=(0, 0), scale=1.0, source="x.png")
        icon2 = IconSpec(b64=base64.b64encode(FAKE_PNG_128).decode(), anchor=(0, 0), scale=1.0, source="y.png")
        old = {"len": 4, "sha": "0" * 64, "anchor": [0, 0], "scale": 1.0}
        pred = _batch_landed(
            Batch("style", [("f1", icon1), ("f2", icon2)]),
            LAYER,
            {"f1", "f2"},
            pre_icons={"f1": old, "f2": old},
        )
        mixed = make_model(
            [
                target_layer(
                    markers=[live_marker("f1"), live_marker("f2")],
                    icons={
                        "f1": {"len": len(icon1.b64), "sha": icon1.sha256, "anchor": [0, 0], "scale": 1.0},
                        "f2": dict(old),
                    },
                )
            ]
        )
        self.assertIsNone(pred(mixed))

    def test_unknown_op_raises(self):
        with self.assertRaises(SyncError):
            _batch_landed(Batch("bogus", []), LAYER, set())

    def test_icon_pin_absent(self):
        self.assertEqual(_icon_pin(None), {"sha": None, "anchor": None, "scale": None})
        live = {"sha": "0" * 64, "anchor": [0, 0], "scale": 1.0}
        self.assertEqual(_icon_pin(live), {"sha": "0" * 64, "anchor": [0, 0], "scale": 1.0})

    def test_icon_matches_tolerates_absent_scale(self):
        live = {"sha": "0" * 64, "anchor": [0, 0]}
        self.assertTrue(_icon_matches(live, "0" * 64, [0, 0], None))
        self.assertFalse(_icon_matches({"sha": "0" * 64, "anchor": [0, 0], "scale": 1.0}, "0" * 64, [0, 0], None))
        self.assertFalse(_icon_matches(live, "0" * 64, [0, 0], 1.0))

    def test_addlayer_landed_predicate_shapes(self):
        pred = _addlayer_landed({"KEEP"})

        def model(layers):
            return LiveModel(
                http_status=200,
                token_present=True,
                map_id_ok=True,
                proto=2,
                errors=[],
                layers={lid: {"name": nm, "marker_count": mc} for lid, nm, mc in layers},
            )

        self.assertFalse(pred(model([("KEEP", "k", 4)])))
        self.assertTrue(pred(model([("KEEP", "k", 4), ("NEW1", "Untitled layer", 0)])))
        self.assertIsNone(pred(model([("KEEP", "k", 4), ("NEW1", "Untitled layer", 0), ("NEW2", "Untitled layer", 0)])))
        self.assertIsNone(pred(model([("KEEP", "k", 4), ("NEW1", "Untitled layer", 3)])))


class EmbeddedJsExecutableTests(unittest.TestCase):
    def test_markers_have_ids_rejects_string_markers(self):
        if not shutil.which("node"):
            self.skipTest("node not available")
        match = re.search(r"const markersHaveIds = \(layer\) => \{[\s\S]*?\n  \};", WRITE_JS)
        self.assertIsNotNone(match)
        script = (
            match.group(0)
            + """
const cases = [
  [["abc"], false],
  [[null], false],
  [[[null]], false],
  [[["x", "b", "c", "d", "e", "f", "g", "h", "i", "j", "l", "m"]], true],
  [null, true],
];
let failed = 0;
for (const [slot, want] of cases) {
  const layer = new Array(18).fill(null);
  layer[17] = slot;
  const got = markersHaveIds(layer);
  if (got !== want) {
    failed++;
    console.error("FAIL slot=" + JSON.stringify(slot) + " got=" + got + " want=" + want);
  }
}
if (failed) process.exit(1);
"""
        )
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_marker_ids_gate_executes_under_node(self):
        if not shutil.which("node"):
            self.skipTest("node not available")
        fn = re.search(r"const markerIdsHold = \(tl\) => \{[\s\S]*?\n  \};", WRITE_JS)
        self.assertIsNotNone(fn)
        script = (
            "let EXPECT_MARKER_IDS = null;\n"
            + fn.group(0)
            + """
const layer = (ids) => {
  const l = new Array(18).fill(null);
  l[17] = ids.map((id) => [id]);
  return l;
};
const cases = [
  [["a", "b"], ["b", "a"], true],
  [["a"], ["a"], true],
  [[], [], true],
  [["a", "b"], ["a", "c"], false],
  [["a"], [], false],
  [[], ["a"], false],
  [["a", "b"], ["a", "b", "c"], false],
];
let failed = 0;
for (const [i, [have, want, ok]] of cases.entries()) {
  EXPECT_MARKER_IDS = want;
  const got = markerIdsHold(layer(have));
  if (got !== ok) {
    failed++;
    console.error("FAIL case " + i + " got=" + got);
  }
}
if (failed) process.exit(1);
"""
        )
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_embedded_js_guards_marker_array_shape(self):
        self.assertEqual(READ_JS.count("Array.isArray(mk)"), 2)
        self.assertEqual(WRITE_JS.count("Array.isArray(mk)"), 1)

    def test_attr_pins_normalize_absent_values(self):
        if not shutil.which("node"):
            self.skipTest("node not available")
        fn = re.search(r"const attrPinsHold = \(tl\) => \{[\s\S]*?\n  \};", WRITE_JS)
        self.assertIsNotNone(fn)
        script = (
            """
const mk = (fid, attrs) => {
  const m = new Array(12).fill(null);
  m[0] = fid;
  if (attrs !== undefined) m[11] = attrs;
  return m;
};
const at = (key, val) => {
  const a = new Array(10).fill(null);
  a[4] = val;
  a[9] = key;
  return a;
};
const EXPECT_ATTRS = { f1: [["k1", "old"]], f2: [["k2", null]], f3: [["k3", "x"]], f4: [["k4", "y"]] };
"""
            + fn.group(0)
            + """
const okF1 = mk("f1", [at("k1", "old")]);
const okF2 = mk("f2", []);
const okF3 = mk("f3", [at("k3", "x")]);
const okF4 = mk("f4", [at("k4", "y")]);
const cases = [
  [[okF1, okF2, okF3, okF4], null],
  [[okF1, mk("f2", [at("k2", "present")]), okF3, okF4], "err"],
  [[okF1, okF2, mk("f3", []), okF4], "err"],
  [[okF1, okF2, mk("f3", [at("k3", "z")]), okF4], "err"],
  [[okF2, okF3, okF4], "err"],
];
let failed = 0;
for (const [i, [slot, want]] of cases.entries()) {
  const layer = new Array(18).fill(null);
  layer[17] = slot;
  const got = attrPinsHold(layer);
  if (want === null ? got !== null : !(typeof got === "string" && got.length > 0)) {
    failed++;
    console.error("FAIL case " + i + " got=" + JSON.stringify(got));
  }
}
if (failed) process.exit(1);
"""
        )
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_icon_pins_execute_under_node(self):
        if not shutil.which("node"):
            self.skipTest("node not available")
        hex_fn = re.search(r"const hexOf = \(buf\) =>[^;]+;", WRITE_JS)
        icon_fn = re.search(r"const iconPinsHold = async \(tl\) => \{[\s\S]*?\n  \};", WRITE_JS)
        self.assertIsNotNone(hex_fn)
        self.assertIsNotNone(icon_fn)
        script = (
            "let EXPECT_ICONS = {};\n"
            + hex_fn.group(0)
            + "\n"
            + icon_fn.group(0)
            + """
const enc = (s) => new TextEncoder().encode(s);
const shaOf = async (s) => hexOf(await crypto.subtle.digest("SHA-256", enc(s)));
const iconEntry = (fid, b64, anchor, scale) => [fid, [null,null,null,null,null,null,null,null,null,b64,anchor,scale]];
const iconLayer = (entries) => {
  const layer = new Array(18).fill(null);
  layer[17] = [["f2"]];
  if (entries) {
    const kk = [null, entries];
    const v = new Array(18).fill(null);
    v[0] = 6;
    v[17] = kk;
    const st = new Array(17).fill(null);
    st[16] = [v];
    layer[6] = st;
  }
  return layer;
};
(async () => {
  const shaQujd = await shaOf("QUJD");
  const checks = [
    [{ f2: { sha: null, anchor: null, scale: null } }, iconLayer(null), null],
    [{ f2: { sha: shaQujd, anchor: [0, 0], scale: 1 } }, iconLayer([iconEntry("f2", "QUJD", [0, 0], 1)]), null],
    [{ f2: { sha: "0".repeat(64), anchor: [0, 0], scale: 1 } }, iconLayer([iconEntry("f2", "QUJD", [0, 0], 1)]), "err"],
    [{ f2: { sha: null, anchor: null, scale: null } }, iconLayer([iconEntry("f2", "QUJD", [0, 0], 1)]), "err"],
    [{ f2: { sha: shaQujd, anchor: [1, 1], scale: 1 } }, iconLayer([iconEntry("f2", "QUJD", [0, 0], 1)]), "err"],
    [{ f2: { sha: shaQujd, anchor: [0, 0], scale: 0.5 } }, iconLayer([iconEntry("f2", "QUJD", [0, 0], 1)]), "err"],
    [{ f2: { sha: null, anchor: null, scale: null } }, iconLayer([iconEntry("f2", "", [5, 5], 2)]), null],
  ];
  let failed = 0;
  for (const [i, [pins, layer, want]] of checks.entries()) {
    EXPECT_ICONS = pins;
    const got = await iconPinsHold(layer);
    if (want === null ? got !== null : !(typeof got === "string" && got.length > 0)) {
      failed++;
      console.error("FAIL case " + i + " got=" + JSON.stringify(got));
    }
  }
  if (failed) process.exit(1);
})();
"""
        )
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_read_js_rejects_non_list_marker_slot(self):
        self.assertIn("marker slot (17) is not a list", READ_JS)

    def test_read_js_reports_markers_without_id(self):
        self.assertIn("has no id", READ_JS)


if __name__ == "__main__":
    unittest.main()
