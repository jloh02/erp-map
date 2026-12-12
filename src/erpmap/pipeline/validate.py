"""Validate stage: re-run the join in a scratch directory and compare against
the previous run's report, so semantic drift is caught loudly without ever
touching the curated crosswalk or the published outputs.

Checks: scratch join succeeds; status counts equal the previous report;
spine total invariant; no shapefile record attached to two matched gantries;
curated crosswalk byte-identical before/after; shapefile file hashes equal the
previous report's provenance. Writes cache/validate-<ts>.md and exits 0/1.

    erp-validate
"""

import argparse
import csv
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

from erpmap.paths import REPO_ROOT

REPO = str(REPO_ROOT)
STATUSES = ("matched", "ambiguous", "unplaced", "crosswalked", "archive")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _counts_from_report(path):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    counts = {}
    for status in STATUSES:
        m = re.search(r"\|\s*" + status + r"\s*\|\s*(\d+)\s*\|", text)
        counts[status] = int(m.group(1)) if m else None
    return counts


def _sf_hashes_from_report(path):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    out = {}
    for m in re.finditer(r"\|\s*shapefile_files (Gantry\.\w+)\s*\|\s*`([0-9a-f]{64})`\s*\|", text):
        out[m.group(1)] = m.group(2)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rates", default=os.path.join(REPO, "data/erp/gantry-rates-2026-11-23.json"))
    ap.add_argument(
        "--sf-dir",
        default=None,
        help="extracted shapefile dir (required unless cache extraction exists; volatile /tmp defaults are forbidden)",
    )
    ap.add_argument("--mirror", default=None, help="mirror GeoJSON path (required unless cache extraction exists)")
    ap.add_argument("--crosswalk", default=os.path.join(REPO, "data/erp/crosswalk.csv"))
    ap.add_argument("--prev-report", default=os.path.join(REPO, "notes/erp-join-report.md"))
    args = ap.parse_args(argv)

    cache_sf = os.path.join(REPO, "cache/fetch-cache/extracted-sf/ERPGantry_Sep2026")
    cache_mirror = os.path.join(REPO, "cache/fetch-cache/mirror.json")
    if args.sf_dir is None:
        if os.path.isdir(cache_sf):
            args.sf_dir = cache_sf
        else:
            print(
                "volatile /tmp defaults are forbidden; pass --sf-dir or populate cache/fetch-cache/extracted-sf",
                file=sys.stderr,
            )
            return 3
    if args.mirror is None:
        if os.path.exists(cache_mirror):
            args.mirror = cache_mirror
        else:
            print(
                "volatile /tmp defaults are forbidden; pass --mirror or populate cache/fetch-cache/mirror.json",
                file=sys.stderr,
            )
            return 3

    reasons = []
    prev_counts = _counts_from_report(args.prev_report)
    prev_sf = _sf_hashes_from_report(args.prev_report)
    cw_hash_before = _sha256(args.crosswalk)

    scratch = tempfile.mkdtemp(prefix="erp-validate-")
    try:
        for name in ("Gantry.shp", "Gantry.shx", "Gantry.dbf", "Gantry.prj"):
            shutil.copy2(os.path.join(args.sf_dir, name), os.path.join(scratch, name))
        shutil.copy2(args.mirror, os.path.join(scratch, "mirror.json"))
        shutil.copy2(args.rates, os.path.join(scratch, "rates.json"))
        shutil.copy2(args.crosswalk, os.path.join(scratch, "crosswalk.csv"))

        for name, want in prev_sf.items():
            got = _sha256(os.path.join(scratch, name))
            if got != want:
                reasons.append(f"shapefile drift: {name} hash {got[:12]} != report {want[:12]}")

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "erpmap.pipeline.join",
                "--rates",
                os.path.join(scratch, "rates.json"),
                "--sf-dir",
                scratch,
                "--mirror",
                os.path.join(scratch, "mirror.json"),
                "--crosswalk",
                os.path.join(scratch, "crosswalk.csv"),
                "--out-json",
                os.path.join(scratch, "joined.json"),
                "--out-csv",
                os.path.join(scratch, "joined.csv"),
                "--report",
                os.path.join(scratch, "report.md"),
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if proc.returncode != 0:
            reasons.append(f"scratch join failed: {proc.stderr.strip()[:200]}")
            new_counts = {s: None for s in STATUSES}
        else:
            new_counts = _counts_from_report(os.path.join(scratch, "report.md"))
            for status in STATUSES:
                if new_counts[status] != prev_counts[status]:
                    reasons.append(f"count drift: {status} {prev_counts[status]} -> {new_counts[status]}")

            repo_csv = os.path.join(REPO, "data/erp/gantry-joined-2026-11-23.csv")
            if os.path.exists(repo_csv):

                def match_set(path):
                    with open(path, newline="") as fh:
                        return {
                            (r["gantry_id"], r["shp_record"])
                            for r in csv.DictReader(fh)
                            if r["status"] == "matched" and r["shp_record"]
                        }

                only_repo = match_set(repo_csv) - match_set(os.path.join(scratch, "joined.csv"))
                only_scratch = match_set(os.path.join(scratch, "joined.csv")) - match_set(repo_csv)
                if only_repo or only_scratch:
                    reasons.append(
                        f"matched-set drift: only-repo={sorted(only_repo)[:6]} only-scratch={sorted(only_scratch)[:6]}"
                    )

            with open(os.path.join(scratch, "joined.csv"), newline="") as fh:
                rows = list(csv.DictReader(fh))
            spine = sum(1 for r in rows if r["status"] != "archive")
            attached = {}
            for r in rows:
                if r["status"] == "matched" and r["shp_record"]:
                    attached.setdefault(r["shp_record"], []).append(r["gantry_id"])
            dupes = {k: v for k, v in attached.items() if len(v) > 1}
            if dupes:
                reasons.append(f"double attachment: {dupes}")
            total_check = prev_counts.get("matched") and sum(v for k, v in prev_counts.items() if k != "archive")
            if total_check is not None and spine != total_check:
                reasons.append(f"spine invariant: scratch spine {spine} != previous {total_check}")

        cw_hash_after = _sha256(args.crosswalk)
        if cw_hash_before != cw_hash_after:
            reasons.append("curated crosswalk was modified by validation")

        verdict = "PASS" if not reasons else "FAIL"
        ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        out = os.path.join(REPO, "cache", f"validate-{ts}.md")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(f"# Validate run {ts}\n\nVerdict: **{verdict}**\n\n")
            fh.write(f"Previous counts: {prev_counts}\nScratch counts: {new_counts}\n\n")
            if reasons:
                fh.write("## Reasons\n\n")
                for r in reasons:
                    fh.write(f"- {r}\n")
            else:
                fh.write("All checks passed: counts stable, invariants hold, crosswalk untouched.\n")
        print(verdict)
        for r in reasons:
            print(" -", r)
        print("report:", out)
        return 0 if verdict == "PASS" else 1
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
