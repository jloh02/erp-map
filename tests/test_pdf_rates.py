"""Parser hardening for the rates PDF: the day-type resumption gate, the
day_rules metadata block, and header-band location reconstruction.

The gate fixtures are hand-built one-page PDFs: ``pdf_rates.PDFText`` regex-scans
the raw bytes (no xref parsing, zlib content streams only), so a minimal file
drives ``build_rates`` end to end and the gate is tested against real column
structure rather than mocks. The canary class guards the committed artefact
against policy drift: when a future rates revision lands with a day type beyond
weekdays, these tests fail loudly and force the day-type decision instead of
letting a stale weekday-only claim ship silently.
"""

import json
import tempfile
import unittest
import zlib
from pathlib import Path

from erpmap import paths
from erpmap.pipeline.pdf_rates import (
    EFFECTIVE_DATE,
    UnexpectedDayTypeBlockError,
    build_rates,
    main,
)

REPO = paths.REPO_ROOT
RATES_JSON = REPO / "data" / "erp" / "gantry-rates-2026-11-23.json"

# --------------------------------------------------------------------------- #
# Synthetic rates-table fixtures
# --------------------------------------------------------------------------- #

SLOTS = ["07:00 - 07:05", "07:05 - 07:25", "07:25 - 07:30"]
Y_HEADER = 740  # day-type header band (above the gantry-number row)
Y_LOCATION = 720  # wrapped location-text band (between header and number row)
Y_GROW = 700  # gantry-number row
Y_SLOT0 = 660  # first time row; rows step downwards by 20

# Column layout (x mirrors the real PDF: weekday block left, second block right):
#   headers "Weekdays"@200 / "Saturdays"@520 sit over the two column blocks;
#   each block repeats the same gantry sets ("1,2" and "3"), the way the CBD
#   table repeats its groups under Weekdays and Saturdays.
WEEKDAY_COLUMNS = [
    {"x": 120, "header": "1,2", "rates": {0: "$1.00", 1: "$1.00", 2: "$1.00"}},
    {"x": 220, "header": "3", "rates": {0: "$0.50"}},
]


def _table_items(day_headers, columns, locations=()):
    """Positioned text items for a miniature rates table.

    day_headers: [(x, text), ...] in the header band above the number row.
    locations: [(x, text), ...] wrapped location text between header and number
    row (what _reconstruct_locations assigns to the nearest column centre).
    columns: [{"x", "header", "rates": {slot_index: "$rate"}}, ...] left to right.
    """
    items = [(x, Y_HEADER, text) for x, text in day_headers]
    items.extend((x, Y_LOCATION, text) for x, text in locations)
    for col in columns:
        items.append((col["x"], Y_GROW, col["header"]))
        for idx, slot in enumerate(SLOTS):
            y = Y_SLOT0 - idx * 20
            items.append((40, y, slot))
            rate = col["rates"].get(idx)
            if rate is not None:
                items.append((col["x"], y, rate))
    # de-duplicate (same cell emitted twice is harmless but noisy)
    return list(dict.fromkeys(items))


def _saturday_fixture(second_header="Saturdays", second_populated=True):
    """One weekday block + one repeat block; the repeat block carries rates or not."""
    day_headers = [(200, "Weekdays"), (520, second_header)]
    saturday_rates = {0: "$2.00", 1: "$2.00"} if second_populated else {}
    columns = [
        *WEEKDAY_COLUMNS,
        {"x": 460, "header": "1,2", "rates": dict(saturday_rates)},
        {"x": 560, "header": "3", "rates": dict(saturday_rates)},
    ]
    return _table_items(day_headers, columns)


def _pdf_bytes(items):
    """Minimal one-page PDF carrying (x, y, text) items as positioned Tj ops.

    A NUL sentinel keeps the zlib payload from running into ``endstream`` even
    if the compressed bytes end in CR/LF (zlib.decompress ignores trailing data).
    """
    ops = [f"1 0 0 1 {x:g} {y:g} Tm ({text}) Tj" for x, y, text in items]
    content = "\n".join(ops).encode("latin1")
    stream = zlib.compress(content) + b"\x00"
    parts = [
        b"%PDF-1.4\n",
        b"1 0 obj\n<< /Type /Catalog /Pages 3 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Page /Parent 3 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>\nendobj\n",
        b"3 0 obj\n<< /Type /Pages /Kids [2 0 R] /Count 1 >>\nendobj\n",
        b"4 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n",
        stream,
        b"endstream\nendobj\n",
    ]
    return b"".join(parts)


