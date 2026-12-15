"""erpmap-sync: plan/apply pipeline for programmatic My Maps layer updates.

    erpmap-sync plan --map-id MID --layer LAYER --from-kml FILE   (default mode)
    erpmap-sync plan --map-id MID --layer LAYER --from-joined [--allow-lines]
    erpmap-sync apply  --map-id MID --layer LAYER --from-kml FILE --protect ICON_LAYER
    erpmap-sync linestring-test --map-id MID --layer TEST [--protect ICON_LAYER]

The pipeline keeps a My Maps layer in sync with a desired-feature spec:

- spec builders turn repo data into features: ``--from-joined`` (production:
  the rates spine in ``data/erp/gantry-joined-*.json`` + rates + the icon
  manifest -> one point per placed gantry at its line midpoint, compass badge
  icon) or ``--from-kml`` (design test: placemarks of a KML, points and
  LineStrings, icons resolved from their hrefs).
- ``plan`` reads the live model through the browser transport (an in-tab
  authenticated GET of the editor page, via Apple Events) and prints the
  diff against the spec - adds, updates, deletes, icon styles - writing
  nothing. It is the unattended, schedulable canary.
- ``apply`` re-reads, runs the canary gate (fresh xsrf token, protocol
  version derived per map from the model, target-layer shape checks,
  containment of every other layer), then executes the diff in batches of
  at most 25 features through ``mutate`` POSTs built from the wire shapes
  proven live on 2026-12-13 (addfeatures ``XU``, updatefeatures ``iV``,
  setstylerule ``mM/oM`` custom icon, deletefeatures ``gT``; see the local
  research notes for the decode). Every batch is followed by a model
  re-read and asserted against the plan; one KML export is diffed at the
  end. Any mismatch aborts loudly.
- ``linestring-test`` runs the sanctioned contained LineString insert test
  (the direct addfeatures line wire — server-rejected with HTTP 400 on
  2026-12-14, recorded in the local research note), and ``wire-test`` runs
  the contained wire experiments (point-single / points-batch /
  line-sidecar / line-convert) that probe what the server accepts. All
  three line wires were rejected with HTTP 400 — the direct add and its
  FP-sidecar variant (2026-12-14), the seed-point → updatefeatures convert
  (2026-12-15; the client's own route flow carries fields the hand-built
  wire lacks). So ``--skip-lines`` (points-only apply) remains the
  programmatic default, ``--allow-lines`` is plan inspection only, and
  lines reach the map via KML import — the final posture, not a stopgap.

Wire-format invariants (spike note sections 3.2/3.3, local research notes):
the mutate envelope's ``request[2]`` is the map's own protocol version, read
per session from ``data[0][5][6]`` (default 1) and never hardcoded; the xsrf
token is fetched fresh per write batch and never leaves the browser tab;
custom-icon base64 carries no ``data:`` prefix.

No map id, layer id or session material is stored in this repo: every run
takes them as command-line arguments. Writes go only to the ``--layer``
layer; every other layer on the map is containment-protected (marker and
style-icon counts must not change, and ``--protect`` names additional
layers that must exist and stay unchanged).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import re
import struct
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from erpmap.browser import BrowserTestError, evaluate, find_tab
from erpmap.client import DESCRIPTION_KEY, NAME_KEY, RATE_KEY
from erpmap.paths import REPO_ROOT
from erpmap.pipeline.preview_map import (
    BEARING_CAVEAT,
    archive_geometry_map,
    midpoint,
    nearest_icon,
    position_line,
    rate_summary,
    split_rows,
    travel_bearing_deg,
)

# Attribute keys on the wire (spike note section 3.3; the str: values are
# base64 of the plain column names). NAME/DESCRIPTION/RATE come from client.py.
GEO_KEY = "strgeo:Z21lX2dlb21ldHJ5Xw=="  # gme_geometry_
PLACE_REF_KEY = "str:cGxhY2VfcmVm"  # place_ref
META_KEY = "str:Z3hfbWV0YWZlYXR1cmVpZA=="  # gx_metafeatureid

DEFAULT_BATCH_SIZE = 25  # hard cap: human-scale mutate batches
KML_NS = "http://www.opengis.net/kml/2.2"
GITHUB_RAW = re.compile(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)")
RAW_GITHUB_REPO = ("jloh02", "erp-map")
ID_RE = re.compile(r"[A-Za-z0-9_-]+")
LINESTRING_TEST_ID = "_sync_linestring_test"
LINESTRING_NOTES = REPO_ROOT / "notes" / "research" / "linestring-test-2026-12-14.md"


class SyncError(Exception):
    """A gate, diff, readback or transport failure: abort, never write blind."""


# --------------------------------------------------------------------------- #
# Feature specs
# --------------------------------------------------------------------------- #
def r7(value: float) -> float:
    """Round to 1e-7 degrees, matching the client serializer (bundle qV)."""
    return math.floor(value * 1e7 + 0.5) / 1e7


def png_size(data: bytes) -> tuple[int, int]:
    """(width, height) from a PNG IHDR header; fails loudly on anything else."""
    if data[:8] != b"\x89PNG\r\n\x1a\n" or len(data) < 24:
        raise SyncError("icon data is not a PNG")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise SyncError(f"icon PNG has a degenerate size: {width}x{height}")
    return width, height


@dataclass(frozen=True)
class IconSpec:
    """A custom-icon style entry: base64 PNG (no data: prefix) + anchor + scale."""

    b64: str
    anchor: tuple[int, int] | None
    scale: float
    source: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.b64.encode("ascii")).hexdigest()

    @classmethod
    def from_png(cls, data: bytes, source: str, scale: float | None = None, anchor: tuple[int, int] | None = None):
        width, height = png_size(data)
        if anchor is None:
            anchor = (width // 2, height // 2)
        if scale is None:
            scale = 1.0
        return cls(
            b64=base64.b64encode(data).decode("ascii"),
            anchor=anchor,
            scale=float(scale),
            source=source,
        )


@dataclass(frozen=True)
class Feature:
    """One desired map feature: a point or a line with name/description/icon."""

    id: str
    kind: str  # "point" | "line"
    name: str
    description: str
    point: tuple[float, float] | None = None  # (lon, lat)
    line: tuple[tuple[float, float], ...] | None = None  # ((lon, lat), ...)
    icon: IconSpec | None = None
    rate: str | None = None

    def wire_coords(self):
        """Geometry in wire order ([lat, lng], rounded), as the sP value shape.

        Point -> [[[lat, lng]]] (sP field 1: repeated Pl).
        Line  -> [None, [[[lat, lng], ...]]] (sP field 2: repeated qP, one per line).
        """
        if self.kind == "point":
            lon, lat = self.point
            return [[[r7(lat), r7(lon)]]]
        if self.kind == "line":
            return [None, [[[r7(lat), r7(lon)] for lon, lat in self.line]]]
        raise SyncError(f"feature {self.id}: unknown kind {self.kind!r}")

    def seed_point(self) -> tuple[float, float]:
        """The point a line feature is added as: its midpoint.

        addfeatures is point-only server-side (a line geometry in an add
        gets HTTP 400; the client itself only ever applies line geometry via
        updatefeatures). Line features are therefore added as a point at the
        line midpoint and converted to a line in a second updatefeatures op.
        """
        if self.point is not None:
            return self.point
        if self.line:
            (lon1, lat1), (lon2, lat2) = self.line[0], self.line[-1]
            return (lon1 + lon2) / 2.0, (lat1 + lat2) / 2.0
        raise SyncError(f"feature {self.id}: no geometry to seed")


@dataclass
class SyncPlan:
    adds: list[Feature] = field(default_factory=list)
    updates: list[tuple[Feature, dict]] = field(default_factory=list)  # (feature, {field: (old, new)})
    deletes: list[str] = field(default_factory=list)  # live marker ids not in the spec
    styles: list[tuple[str, IconSpec]] = field(default_factory=list)  # (feature id, icon)
    unchanged: int = 0


def slugify(name: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40]
    return slug or fallback


def _unique_ids(names: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    ids = []
    for name in names:
        base = slugify(name, "placemark")
        seen[base] = seen.get(base, 0) + 1
        ids.append(base if seen[base] == 1 else f"{base}-{seen[base]}")
    return ids


# --------------------------------------------------------------------------- #
# Icon resolution for --from-kml hrefs
# --------------------------------------------------------------------------- #
def _git_show(repo_root: Path, ref: str, path: str) -> bytes | None:
    result = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{ref}:{path}"],
        capture_output=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def resolve_icon_bytes(href: str, repo_root: Path = REPO_ROOT, git_show=_git_show) -> bytes:
    """Fetch icon bytes for a KML IconStyle href.

    Repository raw.githubusercontent.com URLs resolve locally first (git show
    of the href's ref, then the working tree), so design-test icons pinned to
    other branches work offline; anything else is fetched over HTTPS.
    """
    match = GITHUB_RAW.match(href)
    if match and (match.group(1), match.group(2)) == RAW_GITHUB_REPO:
        ref, path = match.group(3), match.group(4)
        data = git_show(repo_root, ref, path)
        if data is None:
            candidate = repo_root / path
            if candidate.is_file():
                data = candidate.read_bytes()
        if data is not None:
            return data
        raise SyncError(f"icon not resolvable locally (git ref {ref!r}, path {path!r}): {href}")
    try:
        with urllib.request.urlopen(href, timeout=30) as response:
            return response.read()
    except Exception as error:  # noqa: BLE001 - reported, never guessed
        raise SyncError(f"could not fetch icon href {href}: {error}") from error


# --------------------------------------------------------------------------- #
# Spec builders
# --------------------------------------------------------------------------- #
def features_from_kml(
    kml_path: Path,
    allow_lines: bool,
    icon_scale: float | None = None,
    icon_anchor: tuple[int, int] | None = None,
    skip_lines: bool = False,
) -> tuple[list[Feature], list[str]]:
    """Parse KML placemarks (Point/LineString) into desired features.

    Placemark ids are deterministic slugs of the name (deduplicated), so a
    later plan run matches them to the live layer instead of re-adding.
    With ``skip_lines`` the LineString placemarks are dropped (their names
    are returned for reporting) instead of gated behind --allow-lines:
    the points-only spec is the programmatic default — every programmatic
    line wire was server-rejected with HTTP 400 (2026-12-14/15; lines are
    KML-import-only).
    """
    if not kml_path.is_file():
        raise SyncError(f"KML not found: {kml_path}")
    tree = ET.parse(kml_path)
    records = []
    for placemark in tree.getroot().iter(f"{{{KML_NS}}}Placemark"):
        name = (placemark.findtext(f"{{{KML_NS}}}name") or "").strip()
        description = (placemark.findtext(f"{{{KML_NS}}}description") or "").strip()
        point = placemark.find(f"{{{KML_NS}}}Point")
        line = placemark.find(f"{{{KML_NS}}}LineString")
        if point is None and line is None:
            raise SyncError(f"placemark {name!r}: neither Point nor LineString is supported")
        if point is not None and line is not None:
            raise SyncError(f"placemark {name!r}: Point and LineString in one placemark")
        if line is not None:
            coords = (line.findtext(f"{{{KML_NS}}}coordinates") or "").split()
            if len(coords) < 2:
                raise SyncError(f"placemark {name!r}: LineString needs at least two vertices")
            kind = "line"
            coords_point = None
            vertices = tuple((float(pair.split(",")[0]), float(pair.split(",")[1])) for pair in coords)
        else:
            kind = "point"
            vertices = None
            pair = (point.findtext(f"{{{KML_NS}}}coordinates") or "").split()[0]
            coords_point = (float(pair.split(",")[0]), float(pair.split(",")[1]))
        href = placemark.findtext(f"{{{KML_NS}}}Style/{{{KML_NS}}}IconStyle/{{{KML_NS}}}Icon/{{{KML_NS}}}href")
        records.append((name, kind, coords_point, vertices, description, href.strip() if href else None))

    line_records = [r for r in records if r[1] == "line"]
    if skip_lines:
        skipped = [r[0] for r in line_records]
        records = [r for r in records if r[1] != "line"]
    else:
        skipped = []
        # The --allow-lines gate fires BEFORE any icon I/O (git/network): a
        # refused spec must never reach out to fetch anything.
        if line_records and not allow_lines:
            raise SyncError(
                f"{len(line_records)} LineString placemark(s) need --allow-lines (see the wire-test "
                "verdicts: addfeatures and the updatefeatures convert both rejected a line geometry "
                "with HTTP 400 on 2026-12-14/15 — lines are KML-import-only) "
                "or --skip-lines for a points-only spec: " + ", ".join(r[0] for r in line_records)
            )

    ids = _unique_ids([r[0] or "placemark" for r in records])
    features = []
    for feature_id, (name, kind, coords_point, vertices, description, href) in zip(ids, records, strict=True):
        icon = None
        if href:
            icon = IconSpec.from_png(resolve_icon_bytes(href), href, icon_scale, icon_anchor)
        features.append(
            Feature(
                id=feature_id,
                kind=kind,
                name=name,
                description=description,
                point=coords_point,
                line=vertices,
                icon=icon,
            )
        )
    return features, skipped


def features_from_joined(
    joined_path: Path,
    rates_path: Path,
    manifest_path: Path,
    icon_scale: float | None = None,
    icon_anchor: tuple[int, int] | None = None,
) -> tuple[list[Feature], list[dict]]:
    """Production spec: one midpoint point per placed spine gantry.

    Mirrors examples/all-erp-preview.kml (erp-preview-map): matched spine rows
    with resolvable geometry become points at their gantry-line midpoint,
    named/described like the preview placemarks, with the nearest compass
    [ERP] badge as the custom icon. Returns (features, gap_rows).
    """
    joined = json.loads(joined_path.read_text(encoding="utf-8"))
    rates_data = json.loads(rates_path.read_text(encoding="utf-8"))
    icons = json.loads(manifest_path.read_text(encoding="utf-8"))
    effective_date = joined["metadata"]["effective_date"]
    if rates_data.get("effective_date") != effective_date:
        raise SyncError(f"effective-date mismatch: joined={effective_date} rates={rates_data.get('effective_date')}")
    if not isinstance(icons, list) or not icons:
        raise SyncError("icon manifest is empty or malformed")
    rates_by_id = {int(gid): entry for gid, entry in rates_data["gantries"].items()}

    placed, gaps = split_rows(joined["spine"], archive_geometry_map(joined))
    features = []
    for row in placed:
        gid = row["gantry_id"]
        line = row["geometry"]
        if not isinstance(line, list) or len(line) < 2:
            raise SyncError(f"spine gantry {gid}: malformed geometry {line!r}")
        entry = rates_by_id.get(gid)
        if entry is None:
            raise SyncError(f"spine gantry {gid} has no rates schedule entry")
        icon_file = nearest_icon(icons, travel_bearing_deg(line))["file"]
        icon_path = REPO_ROOT / icon_file
        if not icon_path.is_file():
            raise SyncError(f"manifest icon missing from assets: {icon_file}")
        lon, lat = midpoint(line)
        features.append(
            Feature(
                id=f"erp-gantry-{gid}",
                kind="point",
                name=f"{gid} \u00b7 {row['location']}",
                description="\n".join([rate_summary(entry, effective_date), position_line(row), BEARING_CAVEAT]),
                point=(lon, lat),
                icon=IconSpec.from_png(icon_path.read_bytes(), icon_file, icon_scale, icon_anchor),
            )
        )
    return features, gaps


# --------------------------------------------------------------------------- #
# Live model, canary gate, diff
# --------------------------------------------------------------------------- #
@dataclass
class LiveModel:
    """Compact parsed result of one in-tab editor-page read."""

    http_status: int
    token_present: bool
    map_id_ok: bool
    proto: object
    errors: list[str]
    layers: dict[str, dict]  # id -> {name, marker_count, style_icon_count, markers, icons}

    @classmethod
    def from_read(cls, read: dict) -> LiveModel:
        layers = {layer["id"]: layer for layer in read.get("layers", [])}
        return cls(
            http_status=read.get("httpStatus", 0),
            token_present=bool(read.get("tokenPresent")),
            map_id_ok=bool(read.get("mapIdOk")),
            proto=read.get("proto"),
            errors=list(read.get("errors", [])),
            layers=layers,
        )

    def target(self, layer_id: str) -> dict | None:
        return self.layers.get(layer_id)


def canary_errors(model: LiveModel, map_id: str, target_layer: str, protect_ids: list[str]) -> list[str]:
    """The canary gate (spike note section 6.3): shape + containment, no writes."""
    errors = list(model.errors)
    if model.http_status != 200:
        errors.append(f"editor page returned HTTP {model.http_status}")
    if not model.token_present:
        errors.append("no xsrf token on the editor page")
    if not model.map_id_ok:
        errors.append(f"editor page is not the requested map {map_id}")
    proto = model.proto
    if isinstance(proto, bool) or not isinstance(proto, int) or proto < 1:
        errors.append(f"protocol version is not a positive integer: {proto!r}")
    for layer_id in protect_ids:
        if layer_id not in model.layers:
            errors.append(f"protected layer {layer_id} is missing from the map")
    target = model.target(target_layer)
    if target is None:
        errors.append(f"target layer {target_layer} is missing from the map")
        return errors
    if not isinstance(target.get("marker_count"), int):
        errors.append("target layer marker slot (17) is not a list")
    if target.get("style_ok") is False:
        errors.append("target layer style slot (6) is not a list")
    for marker in target.get("markers", []):
        if marker.get("slots") != 12:
            errors.append(f"target marker {marker.get('id')}: tuple has {marker.get('slots')} slots, expected 12")
    return errors


def _feature_geo(feature: Feature):
    if feature.kind == "point":
        lon, lat = feature.point
        return ("point", [[r7(lat), r7(lon)]])
    return ("line", [[[r7(lat), r7(lon)] for lon, lat in feature.line]])


def _live_geo(marker: dict):
    geo = marker.get("geo")
    if not geo:
        return (None, None)
    return (geo.get("type"), geo.get("coords"))


def plan_diff(live_markers: dict, live_icons: dict, features: list[Feature]) -> SyncPlan:
    """Diff desired features against live markers of the target layer, by id."""
    plan = SyncPlan()
    desired = {f.id: f for f in features}
    if len(desired) != len(features):
        raise SyncError("spec has duplicate feature ids")
    for feature_id in sorted(set(live_markers) - set(desired)):
        plan.deletes.append(feature_id)
    for feature in features:
        marker = live_markers.get(feature.id)
        if marker is None:
            plan.adds.append(feature)
            if feature.icon is not None:
                plan.styles.append((feature.id, feature.icon))
            continue
        changes = {}
        for attr, want in (("name", feature.name), ("description", feature.description), ("rate", feature.rate)):
            got = marker.get(attr)
            if want is not None and got != want:
                changes[attr] = (got, want)
        if _feature_geo(feature) != _live_geo(marker):
            # Geometry drift is a delete+add pair: only addfeatures/deletefeatures
            # are proven for geometry; updatefeatures is proven for fields only.
            plan.deletes.append(feature.id)
            plan.adds.append(feature)
            if feature.icon is not None:
                plan.styles.append((feature.id, feature.icon))
            continue
        if changes:
            plan.updates.append((feature, changes))
        styled = False
        live_icon = live_icons.get(feature.id)
        if feature.icon is not None and (
            live_icon is None
            or live_icon.get("sha") != feature.icon.sha256
            or tuple(live_icon.get("anchor") or ()) != tuple(feature.icon.anchor or ())
            or live_icon.get("scale") is None
            or abs(float(live_icon["scale"]) - feature.icon.scale) > 1e-9
        ):
            plan.styles.append((feature.id, feature.icon))
            styled = True
        if not changes and not styled:
            plan.unchanged += 1
    return plan


# --------------------------------------------------------------------------- #
# Wire encoders (proven shapes; spike note sections 3.2-3.3 + sanctioned tests)
# --------------------------------------------------------------------------- #
def _attribute(key: str, string_value: str | None = None, typed_value=None) -> list:
    attribute = [None] * 10
    if string_value is not None:
        attribute[4] = string_value
    if typed_value is not None:
        attribute[6] = typed_value
    attribute[7] = 1
    attribute[9] = key
    return attribute


def _point_sP(point: tuple[float, float]):
    """sP wire value for a Point feature: field 1 = [Pl] (the proven test1 shape)."""
    lon, lat = point
    return [[[r7(lat), r7(lon)]]]


def encode_add_feature(feature: Feature, typed_geometry=None) -> list:
    """GP feature message for addfeatures: id + full attribute list (test1 shape).

    Default geometry is the feature's POINT (line features carry their line
    midpoint as Feature.point, the temporary anchor): addfeatures is proven
    for point features only — the client itself never sends a line through
    it (every explicit addfeatures GP construction in both bundle builds is
    point-only; line geometry flows through updatefeatures), and a direct
    line geometry gets HTTP 400 — see notes/research/linestring-test-2026-12-14.md.
    ``typed_geometry`` overrides the value (the direct line-add experiment
    wire); callers managing geometry themselves use it.
    """
    if typed_geometry is None:
        if feature.point is None:
            raise SyncError(f"feature {feature.id}: addfeatures needs a point (line midpoint anchor)")
        typed_geometry = _point_sP(feature.point)
    marker = [None] * 12
    marker[0] = feature.id
    attributes = [
        _attribute(GEO_KEY, typed_value=typed_geometry),
        _attribute(PLACE_REF_KEY),
        _attribute(META_KEY),
        _attribute(NAME_KEY, feature.name),
        _attribute(DESCRIPTION_KEY, feature.description),
    ]
    if feature.rate is not None:
        attributes.append(_attribute(RATE_KEY, feature.rate))
    marker[11] = attributes
    return marker


def encode_convert_feature(feature: Feature) -> list:
    """GP for the point->line convert step: updatefeatures carrying line geometry.

    updatefeatures is the op the client itself uses for line geometry (the
    route flow: tL/rO with sP{2:[qP]}); it carries the changed attributes.
    Name and description ride along so the convert is correct under either
    merge-or-replace attribute semantics.
    """
    if feature.kind != "line" or not feature.line:
        raise SyncError(f"feature {feature.id}: convert expects a line feature")
    marker = [None] * 12
    marker[0] = feature.id
    attributes = [
        _attribute(GEO_KEY, typed_value=feature.wire_coords()),
        _attribute(NAME_KEY, feature.name),
        _attribute(DESCRIPTION_KEY, feature.description),
    ]
    if feature.rate is not None:
        attributes.append(_attribute(RATE_KEY, feature.rate))
    marker[11] = attributes
    return marker


def encode_update_feature(feature: Feature, changes: dict) -> list:
    """GP feature message for updatefeatures: id + only the changed attributes."""
    marker = [None] * 12
    marker[0] = feature.id
    keys = {"name": NAME_KEY, "description": DESCRIPTION_KEY, "rate": RATE_KEY}
    order = ("name", "description", "rate")
    attributes = [_attribute(keys[attr], changes[attr][1]) for attr in order if attr in changes]
    if not attributes:
        raise SyncError(f"feature {feature.id}: update with no changed attributes")
    marker[11] = attributes
    return marker


def encode_style_rule(map_id: str, layer_id: str, feature_id: str, icon: IconSpec) -> list:
    """lV item for setstylerule (lV field 30): mM{1:layerId, 4:oM{...}} (test2b shape).

    Custom icon: XP{1:2=custom, 3:VP{1:TP{b64, scale}, 2:anchor}}. The base64
    carries NO data: prefix (the render path re-adds it client-side).
    """
    tp = [icon.b64, icon.scale]
    vp = [tp, list(icon.anchor)] if icon.anchor is not None else [tp]
    xp = [2, None, vp]  # XP{1:2=custom, 3:VP}
    yp = [xp]  # YP{1:XP}
    am = [yp]  # aM{1:YP}
    dm = [am]  # dM{1:aM}
    om = [feature_id, dm]  # oM{1:featId, 2:dM}
    mm = [layer_id, None, None, om]  # mM{1:layerId, 4:oM}
    return [map_id] + [None] * 28 + [mm]  # lV{1:mapId, 30:mM}


def encode_request(map_id: str, protocol_version, lvs: list) -> list:
    """H1 mutate envelope: request[2] is the per-map protocol version, derived."""
    if isinstance(protocol_version, bool) or not isinstance(protocol_version, int) or protocol_version < 1:
        raise SyncError(
            f"protocol version must be a positive integer derived from the map model, got {protocol_version!r}"
        )
    request = [None] * 31
    request[0] = map_id
    request[2] = protocol_version
    request[30] = lvs
    return request


def lv_addfeatures(map_id: str, layer_id: str, features: list[Feature]) -> list:
    xu = [None, [encode_add_feature(f) for f in features], None, layer_id]  # XU{2:[GP], 4:layerId}
    return [map_id, xu]


def lv_updatefeatures(map_id: str, layer_id: str, updates: list[tuple[Feature, dict]]) -> list:
    iv = [None, [encode_update_feature(f, c) for f, c in updates], None, layer_id]  # iV{2:[GP], 4:layerId}
    return [map_id, None, None, None, iv]


def lv_deletefeatures(map_id: str, layer_id: str, ids: list[str]) -> list:
    gt = [None, ids, layer_id]  # gT{2:[ids], 3:layerId}
    return [map_id, None, gt]


def lv_convertfeatures(map_id: str, layer_id: str, features: list[Feature]) -> list:
    """lV item for the point->line convert step: updatefeatures (iV) envelope.

    Same envelope as the proven field-write path (client.py / rate.js), the
    GPs carrying line geometry. Wire-tested 2026-12-15 (``line-convert``):
    the server rejected it with HTTP 400 — the client's own route flow
    carries fields this hand-built wire lacks. Kept as the diagnostic record
    of the probed wire; the apply pipeline does not use it (lines are
    KML-import-only).
    """
    iv = [None, [encode_convert_feature(f) for f in features], None, layer_id]
    return [map_id, None, None, None, iv]


def encode_sidecar_line_gp(feature: Feature) -> list:
    """GP for the line-sidecar experiment: line geometry + an EMPTY FP sidecar.

    GP field 13 = [] (an empty FP message). The client attaches a sidecar to
    every shape-built feature record it can (Om: ``(b=a.xc())&&IP(d,b.clone())``,
    route data only) — the plain line add without sidecar got HTTP 400, so
    this probes presence-vs-absence of the sidecar as the one remaining wire
    difference. Diagnostic only; not used by the apply pipeline.
    """
    if feature.kind != "line" or not feature.line:
        raise SyncError(f"feature {feature.id}: sidecar experiment expects a line feature")
    marker = encode_add_feature(feature, typed_geometry=feature.wire_coords())
    marker.append([])  # GP field 13: empty FP sidecar
    return marker


# --------------------------------------------------------------------------- #
# Batching
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Batch:
    op: str  # "delete" | "add" | "update" | "style"
    items: list  # ids / Features / (Feature, changes) / (id, IconSpec)


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def build_batches(plan: SyncPlan, max_batch: int = DEFAULT_BATCH_SIZE) -> list[Batch]:
    """Batches in apply order: deletes, adds, updates, styles; each <= max_batch."""
    if max_batch < 1 or max_batch > DEFAULT_BATCH_SIZE:
        raise SyncError(f"batch size must be 1..{DEFAULT_BATCH_SIZE}")
    batches = []
    for chunk in _chunks(plan.deletes, max_batch):
        batches.append(Batch("delete", list(chunk)))
    for chunk in _chunks(plan.adds, max_batch):
        batches.append(Batch("add", list(chunk)))
    for chunk in _chunks(plan.updates, max_batch):
        batches.append(Batch("update", list(chunk)))
    for chunk in _chunks(plan.styles, max_batch):
        batches.append(Batch("style", list(chunk)))
    return batches


def batch_request(map_id: str, protocol_version, layer_id: str, batch: Batch) -> list:
    if batch.op == "delete":
        lvs = [lv_deletefeatures(map_id, layer_id, batch.items)]
    elif batch.op == "add":
        lvs = [lv_addfeatures(map_id, layer_id, batch.items)]
    elif batch.op == "update":
        lvs = [lv_updatefeatures(map_id, layer_id, batch.items)]
    elif batch.op == "style":
        lvs = [encode_style_rule(map_id, layer_id, feature_id, icon) for feature_id, icon in batch.items]
    else:  # pragma: no cover - guarded by Batch construction
        raise SyncError(f"unknown batch op {batch.op!r}")
    return encode_request(map_id, protocol_version, lvs)


def parse_mutate_ack(body: str) -> tuple[bool, str]:
    """(ok, detail) for the mutate response body (')]}'-prefixed batchdelete)."""
    text = body.strip()
    if text.startswith(")]}'"):
        text = text[4:]
    try:
        data = json.loads(text)
        node = data[0][0]
        if isinstance(node, list) and len(node) > 1 and node[0] == "mp.m":
            return node[1] == 0, f"mp.m status {node[1]}"
        return False, f"unexpected ack shape: {body[:200]}"
    except (ValueError, IndexError, TypeError) as error:
        return False, f"unparseable ack ({error}): {body[:200]}"


# --------------------------------------------------------------------------- #
# Readback verification (pure; unit-tested)
# --------------------------------------------------------------------------- #
def verify_readback(
    model: LiveModel, layer_id: str, batch: Batch, expected_ids: set, protect_counts: dict
) -> list[str]:
    """Assert one batch's effect on a fresh model read; returns error strings."""
    errors = []
    target = model.target(layer_id)
    if target is None:
        return [f"target layer {layer_id} vanished after write"]
    for protect_id, count in protect_counts.items():
        layer = model.layers.get(protect_id)
        if layer is None:
            errors.append(f"protected layer {protect_id} vanished after write")
        elif layer.get("marker_count") != count:
            errors.append(f"protected layer {protect_id} drifted: {layer.get('marker_count')} != {count}")
    markers = {m["id"]: m for m in target.get("markers", [])}
    icons = target.get("icons", {})
    if batch.op == "delete":
        for feature_id in batch.items:
            if feature_id in markers:
                errors.append(f"deleted feature {feature_id} still present")
    elif batch.op == "style":
        for feature_id, icon in batch.items:
            live = icons.get(feature_id)
            if live is None:
                errors.append(f"styled feature {feature_id}: no icon entry after write")
            else:
                if live.get("sha") != icon.sha256:
                    errors.append(f"styled feature {feature_id}: icon hash mismatch")
                if tuple(live.get("anchor") or ()) != tuple(icon.anchor or ()):
                    errors.append(f"styled feature {feature_id}: anchor {live.get('anchor')} != {icon.anchor}")
                if live.get("scale") is None or abs(float(live["scale"]) - icon.scale) > 1e-9:
                    errors.append(f"styled feature {feature_id}: scale {live.get('scale')} != {icon.scale}")
    else:
        for item in batch.items:
            feature = item[0] if batch.op == "update" else item
            marker = markers.get(feature.id)
            if marker is None:
                errors.append(f"feature {feature.id} missing after {batch.op}")
                continue
            if marker.get("name") != feature.name:
                errors.append(f"feature {feature.id}: name {marker.get('name')!r} != {feature.name!r}")
            if marker.get("description") != feature.description:
                errors.append(f"feature {feature.id}: description mismatch")
            if feature.rate is not None and marker.get("rate") != feature.rate:
                errors.append(f"feature {feature.id}: rate {marker.get('rate')!r} != {feature.rate!r}")
            if batch.op == "add" and _live_geo(marker) != _feature_geo(feature):
                errors.append(f"feature {feature.id}: geometry mismatch after add")
    if set(markers) != expected_ids:
        extra = sorted(set(markers) - expected_ids)
        missing = sorted(expected_ids - set(markers))
        errors.append(f"target marker set mismatch: extra={extra} missing={missing}")
    return errors


