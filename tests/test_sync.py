"""Offline tests for the erpmap-sync plan/apply pipeline.

Covers the pure logic only - no browser, no network: spec builders (KML +
joined spine), the plan diff, the canary gate, the proven wire encoders
(addfeatures XU / updatefeatures iV / setstylerule mM-oM / deletefeatures gT,
matching the shapes proven live per notes/research/sanctioned-tests-2026-12-13.md
and the spike note §3.2-3.3), batching, ack parsing and readback
verification. Map/layer ids here are synthetic placeholders.
"""

import base64
import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from erpmap.sync import (
    DEFAULT_BATCH_SIZE,
    DESCRIPTION_KEY,
    GEO_KEY,
    LINESTRING_TEST_ID,
    META_KEY,
    NAME_KEY,
    PLACE_REF_KEY,
    RATE_KEY,
    WIRE_TEST_EXPERIMENTS,
    Batch,
    Feature,
    IconSpec,
    LiveModel,
    SyncError,
    SyncPlan,
    _feature_geo,
    _wire_test_features,
    batch_request,
    build_batches,
    build_parser,
    canary_errors,
    encode_add_feature,
    encode_convert_feature,
    encode_request,
    encode_sidecar_line_gp,
    encode_style_rule,
    encode_update_feature,
    features_from_joined,
    features_from_kml,
    lv_convertfeatures,
    lv_deletefeatures,
    lv_updatefeatures,
    parse_mutate_ack,
    plan_diff,
    png_size,
    r7,
    resolve_icon_bytes,
    run_wire_test,
    verify_readback,
    wire_test_stages,
)

MID = "map-123"
LAYER = "layer-target"
ICON_LAYER = "layer-protected"

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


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

    def test_points_and_lines_with_slug_ids(self):
        with mock.patch("erpmap.sync.resolve_icon_bytes", return_value=PNG_1X1):
            features, skipped = features_from_kml(self.write_kml(), allow_lines=True)
        self.assertEqual(skipped, [])
        self.assertEqual(len(features), 3)
        point, line, dup = features
        self.assertEqual(point.kind, "point")
        self.assertEqual(point.point, (103.8484, 1.3058))
        self.assertEqual(point.name, "V1 · 1 · Victoria Street")
        self.assertEqual(point.description, "plate")
        self.assertEqual(point.id, "v1-1-victoria-street")
        self.assertIsNotNone(point.icon)
        self.assertEqual(point.icon.anchor, (0, 0))  # 1x1 fixture png -> center
        self.assertEqual(line.kind, "line")
        self.assertIsNone(line.point)  # lines carry vertices only (seed_point() derives the anchor)
        self.assertEqual(line.line, ((103.8484475, 1.3029581), (103.8483524, 1.3030418)))
        self.assertEqual(dup.id, "v1-1-victoria-street-2")  # deterministic dedup
        self.assertEqual(len({f.id for f in features}), 3)

    def test_skip_lines_drops_line_placemarks_without_the_gate(self):
        with mock.patch("erpmap.sync.resolve_icon_bytes", return_value=PNG_1X1):
            features, skipped = features_from_kml(self.write_kml(), allow_lines=False, skip_lines=True)
        self.assertEqual(skipped, ["V2 · 1 · Victoria Street"])
        self.assertEqual([f.kind for f in features], ["point", "point"])
        self.assertEqual([f.id for f in features], ["v1-1-victoria-street", "v1-1-victoria-street-2"])

    def test_lines_require_allow_lines(self):
        with self.assertRaises(SyncError) as ctx:
            features_from_kml(self.write_kml(), allow_lines=False)
        message = str(ctx.exception)
        self.assertIn("--allow-lines", message)
        self.assertIn("--skip-lines", message)  # the points-only default is pointed out too

    def test_missing_file_fails_loudly(self):
        with self.assertRaises(SyncError):
            features_from_kml(Path("/nonexistent/x.kml"), allow_lines=True)

    def test_unsupported_geometry_fails_loudly(self):
        kml = (
            '<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2">'
            "<Document><Placemark><name>p</name>"
            "<Polygon><outerBoundaryIs><LinearRing><coordinates>0,0 1,1 2,2 0,0</coordinates>"
            "</LinearRing></outerBoundaryIs></Polygon></Placemark></Document></kml>"
        )
        with self.assertRaises(SyncError):
            features_from_kml(self.write_kml(kml), allow_lines=True)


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
    ],
}
RATES_FIXTURE = {
    "effective_date": "2026-11-23",
    "gantries": {
        "1": {
            "day_type": "weekdays",
            "location": "Victoria Street",
            "schedule": [
                {"start": "08:00", "end": "08:05", "base_rate": 1.0},
                {"start": "08:05", "end": "09:00", "base_rate": 0.5},
            ],
        },
    },
}
MANIFEST_FIXTURE = [
    {"file": "assets/erp-icons/erp-arrow-n.png", "compass": "N", "bearing_degrees": 0.0, "note": "n"},
]


