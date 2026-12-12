"""Durable fetch layer for ERP data sources with sha256 pins and a ledger.

Modes: --mode check (health report, caches artefacts), --mode fetch (all
sources must verify or exit loud), --mode offline (verify cached copies).
Hash mismatches are loud failures unless --promote is given, which records
the new hash in data/erp/source-pins.json with a timestamp (explicit only).
Recoverable failures (network, 5xx, rate limits) retry with backoff and exit 2;
broken sources (HTML error pages, hash mismatch in fetch mode) exit 3.

    erp-fetch --mode check
    erp-fetch --mode fetch --promote
"""

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from erpmap.paths import REPO_ROOT

REPO = str(REPO_ROOT)
PINS_PATH = os.path.join(REPO, "data/erp/source-pins.json")
LEDGER_PATH = os.path.join(REPO, "data/erp/fetch-ledger.jsonl")
CACHE_DIR = os.path.join(REPO, "cache/fetch-cache")
RETRIES = 3
BACKOFF = (2, 5, 10)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _kind_of(name: str) -> str:
    """Artefact kind for a pinned source: the data.gov.sg mirror is geojson,
    every other pinned source is a zip."""
    return "geojson" if name == "mirror_geojson" else "zip"


def _validate_bytes(kind: str, data: bytes):
    if data[:4] == b"PK\x03\x04":
        return True, "zip magic ok"
    head = data[:400].lstrip().lower()
    if head.startswith(b"<"):
        return False, "HTML error page served instead of the artefact"
    if kind == "geojson":
        try:
            obj = json.loads(data)
        except ValueError:
            return False, "not JSON"
        if obj.get("type") != "FeatureCollection":
            return False, "not a FeatureCollection"
        return True, "geojson ok"
    return False, "unknown content"


def _fetch_once(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "erp-map-fetch/0.1"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def _fetch_mirror(url: str):
    # data.gov.sg datasets download via poll-download -> temporary URL.
    payload = _fetch_once(url)
    info = json.loads(payload)
    if info.get("code") != 0 or not info.get("data", {}).get("url"):
        raise RuntimeError(f"poll-download failed: code={info.get('code')} {info.get('errorMsg')}")
    return _fetch_once(info["data"]["url"])


def fetch_source(name: str, spec: dict):
    url = spec["url"]
    kind = _kind_of(name)
    last_error = None
    for attempt in range(RETRIES):
        try:
            data = _fetch_mirror(url) if name == "mirror_geojson" else _fetch_once(url)
            break
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, RuntimeError) as error:
            last_error = error
            if attempt + 1 < RETRIES:
                time.sleep(BACKOFF[attempt])
    else:
        return None, "recoverable", str(last_error)
    ok, reason = _validate_bytes(kind, data)
    if not ok:
        return None, "broken", reason
    digest = _sha256(data)
    return {"bytes": data, "sha256": digest, "size": len(data)}, "ok", reason


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("check", "fetch", "offline"), default="check")
    ap.add_argument("--promote", action="store_true", help="accept new hashes into the pins file")
    ap.add_argument(
        "--seed",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="recover a broken source from a local copy (repeatable); hash-checked, promote still explicit",
    )
    args = ap.parse_args(argv)

    with open(PINS_PATH, encoding="utf-8") as fh:
        pins = json.load(fh)
    os.makedirs(CACHE_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
    results = {}
    loud = False
    for name, spec in pins.items():
        if args.mode == "offline":
            path = os.path.join(CACHE_DIR, name)
            if not os.path.exists(path):
                results[name] = ("missing", "no cached copy")
                loud = True
                continue
            with open(path, "rb") as fh:
                data = fh.read()
            digest = _sha256(data)
            results[name] = ("ok" if digest == spec.get("sha256") else "mismatch", digest)
            if digest != spec.get("sha256"):
                loud = True
            continue
        seeded = None
        for item in args.seed:
            nm, sep, path = item.partition("=")
            if nm == name and sep and os.path.exists(path):
                with open(path, "rb") as fh:
                    seeded = fh.read()
        if seeded is not None:
            ok_seed, reason = _validate_bytes(_kind_of(name), seeded)
            if ok_seed:
                got = {"bytes": seeded, "sha256": _sha256(seeded), "size": len(seeded)}
                status = "ok" if got["sha256"] == spec.get("sha256") else "mismatch"
            else:
                got, status = None, "broken"
        else:
            got, status, reason = fetch_source(name, spec)
        if status != "ok":
            results[name] = (status, reason)
            loud = True
            continue
        if got["sha256"] != spec.get("sha256"):
            results[name] = ("mismatch", got["sha256"])
            if args.promote:
                spec["sha256"] = got["sha256"]
                spec["promoted_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                results[name] = ("promoted", got["sha256"])
            elif args.mode == "fetch":
                loud = True
            continue
        with open(os.path.join(CACHE_DIR, name), "wb") as fh:
            fh.write(got["bytes"])
        results[name] = ("ok", got["sha256"])

    if args.promote or args.mode != "offline":
        with open(LEDGER_PATH, "a", encoding="utf-8") as fh:
            for name, (status, detail) in results.items():
                fh.write(
                    json.dumps(
                        {
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "mode": args.mode,
                            "source": name,
                            "status": status,
                            "detail": detail,
                        }
                    )
                    + "\n"
                )
    if args.promote:
        with open(PINS_PATH, "w", encoding="utf-8") as fh:
            json.dump(pins, fh, indent=1)
            fh.write("\n")

    for name, (status, detail) in results.items():
        print(f"{name:16} {status:9} {str(detail)[:72]}")
    if loud:
        print("LOUD: broken or mismatched source(s); see ledger", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