# --------------------------------------------------------------------------- #
# Browser transport (in-tab authenticated fetch via Apple Events)
# --------------------------------------------------------------------------- #
READ_JS = r"""
(async () => {
  const MID = __MAP_ID__, TARGET = __TARGET__;
  const GEO_KEY = "strgeo:Z21lX2dlb21ldHJ5Xw==";
  const NAME_KEY = "str:bmFtZQ==", DESC_KEY = "str:ZGVzY3JpcHRpb24=", RATE_KEY = "str:Y3VycmVudF9yYXRl";
  const errors = [];
  const out = { httpStatus: 0, tokenPresent: false, tokenLen: 0, mapIdOk: false, proto: 1, layers: [], errors };
  let resp;
  try {
    resp = await fetch("/maps/d/u/0/edit?mid=" + encodeURIComponent(MID), { credentials: "include" });
  } catch (e) {
    out.errors.push("fetch failed: " + String(e));
    return JSON.stringify(out);
  }
  out.httpStatus = resp.status;
  const html = await resp.text();
  let page = null;
  const scripts = html.match(/<script\b[^>]*>[\s\S]*?<\/script\s*>/gi) || [];
  for (const s of scripts) {
    const inner = s.slice(s.indexOf(">") + 1, s.lastIndexOf("<"));
    const m = inner.match(/\b_pageData\s*=\s*(\{[\s\S]*\})\s*;?\s*$/);
    if (m) { page = JSON.parse(m[1]); break; }
  }
  if (!page) { out.errors.push("no _pageData in editor HTML"); return JSON.stringify(out); }
  const token = page.xsrfToken;
  out.tokenPresent = typeof token === "string" && token.length > 0;
  out.tokenLen = (token || "").length;
  let data;
  try {
    data = JSON.parse(page.mapdataJson);
  } catch (e) {
    out.errors.push("mapdataJson unparseable");
    return JSON.stringify(out);
  }
  const meta = data[0], layers = data[1];
  out.mapIdOk = !!(meta && meta[0] === MID);
  out.proto = (Array.isArray(meta[5]) && meta[5][6] !== undefined) ? meta[5][6] : 1;
  if (!Array.isArray(layers)) { out.errors.push("layers is not a list"); return JSON.stringify(out); }
  const v6 = (st) => ((st && st[16]) || []).find((x) => Array.isArray(x) && x[0] === 6);
  const r7 = (x) => Math.round(x * 1e7) / 1e7;
  const hex = (buf) => Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("");
  for (const layer of layers) {
    const rec = {
      id: layer[0], name: layer[1], marker_count: (layer[17] || []).length,
      style_ok: null, style_icon_count: 0,
    };
    const st = layer[6];
    rec.style_ok = (st === null || st === undefined) || Array.isArray(st);
    if (!rec.style_ok) errors.push("layer " + layer[0] + ": style slot 6 is not a list");
    const v = v6(st);
    const kk = v ? v[17] : undefined;
    rec.style_icon_count = (kk && Array.isArray(kk[1])) ? kk[1].length : 0;
    if (layer[0] === TARGET) {
      const icons = {};
      if (kk && Array.isArray(kk[1])) {
        for (const e of kk[1]) {
          const t = e[1] || [];
          const b64 = t[9];
          if (typeof b64 === "string" && b64.length > 0) {
            const sha = hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(b64)));
            icons[e[0]] = { len: b64.length, sha, anchor: t[10], scale: t[11] };
          }
        }
      }
      rec.icons = icons;
      rec.markers = [];
      for (const mk of (layer[17] || [])) {
        const attrs = {};
        for (const a of (mk[11] || [])) {
          if (Array.isArray(a) && a.length > 9 && typeof a[9] === "string") attrs[a[9]] = a;
        }
        let geo = null;
        const ga = attrs[GEO_KEY];
        if (ga && Array.isArray(ga[6])) {
          const sp = ga[6];
          const pts = (arr) => arr.map((p) => [r7(p[0]), r7(p[1])]);
          if (Array.isArray(sp[0]) && sp[0].length > 0) geo = { type: "point", coords: pts(sp[0]) };
          else if (Array.isArray(sp[1]) && sp[1].length > 0) geo = { type: "line", coords: sp[1].map(pts) };
        }
        rec.markers.push({
          id: mk[0], slots: (mk || []).length,
          name: attrs[NAME_KEY] ? attrs[NAME_KEY][4] : null,
          description: attrs[DESC_KEY] ? attrs[DESC_KEY][4] : null,
          rate: attrs[RATE_KEY] ? attrs[RATE_KEY][4] : null,
          geo,
        });
      }
    }
    out.layers.push(rec);
  }
  out.errors = errors;
  return JSON.stringify(out);
})()
"""

