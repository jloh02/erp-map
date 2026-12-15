#!/usr/bin/env python3
"""erp_pdf_rates.py - parse the LTA 1PCU base ERP rate PDF into per-gantry schedules.

Standard library only, deterministic (byte-identical output for identical input).
This is the "worker_1" piece of the ERP ingestion pipeline: it turns the LTA
DataMall static "ERP Rates" dataset (a single PDF) into a machine-readable map of
base rates keyed by gantry id, ready to be joined onto gantry geometry produced by
erp_shapefile.py.

Sources (all public LTA / DataMall):
  * "ERP Rates" static dataset - PCU base-rate table, effective 23 Nov 2026.
    ZIP  : https://datamall.lta.gov.sg/content/dam/datamall/datasets/Facts_Figures/Traffic_and_Trips/ERP%20Rates.zip
    PDF  : 1PCU_ERP_Rates_Report.pdf (inside the ZIP)
  * "ERP Gantry" static dataset - line geometry, quarterly (Sep 2026) - handled by
    erp_shapefile.py, not this module.

Licensing: use of LTA's datasets on DataMall constitutes acceptance of LTA's Terms
of Use. The static tables are free for public / third-party use under those terms.

Day-type hardening: the published artefact carries a ``day_rules`` block (Sundays
and public holidays free, the Saturday suspension with its LTA citation, the
holiday-eve 13:00 early close) so renderers can state weekend policy without
inventing zero-rate slots. A populated non-weekday column block - e.g. resumed
Orchard Saturday charging - hard-fails the parse with
``UnexpectedDayTypeBlockError`` instead of being silently dropped; see
``_gate_day_type_blocks``.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import urllib.request
import zipfile
from collections import defaultdict

# --------------------------------------------------------------------------- #
# Provenance
# --------------------------------------------------------------------------- #
DATASET_NAME = "LTA ERP Rates (1PCU base-rate table)"
ZIP_URL = "https://datamall.lta.gov.sg/content/dam/datamall/datasets/Facts_Figures/Traffic_and_Trips/ERP%20Rates.zip"
ZIP_SHA256 = "e1fdf3428f2f05aeb8b47b781d8376c273b0d0c235330a89500be83e6be67b2d"
PDF_NAME_IN_ZIP = "1PCU_ERP_Rates_Report.pdf"
PDF_SHA256 = "a7b8bb19b5d272e0554a9eb88097742a66bd3390ba46421a1bff10ff65497312"
EFFECTIVE_DATE = "2026-11-23"

ATRIBUTION = (
    "Rates reproduced from the LTA DataMall static 'ERP Rates' dataset (1PCU base-"
    "rate table, with effect from 23 Nov 2026). Public data, free for third-party "
    "use under LTA's DataMall Terms of Use; re-use attributed to LTA. Rates are "
    "not live - they change only when LTA publishes (quarterly review plus ad-hoc "
    "revisions). Sundays and public holidays are FREE. ERP gantries are decommissioned "
    "from 1 Jan 2027 (ERP 2 / GNSS), so this by-gantry view is time-stamped."
)

# --------------------------------------------------------------------------- #
# PDF object model + content-stream interpreter
# --------------------------------------------------------------------------- #
_NUM_RE = re.compile(rb"(\d+)\s+\d+\s+R")
_OBJ_RE = re.compile(rb"(\d+)\s+(\d+)\s+obj\s*(.*?)\s*endobj", re.S)
_STREAM_RE = re.compile(rb"stream\r?\n(.*)endstream", re.S)
_CONTENT_RE = re.compile(rb"/Contents\s+(\d+)\s+\d+\s+R")
_OP_RE = re.compile(rb"[A-Za-z]{1,2}")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _nums_before(toks, k, count):
    """Read up to `count` numeric operands that immediately precede the operator at k."""
    vals, j = [], k - 1
    while j >= 0 and len(vals) < count:
        if toks[j][0] == "num":
            vals.append(toks[j][1])
        j -= 1
    vals.reverse()
    return vals


def _arr_text(arr: bytes) -> str:
    parts = re.findall(rb"\((?:[^()\\]|\\.|\([^)]*\))*\)", arr)
    return "".join(p.decode("latin1")[1:-1] for p in parts)


class PDFText:
    """Extract (page, x, y, text) via a hand-written content-stream interpreter.

    Handles cm / q / Q / BT / Td / TD / Tf / T* / Tm / Tj / TJ. Coordinates are the
    text-matrix translation (ex, ey), which gives clean, well-clustered positions.
    """

    def __init__(self, data: bytes):
        self.raw = data
        self.objs: dict[int, bytes] = {}
        for m in _OBJ_RE.finditer(data):
            self.objs[int(m.group(1))] = m.group(3)

    def _deref(self, token: bytes) -> bytes:
        m = _NUM_RE.search(token.strip())
        if not m:
            return token.strip()
        return self.objs.get(int(m.group(1)), b"")

    def _pages(self):
        return [n for n in self.objs if b"/MediaBox" in self.objs.get(n, b"") and b"/Kids" not in self.objs.get(n, b"")]

    def _streams(self, page_obj: bytes):
        cont = _CONTENT_RE.search(page_obj)
        if not cont:
            return []
        return [self._deref(cont.group(0))]

    @staticmethod
    def _decompress_str(s: bytes) -> bytes:
        m = _STREAM_RE.search(s)
        if not m:
            return b""
        return _zlib_decompress(m.group(1).rstrip(b"\r\n"))

    @staticmethod
    def _matmul(a, b):
        (a1, b1, c1, d1, e1, f1) = a
        (a2, b2, c2, d2, e2, f2) = b
        return (
            a1 * a2 + c1 * b2,
            b1 * a2 + d1 * b2,
            a1 * c2 + c1 * d2,
            b1 * c2 + d1 * d2,
            a1 * e2 + c1 * f2 + e1,
            b1 * e2 + d1 * f2 + f1,
        )

    @staticmethod
    def _tokenize(dec: bytes):
        toks, i, n = [], 0, len(dec)
        while i < n:
            c = dec[i : i + 1]
            if c.isspace():
                i += 1
                continue
            if c == b"%":
                j = dec.find(b"\n", i)
                i = (j + 1) if j != -1 else n
                continue
            if c in (b"(", b"["):
                open_ch, close_ch = c, b")" if c == b"(" else b"]"
                depth, j = 1, i + 1
                while j < n and depth:
                    ch = dec[j : j + 1]
                    if ch == b"\\":
                        j += 2
                        continue
                    if ch == open_ch:
                        depth += 1
                    elif ch == close_ch:
                        depth -= 1
                    j += 1
                toks.append(("arr", dec[i:j]))
                i = j
                continue
            if c.isdigit() or c in b"+-.":
                j = i
                while j < n and (dec[j : j + 1].isdigit() or dec[j : j + 1] in b"+-."):
                    j += 1
                with contextlib.suppress(ValueError):
                    toks.append(("num", float(dec[i:j].decode("latin1"))))
                i = j
                continue
            m = _OP_RE.match(dec[i:])
            if m:
                toks.append(("op", m.group(0).decode("latin1")))
                i += len(m.group(0))
                continue
            i += 1
        return toks

    def extract(self):
        """Return list of (page_index, x, y, text) using text-matrix coords."""
        out = []
        for pn, n in enumerate(self._pages()):
            page_obj = self.objs.get(n, b"")
            cm = (1, 0, 0, 1, 0, 0)
            cm_stack = []
            tm = (1, 0, 0, 1, 0, 0)
            for s in self._streams(page_obj):
                dec = self._decompress_str(s)
                toks = self._tokenize(dec)
                ntok = len(toks)
                k = 0
                while k < ntok:
                    kind, val = toks[k]
                    if kind != "op":
                        k += 1
                        continue
                    if val == "cm":
                        v = _nums_before(toks, k, 6)
                        if len(v) == 6:
                            cm = tuple(v)
                    elif val == "q":
                        cm_stack.append(cm)
                    elif val == "Q":
                        cm = cm_stack.pop() if cm_stack else cm
                    elif val == "BT":
                        tm = (1, 0, 0, 1, 0, 0)
                    elif val in ("Td", "TD"):
                        v = _nums_before(toks, k, 2)
                        if len(v) >= 2:
                            tm = self._matmul(tm, (1, 0, 0, 1, v[0], v[1]))
                    elif val == "Tm":
                        v = _nums_before(toks, k, 6)
                        if len(v) == 6:
                            tm = tuple(v)
                    elif val in ("Tf", "Ts", "T*", '"', "'"):
                        pass
                    elif val in ("Tj", "TJ") and k >= 1 and toks[k - 1][0] == "arr":
                        text = _arr_text(toks[k - 1][1])
                        out.append((pn, tm[4], tm[5], text))
                    k += 1
        return out


def _zlib_decompress(body: bytes) -> bytes:
    import zlib

    return zlib.decompress(body)


# --------------------------------------------------------------------------- #
# Table reconstruction
# --------------------------------------------------------------------------- #
_NUMSET_RE = re.compile(r"^\d{1,2}([,\uff0c\s]*\d{1,2})*$")
_TIME_RE = re.compile(r"^\d{2}:\d{2} - \d{2}:\d{2}$")
_RATE_RE = re.compile(r"^\s*\$\s*([\d.]+)")
_REFER_RE = re.compile(r"^Refer\s+to\s+(\d+)$", re.I)
# Day-type column-block headers printed above the gantry-number row ("Weekdays",
# "Saturdays", ...). Full-token match only, so note lines never qualify.
_DAY_HEADER_RE = re.compile(r"^(weekdays?|saturdays?|sundays?|public\s+holidays?)$", re.I)

# Words to drop from wrapped location-text reconstruction.
_STOP = {
    "gantry",
    "no",
    "refer",
    "to",
    "weekdays",
    "saturdays",
    "time",
    "ave",
    "southbound",
    "northbound",
    "road",
    "and",
    "before",
    "after",
    "into",
    "tunnel",
    "exit",
    "bound",
    "slip",
}


def _cluster_rows(points, threshold=6.0):
    """Points are (x, y, text); rows grouped by y (descending -> rows read top-down)."""
    rows = []
    for x, y, t in sorted(points, key=lambda r: -r[1]):
        if rows and abs(y - rows[-1][0]) <= threshold:
            rows[-1][1].append((x, t))
        else:
            rows.append([y, [(x, t)]])
    return rows


def _gantry_row(rows):
    """The gantry-number row: the row with the most number-set / "Refer to N" tokens."""
    grow, best = None, 0
    for r in rows:
        cnt = sum(1 for _, t in r[1] if _NUMSET_RE.match(t) or _REFER_RE.match(t))
        if cnt > best:
            best, grow = cnt, r
    return grow


def _slot_key_min(t):
    hh, mm = t.split(":")
    return int(hh) * 60 + int(mm)


def _slots_from_table(page_pts, table_pages):
    """Reconstruct one table's columns from the given pages.

    page_pts: {page: [(x, y, text), ...]}.
    Returns list of column dicts, or None if no table is found.
    """
    all_pts = []
    for p in table_pages:
        all_pts.extend(page_pts.get(p, []))
    rows = _cluster_rows(all_pts)

    time_x = sorted({round(c[0]) for r in rows for c in r[1] if _TIME_RE.match(c[1])})
    if not time_x:
        return None

    # gantry-number row: row with the most number-set / "Refer to N" header tokens.
    grow = _gantry_row(rows)
    if not grow:
        return None

    centers = [(round(x), t) for x, t in grow[1] if _NUMSET_RE.match(t) or _REFER_RE.match(t)]
    if not centers:
        return None

    # slot -> {center_x: rate}
    slot_rates = defaultdict(dict)
    for _, cells in rows:
        time_cells = [c for c in cells if _TIME_RE.match(c[1])]
        if not time_cells:
            continue
        slot = time_cells[0][1]
        for x, t in cells:
            m = _RATE_RE.match(t)
            if not m:
                continue
            cx = min((c for c, _ in centers), key=lambda c: abs(c - x))
            slot_rates[slot][cx] = round(float(m.group(1)), 2)

    cols = []
    for cx, header in centers:
        ref = None
        m = _REFER_RE.match(header)
        if m:
            ref = int(m.group(1))
        number_match = _NUMSET_RE.match(header)
        schedule = []
        for slot in sorted(slot_rates, key=lambda s: _slot_key_min(s.split(" - ")[0])):
            rate = slot_rates[slot].get(cx)
            start, end = slot.split(" - ")
            schedule.append(
                {
                    "slot": slot,
                    "start": start,
                    "end": end,
                    "base_rate": rate if rate is not None else 0.0,
                }
            )
        cols.append(
            {
                "center_x": cx,
                "header": header,
                "ref_table": ref,
                "gantry_numbers": [int(g) for g in number_match.group(0).split(",")] if number_match else None,
                "schedule": schedule,
                # printed "$" cells mapped to this column (0.0-filled slots above are
                # indistinguishable from absent ones; the gate needs the real count)
                "rate_cells": sum(1 for slot_cells in slot_rates.values() if cx in slot_cells),
            }
        )
    return cols


def _join_pages(table_pages, page_pts):
    """Merge per-page column parses of one multi-page table by column center + slot."""
    merged = None
    for p in table_pages:
        parsed = _slots_from_table(page_pts, [p])
        if not parsed:
            continue
        if merged is None:
            merged = {c["center_x"]: c for c in parsed}
        else:
            for c in parsed:
                base = merged.get(c["center_x"])
                if base is None:
                    merged[c["center_x"]] = c
                    continue
                base["rate_cells"] = base.get("rate_cells", 0) + c.get("rate_cells", 0)
                existing = {s["start"]: s for s in base["schedule"]}
                for s in c["schedule"]:
                    if s["start"] not in existing:
                        base["schedule"].append(s)
                    elif existing[s["start"]]["base_rate"] == 0.0:
                        existing[s["start"]]["base_rate"] = s["base_rate"]
    if merged is None:
        return None
    for c in merged.values():
        c["schedule"].sort(key=lambda s: _slot_key_min(s["start"]))
    return sorted(merged.values(), key=lambda c: c["center_x"])


def _parse_refer_and_factors(page_pts):
    """Gantry->location from the 'Refer #N' tables and vehicle-type factors (page 4)."""
    rows = _cluster_rows(page_pts.get(4, []))

    factors = {}
    refer = {}  # "Refer #N" -> {gantry(int): location(str)}
    current_refer = None

    label_factor = {
        "Motorcycles": "motorcycle",
        "Passenger Cars/Light Goods Vehicles/Taxis": "passenger_car_light_good_taxi",
        "Heavy Goods Vehicles": "heavy_good_vehicle_small_bus",
        "Very Heavy Goods Vehicles": "very_heavy_good_vehicle_big_bus",
    }

    for _, cells in rows:
        left = sorted(cells)[0] if cells else (0, "")
        txt = left[1]

        mref = re.match(r"^Refer\s+#(\d+):$", txt, re.I)
        if mref:
            current_refer = f"Refer #{mref.group(1)}"
            refer.setdefault(current_refer, {})
            continue
        if txt.startswith("Gantry No.") or txt.strip() == "Location":
            continue

        matched = False
        for label, key in label_factor.items():
            if txt.startswith(label):
                rate = 1.0
                for _, t in cells:
                    if "*" in t:
                        fm = re.search(r"\*\s*([\d.]+)", t)
                        if fm:
                            rate = float(fm.group(1))
                    elif "*" not in t and t.strip().lower().startswith("base erp rate"):
                        rate = 1.0
                factors[key] = rate
                matched = True
                break
        if matched:
            continue

        if current_refer is None:
            continue
        nums = [c for c in cells if _NUMSET_RE.match(c[1])]
        locs = [c for c in cells if c[0] > 250]
        if nums and locs:
            num_txt = nums[0][1]
            loc_txt = " ".join(c[1] for c in sorted(locs)).strip()
            for g in num_txt.split(","):
                g = g.strip()
                if g.isdigit():
                    refer[current_refer][int(g)] = loc_txt

    return factors, refer


def _reconstruct_locations(page_pts, table_pages, centers):
    """Best-effort: assign the wrapped header-band tokens to the nearest column centre.

    The band is bounded below by the gantry-number row and above by the section
    header row, which drops the repeated page title (top) and the "Note:" line
    (bottom) that appear on every page.
    """
    pts = []
    for p in table_pages:
        pts.extend(page_pts.get(p, []))
    rows = _cluster_rows(pts)
    center_set = sorted(centers)
    if not center_set:
        return {}

    def nset_count(cells):
        return sum(1 for _, t in cells if _NUMSET_RE.match(t) or _REFER_RE.match(t))

    grow_y = max((y for y, cells in rows if nset_count(cells) >= 3), default=0)
    section_kw = ("Expressways", "Arterial", "Orchard", "Weekdays", "Saturdays")
    sec_y = max(
        (y for y, cells in rows if any(kw in t for _, t in cells for kw in section_kw)),
        default=(grow_y + 60) if grow_y else 0,
    )
    band_lo, band_hi = grow_y, sec_y

    locs = defaultdict(list)
    for y, cells in rows:
        if not (band_lo < y < band_hi):
            continue
        for x, t in cells:
            if _TIME_RE.match(t) or _RATE_RE.match(t) or _NUMSET_RE.match(t):
                continue
            if t.lower() in _STOP:
                continue
            cx = min(center_set, key=lambda c: abs(c - x))
            locs[cx].append(t)
    return {cx: " ".join(dict.fromkeys(ts)) for cx, ts in locs.items()}


# --------------------------------------------------------------------------- #
# Day-type column blocks: detection, resumption gate, day rules
# --------------------------------------------------------------------------- #
class UnexpectedDayTypeBlockError(RuntimeError):
    """A rates PDF tabulates a day type this parser does not support.

    The parser emits exactly one schedule per gantry, typed "weekdays". A
    column block under another day-type header (Saturdays today; whatever LTA
    adds tomorrow) that carries rate cells means the source has started
    tabulating that day type. Shipping it would silently drop those rates, so
    the parse hard-fails instead; see ``_gate_day_type_blocks``.
    """


def _detect_day_type_headers(page_pts, table_pages):
    """Day-type header tokens above the gantry-number row, as [(x, day_type), ...].

    The rates PDF prints headers ("Weekdays", "Saturdays", ...) centred over
    each day-type column block. Rows are read top-down with y increasing
    upwards, so the header band sits strictly above the gantry-number row;
    anything at or below it (notes, footers) never qualifies.
    """
    pts = []
    for p in table_pages:
        pts.extend(page_pts.get(p, []))
    rows = _cluster_rows(pts)
    grow = _gantry_row(rows)
    grow_y = grow[0] if grow else None
    headers = []
    for y, cells in rows:
        if grow_y is not None and y <= grow_y:
            continue
        for x, t in cells:
            m = _DAY_HEADER_RE.match(t)
            if m:
                day = m.group(1).lower()
                if day in ("weekday", "weekdays"):
                    day = "weekdays"
                headers.append((x, day))
    return sorted(headers)


def _gate_day_type_blocks(table_name, cols, page_pts, table_pages):
    """Hard-fail when a column block other than Weekdays carries rate cells.

    Detection mirrors how the parser reads bands: the gantry-number row fixes
    the column centres, the day-type headers above it name each block (each
    column belongs to the nearest header by x), and the printed "$" cells per
    column (``rate_cells``) say whether the block is populated. An empty block
    - the current Saturdays scaffolding - passes; a populated one means LTA has
    resumed or added a day type, and this parser must learn per-day-type
    emission before such a revision can ship.

    Backstop: a column repeating an earlier column's gantry set with printed
    cells fails even when the header band is missing or mislabelled. A repeated
    block is the PDF's only channel for a second day type, so there is no
    benign reading of it.
    """
    headers = _detect_day_type_headers(page_pts, table_pages)
    violations = []
    seen = set()
    for c in cols:
        day = "weekdays"
        if headers:
            _, day = min(headers, key=lambda h: abs(h[0] - c["center_x"]))
        key = ("refer", c["ref_table"]) if c["ref_table"] is not None else ("nos", tuple(c["gantry_numbers"] or ()))
        duplicate = key in seen
        seen.add(key)
        if c["rate_cells"] <= 0:
            continue  # structural scaffolding (today's empty Saturdays block) is fine
        if day != "weekdays":
            violations.append(
                f"column '{c['header']}' (x={c['center_x']}) under the '{day.capitalize()}' header "
                f"carries {c['rate_cells']} rate cell(s)"
            )
        elif duplicate:
            violations.append(
                f"column '{c['header']}' (x={c['center_x']}) repeats an earlier column's gantry "
                f"set with {c['rate_cells']} rate cell(s) and no day-type header to explain it"
            )
    if not violations:
        return
    raise UnexpectedDayTypeBlockError(
        f"{table_name} rate table has a non-weekday column block carrying rates: "
        + "; ".join(violations)
        + ". This parser emits one 'weekdays' schedule per gantry and would silently drop "
        "those rates. Before this revision can ship, teach build_rates() to emit one "
        "schedule per day type (per-gantry day_type records or per-slot day_type), update "
        "day_types_covered and day_rules to match the source, and re-pin the regenerated "
        "artefact."
    )


def _saturdays_block_present(page_pts):
    """True when the PDF prints a Saturdays column header.

    The gate has already ensured any block it heads carries no rates, so this
    only distinguishes "structurally present but empty" from "not tabulated".
    """
    for pages in ([0, 1], [2, 3]):
        if any(day == "saturdays" for _, day in _detect_day_type_headers(page_pts, pages)):
            return True
    return False


def _build_day_rules(saturdays_block_present):
    """The day rules the rates table itself never tabulates.

    Sundays / public holidays / the holiday-eve early close are operational
    policy: the PDF has no channel to carry them, so they are emitted as cited
    rules for renderers to print - never as synthesised zero-rate slots. The
    Saturdays rule combines the cited policy (Orchard suspension, LTA assessing
    resumption) with what this revision's PDF actually shows (an empty
    Saturdays column block vs no block at all).
    """
    datamall_desc = (
        "LTA DataMall 'ERP Rates' dataset description: 'FREE on Sundays and public holidays' (checked 2026-12-15)"
    )
    onemotoring = (
        "LTA OneMotoring, Electronic Road Pricing page, section 'ERP operating hours on "
        "Saturdays, Sundays, public holidays and eve of major public holidays' "
        "(checked 2026-12-15)"
    )
    lta_release = (
        "LTA news release 'Revised ERP Rates from 23 November 2026' (16 Nov 2026), "
        "section 'Managing Congestion in Orchard on Saturdays'"
    )
    if saturdays_block_present:
        saturdays_detail = (
            "No Saturday charging this revision: the CBD rates table carries an empty "
            "Saturdays column block. Orchard Cordon Saturday operations are suspended; "
            "LTA will assess whether to resume ERP operations for the Orchard Cordon on "
            "Saturdays in the next quarter."
        )
    else:
        saturdays_detail = (
            "No Saturday charging this revision: the rates table carries no Saturdays "
            "column block. Orchard Cordon Saturday operations are suspended; LTA will "
            "assess whether to resume ERP operations for the Orchard Cordon on Saturdays."
        )
    return {
        "sundays": {
            "rule": "free",
            "source": f"{datamall_desc}; {onemotoring}: no ERP charges on Sundays",
        },
        "public_holidays": {
            "rule": "free",
            "source": f"{datamall_desc}; {onemotoring}: no ERP charges on public holidays",
        },
        "saturdays": {
            "rule": "no charging",
            "as_of": EFFECTIVE_DATE,
            "detail": saturdays_detail,
            "source": f"{lta_release}; {onemotoring}",
        },
        "holiday_eve": {
            "rule": "early close at 13:00",
            "detail": (
                "ERP stops operating at 1 pm on the eve of New Year's Day, Chinese New "
                "Year, Hari Raya Puasa, Deepavali and Christmas Day. This is an operating "
                "rule, not a truncation of the published schedules."
            ),
            "source": onemotoring,
        },
    }


# --------------------------------------------------------------------------- #
# Top-level build
# --------------------------------------------------------------------------- #
def build_rates(pdf_bytes):
    doc = PDFText(pdf_bytes)
    page_pts = defaultdict(list)
    for pn, x, y, t in doc.extract():
        t = t.strip()
        if t:
            page_pts[pn].append((x, y, t))

    factors, refer = _parse_refer_and_factors(page_pts)

    cbd_cols = _join_pages([0, 1], page_pts)
    exp_cols = _join_pages([2, 3], page_pts)
    if cbd_cols is None and exp_cols is None:
        raise RuntimeError("no rate tables reconstructed from PDF")

    # Resumption gate: a populated non-weekday column block (e.g. resumed
    # Orchard Saturday charging) must fail loudly here, never be dropped by
    # expand() below. Empty blocks (today's Saturdays scaffolding) pass.
    for table_name, cols, pages in (("CBD", cbd_cols, [0, 1]), ("Expressways", exp_cols, [2, 3])):
        if cols:
            _gate_day_type_blocks(table_name, cols, page_pts, pages)

    refer_locations = {}
    for _, table in refer.items():
        for gno, loc in table.items():
            refer_locations[gno] = loc

    # Location header bands for BOTH tables: columns with explicit gantry numbers
    # ("47,49", "48", "60,63,66", ...) take their location from the wrapped header
    # text above them; without this the CBD table's numeric columns shipped their
    # raw column header as the location ("47,49"). "Refer to N" columns resolve
    # through the page-4 refer tables instead (refer_locations, above).
    cbd_centers = {c["center_x"]: c["header"] for c in (cbd_cols or [])}
    cbd_loc = _reconstruct_locations(page_pts, [0, 1], list(cbd_centers))
    exp_centers = {c["center_x"]: c["header"] for c in (exp_cols or [])}
    exp_loc = _reconstruct_locations(page_pts, [2, 3], list(exp_centers))

    def expand(cols, table_name, loc_map):
        out = {}
        seen = set()
        for c in cols:  # cols sorted by center_x: weekday block is always leftmost
            if c["ref_table"] is not None:
                gnos = sorted(refer.get(f"Refer #{c['ref_table']}", {}).keys())
                description = c["header"]
            elif c["gantry_numbers"] is not None:
                gnos = c["gantry_numbers"]
                description = loc_map.get(c["center_x"], c["header"])
            else:
                continue
            for gno in gnos:
                if gno in seen:
                    continue  # leftmost column wins; the gate above has already failed
                    # on any repeat block carrying rates (empty blocks are scaffolding)
                seen.add(gno)
                out[gno] = {
                    "table": table_name,
                    "day_type": "weekdays",  # the gate guarantees only weekday blocks reach here
                    "location": refer_locations.get(gno, description),
                    "schedule": [dict(s) for s in c["schedule"]],
                }
        return out

    cbd_gantries = expand(cbd_cols or [], "CBD", cbd_loc)
    exp_gantries = expand(exp_cols or [], "Expressways", exp_loc)

    return {
        "dataset": DATASET_NAME,
        "pdf_name": PDF_NAME_IN_ZIP,
        "pdf_sha256": PDF_SHA256,
        "source_url": ZIP_URL,
        "effective_date": EFFECTIVE_DATE,
        # the gate above guarantees only weekday blocks survive to here
        "day_types_covered": ["weekdays"],
        "day_rules": _build_day_rules(_saturdays_block_present(page_pts)),
        "public_holidays": "FREE",
        "saturdays": "empty in base table (weekday-only charging this revision)",
        "base_unit": (
            "SGD per gantry passage per PCU (1 PCU = car/taxi/LGV); multiply by vehicle factor for other classes"
        ),
        "time_window_convention": "slot start inclusive, end exclusive (per PDF note)",
        "vehicle_factors": factors,
        "attribution": ATRIBUTION,
        "gantry_count": len(cbd_gantries) + len(exp_gantries),
        "gantries": {**cbd_gantries, **exp_gantries},
    }


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def _download(url, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "erp-map-ingestion/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    if _sha256_bytes(data) != ZIP_SHA256:
        raise SystemExit(f"fatal: zip sha256 mismatch for {url}")
    with open(dest, "wb") as fh:
        fh.write(data)


def fetch_pdf(cache_dir):
    os.makedirs(cache_dir, exist_ok=True)
    zip_path = os.path.join(cache_dir, "ERP_Rates.zip")
    pdf_path = os.path.join(cache_dir, PDF_NAME_IN_ZIP)
    if not os.path.exists(pdf_path):
        if not os.path.exists(zip_path):
            _download(ZIP_URL, zip_path)
        with zipfile.ZipFile(zip_path) as zf, zf.open(PDF_NAME_IN_ZIP) as src, open(pdf_path, "wb") as dst:
            dst.write(src.read())
    with open(pdf_path, "rb") as fh:
        return fh.read()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pdf", help="path to the 1PCU_ERP_Rates_Report.pdf (skips download)")
    ap.add_argument("--cache-dir", default=os.path.expanduser("~/.cache/erp_rates"))
    ap.add_argument("--out", default=None, help="output .json path (default: stdout)")
    ap.add_argument("--csv", default=None, help="output flat .csv path (join-ready rows)")
    args = ap.parse_args(argv)

    if args.pdf:
        with open(args.pdf, "rb") as fh:
            pdf_bytes = fh.read()
    else:
        pdf_bytes = fetch_pdf(args.cache_dir)

    try:
        rates = build_rates(pdf_bytes)
    except UnexpectedDayTypeBlockError as exc:
        raise SystemExit(f"fatal: {exc}") from exc

    if args.csv:
        import csv

        rows = []
        for gno in sorted(rates["gantries"], key=int):
            g = rates["gantries"][gno]
            for s in g["schedule"]:
                rows.append(
                    [gno, g["table"], g["location"], g["day_type"], s["slot"], s["start"], s["end"], s["base_rate"]]
                )
        os.makedirs(os.path.dirname(os.path.abspath(args.csv)), exist_ok=True)
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["gantry_id", "table", "location", "day_type", "slot", "start", "end", "base_rate"])
            w.writerows(rows)
        print(f"wrote {args.csv}  rows={len(rows)}")
        return

    text = json.dumps(rates, indent=2, ensure_ascii=False, sort_keys=True)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        print(f"wrote {args.out}  gantries={rates['gantry_count']}")
    else:
        print(text)


if __name__ == "__main__":
    main()
