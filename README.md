# Tree Gigs

A marketplace for tree services. Customers post a job, local contractors bid, and the job
moves **Open → In-Progress → Completed**. Built with Flask, PostgreSQL and Render.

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
customer. Uploaded photos are resized and stripped of GPS metadata.

**Security:** CSRF protection on every form, rate-limited login/sign-up, strict
Content-Security-Policy (no inline scripts), secure cookies, password reset that signs out other
devices, and admin account disabling.

---

## Run it on your phone (Termux)

```bash
pkg update && pkg install -y python git python-pillow
```
Installs Python, git, and Termux's pre-built Pillow (photo processing). Pillow can't be
built with plain `pip` on Android, so we use Termux's package.

```bash
cd ~/projects/treegigs && python -m venv --system-site-packages venv && source venv/bin/activate
```
Creates a virtual environment that can also see the Pillow installed above, then turns it on.

```bash
pip install -r <(grep -ivE '^(psycopg|pillow)' requirements.txt)
```
Installs everything except the PostgreSQL driver and Pillow (neither builds on Android; you
don't need Postgres locally because the app uses a SQLite file when `DATABASE_URL` isn't set).

```bash
flask --app app db upgrade && flask --app app run --port 8000
```
Creates or upgrades the local database, then starts the site. Open
**http://127.0.0.1:8000** in your phone's browser. Emails (bids, password resets) are printed
in the terminal instead of being sent.

Make yourself an admin (sign up on the site first):
```bash
flask --app app create-admin you@example.com
```

### Run the tests
```bash
pip install pytest && python -m pytest -q
```
(The photo test needs Pillow; everything else runs anywhere.)

### Changing the database (models)
After editing a model in `app.py`:
```bash
flask --app app db migrate -m "describe the change" && flask --app app db upgrade
```
This creates a migration file in `migrations/versions/`. Commit it, and Render will apply it
automatically on the next deploy.

---

## Deploy to production (Render)

`render.yaml` creates everything: the web service, a PostgreSQL database and a 5 GB disk for
photos. Rough cost: web **Starter ~$7/mo** + database **basic-256mb ~$6/mo** + disk
**~$1.25/mo**.

1. Push this repo to GitHub. On Render: **New → Blueprint** → pick the repo → **Apply**.
2. In the `treegigs-web` service → **Environment**, fill in:

| Variable | Example | Why |
|---|---|---|
| `SITE_URL` | `https://treegigs-web.onrender.com` | Links in emails |
| `SUPPORT_EMAIL` | `help@yourdomain.com` | Footer + legal pages |
| `SMTP_HOST` | `smtp.resend.com` | Sending email |
| `SMTP_USERNAME` | `resend` | |
| `SMTP_PASSWORD` | *(API key from your email provider)* | |
| `MAIL_FROM` | `TreeGigs <no-reply@yourdomain.com>` | Must be a verified sender |

   `SECRET_KEY`, `DATABASE_URL`, `APP_ENV`, `UPLOAD_DIR` are set automatically.
3. Every push to the default branch: install → **migrate database** → start → `/healthz`
   check. If the health check fails, Render keeps the old version running.
4. Sign up on the live site, then in the service's **Shell** tab:
   `flask --app app create-admin you@example.com`

### Optional settings
| Variable | Default | Meaning |
|---|---|---|
| `MAP_CENTER_LAT` / `MAP_CENTER_LNG` | Corpus Christi | Where the map opens |
| `MAX_UPLOAD_MB` | `40` | Max total upload size per request |
| `TRUSTED_PROXY_HOPS` | `1` | Proxies in front of the app (for correct client IPs) |
| `RATELIMIT_STORAGE_URI` | `memory://` | Use `redis://…` if you run several instances |

---

## Project layout
```
app.py                  the whole Flask app (config, models, routes)
templates/              HTML pages (Jinja2); sw.js = service worker
static/                 CSS, JS, icons, self-hosted Leaflet map library
migrations/             database migrations (Alembic)
tests/                  automated tests (pytest)
render.yaml             Render deployment blueprint
```