WRITE_JS = r"""
(async () => {
  const WIRE = __WIRE__, MID = __MAP_ID__, TARGET = __TARGET__;
  const EXPECT_TARGET = __EXPECT_TARGET__, EXPECT_PROTECTED = __EXPECT_PROTECTED__;
  let resp;
  try {
    resp = await fetch("/maps/d/u/0/edit?mid=" + encodeURIComponent(MID), { credentials: "include" });
  } catch (e) {
    return JSON.stringify({ aborted: "fetch failed: " + String(e) });
  }
  if (resp.status !== 200) return JSON.stringify({ aborted: "editor page returned HTTP " + resp.status });
  const html = await resp.text();
  let page = null;
  const scripts = html.match(/<script\b[^>]*>[\s\S]*?<\/script\s*>/gi) || [];
  for (const s of scripts) {
    const inner = s.slice(s.indexOf(">") + 1, s.lastIndexOf("<"));
    const m = inner.match(/\b_pageData\s*=\s*(\{[\s\S]*\})\s*;?\s*$/);
    if (m) { page = JSON.parse(m[1]); break; }
  }
  if (!page) return JSON.stringify({ aborted: "no _pageData in editor HTML" });
  const token = page.xsrfToken;
  if (typeof token !== "string" || !token) return JSON.stringify({ aborted: "no xsrf token" });
  let data;
  try {
    data = JSON.parse(page.mapdataJson);
  } catch (e) {
    return JSON.stringify({ aborted: "mapdataJson unparseable" });
  }
  const meta = data[0], layers = data[1];
  if (!meta || meta[0] !== MID) return JSON.stringify({ aborted: "map id mismatch" });
  const proto = (Array.isArray(meta[5]) && meta[5][6] !== undefined) ? meta[5][6] : 1;
  if (proto !== WIRE[2]) {
    return JSON.stringify({ aborted: "protocol version drifted since canary: " + proto + " != " + WIRE[2] });
  }
  if (!Array.isArray(layers)) return JSON.stringify({ aborted: "layers is not a list" });
  const tl = layers.find((l) => l[0] === TARGET);
  if (!tl) return JSON.stringify({ aborted: "target layer missing" });
  if ((tl[17] || []).length !== EXPECT_TARGET) {
    return JSON.stringify({
      aborted: "target marker count drifted: " + (tl[17] || []).length + " != " + EXPECT_TARGET,
    });
  }
  for (const pid of Object.keys(EXPECT_PROTECTED)) {
    const pl = layers.find((l) => l[0] === pid);
    if (!pl) return JSON.stringify({ aborted: "protected layer missing: " + pid });
    if ((pl[17] || []).length !== EXPECT_PROTECTED[pid]) {
      return JSON.stringify({
        aborted: "protected layer drifted: " + pid + " " + (pl[17] || []).length + " != " + EXPECT_PROTECTED[pid],
      });
    }
  }
  const body = "f.req=" + encodeURIComponent(JSON.stringify(WIRE)) + "&at=" + encodeURIComponent(token);
  const r = await fetch("/maps/d/u/0/mutate?cid=mp&rt=j", {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
    body,
  });
  const text = await r.text();
  return JSON.stringify({ aborted: null, httpStatus: r.status, bytes: text.length, body: text.slice(0, 3000) });
})()
"""

