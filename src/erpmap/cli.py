import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from erpmap.client import (
    MyMapsClient,
    MyMapsError,
    find_field_marker,
    load_cookie_jar,
    plan_rate_change,
)

IDENTIFIER = re.compile(r"[A-Za-z0-9_-]+")
RATE = re.compile(r"\$(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?")


def run_browser_command(args):
    if args.command == "create-map":
        opts = ["--wait-seconds", str(args.wait_seconds)] if args.wait_seconds is not None else []
        return invoke_browser_tool("create-map", *opts)
    if args.command == "trash-map":
        opts = ["--wait-seconds", str(args.wait_seconds)] if args.wait_seconds is not None else []
        return invoke_browser_tool("trash-map", args.map_id, *opts)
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
            "field",
            args.map_id,
            "--layer",
            args.layer,
            "--marker",
            args.marker,
            "--text",
            args.text,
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
        "change",
        args.map_id,
        "--layer",
        args.layer,
        "--marker",
        args.marker,
        "--from",
        args.previous,
        "--to",
        args.to,
    )
    return {
        **plan,
        "rate": saved["marker"]["rate"],
        "status": "updated" if saved["changed"] else "unchanged",
    }


def invoke_browser_tool(phase, map_id=None, *options):
    command = [sys.executable, "-m", "erpmap.browser", phase]
    if map_id is not None:
        command += ["--map-id", map_id]
    command += list(options)
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            text=True,
            timeout=240,
        )
    except subprocess.TimeoutExpired:
        raise MyMapsError(
            "The Chrome command timed out. Inspect the map or dashboard before retrying any write."
        ) from None
    if completed.returncode != 0:
        raise MyMapsError("The Chrome command failed. See the message above for the reason.")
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
    cli = argparse.ArgumentParser(description="Inspect and update My Maps through a signed-in editor session.")
    session = cli.add_mutually_exclusive_group()
    session.add_argument("--cookies", type=Path, help="private Netscape-format cookie jar for a signed-in editor")
    session.add_argument(
        "--browser", action="store_true", help="use your signed-in Chrome editor via Apple Events on macOS"
    )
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
    create = commands.add_parser("create-map", help="create a new empty map in the dashboard and print its ID and URL")
    create.add_argument("--wait-seconds", type=int, default=None, help="override the assist-click wait window")
    trash = commands.add_parser("trash-map", help="trash one map by ID; a human clicks its menu, the tool verifies")
    trash.add_argument("map_id", type=identifier)
    trash.add_argument("--wait-seconds", type=int, default=None, help="override the assist-click wait window")
    args = cli.parse_args()

    try:
        if args.browser:
            result = run_browser_command(args)
        else:
            if args.command in ("create-map", "trash-map"):
                raise MyMapsError("Map creation and trashing require a signed-in browser session. Supply --browser.")
            if args.command in ("set-rate", "set-field") and args.apply and args.cookies is None:
                raise MyMapsError("An editor session is required for writes. Supply --browser or --cookies.")
            client = MyMapsClient(load_cookie_jar(args.cookies))
            if args.command == "inspect":
                layers, _, _ = client.read(args.map_id)
                result = {"map_id": args.map_id, "layers": layers}
            elif args.command == "set-field":
                result = client.set_field(args.map_id, args.layer, args.marker, args.text, args.apply)
            else:
                result = client.set_rate(args.map_id, args.layer, args.marker, args.previous, args.to, args.apply)
    except (OSError, MyMapsError) as error:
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
