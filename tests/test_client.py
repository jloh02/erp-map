"""Synthetic editor fixtures: the mutate protocol version is derived per map, never hardcoded.

Covers notes/research/mymaps-programmatic-write-spike-2026-12-13.md §3.2: the
mutate envelope's request[2] is the map's protocol version (map.field6.field7 =
data[0][5][6], default 1 when the path is absent), in both the Python client and
the browser snippet.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from erpmap.client import (
    DEFAULT_PROTOCOL_VERSION,
    DESCRIPTION_KEY,
    RATE_KEY,
    MyMapsClient,
    MyMapsError,
    encode_field_write,
    load_cookie_jar,
    parse_editor,
)

MAP_ID = "map-123"
LAYER_ID = "layer-1"
MARKER_ID = "marker-1"
XSRF_TOKEN = "xsrf-token"
SNIPPET_PATH = Path(__file__).resolve().parents[1] / "src" / "erpmap" / "web" / "rate.js"


def version_slot(value):
    """The map model's field6 list carrying `value` at index 6 (data[0][5][6])."""
    return [None] * 6 + [value]


def attribute(key, value):
    attr = [None] * 10
    attr[4] = value
    attr[9] = key
    return attr


def editor_html(slot, rate="$1", description="old description"):
    """Build an editor page whose map model carries `slot` at data[0][5].

    A list with the version at index 6 sets the protocol version; None or a
    short list leaves the path absent (the wire default applies).
    """
    marker = [None] * 12
    marker[0] = MARKER_ID
    marker[11] = [attribute(RATE_KEY, rate), attribute(DESCRIPTION_KEY, description)]
    layer = [None] * 18
    layer[0] = LAYER_ID
    layer[1] = "Layer one"
    layer[17] = [marker]
    metadata = [MAP_ID, None, None, None, None, slot]
    page = {"mapdataJson": json.dumps([metadata, [layer]]), "xsrfToken": XSRF_TOKEN}
    return f"<html><head><script>window._pageData = {json.dumps(page)};</script></head></html>"


class ProtocolVersionParsingTests(unittest.TestCase):
    def test_present_version_is_returned(self):
        for value in (2, 1):
            with self.subTest(version=value):
                layers, token, version = parse_editor(editor_html(version_slot(value)), MAP_ID)
                self.assertEqual(version, value)
                self.assertEqual(token, XSRF_TOKEN)
                self.assertEqual([layer["id"] for layer in layers], [LAYER_ID])

    def test_absent_path_defaults_to_one(self):
        for label, slot in (("null field6", None), ("short field6", [None] * 6)):
            with self.subTest(case=label):
                _, _, version = parse_editor(editor_html(slot), MAP_ID)
                self.assertEqual(version, DEFAULT_PROTOCOL_VERSION)
        self.assertEqual(DEFAULT_PROTOCOL_VERSION, 1)

    def test_non_integer_version_is_rejected(self):
        for value in ("2", 2.0, True):
            with self.subTest(value=value), self.assertRaises(MyMapsError):
                parse_editor(editor_html(version_slot(value)), MAP_ID)


class EncodeFieldWriteTests(unittest.TestCase):
    def test_request_carries_the_given_version(self):
        request = encode_field_write(MAP_ID, LAYER_ID, MARKER_ID, RATE_KEY, "$2", 2)
        self.assertEqual(len(request), 31)
        self.assertEqual(request[0], MAP_ID)
        self.assertEqual(request[2], 2)
        item = request[30][0]
        self.assertEqual(item[0], MAP_ID)
        marker = item[4][1][0]
        self.assertEqual(marker[0], MARKER_ID)
        self.assertEqual(marker[11][0][4], "$2")
        self.assertEqual(marker[11][0][9], RATE_KEY)

    def test_default_is_the_protocol_default(self):
        request = encode_field_write(MAP_ID, LAYER_ID, MARKER_ID, RATE_KEY, "$2")
        self.assertEqual(request[2], DEFAULT_PROTOCOL_VERSION)


class ScriptedClient(MyMapsClient):
    """Offline client: replays canned editor pages and records the mutate forms."""

    def __init__(self, pages):
        super().__init__(load_cookie_jar(None))
        self.pages = list(pages)
        self.forms = []

    def _request(self, route, form=None):
        self.forms.append((route, form))
        return self.pages.pop(0)


