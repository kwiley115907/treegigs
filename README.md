# Tree Gigs

A marketplace connecting customers who need tree work done with contractors who bid on the job. Flask + SQLite (dev) / Postgres (prod via Render), Stripe Connect for payments.

## What changed in this pass

- **Real payments.** "Pay with Stripe" used to link to `stripe.com`'s homepage. It now creates an actual Stripe Checkout Session for the accepted bid amount + platform fee, using **Stripe Connect (Express accounts)** so the contractor's cut is transferred to them automatically at checkout — you never have to manually pay contractors out.
- **CSRF protection** (Flask-WTF) on every form.
- **Rate limiting** (Flask-Limiter) on login/signup to slow down brute-force attempts.
- **Secure cookies** — `HttpOnly`, `SameSite=Lax`, and `Secure` by default (only disable `Secure` for local plain-HTTP dev).
- **Repo cleanup** — `venv/`, `__pycache__/`, and the local `treegigs.db` are no longer tracked in git (see `.gitignore`).
- **Terms of Service / Privacy Policy pages** — draft templates at `/terms` and `/privacy`. These are boilerplate, not legal advice — have a lawyer review them before you take real money.

## Local setup (Termux or any Linux/macOS shell)

```bash
# clone (skip if you already have it)
git clone https://github.com/kwiley115907/treegigs
cd treegigs

# create a virtualenv and install deps
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# set up your local environment file
cp .env.example .env
# edit .env: at minimum set SECRET_KEY. Leave STRIPE_* blank until you're
# ready to test payments — the app runs fine without them, it just shows
# "payments aren't configured yet" on the pay button.
```

Generate a real `SECRET_KEY`:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```
Paste the output into `.env` as `SECRET_KEY=...`.

Create the database tables, then run the app:

```bash
export FLASK_APP=app.py
flask init-db
python3 app.py
```

Visit `http://localhost:8000`.

If you pull a change that adds new columns to the models (this update added several), run the upgrade command instead of wiping your DB:

```bash
flask upgrade-db
```

## Setting up Stripe Connect (so payments actually work)

1. Create a Stripe account at https://dashboard.stripe.com/register if you don't have one.
2. **Enable Connect**: https://dashboard.stripe.com/settings/connect — turn on Express accounts.
3. Grab your **test** API keys from https://dashboard.stripe.com/test/apikeys and put them in `.env`:
   ```
   STRIPE_SECRET_KEY=sk_test_...
   STRIPE_PUBLISHABLE_KEY=pk_test_...
   ```
4. Install the Stripe CLI to forward webhooks to your local server (Termux: `pkg install stripe-cli` if available, otherwise download the Linux binary from https://github.com/stripe/stripe-cli/releases and put it on your `$PATH`):
   ```bash
   stripe login
   stripe listen --forward-to localhost:8000/webhooks/stripe
   ```
   It will print a `whsec_...` value — put that in `.env` as `STRIPE_WEBHOOK_SECRET`.
5. Set `APP_BASE_URL=http://localhost:8000` in `.env` so Stripe's onboarding/checkout redirects come back to the right place.
6. Restart the app, sign up as a Contractor, go to **Account → Connect with Stripe**, and complete Stripe's test onboarding (use their test data — see https://stripe.com/docs/connect/testing).
7. As a Customer, post a gig, have the contractor bid, accept the bid, then click **Pay with card (Stripe)** on the job page. Use a Stripe test card (`4242 4242 4242 4242`, any future expiry/CVC).

Watch the `stripe listen` terminal — you should see `checkout.session.completed` come through, and the job's payment status should flip to **Paid**.

## Deploying to Render

`render.yaml` is already wired for Render's Blueprint deploys. After the first deploy, go to the service's **Environment** tab and fill in the values `render.yaml` leaves blank (`sync: false`):

- `STRIPE_SECRET_KEY` / `STRIPE_PUBLISHABLE_KEY` — your **live** keys once you're ready to take real payments (use test keys first).
- `STRIPE_WEBHOOK_SECRET` — create a webhook endpoint in the Stripe dashboard (https://dashboard.stripe.com/webhooks) pointing at `https://<your-render-url>/webhooks/stripe`, subscribed to at least `checkout.session.completed`. Stripe gives you the signing secret when you create it.
- `APP_BASE_URL` — your Render URL, e.g. `https://treegigs-web.onrender.com` (no trailing slash).

After the first deploy (or any deploy that changes the database models), run the upgrade command from the Render shell:

```bash
flask upgrade-db
```

### Note on rate limiting at scale
Flask-Limiter is currently using in-memory storage, which only works correctly with a single server instance (fine for Render's `starter` plan). If you scale to multiple instances later, point it at Redis instead (`Limiter(..., storage_uri="redis://...")`).

## Before you take real customer money

This pass fixed the technical payment plumbing and the obvious security gaps. Still outstanding, and outside what code alone can fix:
- Have the Terms of Service and Privacy Policy reviewed by a lawyer and fill in the bracketed sections.
- Confirm your business entity/tax setup — Stripe will ask for this when you activate live payments, and you may owe contractors 1099s depending on volume.
- Decide and document a real refund/dispute policy.
