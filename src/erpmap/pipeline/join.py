from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import struct
import urllib.request
import zipfile
from collections import defaultdict

RATES_JSON_SHA256 = "0f4699bdab5ea87eb8627bb780078f3f9c434e9832cfc2c21c2c9708d725a391"
RATES_ZIP_SHA256 = "e1fdf3428f2f05aeb8b47b781d8376c273b0d0c235330a89500be83e6be67b2d"
RATES_PDF_SHA256 = "a7b8bb19b5d272e0554a9eb88097742a66bd3390ba46421a1bff10ff65497312"
RATES_ZIP_URL = (
    "https://datamall.lta.gov.sg/content/dam/datamall/datasets/Facts_Figures/Traffic_and_Trips/ERP%20Rates.zip"
)
SHAPEFILE_ZIP_SHA256 = "6c3fd0a705799caf8b246cf5d5b1cb643afc9c1a431818f53c1b42bee8a76351"
SHAPEFILE_ZIP_URL = "https://datamall.lta.gov.sg/content/dam/datamall/datasets/Geospatial/ERPGantry_Sep2026.zip"
EFFECTIVE_DATE = "2026-11-23"

ATIBUTION = (
    "Geometry reproduced from the LTA DataMall static 'ERP Gantry' dataset "
    "(line geometry, SVY21, September 2026) and the data.gov.sg 'LTA Gantry "
    "(GEOJSON)' mirror. Public data, free for third-party use under LTA's "
    "DataMall Terms of Use; re-use attributed to LTA. Gantry placement is "
    "deterministic from the pinned inputs; the spine (rates) expires with the "
    "gantries on 1 Jan 2027 (ERP 2 / GNSS)."
)

CROSSWALK_COLUMNS = ["gantry_id", "shp_record", "distance_m", "evidence", "reviewed_on"]

MATCHED = "matched"
CROSSWALKED = "crosswalked"
AMBIGUOUS = "ambiguous"
UNPLACED = "unplaced"
ARCHIVE = "archive"

MATCH_THRESHOLD_M = 40.0
TIE_WINDOW_M = 1.0


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _hash_of_files(paths) -> dict:
    return {os.path.basename(p): _sha256_file(p) for p in paths}


def _geometry_hash(path_pairs) -> str:
    h = hashlib.sha256()
    for _recno, wgs in path_pairs:
        for lon, lat in wgs:
            h.update(repr((round(lon, 9), round(lat, 9))).encode("ascii"))
            h.update(b"\x00")
    return h.hexdigest()


def _download(url: str, dest: str, expected_sha256: str | None = None) -> bytes:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "erp-map-ingestion/1.0"})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = r.read()
    actual = _sha256_bytes(data)
    if expected_sha256 is not None and actual != expected_sha256:
        raise SystemExit(f"fatal: sha256 mismatch for {url}: {actual} != {expected_sha256}")
    with open(dest, "wb") as fh:
        fh.write(data)
    return data


