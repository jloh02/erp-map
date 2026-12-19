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
DASHBOARD_URL = "https://www.google.com/maps/d/u/0/"
EDITOR_MID = re.compile(r"https://www\.google\.com/maps/d/(?:u/\d+/)?edit\?(?:[^#\s&]*&)?mid=([A-Za-z0-9_-]+)")
ASSIST_SECONDS = 120
CORROBORATE_SECONDS = 10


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


def find_dashboard_tab():
    script = f"""
tell application "Google Chrome"
  repeat with wi from 1 to (count of windows)
    repeat with ti from 1 to (count of tabs of window wi)
      set u to URL of tab ti of window wi
      if u starts with "{DASHBOARD_URL}" then
        if u does not contain "/edit" and u does not contain "/viewer" and u does not contain "mid=" then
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
        run_applescript(f'''
tell application "Google Chrome"
  if (count of windows) is 0 then make new window
  tell window 1 to make new tab with properties {{URL:"{DASHBOARD_URL}"}}
end tell
''')
        for _ in range(30):
            time.sleep(1)
            location = run_applescript(script)
            if location != "notfound":
                break
        else:
            raise BrowserTestError("Could not open the My Maps dashboard tab.")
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
        raise BrowserTestError("The Chrome tab was closed. Inspect the map or dashboard before retrying.")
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
        time.sleep(1)
    raise BrowserTestError("The editor command timed out. Inspect the map before retrying any write.")


def parse_editor_url(url):
    match = EDITOR_MID.search(url)
    return match.group(1) if match else None


BUTTON_PRESENT_JS = r"""(() => (document.querySelector('[aria-label="Create a new map"]') ? "present" : "missing"))()"""

LIST_JS = r"""(() => {
  const seen = {};
  document.querySelectorAll("[data-mid]").forEach((el) => {
    const m = el.getAttribute("data-mid");
    if (!seen[m]) {
      const t = el.textContent.replace(/Share via \w+/g, " ").replace(/\s+/g, " ").trim().slice(0, 40);
      seen[m] = t || "(no text)";
    }
  });
  return JSON.stringify(seen);
})()"""


def focus_tab(tab_id):
    script = f"""
tell application "Google Chrome"
  repeat with wi from 1 to (count of windows)
    repeat with ti from 1 to (count of tabs of window wi)
      if ((id of tab ti of window wi) as string) is "{tab_id}" then
        set index of window wi to 1
        set active tab index of window wi to ti
        activate
        return "focused"
      end if
    end repeat
  end repeat
  return "notfound"
end tell
"""
    if run_applescript(script) != "focused":
        raise BrowserTestError("The dashboard tab was closed. Run the command again.")


def _is_dashboard(url):
    return url.startswith(DASHBOARD_URL) and "/edit" not in url and "/viewer" not in url and "mid=" not in url


def _all_tabs():
    script = """
tell application "Google Chrome"
  set out to ""
  repeat with wi from 1 to (count of windows)
    repeat with ti from 1 to (count of tabs of window wi)
      set out to out & ((id of tab ti of window wi) as string) & " " & (URL of tab ti of window wi) & linefeed
    end repeat
  end repeat
  return out
