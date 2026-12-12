"""Propose crosswalk placements for seeded gantries using OSM corroboration.

Deterministic curation aid: pairs each shapefile gantry line with a nearby
OpenStreetMap toll_gantry node (independent source, ODbL), then ranks the
corroborated lines against hand-checked geographic anchors for each rates
gantry id. Proposals only: nothing is written to the crosswalk here; a human
approves proposals and fills data/erp/crosswalk.csv (evidence, reviewed_on),
then erp-join consumes it.

    erp-curate --sf-dir /tmp/erp-recon/sf/ERPGantry_Sep2026

Writes data/erp/curation-proposals.csv and prints the top candidates per
gantry. OSM nodes are fetched once and cached under /tmp for re-runs; the
cache path and fetch time are recorded in the proposal output.
"""

import argparse
import csv
import json
import os
import time
import urllib.parse
import urllib.request

from erpmap.paths import REPO_ROOT
from erpmap.pipeline import join as J

REPO = str(REPO_ROOT)
OSM_CACHE = "/tmp/erp-osm-toll-gantry.json"
OSM_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
OSM_QUERY = (
    '[out:json][timeout:60];area["ISO3166-1"="SG"][admin_level=2]->.sg;'
    '(node["highway"="toll_gantry"](area.sg););out tags center;'
)
PAIR_M = 60.0
ANCHOR_M = 600.0
TOP = 3


def load_osm_nodes():
    if os.path.exists(OSM_CACHE):
        with open(OSM_CACHE, encoding="utf-8") as fh:
            cache = json.load(fh)
        return [(n["id"], n["lon"], n["lat"]) for n in cache["nodes"]], cache["fetched_at"]
    payload = None
    last_error = None
    for url in OSM_URLS:
        for _ in range(2):
            try:
                data = urllib.parse.urlencode({"data": OSM_QUERY}).encode()
                req = urllib.request.Request(url, data=data, headers={"User-Agent": "erp-map-curation/0.1"})
                with urllib.request.urlopen(req, timeout=90) as resp:
                    payload = json.loads(resp.read())
                break
            except Exception as error:  # transient overpass failures; mirrors differ
                last_error = error
                time.sleep(5)
        if payload is not None:
            break
    if payload is None:
        raise SystemExit(f"OSM fetch failed on all mirrors: {last_error}")
    nodes = [
        {"id": e["id"], "lon": e["lon"], "lat": e["lat"]}
        for e in payload.get("elements", [])
        if e.get("type") == "node"
    ]
    fetched_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(OSM_CACHE, "w", encoding="utf-8") as fh:
        json.dump({"fetched_at": fetched_at, "nodes": nodes}, fh)
    return [(n["id"], n["lon"], n["lat"]) for n in nodes], fetched_at


def midpoint(line):
    n = len(line)
    return (sum(p[0] for p in line) / n, sum(p[1] for p in line) / n)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--sf-dir", default="/tmp/erp-recon/sf/ERPGantry_Sep2026")
    cli.add_argument("--rates", default=os.path.join(REPO, "data/erp/gantry-rates-2026-11-23.json"))
    cli.add_argument("--anchors", default=os.path.join(REPO, "data/erp/curation-anchors.csv"))
    cli.add_argument("--out", default=os.path.join(REPO, "data/erp/curation-proposals.csv"))
    cli.add_argument("--joined", default=os.path.join(REPO, "data/erp/gantry-joined-2026-11-23.csv"))
    args = cli.parse_args()

    records, _ = J._parse_shapefile(args.sf_dir)
    nodes, fetched_at = load_osm_nodes()
    print(f"shapefile records: {len(records)}  osm nodes: {len(nodes)} (fetched {fetched_at})")

    # Collision guard: shapefile records already attached to ANY matched spine
    # gantry (auto or curated crosswalk) belong to that gantry; curated
    # proposals must not reuse them. Only TYP_CD=P records are ERP gantries.
    auto_recs = set()
    if os.path.exists(args.joined):
        with open(args.joined, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r["status"] == "matched" and r["shp_record"]:
                    auto_recs.add(int(r["shp_record"]))
    print(f"attached records excluded from proposals: {len(auto_recs)}")

    osm_by_recno = {}
    for recno, line, _dbf in records:
        mx, my = midpoint(line)
        best = None
        for oid, lon, lat in nodes:
            d = ((mx - lon) ** 2 + (my - lat) ** 2) ** 0.5 * 111320.0
            if d <= PAIR_M and (best is None or d < best[1]):
                best = (oid, d)
        if best:
            osm_by_recno[recno] = best
    print(f"corroborated lines (OSM node within {PAIR_M:.0f} m): {len(osm_by_recno)} of {len(records)}")

    locations = {}
    with open(args.rates, encoding="utf-8") as fh:
        for gid, gtry in json.load(fh)["gantries"].items():
            locations[int(gid)] = gtry.get("location") or gtry.get("table") or ""

    rows = []
    with open(args.anchors, newline="", encoding="utf-8") as fh:
        for anchor in csv.DictReader(fh):
            gid = int(anchor["gantry_id"])
            alon, alat = float(anchor["lon"]), float(anchor["lat"])
            cands = []
            for recno, line, _dbf in records:
                if recno in auto_recs:
                    continue
                if (_dbf.get("TYP_CD") or "").strip() != "P":
                    continue
                mx, my = midpoint(line)
                d = ((mx - alon) ** 2 + (my - alat) ** 2) ** 0.5 * 111320.0
                if d <= ANCHOR_M:
                    oid, pd = osm_by_recno.get(recno, ("", 0.0))
                    cands.append((d, recno, oid, pd, mx, my))
            cands.sort(key=lambda c: c[0])
            for rank, (d, recno, oid, pd, mx, my) in enumerate(cands[:TOP], 1):
                rows.append(
                    {
                        "gantry_id": gid,
                        "location": locations.get(gid, ""),
                        "rank": rank,
                        "shp_record": recno,
                        "dist_anchor_m": f"{d:.1f}",
                        "osm_id": oid,
                        "osm_pair_m": f"{pd:.1f}",
                        "midpoint": f"{mx:.6f},{my:.6f}",
                        "anchor": f"{alon:.4f},{alat:.4f}",
                    }
                )
            if not cands:
                rows.append(
                    {
                        "gantry_id": gid,
                        "location": locations.get(gid, ""),
                        "rank": 0,
                        "shp_record": "",
                        "dist_anchor_m": "",
                        "osm_id": "",
                        "osm_pair_m": "",
                        "midpoint": "",
                        "anchor": f"{alon:.4f},{alat:.4f}",
                    }
                )

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)

    for gid in sorted({r["gantry_id"] for r in rows}):
        top = [r for r in rows if r["gantry_id"] == gid and r["rank"] == 1]
        if top:
            t = top[0]
            print(
                f"{gid:>3} {t['dist_anchor_m'] or '----':>7} m  "
                f"rec={t['shp_record'] or '-':>4}  osm={t['osm_id'] or '-':>10}  "
                f"{t['location'][:48]}"
            )
        else:
            print(f"{gid:>3}  no candidate")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