class JoinedSpecTests(unittest.TestCase):
    def build(self, joined=JOIN_FIXTURE, rates=RATES_FIXTURE, manifest=MANIFEST_FIXTURE):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        paths = {}
        for name, payload in (("joined", joined), ("rates", rates), ("manifest", manifest)):
            path = tmp / f"{name}.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            paths[name] = path
        return features_from_joined(paths["joined"], paths["rates"], paths["manifest"])

    def test_midpoint_points_with_icons_and_gaps(self):
        features, gaps = self.build()
        self.assertEqual([f.id for f in features], ["erp-gantry-1"])
        feature = features[0]
        self.assertEqual(feature.kind, "point")
        self.assertEqual(feature.point, ((103.8558 + 103.8557) / 2, (1.30036 + 1.30045) / 2))
        self.assertEqual(feature.name, "1 · Victoria Street")
        self.assertIn("weekdays 1PCU rates (effective 2026-11-23)", feature.description)
        self.assertIn("S$1.00 08:00-08:05", feature.description)
        self.assertIsNotNone(feature.icon)
        self.assertEqual(feature.icon.source, "assets/erp-icons/erp-arrow-n.png")
        self.assertEqual(feature.icon.scale, 1.0)
        self.assertEqual([g["gantry_id"] for g in gaps], [2])  # gaps reported, never placed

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