EXPORT_JS = r"""
(async () => {
  const MID = __MAP_ID__;
  const r = await fetch("/maps/d/u/0/kml?forcekml=1&mid=" + encodeURIComponent(MID), { credentials: "include" });
  const t = await r.text();
  let names = [];
  try {
    const doc = new DOMParser().parseFromString(t, "text/xml");
    names = Array.from(doc.getElementsByTagName("Placemark")).map((p) => {
      const n = p.getElementsByTagName("name")[0];
      return n ? n.textContent : "";
    });
  } catch (e) { /* name extraction is informational only */ }
  return JSON.stringify({
    httpStatus: r.status,
    bytes: t.length,
    placemarkCount: names.length,
    names,
    dataUriCount: (t.match(/data:/g) || []).length,
  });
})()
"""


class BrowserTransport:
    """Runs JS expressions in the signed-in My Maps editor tab (Apple Events).

    Mirrors tools/erp_js.py: start a promise under a unique global key, then
    poll for its result. The xsrf token is fetched in-tab per write and never
    leaves the tab: no expression returns it.
    """

    def __init__(self, map_id: str, timeout: int = 90):
        self.map_id = map_id
        self.timeout = timeout
        try:
            self.tab_id = find_tab(map_id)
        except (BrowserTestError, OSError) as error:
            raise SyncError(str(error)) from error

    def _run(self, js: str) -> dict:
        state_key = json.dumps(f"erpSync_{uuid4().hex}")
        wrapped = f"""(() => {{
          const url = new URL(location.href);
          if (url.origin !== "https://www.google.com" ||
              !/^\\/maps\\/d\\/(?:u\\/\\d+\\/)?edit$/.test(url.pathname) ||
              url.searchParams.get("mid") !== {json.dumps(self.map_id)}) return "wrongtab";
          const key = {state_key};
          globalThis[key] = {{ state: "running" }};
          Promise.resolve().then(() => ({js})).then(
            (result) => {{ globalThis[key] = {{ state: "done", result: String(result) }}; }},
            (error) => {{ globalThis[key] = {{ state: "error",
              error: String(error && error.stack || error) }}; }}
          );
          return "started";
        }})()"""
        try:
            started = evaluate(self.tab_id, wrapped)
        except (BrowserTestError, OSError) as error:
            raise SyncError(str(error)) from error
        if started == "wrongtab":
            raise SyncError("The Chrome tab is not the requested editor. Open the exact map and retry.")
        if started != "started":
            raise SyncError(f"Could not start the in-tab expression: {started!r}")

        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                raw = evaluate(
                    self.tab_id,
                    f"""(() => {{
                      const key = {state_key};
                      const state = globalThis[key];
                      if (state && state.state !== "running") delete globalThis[key];
                      return JSON.stringify(state || null);
                    }})()""",
                )
            except (BrowserTestError, OSError) as error:
                raise SyncError(str(error)) from error
            state = json.loads(raw)
            if state is None:
                raise SyncError("The editor navigated away. Inspect the map before retrying any write.")
            if state.get("state") == "done":
                return json.loads(state.get("result", "{}"))
            if state.get("state") == "error":
                raise SyncError(f"in-tab expression failed: {state.get('error', 'unknown')}")
            time.sleep(0.5)
        raise SyncError("The in-tab expression timed out. Inspect the map before retrying any write.")

    @staticmethod
    def _fill(template: str, **params) -> str:
        js = template
        for name, value in params.items():
            js = js.replace(f"__{name.upper()}__", json.dumps(value))
        return js

    def read_model(self, target_layer: str) -> LiveModel:
        js = self._fill(READ_JS, map_id=self.map_id, target=target_layer)
        return LiveModel.from_read(self._run(js))

    def write(self, wire: list, target_layer: str, expect_target: int, expect_protected: dict) -> dict:
        js = self._fill(
            WRITE_JS,
            wire=wire,
            map_id=self.map_id,
            target=target_layer,
            expect_target=expect_target,
            expect_protected=expect_protected,
        )
        result = self._run(js)
        if result.get("aborted"):
            raise SyncError(f"write gate aborted before POST: {result['aborted']}")
        return result

    def export(self) -> dict:
        return self._run(self._fill(EXPORT_JS, map_id=self.map_id))


