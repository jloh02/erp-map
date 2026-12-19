import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STATE_PATH = Path.home() / ".config" / "erp-map" / "watch-state.json"
MARKER = "<!-- erp-map-watch -->"
BASE = "dev"
WAIT_SECONDS = 600


def run(cmd, **kwargs):
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kwargs)


def load_state(path):
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def open_prs():
    stdout = run(
        ["gh", "pr", "list", "--base", BASE, "--state", "open", "--json", "number,url", "--limit", "100"]
    ).stdout
    return {item["number"] for item in json.loads(stdout)}


def pr_state(number):
    stdout = run(["gh", "pr", "view", str(number), "--json", "state"]).stdout
    return json.loads(stdout)["state"]


def notify(message):
    subprocess.run(
        ["osascript", "-e", f'display notification {json.dumps(message)} with title "erp-map watch"'],
        check=False,
    )


def create_map(wait_seconds):
    notify("create-map may need your click: click Create a new map in the My Maps dashboard")
    stdout = run(["erpmap", "--browser", "create-map", "--wait-seconds", str(wait_seconds)]).stdout
    return json.loads(stdout)["map_id"]


def sync_map(mid, kml):
    run(["erp-preview-map"], stdout=subprocess.DEVNULL)
    layers = json.loads(run(["erpmap", "--browser", "inspect", mid]).stdout)["layers"]
    layer_id = layers[0]["id"]
    run(["erpmap-sync", "apply", "--map-id", mid, "--layer", layer_id, "--from-kml", kml])
    return layer_id


def trash_map(mid, wait_seconds):
    notify("trash-map may need your click: choose Move to Trash on the preview map")
    run(["erpmap", "--browser", "trash-map", mid, "--wait-seconds", str(wait_seconds)])


def comment_body(mid):
    return "\n".join(
        [
            MARKER,
            "**Live preview map for this PR**:",
            "",
            f"https://www.google.com/maps/d/u/0/edit?mid={mid}",
            "",
        ]
    )


def post_comment(number, mid):
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as handle:
        handle.write(comment_body(mid))
        body_path = handle.name
    try:
        run(["gh", "pr", "comment", str(number), "--body-file", body_path])
    finally:
        Path(body_path).unlink(missing_ok=True)


def plan_actions(open_numbers, state, state_of):
    to_create = sorted(number for number in open_numbers if str(number) not in state)
    to_sync = sorted(number for number in open_numbers if str(number) in state)
    to_trash = sorted(
        number
        for number in (int(key) for key in state)
        if number not in open_numbers and state_of(number) in ("CLOSED", "MERGED")
    )
    return to_create, to_sync, to_trash


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="erpmap-watch",
        description=(
            "Poll dev-bound pull requests and maintain one live My Maps preview map per PR "
            "through the local signed-in Chrome session; no credentials leave this machine."
        ),
    )
    parser.add_argument("--state", default=str(STATE_PATH), help="ledger JSON path (local only)")
    parser.add_argument("--interval", type=int, default=0, help="loop every N seconds; 0 runs one pass")
    parser.add_argument("--wait-seconds", type=int, default=WAIT_SECONDS, help="assist-click window")
    parser.add_argument("--kml", default="examples/all-erp-preview.kml", help="spec KML for sync")
    args = parser.parse_args(argv)

    state_path = Path(args.state)
    while True:
        state = load_state(state_path)
        open_numbers = open_prs()
        to_create, to_sync, to_trash = plan_actions(open_numbers, state, pr_state)
        for number in to_create:
            try:
                mid = create_map(args.wait_seconds)
                sync_map(mid, args.kml)
                post_comment(number, mid)
                state[str(number)] = mid
                save_state(state_path, state)
            except (subprocess.CalledProcessError, KeyError, ValueError) as error:
                print(f"pr {number}: create pass failed: {error}", file=sys.stderr)
        for number in to_sync:
            try:
                sync_map(state[str(number)], args.kml)
            except (subprocess.CalledProcessError, KeyError, ValueError) as error:
                print(f"pr {number}: sync failed: {error}", file=sys.stderr)
        for number in to_trash:
            try:
                trash_map(state[str(number)], args.wait_seconds)
                state.pop(str(number), None)
                save_state(state_path, state)
            except (subprocess.CalledProcessError, KeyError, ValueError) as error:
                print(f"pr {number}: trash failed: {error}", file=sys.stderr)
        if not args.interval:
            break
        time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