class PlanDiffTests(unittest.TestCase):
    def feature(self, fid, name="n", description="d", point=(103.85, 1.30), icon=None, rate=None):
        return Feature(id=fid, kind="point", name=name, description=description, point=point, icon=icon, rate=rate)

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
        feature = Feature(id="feat-1", kind="point", name="N", description="D", point=(103.85, 1.30))
        lv = [MID, [None, [encode_add_feature(feature)], None, LAYER]]
        request = encode_request(MID, 2, [lv])
        self.assertEqual(request[30][0][0], MID)
        xu = request[30][0][1]
        self.assertEqual(xu[3], LAYER)  # XU field 4
        gps = xu[1]  # XU field 2
        self.assertEqual(len(gps), 1)
        gp = gps[0]
        self.assertEqual(len(gp), 12)
        self.assertEqual(gp[0], "feat-1")
        attrs = {a[9]: a for a in gp[11]}
        self.assertEqual(set(attrs), {GEO_KEY, PLACE_REF_KEY, META_KEY, NAME_KEY, DESCRIPTION_KEY})
        geo_attr = attrs[GEO_KEY]
        self.assertEqual(geo_attr[6], [[[1.3, 103.85]]])  # typed geometry, [lat, lng] order
        self.assertIsNone(geo_attr[4])
        self.assertEqual(attrs[NAME_KEY][4], "N")
        self.assertEqual(attrs[DESCRIPTION_KEY][4], "D")
        for attr in gp[11]:
            self.assertEqual(attr[7], 1)  # set-flag
            self.assertEqual(len(attr), 10)

    def test_addfeatures_line_geometry_uses_sp_field2_qp(self):
        # The line sP shape (field 2 = repeated qP) — used by the convert step
        # and the direct line-add experiment wire, NOT by the default add.
        feature = Feature(
            id="line-1",
            kind="line",
            name="L",
            description="D",
            line=((103.849, 1.301), (103.8492, 1.3012)),
        )
        self.assertEqual(feature.wire_coords(), [None, [[[1.301, 103.849], [1.3012, 103.8492]]]])
        # The direct line-add wire (linestring-test) overrides the geometry:
        gp = encode_add_feature(feature, typed_geometry=feature.wire_coords())
        geo_attr = [a for a in gp[11] if a[9] == GEO_KEY][0]
        self.assertEqual(geo_attr[6], [None, [[[1.301, 103.849], [1.3012, 103.8492]]]])

    def test_addfeatures_line_feature_defaults_to_seed_point(self):
        # addfeatures is point-only server-side (a line geometry got HTTP 400
        # on 2026-12-14): the default add geometry is the feature's point.
        feature = Feature(
            id="line-1",
            kind="line",
            name="L",
            description="D",
            point=(103.8491, 1.3011),
            line=((103.849, 1.301), (103.8492, 1.3012)),
        )
        gp = encode_add_feature(feature)
        geo_attr = [a for a in gp[11] if a[9] == GEO_KEY][0]
        self.assertEqual(geo_attr[6], [[[1.3011, 103.8491]]])  # point sP, [lat, lng]

    def test_addfeatures_without_any_geometry_fails_loudly(self):
        feature = Feature(id="x", kind="line", name="L", description="D", line=((103.849, 1.301), (103.8492, 1.3012)))
        with self.assertRaises(SyncError):
            encode_add_feature(feature)  # no point: the seed-point default has nothing to add

    def test_seed_point_is_the_line_midpoint(self):
        point_feature = Feature(id="p", kind="point", name="P", description="D", point=(103.85, 1.3))
        self.assertEqual(point_feature.seed_point(), (103.85, 1.3))
        line_feature = Feature(
            id="l",
            kind="line",
            name="L",
            description="D",
            line=((103.8490, 1.3010), (103.8492, 1.3012)),
        )
        lon, lat = line_feature.seed_point()
        self.assertAlmostEqual(lon, 103.8491, places=9)  # float midpoint of the endpoints
        self.assertAlmostEqual(lat, 1.3011, places=9)

    def test_convert_gp_carries_line_geometry_and_fields(self):
        feature = Feature(
            id="line-1",
            kind="line",
            name="L",
            description="D",
            line=((103.849, 1.301), (103.8492, 1.3012)),
        )
        gp = encode_convert_feature(feature)
        self.assertEqual(len(gp), 12)
        self.assertEqual(gp[0], "line-1")
        attrs = {a[9]: a for a in gp[11]}
        self.assertEqual(set(attrs), {GEO_KEY, NAME_KEY, DESCRIPTION_KEY})
        self.assertEqual(attrs[GEO_KEY][6], [None, [[[1.301, 103.849], [1.3012, 103.8492]]]])
        with self.assertRaises(SyncError):
            encode_convert_feature(Feature(id="p", kind="point", name="P", description="D", point=(103.85, 1.3)))

    def test_convert_lv_matches_the_proven_iv_envelope(self):
        feature = Feature(
            id="line-1",
            kind="line",
            name="L",
            description="D",
            line=((103.849, 1.301), (103.8492, 1.3012)),
        )
        lv = lv_convertfeatures(MID, LAYER, [feature])
        self.assertEqual(lv[0], MID)
        self.assertEqual(lv[1:4], [None, None, None])
        iv = lv[4]
        self.assertEqual(iv[1][0][0], "line-1")
        self.assertEqual(iv[3], LAYER)

    def test_sidecar_line_gp_has_empty_fp_at_field_13(self):
        feature = Feature(
            id="line-1",
            kind="line",
            name="L",
            description="D",
            line=((103.849, 1.301), (103.8492, 1.3012)),
        )
        gp = encode_sidecar_line_gp(feature)
        self.assertEqual(len(gp), 13)
        self.assertEqual(gp[12], [])  # empty FP sidecar
        geo_attr = [a for a in gp[11] if a[9] == GEO_KEY][0]
        self.assertEqual(geo_attr[6], [None, [[[1.301, 103.849], [1.3012, 103.8492]]]])

    def test_updatefeatures_shape_matches_proven_client_wire(self):
        feature = Feature(id="m1", kind="point", name="new", description="d", point=(103.85, 1.3))
        lv = lv_updatefeatures(MID, LAYER, [(feature, {"name": ("old", "new")})])
        self.assertEqual(lv[0], MID)
        self.assertEqual(lv[1:4], [None, None, None])
        iv = lv[4]  # iV at lV field 5
        self.assertEqual(iv[1][0][0], "m1")
        self.assertEqual(iv[3], LAYER)  # iV field 4
        attrs = iv[1][0][11]
        self.assertEqual(len(attrs), 1)
        self.assertEqual(attrs[0][9], NAME_KEY)
        self.assertEqual(attrs[0][4], "new")
        with self.assertRaises(SyncError):
            encode_update_feature(feature, {})

    def test_updatefeatures_includes_rate_when_changed(self):
        feature = Feature(id="m1", kind="point", name="n", description="d", point=(103.85, 1.3), rate="$2")
        gp = encode_update_feature(feature, {"rate": ("$1", "$2")})
        attrs = gp[11]
        self.assertEqual(attrs[0][9], RATE_KEY)
        self.assertEqual(attrs[0][4], "$2")

    def test_setstylerule_shape_matches_proven_test2b_wire(self):
        icon = IconSpec(b64="QUJDREVG", anchor=(16, 16), scale=0.25, source="erp-arrow-n.png")
        lv = encode_style_rule(MID, LAYER, "feat-1", icon)
        self.assertEqual(lv[0], MID)
        self.assertEqual(len(lv), 30)
        self.assertEqual(lv[1:29], [None] * 28)
        mm = lv[29]  # lV field 30
        self.assertEqual(mm[0], LAYER)
        self.assertEqual(mm[1:3], [None, None])
        om = mm[3]  # mM field 4
        self.assertEqual(om[0], "feat-1")
        # oM{1:featId, 2:dM{1:aM{1:YP{1:XP{1:2, 3:VP{1:TP{b64, scale}, 2:anchor}}}}}}
        self.assertEqual(om[1], [[[[2, None, [["QUJDREVG", 0.25], [16, 16]]]]]])

    def test_setstylerule_without_anchor_omits_vp_field2(self):
        icon = IconSpec(b64="QUJD", anchor=None, scale=1.0, source="x.png")
        lv = encode_style_rule(MID, LAYER, "f1", icon)
        vp = lv[29][3][1][0][0][0][2]  # mm -> om -> dm -> am -> yp -> xp -> vp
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
        self.assertEqual(WIRE_TEST_EXPERIMENTS, ("point-single", "points-batch", "line-sidecar", "line-convert"))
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
        self.assertEqual(len(add[30][0][1][1]), 1)  # one GP
        cleanup = stages[1][1]
        self.assertEqual(cleanup[30][0][2], [None, ["_sync_wt_pt_single"], LAYER])

    def test_points_batch_is_one_request_with_three_gps(self):
        stages = wire_test_stages("points-batch", MID, 2, LAYER)
        add = stages[0][1]
        gps = add[30][0][1][1]  # XU field 2
        self.assertEqual(len(gps), 3)  # the multi-GP batch shape, one request
        self.assertEqual([gp[0] for gp in gps], ["_sync_wt_pt_batch_1", "_sync_wt_pt_batch_2", "_sync_wt_pt_batch_3"])

    def test_line_sidecar_gp_carries_empty_sidecar(self):
        stages = wire_test_stages("line-sidecar", MID, 2, LAYER)
        gp = stages[0][1][30][0][1][1][0]
        self.assertEqual(len(gp), 13)
        self.assertEqual(gp[12], [])
        geo_attr = [a for a in gp[11] if a[9] == GEO_KEY][0]
        self.assertEqual(geo_attr[6], [None, [[[1.3012, 103.849], [1.3014, 103.8492]]]])

    def test_line_convert_stages_use_point_add_then_iv_convert(self):
        stages = wire_test_stages("line-convert", MID, 2, LAYER)
        self.assertEqual([label for label, _ in stages], ["add-point", "convert", "cleanup-delete"])
        seed_gp = stages[0][1][30][0][1][1][0]
        geo_attr = [a for a in seed_gp[11] if a[9] == GEO_KEY][0]
        self.assertEqual(geo_attr[6], [[[1.3017, 103.8491]]])  # seed = midpoint, point sP
        convert_lv = stages[1][1][30][0]
        self.assertEqual(convert_lv[1:4], [None, None, None])  # iV at lV field 5
        iv = convert_lv[4]
        convert_gp = iv[1][0]  # iV field 2 = [GP]
        self.assertEqual(convert_gp[0], "_sync_wt_line_convert")
        geo_attr = [a for a in convert_gp[11] if a[9] == GEO_KEY][0]
        self.assertEqual(geo_attr[6], [None, [[[1.3016, 103.849], [1.3018, 103.8492]]]])  # line sP
        self.assertEqual(stages[2][1][30][0][2], [None, ["_sync_wt_line_convert"], LAYER])


