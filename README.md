# withings-garmin-sync

Get your Withings scale weigh-ins into Garmin Connect automatically.

A small self-hosted service with a web UI. It reads new weigh-ins from the Withings API
and uploads weight and body composition (fat %, muscle, bone, hydration, BMI) to Garmin
Connect. Each weigh-in is uploaded exactly once.

```
scale ──Wi-Fi──> Withings cloud <──fetch── this service ──upload──> Garmin Connect
```

- **Runs at home** on anything with Python 3.12 or Docker, for example a Raspberry Pi 3.
- **Local-only by default in this guide.** Nothing has to be reachable from the internet.
  An optional webhook mode gives near-instant sync if you have a public HTTPS address.
- **Setup in the browser:** Withings authorization and the Garmin login, including
  two-step verification.
- **History sync:** adds past Withings weigh-ins that Garmin does not have yet, after
  showing you what is missing.
- **No secrets in the repo.** Configuration lives in a git-ignored `.env`; tokens live in
  a private data directory.

> Garmin has no official API for writing weight, not even in its personal API tier,
> which is read-only. Uploads use the unofficial
> [python-garminconnect](https://github.com/cyberjunky/python-garminconnect) library with
> your own Garmin login. Garmin may change or block this at any time.

## How a weigh-in gets noticed

| Trigger | Delay | Needs |
| --- | --- | --- |
| Scheduled syncs at `DAILY_SYNC_TIMES` (default 08:00, 10:00, 16:00 and 22:00) | Same day | Nothing |
| Safety poll every `RESYNC_INTERVAL_MINUTES` (default 6 hours) | Hours | Nothing |
| **Sync now** button in the web UI | Immediate | Nothing |
| Scale detection: the service sees the scale join your Wi-Fi | About half a minute | Scale on the same network, native install |
| Withings webhook (`WEBHOOKS=true`) | Seconds | A public HTTPS address |

The first three always work. The last two are optional.

## Quick start: local-only on a Raspberry Pi or any Linux host

No Docker needed. This suits small or 32-bit boards and hosts that also act as a Wi-Fi
access point, where Docker's firewall rules can cause trouble.

**1. Deploy** from your computer. The script copies the code, installs Python 3.12 with
`uv`, creates `.env` with a generated admin password, and registers a systemd service.

```bash
./deploy/deploy.sh pi@192.168.1.10 http://192.168.1.10:8099
```

Use your host's own address in both places. The script never copies `.env` or `data/`.
Re-run it after every code change; add the URL only the first time.

**2. Switch to local-only mode** on the host and restart:

```bash
echo "WEBHOOKS=false" >> ~/withings-garmin-sync/.env
sudo systemctl restart withings-garmin-sync
grep ADMIN_PASSWORD ~/withings-garmin-sync/.env      # your web UI password
```

**3. Create a Withings developer app** at <https://developer.withings.com/dashboard/>.
Choose **Public API integration**. Register a callback URL: your address followed by
`/withings/callback` if Withings accepts it, otherwise any HTTPS address you control.
The callback does not have to be reachable (see step 5). If it is not
`PUBLIC_URL/withings/callback`, add it to `.env` as `WITHINGS_CALLBACK_URL=...`.

**4. Open the web UI** at `http://HOST-ADDRESS:8099/` from a device on the same network
and sign in with the admin password. Paste the Withings client ID and secret in step 1.

**5. Connect Withings** in step 2. Withings opens in a new tab; approve access. If that
tab then fails to load, copy its full address, paste it into the field under the button
and press *Finish*. The code in it is valid for 30 seconds.

**6. Log in to Garmin** in step 3. If your account uses two-step verification the page
asks for the code. The password is used for this one login and is not stored.

From now on weigh-ins sync at the scheduled times. Logs:
`journalctl -u withings-garmin-sync -f`.

Local-only mode serves plain HTTP. That is fine on a home network you trust, not on
shared Wi-Fi.

### Optional: scale detection

A Withings Wi-Fi scale joins the network for a few seconds after each weigh-in. The
service can notice that and sync about half a minute later.

In step 4 of the web UI enter the scale's hardware (MAC) address, which the Withings app
shows in the device details. The service then listens for that device announcing itself
on the network. It needs no IP address and sends nothing. Alternatively press
*Find my scale*, step on the scale, and pick the device that appears.

Requirements: the scale uses Wi-Fi on the same network as the host (a scale that syncs
through your phone over Bluetooth never appears), and the service may open a raw socket.
The systemd unit grants exactly that capability (`CAP_NET_RAW`). Under Docker use
`network_mode: host` and `cap_add: [NET_RAW]`. Without the capability the service falls
back to probing the scale's last known address, which then should be fixed in your router.

## Syncing past weigh-ins

The **History** card adds older Withings weigh-ins that Garmin does not have yet. Choose a
period and press *Find missing weigh-ins*. The service compares both sides and shows how
many are missing. Nothing is uploaded until you confirm.

A Withings weigh-in counts as already on Garmin when Garmin has an entry within two
minutes of it, or an entry on the same day with the same weight. The upload runs at about
one weigh-in per second, can be stopped, and can be repeated safely: a new check only
finds what is still missing.

## Webhook mode with Docker

Use this if you want sync within seconds and have a public HTTPS address on port 443 that
forwards to the service, for example through a Cloudflare Tunnel or a reverse proxy.
In this mode the web UI is reachable on that public address too, protected by the admin
password.

```bash
cp .env.example .env && chmod 600 .env     # set PUBLIC_URL=https://... and ADMIN_PASSWORD
docker compose up -d --build
```

The bundled Cloudflare Tunnel sidecar starts with
`docker compose --profile cloudflare up -d` once `TUNNEL_TOKEN` is in `.env`; point the
tunnel's public hostname at `http://sync:8080`. Register
`https://YOUR-ADDRESS/withings/callback` at Withings, then finish in the web UI as in
steps 4 to 6 above. The service registers the Withings webhook by itself.

Build a multi-arch image:

```bash
docker buildx build --platform linux/amd64,linux/arm64 -t YOUR_REGISTRY/withings-garmin-sync:latest --push .
```

## Configuration

All settings are environment variables, documented in [.env.example](.env.example).

| Variable | Purpose |
| --- | --- |
| `PUBLIC_URL` | Address you open in the browser. Must be HTTPS when `WEBHOOKS=true`. |
| `ADMIN_PASSWORD` | Web UI password, at least 12 characters. |
| `WEBHOOKS` | `true` for Withings webhooks, `false` for local-only. |
| `DAILY_SYNC_TIMES` | Scheduled syncs, e.g. `08:00,10:00,16:00,22:00`, in your Withings timezone. |
| `WITHINGS_CALLBACK_URL` | Callback registered at Withings, if not `PUBLIC_URL/withings/callback`. |
| `SCALE_DETECTION` | Enables the optional scale detection card. |
| `DRY_RUN` | `true` logs what would be uploaded without touching Garmin. |

## Operations

```bash
# native install
journalctl -u withings-garmin-sync -f
sudo systemctl restart withings-garmin-sync
cd ~/withings-garmin-sync && .venv/bin/wgsync status      # local state, no secrets printed

# Docker
docker compose logs -f sync
docker compose run --rm sync status
```

Development:

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/wgsync serve        # reads .env from the current directory
```

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| Withings step says the code was refused | The code lasts 30 seconds. Press *Connect Withings* again and paste faster. Also check that the callback registered at Withings matches `WITHINGS_CALLBACK_URL` or `PUBLIC_URL/withings/callback` exactly. |
| Log: `Withings refused the refresh token` | Authorization was revoked or expired. Press *Reconnect* in the web UI. |
| Garmin login fails or is rate limited | Log in again in the web UI. After a rate limit wait a few hours first: repeated attempts extend the block. Log in from the network that runs the service. |
| Garmin shows as not connected after weeks | Garmin ended the session. Log in again once. |
| Weigh-in missing in Garmin | Check the logs. Measurements the scale could not attribute to you are skipped until you assign them in the Withings app. |
| *Find my scale* finds nothing | The scale is not on this network or syncs over Bluetooth. The scheduled syncs still work. |
| Log: `Withings API error 293` (webhook mode) | Withings cannot reach the webhook address. Check it answers from outside your network. |
| Locked out of the web UI | Five wrong passwords lock sign-in for a minute, doubling up to an hour. Restarting the service clears the lock. |

## Security notes

- `.env`, `data/`, token and key files are git-ignored and excluded from the Docker build
  context. Never commit them.
- The web UI is protected by `ADMIN_PASSWORD`, a signed HttpOnly session cookie, CSRF
  tokens on every form, strict security headers and a lockout after repeated wrong
  passwords.
- In local-only mode nothing listens on the internet and the Withings webhook
  subscription is removed.
- In webhook mode the webhook address contains a random secret generated on first start.
  A webhook call is only a trigger: measurements are always fetched from Withings with the
  service's own token, so a forged call cannot inject data. Request paths are never logged.
- The Garmin password is never written to disk. Withings tokens (`state.json`) and the
  Garmin session are stored with owner-only permissions in the data directory. Treat that
  directory like a password.

## License

MIT
