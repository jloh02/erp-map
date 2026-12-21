# VPS runner box

Docker environment for the dedicated-account (ERP Map SG) runner box on a Linux VPS.

One service: Chromium on a virtual display, with noVNC for human interaction and Chrome DevTools Protocol (CDP) for automation. The CDP listener binds to the container's own IP; the compose file publishes it on the VPS host loopback (127.0.0.1:9222) only, and noVNC likewise (127.0.0.1:6080). Reach both through an SSH tunnel; never expose either to the public internet, a reverse proxy, or a security-group rule. CDP grants full control of the signed-in session — every cookie, any-origin JavaScript — so anyone who can reach it is whoever controls the Google account.

## Required setup before first use

Runner isolation (chosen model: public repo with strict approvals):

- Register the self-hosted runner to `jloh02/erp-map` only after setting **Settings → Actions → General → Fork pull request workflows from outside collaborators → Require approval for all outside collaborators**. The default (first-time contributors only) runs established GitHub accounts immediately with no approval.
- Never approve a run for a PR that touches `.github/` without reading the merge-ref workflow diff: a fork PR can add new workflow files, and merge-ref semantics dispatch them to this runner.
- The box's own workflow (future live-preview) must be `push`, `workflow_dispatch`, or `schedule`-triggered — never `pull_request`.
- Public-repo CI stays on GitHub-hosted runners. Labels are routing selectors, not access controls.

Host and network:

- Remote access goes through a cloudflared tunnel (outbound-only; no inbound firewall holes): route only the noVNC hostname, and put Cloudflare Access in front of it (policy: your emails, one-time PIN or IdP). noVNC's web UI is unauthenticated and the VNC password behind it is weak (obfuscated, 8-byte limit), so Access is the real gate.
- Never route CDP (9222) through the tunnel: it has no auth, and a leaked CDP route is full session compromise. Reach CDP only from the box itself (SSH tunnel for debugging, keys only).
- The tunnel runs on the box's own cloudflared (already installed) as a systemd service, authenticated by `TUNNEL_TOKEN` in `.env` via `EnvironmentFile` — a second secret, handled exactly like `VNC_PASSWORD`. Create the tunnel in the Cloudflare Zero Trust dashboard, paste the token into `.env`, and set its public hostname to `erp.jloh02.dev` → `http://127.0.0.1:6080` (the compose publish is host loopback; from the host, that is the browser). The token grants edge access to whatever is routed; protect it accordingly.
- Cloud security group and host firewall: deny inbound 6080 and 9222; allow SSH only (keys only, no passwords; restrict source addresses where practical). With an outbound-only tunnel no inbound holes are needed at all.
- Verify externally that nothing listens publicly and that loopback binds are what they appear (`ss -ltn` plus an external probe).
- Docker daemon access equals root on the box; restrict it to trusted operators.

## Bring-up

```sh
cd runner
(umask 077; read -rs VNC_PW; read -rs CF_TOKEN; printf 'VNC_PASSWORD=%s\nTUNNEL_TOKEN=%s\n' "$VNC_PW" "$CF_TOKEN" > .env; unset VNC_PW CF_TOKEN)
docker compose up -d --build
```

noVNC is reached through your cloudflared hostname (behind Cloudflare Access); for CDP debugging only, `ssh -L 9222:localhost:9222 <vps>` (keys only). `.env` stays mode 600 and out of git (`.gitignore` covers `.env`); the entrypoint unsets `VNC_PASSWORD` after provisioning. Open the noVNC hostname and sign in once as ERP Map SG in the Chromium window; the profile persists in the `erp-profile` volume across restarts. The VNC password is stored by x11vnc as an obfuscated credential with an 8-byte limit — it is not a modern hash; Cloudflare Access plus SSH is the real authentication boundary. Changing `.env` does not rotate `/config/vncpasswd`: rotate by running `x11vnc -storepasswd` inside the container, or deleting the file and restarting.

Inside the container, `/config` and the profile are 0700, `vncpasswd` 0600, and Chromium runs as the unprivileged `erp` user with its sandbox (never `--no-sandbox`).

## Host tunnel (systemd)

The box's cloudflared runs as a systemd service reading the token from `.env`. Install it once with sudo (the unit is operator-local and never committed: it embeds home-directory paths, which the privacy rules keep out of tracked files):

```sh
sudo tee /etc/systemd/system/erp-tunnel.service > /dev/null <<'UNIT'
[Unit]
Description=Cloudflare Tunnel for the ERP runner box
After=network-online.target docker.service
Wants=network-online.target

[Service]
User=<box-user>
WorkingDirectory=<repo>/runner
EnvironmentFile=<repo>/runner/.env
ExecStart=/usr/local/bin/cloudflared tunnel --no-autoupdate run
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now erp-tunnel
```

Replace `<box-user>` and `<repo>` with the VPS user and the repo checkout directory. Verify: `journalctl -u erp-tunnel -n 20` shows the tunnel registering, and an external probe of `https://erp.jloh02.dev` returns the Cloudflare Access challenge — not the noVNC UI.

## Verify session reuse (the gating experiment)

From the VPS host: `curl -s http://127.0.0.1:9222/json/version` (CDP alive on host loopback). Then confirm the editor accepts a programmatic CDP session on the persisted profile: open `https://www.google.com/maps/d/u/0/` over CDP and check the signed-in dashboard renders rather than redirecting to sign-in. That yes/no gates the CDP transport PR and fully programmatic creation.

Note: `src/erpmap/browser.py` is Apple Events (macOS-only); the CDP transport does not exist yet. Until it does, nothing on this box is automated, and "jobs reach 127.0.0.1:9222" is a future claim — host loopback, a trust boundary runner jobs share.

## Supply chain and recovery

The base image is pinned by digest (`debian:bookworm-slim@sha256:89752e4c…ab5b`, amd64). Rebuild on a reviewed schedule for browser and OS security updates, and re-test the sandbox and CDP after each. Protect profile backups as session credentials.

Incident response on suspected compromise: revoke ERP Map SG sessions (myaccount.google.com → Security), rotate the VNC password, rebuild host and runner, review all map changes, and treat any profile-volume or CDP exposure as full account compromise. Map data loss is recoverable from the repo's KML (`erpmap-sync --from-kml`), which is why KML stays authoritative.

## Follow-ups after the box is proven

1. CDP transport for `erpmap` / `erpmap-sync` (`--transport cdp`), mirroring the Apple Events interface.
2. The box's live-preview workflow (push/dispatch only) — a human applies the workflow edit; workflow edits are gated for the agent.
3. Optional fully programmatic creation via raw `POST /new` replay once the client-built `at` token extraction is settled.