# --------------------------------------------------------------------------- #
# Apply orchestration
# --------------------------------------------------------------------------- #
def _protected_counts(model: LiveModel, protect_ids: list[str]) -> dict:
    counts = {}
    for layer_id in protect_ids:
        layer = model.target(layer_id)
        if layer is not None:
            counts[layer_id] = layer.get("marker_count")
    return counts


def _counts_label(counts: dict) -> str:
    return ", ".join(f"{key}={value}" for key, value in counts.items()) or "(none)"


def _feature_label(feature: Feature) -> str:
    if feature.kind == "point":
        lon, lat = feature.point
        where = f"point ({lon:.6f},{lat:.6f})"
    else:
        where = f"line ({len(feature.line)} vertices)"
    icon = f" icon {Path(feature.icon.source).name}" if feature.icon else ""
    return f"{feature.id}  {feature.name!r}  {where}{icon}"


def print_plan(plan: SyncPlan) -> None:
    print(
        f"plan: {len(plan.adds)} adds, {len(plan.updates)} updates, {len(plan.deletes)} deletes, "
        f"{len(plan.styles)} icon styles, {plan.unchanged} unchanged"
    )
    for feature in plan.adds:
        print(f"  add     {_feature_label(feature)}")
    for feature, changes in plan.updates:
        detail = ", ".join(f"{key}: {old!r} -> {new!r}" for key, (old, new) in changes.items())
        print(f"  update  {feature.id}  {detail}")
    for feature_id in plan.deletes:
        print(f"  delete  {feature_id}")
    for feature_id, icon in plan.styles:
        print(
            f"  style   {feature_id}  {Path(icon.source).name} (sha256:{icon.sha256[:12]}..., "
            f"anchor {icon.anchor}, scale {icon.scale})"
        )


