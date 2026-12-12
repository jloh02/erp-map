"""Drive the erpmap.web.rate browser snippet through the signed-in Chrome tab.

Finds the open Google My Maps editor tab for a map id, injects the snippet
from this package, and runs one phase against it. Requires Chrome's
View > Developer > "Allow JavaScript from Apple Events" toggle.

Examples:

    python3 -m erpmap.browser inspect --map-id MID
    python3 -m erpmap.browser change --map-id MID \
        --layer LAYER --marker MARKER --from '$0' --to '$2'

The change phase writes once and reads the value back; run it again with
swapped --from/--to to restore. No credentials are read or stored here.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

SNIPPET_PATH = Path(__file__).resolve().parent / "web" / "rate.js"
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]+")
RATE = re.compile(r"\$(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?")
POLL_SECONDS = 60


class BrowserTestError(Exception):
    pass


def identifier(value):
    if not IDENTIFIER.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a My Maps ID")
    return value


def my_maps_id(value):
    return identifier(value)


def rate_label(value):
    if not RATE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a dollar label such as $0 or $1.50")
    return value


def apple_script_string(value):
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\r", "").replace("\n", "\\n")
    return escaped


def run_applescript(script):
    result = subprocess.run(
        ["osascript", "-"],
        input=script,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        message = result.stderr.strip()
        if "turned off" in message:
            raise BrowserTestError(
                "Chrome is blocking JavaScript from Apple events. Turn on "
                "View > Developer > Allow JavaScript from Apple Events, then retry."
            )
        raise BrowserTestError(f"osascript failed: {message}")
    return result.stdout.strip()


def find_tab(map_id):
    script = f"""
tell application "Google Chrome"
  repeat with wi from 1 to (count of windows)
    repeat with ti from 1 to (count of tabs of window wi)
      set u to URL of tab ti of window wi
      if u starts with "https://www.google.com/maps/d/" and u contains "/edit?" then
        set queryEnd to u & "&"
        if queryEnd contains "?mid={map_id}&" or queryEnd contains "&mid={map_id}&" or queryEnd contains "?mid={map_id}#" or queryEnd contains "&mid={map_id}#" then
          return (id of tab ti of window wi) as string
        end if
      end if
    end repeat
  end repeat
  return "notfound"
end tell
"""
    location = run_applescript(script)
    if location == "notfound":
        url = f"https://www.google.com/maps/d/u/0/edit?mid={map_id}"
        run_applescript(f'''
tell application "Google Chrome"
  if (count of windows) is 0 then make new window
  tell window 1 to make new tab with properties {{URL:"{url}"}}
end tell
''')
        for _ in range(30):
            time.sleep(1)
            location = run_applescript(script)
            if location != "notfound":
                break
        else:
            raise BrowserTestError("Could not open the editor tab for this map.")
    return int(location)


def evaluate(tab_id, javascript):
    script = f'''
tell application "Google Chrome"
  repeat with wi from 1 to (count of windows)
    repeat with ti from 1 to (count of tabs of window wi)
      if ((id of tab ti of window wi) as string) is "{tab_id}" then
        return (execute (tab ti of window wi) javascript "{apple_script_string(javascript)}")
      end if
    end repeat
  end repeat
  return "tabclosed"
end tell
'''
    value = run_applescript(script)
    if value == "tabclosed":
        raise BrowserTestError("The Chrome editor tab was closed. Inspect the map before retrying any write.")
    return value


def run_phase(tab_id, map_id, method, parameters=None):
    state_key = json.dumps(f"erpMapRun_{uuid4().hex}")
    javascript = f"""(() => {{
      const url = new URL(location.href);
      if (url.origin !== "https://www.google.com" ||
          !/^\\/maps\\/d\\/(?:u\\/\\d+\\/)?edit$/.test(url.pathname) ||
          url.searchParams.get("mid") !== {json.dumps(map_id)}) return "wrongtab";
      {SNIPPET_PATH.read_text(encoding="utf-8")}
      const key = {state_key};
      globalThis[key] = {{ state: "running" }};
      erpMyMaps[{json.dumps(method)}]({json.dumps(parameters)}).then(
        (result) => {{ globalThis[key] = {{ state: "done", result }}; }},
        (error) => {{ globalThis[key] = {{ state: "error", error: error.message }}; }}
      );
      return "started";
    }})()"""
    started = evaluate(tab_id, javascript)
    if started == "wrongtab":
        raise BrowserTestError("The Chrome tab is not the requested editor. Open the exact map and retry.")
    if started != "started":
        raise BrowserTestError("Could not start the command in the Chrome editor.")

    deadline = time.monotonic() + POLL_SECONDS
    while time.monotonic() < deadline:
        raw = evaluate(
            tab_id,
            f"""(() => {{
          const key = {state_key};
          const state = globalThis[key];
          if (state && state.state !== "running") delete globalThis[key];
          return JSON.stringify(state || null);
        }})()""",
        )
        state = json.loads(raw)
        if state is None:
            raise BrowserTestError("The editor navigated away. Inspect the map before retrying any write.")
        if state.get("state") != "running":
            return state
        time.sleep(0.5)
    raise BrowserTestError("The editor command timed out. Inspect the map before retrying any write.")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    phases = cli.add_subparsers(dest="phase", required=True)
    inspect = phases.add_parser("inspect", help="list layers, markers and current rates")
    inspect.add_argument("--map-id", required=True, type=my_maps_id)
    change = phases.add_parser("change", help="verify and update one marker rate, then read it back")
    change.add_argument("--map-id", required=True, type=my_maps_id)
    change.add_argument("--layer", required=True, type=identifier)
    change.add_argument("--marker", required=True, type=identifier)
    change.add_argument("--from", dest="previous", required=True, type=rate_label)
    change.add_argument("--to", required=True, type=rate_label)
    field = phases.add_parser("field", help="verify and update the description field, then read it back")
    field.add_argument("--map-id", required=True, type=my_maps_id)
    field.add_argument("--layer", required=True, type=identifier)
    field.add_argument("--marker", required=True, type=identifier)
    field.add_argument("--text", required=True, help="replacement description text, newlines allowed")
    args = cli.parse_args()

    try:
        tab_id = find_tab(args.map_id)
        if args.phase == "inspect":
            state = run_phase(tab_id, args.map_id, "inspect")
        elif args.phase == "field":
            state = run_phase(
                tab_id,
                args.map_id,
                "setField",
                {
                    "layerId": args.layer,
                    "markerId": args.marker,
                    "field": "description",
                    "text": args.text,
                },
            )
        else:
            state = run_phase(
                tab_id,
                args.map_id,
                "setRate",
                {
                    "layerId": args.layer,
                    "markerId": args.marker,
                    "from": args.previous,
                    "to": args.to,
                },
            )
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        print("Could not read the editor command result. Inspect the map before retrying any write.", file=sys.stderr)
        return 1
    except (BrowserTestError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1

    if state.get("state") == "error":
        print(state.get("error", "Unknown error"), file=sys.stderr)
        return 1
    print(json.dumps(state.get("result"), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
