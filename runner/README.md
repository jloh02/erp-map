# VPS runner box

Docker environment for the dedicated-account (ERP Map SG) runner box on a Linux VPS.

One service: Chromium on a virtual display, with noVNC for human interaction and
Chrome DevTools Protocol (CDP) on loopback for automation. The GitHub Actions
self-hosted runner itself installs on the VPS host per GitHub's docs (labels:
`self-hosted`, `linux`, `erp`); job containers reach the browser at
`127.0.0.1:9222` (CDP) and humans reach noVNC at `127.0.0.1:6080` through an
SSH tunnel.

## Why CDP and not Apple Events

`src/erpmap/browser.py` drives macOS Chrome through Apple Events. A Linux VPS
has no Apple Events, so the box's automation backend is CDP: same in-page JS
execution and in-tab fetch semantics, different transport. That transport does
not exist yet; adding it is the follow-up PR once the box exists and session
reuse is proven (below).

## Bring-up

```sh
cd runner
printf 'VNC_PASSWORD=%s\n' '<a strong password>' > .env   # never commit .env
docker compose up -d --build
ssh -L 6080:localhost:6080 -L 9222:localhost:9222 <vps>
```

Open `http://localhost:6080` in a browser on your machine (noVNC), sign in to
Google **once** as ERP Map SG in the Chromium window. The profile persists in
the `erp-profile` Docker volume, so the session survives container restarts.
Close the VNC session afterwards; the browser keeps running.

## Verify session reuse (the gating experiment)

From the VPS host (or any container on the compose network):

```sh
curl -s http://127.0.0.1:9222/json/version   # CDP endpoint alive
```

Then confirm the editor accepts a programmatic CDP session on the persisted
profile: open `https://www.google.com/maps/d/u/0/` over CDP and check the
signed-in dashboard renders (not a sign-in redirect). This is the yes/no gate
for the CDP transport PR and for fully programmatic map creation.

## Trust model

- noVNC (6080) and CDP (9222) bind to `127.0.0.1` only; reach them via SSH
  tunnel. Never expose them publicly; CDP grants full browser control.
- The VNC password is hashed into the profile volume at first boot; `.env`
  stays untracked (gitignore covers `.env`).
- No Google credentials live in this repository. The only identity on the box
  is the browser profile in `erp-profile`, owned by ERP Map SG.
- The runner registration token belongs in the host runner's config
  (`~/.config/github-runner/` or the runner's `.env` on the host), never here.

## Follow-ups after the box is proven

1. CDP transport for `erpmap` / `erpmap-sync` (`--transport cdp`), mirroring
   the Apple Events interface (evaluate JS, run in-tab fetches).
2. Change `.github/workflows/live-preview.yml` `runs-on` to the Linux runner
   labels (workflow edits are gated for the agent; a human applies them).
3. Optional: fully programmatic creation via raw `POST /new` replay once the
   client-built `at` token extraction is settled; clicks become unnecessary.
