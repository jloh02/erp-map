"""My Maps editor client: session handling, editor parsing, planned writes."""

import base64
import http.cookiejar
import json
import re
import stat
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    Request,
    build_opener,
)

ORIGIN = "https://www.google.com"
EDITOR_PATH = "/maps/d/u/0/"
RATE_KEY = "str:" + base64.b64encode(b"current_rate").decode("ascii")
NAME_KEY = "str:" + base64.b64encode(b"name").decode("ascii")
DESCRIPTION_KEY = "str:" + base64.b64encode(b"description").decode("ascii")
RATE = re.compile(r"\$(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?")
SCRIPT = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
PAGE_DATA = re.compile(r"\b_pageData\s*=\s*(\{.*\})\s*;?\s*$", re.DOTALL)
# Mutate protocol version used when a map omits its own (spike note §3.2).
DEFAULT_PROTOCOL_VERSION = 1


class MyMapsError(Exception):
    pass


class DoNotFollowRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_cookie_jar(path):
    jar = http.cookiejar.MozillaCookieJar()
    if path is None:
        return jar

    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise MyMapsError("The supplied cookie jar must be a private regular file (chmod 600).")
    jar.load(str(path), ignore_discard=True)
    jar.clear_expired_cookies()
    if not any(cookie.domain.lstrip(".") in ("google.com", "www.google.com") for cookie in jar):
        raise MyMapsError("The supplied cookie jar has no current cookies for google.com.")
    return jar


def parse_editor(html, map_id):
    for script in SCRIPT.finditer(html):
        assignment = PAGE_DATA.search(script[1])
        if assignment is not None:
            break
    else:
        raise MyMapsError("Editor data is missing. Check the session and map edit access.")

    try:
        page = json.loads(assignment[1])
        data = json.loads(page["mapdataJson"])
        metadata, layers = data[:2]
        token = page["xsrfToken"]
        if metadata[0] != map_id or not isinstance(layers, list) or not isinstance(token, str) or not token:
            raise ValueError

        # §3.2 (notes/research/mymaps-programmatic-write-spike-2026-12-13.md): request[2] = data[0][5][6], default 1.
        try:
            protocol_version = metadata[5][6]
        except (IndexError, TypeError):
            protocol_version = DEFAULT_PROTOCOL_VERSION
        if not isinstance(protocol_version, int) or isinstance(protocol_version, bool):
            raise ValueError

        result = []
        for layer in layers:
            markers = []
            for marker in (layer[17] if len(layer) > 17 else None) or []:
                attributes = {
                    attr[9]: attr[4]
                    for attr in (marker[11] if len(marker) > 11 else None) or []
                    if isinstance(attr, list) and len(attr) > 9 and isinstance(attr[9], str)
                }
                markers.append(
                    {
                        "id": marker[0],
                        "name": attributes.get(NAME_KEY),
                        "rate": attributes.get(RATE_KEY),
                        "description": attributes.get(DESCRIPTION_KEY),
                    }
                )
            result.append({"id": layer[0], "name": layer[1], "markers": markers})
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise MyMapsError("My Maps returned a different map or an unsupported editor format.") from error

    return result, token, protocol_version


def encode_field_write(map_id, layer_id, marker_id, key, text, protocol_version=DEFAULT_PROTOCOL_VERSION):
    attribute = [None] * 10
    attribute[4] = text
    attribute[7] = 1
    attribute[9] = key

    marker = [None] * 12
    marker[0] = marker_id
    marker[11] = [attribute]

    request = [None] * 31
    request[0] = map_id
    # Per-map protocol version derived by parse_editor, not a constant (spike note §3.2).
    request[2] = protocol_version
    request[30] = [[map_id, None, None, None, [None, [marker], None, layer_id]]]
    return request