def _extract_zip(zip_path: str, out_dir: str, members=None) -> list[str]:
    os.makedirs(out_dir, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist() if members is None else [m for m in members if m in zf.namelist()]
        zf.extractall(out_dir, members=names)
    return names


_GA = 6378137.0
_GF = 1.0 / 298.257223563
_GB = _GA * (1.0 - _GF)
_G_E2 = (_GA * _GA - _GB * _GB) / (_GA * _GA)
_G_LON0 = math.radians(103.8333333333333)
_G_LAT0 = math.radians(1.366666666666667)
_G_K0 = 1.0
_G_FE = 28001.642
_G_FN = 38744.572

_AA = 1 - _G_E2 / 4 - 3 * _G_E2**2 / 64 - 5 * _G_E2**3 / 256
_BB = 3 * _G_E2 / 8 + 3 * _G_E2**2 / 32 + 215 * _G_E2**3 / 3072
_CC = 15 * _G_E2**2 / 256 + 15 * _G_E2**3 / 1024
_DD = 35 * _G_E2**3 / 3072


def _meridian_arc(phi: float) -> float:
    return _GA * (_AA * phi - _BB * math.sin(2 * phi) + _CC * math.sin(4 * phi) - _DD * math.sin(6 * phi))


def _reduced_latitude(phi: float) -> float:
    return math.atan(math.sqrt(1 - _G_E2) * math.tan(phi))


def _aux_radii(phi: float):
    sp = math.sin(phi)
    d = 1 - _G_E2 * sp * sp
    return _GA / math.sqrt(d), _GA * (1 - _G_E2) / d**1.5, math.tan(phi)


def _svy21_forward(phi: float, lam: float):
    dl = lam - _G_LON0
    c = math.cos(dl)
    u = _reduced_latitude(phi)
    xi = math.atan2(math.cos(u) * math.sin(dl), c)
    eta = math.atan2(math.tan(u), c)
    xser = (
        xi
        + (1 / 6 - eta**2 / 2) * xi**3
        + (1 / 30 - eta**2 / 6) * (3 - eta**2) * xi**5
        + (1 / 840 - eta**2 / 60) * (15 - 86 * eta**2 + 63 * eta**4) * xi**7
    )
    e = _G_FE + _GA * _G_K0 * xser
    nu, rho, tan_p = _aux_radii(phi)
    xi_c = (e - _G_FE) / nu
    corr = (nu * tan_p / (2 * rho)) * (
        xi_c**2
        - xi_c**4 * (4 * (rho**2 + nu**2) - 3 * rho**2 * tan_p**2) / (15 * nu**2)
        + xi_c**6 * (8 * (2 * rho**4 + 26 * rho**2 * nu**2 - 121 * nu**4)) / (105 * nu**4)
    )
    n = _G_FN + _meridian_arc(phi + corr) - _meridian_arc(_G_LAT0)
    return e, n


def _svy21_inverse(e: float, n: float):
    x = (e - _G_FE) / _G_K0
    y = (n - _G_FN) / _G_K0
    target = _meridian_arc(_G_LAT0) + y
    phi = target / _GA
    for _ in range(100):
        f = _meridian_arc(phi) - target
        df = _GA * (_AA - 2 * _BB * math.cos(2 * phi) + 4 * _CC * math.cos(4 * phi) - 6 * _DD * math.cos(6 * phi))
        step = f / df
        phi -= step
        if abs(step) < 1e-15:
            break
    cp = math.cos(phi)
    nu, rho, tan_p = _aux_radii(phi)
    xi = x / nu
    phi_out = phi - (
        (nu * tan_p / (2 * rho))
        * (
            xi**2
            - xi**4 * (4 * (rho**2 + nu**2) - 3 * rho**2 * tan_p**2) / (15 * nu**2)
            + xi**6 * (8 * (2 * rho**4 + 26 * rho**2 * nu**2 - 121 * nu**4)) / (105 * nu**4)
        )
    )
    lam_out = _G_LON0 + (xi / cp) * (
        1
        - xi**2 * (1 + 2 * rho**2 * tan_p**2) / (3 * nu**2)
        + xi**4 * (5 - 18 * tan_p**2 + tan_p**4 + 14 * rho**2 + 58 * rho**2 * tan_p**2) / (315 * nu**4)
    )
    return phi_out, lam_out


def _to_wgs84(x: float, y: float):
    phi, lam = _svy21_inverse(x, y)
    return math.degrees(lam), math.degrees(phi)


_WGS84_A = 6378137.0


def _local_xy(lon: float, lat: float, lon0: float, lat0: float):
    x = (lon - lon0) * math.cos(math.radians(lat0)) * (math.pi / 180) * _WGS84_A
    y = (lat - lat0) * (math.pi / 180) * _WGS84_A
    return x, y


def _point_seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _line_line_distance(poly_a, poly_b, lon0: float, lat0: float) -> float:
    origin = (lon0, lat0)
    a = [_local_xy(*p, *origin) for p in poly_a]
    b = [_local_xy(*p, *origin) for p in poly_b]
    best = math.inf
    for ax, ay in a:
        for i in range(len(b) - 1):
            best = min(best, _point_seg_dist(ax, ay, b[i][0], b[i][1], b[i + 1][0], b[i + 1][1]))
    for cx, cy in b:
        for i in range(len(a) - 1):
            best = min(best, _point_seg_dist(cx, cy, a[i][0], a[i][1], a[i + 1][0], a[i + 1][1]))
    return best


def _parse_shapefile(dir_path: str):
    shp_path = os.path.join(dir_path, "Gantry.shp")
    dbf_path = os.path.join(dir_path, "Gantry.dbf")
    prj_path = os.path.join(dir_path, "Gantry.prj")
    with open(shp_path, "rb") as fh:
        shp = fh.read()
    with open(dbf_path, "rb") as fh:
        dbf = fh.read()
    with open(prj_path, encoding="ascii", errors="replace") as fh:
        prj_text = fh.read().strip()

    hdrlen = struct.unpack("<H", dbf[8:10])[0]
    recsize = struct.unpack("<H", dbf[10:12])[0]
    fields = []
    i = 32
    while i < hdrlen - 1:
        if dbf[i] == 0x00:
            i += 1
            continue
        if dbf[i] == 0x0D:
            break
        name = dbf[i : i + 11].decode("latin1").rstrip("\x00")
        width = dbf[i + 16]
        fields.append((name, width))
        i += 32

    records = []
    off = 100
    while off + 8 <= len(shp):
        recno, content_len_words = struct.unpack(">ii", shp[off : off + 8])
        body_off = off + 8
        body_len = content_len_words * 2
        if body_len <= 0 or body_off + body_len > len(shp):
            break
        body = shp[body_off : body_off + body_len]
        (_shape_type,) = struct.unpack("<i", body[0:4])
        n_parts, n_points = struct.unpack("<ii", body[36:44])
        pt_off = 44 + 4 * n_parts
        wgs = []
        for _ in range(n_points):
            x, y = struct.unpack("<dd", body[pt_off : pt_off + 16])
            wgs.append(_to_wgs84(x, y))
            pt_off += 16
        dbf_row = {}
        pos = 1
        row_start = hdrlen + (recno - 1) * recsize
        for name, width in fields:
            dbf_row[name] = dbf[row_start + pos : row_start + pos + width].decode("latin1")
            pos += width
        records.append((recno, wgs, dbf_row))
        off = body_off + body_len

    return records, prj_text


_MIRROR_TH_RE = re.compile(r"<th>([A-Z_]+)</th>\s*<td>([^<]*)</td>")


def _load_mirror(path: str):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    features = data.get("features", [])
    by_num = defaultdict(list)
    for feat in features:
        desc = feat.get("properties", {}).get("Description", "")
        pairs = dict(_MIRROR_TH_RE.findall(desc))
        raw = pairs.get("GNTRY_NUM", "").strip()
        geom = feat.get("geometry")
        if not geom or geom.get("type") != "LineString":
            continue
        line = [[c[0], c[1]] for c in geom["coordinates"]]
        if raw:
            by_num[raw].append(line)
    return features, by_num


def _load_rates(path: str):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    gantries = data["gantries"]
    return data, {int(g): d for g, d in gantries.items()}


def _is_charging(gtry: dict) -> bool:
    return any(round(float(s["base_rate"]), 4) != 0.0 for s in gtry["schedule"])


def _read_crosswalk(path: str):
    rows = {}
    if not os.path.exists(path):
        return rows
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for r in reader:
            gid = int(r["gantry_id"])
            rows[gid] = {
                "shp_record": int(r["shp_record"]) if (r["shp_record"] or "").strip() else None,
                "distance_m": float(r["distance_m"]) if (r["distance_m"] or "").strip() else None,
                "evidence": (r["evidence"] or "").strip(),
                "reviewed_on": (r["reviewed_on"] or "").strip(),
            }
    return rows


def _write_crosswalk(path: str, rows: dict):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(CROSSWALK_COLUMNS)
        for gid in sorted(rows):
            rec = rows[gid]
            w.writerow(
                [
                    gid,
                    rec["shp_record"] if rec["shp_record"] is not None else "",
                    f"{rec['distance_m']:.3f}" if rec["distance_m"] is not None else "",
                    rec["evidence"],
                    rec["reviewed_on"],
                ]
            )


class Joiner:
    def __init__(self, rates_data, rates_by_id, mirror_by_num, records, crosswalk, crosswalk_path):
        self.rates_data = rates_data
        self.rates_by_id = rates_by_id
        self.mirror_by_num = mirror_by_num
        self.records = records
        self._shp_by_no = {recno: wgs for recno, wgs, _ in records}
        self.crosswalk = crosswalk
        self.crosswalk_path = crosswalk_path

    def _shp_distance(self, mirror_line, shp_no):
        line = self._shp_by_no.get(shp_no)
        if line is None:
            return None
        return _line_line_distance(mirror_line, line, mirror_line[0][0], mirror_line[0][1])

    def _mirror_line(self, gid):
        lines = self.mirror_by_num.get(str(gid))
        return lines[0] if lines else None

    def _all_shp_distances(self, mirror_line):
        return [(self._shp_distance(mirror_line, recno), recno) for recno in self._shp_by_no]

    def run(self):
        crosswalk = self.crosswalk
        spine_rows = []
        ambiguous = []
        matched_samples = []
        archive = []
        statuses = defaultdict(int)

        crosswalk_ids = set()

        for gid in sorted(self.rates_by_id):
            gtry = self.rates_by_id[gid]
            location = gtry.get("location", "")

            cw = crosswalk.get(gid)
            if cw and cw["shp_record"] is not None:
                mirror_line = self._mirror_line(gid)
                recomputed = self._shp_distance(mirror_line, cw["shp_record"]) if mirror_line is not None else None
                stored = cw["distance_m"]
                if mirror_line is not None and stored is not None:
                    stale = (
                        recomputed is None
                        or recomputed > MATCH_THRESHOLD_M
                        or abs(recomputed - stored) > MATCH_THRESHOLD_M
                    )
                else:
                    stale = False
                if stale:
                    statuses[UNPLACED] += 1
                    spine_rows.append(
                        self._row(
                            gid, location, UNPLACED, "crosswalk:stale", recomputed, cw["shp_record"], None, stale=True
                        )
                    )
                    continue
                statuses[MATCHED] += 1
                geometry = self._shp_by_no.get(cw["shp_record"])
                row = self._row(gid, location, MATCHED, "crosswalk", recomputed, cw["shp_record"], geometry)
                spine_rows.append(row)
                if recomputed is not None:
                    matched_samples.append(row)
                continue

            mirror_line = self.mirror_by_num.get(str(gid))
            n = 0 if mirror_line is None else len(mirror_line)
            if n == 0:
                statuses[CROSSWALKED] += 1
                crosswalk_ids.add(gid)
                spine_rows.append(self._row(gid, location, CROSSWALKED, "mirror:none", None, None, None))
                continue
            if n > 1:
                statuses[AMBIGUOUS] += 1
                for ml in mirror_line:
                    ambiguous.append((gid, "rule1:duplicate-number", ml[0]))
                crosswalk_ids.add(gid)
                spine_rows.append(self._row(gid, location, AMBIGUOUS, "mirror:duplicate", None, None, mirror_line[0]))
                continue

            distances = self._all_shp_distances(mirror_line[0])
            dist = min(d for d, _ in distances)
            best_no = min((d, recno) for d, recno in distances)[1]
            within = [recno for d, recno in distances if abs(d - dist) <= TIE_WINDOW_M]
            if dist > MATCH_THRESHOLD_M:
                statuses[UNPLACED] += 1
                spine_rows.append(self._row(gid, location, UNPLACED, "mirror", dist, None, None))
                continue
            if len(within) > 1:
                statuses[AMBIGUOUS] += 1
                ambiguous.append((gid, f"rule2:tie-within-{TIE_WINDOW_M:g}m", mirror_line[0]))
                crosswalk_ids.add(gid)
                spine_rows.append(self._row(gid, location, AMBIGUOUS, "mirror:tie", dist, None, mirror_line[0]))
                continue

            statuses[MATCHED] += 1
            row = self._row(gid, location, MATCHED, "auto", dist, best_no, mirror_line[0])
            spine_rows.append(row)
            matched_samples.append(row)

        for gid in sorted(crosswalk_ids):
            if gid not in crosswalk:
                crosswalk[gid] = {"shp_record": None, "distance_m": None, "evidence": "", "reviewed_on": ""}

        attached = {
            row["shp_record"] for row in spine_rows if row["status"] == MATCHED and row["shp_record"] is not None
        }
        for recno, wgs, dbf_row in sorted(self.records):
            if recno in attached:
                continue
            archive.append(
                {
                    "record": recno,
                    "shp_record": recno,
                    "gntry_num": (dbf_row.get("GNTRY_NUM") or "").strip(),
                    "rd_cd": (dbf_row.get("RD_CD") or "").strip(),
                    "typ_cd": (dbf_row.get("TYP_CD") or "").strip(),
                    "length_m": dbf_row.get("SHAPE_LEN", "").strip(),
                    "coordinates": wgs,
                }
            )

        statuses[ARCHIVE] = len(archive)

        return {
            "spine": sorted(spine_rows, key=lambda r: r["gantry_id"]),
            "ambiguous": sorted(ambiguous, key=lambda a: (a[0], a[1])),
            "archive": sorted(archive, key=lambda a: a["record"]),
            "statuses": dict(statuses),
        }

    @staticmethod
    def _row(gid, location, status, match_source, distance, shp_record, geometry, stale=False):
        coords = None
        if geometry is not None:
            coords = [[lon, lat] for lon, lat in geometry]
        return {
            "gantry_id": gid,
            "location": location,
            "status": status,
            "match_source": match_source,
            "distance_m": round(distance, 3) if distance is not None else None,
            "shp_record": shp_record,
            "geometry": coords,
            "stale": stale,
        }


def _write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    text = json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")


def _write_csv(path: str, header, rows) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(header)
        for row in rows:
            w.writerow(row)


def _report_md(join, provenance, counts, seed_ids, mirror_stats) -> str:
    L = []
    L.append("# ERP rates-to-geometry join: match report")
    L.append("")
    L.append("**Private working notes.** Unlisted in `.gitignore`; not committed or pushed.")
    L.append("")
    L.append(f"- Rates effective date: `{EFFECTIVE_DATE}`")
    L.append(
        "- Geometry source: ERP Gantry shapefile (SVY21, Sept 2026); projection SVY21 on WGS84 "
        "(see `Gantry.prj`, inverse transverse mercator implemented in this tool)."
    )
    L.append(f"- Crosswalk threshold: `{MATCH_THRESHOLD_M:g} m`; tie window: `{TIE_WINDOW_M:g} m`.")
    L.append("")
    L.append("## Provenance (sha256 of every fetched artefact)")
    L.append("")
    L.append("| Artefact | sha256 |")
    L.append("|---|---|")
    for label, val in provenance.items():
        if isinstance(val, dict):
            for sub, hv in val.items():
                L.append(f"| {label} {sub} | `{hv}` |")
        elif val is None:
            L.append(f"| {label} | — (no pin) |")
        else:
            L.append(f"| {label} | `{val}` |")
    L.append("")
    L.append(f"- Geometry hash (records, current run): `{provenance['geometry_hash']}`")
    L.append(f"- Crosswalk file hash: `{provenance['crosswalk_hash']}`")
    L.append("")
    L.append("## Counts per status")
    L.append("")
    L.append("| status | count |")
    L.append("|---|---|")
    for status in (MATCHED, AMBIGUOUS, UNPLACED, CROSSWALKED, ARCHIVE):
        L.append(f"| {status} | {counts[status]} |")
    L.append(f"| **spine total** | **{sum(counts[s] for s in (MATCHED, AMBIGUOUS, UNPLACED, CROSSWALKED))}** |")
    L.append("")
    L.append(
        f"(mirror features: {mirror_stats['n_features']}; "
        f"nonempty GNTRY_NUM: {mirror_stats['n_nonempty']}; numeric distinct: {mirror_stats['n_numeric']}; "
        f"shapefile records: {mirror_stats['n_records']}; archive records: {counts[ARCHIVE]})"
    )
    L.append("")
    L.append(f"## Sample matched rows with distances ({len(join['spine'])} spine rows)")
    L.append("")
    L.append("| gantry_id | location | source | distance_m | shp_record |")
    L.append("|---|---|---|---|---|")
    matched_sorted = sorted(join["spine"], key=lambda r: (r["distance_m"] is None, r["distance_m"] or 0))
    for row in [r for r in matched_sorted if r["status"] == MATCHED][:15]:
        L.append(
            f"| {row['gantry_id']} | {row['location']} | {row['match_source']} | "
            f"{row['distance_m']} | {row['shp_record']} |"
        )
    unmatched = [r for r in join["spine"] if r["status"] in (UNPLACED, AMBIGUOUS, CROSSWALKED)]
    if unmatched:
        L.append("")
        L.append("Closest-to-threshold unmatched / unplaced (largest distance shown):")
        L.append("")
        L.append("| gantry_id | location | status | source | distance_m |")
        L.append("|---|---|---|---|---|")
        for row in sorted([r for r in unmatched if r["distance_m"] is not None], key=lambda r: -r["distance_m"])[:10]:
            L.append(
                f"| {row['gantry_id']} | {row['location']} | {row['status']} | "
                f"{row['match_source']} | {row['distance_m']} |"
            )
    L.append("")
    L.append("## Ambiguity list")
    L.append("")
    if join["ambiguous"]:
        L.append("| gantry_id | reason | sample coordinate (lon, lat) |")
        L.append("|---|---|---|")
        for gid, reason, sample in join["ambiguous"]:
            lon, lat = sample[0], sample[1] if len(sample) > 0 else None
            coord = f"{lon}, {lat}" if lat is not None else "n/a"
            L.append(f"| {gid} | {reason} | {coord} |")
    else:
        L.append("(none)")
    L.append("")
    L.append("## Crosswalk seed list")
    L.append("")
    L.append(
        f"Seeded seed ids ({len(seed_ids)} rows): crosswalked + ambiguous gantries, "
        f"evidence and reviewed_on left blank for human curation."
    )
    L.append("")
    if seed_ids:
        L.append("| gantry_id | reason |")
        L.append("|---|---|")
        for gid in sorted(seed_ids):
            reason = "crosswalked" if gid not in {a[0] for a in join["ambiguous"]} else "ambiguous"
            L.append(f"| {gid} | {reason} |")
    L.append("")
    L.append("## How to re-run")
    L.append("")
    L.append("```sh")
    L.append("# Deterministic; re-run after any geometry-hash change and act on `stale` flags.")
    L.append(
        "erp-join "
        "--rates data/erp/gantry-rates-2026-11-23.json "
        "--sf-dir /tmp/erp-recon/sf/ERPGantry_Sep2026 "
        "--mirror /tmp/erp-recon/LTAGantryGEOJSON.geojson"
    )
    L.append("# or fetch + verify pins over the network (sha256 checked):")
    L.append("erp-join --fetch")
    L.append("```")
    L.append("")
    L.append("## Notes / curation")
    L.append("")
    L.append("- Unplaced spine rows are listed, not mapped; presence publishes only where geometry attaches.")
    L.append("- Re-anchor presence to road-charging-zone definitions after 1 Jan 2027 when LTA publishes them.")
    L.append("- This tool does not touch any live My Maps map, the Pixel, or any browser session.")
    L.append("")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Join ERP rates gantry ids onto gantry line geometry.")
    ap.add_argument("--rates", default="data/erp/gantry-rates-2026-11-23.json", help="rates JSON (spine)")
    ap.add_argument("--sf-dir", default="/tmp/erp-recon/sf/ERPGantry_Sep2026", help="extracted shapefile dir")
    ap.add_argument("--sf-zip", default=None, help="shapefile ZIP (extract + hash + verify pin)")
    ap.add_argument("--mirror", default="/tmp/erp-recon/LTAGantryGEOJSON.geojson", help="data.gov.sg mirror GeoJSON")
    ap.add_argument("--mirror-zip", default=None, help="mirror GeoJSON ZIP (extract + hash)")
    ap.add_argument("--crosswalk", default="data/erp/crosswalk.csv")
    ap.add_argument("--out-json", default="data/erp/gantry-joined-2026-11-23.json")
    ap.add_argument("--out-csv", default="data/erp/gantry-joined-2026-11-23.csv")
    ap.add_argument("--report", default="notes/erp-join-report.md")
    ap.add_argument("--cache-dir", default=os.path.expanduser("~/.cache/erp_join"))
    ap.add_argument(
        "--fetch", action="store_true", help="download artefacts from DataMall/data.gov.sg and verify sha256"
    )
    args = ap.parse_args(argv)

    rates_path = args.rates
    with open(rates_path, "rb") as fh:
        rates_bytes = fh.read()
    if _sha256_bytes(rates_bytes) != RATES_JSON_SHA256:
        raise SystemExit(f"fatal: rates json sha256 mismatch for {rates_path}")
    rates_data, rates_by_id = _load_rates(rates_path)

    if args.fetch and args.sf_zip:
        zip_path = os.path.join(args.cache_dir, "ERP_Gantry.zip")
        _download(SHAPEFILE_ZIP_URL, zip_path, SHAPEFILE_ZIP_SHA256)
        _extract_zip(zip_path, args.sf_dir)
    sf_files = [os.path.join(args.sf_dir, n) for n in ("Gantry.shp", "Gantry.shx", "Gantry.dbf", "Gantry.prj")]
    _ = [_sha256_file(p) for p in sf_files]
    records, prj_text = _parse_shapefile(args.sf_dir)

    mirror_path = args.mirror
    if args.fetch and args.mirror_zip:
        zip_path = os.path.join(args.cache_dir, "LTAGantryGEOJSON.zip")
        _download(None, zip_path)
        _extract_zip(zip_path, args.cache_dir, ["LTAGantryGEOJSON.geojson"])
        mirror_path = os.path.join(args.cache_dir, "LTAGantryGEOJSON.geojson")
    mirror_features, mirror_by_num = _load_mirror(mirror_path)

    crosswalk = _read_crosswalk(args.crosswalk)

    joiner = Joiner(rates_data, rates_by_id, mirror_by_num, records, crosswalk, args.crosswalk)
    result = joiner.run()

    _write_crosswalk(args.crosswalk, joiner.crosswalk)

    sf_files = [os.path.join(args.sf_dir, n) for n in ("Gantry.shp", "Gantry.shx", "Gantry.dbf", "Gantry.prj")]
    file_hashes = _hash_of_files(sf_files)
    geom_hash = _geometry_hash([(recno, wgs) for recno, wgs, _ in records])
    crosswalk_hash = _sha256_file(args.crosswalk) if os.path.exists(args.crosswalk) else ""
    provenance = {
        "rates_json": _sha256_bytes(rates_bytes),
        "rates_zip_sha256_pin": RATES_ZIP_SHA256,
        "rates_pdf_sha256_pin": RATES_PDF_SHA256,
        "shapefile_zip_sha256_pin": SHAPEFILE_ZIP_SHA256,
        "shapefile_files": file_hashes,
        "mirror_geojson": _sha256_file(mirror_path),
        "mirror_zip_sha256_pin": None,
        "geometry_hash": geom_hash,
        "crosswalk_hash": crosswalk_hash,
    }

    counts = {s: result["statuses"].get(s, 0) for s in (MATCHED, AMBIGUOUS, UNPLACED, CROSSWALKED, ARCHIVE)}
    mirror_stats = {
        "n_features": len(mirror_features),
        "n_nonempty": _mirror_nonempty_count(mirror_features),
        "n_numeric": _mirror_numeric_count(mirror_features),
        "n_records": len(records),
    }

    seed_ids = sorted(set(joiner.crosswalk))
    report = _report_md(result, provenance, counts, seed_ids, mirror_stats)

    metadata = {
        "attribution": ATIBUTION,
        "dataset": "LTA ERP Rates (1PCU base-rate table)",
        "source_of_truth": "rates = spine (left join); geometry from ERP Gantry shapefile",
        "effective_date": EFFECTIVE_DATE,
        "match_rules": (
            f"docs/erp-join-rules.md rules 1-4 (threshold {MATCH_THRESHOLD_M} m, tie window {TIE_WINDOW_M} m)"
        ),
        "sort_keys": "spine rows by gantry_id (numeric); archive by shapefile record number",
        "pin": provenance,
        "statuses": counts,
    }
    obj = {
        "metadata": metadata,
        "spine": result["spine"],
        "archive": [
            {
                "record": a["record"],
                "shp_record": a["shp_record"],
                "gntry_num": a["gntry_num"],
                "rd_cd": a["rd_cd"],
                "typ_cd": a["typ_cd"],
                "length_m": a["length_m"],
                "coordinates": a["coordinates"],
            }
            for a in result["archive"]
        ],
    }
    _write_json(args.out_json, obj)

    csv_header = ["gantry_id", "location", "status", "match_source", "distance_m", "shp_record", "stale"]
    csv_rows = [
        [
            r["gantry_id"],
            r["location"],
            r["status"],
            r["match_source"],
            "" if r["distance_m"] is None else f"{r['distance_m']:.3f}",
            "" if r["shp_record"] is None else r["shp_record"],
            "stale" if r.get("stale") else "",
        ]
        for r in result["spine"]
    ]
    _write_csv(args.out_csv, csv_header, csv_rows)

    with open(args.report, "w", encoding="utf-8") as fh:
        fh.write(report)

    print(
        f"erp_join: matched={counts[MATCHED]} ambiguous={counts[AMBIGUOUS]} "
        f"unplaced={counts[UNPLACED]} crosswalked={counts[CROSSWALKED]} "
        f"archive={counts[ARCHIVE]}"
    )
    print(f"spine rows: {len(result['spine'])}  crosswalk seed rows: {len(seed_ids)}  geometry_hash: {geom_hash}")
    print(f"wrote {args.out_json}  {args.out_csv}  {args.crosswalk}  {args.report}")


def _mirror_nonempty_count(features):
    c = 0
    for f in features:
        pairs = dict(_MIRROR_TH_RE.findall(f.get("properties", {}).get("Description", "")))
        if pairs.get("GNTRY_NUM", "").strip():
            c += 1
    return c


def _mirror_numeric_count(features):
    s = set()
    for f in features:
        pairs = dict(_MIRROR_TH_RE.findall(f.get("properties", {}).get("Description", "")))
        v = pairs.get("GNTRY_NUM", "").strip()
        if re.fullmatch(r"\d+", v):
            s.add(int(v))
    return len(s)


if __name__ == "__main__":
    main()