end tell
"""
    tabs = []
    for line in run_applescript(script).splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2:
            tabs.append((parts[0], parts[1]))
    return tabs


def _all_tab_urls():
    return [url for _, url in _all_tabs()]


def _editor_mids(urls):
    found = {}
    for url in urls:
        mid = parse_editor_url(url)
        if mid:
            found[mid] = url
    return found


def new_editor_mids(known, urls):
    return {mid: url for mid, url in _editor_mids(urls).items() if mid not in known}


def _card_check_js(mid):
    return (
        "(() => JSON.stringify([document.readyState, "
        "document.querySelectorAll('div[data-mid=\"" + mid + "\"]').length, "
        "document.querySelectorAll('[data-mid]').length]))()"
    )


def _dashboard_states(mid):
    states = []
    for tab, url in _all_tabs():
        if not _is_dashboard(url):
            continue
        try:
            rs, target, total = json.loads(evaluate(tab, _card_check_js(mid)))
        except (ValueError, TypeError, BrowserTestError):
            continue
        if isinstance(rs, str) and isinstance(target, int) and isinstance(total, int):
            states.append((tab, rs, target, total))
    return states


def _card_map(tab):
    try:
        cards = json.loads(evaluate(tab, LIST_JS))
    except ValueError:
        raise BrowserTestError("The dashboard card list is unreadable. Reload the dashboard and retry.") from None
    if not isinstance(cards, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in cards.items()):
        raise BrowserTestError("The dashboard card list has an unexpected shape. Reload the dashboard and retry.")
    return cards


def _wait_for_card(mid, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            for tab, url in _all_tabs():
                if _is_dashboard(url) and mid in _card_map(tab):
                    return True
        except BrowserTestError:
            pass
        time.sleep(1)
    try:
        return mid in _card_map(find_dashboard_tab())
    except BrowserTestError:
        return False


def run_create(tab_id, wait_seconds=None):
    focus_tab(tab_id)
    present = evaluate(tab_id, BUTTON_PRESENT_JS)
    if present != "present":
        raise BrowserTestError("The Create a new map button is missing. Check that the dashboard is signed in.")
    known_mids = set(_editor_mids(_all_tab_urls()))
    known_cards = set(_card_map(tab_id))
    wait = ASSIST_SECONDS if wait_seconds is None else wait_seconds
    print(
        'Click "Create a new map" in the dashboard tab brought to the front, or in any dashboard tab; '
        f"waiting up to {wait} seconds while every tab is watched.",
        file=sys.stderr,
    )
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        fresh = new_editor_mids(known_mids, _all_tab_urls())
        if fresh:
            if len(fresh) > 1:
                raise BrowserTestError(
                    "Multiple new editors appeared: " + ", ".join(sorted(fresh)) + ". Identify yours before acting."
                )
            mid, url = next(iter(fresh.items()))
            if mid in known_cards:
                raise BrowserTestError(
                    f"The new editor is for existing map {mid}, not a created one. Nothing was claimed."
                )
            return {"map_id": mid, "url": url, "corroborated": _wait_for_card(mid, CORROBORATE_SECONDS)}
        time.sleep(1)
    raise BrowserTestError(
        "No new editor tab appeared. Check every dashboard tab: a map may have been created. Confirm before retrying."
    )


def run_trash(tab_id, mid, wait_seconds=None):
    focus_tab(tab_id)
    listed = False
    cards = {}
    baseline_total = 0
    evidence_tabs = set()
    pre_deadline = time.monotonic() + 10
    while time.monotonic() < pre_deadline and not listed:
        for tab, _rs, target, total in _dashboard_states(mid):
            if target > 0:
                listed = True
                baseline_total = total
                evidence_tabs.add(tab)
                cards = _card_map(tab)
                break
        if not listed:
            time.sleep(1)
    if not listed:
        raise BrowserTestError("The map is not listed in any dashboard tab. Check the mid and the dashboard.")
    if mid not in cards:
        raise BrowserTestError(
            "The dashboard card list does not contain the target mid. Reload the dashboard and retry."
        )
    names = "; ".join(f"{m} = {text}" for m, text in cards.items())
    wait = ASSIST_SECONDS if wait_seconds is None else wait_seconds
    print(
        f"Dashboard cards: {names}. Open the menu of the card whose mid is {mid} and choose Move to Trash; "
        f"waiting up to {wait} seconds while every dashboard tab is watched.",
        file=sys.stderr,
    )
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        states = _dashboard_states(mid)
        if not states:
            raise BrowserTestError("No trustworthy dashboard tab to verify against. Reopen the dashboard and retry.")
        if not (evidence_tabs & {tab for tab, _rs, _target, _total in states}):
            raise BrowserTestError(
                "The dashboard tab that listed the map was closed, so the trash cannot be verified. "
                "Reopen the dashboard and confirm manually."
            )
        verified = all(
            rs == "complete" and target == 0 and (total > 0 or baseline_total == 1)
            for _tab, rs, target, total in states
        )
        if verified:
            return {"map_id": mid, "trashed": True}
        time.sleep(1)
    states = _dashboard_states(mid)
    if states and all(target == 0 for _tab, _rs, target, _total in states):
        raise BrowserTestError(
            "The map is gone but the dashboard list is empty and cannot corroborate the trash. Confirm manually."
        )
    raise BrowserTestError("The map is still listed. Confirm it was trashed before retrying.")


def main():
    cli = argparse.ArgumentParser(
        description="Drive the erpmap.web.rate browser snippet through the signed-in Chrome tab."
    )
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
    create = phases.add_parser("create-map", help="create a new empty map in the dashboard and print its ID and URL")
    create.add_argument("--wait-seconds", type=int, default=None, help="override the assist-click wait window")
    trash = phases.add_parser("trash-map", help="trash one map by ID; a human clicks its menu, the tool verifies")
    trash.add_argument("--map-id", required=True, type=my_maps_id)
    trash.add_argument("--wait-seconds", type=int, default=None, help="override the assist-click wait window")
    args = cli.parse_args()

    try:
        if args.phase == "create-map":
            state = {"state": "done", "result": run_create(find_dashboard_tab(), args.wait_seconds)}
        elif args.phase == "trash-map":
            state = {"state": "done", "result": run_trash(find_dashboard_tab(), args.map_id, args.wait_seconds)}
        else:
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
