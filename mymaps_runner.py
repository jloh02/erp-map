"""Inspect and update My Maps through a signed-in editor session."""

import argparse
import base64
import http.cookiejar
import json
import re
import stat
import subprocess
import sys
from pathlib import Path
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
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]+")
RATE = re.compile(r"\$(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?")
SCRIPT = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
PAGE_DATA = re.compile(r"\b_pageData\s*=\s*(\{.*\})\s*;?\s*$", re.DOTALL)
BROWSER_TOOL = Path(__file__).resolve().parent / "tools" / "mymaps-browser-test.py"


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

        result = []
        for layer in layers:
            markers = []
            for marker in (layer[17] if len(layer) > 17 else None) or []:
                attributes = {
                    attr[9]: attr[4]
                    for attr in (marker[11] if len(marker) > 11 else None) or []
                    if isinstance(attr, list) and len(attr) > 9 and isinstance(attr[9], str)
                }
                markers.append({
                    "id": marker[0],
                    "name": attributes.get(NAME_KEY),
                    "rate": attributes.get(RATE_KEY),
                    "description": attributes.get(DESCRIPTION_KEY),
                })
            result.append({"id": layer[0], "name": layer[1], "markers": markers})
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise MyMapsError("My Maps returned a different map or an unsupported editor format.") from error

    return result, token


def encode_field_write(map_id, layer_id, marker_id, key, text):
    attribute = [None] * 10
    attribute[4] = text
    attribute[7] = 1
    attribute[9] = key

    marker = [None] * 12
    marker[0] = marker_id
    marker[11] = [attribute]

    request = [None] * 31
    request[0] = map_id
    request[2] = 2
    request[30] = [[map_id, None, None, None, [None, [marker], None, layer_id]]]
    return request


class MyMapsClient:
    def __init__(self, cookie_jar):
        self.opener = build_opener(HTTPCookieProcessor(cookie_jar), DoNotFollowRedirects())

    def _request(self, route, form=None):
        url = ORIGIN + EDITOR_PATH + route
        body = None if form is None else urlencode(form).encode("ascii")
        request = Request(url, data=body, headers={
            "Cache-Control": "no-cache",
            # The editor endpoint redirects non-browser clients to sign-in.
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
            ),
        })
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
        layers, token = self.read(map_id)
        result = plan_rate_change(layers, layer_id, marker_id, previous, target)
        if not apply or result["status"] == "unchanged":
            return result

        mutation = encode_field_write(map_id, layer_id, marker_id, RATE_KEY, target)
        self._request("mutate?cid=mp&rt=j", {
            "f.req": json.dumps(mutation, separators=(",", ":")),
            "at": token,
        })
        updated_layers, _ = self.read(map_id)
        saved = find_marker(updated_layers, layer_id, marker_id)["rate"]
        if saved != target:
            raise MyMapsError(f"Readback returned {saved} instead of {target}. Check the editor before retrying.")
        return {**result, "rate": saved, "status": "updated"}

    def set_field(self, map_id, layer_id, marker_id, text, apply=False):
        layers, token = self.read(map_id)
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

        mutation = encode_field_write(map_id, layer_id, marker_id, DESCRIPTION_KEY, text)
        self._request("mutate?cid=mp&rt=j", {
            "f.req": json.dumps(mutation, separators=(",", ":")),
            "at": token,
        })
        updated_layers, _ = self.read(map_id)
        saved = find_field_marker(updated_layers, layer_id, marker_id)["description"]
        if saved != text:
            raise MyMapsError(f"Readback returned a different description. Check the editor before retrying.")
        return {**result, "description": saved, "status": "updated"}


def find_marker(layers, layer_id, marker_id):
    matches = [
        marker
        for layer in layers if layer["id"] == layer_id
        for marker in layer["markers"] if marker["id"] == marker_id
    ]
    if len(matches) != 1 or not isinstance(matches[0]["rate"], str):
        raise MyMapsError("Expected exactly one marker with an existing text current_rate field.")
    return matches[0]