def _write_fixture_pdf(tmpdir, items):
    path = Path(tmpdir) / "fixture-rates.pdf"
    path.write_bytes(_pdf_bytes(items))
    return str(path)


class SaturdayResumptionGateTests(unittest.TestCase):
    """A populated non-weekday column block must hard-fail, never be dropped."""

    def test_populated_saturday_block_hard_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _write_fixture_pdf(tmp, _saturday_fixture())
            with self.assertRaises(UnexpectedDayTypeBlockError) as ctx:
                build_rates(Path(pdf).read_bytes())
            message = str(ctx.exception)
            self.assertIn("CBD", message)
            self.assertIn("Saturdays", message)
            self.assertIn("rate cell", message)
            # actionable: says what the parser supports and what to do about it
            self.assertIn("weekdays", message)
            self.assertIn("per day type", message)

    def test_populated_unexpected_day_type_block_hard_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _write_fixture_pdf(tmp, _saturday_fixture(second_header="Sundays"))
            with self.assertRaises(UnexpectedDayTypeBlockError) as ctx:
                build_rates(Path(pdf).read_bytes())
            self.assertIn("Sundays", str(ctx.exception))

    def test_empty_saturday_block_parses_and_keeps_leftmost_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _write_fixture_pdf(tmp, _saturday_fixture(second_populated=False))
            rates = build_rates(Path(pdf).read_bytes())
        self.assertEqual(rates["day_types_covered"], ["weekdays"])
        # build_rates keeps int gantry keys in memory; json.dumps stringifies them
        self.assertEqual(sorted(rates["gantries"]), [1, 2, 3])
        for entry in rates["gantries"].values():
            self.assertEqual(entry["day_type"], "weekdays")
            self.assertEqual(entry["table"], "CBD")
        # the weekday block's rates survived intact (proves real parsing, not a stub)
        self.assertEqual([s["base_rate"] for s in rates["gantries"][1]["schedule"]], [1.0, 1.0, 1.0])
        self.assertEqual([s["base_rate"] for s in rates["gantries"][3]["schedule"]], [0.5, 0.0, 0.0])

    def test_duplicate_populated_block_fails_even_without_headers(self):
        """Backstop: no day-type headers, but a repeat block carries rates."""
        with tempfile.TemporaryDirectory() as tmp:
            items = _table_items([], [dict(c) for c in _saturday_fixture_columns()])
            pdf = _write_fixture_pdf(tmp, items)
            with self.assertRaises(UnexpectedDayTypeBlockError) as ctx:
                build_rates(Path(pdf).read_bytes())
            self.assertIn("repeats", str(ctx.exception))

    def test_duplicate_empty_block_falls_back_to_leftmost(self):
        """Empty repeat blocks are scaffolding: they pass and stay dropped."""
        with tempfile.TemporaryDirectory() as tmp:
            columns = _saturday_fixture_columns()
            for col in columns[2:]:
                col["rates"] = {}
            pdf = _write_fixture_pdf(tmp, _table_items([], columns))
            rates = build_rates(Path(pdf).read_bytes())
        self.assertEqual(sorted(rates["gantries"]), [1, 2, 3])

    def test_cli_translates_gate_into_fatal_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _write_fixture_pdf(tmp, _saturday_fixture())
            with self.assertRaises(SystemExit) as ctx:
                main(["--pdf", pdf])
        self.assertTrue(str(ctx.exception).startswith("fatal:"))
        self.assertIn("Saturdays", str(ctx.exception))


def _saturday_fixture_columns():
    """The populated fixture's columns, for header-less backstop tests."""
    saturday_rates = {0: "$2.00", 1: "$2.00"}
    return [
        *WEEKDAY_COLUMNS,
        {"x": 460, "header": "1,2", "rates": dict(saturday_rates)},
        {"x": 560, "header": "3", "rates": dict(saturday_rates)},
    ]