class MyMapsClient:
    def __init__(self, cookie_jar):
        self.opener = build_opener(HTTPCookieProcessor(cookie_jar), DoNotFollowRedirects())

    def _request(self, route, form=None):
        url = ORIGIN + EDITOR_PATH + route
        body = None if form is None else urlencode(form).encode("ascii")
        request = Request(
            url,
            data=body,
            headers={
                "Cache-Control": "no-cache",
                # The editor endpoint redirects non-browser clients to sign-in.
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
                ),
            },
        )
        if form is not None:
            request.add_header("Origin", ORIGIN)
        try:
            with self.opener.open(request, timeout=15) as response:
                return response.read().decode("utf-8")
        except HTTPError as error:
            redirect_host = urlsplit(error.headers.get("Location", "")).hostname
            if redirect_host == "accounts.google.com" or error.code in (401, 403):
                raise MyMapsError(
                    "Google rejected the session or edit access. Check the supplied jar and map permissions."
                ) from None
            raise MyMapsError(f"My Maps returned HTTP {error.code}.") from None
        except (URLError, TimeoutError, UnicodeError):
            raise MyMapsError(
                "Could not read the My Maps response. Check connectivity and the editor before retrying a write."
            ) from None

    def read(self, map_id):
        html = self._request("edit?" + urlencode({"mid": map_id}))
        return parse_editor(html, map_id)

    def set_rate(self, map_id, layer_id, marker_id, previous, target, apply=False):
        layers, token, protocol_version = self.read(map_id)
        result = plan_rate_change(layers, layer_id, marker_id, previous, target)
        if not apply or result["status"] == "unchanged":
            return result

        mutation = encode_field_write(map_id, layer_id, marker_id, RATE_KEY, target, protocol_version)
        self._request(
            "mutate?cid=mp&rt=j",
            {
                "f.req": json.dumps(mutation, separators=(",", ":")),
                "at": token,
            },
        )
        updated_layers, _, _ = self.read(map_id)
        saved = find_marker(updated_layers, layer_id, marker_id)["rate"]
        if saved != target:
            raise MyMapsError(f"Readback returned {saved} instead of {target}. Check the editor before retrying.")
        return {**result, "rate": saved, "status": "updated"}

    def set_field(self, map_id, layer_id, marker_id, text, apply=False):
        layers, token, protocol_version = self.read(map_id)
        actual = find_field_marker(layers, layer_id, marker_id)["description"]
        result = {
            "layer_id": layer_id,
            "marker_id": marker_id,
            "field": "description",
            "description": actual,
            "target": text,
            "status": "unchanged" if actual == text else "dry_run",
        }
        if not apply or result["status"] == "unchanged":
            return result

        mutation = encode_field_write(map_id, layer_id, marker_id, DESCRIPTION_KEY, text, protocol_version)
        self._request(
            "mutate?cid=mp&rt=j",
            {
                "f.req": json.dumps(mutation, separators=(",", ":")),
                "at": token,
            },
        )
        updated_layers, _, _ = self.read(map_id)
        saved = find_field_marker(updated_layers, layer_id, marker_id)["description"]
        if saved != text:
            raise MyMapsError("Readback returned a different description. Check the editor before retrying.")
        return {**result, "description": saved, "status": "updated"}


def find_marker(layers, layer_id, marker_id):
    matches = [
        marker
        for layer in layers
        if layer["id"] == layer_id
        for marker in layer["markers"]
        if marker["id"] == marker_id
    ]
    if len(matches) != 1 or not isinstance(matches[0]["rate"], str):
        raise MyMapsError("Expected exactly one marker with an existing text current_rate field.")
    return matches[0]


def find_field_marker(layers, layer_id, marker_id):
    matches = [
        marker
        for layer in layers
        if layer["id"] == layer_id
        for marker in layer["markers"]
        if marker["id"] == marker_id
    ]
    if len(matches) != 1:
        raise MyMapsError("Expected exactly one marker with that ID in that layer.")
    return matches[0]


def plan_rate_change(layers, layer_id, marker_id, previous, target):
    actual = find_marker(layers, layer_id, marker_id)["rate"]
    if actual != target and actual != previous:
        raise MyMapsError(f"Expected {previous}, but the marker has {actual}.")
    return {
        "layer_id": layer_id,
        "marker_id": marker_id,
        "rate": actual,
        "target": target,
        "status": "unchanged" if actual == target else "dry_run",
    }
