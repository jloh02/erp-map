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
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from erpmap.browser import BrowserTestError, evaluate, find_tab
from erpmap.client import DESCRIPTION_KEY, NAME_KEY, RATE_KEY
from erpmap.paths import REPO_ROOT
from erpmap.pipeline.preview_map import archive_geometry_map, midpoint, split_rows
from erpmap.vehicle_classes import (
    VehicleClassError,
    label_for,
    layer_name,
    resolve_vehicle_class,
    scaled_rate,
    slug_for,
    vehicle_class_names,
    vehicle_factor,
)

GEO_KEY = "strgeo:Z21lX2dlb21ldHJ5Xw=="
PLACE_REF_KEY = "str:cGxhY2VfcmVm"
META_KEY = "str:Z3hfbWV0YWZlYXR1cmVpZA=="

DEFAULT_BATCH_SIZE = 10
WRITE_MAX_RETRIES = 4
WRITE_RETRY_BASE_DELAY = 2.0
WRITE_RETRY_MAX_DELAY = 30.0
KML_NS = "http://www.opengis.net/kml/2.2"
GITHUB_RAW = re.compile(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)")
RAW_GITHUB_REPO = ("jloh02", "erp-map")
ID_RE = re.compile(r"[A-Za-z0-9_-]+")
DEFAULT_ICON_FILE = "assets/erp-icons/erp-sign-plate.png"
DEFAULT_ICON_SCALE = 0.1125
WIRE_TEST_NOTES = REPO_ROOT / "notes" / "research" / "wire-test-verdicts-2026-12.md"


class SyncError(Exception):
    pass


def r7(value: float) -> float:
    return math.floor(value * 1e7 + 0.5) / 1e7


def png_size(data: bytes) -> tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n" or len(data) < 24:
        raise SyncError("icon data is not a PNG")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise SyncError(f"icon PNG has a degenerate size: {width}x{height}")
    return width, height


