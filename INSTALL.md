# OpenAlgo Installation Guide

The maintained installation instructions live under [`docs/`](docs/INDEX.md):

- [Local installation and first start](docs/userguide/04-installation/README.md)
- [Administrator and broker setup](docs/userguide/05-first-time-setup/README.md)
- [Ubuntu server](docs/installation-guidelines/getting-started/ubuntu-server-installation.md)
- [Docker](docs/docker/README.md)
- [Optional gthread worker and rollback](docs/gthread/README.md)
- [Contributor environment](docs/devsprint/README.md)

## Local quick start

Install Git, Python 3.12 or newer, and `uv`, then run:

```bash
git clone --filter=blob:none https://github.com/marketcalls/openalgo.git
cd openalgo
uv run app.py
```

Open `http://127.0.0.1:5000`, create your administrator account, sign in and
configure your broker at **Select Broker → Configure**. A fresh checkout creates
`.env` with unique installation secrets on first start. Keep those secrets with
the database when upgrading or restoring an existing instance.

The `main` branch includes the CI-built React frontend. Node.js is needed only
for frontend development. Use the version required by `frontend/package.json`
and run frontend commands inside `frontend/`:

```bash
cd frontend
npm ci
npm run dev
```

Use the deployment guides for production. Both supported Gunicorn workers use
exactly one worker process; eventlet is the default and gthread is opt-in. The
development command above uses normal threading.

## Windows with local HTTPS

Install Node.js and Caddy 2, and install the Python dependencies into the
project's `.venv`. If this is your first run, let OpenAlgo create `.env`
with `uv run app.py`, then stop it with Ctrl+C. If the frontend build is
missing from your checkout, run `npm --prefix frontend ci` and
`npm --prefix frontend run build` once.

Add `127.0.0.1 openalgo.local` to the Windows hosts file at
`C:\Windows\System32\drivers\etc\hosts`. Set these values in your local
`.env`:

```dotenv
HOST_SERVER='https://openalgo.local'
FLASK_HOST_IP='127.0.0.1'
FLASK_PORT='5000'
FLASK_DEBUG='False'
WEBSOCKET_HOST='127.0.0.1'
WEBSOCKET_PORT='8765'
WEBSOCKET_URL='wss://openalgo.local/ws'
NGROK_ALLOW='FALSE'
```

If another application uses port 443, choose an available HTTPS port, such as
8443. Set `HOST_SERVER` to `https://openalgo.local:8443` and `WEBSOCKET_URL` to
`wss://openalgo.local:8443/ws`. If `CORS_ALLOWED_ORIGINS` includes the local
HTTPS origin, update that entry to match `HOST_SERVER`. Broker callbacks
registered for the local HTTPS address also need the new port.

From the repository root, run `npm start`. The launcher prints the configured
HTTPS URL after the health check passes. Caddy uses a
local certificate authority. If Windows blocks automatic trust installation,
run `caddy trust` for this local Caddy installation and restart the launcher.
Use Ctrl+C to stop the stack. Startup logs are in the ignored `.run/` folder.