class RunWireTestLineConvertTests(unittest.TestCase):
    """run_wire_test verdict for line-convert, driven by a scripted transport.

    The verdict must reflect the readback model, not just the ack: a convert
    the server acks but silently leaves as a point must FAIL, and one that
    really lands the line geometry must PASS.
    """

    CONVERT_ID = "_sync_wt_line_convert"

    def setUp(self):
        self.line_feature = _wire_test_features("line-convert")[0]
        expected = _feature_geo(self.line_feature)
        self.line_geo = {"type": expected[0], "coords": expected[1]}
        self.seed_geo = {"type": "point", "coords": [[1.3017, 103.8491]]}

    def transport(self, reads, writes):
        class FakeTransport:
            def __init__(self):
                self._reads = list(reads)
                self._writes = list(writes)
                self.write_calls = []

            def read_model(self, target):
                return self._reads.pop(0)

            def write(self, wire, target_layer, expect_target, expect_protected):
                self.write_calls.append({"expect_target": expect_target})
                return self._writes.pop(0)

        return FakeTransport()

    def run_probe(self, reads, writes):
        transport = self.transport(reads, writes)
        args = SimpleNamespace(experiment="line-convert", map_id=MID, layer=LAYER, protect=[ICON_LAYER])
        with mock.patch("erpmap.sync._append_wire_test_note") as note_mock, contextlib.redirect_stdout(io.StringIO()):
            code = run_wire_test(args, transport)
        return code, transport, note_mock

    def ok(self):
        return {
            "httpStatus": 200,
            "bytes": 87,
            "body": ')]}\'\n\n[[["mp.m",0,null,[["mp.s",0]],null,[1797243432,289314000]],["e",2,null,null,87]]]',
        }

    def model(self, markers):
        return make_model([target_layer(markers=markers), protected_layer()])

    def marker(self, geo):
        return [live_marker(self.CONVERT_ID, name="SYNC-WT-LINE-CONVERT", description="d", geo=geo)]

    def test_convert_that_lands_the_line_passes(self):
        reads = [
            self.model([]),  # canary: empty
            self.model(self.marker(self.seed_geo)),  # after add-point
            self.model(self.marker(self.line_geo)),  # after convert: geometry is now the line
            self.model(self.marker(self.line_geo)),  # before cleanup
            self.model([]),  # final: cleaned
        ]
        writes = [self.ok(), self.ok(), self.ok()]  # add-point, convert, cleanup-delete
        code, transport, note_mock = self.run_probe(reads, writes)
        self.assertEqual(code, 0)
        self.assertEqual(note_mock.call_args[0][1], "PASS")
        self.assertEqual(len(transport.write_calls), 3)

    def test_convert_acked_but_left_a_point_fails(self):
        reads = [
            self.model([]),  # canary: empty
            self.model(self.marker(self.seed_geo)),  # after add-point
            self.model(self.marker(self.seed_geo)),  # after convert: STILL a point (silent no-op)
            self.model(self.marker(self.seed_geo)),  # before cleanup
            self.model([]),  # final: cleaned
        ]
        writes = [self.ok(), self.ok(), self.ok()]  # every ack is ok, yet the verdict must fail
        code, transport, note_mock = self.run_probe(reads, writes)
        self.assertEqual(code, 1)
        verdict = note_mock.call_args[0][1]
        final_errors = note_mock.call_args[0][3]
        self.assertEqual(verdict, "FAIL")
        self.assertTrue(any("geometry after convert" in e for e in final_errors), final_errors)
        self.assertEqual(len(transport.write_calls), 3)  # cleanup still ran (self-cleaning)

    def test_convert_vanished_feature_fails(self):
        reads = [
            self.model([]),  # canary: empty
            self.model(self.marker(self.seed_geo)),  # after add-point
            self.model([]),  # after convert: feature vanished
            self.model([]),  # before cleanup: nothing to delete
            self.model([]),  # final: empty
        ]
        writes = [self.ok(), self.ok()]  # add-point, convert (cleanup skipped: nothing landed)
        code, transport, note_mock = self.run_probe(reads, writes)
        self.assertEqual(code, 1)
        self.assertEqual(note_mock.call_args[0][1], "FAIL")
        self.assertTrue(any("vanished" in e for e in note_mock.call_args[0][3]))
        self.assertEqual(len(transport.write_calls), 2)  # no cleanup write (nothing present)


