# Magnet Frame Pro — License Server

FastAPI + SQLite license server with a Jinja admin dashboard.
Ready to deploy to [Railway](https://railway.app) out of the box.

## Project layout

```
license-server-deploy/
├── app/
│   ├── __init__.py
│   ├── main.py              ← FastAPI entry point (uvicorn imports app.main:app)
│   ├── auth.py              ← admin session auth
│   ├── config.py            ← env-var loader
│   ├── database.py          ← SQLite schema + migrations
│   ├── schemas.py           ← Pydantic request/response models
│   ├── routes/
│   │   ├── licenses.py      ← /license/* public client API
│   │   ├── admin_api.py     ← /admin/api/* JSON admin API
│   │   └── admin_pages.py   ← /admin/* Jinja dashboard
│   ├── services/
│   │   ├── license_service.py
│   │   ├── events_service.py
│   │   └── stats_service.py
│   ├── templates/
│   │   ├── base.html
│   │   └── admin/*.html
│   └── static/
│       └── admin/{app.js, styles.css}
├── requirements.txt         ← Python dependencies
├── Procfile                 ← start command (Railway-compatible)
├── railway.json             ← Railway build + healthcheck config
├── runtime.txt              ← pinned Python version
├── .env.example             ← copy to .env locally
├── .gitignore
└── README.md                ← this file
```

## Entry point

`app.main:app` — the FastAPI application instance.
Exposed routes:

| Path              | Purpose                                         |
|-------------------|-------------------------------------------------|
| `GET /health`     | Liveness probe (used by Railway healthcheck)    |
| `POST /license/*` | Client-facing license API (activate/validate)   |
| `/admin/login`    | Session login page                              |
| `/admin/*`        | Jinja admin dashboard                           |
| `/admin/api/*`    | JSON admin API (session-protected)              |

## Start command

```bash
uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}
```

This is the exact command used by both `Procfile` and `railway.json`.
Railway sets `$PORT` automatically; the `:-8000` fallback is only for
local runs.

---

## 1. Run locally

```bash
# 1. Clone/enter the folder
cd license-server-deploy

# 2. Create a virtual environment (recommended but optional)
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Copy the example env file and edit it
copy .env.example .env       # Windows
# cp .env.example .env       # macOS / Linux

# 5. Launch
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Then open <http://127.0.0.1:8000/admin/> — log in with the credentials
from your `.env` (defaults: `admin` / `change-me-before-deploying`).

The SQLite file `licenses.db` is created automatically on first boot.

---

## 2. Upload to GitHub

```bash
cd license-server-deploy

git init
git add .
git commit -m "Initial commit: license server"
git branch -M main

# Create an empty repo on github.com first, then:
git remote add origin https://github.com/<your-username>/<your-repo>.git
git push -u origin main
```

`.gitignore` already excludes `.env`, `*.db`, `__pycache__`, and virtual
environments — you will never accidentally commit secrets or the local DB.

---

## 3. Deploy to Railway

### 3a. Via the Railway website (easiest)

1. Go to <https://railway.app/new>.
2. **"Deploy from GitHub repo"** → pick the repo you just pushed.
3. Railway detects `requirements.txt` + `Procfile` and builds automatically.
4. When the deploy finishes, go to **Settings → Networking** and click
   **"Generate Domain"**. You'll get a public URL like
   `https://your-service.up.railway.app`.
5. Go to **Variables** and add the environment variables listed below.
6. Click **Redeploy** after setting the variables.

### 3b. Via the Railway CLI

```bash
npm i -g @railway/cli
railway login
cd license-server-deploy
railway init         # creates a new Railway project
railway up           # uploads & builds
railway domain       # generates a public URL
```

### Required environment variables (Railway → Variables)

| Variable                  | Required | Example                              |
|---------------------------|----------|--------------------------------------|
| `ADMIN_USERNAME`          | yes      | `admin`                              |
| `ADMIN_PASSWORD`          | yes      | pick a strong password               |
| `SECRET_KEY`              | yes      | 64-char hex, see note below          |
| `DATABASE_PATH`           | yes      | `/data/licenses.db` (see volume)     |
| `SESSION_COOKIE_NAME`     | no       | `admin_session` (default)            |
| `SESSION_LIFETIME_DAYS`   | no       | `30` (default)                       |

`PORT` is set by Railway — **do not** override it.

Generate a strong `SECRET_KEY`:

```bash
python -c "import secrets;print(secrets.token_hex(32))"
```

### Persistent database (critical for production!)

Railway containers have **ephemeral** filesystems. Without a Volume,
`licenses.db` is wiped on every redeploy.

1. In Railway: **Service → Volumes → + New Volume**.
2. **Mount path**: `/data`.
3. **Environment variable**: set `DATABASE_PATH=/data/licenses.db`.
4. Redeploy.

All license data now survives restarts and redeploys.

---

## 4. Updating the desktop client to point at Railway

Once you have your Railway URL (e.g. `https://license.up.railway.app`):

```python
# In the desktop project: config.py
LICENSE_SERVER_URL = "https://license.up.railway.app"
```

Rebuild the client and ship.

---

## Healthcheck

`GET /health` returns `{"ok": true, "service": "license-server", "version": "2.0.0"}`.
`railway.json` uses this path with a 30-second timeout.

## What's NOT included (by design)

* No `licenses.db` — the DB is created on first boot.
* No `.env` — only `.env.example`. Real secrets go into Railway Variables.
* No virtualenv, no `__pycache__`, no IDE configs.
* No Windows-specific launcher scripts.

## Troubleshooting

* **"application failed to respond"** on Railway → check logs;
  most commonly `SECRET_KEY` / `ADMIN_PASSWORD` were not set.
* **Data disappeared after redeploy** → you forgot to attach a Volume,
  see "Persistent database" above.
* **Admin can't log in** → the password from `.env` only applies on the
  **first** boot (when the `admin_users` table is empty). To reset,
  delete the DB and redeploy, or run a manual `UPDATE` statement.

---

License: © Magnet Frame Pro. All rights reserved.