def run_apply(args, transport: BrowserTransport, features: list[Feature]) -> int:
    model = transport.read_model(args.layer)
    errors = canary_errors(model, args.map_id, args.layer, args.protect)
    if errors:
        for error in errors:
            print(f"canary: FAIL - {error}", file=sys.stderr)
        return 1
    print(
        f"canary: PASS (proto={model.proto}, target={args.layer} "
        f"{model.target(args.layer)['marker_count']} markers, protected: "
        f"{_counts_label(_protected_counts(model, args.protect))})"
    )

    live = model.target(args.layer)
    plan = plan_diff({m["id"]: m for m in live.get("markers", [])}, live.get("icons", {}), features)
    print_plan(plan)
    if not (plan.adds or plan.updates or plan.deletes or plan.styles):
        print("zero drift: layer already matches the spec")
        return 0

    protect_counts = _protected_counts(model, args.protect)
    expected_ids = {m["id"] for m in live.get("markers", [])}

    pre_export = transport.export()
    print(
        f"export (pre): HTTP {pre_export['httpStatus']}, {pre_export['placemarkCount']} placemarks, "
        f"{pre_export['dataUriCount']} data: URIs"
    )

    batches = build_batches(plan, args.batch_size)
    for index, batch in enumerate(batches, 1):
        expect_target = len(expected_ids)
        wire = batch_request(args.map_id, model.proto, args.layer, batch)
        wire_bytes = len(json.dumps(wire))
        print(f"batch {index}/{len(batches)}: {batch.op} x{len(batch.items)} ({wire_bytes} bytes on the wire)")
        result = transport.write(wire, args.layer, expect_target, protect_counts)
        if result.get("httpStatus") != 200:
            print(
                f"batch {index}: POST returned HTTP {result.get('httpStatus')}: {result.get('body', '')[:300]}",
                file=sys.stderr,
            )
            return 1
        ok, detail = parse_mutate_ack(result.get("body", ""))
        if not ok:
            print(f"batch {index}: mutate ack not ok ({detail}): {result.get('body', '')[:300]}", file=sys.stderr)
            return 1
        print(f"batch {index}: ack ok ({detail})")

        after = transport.read_model(args.layer)
        if batch.op == "delete":
            expected_ids -= set(batch.items)
        elif batch.op == "add":
            expected_ids |= {f.id for f in batch.items}
        problems = verify_readback(after, args.layer, batch, expected_ids, protect_counts)
        problems += canary_errors(after, args.map_id, args.layer, args.protect)
        for problem in problems:
            print(f"batch {index}: READBACK MISMATCH - {problem}", file=sys.stderr)
        if problems:
            return 1
        print(f"batch {index}: readback ok (target {after.target(args.layer)['marker_count']} markers)")

    post_export = transport.export()
    pre_names, post_names = set(pre_export["names"]), set(post_export["names"])
    print(
        f"export (post): HTTP {post_export['httpStatus']}, {post_export['placemarkCount']} placemarks, "
        f"{post_export['dataUriCount']} data: URIs"
    )
    export_errors = []
    if post_export["httpStatus"] != 200:
        export_errors.append(f"post-run export returned HTTP {post_export['httpStatus']}")
    if post_export["dataUriCount"] > 0:
        # Custom icons never ride the KML export (spike note 2.4); data: URIs
        # here mean an unrecognised format change.
        export_errors.append(f"export carries {post_export['dataUriCount']} data: URI(s); custom icons must not")
    for error in export_errors:
        print(f"export diff: FAIL - {error}", file=sys.stderr)
    if export_errors:
        return 1
    added_names, removed_names = sorted(post_names - pre_names), sorted(pre_names - post_names)
    print(
        f"export diff: +{len(added_names)} / -{len(removed_names)} placemark name(s); "
        "freshly written features may lag the export (recorded, not a failure)"
    )
    for name in added_names[:40]:
        print(f"  export + {name}")
    for name in removed_names[:40]:
        print(f"  export - {name}")

    final = transport.read_model(args.layer)
    target = final.target(args.layer)
    final_counts = {}
    for protect_id in protect_counts:
        layer = final.layers.get(protect_id)
        final_counts[protect_id] = layer.get("marker_count") if layer else "MISSING"
    print(f"final: target layer has {target['marker_count']} markers; protected counts: {_counts_label(final_counts)}")
    return 0


# --------------------------------------------------------------------------- #
# LineString sanctioned test (contained: add -> readback -> delete -> readback)
# --------------------------------------------------------------------------- #
def run_linestring_test(args, transport: BrowserTransport) -> int:
    model = transport.read_model(args.layer)
    errors = canary_errors(model, args.map_id, args.layer, args.protect)
    if errors:
        for error in errors:
            print(f"canary: FAIL - {error}", file=sys.stderr)
        return 1
    target = model.target(args.layer)
    if target["marker_count"] != 0:
        print(
            f"canary: FAIL - test layer must be empty before the LineString test (has {target['marker_count']})",
            file=sys.stderr,
        )
        return 1
    protect_counts = _protected_counts(model, args.protect)
    print(f"canary: PASS (proto={model.proto}, test layer empty, protected: {_counts_label(protect_counts)})")

    feature = Feature(
        id=LINESTRING_TEST_ID,
        kind="line",
        name="SYNC-LINE-TEST",
        description="Pipeline LineString sanctioned test - safe to delete",
        line=((103.8490, 1.3010), (103.8492, 1.3012)),
    )
    # The direct line-add wire (the shape under test): line geometry, no
    # sidecar — encode_add_feature's default (point) geometry is for the
    # apply pipeline; this test records the direct wire's live verdict.
    gp = encode_add_feature(feature, typed_geometry=feature.wire_coords())
    wire = encode_request(args.map_id, model.proto, [[args.map_id, [None, [gp], None, args.layer]]])
    result = transport.write(wire, args.layer, 0, protect_counts)
    ok, detail = parse_mutate_ack(result.get("body", ""))
    print(f"addfeatures: HTTP {result.get('httpStatus')}, ack {detail}")
    if not ok:
        _append_linestring_note(
            args,
            feature,
            wire,
            result,
            None,
            "FAIL (add ack not ok)",
            add_errors=[],
            delete_result=None,
            delete_detail="",
            del_errors=[],
            after_del=None,
            protect_counts=protect_counts,
        )
        return 1

    after_add = transport.read_model(args.layer)
    add_errors = verify_readback(after_add, args.layer, Batch("add", [feature]), {LINESTRING_TEST_ID}, protect_counts)
    for error in add_errors:
        print(f"readback (add): FAIL - {error}", file=sys.stderr)

    delete_wire = encode_request(
        args.map_id, model.proto, [lv_deletefeatures(args.map_id, args.layer, [LINESTRING_TEST_ID])]
    )
    delete_result = transport.write(delete_wire, args.layer, 1, protect_counts)
    delete_ok, delete_detail = parse_mutate_ack(delete_result.get("body", ""))
    print(f"deletefeatures: HTTP {delete_result.get('httpStatus')}, ack {delete_detail}")

    after_del = transport.read_model(args.layer)
    del_errors = []
    if after_del.target(args.layer)["marker_count"] != 0:
        del_errors.append(
            f"test layer still has {after_del.target(args.layer)['marker_count']} marker(s) after cleanup"
        )
    for protect_id, count in protect_counts.items():
        layer = after_del.layers.get(protect_id)
        if layer is None or layer.get("marker_count") != count:
            del_errors.append(f"protected layer {protect_id} drifted after cleanup")

    verdict = "PASS" if (not add_errors and delete_ok and not del_errors) else "FAIL"
    _append_linestring_note(
        args,
        feature,
        wire,
        result,
        after_add,
        verdict,
        add_errors=add_errors,
        delete_result=delete_result,
        delete_detail=delete_detail,
        del_errors=del_errors,
        after_del=after_del,
        protect_counts=protect_counts,
    )
    print(f"LineString sanctioned test: {verdict}")
    print(f"verdict note: {LINESTRING_NOTES.relative_to(REPO_ROOT)} (gitignored)")
    return 0 if verdict == "PASS" else 1


def _ensure_linestring_note_header() -> None:
    """Create the gitignored verdict note with its header if it does not exist."""
    if LINESTRING_NOTES.exists():
        return
    header = [
        "# LineString sanctioned test — erpmap-sync",
        "",
        "**Status:** local working note — gitignored (`/notes/` rule). Never committed.",
        "**Purpose:** settle the open LineString wire question (spike note §3.3: `sP{2: qP}` geometry, "
        "`qP{1: [Pl(lat,lng)]}`, `sP` field 2 = repeated qP) with contained live tests on the empty "
        "Test layer, then cleanup. Sanction source: user directive 2026-12-14 — programmatic writes to "
        "the empty Test layer only, including contained LineString tests; the 55-marker layer is never "
        "written. Hosts `linestring-test` verdicts and `wire-test` experiment records.",
        "",
        "Decoded geometry shapes (bundle anchors; field numbers stable per spike §6.1):",
        "",
        "- `Pl = [lat, lng]` (field 1 lat, field 2 lng; client rounds to 1e-7 — bundle `qV`).",
        "- `qP = [Pl, ...]` — one line (field 1 = repeated Pl).",
        "- `sP = [null, [qP, ...]]` for a LineString (field 2 = repeated qP, one per line); "
        "point features use field 1 (`sP = [[[lat, lng]]]`).",
        "- 2026-12-14 finding: the direct line add (addfeatures + `sP{2: [qP]}`) is server-rejected "
        "with HTTP 400 although it matches the client's own line-feature construction (Om/rV/Pp); "
        "the client itself only applies line geometry via updatefeatures. Lines reached the server "
        "via KML import (7 LineStrings in the post-import export).",
        "",
        "Each run appends its exact wire payload + response + readback below (append-only discipline, "
        "per notes/research/sanctioned-tests-2026-12-13.md).",
    ]
    LINESTRING_NOTES.parent.mkdir(parents=True, exist_ok=True)
    LINESTRING_NOTES.write_text("\n".join(header) + "\n", encoding="utf-8")