class LocationReconstructionTests(unittest.TestCase):
    """Numeric columns take their location from the header band, not the header.

    The CBD table's explicit-number columns ("47,49", "48", "60,63,66", ...)
    used to ship the raw column header as the gantry location; the wrapped
    location text above the columns is the source's own naming for them.
    """

    def test_numeric_columns_get_their_header_band_names(self):
        items = _table_items(
            [(200, "Weekdays")],
            [dict(c) for c in WEEKDAY_COLUMNS],
            locations=[(120, "Test Road North"), (220, "Handy Road Gantry")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _write_fixture_pdf(tmp, items)
            rates = build_rates(Path(pdf).read_bytes())
        # gantries 1 and 2 share the "1,2" column; gantry 3 has its own
        self.assertEqual(rates["gantries"][1]["location"], "Test Road North")
        self.assertEqual(rates["gantries"][2]["location"], "Test Road North")
        self.assertEqual(rates["gantries"][3]["location"], "Handy Road Gantry")
        # no numeric placeholder survives
        for entry in rates["gantries"].values():
            self.assertNotRegex(entry["location"], r"^\d")

    def test_without_a_location_band_the_header_is_the_fallback(self):
        items = _table_items([(200, "Weekdays")], [dict(c) for c in WEEKDAY_COLUMNS])
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _write_fixture_pdf(tmp, items)
            rates = build_rates(Path(pdf).read_bytes())
        self.assertEqual(rates["gantries"][3]["location"], "3")


class DayRulesEmissionTests(unittest.TestCase):
    """The parser emits the day_rules block with policy values + citations."""

    def test_rules_emitted_with_citations_and_as_of(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _write_fixture_pdf(tmp, _saturday_fixture(second_populated=False))
            rates = build_rates(Path(pdf).read_bytes())
        rules = rates["day_rules"]
        self.assertEqual(rules["sundays"]["rule"], "free")
        self.assertEqual(rules["public_holidays"]["rule"], "free")
        self.assertEqual(rules["saturdays"]["rule"], "no charging")
        self.assertEqual(rules["saturdays"]["as_of"], EFFECTIVE_DATE)
        self.assertIn("13:00", rules["holiday_eve"]["rule"])
        for rule in rules.values():
            self.assertTrue(rule["source"].strip(), "every day rule must carry its source")
        # Saturdays rule derives from the PDF: the block is present but empty
        self.assertIn("empty", rules["saturdays"]["detail"])
        self.assertIn("suspended", rules["saturdays"]["detail"])

    def test_saturdays_detail_reflects_absent_block(self):
        """No Saturdays header anywhere -> the rule says 'no column block'."""
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _write_fixture_pdf(tmp, _table_items([], [dict(c) for c in WEEKDAY_COLUMNS]))
            rates = build_rates(Path(pdf).read_bytes())
        detail = rates["day_rules"]["saturdays"]["detail"]
        self.assertIn("no Saturdays", detail)
        self.assertNotIn("empty Saturdays column block", detail)

    def test_holiday_eve_is_a_rule_not_slot_truncation(self):
        """Schedules keep their full published windows; the eve close is metadata."""
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _write_fixture_pdf(tmp, _saturday_fixture(second_populated=False))
            rates = build_rates(Path(pdf).read_bytes())
        for entry in rates["gantries"].values():
            self.assertEqual([s["end"] for s in entry["schedule"]], ["07:05", "07:25", "07:30"])


class CommittedRatesArtefactCanaryTests(unittest.TestCase):
    """Policy-drift canaries over the committed artefact (design note §7.1).

    When a future rates revision breaks the weekday-only assumption or the
    day_rules shape, these fail loudly and force the per-day-type decision
    instead of shipping stale claims. (The day_types_covered guard itself
    lives in tests/test_sync.py::RatesSourceCanaryTests, next to the tap-card
    footer that depends on it.)
    """

    @classmethod
    def setUpClass(cls):
        cls.rates = json.loads(RATES_JSON.read_text(encoding="utf-8"))

    def test_public_holidays_are_free(self):
        self.assertEqual(self.rates["public_holidays"], "FREE")

    def test_day_rules_present_with_citations(self):
        rules = self.rates["day_rules"]
        for key in ("sundays", "public_holidays", "saturdays", "holiday_eve"):
            self.assertIn(key, rules)
            self.assertTrue(rules[key]["source"].strip())
        self.assertEqual(rules["saturdays"]["rule"], "no charging")
        self.assertEqual(rules["saturdays"]["as_of"], self.rates["effective_date"])
        self.assertIn("13:00", rules["holiday_eve"]["rule"])

    def test_every_gantry_day_type_is_covered(self):
        covered = set(self.rates["day_types_covered"])
        for gid, entry in self.rates["gantries"].items():
            with self.subTest(gantry=gid):
                self.assertIn(entry["day_type"], covered)


if __name__ == "__main__":
    unittest.main()