@dataclass(frozen=True)
class IconSpec:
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
        if scale is None:
            scale = 1.0
        if anchor is None:
            if float(scale) == 1.0:
                anchor = (width // 2, height // 2)
            else:
                anchor = (max(1, round(width * scale / 2)), max(1, round(height * scale / 2)))
        return cls(
            b64=base64.b64encode(data).decode("ascii"),
            anchor=anchor,
            scale=float(scale),
            source=source,
        )


@dataclass(frozen=True)
class Feature:
    id: str
    name: str
    description: str
    point: tuple[float, float]
    icon: IconSpec | None = None
    rate: str | None = None


@dataclass
class SyncPlan:
    adds: list[Feature] = field(default_factory=list)
    updates: list[tuple[Feature, dict]] = field(default_factory=list)
    deletes: list[str] = field(default_factory=list)
    styles: list[tuple[str, IconSpec]] = field(default_factory=list)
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


def _git_show(repo_root: Path, ref: str, path: str) -> bytes | None:
    result = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{ref}:{path}"],
        capture_output=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def resolve_icon_bytes(href: str, repo_root: Path = REPO_ROOT, git_show=_git_show) -> bytes:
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
    except Exception as error:
        raise SyncError(f"could not fetch icon href {href}: {error}") from error


def features_from_kml(
    kml_path: Path,
    icon_scale: float | None = None,
    icon_anchor: tuple[int, int] | None = None,
) -> tuple[list[Feature], list[str]]:
    if not kml_path.is_file():
        raise SyncError(f"KML not found: {kml_path}")
    tree = ET.parse(kml_path)
    records = []
    skipped = []
    for placemark in tree.getroot().iter(f"{{{KML_NS}}}Placemark"):
        name = (placemark.findtext(f"{{{KML_NS}}}name") or "").strip()
        description = (placemark.findtext(f"{{{KML_NS}}}description") or "").strip()
        point = placemark.find(f"{{{KML_NS}}}Point")
        if point is None:
            if placemark.find(f"{{{KML_NS}}}LineString") is not None:
                skipped.append(name)
                continue
            raise SyncError(f"placemark {name!r}: no Point geometry (points-only spec)")
        pair = (point.findtext(f"{{{KML_NS}}}coordinates") or "").split()[0]
        coords = (float(pair.split(",")[0]), float(pair.split(",")[1]))
        href = placemark.findtext(f"{{{KML_NS}}}Style/{{{KML_NS}}}IconStyle/{{{KML_NS}}}Icon/{{{KML_NS}}}href")
        records.append((name, coords, description, href.strip() if href else None))

    ids = _unique_ids([r[0] or "placemark" for r in records])
    features = []
    for feature_id, (name, coords, description, href) in zip(ids, records, strict=True):
        icon = None
        if href:
            icon = IconSpec.from_png(resolve_icon_bytes(href), href, icon_scale, icon_anchor)
        features.append(
            Feature(
                id=feature_id,
                name=name,
                description=description,
                point=coords,
                icon=icon,
            )
        )
    return features, skipped


def _collapse_bands(charged: list[dict]) -> list[str]:
    lines = []
    run = None
    for band in charged:
        rate = band["base_rate"]
        start, end = band.get("start"), band.get("end")
        if run is not None and rate == run[2] and start is not None and start == run[1] and end is not None:
            run[1] = end
            continue
        if run is not None:
            lines.append(f"{run[0]} - {run[1]}  ${run[2]:.2f}")
        if start is not None and end is not None:
            run = [start, end, rate]
        else:
            run = None
            lines.append(f"{band.get('slot', '')}  ${rate:.2f}")
    if run is not None:
        lines.append(f"{run[0]} - {run[1]}  ${run[2]:.2f}")
    return lines


RATES_VALIDITY_WINDOW = "Effective 23 Nov - 31 Dec 2026"


def _multiplier_note(factor: float) -> str:
    if factor == 1.0:
        return "car base rate"
    return f"\u00d7{factor:g} of car base rate"


def base_rate_table(entry: dict, vehicle_class: str | None = None, factors: dict | None = None) -> str:
    charged = [b for b in entry.get("schedule", []) if (b.get("base_rate") or 0) > 0]
    key = factor = None
    if vehicle_class is not None:
        key = resolve_vehicle_class(vehicle_class)
        factor = vehicle_factor(key, factors)
        charged = [{**b, "base_rate": scaled_rate(b["base_rate"], factor)} for b in charged]
    if not charged:
        return f"No ERP charge at this gantry\n{RATES_VALIDITY_WINDOW}"
    day = entry.get("day_type") or "all days"
    if key is None:
        header = f"{day.capitalize()} · base rate per gantry (car)"
    else:
        header = f"{day.capitalize()} · {label_for(key)} rate per gantry ({_multiplier_note(factor)})"
    lines = [header, RATES_VALIDITY_WINDOW]
    lines.extend(_collapse_bands(charged))
    lines.append("free otherwise · no ERP on Sat, Sun & public holidays")
    return "\n".join(lines)


def features_from_joined(
    joined_path: Path,
    rates_path: Path,
    icon_scale: float | None = None,
    icon_anchor: tuple[int, int] | None = None,
    icon_override: Path | None = None,
    vehicle_class: str | None = None,
) -> tuple[list[Feature], list[dict]]:
    if icon_scale is None:
        icon_scale = DEFAULT_ICON_SCALE
    joined = json.loads(joined_path.read_text(encoding="utf-8"))
    rates_data = json.loads(rates_path.read_text(encoding="utf-8"))
    effective_date = joined["metadata"]["effective_date"]
    if rates_data.get("effective_date") != effective_date:
        raise SyncError(f"effective-date mismatch: joined={effective_date} rates={rates_data.get('effective_date')}")
    rates_by_id = {int(gid): entry for gid, entry in rates_data["gantries"].items()}
    factors = rates_data.get("vehicle_factors")
    class_key = resolve_vehicle_class(vehicle_class, factors) if vehicle_class is not None else None
    id_prefix = f"{slug_for(class_key)}-" if class_key is not None else ""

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
        if icon_override is not None:
            icon_file = icon_override.name
            icon_path = icon_override
        else:
            icon_file = DEFAULT_ICON_FILE
            icon_path = REPO_ROOT / DEFAULT_ICON_FILE
        if not icon_path.is_file():
            raise SyncError(f"icon missing from assets: {icon_file}")
        lon, lat = midpoint(line)
        features.append(
            Feature(
                id=f"{id_prefix}erp-gantry-{gid}",
                name=f"{gid} \u00b7 {row['location']}",
                description=base_rate_table(entry, vehicle_class, factors),
                point=(lon, lat),
                icon=IconSpec.from_png(icon_path.read_bytes(), icon_file, icon_scale, icon_anchor),
            )
        )
    return features, gaps


@dataclass
class LiveModel:
    http_status: int
    token_present: bool
    map_id_ok: bool
    proto: object
    errors: list[str]
    layers: dict[str, dict]

    @classmethod
    def from_read(cls, read: dict) -> LiveModel:
        raw_layers = read.get("layers", [])
        if not isinstance(raw_layers, list):
            raise SyncError(f"layers is not a list in editor model: {type(raw_layers).__name__}")
        layers: dict[str, dict] = {}
        for layer in raw_layers:
            if not isinstance(layer, dict):
                raise SyncError(f"layer record is not an object in editor model: {str(layer)[:80]}")
            layer_id = layer.get("id")
            if not isinstance(layer_id, str) or not layer_id:
                raise SyncError(f"layer record without an id in editor model: {str(layer)[:80]}")
            if layer_id in layers:
                raise SyncError(f"duplicate layer id in editor model: {layer_id}")
            layers[layer_id] = layer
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
    if type(target.get("marker_count")) is not int:
        errors.append(f"target layer marker count is not an integer: {target.get('marker_count')!r}")
    if target.get("style_ok") is False:
        errors.append("target layer style slot (6) is not a list")
    for marker in target.get("markers", []):
        if marker.get("slots") != 12:
            errors.append(f"target marker {marker.get('id')}: tuple has {marker.get('slots')} slots, expected 12")
    return errors


def id_owner_conflicts(model: LiveModel, layer_id: str, features: list[Feature]) -> list[str]:
    owners: dict[str, str] = {}
    for other_id, layer in model.layers.items():
        if other_id == layer_id:
            continue
        for feature_id in layer.get("ids", []):
            owners[feature_id] = other_id
    problems = []
    for feature in features:
        owner = owners.get(feature.id)
        if owner is not None:
            problems.append(
                f"feature id {feature.id!r} is already owned by layer {owner} - feature ids are unique map-wide "
                "so the add would be silently dropped; use --vehicle-class to namespace ids or clear the other layer"
            )
    return problems


def _feature_geo(feature: Feature):
    lon, lat = feature.point
    return ("point", [[r7(lat), r7(lon)]])


def _live_geo(marker: dict):
    geo = marker.get("geo")
    if not geo:
        return (None, None)
    return (geo.get("type"), geo.get("coords"))


def plan_diff(live_markers: dict, live_icons: dict, features: list[Feature]) -> SyncPlan:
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
    lon, lat = point
    return [[[r7(lat), r7(lon)]]]


def encode_add_feature(feature: Feature) -> list:
    marker = [None] * 12
    marker[0] = feature.id
    attributes = [
        _attribute(GEO_KEY, typed_value=_point_sP(feature.point)),
        _attribute(PLACE_REF_KEY),
        _attribute(META_KEY),
        _attribute(NAME_KEY, feature.name),
        _attribute(DESCRIPTION_KEY, feature.description),
    ]
    if feature.rate is not None:
        attributes.append(_attribute(RATE_KEY, feature.rate))
    marker[11] = attributes
    return marker


def encode_update_feature(feature: Feature, changes: dict) -> list:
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
    tp = [icon.b64, icon.scale]
    vp = [tp, list(icon.anchor)] if icon.anchor is not None else [tp]
    xp = [2, None, vp]
    yp = [xp]
    am = [yp]
    dm = [am]
    om = [feature_id, dm]
    mm = [layer_id, None, None, om]
    return [map_id] + [None] * 28 + [mm]


def encode_request(map_id: str, protocol_version, lvs: list) -> list:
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
    xu = [None, [encode_add_feature(f) for f in features], None, layer_id]
    return [map_id, xu]


def lv_updatefeatures(map_id: str, layer_id: str, updates: list[tuple[Feature, dict]]) -> list:
    iv = [None, [encode_update_feature(f, c) for f, c in updates], None, layer_id]
    return [map_id, None, None, None, iv]


def lv_deletefeatures(map_id: str, layer_id: str, ids: list[str]) -> list:
    gt = [None, ids, layer_id]
    return [map_id, None, gt]


def lv_addlayer(map_id: str, kind: int = 1) -> list:
    ku = [None, kind]
    return [map_id] + [None] * 8 + [ku]


def lv_deletelayer(map_id: str, layer_id: str) -> list:
    eu = [layer_id]
    return [map_id] + [None] * 9 + [eu]


def lv_updatelayer(map_id: str, layer_id: str, name: str) -> list:
    jv = [layer_id, name]
    return [map_id] + [None] * 10 + [jv]


@dataclass(frozen=True)
class Batch:
    op: str
    items: list


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def build_batches(plan: SyncPlan, max_batch: int = DEFAULT_BATCH_SIZE) -> list[Batch]:
    if max_batch < 1 or max_batch > DEFAULT_BATCH_SIZE:
        raise SyncError(f"batch size must be 1..{DEFAULT_BATCH_SIZE}")
    ops = {"delete": plan.deletes, "add": plan.adds, "update": plan.updates, "style": plan.styles}
    add_ids = {feature.id for feature in plan.adds}
    migration = bool(plan.deletes) and bool(plan.adds) and not (add_ids & set(plan.deletes))
    order = ["add", "update", "style", "delete"] if migration else ["delete", "add", "update", "style"]
    batches = []
    for op in order:
        for chunk in _chunks(ops[op], max_batch):
            batches.append(Batch(op, list(chunk)))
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
    else:
        raise SyncError(f"unknown batch op {batch.op!r}")
    return encode_request(map_id, protocol_version, lvs)


def _icon_matches(live: dict | None, sha, anchor, scale) -> bool:
    if live is None:
        return False
    if live.get("sha") != sha:
        return False
    if tuple(live.get("anchor") or ()) != tuple(anchor or ()):
        return False
    live_scale = live.get("scale")
    if scale is None:
        return live_scale is None
    if type(live_scale) not in (int, float):
        return False
    return abs(float(live_scale) - scale) <= 1e-9


def _addlayer_landed(pre_ids: set):
    def addlayer_landed(after: LiveModel):
        current = set(after.layers)
        if current == pre_ids:
            return False
        new_ids = current - pre_ids
        if len(new_ids) != 1:
            return None
        new_count = after.layers[next(iter(new_ids))].get("marker_count")
        if type(new_count) is not int or new_count != 0:
            return None
        return True

    return addlayer_landed


def _icon_pin(live_icon: dict | None) -> dict:
    if live_icon is None:
        return {"sha": None, "anchor": None, "scale": None}
    return {"sha": live_icon.get("sha"), "anchor": live_icon.get("anchor"), "scale": live_icon.get("scale")}


def _marker_content_matches(marker: dict, feature: Feature) -> bool:
    if marker.get("name") != feature.name or marker.get("description") != feature.description:
        return False
    if feature.rate is not None and marker.get("rate") != feature.rate:
        return False
    return _live_geo(marker) == _feature_geo(feature)


def _batch_landed(batch: Batch, layer_id: str, expected_ids: set, pre_icons: dict | None = None):
    if batch.op == "add":
        new_features = {feature.id: feature for feature in batch.items}

        def add_landed(after: LiveModel):
            markers = {m["id"]: m for m in (after.target(layer_id) or {}).get("markers", [])}
            if set(markers) == set(expected_ids) | set(new_features):
                for fid, feature in new_features.items():
                    if not _marker_content_matches(markers[fid], feature):
                        return None
                return True
            if set(markers) == set(expected_ids):
                return False
            return None

        return add_landed
    if batch.op == "delete":
        gone = set(batch.items)

        def delete_landed(after: LiveModel):
            markers = {m["id"] for m in (after.target(layer_id) or {}).get("markers", [])}
            if set(markers) == set(expected_ids) - gone:
                return True
            if set(markers) == set(expected_ids):
                return False
            return None

        return delete_landed
    if batch.op == "update":

        def values_landed(after: LiveModel):
            markers = {m["id"]: m for m in (after.target(layer_id) or {}).get("markers", [])}
            if set(markers) != expected_ids:
                return None
            applied = pending = 0
            for feature, changes in batch.items:
                marker = markers.get(feature.id)
                if marker is None:
                    return None
                for attr, (old, new) in changes.items():
                    got = marker.get(attr)
                    if got == new:
                        applied += 1
                    elif got == old:
                        pending += 1
                    else:
                        return None
            total = sum(len(changes) for _feature, changes in batch.items)
            if applied == total:
                return True
            if pending == total:
                return False
            return None

        return values_landed
    if batch.op == "style":

        def styles_landed(after: LiveModel):
            target = after.target(layer_id) or {}
            if {m["id"] for m in target.get("markers", [])} != set(expected_ids):
                return None
            icons = target.get("icons", {})
            states = []
            for feature_id, icon in batch.items:
                live = icons.get(feature_id)
                before = (pre_icons or {}).get(feature_id)
                if _icon_matches(live, icon.sha256, icon.anchor, icon.scale):
                    states.append("intended")
                elif before is None:
                    states.append("pending" if live is None else "divergent")
                elif _icon_matches(live, before.get("sha"), before.get("anchor"), before.get("scale")):
                    states.append("pending")
                else:
                    states.append("divergent")
            if "divergent" in states:
                return None
            if all(state == "intended" for state in states):
                return True
            if all(state == "pending" for state in states):
                return False
            return None

        return styles_landed
    raise SyncError(f"unknown batch op {batch.op!r}")


def parse_mutate_ack(body: str) -> tuple[bool, str]:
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


def parse_addlayer_ack(body: str) -> tuple[bool, str, str]:
    text = body.strip()
    if text.startswith(")]}'"):
        text = text[4:]
    try:
        data = json.loads(text)
        node = data[0][0]
        if not (isinstance(node, list) and len(node) > 1 and node[0] == "mp.m"):
            return False, "", f"unexpected ack shape: {body[:160]}"
        if node[1] != 0:
            return False, "", f"addlayer rejected, mp.m status {node[1]}"
        inner = node[3][0]
        if not (isinstance(inner, list) and inner and inner[0] == "mp.s"):
            return False, "", f"unexpected ack shape: {body[:160]}"
        if inner[1] != 0:
            return False, "", f"addlayer inner status {inner[1]}"
        layer = inner[6][0]
        if not (isinstance(layer, list) and layer and isinstance(layer[0], str) and layer[0]):
            return False, "", f"no new-layer id in ack: {body[:160]}"
        if not ID_RE.fullmatch(layer[0]):
            return False, "", f"new-layer id is not a bare id token: {layer[0]!r}"
        return True, layer[0], f"created layer {layer[0]}"
    except (IndexError, KeyError, TypeError, ValueError) as error:
        return False, "", f"ack shape unexpected ({error}): {body[:160]}"


def verify_readback(
    model: LiveModel, layer_id: str, batch: Batch, expected_ids: set, protect_counts: dict
) -> list[str]:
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


READ_JS = r"""
(async () => {
  const MID = __MAP_ID__, TARGET = __TARGET__;
  const GEO_KEY = "strgeo:Z21lX2dlb21ldHJ5Xw==";
  const NAME_KEY = "str:bmFtZQ==", DESC_KEY = "str:ZGVzY3JpcHRpb24=", RATE_KEY = "str:Y3VycmVudF9yYXRl";
  const errors = [];
  const out = { httpStatus: 0, tokenPresent: false, tokenLen: 0, mapIdOk: false, proto: null, layers: [], errors };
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
  const protoMeta = Array.isArray(meta && meta[5]) && Number.isInteger(meta[5][6]) ? meta[5][6] : null;
  if (protoMeta === null) out.errors.push("no protocol version in page data");
  out.proto = protoMeta;
  if (!Array.isArray(layers)) { out.errors.push("layers is not a list"); return JSON.stringify(out); }
  const v6 = (st) => ((st && st[16]) || []).find((x) => Array.isArray(x) && x[0] === 6);
  const r7 = (x) => Math.round(x * 1e7) / 1e7;
  const hex = (buf) => Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("");
  for (const layer of layers) {
    const mk17 = Array.isArray(layer[17]) ? layer[17] : [];
    let marker_count = 0;
    if (Array.isArray(layer[17])) {
      marker_count = layer[17].length;
    } else if (layer[17] !== null && layer[17] !== undefined) {
      errors.push("layer " + layer[0] + ": marker slot (17) is not a list");
      marker_count = null;
    }
    const rec = {
      id: layer[0], name: layer[1], marker_count: marker_count,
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
      for (let i = 0; i < mk17.length; i++) {
        const mk = mk17[i];
        const mid = Array.isArray(mk) ? mk[0] : undefined;
        if (typeof mid !== "string" || !mid) {
          errors.push("target layer marker " + i + " has no id");
          continue;
        }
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
          id: mid, slots: mk.length,
          name: attrs[NAME_KEY] ? attrs[NAME_KEY][4] : null,
          description: attrs[DESC_KEY] ? attrs[DESC_KEY][4] : null,
          rate: attrs[RATE_KEY] ? attrs[RATE_KEY][4] : null,
          geo,
        });
      }
    } else {
      rec.ids = [];
      for (let i = 0; i < mk17.length; i++) {
        const mk = mk17[i];
        const mid = Array.isArray(mk) ? mk[0] : undefined;
        if (typeof mid === "string" && mid) { rec.ids.push(mid); }
        else { errors.push("layer " + layer[0] + ": marker " + i + " has no id"); }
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
  const EXPECT_NAMES = __EXPECT_NAMES__, EXPECT_INVENTORY = __EXPECT_INVENTORY__;
  const EXPECT_ATTRS = __EXPECT_ATTRS__, EXPECT_PRE_COUNTS = __EXPECT_PRE_COUNTS__;
  const EXPECT_ICONS = __EXPECT_ICONS__, EXPECT_MARKER_IDS = __EXPECT_MARKER_IDS__;
  let resp;
  try {
    resp = await fetch("/maps/d/u/0/edit?mid=" + encodeURIComponent(MID), { credentials: "include" });
  } catch (e) {
    return JSON.stringify({ aborted: "fetch failed: " + String(e) });
  }
  if (resp.status !== 200) {
    return JSON.stringify({ aborted: "editor page returned HTTP " + resp.status, pageStatus: resp.status });
  }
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
  const proto = Array.isArray(meta[5]) && Number.isInteger(meta[5][6]) ? meta[5][6] : null;
  if (proto === null) return JSON.stringify({ aborted: "no protocol version in page data" });
  if (proto !== WIRE[2]) {
    return JSON.stringify({ aborted: "protocol version drifted since canary: " + proto + " != " + WIRE[2] });
  }
  if (!Array.isArray(layers)) return JSON.stringify({ aborted: "layers is not a list" });
  const slotCount = (layer) => {
    const slot = layer[17];
    if (Array.isArray(slot)) return slot.length;
    if (slot === null || slot === undefined) return 0;
    return null;
  };
  const markersHaveIds = (layer) => {
    const slot = layer[17];
    if (!Array.isArray(slot)) return true;
    for (const mk of slot) {
      const mid = Array.isArray(mk) ? mk[0] : undefined;
      if (typeof mid !== "string" || !mid) return false;
    }
    return true;
  };
  const hexOf = (buf) => Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("");
  const attrPinsHold = (tl) => {
    for (const fid of Object.keys(EXPECT_ATTRS || {})) {
      const pmk = (tl[17] || []).find((m) => Array.isArray(m) && m[0] === fid);
      if (!pmk) return "pinned marker missing: " + fid;
      const pattrs = Array.isArray(pmk[11]) ? pmk[11] : [];
      for (const pin of EXPECT_ATTRS[fid]) {
        const pa = pattrs.find((x) => Array.isArray(x) && x[9] === pin[0]);
        const val = pa && pa[4] !== undefined ? pa[4] : null;
        if (val !== pin[1]) return "pinned attribute drifted: " + pin[0] + " on " + fid;
      }
    }
    return null;
  };
  const iconPinsHold = async (tl) => {
    const st = tl[6];
    const v = ((st && st[16]) || []).find((x) => Array.isArray(x) && x[0] === 6);
    const kk = v ? v[17] : undefined;
    const entries = kk && Array.isArray(kk[1]) ? kk[1] : [];
    for (const fid of Object.keys(EXPECT_ICONS || {})) {
      const want = EXPECT_ICONS[fid];
      const entry = entries.find((e) => Array.isArray(e) && e[0] === fid);
      const raw = entry ? entry[1] || [] : [];
      let haveSha = null;
      let haveAnchor = null;
      let haveScale = null;
      if (typeof raw[9] === "string" && raw[9].length > 0) {
        haveSha = hexOf(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(raw[9])));
        haveAnchor = raw[10] === undefined ? null : raw[10];
        haveScale = raw[11] === undefined ? null : raw[11];
      }
      const wantAnchor = want.anchor === undefined ? null : want.anchor;
      const wantScale = want.scale === undefined ? null : want.scale;
      if (
        haveSha !== want.sha ||
        JSON.stringify(haveAnchor) !== JSON.stringify(wantAnchor) ||
        haveScale !== wantScale
      ) {
        return "pinned icon drifted: " + fid;
      }
    }
    return null;
  };
  const markerIdsHold = (tl) => {
    const haveIds = (tl[17] || []).map((m) => (Array.isArray(m) ? m[0] : undefined));
    const wantIds = (EXPECT_MARKER_IDS || []).slice().sort();
    const haveSorted = haveIds.slice().sort();
    return haveIds.length === wantIds.length && !haveSorted.some((id, i) => id !== wantIds[i]);
  };
  if (TARGET != null) {
    const tl = layers.find((l) => l[0] === TARGET);
    if (!tl) return JSON.stringify({ aborted: "target layer missing" });
    const targetCount = slotCount(tl);
    if (targetCount === null) return JSON.stringify({ aborted: "target marker slot (17) is not a list" });
    if (targetCount !== EXPECT_TARGET) {
      return JSON.stringify({
        aborted: "target marker count drifted: " + targetCount + " != " + EXPECT_TARGET,
      });
    }
    if (!markersHaveIds(tl)) return JSON.stringify({ aborted: "marker without id: target layer" });
    const attrErr = attrPinsHold(tl);
    if (attrErr) return JSON.stringify({ aborted: attrErr });
    if (EXPECT_ICONS != null) {
      const iconErr = await iconPinsHold(tl);
      if (iconErr) return JSON.stringify({ aborted: iconErr });
    }
    if (EXPECT_MARKER_IDS != null && !markerIdsHold(tl)) {
      return JSON.stringify({ aborted: "target marker id set drifted" });
    }
  }
  for (const pid of Object.keys(EXPECT_PROTECTED)) {
    const pl = layers.find((l) => l[0] === pid);
    if (!pl) return JSON.stringify({ aborted: "protected layer missing: " + pid });
    const protectedCount = slotCount(pl);
    if (protectedCount === null) {
      return JSON.stringify({ aborted: "protected marker slot (17) is not a list: " + pid });
    }
    if (protectedCount !== EXPECT_PROTECTED[pid]) {
      return JSON.stringify({
        aborted: "protected layer drifted: " + pid + " " + protectedCount + " != " + EXPECT_PROTECTED[pid],
      });
    }
    if (!markersHaveIds(pl)) return JSON.stringify({ aborted: "marker without id: " + pid });
  }
  for (const nid of Object.keys(EXPECT_NAMES || {})) {
    const nl = layers.find((l) => l[0] === nid);
    if (!nl) return JSON.stringify({ aborted: "expected layer missing: " + nid });
    if (nl[1] !== EXPECT_NAMES[nid]) {
      return JSON.stringify({
        aborted: "layer renamed: " + nid + " " + JSON.stringify(nl[1]) + " != " + JSON.stringify(EXPECT_NAMES[nid]),
      });
    }
  }
  if (EXPECT_INVENTORY != null) {
    const have = layers.map((l) => l[0]).sort();
    const want = EXPECT_INVENTORY.slice().sort();
    if (have.length !== want.length || have.some((id, i) => id !== want[i])) {
      return JSON.stringify({
        aborted: "layer inventory drifted: " + JSON.stringify(have) + " != " + JSON.stringify(want),
      });
    }
  }
  for (const lid of Object.keys(EXPECT_PRE_COUNTS || {})) {
    const cl = layers.find((l) => l[0] === lid);
    if (!cl) return JSON.stringify({ aborted: "pre-count layer missing: " + lid });
    const cc = slotCount(cl);
    if (cc === null) return JSON.stringify({ aborted: "pre-count marker slot (17) is not a list: " + lid });
    if (cc !== EXPECT_PRE_COUNTS[lid]) {
      return JSON.stringify({ aborted: "pre-count drifted: " + lid + " " + cc + " != " + EXPECT_PRE_COUNTS[lid] });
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
  } catch (e) {}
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

    def read_model(self, target_layer: str | None) -> LiveModel:
        js = self._fill(READ_JS, map_id=self.map_id, target=target_layer)
        return LiveModel.from_read(self._run(js))

    def write(
        self,
        wire: list,
        target_layer: str | None,
        expect_target: int,
        expect_protected: dict,
        landed: Callable[[LiveModel], bool | None] | None = None,
        expect_names: dict | None = None,
        expect_inventory: list | None = None,
        expect_attrs: dict | None = None,
        expect_icons: dict | None = None,
        expect_marker_ids: list | None = None,
        post_names: dict | None = None,
        post_inventory: list | None = None,
        expect_pre_counts: dict | None = None,
    ) -> dict:
        js = self._fill(
            WRITE_JS,
            wire=wire,
            map_id=self.map_id,
            target=target_layer,
            expect_target=expect_target,
            expect_protected=expect_protected,
            expect_names=expect_names,
            expect_inventory=expect_inventory,
            expect_attrs=expect_attrs,
            expect_icons=expect_icons,
            expect_marker_ids=expect_marker_ids,
            expect_pre_counts=expect_pre_counts,
        )
        delay = WRITE_RETRY_BASE_DELAY
        for attempt in range(WRITE_MAX_RETRIES + 1):
            result = self._run(js)
            aborted = result.get("aborted")
            if aborted:
                if result.get("pageStatus") == 429 and attempt < WRITE_MAX_RETRIES:
                    time.sleep(delay)
                    delay = min(delay * 2, WRITE_RETRY_MAX_DELAY)
                    continue
                raise SyncError(f"write gate aborted before POST: {aborted}")
            if result.get("httpStatus") == 429:
                if landed is None:
                    raise SyncError(
                        "write POST returned HTTP 429; a mutation with no reconciliation predicate cannot be "
                        "replayed safely - inspect the map in plan mode before retrying"
                    )
                if target_layer is not None:
                    state = self._reconcile_landed(
                        landed,
                        expect_protected,
                        target_layer,
                        expect_inventory,
                        expect_names,
                        expect_inventory,
                        expect_names,
                    )
                else:
                    state = self._reconcile_landed(
                        landed,
                        expect_protected,
                        target_layer,
                        expect_inventory,
                        expect_names,
                        post_inventory,
                        post_names,
                        expect_pre_counts,
                    )
                if state is True:
                    return {"aborted": None, "httpStatus": 200, "bytes": 0, "body": "", "reconciled": True}
                if state is False:
                    if attempt < WRITE_MAX_RETRIES:
                        time.sleep(delay)
                        delay = min(delay * 2, WRITE_RETRY_MAX_DELAY)
                        continue
                    raise SyncError(
                        f"write POST kept returning HTTP 429 and readback confirmed it never landed "
                        f"after {WRITE_MAX_RETRIES + 1} attempts"
                    )
                raise SyncError(
                    "write POST returned HTTP 429 and readback could not confirm whether it landed; "
                    "inspect the map in plan mode before retrying"
                )
            return result

    def _reconcile_landed(
        self,
        landed: Callable[[LiveModel], bool | None],
        expect_protected: dict,
        target_layer: str | None,
        pre_inventory: list | None = None,
        pre_names: dict | None = None,
        post_inventory: list | None = None,
        post_names: dict | None = None,
        pre_counts: dict | None = None,
    ):
        try:
            after = self.read_model(target_layer)
        except SyncError:
            return None
        try:
            _require_model(after)
        except SyncError:
            return None
        if target_layer is not None and after.target(target_layer) is None:
            return None
        for layer_id, count in expect_protected.items():
            layer = after.layers.get(layer_id)
            if layer is None or layer.get("marker_count") != count:
                return None
        state = landed(after)
        if state is None:
            return None
        inventory, names = (post_inventory, post_names) if state else (pre_inventory, pre_names)
        if inventory is not None and _verify_inventory(after, set(inventory), "during reconciliation"):
            return None
        if names is not None:
            for layer_id, name in names.items():
                layer = after.layers.get(layer_id)
                if layer is None or layer.get("name") != name:
                    return None
        if not state and pre_counts is not None:
            for layer_id, count in pre_counts.items():
                layer = after.layers.get(layer_id)
                if layer is None or layer.get("marker_count") != count:
                    return None
        return bool(state)

    def write_layer(
        self,
        wire: list,
        expect_protected: dict,
        landed: Callable[[LiveModel], bool | None] | None = None,
        expect_names: dict | None = None,
        expect_inventory: list | None = None,
        post_names: dict | None = None,
        post_inventory: list | None = None,
        expect_pre_counts: dict | None = None,
    ) -> dict:
        return self.write(
            wire,
            None,
            None,
            expect_protected,
            landed=landed,
            expect_names=expect_names,
            expect_inventory=expect_inventory,
            post_names=post_names,
            post_inventory=post_inventory,
            expect_pre_counts=expect_pre_counts,
        )

    def export(self) -> dict:
        return self._run(self._fill(EXPORT_JS, map_id=self.map_id))


BASE_LAYER_PREFIX = "All ERP gantries"


def _require_model(model: LiveModel) -> None:
    if model.http_status != 200 or not model.map_id_ok:
        raise SyncError(f"editor model read failed (HTTP {model.http_status}, map_id_ok={model.map_id_ok})")
    if not model.token_present:
        raise SyncError("editor model read failed: no xsrf token on the editor page")
    if model.errors:
        raise SyncError("editor model read failed: " + "; ".join(model.errors))
    proto = model.proto
    if isinstance(proto, bool) or not isinstance(proto, int) or proto < 1:
        raise SyncError(f"editor model read failed: protocol version is not a positive integer: {proto!r}")
    if not model.layers:
        raise SyncError("editor model read failed: map has no layers")


def find_layers_by_name(model: LiveModel, name: str) -> list[str]:
    return [layer_id for layer_id, layer in model.layers.items() if layer.get("name") == name]


def find_layer_by_name(model: LiveModel, name: str) -> str | None:
    matches = find_layers_by_name(model, name)
    if not matches:
        return None
    if len(matches) > 1:
        raise SyncError(
            f"ambiguous layer name {name!r}: matches {', '.join(sorted(matches))} - pass an explicit layer id"
        )
    return matches[0]


def find_base_layers(model: LiveModel, prefix: str = BASE_LAYER_PREFIX) -> list[str]:
    return [layer_id for layer_id, layer in model.layers.items() if (layer.get("name") or "").startswith(prefix)]


def find_base_layer(model: LiveModel, prefix: str = BASE_LAYER_PREFIX) -> str | None:
    matches = find_base_layers(model, prefix)
    if not matches:
        return None
    if len(matches) > 1:
        raise SyncError(f"ambiguous base layer for prefix {prefix!r}: matches {', '.join(sorted(matches))}")
    return matches[0]


def _protected_snapshot(model: LiveModel, exclude: set | None = None) -> dict:
    exclude = exclude or set()
    return {lid: layer.get("marker_count") for lid, layer in model.layers.items() if lid not in exclude}


def _verify_unchanged(model: LiveModel, protect: dict, when: str) -> list[str]:
    problems = []
    for layer_id, count in protect.items():
        layer = model.layers.get(layer_id)
        if layer is None:
            problems.append(f"protected layer {layer_id} vanished {when}")
        elif layer.get("marker_count") != count:
            problems.append(f"protected layer {layer_id} drifted {when}: {layer.get('marker_count')} != {count}")
    return problems


def _verify_inventory(model: LiveModel, expected_ids: set, when: str) -> list[str]:
    actual = set(model.layers)
    if actual == expected_ids:
        return []
    return [
        f"layer inventory drifted {when}: extra={sorted(actual - expected_ids)} missing={sorted(expected_ids - actual)}"
    ]


def _verify_retained_names(model: LiveModel, expected_names: dict, when: str) -> list[str]:
    problems = []
    for layer_id, name in expected_names.items():
        layer = model.layers.get(layer_id)
        if layer is not None and layer.get("name") != name:
            problems.append(f"layer {layer_id} renamed {when}: {layer.get('name')!r} != {name!r}")
    return problems


def ensure_layer(transport: BrowserTransport, map_id: str, class_key: str, apply: bool) -> tuple[str | None, str]:
    name = layer_name(class_key)
    model = transport.read_model(None)
    _require_model(model)
    existing = find_layer_by_name(model, name)
    if existing is not None:
        return existing, f"layer {name!r} already exists ({existing})"
    if not apply:
        return None, f"layer {name!r} is absent - apply will create and name it"
    proto = model.proto
    protect = _protected_snapshot(model)
    pre_ids = set(model.layers)
    pre_names = {lid: layer.get("name") for lid, layer in model.layers.items()}
    add = transport.write_layer(
        encode_request(map_id, proto, [lv_addlayer(map_id, 1)]),
        protect,
        landed=_addlayer_landed(pre_ids),
        expect_names=pre_names,
        expect_inventory=sorted(pre_ids),
        post_names=pre_names,
    )
    ok, ack_id, detail = parse_addlayer_ack(add.get("body", ""))
    after_add = transport.read_model(None)
    _require_model(after_add)
    new_ids = sorted(set(after_add.layers) - pre_ids)
    if add.get("reconciled"):
        raise SyncError(
            f"addlayer POST returned 429 and readback shows new layer(s) {new_ids or 'none'}; no ack can attribute "
            "them to this request - inspect the map before retrying (unattributed layers are never adopted)"
        )
    problems = _verify_unchanged(after_add, protect, f"after addlayer for {name!r}")
    problems.extend(_verify_retained_names(after_add, pre_names, f"after addlayer for {name!r}"))
    if not ok:
        message = f"addlayer ack not ok: {detail} (readback new layer(s): {new_ids or 'none'})"
        if new_ids:
            message += "; unattributed layer(s) may be orphaned on the map - inspect before retrying"
        problems.append(message)
    if len(new_ids) != 1:
        problems.append(f"expected exactly one new layer after addlayer, readback shows {new_ids or 'none'}")
    if ok and ack_id not in new_ids:
        problems.append(f"addlayer ack id {ack_id!r} != readback new layer(s) {new_ids or 'none'}")
    new_count = after_add.layers[new_ids[0]].get("marker_count") if len(new_ids) == 1 else None
    if type(new_count) is not int or new_count != 0:
        problems.append(f"new layer for {name!r} has marker count {new_count!r}, expected integer 0")
    if problems:
        raise SyncError(f"creating layer {name!r} failed: " + "; ".join(problems))
    new_id = new_ids[0]

    def rename_landed(after: LiveModel, lid: str = new_id, want: str = name) -> bool | None:
        layer = after.layers.get(lid)
        if layer is None:
            return None
        return layer.get("name") == want

    protect_renamed = dict(protect)
    protect_renamed[new_id] = 0
    observed_name = (after_add.layers.get(new_id) or {}).get("name")
    try:
        rename = transport.write_layer(
            encode_request(map_id, proto, [lv_updatelayer(map_id, new_id, name)]),
            protect_renamed,
            landed=rename_landed,
            expect_names={**pre_names, new_id: observed_name},
            expect_inventory=sorted(pre_ids | {new_id}),
            post_inventory=sorted(pre_ids | {new_id}),
            post_names={**pre_names, new_id: name},
        )
    except SyncError as error:
        raise SyncError(
            f"naming layer {name!r} failed: {error}; new layer {new_id} may be orphaned on the map - "
            "inspect before retrying"
        ) from error
    ok2, detail2 = parse_mutate_ack(rename.get("body", ""))
    after_rename = transport.read_model(None)
    _require_model(after_rename)
    problems = _verify_unchanged(after_rename, protect_renamed, f"after renaming new layer {new_id}")
    problems.extend(_verify_retained_names(after_rename, pre_names, f"after renaming new layer {new_id}"))
    problems.extend(_verify_inventory(after_rename, pre_ids | {new_id}, f"after renaming new layer {new_id}"))
    if not ok2 and not rename.get("reconciled"):
        problems.append(f"rename ack not ok: {detail2}")
    renamed = (after_rename.layers.get(new_id) or {}).get("name")
    if renamed != name:
        problems.append(f"rename readback: layer {new_id} name {renamed!r} != {name!r} (orphan layer left on the map)")
    if problems:
        raise SyncError(f"naming layer {name!r} failed: " + "; ".join(problems))
    return new_id, f"created and named layer {name!r} ({new_id})"


def _class_layer_gate(model: LiveModel) -> list[str]:
    problems = []
    for key in vehicle_class_names():
        nm = layer_name(key)
        try:
            layer_id = find_layer_by_name(model, nm)
        except SyncError as error:
            problems.append(str(error))
            continue
        if layer_id is None:
            problems.append(f"class layer {nm!r} is missing")
        elif not (model.layers[layer_id].get("marker_count") or 0) > 0:
            problems.append(f"class layer {nm!r} ({layer_id}) has no markers - sync it before retiring the base")
    return problems


def retire_base(
    transport: BrowserTransport,
    map_id: str,
    apply: bool,
    prefix: str = BASE_LAYER_PREFIX,
    expect_base_id: str | None = None,
) -> tuple[str | None, str]:
    model = transport.read_model(None)
    _require_model(model)
    base_id = find_base_layer(model, prefix)
    if expect_base_id is not None and base_id != expect_base_id:
        raise SyncError(f"base layer changed between reads: gated {expect_base_id!r}, fresh read resolves {base_id!r}")
    if base_id is None:
        return None, f"no base layer matching {prefix!r} to retire"
    base_name = model.layers[base_id].get("name")
    if not apply:
        return base_id, f"would retire base layer {base_name!r} ({base_id})"
    gate = _class_layer_gate(model)
    if gate:
        raise SyncError("retirement gate closed: " + "; ".join(gate))
    protect = _protected_snapshot(model, exclude={base_id})
    wire = encode_request(map_id, model.proto, [lv_deletelayer(map_id, base_id)])
    expect_names = {lid: layer.get("name") for lid, layer in model.layers.items()}
    result = transport.write_layer(
        wire,
        protect,
        landed=lambda after, lid=base_id: lid not in after.layers,
        expect_names=expect_names,
        expect_inventory=sorted(model.layers),
        post_inventory=sorted(set(model.layers) - {base_id}),
        post_names={lid: layer.get("name") for lid, layer in model.layers.items() if lid != base_id},
        expect_pre_counts={base_id: model.layers[base_id].get("marker_count")},
    )
    ok, detail = parse_mutate_ack(result.get("body", ""))
    if not ok and not result.get("reconciled"):
        raise SyncError(f"retiring base layer {base_name!r} failed: {detail}")
    after = transport.read_model(None)
    _require_model(after)
    problems = []
    if base_id in after.layers:
        problems.append(f"base layer {base_name!r} ({base_id}) still present after the delete")
    problems.extend(_verify_unchanged(after, protect, "after retiring the base layer"))
    retained_names = {lid: layer.get("name") for lid, layer in model.layers.items() if lid != base_id}
    problems.extend(_verify_inventory(after, set(model.layers) - {base_id}, "after retiring the base layer"))
    problems.extend(_verify_retained_names(after, retained_names, "after retiring the base layer"))
    if problems:
        raise SyncError("retire readback failed: " + "; ".join(problems))
    return base_id, f"retired base layer {base_name!r} ({base_id})"


def run_retire_base(args, transport: BrowserTransport) -> int:
    model = transport.read_model(None)
    _require_model(model)
    class_names = [layer_name(key) for key in vehicle_class_names()]
    found = {nm: find_layer_by_name(model, nm) for nm in class_names}
    for nm in class_names:
        layer_id = found[nm]
        if layer_id is None:
            print(f"  class layer {nm!r}: MISSING")
        else:
            count = model.layers[layer_id].get("marker_count") or 0
            print(f"  class layer {nm!r}: {'present' if count > 0 else 'EMPTY'} ({count} markers)")
    base_id = find_base_layer(model)
    if base_id is None:
        print(f"base layer: none matching {BASE_LAYER_PREFIX!r} - nothing to retire")
        return 0
    base = model.layers[base_id]
    print(f"base layer: {base.get('name')!r} ({base_id}, {base.get('marker_count')} markers)")
    unmet = [nm for nm, lid in found.items() if lid is None or not (model.layers[lid].get("marker_count") or 0) > 0]
    if unmet:
        print(
            f"gate: the base stays until every class layer exists and has markers (unmet: {', '.join(unmet)})",
            file=sys.stderr,
        )
        return 1
    if args.mode != "apply":
        print("plan: apply will delete the base layer (irreversible); nothing written")
        return 0
    deleted_id, note = retire_base(transport, args.map_id, apply=True, expect_base_id=base_id)
    print(note)
    after = transport.read_model(None)
    _require_model(after)
    problems = []
    if deleted_id in after.layers:
        problems.append(f"base layer {deleted_id} still present after the delete")
    for lid, layer in model.layers.items():
        if lid == deleted_id:
            continue
        kept = after.layers.get(lid)
        if kept is None:
            problems.append(f"layer {lid} vanished")
        elif kept.get("marker_count") != layer.get("marker_count"):
            problems.append(
                f"layer {lid} marker count drifted {layer.get('marker_count')} -> {kept.get('marker_count')}"
            )
    if problems:
        for problem in problems:
            print(f"readback: FAIL - {problem}", file=sys.stderr)
        return 1
    print(f"readback: base gone, {len(model.layers) - 1} other layer(s) unchanged")
    return 0


def delete_layers(transport: BrowserTransport, map_id: str, targets: list[str], apply: bool) -> tuple[list, list]:
    model = transport.read_model(None)
    _require_model(model)
    resolved = []
    not_found = []
    for target in targets:
        name_matches = find_layers_by_name(model, target)
        if len(name_matches) > 1:
            raise SyncError(
                f"ambiguous layer name {target!r}: matches {', '.join(sorted(name_matches))} - pass explicit layer ids"
            )
        candidates = set(name_matches)
        if target in model.layers:
            candidates.add(target)
        if len(candidates) > 1:
            raise SyncError(
                f"target {target!r} is ambiguous: it matches both a layer id and a different layer's name "
                f"({', '.join(sorted(candidates))}) - pass explicit layer ids"
            )
        if not candidates:
            not_found.append(target)
        else:
            layer_id = next(iter(candidates))
            resolved.append((model.layers[layer_id].get("name"), layer_id))
    if not apply:
        return resolved, not_found
    for name, layer_id in resolved:
        current = transport.read_model(None)
        _require_model(current)
        if layer_id not in current.layers:
            continue
        protect = _protected_snapshot(current, exclude={layer_id})
        wire = encode_request(map_id, current.proto, [lv_deletelayer(map_id, layer_id)])
        result = transport.write_layer(
            wire,
            protect,
            landed=lambda after, lid=layer_id: lid not in after.layers,
            expect_names={lid: layer.get("name") for lid, layer in current.layers.items()},
            expect_inventory=sorted(current.layers),
            post_inventory=sorted(set(current.layers) - {layer_id}),
            post_names={lid: layer.get("name") for lid, layer in current.layers.items() if lid != layer_id},
            expect_pre_counts={layer_id: current.layers[layer_id].get("marker_count")},
        )
        ok, detail = parse_mutate_ack(result.get("body", ""))
        if not ok and not result.get("reconciled"):
            raise SyncError(f"deleting layer {name!r} ({layer_id}) failed: {detail}")
        after = transport.read_model(None)
        _require_model(after)
        when = f"after deleting {name!r} ({layer_id})"
        problems = []
        if layer_id in after.layers:
            problems.append(f"layer {name!r} ({layer_id}) still present after delete")
        problems.extend(_verify_unchanged(after, protect, when))
        retained_names = {lid: layer.get("name") for lid, layer in current.layers.items() if lid != layer_id}
        problems.extend(_verify_inventory(after, set(current.layers) - {layer_id}, when))
        problems.extend(_verify_retained_names(after, retained_names, when))
        if problems:
            raise SyncError("delete readback failed: " + "; ".join(problems))
    return resolved, not_found


def run_delete_layers(args, transport: BrowserTransport) -> int:
    resolved, not_found = delete_layers(transport, args.map_id, args.delete_layer, apply=(args.mode == "apply"))
    for name, layer_id in resolved:
        action = "deleted" if args.mode == "apply" else "would delete"
        print(f"  layer {name!r} ({layer_id}): {action}")
    for target in not_found:
        print(f"  layer {target!r}: not found on the map (already gone?)", file=sys.stderr)
    if args.mode != "apply":
        print("plan: apply will delete the listed layer(s); nothing written")
        return 0
    if not_found:
        print(f"{len(not_found)} requested layer(s) were not found: {', '.join(not_found)}", file=sys.stderr)
        return 1
    if not resolved:
        print("nothing to delete")
        return 0
    print(f"deleted {len(resolved)} layer(s); readback verified every other layer unchanged after each delete")
    return 0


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
    lon, lat = feature.point
    icon = f" icon {Path(feature.icon.source).name}" if feature.icon else ""
    return f"{feature.id}  {feature.name!r}  point ({lon:.6f},{lat:.6f}){icon}"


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
    protect_ids = sorted(set(model.layers) - {args.layer})
    checked_ids = sorted(set(protect_ids) | set(args.protect))
    errors = canary_errors(model, args.map_id, args.layer, checked_ids)
    if errors:
        for error in errors:
            print(f"canary: FAIL - {error}", file=sys.stderr)
        return 1
    print(
        f"canary: PASS (proto={model.proto}, target={args.layer} "
        f"{model.target(args.layer)['marker_count']} markers, protected: "
        f"{_counts_label(_protected_counts(model, protect_ids))})"
    )

    live = model.target(args.layer)
    plan = plan_diff({m["id"]: m for m in live.get("markers", [])}, live.get("icons", {}), features)
    print_plan(plan)
    if not (plan.adds or plan.updates or plan.deletes or plan.styles):
        print("zero drift: layer already matches the spec")
        return 0

    conflicts = id_owner_conflicts(model, args.layer, plan.adds)
    if conflicts:
        for conflict in conflicts:
            print(f"preflight: FAIL - {conflict}", file=sys.stderr)
        return 1

    protect_counts = _protected_counts(model, protect_ids)
    expected_ids = {m["id"] for m in live.get("markers", [])}
    pre_names = {lid: layer.get("name") for lid, layer in model.layers.items()}

    pre_export = transport.export()
    print(
        f"export (pre): HTTP {pre_export['httpStatus']}, {pre_export['placemarkCount']} placemarks, "
        f"{pre_export['dataUriCount']} data: URIs"
    )

    batches = build_batches(plan, args.batch_size)
    attr_keys = {"name": NAME_KEY, "description": DESCRIPTION_KEY, "rate": RATE_KEY}
    pre_icons = dict(live.get("icons", {}))
    for index, batch in enumerate(batches, 1):
        expect_target = len(expected_ids)
        wire = batch_request(args.map_id, model.proto, args.layer, batch)
        wire_bytes = len(json.dumps(wire))
        print(f"batch {index}/{len(batches)}: {batch.op} x{len(batch.items)} ({wire_bytes} bytes on the wire)")
        expect_attrs = None
        expect_icons = None
        if batch.op == "update":
            expect_attrs = {
                feature.id: [[attr_keys[attr], old] for attr, (old, _new) in changes.items()]
                for feature, changes in batch.items
            }
        elif batch.op == "style":
            expect_icons = {feature_id: _icon_pin(pre_icons.get(feature_id)) for feature_id, _icon in batch.items}
        result = transport.write(
            wire,
            args.layer,
            expect_target,
            protect_counts,
            landed=_batch_landed(batch, args.layer, expected_ids, pre_icons=pre_icons),
            expect_inventory=sorted(model.layers),
            expect_names=pre_names,
            expect_attrs=expect_attrs,
            expect_icons=expect_icons,
            expect_marker_ids=sorted(expected_ids),
        )
        if result.get("httpStatus") != 200:
            print(
                f"batch {index}: POST returned HTTP {result.get('httpStatus')}: {result.get('body', '')[:300]}",
                file=sys.stderr,
            )
            return 1
        ok, detail = parse_mutate_ack(result.get("body", ""))
        if result.get("reconciled"):
            print(f"batch {index}: POST hit 429; readback reconciliation confirms it landed")
        elif not ok:
            print(f"batch {index}: mutate ack not ok ({detail}): {result.get('body', '')[:300]}", file=sys.stderr)
            return 1
        else:
            print(f"batch {index}: ack ok ({detail})")

        after = transport.read_model(args.layer)
        if batch.op == "delete":
            expected_ids -= set(batch.items)
        elif batch.op == "add":
            expected_ids |= {f.id for f in batch.items}
        problems = verify_readback(after, args.layer, batch, expected_ids, protect_counts)
        problems += _verify_inventory(after, set(model.layers), f"after batch {index}")
        problems += _verify_retained_names(after, pre_names, f"after batch {index}")
        problems += canary_errors(after, args.map_id, args.layer, checked_ids)
        for problem in problems:
            print(f"batch {index}: READBACK MISMATCH - {problem}", file=sys.stderr)
        if problems:
            return 1
        print(f"batch {index}: readback ok (target {after.target(args.layer)['marker_count']} markers)")
        after_icons = (after.target(args.layer) or {}).get("icons", {})
        if batch.op == "delete":
            for feature_id in batch.items:
                pre_icons.pop(feature_id, None)
        elif batch.op == "add":
            for feature in batch.items:
                pre_icons[feature.id] = after_icons.get(feature.id)
        elif batch.op == "style":
            for feature_id, _icon in batch.items:
                pre_icons[feature_id] = after_icons.get(feature_id)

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
    try:
        _require_model(final)
    except SyncError as error:
        print(f"final: {error}", file=sys.stderr)
        return 1
    target = final.target(args.layer)
    if target is None:
        print(f"final: target layer {args.layer} vanished after the last batch", file=sys.stderr)
        return 1
    if target["marker_count"] != len(expected_ids):
        print(
            f"final: target marker count {target['marker_count']} != expected {len(expected_ids)}",
            file=sys.stderr,
        )
        return 1
    final_counts = {}
    final_problems = []
    for protect_id, count in protect_counts.items():
        layer = final.layers.get(protect_id)
        final_counts[protect_id] = layer.get("marker_count") if layer else "MISSING"
        if layer is None or layer.get("marker_count") != count:
            final_problems.append(f"protected layer {protect_id} drifted: {final_counts[protect_id]!r} != {count!r}")
    print(f"final: target layer has {target['marker_count']} markers; protected counts: {_counts_label(final_counts)}")
    if final_problems:
        for problem in final_problems:
            print(f"final: {problem}", file=sys.stderr)
        return 1
    return 0


WIRE_TEST_EXPERIMENTS = ("point-single", "points-batch")


def _wire_test_features(experiment: str) -> list[Feature]:
    if experiment == "point-single":
        return [
            Feature(
                id="_sync_wt_pt_single",
                name="SYNC-WT-PT-SINGLE",
                description="erpmap-sync wire-test point - safe to delete",
                point=(103.8490, 1.3010),
            )
        ]
    if experiment == "points-batch":
        return [
            Feature(
                id=f"_sync_wt_pt_batch_{i}",
                name=f"SYNC-WT-PT-BATCH-{i}",
                description="erpmap-sync wire-test point batch - safe to delete",
                point=(103.8490 + 0.0002 * i, 1.3010 + 0.0002 * i),
            )
            for i in (1, 2, 3)
        ]
    raise SyncError(f"unknown wire-test experiment {experiment!r}: choose from {', '.join(WIRE_TEST_EXPERIMENTS)}")


def wire_test_stages(experiment: str, map_id: str, protocol_version, layer_id: str) -> list[tuple[str, list]]:
    features = _wire_test_features(experiment)
    stages = [("add", encode_request(map_id, protocol_version, [lv_addfeatures(map_id, layer_id, features)]))]
    ids = [f.id for f in features]
    cleanup = encode_request(map_id, protocol_version, [lv_deletefeatures(map_id, layer_id, ids)])
    stages.append(("cleanup-delete", cleanup))
    return stages


def run_wire_test(args, transport: BrowserTransport) -> int:
    experiment = args.experiment
    if experiment not in WIRE_TEST_EXPERIMENTS:
        print(f"--experiment must be one of: {', '.join(WIRE_TEST_EXPERIMENTS)}", file=sys.stderr)
        return 1
    model = transport.read_model(args.layer)
    protect_ids = sorted(set(model.layers) - {args.layer})
    checked_ids = sorted(set(protect_ids) | set(args.protect))
    errors = canary_errors(model, args.map_id, args.layer, checked_ids)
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
    protect_counts = _protected_counts(model, protect_ids)
    pre_names = {lid: layer.get("name") for lid, layer in model.layers.items()}
    print(f"canary: PASS (proto={model.proto}, test layer empty, protected: {_counts_label(protect_counts)})")

    features = _wire_test_features(experiment)
    stages = wire_test_stages(experiment, args.map_id, model.proto, args.layer)
    created_ids = [f.id for f in features]
    created_id_set = set(created_ids)

    features_by_id = {f.id: f for f in features}

    def action_landed(after: LiveModel):
        markers = {m["id"]: m for m in (after.target(args.layer) or {}).get("markers", [])}
        if set(markers) == created_id_set:
            for fid, feature in features_by_id.items():
                if not _marker_content_matches(markers[fid], feature):
                    return None
            return True
        if not markers:
            return False
        return None

    action_stages = stages[:-1]
    records = []
    expect_target = 0
    ok = True
    for label, wire in action_stages:
        print(f"stage {label}: POST ({len(json.dumps(wire))} bytes)...")
        try:
            result = transport.write(
                wire,
                args.layer,
                expect_target,
                protect_counts,
                landed=action_landed,
                expect_inventory=sorted(model.layers),
                expect_names=pre_names,
                expect_marker_ids=[],
            )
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
        stage_problems = []
        try:
            _require_model(after)
        except SyncError as error:
            stage_problems.append(str(error))
        else:
            expected_count = expect_target + len(created_ids) if label.startswith("add") else expect_target
            actual_count = (after.target(args.layer) or {}).get("marker_count")
            if actual_count != expected_count:
                stage_problems.append(f"target marker count {actual_count} != expected {expected_count}")
            missing = [fid for fid in created_ids if fid not in markers_after]
            if missing:
                stage_problems.append(f"features missing after {label}: {', '.join(missing)}")
            for fid, feature in features_by_id.items():
                marker = markers_after.get(fid)
                if marker is not None and not _marker_content_matches(marker, feature):
                    stage_problems.append(f"feature {fid} content mismatch after {label}")
            stage_problems.extend(_verify_unchanged(after, protect_counts, f"after {label}"))
            stage_problems.extend(_verify_inventory(after, set(model.layers), f"after {label}"))
            stage_problems.extend(_verify_retained_names(after, pre_names, f"after {label}"))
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
                "problems": stage_problems,
            }
        )
        print(
            f"stage {label}: HTTP {result.get('httpStatus')}, ack {detail}, target now "
            f"{(after.target(args.layer) or {}).get('marker_count')} marker(s): {json.dumps(observed)}"
        )
        if stage_problems:
            for problem in stage_problems:
                print(f"stage {label}: VERIFY FAIL - {problem}", file=sys.stderr)
            ok = False
            break
        if result.get("httpStatus") == 200 and (ack_ok or result.get("reconciled")):
            if label.startswith("add"):
                expect_target = (after.target(args.layer) or {}).get("marker_count", expect_target)
        else:
            ok = False
            break

    current = transport.read_model(args.layer)
    present_ids = []
    cleanup_attempted = False
    try:
        _require_model(current)
        present_ids = [
            fid
            for fid in created_ids
            if fid in {m["id"] for m in (current.target(args.layer) or {}).get("markers", [])}
        ]
    except SyncError as error:
        ok = False
        records.append({"stage": "cleanup-delete", "wire": None, "aborted": str(error)})
        print(f"cleanup-delete: model read failed - {error}", file=sys.stderr)
    if present_ids and not ok:
        print(
            f"cleanup-delete: skipped after failed verification - test marker(s) left for manual inspection: "
            f"{', '.join(present_ids)}",
            file=sys.stderr,
        )
        records.append(
            {"stage": "cleanup-delete", "wire": None, "skipped": f"verification failed; inspect ids: {present_ids}"}
        )
    elif present_ids:
        cleanup_attempted = True
        gone = set(present_ids)

        def cleanup_landed(after: LiveModel, removed: set = gone):
            markers = {m["id"] for m in (after.target(args.layer) or {}).get("markers", [])}
            if not markers:
                return True
            if markers == set(removed):
                return False
            return None

        cleanup_wire = encode_request(
            args.map_id, model.proto, [lv_deletefeatures(args.map_id, args.layer, present_ids)]
        )
        print(f"cleanup-delete {present_ids}: POST ({len(json.dumps(cleanup_wire))} bytes)...")
        try:
            cleanup_result = transport.write(
                cleanup_wire,
                args.layer,
                len(present_ids),
                protect_counts,
                landed=cleanup_landed,
                expect_inventory=sorted(model.layers),
                expect_names=pre_names,
                expect_marker_ids=sorted(created_ids),
            )
            cleanup_ack_ok, cleanup_detail = parse_mutate_ack(cleanup_result.get("body", ""))
            cleanup_stage_ok = cleanup_result.get("httpStatus") == 200 and (
                cleanup_ack_ok or cleanup_result.get("reconciled")
            )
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
        if ok:
            print("cleanup-delete: skipped (no created feature landed)")
            records.append(
                {"stage": "cleanup-delete", "wire": None, "skipped": "no created feature landed (nothing to clean up)"}
            )

    final = transport.read_model(args.layer)
    final_errors = []
    try:
        _require_model(final)
    except SyncError as error:
        final_errors.append(str(error))
    if (final.target(args.layer) or {}).get("marker_count") != 0:
        if present_ids and not ok and not cleanup_attempted:
            final_errors.append(
                "test layer not empty after run - cleanup skipped, marker(s) left for manual inspection"
            )
        else:
            final_errors.append("test layer not empty after cleanup")
    for protect_id, count in protect_counts.items():
        layer = final.layers.get(protect_id)
        if layer is None or layer.get("marker_count") != count:
            final_errors.append(f"protected layer {protect_id} drifted")
    final_errors.extend(_verify_inventory(final, set(model.layers), "after wire-test run"))
    final_errors.extend(_verify_retained_names(final, pre_names, "after wire-test run"))
    verdict = "PASS" if (ok and not final_errors) else "FAIL"
    print(f"wire-test {experiment}: {verdict}" + (f" ({'; '.join(final_errors)})" if final_errors else ""))
    _append_wire_test_note(experiment, verdict, records, final_errors)
    print(f"verdict note: {WIRE_TEST_NOTES.relative_to(REPO_ROOT)} (gitignored)")
    return 0 if verdict == "PASS" else 1


def _ensure_wire_test_note_header() -> None:
    if WIRE_TEST_NOTES.exists():
        return
    header = [
        "# Wire experiments — erpmap-sync",
        "",
        "**Status:** local working note — gitignored (`/notes/` rule). Never committed.",
        "**Purpose:** contained point wire experiments on the empty Test layer (add -> readback ->",
        "cleanup -> readback). Sanction source: user directive 2026-12-14 — programmatic writes to",
        "the empty Test layer only; the production layer is never written. Hosts `wire-test`",
        "experiment records.",
        "",
        "Proven point wire shapes (spike note sections 3.2-3.3; field numbers stable per spike",
        "note section 6.1):",
        "",
        "- `Pl = [lat, lng]` (field 1 lat, field 2 lng; client rounds to 1e-7 — bundle `qV`).",
        "- Point geometry typed value `[[[lat, lng]]]` (sP field 1 = repeated Pl), carried by",
        "  addfeatures (XU envelope) as the gme_geometry_ attribute (test1 shape).",
        "",
        "Each run appends its exact wire payload + response + readback below (append-only",
        "discipline, per notes/research/sanctioned-tests-2026-12-13.md).",
    ]
    WIRE_TEST_NOTES.parent.mkdir(parents=True, exist_ok=True)
    WIRE_TEST_NOTES.write_text("\n".join(header) + "\n", encoding="utf-8")


def _append_wire_test_note(experiment: str, verdict: str, records: list, final_errors: list) -> None:
    now = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
    lines = [
        "",
        f"## wire-test {experiment} — run {now} — verdict: {verdict}",
        "",
        "Contained experiment on the empty Test layer (sanction: user directive 2026-12-14; the",
        "production layer is never written; cleanup verified). Each stage: exact wire, response,",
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
            lines += ["", f"Skipped: {record['skipped']}"]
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
        if record.get("problems"):
            lines += ["", "Problems:"] + [f"- {p}" for p in record["problems"]]
    if final_errors:
        lines += ["", "Issues:", ""] + [f"- {e}" for e in final_errors]
    lines.append("")
    _ensure_wire_test_note_header()
    with open(WIRE_TEST_NOTES, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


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
        choices=["plan", "apply", "wire-test"],
        help="plan (default), apply, or wire-test (default: plan)",
    )
    cli.add_argument("--apply", action="store_true", help="shorthand for mode apply (wins over a positional 'plan')")
    cli.add_argument("--map-id", required=True, help="My Maps map id from the editor URL (never stored in the repo)")
    cli.add_argument(
        "--layer",
        default=None,
        help=(
            "target layer id to sync (the only layer ever written). Omit with --from-joined --vehicle-class to "
            "derive the per-class layer instead (created on apply if missing)."
        ),
    )
    source = cli.add_mutually_exclusive_group()
    source.add_argument("--from-joined", action="store_true", help="spec from the rates spine (production)")
    source.add_argument("--from-kml", metavar="PATH", help="spec from a KML's point placemarks (design test)")
    cli.add_argument(
        "--protect",
        action="append",
        default=[],
        metavar="LAYER",
        help="layer that must exist (repeatable; containment always covers every layer except --layer)",
    )
    cli.add_argument(
        "--experiment",
        metavar="NAME",
        help="wire-test experiment: " + ", ".join(WIRE_TEST_EXPERIMENTS),
    )
    cli.add_argument(
        "--icon-scale",
        type=float,
        default=None,
        help=f"override icon scale (--from-joined default {DEFAULT_ICON_SCALE}, otherwise 1.0)",
    )
    cli.add_argument(
        "--icon-file",
        default=None,
        metavar="PATH",
        help=f"use a single icon asset for every feature, overriding the {DEFAULT_ICON_FILE} default "
        "(--from-joined only)",
    )
    cli.add_argument(
        "--vehicle-class",
        default=None,
        metavar="NAME",
        help=(
            "render rates for one vehicle class (base rate x its PDF multiplier) instead of the car "
            "base rate; one of: " + ", ".join(vehicle_class_names()) + " (or a short alias: car, moto, "
            "hgv, vhg). With --from-joined and no --layer, the per-class layer is derived by name and "
            "created on apply if missing; an explicit --layer keeps its id (--from-joined only)"
        ),
    )
    cli.add_argument(
        "--retire-base",
        action="store_true",
        help=(
            "standalone step: retire (delete) the legacy base-preview layer. Refuses until all four "
            "per-class layers exist; run alone, without --layer / --from-* / --vehicle-class"
        ),
    )
    cli.add_argument(
        "--delete-layer",
        action="append",
        default=None,
        metavar="NAME_OR_ID",
        help=(
            "standalone step: delete the layer with this exact name or id; repeatable. Each delete is a "
            "contained write with readback. Run alone, without --layer / --from-* / --vehicle-class / --retire-base"
        ),
    )
    cli.add_argument("--joined", default=str(REPO_ROOT / "data" / "erp" / "gantry-joined-2026-11-23.json"))
    cli.add_argument("--rates", default=str(REPO_ROOT / "data" / "erp" / "gantry-rates-2026-11-23.json"))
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
    if not ID_RE.fullmatch(args.map_id):
        print(f"invalid map id: {args.map_id!r}", file=sys.stderr)
        return 1
    retire_standalone = args.retire_base and not (args.from_joined or args.from_kml)
    if args.retire_base and (not retire_standalone or args.layer is not None or args.vehicle_class is not None):
        print(
            "--retire-base is a standalone step: run it alone, without --layer / --from-* / --vehicle-class",
            file=sys.stderr,
        )
        return 1
    delete_standalone = bool(args.delete_layer) and not (
        args.from_joined
        or args.from_kml
        or args.retire_base
        or args.layer is not None
        or args.vehicle_class is not None
    )
    if args.delete_layer and not delete_standalone:
        print(
            "--delete-layer runs alone: not with --layer / --from-* / --vehicle-class / --retire-base",
            file=sys.stderr,
        )
        return 1
    if args.layer is not None:
        if not ID_RE.fullmatch(args.layer):
            print(f"invalid layer id: {args.layer!r}", file=sys.stderr)
            return 1
        if args.layer in args.protect:
            print("the target layer cannot also be protected", file=sys.stderr)
            return 1
    elif args.vehicle_class is None and not retire_standalone and not delete_standalone:
        print(
            "--layer is required (or --from-joined --vehicle-class NAME to derive the per-class layer)",
            file=sys.stderr,
        )
        return 1
    if args.batch_size < 1 or args.batch_size > DEFAULT_BATCH_SIZE:
        print(f"--batch-size must be 1..{DEFAULT_BATCH_SIZE}", file=sys.stderr)
        return 1
    if args.icon_scale is not None and args.icon_scale <= 0:
        print("--icon-scale must be positive", file=sys.stderr)
        return 1
    if args.icon_file and not args.from_joined:
        print("--icon-file applies to --from-joined specs only", file=sys.stderr)
        return 1
    if args.vehicle_class is not None and not args.from_joined:
        print("--vehicle-class applies to --from-joined specs only", file=sys.stderr)
        return 1
    class_key = None
    if args.vehicle_class is not None:
        try:
            class_key = resolve_vehicle_class(args.vehicle_class)
        except VehicleClassError as error:
            print(str(error), file=sys.stderr)
            return 1

    try:
        transport = BrowserTransport(args.map_id, timeout=args.timeout)
        if args.mode == "wire-test":
            if not args.experiment:
                print("--experiment is required for wire-test", file=sys.stderr)
                return 1
            if args.layer is None:
                print(
                    "--layer is required for wire-test (per-class layer derivation applies to plan/apply only)",
                    file=sys.stderr,
                )
                return 1
            return run_wire_test(args, transport)
        if retire_standalone:
            return run_retire_base(args, transport)
        if delete_standalone:
            return run_delete_layers(args, transport)

        if args.from_kml:
            features, skipped_lines = features_from_kml(Path(args.from_kml), args.icon_scale)
            gaps = []
        elif args.from_joined:
            features, gaps = features_from_joined(
                Path(args.joined),
                Path(args.rates),
                args.icon_scale,
                icon_override=Path(args.icon_file) if args.icon_file else None,
                vehicle_class=args.vehicle_class,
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
            print(f"  skipped {len(skipped_lines)} LineString placemark(s) (points-only): {', '.join(skipped_lines)}")

        if args.vehicle_class is not None and args.layer is None:
            layer_id, note = ensure_layer(transport, args.map_id, class_key, apply=(args.mode == "apply"))
            print(note)
            if layer_id is None:
                print(f"plan: apply will create the layer and sync {len(features)} feature(s) into it")
                return 0
            args.layer = layer_id

        if args.mode == "plan":
            model = transport.read_model(args.layer)
            plan_protect_ids = sorted(set(model.layers) - {args.layer})
            plan_checked_ids = sorted(set(plan_protect_ids) | set(args.protect))
            errors = canary_errors(model, args.map_id, args.layer, plan_checked_ids)
            if errors:
                for error in errors:
                    print(f"canary: FAIL - {error}", file=sys.stderr)
                return 1
            print(f"canary: PASS (proto={model.proto}, target {model.target(args.layer)['marker_count']} markers)")
            live = model.target(args.layer)
            plan = plan_diff({m["id"]: m for m in live.get("markers", [])}, live.get("icons", {}), features)
            conflicts = id_owner_conflicts(model, args.layer, plan.adds)
            if conflicts:
                for conflict in conflicts:
                    print(f"preflight: FAIL - {conflict}", file=sys.stderr)
                return 1
            print_plan(plan)
            if not (plan.adds or plan.updates or plan.deletes or plan.styles):
                print("zero drift: layer already matches the spec")
            return 0
        return run_apply(args, transport, features)
    except (SyncError, VehicleClassError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
