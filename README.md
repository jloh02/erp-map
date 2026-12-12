# ERP Map

ERP Map is a prototype for displaying Singapore's Electronic Road Pricing (ERP) gantries and updating their rate labels. It currently uses Google My Maps to test how rate changes appear on the map.

## My Maps prototype

- `mymaps_runner.py` inspects an editable map and checks or updates one existing `current_rate` field. Use `--browser` with your signed-in Chrome on macOS. `set-rate` previews the change by default and writes it only with `--apply`, then fetches the saved rate.
- `mymaps-rate.js` is a Chrome DevTools snippet for the My Maps editor. It provides `erpMyMaps.inspect()` to list layers and markers and `erpMyMaps.setRate()` to check the current rate before writing a change.
- `tools/mymaps-browser-test.py` runs the snippet in signed-in Chrome on macOS using Apple Events. It finds an open editor tab or opens the requested map and requires Chrome's View > Developer > "Allow JavaScript from Apple Events" toggle.
- `tools/generate_erp_icons.py` writes the directional badge set to `assets/erp-icons/`: a blue-and-white ERP badge with an upright label and an arrow for each of 16 compass bearings. Rerun it to change the design; `manifest.json` maps each file to its bearing.

Use a map you have permission to edit. Keep account and session data, private map and device identifiers, and measurement artifacts local. The My Maps tools depend on the editor's internal format and may need updates if it changes.

### Python session on macOS

Sign in to Google Chrome with an account that can edit the map. Open the map in its editor and enable Chrome's **View > Developer > Allow JavaScript from Apple Events**. If macOS asks for Automation access, allow your terminal app to control Chrome.

```sh
python3 mymaps_runner.py --browser inspect MAP_ID
python3 mymaps_runner.py --browser set-rate MAP_ID \
  --layer LAYER_ID --marker MARKER_ID --from '$2' --to '$3'
```

Use the map ID from the editor URL and get the layer and marker IDs from `inspect`. Add `--apply` to the `set-rate` command to save the rate. The runner uses Apple Events to execute the snippet in the editor tab. Chrome handles the authenticated requests.

### Session limits

The legacy `--cookies` option accepts a private Netscape cookie jar. In local testing, the editor rejected copied session cookies over `urllib`, `curl`, and `curl_cffi` with Chrome impersonation. A dedicated Chrome profile reopened via Playwright and stock Chrome CDP landed on Google sign-in in both headed and headless mode. The test did not establish why the dedicated browser lost access. Chrome 136 and later restrict remote debugging of the default Chrome profile. [Chrome remote debugging documentation](https://developer.chrome.com/blog/remote-debugging-port)

## Planned app

The planned standalone map will show the direction each gantry applies to alongside its rate. Start with the [directional gantry design](docs/directional-gantries.md) and [example KML](examples/directional-gantry.kml). The standalone app and deployment configuration are still to be built.