def _append_linestring_note(
    args,
    feature: Feature,
    wire: list,
    result: dict,
    after_add: LiveModel | None,
    verdict: str,
    add_errors: list,
    delete_result: dict | None,
    delete_detail: str,
    del_errors: list,
    after_del: LiveModel | None,
    protect_counts: dict,
) -> None:
    """Append-only evidence note (gitignored): wire, response, readback, verdict."""
    now = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
    lines = [
        "",
        f"## Run {now} — verdict: {verdict}",
        "",
        "Sanction: user directive 2026-12-14 — programmatic writes to the EMPTY Test layer of the",
        "sanctioned map only, including ONE contained LineString-insert test; the 55-marker layer",
        "is never written. Map/layer ids are command-line arguments and are not recorded here.",
        "",
        f"Wire (addfeatures; protocol version derived per map = {wire[2]}):",
        "",
        "```json",
        json.dumps(wire),
        "```",
        "",
        f"Response: HTTP {result.get('httpStatus')}, {result.get('bytes')} bytes, body head:",
        "",
        "```",
        str(result.get("body", ""))[:1000],
        "```",
    ]
    if after_add is not None:
        marker = next((m for m in after_add.target(args.layer)["markers"] if m["id"] == feature.id), None)
        lines += [
            "Readback after add (marker record; geometry in wire [lat,lng] order):",
            "",
            "```json",
            json.dumps(marker),
            "```",
        ]
    if delete_result is not None:
        lines += [
            "",
            f"Cleanup (deletefeatures {LINESTRING_TEST_ID}): "
            f"HTTP {delete_result.get('httpStatus')}, ack {delete_detail},",
            f"body head: {str(delete_result.get('body', ''))[:300]}",
        ]
    if after_del is not None:
        lines += [
            "",
            f"Readback after cleanup: target marker_count={after_del.target(args.layer)['marker_count']}, "
            "protected="
            + json.dumps({pid: (after_del.layers.get(pid) or {}).get("marker_count") for pid in protect_counts}),
        ]
    issues = [e for e in add_errors + del_errors if e]
    if issues:
        lines += ["", "Issues:", ""] + [f"- {e}" for e in issues]
    _ensure_linestring_note_header()
    with open(LINESTRING_NOTES, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


# --------------------------------------------------------------------------- #
# Wire experiments (contained, sanctioned terminal; Test layer only)
# --------------------------------------------------------------------------- #
WIRE_TEST_EXPERIMENTS = ("point-single", "points-batch", "line-sidecar", "line-convert")


def _wire_test_features(experiment: str) -> list[Feature]:
    """Contained test features for one wire experiment (Test-band coords)."""
    if experiment == "point-single":
        return [
            Feature(
                id="_sync_wt_pt_single",
                kind="point",
                name="SYNC-WT-PT-SINGLE",
                description="erpmap-sync wire-test point - safe to delete",
                point=(103.8490, 1.3010),
            )
        ]
    if experiment == "points-batch":
        return [
            Feature(
                id=f"_sync_wt_pt_batch_{i}",
                kind="point",
                name=f"SYNC-WT-PT-BATCH-{i}",
                description="erpmap-sync wire-test point batch - safe to delete",
                point=(103.8490 + 0.0002 * i, 1.3010 + 0.0002 * i),
            )
            for i in (1, 2, 3)
        ]
    if experiment == "line-sidecar":
        return [
            Feature(
                id="_sync_wt_line_sidecar",
                kind="line",
                name="SYNC-WT-LINE-SIDECAR",
                description="erpmap-sync wire-test line (sidecar) - safe to delete",
                line=((103.8490, 1.3012), (103.8492, 1.3014)),
            )
        ]
    if experiment == "line-convert":
        return [
            Feature(
                id="_sync_wt_line_convert",
                kind="line",
                name="SYNC-WT-LINE-CONVERT",
                description="erpmap-sync wire-test line (convert) - safe to delete",
                line=((103.8490, 1.3016), (103.8492, 1.3018)),
            )
        ]
    raise SyncError(f"unknown wire-test experiment {experiment!r}: choose from {', '.join(WIRE_TEST_EXPERIMENTS)}")


def wire_test_stages(experiment: str, map_id: str, protocol_version, layer_id: str) -> list[tuple[str, list]]:
    """(stage label, mutate request) pairs for one experiment — the exact wires.

    - point-single: one point via the production addfeatures encoder.
    - points-batch: three points in ONE request (the multi-GP batch shape).
    - line-sidecar: one line via addfeatures with an empty FP sidecar.
    - line-convert: add a point at the line midpoint, then convert it to a
      line via updatefeatures (the client's own line-geometry op).
    """
    features = _wire_test_features(experiment)
    if experiment in ("point-single", "points-batch"):
        stages = [("add", encode_request(map_id, protocol_version, [lv_addfeatures(map_id, layer_id, features)]))]
    elif experiment == "line-sidecar":
        gp = encode_sidecar_line_gp(features[0])
        stages = [("add", encode_request(map_id, protocol_version, [[map_id, [None, [gp], None, layer_id]]]))]
    elif experiment == "line-convert":
        feature = features[0]
        (lon1, lat1), (lon2, lat2) = feature.line[0], feature.line[-1]
        seed = Feature(
            id=feature.id,
            kind="point",
            name=feature.name,
            description=feature.description,
            point=((lon1 + lon2) / 2.0, (lat1 + lat2) / 2.0),
        )
        stages = [
            ("add-point", encode_request(map_id, protocol_version, [lv_addfeatures(map_id, layer_id, [seed])])),
            ("convert", encode_request(map_id, protocol_version, [lv_convertfeatures(map_id, layer_id, [feature])])),
        ]
    else:
        raise SyncError(f"unknown wire-test experiment {experiment!r}")
    ids = [f.id for f in features]
    cleanup = encode_request(map_id, protocol_version, [lv_deletefeatures(map_id, layer_id, ids)])
    stages.append(("cleanup-delete", cleanup))
    return stages


def run_wire_test(args, transport: BrowserTransport) -> int:
    """Run one contained wire experiment; record every stage in the note.

    The verdict reflects the readback model, not just the acks: a stage that
    writes geometry is asserted against it (an acked-but-unconverted line
    must not PASS the line-convert probe).
    """
    experiment = args.experiment
    if experiment not in WIRE_TEST_EXPERIMENTS:
        print(f"--experiment must be one of: {', '.join(WIRE_TEST_EXPERIMENTS)}", file=sys.stderr)
        return 1
    model = transport.read_model(args.layer)
    errors = canary_errors(model, args.map_id, args.layer, args.protect)
    if errors:
        for error in errors:
            print(f"canary: FAIL - {error}", file=sys.stderr)
        return 1
    target = model.target(args.layer)
    if target["marker_count"] != 0:
        print(
            f"canary: FAIL - test layer must be empty before a wire experiment (has {target['marker_count']})",
            file=sys.stderr,
        )
        return 1
    protect_counts = _protected_counts(model, args.protect)
    print(f"canary: PASS (proto={model.proto}, test layer empty, protected: {_counts_label(protect_counts)})")

    features = _wire_test_features(experiment)
    stages = wire_test_stages(experiment, args.map_id, model.proto, args.layer)
    created_ids = [f.id for f in features]
    action_stages = stages[:-1]  # the cleanup-delete template is rebuilt from what actually exists
    records = []
    expect_target = 0
    ok = True
    problems = []
    for label, wire in action_stages:
        print(f"stage {label}: POST ({len(json.dumps(wire))} bytes)...")
        try:
            result = transport.write(wire, args.layer, expect_target, protect_counts)
        except SyncError as error:
            print(f"stage {label}: WRITE GATE ABORT - {error}", file=sys.stderr)
            records.append({"stage": label, "wire": wire, "aborted": str(error)})
            ok = False
            break
        ack_ok, detail = parse_mutate_ack(result.get("body", ""))
        after = transport.read_model(args.layer)
        markers_after = {m["id"]: m for m in (after.target(args.layer) or {}).get("markers", [])}
        observed = [
            {"id": fid, "present": fid in markers_after, "geo": markers_after.get(fid, {}).get("geo")}
            for fid in created_ids
        ]
        records.append(
            {
                "stage": label,
                "wire": wire,
                "httpStatus": result.get("httpStatus"),
                "bytes": result.get("bytes"),
                "bodyHead": str(result.get("body", ""))[:1000],
                "ack": detail,
                "ackOk": ack_ok,
                "observedMarkers": observed,
                "targetMarkerCount": (after.target(args.layer) or {}).get("marker_count"),
            }
        )
        print(
            f"stage {label}: HTTP {result.get('httpStatus')}, ack {detail}, target now "
            f"{(after.target(args.layer) or {}).get('marker_count')} marker(s): {json.dumps(observed)}"
        )
        if result.get("httpStatus") == 200 and ack_ok:
            if label.startswith("add"):
                expect_target = (after.target(args.layer) or {}).get("marker_count", expect_target)
            if experiment == "line-convert" and label == "convert":
                # The ack alone cannot distinguish a real point->line convert
                # from a silent no-op the server acked anyway: the experiment's
                # whole question is whether updatefeatures applies the line
                # geometry, so assert the marker actually became that line.
                marker = markers_after.get(created_ids[0])
                if marker is None:
                    problems.append(f"convert stage: feature {created_ids[0]} vanished after the convert")
                elif _live_geo(marker) != _feature_geo(features[0]):
                    problems.append(
                        f"convert stage: geometry after convert is {_live_geo(marker)}, "
                        f"expected {_feature_geo(features[0])}"
                    )
        else:
            ok = False
            break  # stop writing; the dynamic cleanup below removes anything that landed

    # Cleanup: delete only the ids that actually exist (deletefeatures is the proven op).
    current = transport.read_model(args.layer)
    present_ids = [
        fid for fid in created_ids if fid in {m["id"] for m in (current.target(args.layer) or {}).get("markers", [])}
    ]
    if present_ids:
        cleanup_wire = encode_request(
            args.map_id, model.proto, [lv_deletefeatures(args.map_id, args.layer, present_ids)]
        )
        print(f"cleanup-delete {present_ids}: POST ({len(json.dumps(cleanup_wire))} bytes)...")
        try:
            cleanup_result = transport.write(cleanup_wire, args.layer, len(present_ids), protect_counts)
            cleanup_ack_ok, cleanup_detail = parse_mutate_ack(cleanup_result.get("body", ""))
            cleanup_stage_ok = cleanup_result.get("httpStatus") == 200 and cleanup_ack_ok
            records.append(
                {
                    "stage": "cleanup-delete",
                    "wire": cleanup_wire,
                    "httpStatus": cleanup_result.get("httpStatus"),
                    "bytes": cleanup_result.get("bytes"),
                    "bodyHead": str(cleanup_result.get("body", ""))[:1000],
                    "ack": cleanup_detail,
                    "ackOk": cleanup_ack_ok,
                    "observedMarkers": [{"id": fid} for fid in present_ids],
                    "targetMarkerCount": None,
                }
            )
            print(f"cleanup-delete: HTTP {cleanup_result.get('httpStatus')}, ack {cleanup_detail}")
            if not cleanup_stage_ok:
                ok = False
        except SyncError as error:
            print(f"cleanup-delete: WRITE GATE ABORT - {error}", file=sys.stderr)
            records.append({"stage": "cleanup-delete", "wire": cleanup_wire, "aborted": str(error)})
            ok = False
    else:
        print("cleanup-delete: skipped (no created feature landed)")
        records.append({"stage": "cleanup-delete", "wire": None, "skipped": "no created feature landed"})

    final = transport.read_model(args.layer)
    final_errors = []
    if (final.target(args.layer) or {}).get("marker_count") != 0:
        final_errors.append("test layer not empty after cleanup")
    for protect_id, count in protect_counts.items():
        layer = final.layers.get(protect_id)
        if layer is None or layer.get("marker_count") != count:
            final_errors.append(f"protected layer {protect_id} drifted")
    final_errors.extend(problems)
    verdict = "PASS" if (ok and not final_errors) else "FAIL"
    print(f"wire-test {experiment}: {verdict}" + (f" ({'; '.join(final_errors)})" if final_errors else ""))
    _append_wire_test_note(experiment, verdict, records, final_errors)
    print(f"verdict note: {LINESTRING_NOTES.relative_to(REPO_ROOT)} (gitignored)")
    return 0 if verdict == "PASS" else 1


def _append_wire_test_note(experiment: str, verdict: str, records: list, final_errors: list) -> None:
    now = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
    lines = [
        "",
        f"## wire-test {experiment} — run {now} — verdict: {verdict}",
        "",
        "Contained experiment on the empty Test layer (sanction: user directive 2026-12-14; the",
        "55-marker layer is never written; cleanup verified). Each stage: exact wire, response,",
        "ack, and the observed target-layer marker records after it.",
        "",
    ]
    for record in records:
        lines += [
            f"### Stage: {record['stage']}",
            "",
            "```json",
            json.dumps(record.get("wire")),
            "```",
        ]
        if record.get("skipped"):
            lines += ["", f"Skipped: {record['skipped']} (nothing to clean up)"]
        elif record.get("aborted"):
            lines += ["", f"WRITE GATE ABORT: {record['aborted']}"]
        else:
            lines += [
                "",
                f"Response: HTTP {record.get('httpStatus')}, {record.get('bytes')} bytes, ack "
                f"{record.get('ack')} (ok={record.get('ackOk')}), body head:",
                "",
                "```",
                str(record.get("bodyHead", "")),
                "```",
                "",
                f"Observed target markers after stage ({record.get('targetMarkerCount')}): "
                f"{json.dumps(record.get('observedMarkers'))}",
            ]
    if final_errors:
        lines += ["", "Issues:", ""] + [f"- {e}" for e in final_errors]
    lines.append("")
    _ensure_linestring_note_header()
    with open(LINESTRING_NOTES, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        prog="erpmap-sync",
        description=(
            "Plan or apply a sync of one My Maps layer against a desired-feature spec. "
            "Writes go only to --layer; every other layer is containment-protected. "
            "plan (default) writes nothing and is the unattended canary; apply is human-gated."
        ),
    )
    cli.add_argument(
        "mode",
        nargs="?",
        default="plan",
        choices=["plan", "apply", "linestring-test", "wire-test"],
        help="plan (default), apply, linestring-test, or wire-test (default: plan)",
    )
    cli.add_argument("--apply", action="store_true", help="shorthand for mode apply (wins over a positional 'plan')")
    cli.add_argument("--map-id", required=True, help="My Maps map id from the editor URL (never stored in the repo)")
    cli.add_argument("--layer", required=True, help="target layer id to sync (the only layer ever written)")
    source = cli.add_mutually_exclusive_group()
    source.add_argument("--from-joined", action="store_true", help="spec from the rates spine (production)")
    source.add_argument("--from-kml", metavar="PATH", help="spec from a KML's placemarks (design test)")
    cli.add_argument(
        "--protect",
        action="append",
        default=[],
        metavar="LAYER",
        help="extra layer that must exist and stay unchanged (repeatable)",
    )
    lines_group = cli.add_mutually_exclusive_group()
    lines_group.add_argument(
        "--allow-lines",
        action="store_true",
        help="include LineString features in the spec for plan inspection (apply refuses them: every "
        "programmatic line wire was server-rejected, HTTP 400 — lines are KML-import-only)",
    )
    lines_group.add_argument(
        "--skip-lines",
        action="store_true",
        help="drop LineString features from the spec (points-only apply; reported)",
    )
    cli.add_argument(
        "--experiment",
        metavar="NAME",
        help="wire-test experiment: " + ", ".join(WIRE_TEST_EXPERIMENTS),
    )
    cli.add_argument("--icon-scale", type=float, default=None, help="override icon scale (default 1.0)")
    cli.add_argument("--joined", default=str(REPO_ROOT / "data" / "erp" / "gantry-joined-2026-11-23.json"))
    cli.add_argument("--rates", default=str(REPO_ROOT / "data" / "erp" / "gantry-rates-2026-11-23.json"))
    cli.add_argument("--manifest", default=str(REPO_ROOT / "assets" / "erp-icons" / "manifest.json"))
    cli.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"features per mutate batch, 1..{DEFAULT_BATCH_SIZE}",
    )
    cli.add_argument("--timeout", type=int, default=90, help="per-expression in-tab timeout, seconds")
    return cli


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.apply and args.mode == "plan":
        args.mode = "apply"
    for value, label in ((args.map_id, "map id"), (args.layer, "layer id")):
        if not ID_RE.fullmatch(value):
            print(f"invalid {label}: {value!r}", file=sys.stderr)
            return 1
    if args.layer in args.protect:
        print("the target layer cannot also be protected", file=sys.stderr)
        return 1
    if args.batch_size < 1 or args.batch_size > DEFAULT_BATCH_SIZE:
        print(f"--batch-size must be 1..{DEFAULT_BATCH_SIZE}", file=sys.stderr)
        return 1
    if args.icon_scale is not None and args.icon_scale <= 0:
        print("--icon-scale must be positive", file=sys.stderr)
        return 1

    try:
        transport = BrowserTransport(args.map_id, timeout=args.timeout)
        if args.mode == "linestring-test":
            return run_linestring_test(args, transport)
        if args.mode == "wire-test":
            if not args.experiment:
                print("--experiment is required for wire-test", file=sys.stderr)
                return 1
            return run_wire_test(args, transport)

        if args.from_kml:
            features, skipped_lines = features_from_kml(
                Path(args.from_kml), args.allow_lines, args.icon_scale, skip_lines=args.skip_lines
            )
            gaps = []
        elif args.from_joined:
            features, gaps = features_from_joined(
                Path(args.joined), Path(args.rates), Path(args.manifest), args.icon_scale
            )
            skipped_lines = []
        else:
            print("choose a spec source: --from-joined or --from-kml PATH", file=sys.stderr)
            return 1
        if not features:
            print("spec is empty: nothing to sync", file=sys.stderr)
            return 1
        gap_note = f" ({len(gaps)} spine row(s) without verified geometry, not placed)" if gaps else ""
        print(f"spec: {len(features)} feature(s){gap_note}")
        for row in gaps:
            print(f"  gap: gantry {row['gantry_id']} ({row['location']})")
        if skipped_lines:
            print(f"  skipped {len(skipped_lines)} LineString placemark(s) (--skip-lines): {', '.join(skipped_lines)}")
        line_features = [f for f in features if f.kind == "line"]
        if line_features:
            if args.mode == "apply":
                print(
                    "apply refuses LineString features: every programmatic line wire is server-rejected "
                    "(HTTP 400 — direct add + FP sidecar 2026-12-14, updatefeatures convert 2026-12-15); "
                    "lines reach the map via KML import. Use --skip-lines for a points-only apply; "
                    "verdicts: notes/research/linestring-test-2026-12-14.md.",
                    file=sys.stderr,
                )
                return 1
            print(
                "note: the spec contains LineString features; apply refuses them (no programmatic line "
                "wire survived wire-testing — lines are KML-import-only; plan-only inspection)"
            )

        if args.mode == "plan":
            model = transport.read_model(args.layer)
            errors = canary_errors(model, args.map_id, args.layer, args.protect)
            if errors:
                for error in errors:
                    print(f"canary: FAIL - {error}", file=sys.stderr)
                return 1
            print(f"canary: PASS (proto={model.proto}, target {model.target(args.layer)['marker_count']} markers)")
            live = model.target(args.layer)
            plan = plan_diff({m["id"]: m for m in live.get("markers", [])}, live.get("icons", {}), features)
            print_plan(plan)
            if not (plan.adds or plan.updates or plan.deletes or plan.styles):
                print("zero drift: layer already matches the spec")
            return 0
        return run_apply(args, transport, features)
    except SyncError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
