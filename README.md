# Tree Gigs

A marketplace for tree services. Customers post a job, local contractors bid, and the job
moves **Open → In-Progress → Completed**. Built with Flask + PostgreSQL, deployed on **Vercel**
(Render also supported).

## What's in the app

| For customers | For contractors | For admins |
|---|---|---|
| Post gigs with photos + GPS | Dashboard of open gigs to quote | `/admin`: stats, search users |
| Receive bids (private to you) | Bid / withdraw a bid | Disable spam accounts instantly |
| Private chat with each bidder | Private chat with the customer | Can manage any gig |
| Accept, complete, cancel, review | Public profile with ratings | |
| Export a year of history (CSV) | Email alerts on wins & messages | |

**Privacy by design:** the public only sees a gig's city/ZIP and a map pin rounded to ~1 km;
the street address is shown to logged-in contractors. Bid amounts are visible only to the
customer. Photos are shrunk in the browser, then resized again on the server and stripped of
GPS metadata.

**Security:** CSRF protection on every form, rate-limited login/sign-up, strict
Content-Security-Policy (no inline scripts), secure cookies, password reset that signs out other
devices, and admin account disabling.

---

## Run it on your phone (Termux)

```bash
pkg update && pkg install -y python git python-pillow
```
Installs Python, git, and Termux's pre-built Pillow (photo processing), which can't be built
with plain `pip` on Android.

```bash
cd ~/projects/treegigs && python -m venv --system-site-packages venv && source venv/bin/activate
```
Creates a virtual environment that can also see the Pillow installed above, then turns it on.

```bash
pip install -r <(grep -ivE '^(psycopg|pillow|vercel-blob)' requirements.txt) pytest
```
Installs everything except three packages your phone doesn't need and can't easily build:
the PostgreSQL driver (locally the app uses a SQLite file), Pillow (installed above) and Vercel
Blob (photos are saved to a local folder instead).

```bash
python -m pytest -q
```
Runs the automated tests (a few Vercel/Postgres-specific ones are skipped or simulated).

```bash
flask --app app db upgrade && flask --app app run --port 8000
```
Creates or upgrades the local database, then starts the site at **http://127.0.0.1:8000**.
Emails (bids, password resets) are printed in the terminal instead of being sent.

Make yourself an admin locally (sign up on the site first):
```bash
flask --app app create-admin you@example.com
```

### Changing the database (models)
After editing a model in `app.py`:
```bash
flask --app app db migrate -m "describe the change" && flask --app app db upgrade
```
Commit the new file in `migrations/versions/`. Vercel applies it automatically on the next
production deploy.

---

## Deploy to production on Vercel

How it fits together:

| Piece | Vercel product | Sets this env var automatically |
|---|---|---|
| The Flask app | Vercel Functions (Flask preset, detects `app` in `app.py`) | — |
| CSS / JS / icons | Vercel CDN (everything in `public/`) | — |
| Database | **Neon** Postgres (or Supabase) from the Marketplace | `DATABASE_URL` / `POSTGRES_URL` |
| Job photos | **Vercel Blob**, *public* store | `BLOB_READ_WRITE_TOKEN` |
| Rate-limit counters (recommended) | **Upstash Redis** from the Marketplace | `REDIS_URL` |

1. **Import the repo:** Vercel dashboard → **Add New → Project** → import
   `kwiley115907/treegigs`. Vercel detects Flask; leave the build settings alone.
2. **Storage tab** of the project:
   - **Create Database → Neon** → connect it to the project (all environments).
   - **Create → Blob** → choose **Public** access → connect it to the project.
   - Optional but recommended: **Upstash → Redis** → connect.
3. **Settings → Environment Variables** (Production):

   | Variable | Value |
   |---|---|
   | `APP_ENV` | `production` |
   | `SECRET_KEY` | a long random string (see the command below) |
   | `SUPPORT_EMAIL` | e.g. `help@yourdomain.com` |
   | `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` | from your email provider (e.g. Resend: `smtp.resend.com`, `587`, `resend`, your API key) |
   | `MAIL_FROM` | e.g. `TreeGigs <no-reply@yourdomain.com>` (a verified sender) |

   Generate a secret key in Termux:
   ```bash
   python -c "import secrets; print(secrets.token_hex(32))"
   ```
   `SITE_URL` is filled in automatically from your production domain.
4. **Deploy** (push to `main`, or **Redeploy** in the dashboard). In the build log look for
   `[treegigs] Database migrations applied.` Preview deployments skip migrations on purpose.
5. **Make yourself admin:** sign up on the live site, then open the database's SQL editor
   (Storage → your Neon database → **Open in Neon** → SQL Editor) and run:
   ```sql
   UPDATE "user" SET role = 'Admin' WHERE email = 'you@example.com';
   ```

### How the app adapts on Vercel
- **Photos:** stored in Vercel Blob. Without a Blob store connected, photo uploads are switched
  off (the rest of the site works) because a function's disk is temporary.
- **Upload size:** Vercel accepts about 4.5 MB per request, so the browser shrinks photos to
  1600 px before sending (a 12 MB phone photo becomes a few hundred KB).
- **Email:** sent before the page responds (background threads can be frozen on Vercel).
- **Database connections:** tiny connection pool per instance; works with Neon/Supabase poolers.

---

## Alternative: deploy on Render
`render.yaml` creates a web service, PostgreSQL database and a 5 GB disk for photos
(about $14/month). Render → **New → Blueprint** → pick the repo, then set `SITE_URL`,
`SUPPORT_EMAIL`, `SMTP_*` and `MAIL_FROM` in the service's Environment tab.

---

## Optional settings
| Variable | Default | Meaning |
|---|---|---|
| `MAP_CENTER_LAT` / `MAP_CENTER_LNG` | Corpus Christi | Where the map opens |
| `MAX_UPLOAD_MB` | `4` on Vercel, `40` elsewhere | Max upload size per request |
| `EMAIL_ASYNC` | off on Vercel, on elsewhere | Send email in a background thread |
| `TRUSTED_PROXY_HOPS` | `1` in production | Proxies in front of the app (for real client IPs) |
| `RATELIMIT_STORAGE_URI` | `REDIS_URL` or `memory://` | Where rate-limit counters live |

## Project layout
```
app.py                  the whole Flask app (config, models, routes)
templates/              HTML pages (Jinja2); sw.js = service worker
public/static/          CSS, JS, icons, self-hosted Leaflet map library (served by the CDN)
migrations/             database migrations (Alembic)
scripts/vercel_build.py runs migrations during Vercel production builds
tests/                  automated tests (pytest)
pyproject.toml          Vercel: Python version, dependencies, build step
vercel.json             Vercel: function settings, static file caching
render.yaml             Render deployment blueprint (alternative host)
```