class BatchingTests(unittest.TestCase):
    def feature(self, fid):
        return Feature(id=fid, kind="point", name=fid, description="d", point=(103.85, 1.3))

    def test_order_and_caps(self):
        plan = SyncPlan(
            deletes=[f"d{i}" for i in range(30)],
            adds=[self.feature(f"a{i}") for i in range(60)],
            updates=[(self.feature(f"u{i}"), {"name": ("o", "n")}) for i in range(5)],
            styles=[(f"s{i}", IconSpec(b64="QUJD", anchor=None, scale=1.0, source="x")) for i in range(26)],
        )
        batches = build_batches(plan, 25)
        ops = [b.op for b in batches]
        self.assertEqual(ops, ["delete", "delete", "add", "add", "add", "update", "style", "style"])
        self.assertTrue(all(len(b.items) <= DEFAULT_BATCH_SIZE for b in batches))
        self.assertEqual(len(batches[0].items), 25)
        self.assertEqual(len(batches[1].items), 5)
        self.assertEqual(len(batches[-1].items), 1)

    def test_batch_size_bounds(self):
        for size in (0, 26, -1):
            with self.assertRaises(SyncError):
                build_batches(SyncPlan(), size)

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
        feature = Feature(id="f1", kind="point", name="N", description="D", point=(103.85, 1.3))
        marker = live_marker("f1", name="N", description="D", geo=point_geo(1.3, 103.85))
        model = make_model([target_layer(markers=[marker]), protected_layer()])
        errors = verify_readback(model, LAYER, Batch("add", [feature]), {"f1"}, {ICON_LAYER: 55})
        self.assertEqual(errors, [])

    def test_add_readback_detects_missing_and_drift(self):
        feature = Feature(id="f1", kind="point", name="N", description="D", point=(103.85, 1.3))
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

    def test_linestring_test_id_is_client_scheme(self):
        self.assertRegex(LINESTRING_TEST_ID, r"^_[A-Za-z0-9_-]+$")

    def test_skip_lines_and_allow_lines_are_exclusive(self):
        parser = build_parser()
        args = parser.parse_args(["--map-id", MID, "--layer", LAYER, "--from-kml", "x.kml", "--skip-lines"])
        self.assertTrue(args.skip_lines)
        with self.assertRaises(SystemExit):  # argparse rejects the combination
            parser.parse_args(
                ["--map-id", MID, "--layer", LAYER, "--from-kml", "x.kml", "--skip-lines", "--allow-lines"]
            )

    def test_wire_test_mode_and_experiment(self):
        parser = build_parser()
        args = parser.parse_args(["wire-test", "--map-id", MID, "--layer", LAYER, "--experiment", "points-batch"])
        self.assertEqual(args.mode, "wire-test")
        self.assertEqual(args.experiment, "points-batch")


if __name__ == "__main__":
    unittest.main()