class ClientWriteTests(unittest.TestCase):
    def test_set_rate_sends_the_maps_protocol_version(self):
        client = ScriptedClient(
            [
                editor_html(version_slot(2), rate="$0"),
                "{}",
                editor_html(version_slot(2), rate="$2"),
            ]
        )
        result = client.set_rate(MAP_ID, LAYER_ID, MARKER_ID, "$0", "$2", apply=True)
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["rate"], "$2")
        route, form = client.forms[1]
        self.assertEqual(route, "mutate?cid=mp&rt=j")
        self.assertEqual(form["at"], XSRF_TOKEN)
        self.assertEqual(json.loads(form["f.req"])[2], 2)

    def test_set_field_sends_a_derived_version_of_one(self):
        client = ScriptedClient(
            [
                editor_html(version_slot(1), description="old description"),
                "{}",
                editor_html(version_slot(1), description="new text"),
            ]
        )
        result = client.set_field(MAP_ID, LAYER_ID, MARKER_ID, "new text", apply=True)
        self.assertEqual(result["status"], "updated")
        route, form = client.forms[1]
        self.assertEqual(route, "mutate?cid=mp&rt=j")
        self.assertEqual(form["at"], XSRF_TOKEN)
        self.assertEqual(json.loads(form["f.req"])[2], 1)


SNIPPET_HARNESS = r"""
// Offline harness for the DevTools snippet: stubs fetch/location, runs one
// write against synthetic editor pages, and prints the captured mutate body.
const fs = require("fs");
const [snippetPath, scenarioPath] = process.argv.slice(2);
const scenario = JSON.parse(fs.readFileSync(scenarioPath, "utf8"));

globalThis.location = { href: `https://www.google.com/maps/d/u/0/edit?mid=${scenario.mapId}` };
const pages = [scenario.htmlBefore, scenario.htmlAfter];
let captured = null;
globalThis.fetch = async (url, options) => {
  if (options && options.method === "POST") {
    captured = options.body;
    return { ok: true, status: 200, text: async () => "{}" };
  }
  return { ok: true, status: 200, text: async () => pages.shift() };
};

(0, eval)(fs.readFileSync(snippetPath, "utf8"));

(async () => {
  const api = globalThis.erpMyMaps;
  const target = { layerId: scenario.layerId, markerId: scenario.markerId };
  if (scenario.operation === "setRate") {
    await api.setRate({ ...target, from: scenario.from, to: scenario.to });
  } else {
    await api.setField({ ...target, field: "description", text: scenario.text });
  }
  if (!captured) throw new Error("The snippet sent no mutate request.");
  const out = { fReq: JSON.parse(captured.get("f.req")), at: captured.get("at") };
  console.log(JSON.stringify(out));
})().catch((error) => {
  console.error(String(error));
  process.exit(1);
});
"""


class SnippetProtocolVersionTests(unittest.TestCase):
    """The snippet derives the same value end-to-end; run via node when present."""

    def setUp(self):
        self.node = shutil.which("node")
        if self.node is None:
            self.skipTest("node is not installed")

    def run_scenarios(self, operation):
        cases = (
            ("version 2", version_slot(2), 2),
            ("version 1", version_slot(1), 1),
            ("path absent", None, 1),
        )
        for label, slot, expected in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                if operation == "setRate":
                    before = editor_html(slot, rate="$0")
                    after = editor_html(slot, rate="$2")
                    call = {"from": "$0", "to": "$2"}
                    key, written = RATE_KEY, "$2"
                else:
                    before = editor_html(slot, description="old description")
                    after = editor_html(slot, description="new text")
                    call = {"text": "new text"}
                    key, written = DESCRIPTION_KEY, "new text"
                scenario = {
                    "operation": operation,
                    "mapId": MAP_ID,
                    "layerId": LAYER_ID,
                    "markerId": MARKER_ID,
                    "htmlBefore": before,
                    "htmlAfter": after,
                    **call,
                }
                harness = Path(tmp) / "harness.cjs"
                harness.write_text(SNIPPET_HARNESS, encoding="utf-8")
                scenario_file = Path(tmp) / "scenario.json"
                scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
                completed = subprocess.run(
                    [self.node, str(harness), str(SNIPPET_PATH), str(scenario_file)],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                payload = json.loads(completed.stdout)
                self.assertEqual(payload["fReq"][2], expected)
                self.assertEqual(payload["fReq"][0], MAP_ID)
                self.assertEqual(payload["at"], XSRF_TOKEN)
                marker = payload["fReq"][30][0][4][1][0]
                self.assertEqual(marker[0], MARKER_ID)
                self.assertEqual(marker[11][0][9], key)
                self.assertEqual(marker[11][0][4], written)

    def test_set_field_sends_the_maps_protocol_version(self):
        self.run_scenarios("setField")

    def test_set_rate_sends_the_maps_protocol_version(self):
        self.run_scenarios("setRate")


if __name__ == "__main__":
    unittest.main()