def find_field_marker(layers, layer_id, marker_id):
    matches = [
        marker
        for layer in layers if layer["id"] == layer_id
        for marker in layer["markers"] if marker["id"] == marker_id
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


def run_browser_command(args):
    result = invoke_browser_tool("inspect", args.map_id)
    layers = result["layers"]
    if args.command == "inspect":
        return {"map_id": args.map_id, "layers": layers}

    if args.command == "set-field":
        marker = find_field_marker(layers, args.layer, args.marker)
        plan = {
            "layer_id": args.layer,
            "marker_id": args.marker,
            "field": "description",
            "description": marker["description"],
            "target": args.text,
            "status": "unchanged" if marker["description"] == args.text else "dry_run",
        }
        if not args.apply or plan["status"] == "unchanged":
            return plan
        saved = invoke_browser_tool(
            "field", args.map_id, "--layer", args.layer, "--marker", args.marker,
            "--text", args.text,
        )
        return {
            **plan,
            "description": saved["marker"]["description"],
            "status": "updated" if saved["changed"] else "unchanged",
        }

    plan = plan_rate_change(layers, args.layer, args.marker, args.previous, args.to)
    if not args.apply or plan["status"] == "unchanged":
        return plan

    saved = invoke_browser_tool(
        "change", args.map_id, "--layer", args.layer, "--marker", args.marker,
        "--from", args.previous, "--to", args.to,
    )
    return {
        **plan,
        "rate": saved["marker"]["rate"],
        "status": "updated" if saved["changed"] else "unchanged",
    }


def invoke_browser_tool(phase, map_id, *options):
    try:
        completed = subprocess.run(
            [sys.executable, str(BROWSER_TOOL), phase, "--map-id", map_id, *options],
            capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        raise MyMapsError("The Chrome command timed out. Inspect the map before retrying any write.") from None
    if completed.returncode != 0:
        raise MyMapsError(completed.stderr.strip() or "The Chrome command failed.")
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError:
        raise MyMapsError("Chrome returned an unreadable result. Inspect the map before retrying any write.") from None


def identifier(value):
    if not IDENTIFIER.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a My Maps ID")
    return value


def rate_label(value):
    if not RATE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a dollar label such as $0 or $1.50")
    return value


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    session = cli.add_mutually_exclusive_group()
    session.add_argument("--cookies", type=Path, help="private Netscape-format cookie jar for a signed-in editor")
    session.add_argument("--browser", action="store_true", help="use your signed-in Chrome editor via Apple Events on macOS")
    commands = cli.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect", help="list layers, marker IDs and current rates")
    inspect.add_argument("map_id", type=identifier)
    write = commands.add_parser("set-rate", help="verify or update one existing current_rate field")
    write.add_argument("map_id", type=identifier)
    write.add_argument("--layer", required=True, type=identifier)
    write.add_argument("--marker", required=True, type=identifier)
    write.add_argument("--from", dest="previous", required=True, type=rate_label)
    write.add_argument("--to", required=True, type=rate_label)
    write.add_argument("--apply", action="store_true", help="save and verify the change; otherwise perform a dry run")
    field = commands.add_parser("set-field", help="verify or update the description field shown in the pin's tap card")
    field.add_argument("map_id", type=identifier)
    field.add_argument("--layer", required=True, type=identifier)
    field.add_argument("--marker", required=True, type=identifier)
    field.add_argument("--text", required=True, help="replacement description text, newlines allowed")
    field.add_argument("--apply", action="store_true", help="save and verify the change; otherwise perform a dry run")
    args = cli.parse_args()

    try:
        if args.browser:
            result = run_browser_command(args)
        else:
            if args.command in ("set-rate", "set-field") and args.apply and args.cookies is None:
                raise MyMapsError("An editor session is required for writes. Supply --browser or --cookies.")
            client = MyMapsClient(load_cookie_jar(args.cookies))
            if args.command == "inspect":
                layers, _ = client.read(args.map_id)
                result = {"map_id": args.map_id, "layers": layers}
            elif args.command == "set-field":
                result = client.set_field(args.map_id, args.layer, args.marker, args.text, args.apply)
            else:
                result = client.set_rate(args.map_id, args.layer, args.marker, args.previous, args.to, args.apply)
    except (OSError, MyMapsError) as error:
        # File errors can include private paths or cookie-jar input data.
        if isinstance(error, MyMapsError):
            message = str(error)
        elif args.browser:
            message = "Could not start the Chrome editor tool."
        else:
            message = "Could not read the private cookie jar."
        print(message, file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
