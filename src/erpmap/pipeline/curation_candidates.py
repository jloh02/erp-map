import collections
import csv
import json
import math

from erpmap.pipeline import join as J


def main():
    records, _ = J._parse_shapefile("/tmp/erp-recon/sf/ERPGantry_Sep2026")
    by_rec = {r[0]: (r[1], r[2]) for r in records}
    with open("data/erp/gantry-joined-2026-11-23.csv") as fh:
        joined = list(csv.DictReader(fh))
    with open("data/erp/gantry-rates-2026-11-23.json") as fh:
        rates = json.load(fh)["gantries"]
    with open("data/erp/curation-anchors.csv") as fh:
        anchors = {int(r["gantry_id"]): (float(r["lon"]), float(r["lat"])) for r in csv.DictReader(fh)}
    with open("/tmp/erp-osm-toll-gantry.json") as fh:
        osm = json.load(fh)["nodes"]
    TOKENS = ["CTE", "PIE", "AYE", "ECP", "KPE", "BKE"]

    def mid(line):
        n = len(line)
        return (sum(p[0] for p in line) / n, sum(p[1] for p in line) / n)

    def bearing(line):
        (x0, y0), (x1, y1) = line[0], line[-1]
        return math.degrees(math.atan2(x1 - x0, y1 - y0)) % 360

    def dist(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1]) * 111320.0

    tok = collections.defaultdict(set)
    for row in joined:
        if row["status"] != "matched" or not row["shp_record"]:
            continue
        rd = (by_rec[int(row["shp_record"])][1].get("RD_CD") or "").strip()
        name = row["location"].upper()
        for t in TOKENS:
            if t in name:
                tok[t].add(rd)

    with open("data/erp/crosswalk.csv") as fh:
        pending = [r["gantry_id"] for r in csv.DictReader(fh) if not r["shp_record"].strip()]
    for gid_s in pending:
        gid = int(gid_s)
        name = rates.get(str(gid), {}).get("location", "")
        codes = set()
        for t in TOKENS:
            if t in name.upper():
                codes |= tok[t]
        anc = anchors.get(gid)
        cands = []
        for recno, (line, dbf) in by_rec.items():
            if (dbf.get("TYP_CD") or "").strip() != "P":
                continue
            rd = (dbf.get("RD_CD") or "").strip()
            if codes and rd not in codes:
                continue
            m = mid(line)
            d = dist(m, anc) if anc else 9e9
            osm_ok = any(dist(m, (o["lon"], o["lat"])) <= 60 for o in osm)
            cands.append((d, recno, rd, osm_ok, round(bearing(line), 1)))
        cands.sort()
        print(f"{gid:>3} {name[:44]:44} codes={sorted(codes) if codes else 'ALL'}")
        for d, recno, rd, osm_ok, bear in cands[:4]:
            print(f"      rec={recno:>4} d={d:6.1f}m rd={rd or '-':<8} osm={osm_ok} bearing={bear}")


if __name__ == "__main__":
    main()
