# stephens.page dashboard

A small admin dashboard that aggregates accounts, recent signups, service
health, and storage usage across the apps running under `/var/www/` on
stephens.page.

Live: <https://dashboard.stephens.page>

Linked tools (authenticated dashboard header):

- **Muxboard** - tmux sessions at `/muxboard/`
- **VS Code** - code-server at <https://code.stephens.page/> (see below)

## Game announcements

In Newsletter, choose [Open Games list](https://dashboard.stephens.page/newsletter/compose?list=games) for subscription counts, a preview, a test send and recent game announcements. Only use this list for new games or major upgrades. The newsletter service owns confirmation and unsubscribe. A game deployment never initiates a send.

Run `python -m unittest discover -s tests` to exercise the composer with a simulated newsletter service.

## Stack

- **Python 3.12** + **FastAPI** + **Jinja2** templates, served by **uvicorn**
- **HTMX** for tab swaps (no JS toolchain)
- **aiomysql** / **aiosqlite** — fans out async DB queries across 8 apps in
  parallel (`asyncio.gather`)
- 60-second in-memory cache keyed per section

## Layout

```
app/
  config.py           env loading, per-app DB credentials & paths
  auth.py             bcrypt password + itsdangerous signed cookie
  main.py             FastAPI routes, template wiring, parallel fan-out
  data/               one async adapter per app
    creighton.py        Node/SQLite — sync snapshots, systemd unit
    macros.py           Node/SQLite — meal/weight/workout logs
    dailydozen.py       Node/SQLite — daily checklist
    exodus.py           PHP/MySQL — user_data updated_at (ms epoch)
    artifact.py         PHP/MySQL — use_table.UseDate
    event.py            PHP/Slim/MySQL — events + tasks
    skylar.py           Laravel/MySQL — users.updated_at
  templates/
    base.html
    login.html
    dashboard.html
    partials/         HTMX fragments (accounts/signups/health/storage)
static/style.css
systemd/dashboard.service
apache/dashboard.stephens.page.conf
```

## Running locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env  # then fill in secrets
.venv/bin/uvicorn app.main:app --reload --port 8000
```

Generate a password hash and session secret:

```bash
.venv/bin/python -c "
import bcrypt, secrets
print('SESSION_SECRET=' + secrets.token_hex(32))
print('ADMIN_PASSWORD_HASH=' + bcrypt.hashpw(b'YOUR-PASSWORD', bcrypt.gensalt()).decode())
"
```

## Deployment

- systemd unit: `/etc/systemd/system/dashboard.service` (uvicorn on
  `127.0.0.1:3460`, restart on failure, `User=jacob`)
- Apache vhost: HTTPS-only via Let's Encrypt, ProxyPass `/` → uvicorn
- `.env` lives outside git, chmod 600

```bash
sudo cp systemd/dashboard.service /etc/systemd/system/
sudo systemctl enable --now dashboard
sudo cp apache/dashboard.stephens.page.conf /etc/apache2/sites-available/
sudo a2ensite dashboard.stephens.page
sudo certbot --apache -d dashboard.stephens.page
```

## Uptime monitoring

A background asyncio task in the same dashboard process runs the checks in
`app/uptime.py` every `UPTIME_INTERVAL` seconds (default 300). Each check is
either:

- `http` — HTTPS GET with a 10 s timeout; any 2xx/3xx is "up"
- `systemd` — `systemctl is-active <unit>`; "active" is "up"

State is persisted in `data/uptime.db`. A check has to fail
`UPTIME_FAIL_THRESHOLD` (default 2) times consecutively before the monitor
sends a DOWN alert to `ADMIN_EMAIL` via Mandrill; a RECOVERED alert fires on
the next successful check. Alerts only fire on transitions — no repeat
emails while a check stays down.

Edit the `HTTP_CHECKS` and `SYSTEMD_CHECKS` lists in `app/uptime.py` to add
or remove monitored endpoints, then `sudo systemctl restart dashboard`.

The "Uptime" tab on the dashboard shows current status per check and the
most recent alerts; a **Check all now** button forces an immediate round
without waiting for the timer.

### SMS alerts (optional)

The monitor can also text the operator on every transition, in parallel
with the email path. SMS is **off** until you set `SMS_PROVIDER` and
`ALERT_PHONE_NUMBER` in `.env`.

Two providers are wired in:

- **`textbelt`** — pay-as-you-go, no registration. Buy a key at
  <https://textbelt.com> (~$3/50 texts) and set `TEXTBELT_API_KEY`. Good
  as a same-day bridge while a Telnyx 10DLC campaign is being approved.
- **`telnyx`** — production path. Requires an LLC + EIN + approved 10DLC
  campaign; cheaper per-message; set `TELNYX_API_KEY` and
  `TELNYX_FROM_NUMBER` (the Telnyx-owned number you registered).

Swap providers by editing `SMS_PROVIDER=textbelt` → `SMS_PROVIDER=telnyx`
and restarting the dashboard. The message body, transition logic, and
"no repeat while down" behavior are identical regardless of provider.

Provider failures are logged but never block the email path — both
channels fire from `asyncio.gather()` with `return_exceptions=True`.

## Adding a new app

1. Drop a new module in `app/data/your_app.py` exposing `accounts()`,
   `recent_signups()`, `health()`, `storage()` (all async).
2. Add it to the `ADAPTERS` list in `app/main.py`.
3. Add its connection details to `.env` and `app/config.py`.
4. Restart: `sudo systemctl restart dashboard`.

## code-server (VS Code in the browser)

Browser IDE for this droplet, linked from the dashboard as **VS Code**.

| Piece | Where |
| --- | --- |
| Public URL | <https://code.stephens.page/> |
| Unit | `code-server.service` → `127.0.0.1:3493` |
| Binary | `/mnt/volume_nyc3_01/jacob/code-server-install/bin/code-server` (v4.130) |
| Config | `~/.config/code-server/config.yaml` (hashed-password, mode 600) |
| Password | `~/.config/code-server/password` (mode 600; login form on the site) |
| User data | `/mnt/volume_nyc3_01/jacob/code-server/user-data` |
| Extensions | `/mnt/volume_nyc3_01/jacob/code-server/extensions` |
| Apache | `code.stephens.page` ProxyPass + WebSocket → :3493 (repo copies under `apache/`) |
| Default folder | `/var/www` (unit `ExecStart` last arg) |

```bash
sudo systemctl restart code-server
journalctl -u code-server -f
# password for the code-server login form:
cat ~/.config/code-server/password
```

code-server has its own password auth (argon2 hashed in config). It is
separate from the dashboard session. Uptime monitors both the systemd unit
and `https://code.stephens.page/login`.

## Notes

- Each section runs all adapters in parallel; an adapter raising an
  exception only degrades its own row, not the whole page.
- SQLite reads open `?mode=ro` URIs to avoid acquiring write locks against
  production DBs.
- DB file size sums `*.db`, `*.db-wal`, and `*.db-shm` (WAL mode is the
  default for several of these apps).
