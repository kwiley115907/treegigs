"""
TreeGigs — a marketplace for tree services.

Single-file Flask app. Sections:
  1. Configuration (env vars)       6. Gigs (post, list, map, detail)
  2. Extensions                     7. Bids
  3. Models                         8. Messages, reviews, profiles
  4. Helpers (auth, email, photos)  9. Dashboards, admin, CSV
  5. Auth & account routes         10. Infra (errors, headers, health, PWA, CLI)

Run locally:   flask --app app db upgrade && flask --app app run
Production:    see render.yaml and README.md
"""
import csv
import io
import logging
import math
import os
import smtplib
import ssl
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import click
from flask import (
    Flask, abort, flash, make_response, redirect, render_template, request,
    send_from_directory, url_for,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import (
    LoginManager, UserMixin, current_user, login_required, login_user, logout_user,
)
from flask_migrate import Migrate
from flask_migrate import upgrade as migrate_upgrade
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFError, CSRFProtect
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import UniqueConstraint, func, or_, text
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

try:  # Pillow is required in production (resizes photos + strips GPS metadata).
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 60_000_000  # refuse "decompression bomb" images
except ImportError:  # pragma: no cover - lets the app still run on Termux without Pillow
    Image = None


# =============================================================================
# 1. Configuration — everything secret or environment-specific comes from env vars
#    Works on: Vercel (primary), Render, and locally (Termux / laptop).
# =============================================================================
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
IS_PRODUCTION = APP_ENV == "production"
ON_VERCEL = bool(os.getenv("VERCEL"))  # Vercel sets VERCEL=1 on every deployment


def _env_bool(name, default=False):
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# Query parameters some hosts add to Postgres URLs that the psycopg driver rejects.
_NON_LIBPQ_PARAMS = {"supa", "pgbouncer", "schema", "connection_limit"}


def database_url_from_env(env=os.environ):
    """Pick the database URL (Vercel/Neon/Supabase/Render all name it a bit differently)."""
    url = (env.get("DATABASE_URL") or env.get("POSTGRES_URL") or "").strip()
    if not url:
        return ""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            # Name the psycopg (v3) driver explicitly so a library upgrade can't switch drivers.
            url = "postgresql+psycopg://" + url[len(prefix):]
            parts = urlsplit(url)
            query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                     if k not in _NON_LIBPQ_PARAMS]
            url = urlunsplit(parts._replace(query=urlencode(query)))
            break
    return url


def _engine_options(url):
    if not url.startswith("postgresql"):
        return {}
    opts = {
        "pool_pre_ping": True,  # drop dead connections (e.g. after a Vercel function was frozen)
        # psycopg prepares repeated queries; that breaks behind PgBouncer-style poolers
        # (Neon/Supabase pooled URLs), so turn it off. Costs nothing noticeable.
        "connect_args": {"prepare_threshold": None},
    }
    if ON_VERCEL:  # many short-lived instances -> keep each one's pool tiny
        opts.update(pool_size=2, max_overflow=3, pool_recycle=120)
    else:
        opts.update(pool_recycle=300)
    return opts


SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    if IS_PRODUCTION:
        raise RuntimeError("SECRET_KEY must be set when APP_ENV=production")
    SECRET_KEY = "dev-only-insecure-key"  # fine for your phone, never for the internet

DATABASE_URL = database_url_from_env()
if not DATABASE_URL:
    if IS_PRODUCTION:
        raise RuntimeError("DATABASE_URL (or POSTGRES_URL) must be set when APP_ENV=production")
    DATABASE_URL = "sqlite:///" + os.path.join(BASE_DIR, "treegigs.db")

# Where photos live:
#   "blob"     -> Vercel Blob (set automatically when a Blob store is connected to the project)
#   "disk"     -> a folder (your phone, or Render's persistent disk)
#   "disabled" -> on Vercel without Blob: the disk there is temporary, so uploads would vanish
if os.getenv("BLOB_READ_WRITE_TOKEN") or os.getenv("VERCEL_BLOB_READ_WRITE_TOKEN"):
    PHOTO_STORAGE = "blob"
elif ON_VERCEL and not os.getenv("UPLOAD_DIR"):
    PHOTO_STORAGE = "disabled"
else:
    PHOTO_STORAGE = "disk"
UPLOAD_DIR = os.getenv("UPLOAD_DIR") or os.path.join(BASE_DIR, "uploads")
if PHOTO_STORAGE == "disk":
    os.makedirs(UPLOAD_DIR, exist_ok=True)

ALLOWED_EXT = {"png", "jpg", "jpeg", "webp"}
MAX_PHOTOS_PER_GIG = 12
PHOTO_MAX_SIDE = 1600  # px — phone photos are resized down to this
SERVICE_TYPES = [
    "Tree Trim (Palm)", "Tree Trim (Hardwood)", "Take-Down (Palm)",
    "Take-Down (Hardwood)", "Up-root", "Stump Grind", "Storm Cleanup", "Other",
]
GIG_STATUSES = ["Open", "In-Progress", "Completed", "Cancelled"]
# Changes on every deploy -> browsers fetch fresh CSS/JS automatically.
ASSET_VERSION = ((os.getenv("VERCEL_GIT_COMMIT_SHA") or os.getenv("RENDER_GIT_COMMIT") or "")[:8]
                 or str(int(time.time())))


def _default_site_url():
    if os.getenv("VERCEL_ENV") == "production" and os.getenv("VERCEL_PROJECT_PRODUCTION_URL"):
        return "https://" + os.environ["VERCEL_PROJECT_PRODUCTION_URL"]
    return ""


def _ratelimit_storage():
    # Upstash Redis (Vercel Marketplace) sets REDIS_URL; counters are then shared by every instance.
    return os.getenv("RATELIMIT_STORAGE_URI") or os.getenv("REDIS_URL") or "memory://"


# Static files live in public/static: Vercel's CDN serves public/** directly, and Flask
# serves the same folder at /static when running on your phone or on Render.
app = Flask(__name__, static_folder="public/static", static_url_path="/static")
if "static" not in app.view_functions:  # folder not bundled (CDN-only) -> keep url_for() working
    app.add_url_rule("/static/<path:filename>", endpoint="static", view_func=lambda filename: abort(404))

app.config.update(
    SECRET_KEY=SECRET_KEY,
    SQLALCHEMY_DATABASE_URI=DATABASE_URL,
    SQLALCHEMY_ENGINE_OPTIONS=_engine_options(DATABASE_URL),
    # Vercel rejects request bodies over ~4.5 MB, so stay under it there (photos are
    # shrunk in the browser before upload anyway).
    MAX_CONTENT_LENGTH=int(float(os.getenv("MAX_UPLOAD_MB", "4" if ON_VERCEL else "40")) * 1024 * 1024),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    REMEMBER_COOKIE_DURATION=timedelta(days=30),
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SAMESITE="Lax",
    REMEMBER_COOKIE_SECURE=IS_PRODUCTION,
    PREFERRED_URL_SCHEME="https" if IS_PRODUCTION else "http",
    WTF_CSRF_TIME_LIMIT=None,  # token lives as long as the session (phones leave tabs open)
    RATELIMIT_ENABLED=_env_bool("RATELIMIT_ENABLED", True),
    RATELIMIT_STORAGE_URI=_ratelimit_storage(),
    RATELIMIT_SWALLOW_ERRORS=True,  # if Redis hiccups, keep serving instead of erroring
    # Public base URL used in emails, e.g. https://treegigs.com (avoids Host-header spoofing)
    SITE_URL=(os.getenv("SITE_URL") or _default_site_url()).rstrip("/"),
    SUPPORT_EMAIL=os.getenv("SUPPORT_EMAIL", ""),
    MAP_CENTER=(
        float(os.getenv("MAP_CENTER_LAT", "27.8006")),
        float(os.getenv("MAP_CENTER_LNG", "-97.3964")),
    ),
    PLATFORM_FEE_PERCENT=float(os.getenv("PLATFORM_FEE_PERCENT", "10")),
    # SMTP — works with Resend, Brevo, SendGrid, Postmark, Mailgun, Gmail app passwords…
    SMTP_HOST=os.getenv("SMTP_HOST", ""),
    SMTP_PORT=int(os.getenv("SMTP_PORT", "587")),
    SMTP_USERNAME=os.getenv("SMTP_USERNAME", ""),
    SMTP_PASSWORD=os.getenv("SMTP_PASSWORD", ""),
    MAIL_FROM=os.getenv("MAIL_FROM", "TreeGigs <no-reply@example.com>"),
    # Background threads can be frozen once a Vercel function has replied, so send inline there.
    EMAIL_ASYNC=_env_bool("EMAIL_ASYNC", not ON_VERCEL),
    MAIL_OUTBOX=None,  # tests set this to a list to capture emails
)

# A proxy sits in front of the app (Vercel's edge / Render's load balancer). Both overwrite
# or append X-Forwarded-For; trusting exactly 1 hop gives the real client IP for rate limiting.
_proxy_hops = int(os.getenv("TRUSTED_PROXY_HOPS", "1" if (IS_PRODUCTION or ON_VERCEL) else "0"))
if _proxy_hops > 0:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_proxy_hops, x_proto=_proxy_hops)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app.logger.setLevel(logging.INFO)
if Image is None:
    app.logger.warning("Pillow is not installed: photos will NOT be resized or stripped of GPS data.")
if PHOTO_STORAGE == "disabled":
    app.logger.error("Photo uploads are OFF: connect a Vercel Blob store to this project to enable them.")
if ON_VERCEL and app.config["RATELIMIT_STORAGE_URI"] == "memory://":
    app.logger.warning("Rate limits are per-instance; add Upstash Redis (REDIS_URL) to share them.")


# =============================================================================
# 2. Extensions
# =============================================================================
db = SQLAlchemy(app)
migrate = Migrate(app, db, render_as_batch=True)  # batch mode = SQLite-friendly migrations
csrf = CSRFProtect(app)
limiter = Limiter(get_remote_address, app=app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please log in to continue."
login_manager.login_message_category = "info"


def utcnow():
    """Naive UTC timestamp (what the DB columns store)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_token():
    return uuid.uuid4().hex


# =============================================================================
# 3. Models
# =============================================================================
class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(32), nullable=False, default="Customer")  # Customer | Contractor | Admin
    display_name = db.Column(db.String(120))
    phone = db.Column(db.String(40))
    created_at = db.Column(db.DateTime, default=utcnow)
    # Rotated on password change -> logs out every other device + kills reset links.
    session_token = db.Column(db.String(32), nullable=False, default=_new_token)
    disabled = db.Column(db.Boolean, nullable=False, default=False)
    email_notifications = db.Column(db.Boolean, nullable=False, default=True)

    def set_password(self, pw):
        self.password_hash = generate_password_hash(pw)
        self.session_token = _new_token()

    def check_password(self, pw):
        return check_password_hash(self.password_hash, pw)

    def get_id(self):
        return f"{self.id}:{self.session_token}"

    @property
    def is_active(self):
        return not self.disabled

    @property
    def is_admin(self):
        return self.role == "Admin"

    @property
    def name(self):
        return self.display_name or f"User #{self.id}"


class ContractorProfile(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    contractor_id = db.Column(db.Integer, db.ForeignKey("user.id"), unique=True, nullable=False, index=True)
    bio = db.Column(db.Text)
    insured = db.Column(db.Boolean, default=False, nullable=False)
    equipment = db.Column(db.Text)  # comma-separated list
    service_radius_miles = db.Column(db.Integer, default=25, nullable=False)


class Gig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=False)
    service_type = db.Column(db.String(120), nullable=False)
    address = db.Column(db.Text, nullable=False)  # private: owner, admins, contractors only
    city = db.Column(db.String(120))  # public area, e.g. "Corpus Christi, TX 78412"
    gps_lat = db.Column(db.Float)
    gps_lng = db.Column(db.Float)
    price_estimate = db.Column(db.Float)
    date_requested = db.Column(db.Date, nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    status = db.Column(db.String(32), nullable=False, default="Open", index=True)
    completed_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)

    # Reserved for real online payments (Stripe Connect) — not used yet.
    payment_status = db.Column(db.String(32), default="Unpaid", nullable=False)
    fee_percent = db.Column(db.Float, default=10.0, nullable=False)

    customer = db.relationship("User", foreign_keys=[customer_id])


class GigPhoto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    gig_id = db.Column(db.Integer, db.ForeignKey("gig.id"), nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    uploaded_at = db.Column(db.DateTime, default=utcnow)


class Bid(db.Model):
    __table_args__ = (UniqueConstraint("gig_id", "contractor_id", name="uq_bid_gig_contractor"),)
    id = db.Column(db.Integer, primary_key=True)
    gig_id = db.Column(db.Integer, db.ForeignKey("gig.id"), nullable=False, index=True)
    contractor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    bid_amount = db.Column(db.Float, nullable=False)
    message = db.Column(db.Text)
    accepted = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    gig = db.relationship("Gig")
    contractor = db.relationship("User", foreign_keys=[contractor_id])


class Message(db.Model):
    """Each (gig, contractor) pair is its own private thread with the customer."""
    id = db.Column(db.Integer, primary_key=True)
    gig_id = db.Column(db.Integer, db.ForeignKey("gig.id"), nullable=False, index=True)
    contractor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)

    sender = db.relationship("User", foreign_keys=[sender_id])


class Review(db.Model):
    __table_args__ = (UniqueConstraint("gig_id", name="uq_review_gig"),)
    id = db.Column(db.Integer, primary_key=True)
    gig_id = db.Column(db.Integer, db.ForeignKey("gig.id"), nullable=False, index=True)
    contractor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    stars = db.Column(db.Integer, nullable=False)  # 1..5
    comment = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)


@login_manager.user_loader
def load_user(user_id):
    uid, _, token = (user_id or "").partition(":")
    if not uid.isdigit():
        return None
    user = db.session.get(User, int(uid))
    if not user or not token or user.session_token != token:
        return None  # password changed elsewhere -> this session is dead
    return user


# =============================================================================
# 4. Helpers
# =============================================================================
def role_required(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                return login_manager.unauthorized()
            if current_user.role not in roles:
                abort(403)
            return fn(*args, **kwargs)
        return wrapped
    return deco


def is_owner(gig):
    return current_user.is_authenticated and gig.customer_id == current_user.id


def is_admin():
    return current_user.is_authenticated and current_user.is_admin


def can_manage(gig):
    """Owner or admin may change the gig."""
    return is_owner(gig) or is_admin()


def can_see_private(gig):
    """Full street address + exact GPS: owner, admins and logged-in contractors."""
    return can_manage(gig) or (current_user.is_authenticated and current_user.role == "Contractor")


def accepted_bid_for_gig(gig_id):
    return Bid.query.filter_by(gig_id=gig_id, accepted=True).first()


def contractor_rating(contractor_id):
    avg, cnt = (db.session.query(func.avg(Review.stars), func.count(Review.id))
                .filter(Review.contractor_id == contractor_id).first())
    return {"avg": float(avg) if avg is not None else None, "count": int(cnt or 0)}


def parse_number(raw, *, lo, hi, required=False):
    """Float from a form field. Returns None if blank & optional; raises ValueError if invalid."""
    raw = (raw or "").strip().replace(",", "").replace("$", "")
    if not raw:
        if required:
            raise ValueError("required")
        return None
    val = float(raw)
    if not math.isfinite(val) or val < lo or val > hi:
        raise ValueError("out of range")
    return val


def safe_next_url(target):
    """Only allow redirects to paths on this site (prevents open-redirect phishing)."""
    if not target:
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return None
    return target


def external_url(endpoint, **values):
    """Absolute URL for emails. Uses SITE_URL when set so a spoofed Host header can't hijack links."""
    base = app.config["SITE_URL"]
    if base:
        return base + url_for(endpoint, **values)
    return url_for(endpoint, _external=True, **values)


def send_email(to, subject, body):
    """Send a plain-text email in a background thread. Never raises into the request."""
    if not to:
        return
    outbox = app.config.get("MAIL_OUTBOX")
    if outbox is not None:
        outbox.append({"to": to, "subject": subject, "body": body})
        return
    cfg = app.config
    if not cfg["SMTP_HOST"]:
        if IS_PRODUCTION:
            app.logger.warning("SMTP not configured; email to %s not sent (%s)", to, subject)
        else:
            app.logger.info("DEV EMAIL to=%s subject=%s\n%s", to, subject, body)
        return

    msg = EmailMessage()
    msg["From"] = cfg["MAIL_FROM"]
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body + "\n\n— TreeGigs\nManage email settings: " + external_url("account"))

    def _deliver():
        try:
            context = ssl.create_default_context()
            if cfg["SMTP_PORT"] == 465:
                server = smtplib.SMTP_SSL(cfg["SMTP_HOST"], 465, timeout=10, context=context)
            else:
                server = smtplib.SMTP(cfg["SMTP_HOST"], cfg["SMTP_PORT"], timeout=10)
                server.starttls(context=context)
            with server:
                if cfg["SMTP_USERNAME"]:
                    server.login(cfg["SMTP_USERNAME"], cfg["SMTP_PASSWORD"])
                server.send_message(msg)
        except Exception:
            app.logger.exception("Failed to send email to %s (%s)", to, subject)

    if cfg["EMAIL_ASYNC"]:
        threading.Thread(target=_deliver, daemon=True).start()
    else:
        _deliver()  # Vercel: finish sending before the function replies


def notify(user, subject, body):
    """Email a user if they haven't turned notifications off."""
    if user and user.email_notifications and not user.disabled:
        send_email(user.email, subject, body)


def allowed_file(filename):
    if "." not in filename:
        return False
    return filename.rsplit(".", 1)[1].lower().strip() in ALLOWED_EXT


def _blob_api():
    """Vercel Blob client (imported only when used, so Termux doesn't need it installed)."""
    from vercel.blob import sync as blob
    return blob


def store_photo(gig_id, data, ext):
    """Save image bytes; returns what we keep in GigPhoto.filename (a filename or a Blob URL)."""
    name = f"{uuid.uuid4().hex}.{ext}"
    if PHOTO_STORAGE == "blob":
        result = _blob_api().put_blob(
            f"gigs/{gig_id}/{name}", data, access="public",
            content_type="image/jpeg" if ext == "jpg" else f"image/{ext}",
            cache_control_max_age=60 * 60 * 24 * 365,  # names are random, so cache "forever"
        )
        return result.url
    with open(os.path.join(UPLOAD_DIR, name), "wb") as fh:
        fh.write(data)
    return name


def remove_stored_photo(stored):
    try:
        if stored.startswith("https://"):
            _blob_api().delete_blob(stored)
        else:
            os.remove(os.path.join(UPLOAD_DIR, stored))
    except Exception:
        app.logger.warning("Could not delete stored photo %s", stored)


def photo_url(stored):
    return stored if stored.startswith("https://") else url_for("uploaded_file", filename=stored)


def save_photos(gig, files):
    """Validate, resize and strip metadata (incl. GPS location) from uploaded photos."""
    files = [f for f in files if f and f.filename]
    if files and PHOTO_STORAGE == "disabled":
        return 0, len(files)
    existing = GigPhoto.query.filter_by(gig_id=gig.id).count()
    added = skipped = 0
    for f in files:
        if existing + added >= MAX_PHOTOS_PER_GIG or not allowed_file(f.filename):
            skipped += 1
            continue
        try:
            if Image is not None:
                img = Image.open(f.stream)
                img = ImageOps.exif_transpose(img)  # keep phone photos upright
                img = img.convert("RGB")
                img.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
                buf = io.BytesIO()
                # Saving without exif= drops all metadata, including the GPS position.
                img.save(buf, "JPEG", quality=82, optimize=True)
                data, ext = buf.getvalue(), "jpg"
            else:
                data, ext = f.read(), f.filename.rsplit(".", 1)[1].lower()
            stored = store_photo(gig.id, data, ext)
        except Exception:
            app.logger.warning("Rejected or failed upload %r for gig %s", f.filename, gig.id, exc_info=True)
            skipped += 1
            continue
        db.session.add(GigPhoto(gig_id=gig.id, filename=stored))
        added += 1
    db.session.commit()
    return added, skipped


def flash_photo_result(added, skipped):
    if added:
        flash(f"Added {added} photo(s).", "success")
    if skipped and PHOTO_STORAGE == "disabled":
        flash("Photo uploads aren't available right now. Your gig was saved without photos.", "error")
    elif skipped:
        flash(f"{skipped} file(s) skipped (must be a JPG/PNG/WEBP image, max {MAX_PHOTOS_PER_GIG} per gig).", "error")


def csv_safe(value):
    """Stop spreadsheet formula injection (a name like '=HYPERLINK(...)')."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@app.context_processor
def inject_globals():
    return {
        "asset_version": ASSET_VERSION,
        "now_year": utcnow().year,
        "support_email": app.config["SUPPORT_EMAIL"],
        "can_see_private": can_see_private,
        "can_manage": can_manage,
        "photo_url": photo_url,
        "photos_enabled": PHOTO_STORAGE != "disabled",
        "max_upload_bytes": app.config["MAX_CONTENT_LENGTH"],
    }


# =============================================================================
# 5. Auth & account
# =============================================================================
MIN_PASSWORD = 8


@app.route("/signup", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def signup():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        display_name = (request.form.get("display_name") or "").strip()[:120]
        phone = (request.form.get("phone") or "").strip()[:40]
        role = request.form.get("role") or "Customer"
        if role not in ("Customer", "Contractor"):
            role = "Customer"

        error = None
        if not email or "@" not in email or len(email) > 255:
            error = "Please enter a valid email address."
        elif not display_name:
            error = "Please enter your name (or business name)."
        elif len(password) < MIN_PASSWORD:
            error = f"Password must be at least {MIN_PASSWORD} characters."
        elif request.form.get("agree") != "on":
            error = "Please accept the Terms and Privacy Policy."
        elif User.query.filter_by(email=email).first():
            error = "That email is already registered. Try logging in or resetting your password."
        if error:
            flash(error, "error")
            return render_template("signup.html", form=request.form), 400

        u = User(email=email, display_name=display_name, phone=phone, role=role)
        u.set_password(password)
        db.session.add(u)
        db.session.flush()
        if role == "Contractor":
            db.session.add(ContractorProfile(contractor_id=u.id, bio="", insured=False, equipment=""))
        db.session.commit()

        login_user(u, remember=True)
        flash("Welcome to TreeGigs!", "success")
        return redirect(url_for("account" if role == "Contractor" else "dashboard"))
    return render_template("signup.html", form={})


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute;60 per hour", methods=["POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        u = User.query.filter_by(email=email).first()
        if not u or not u.check_password(password):
            flash("Invalid email or password.", "error")
            return render_template("login.html", email=email), 401
        if u.disabled:
            flash("This account has been disabled. Contact support if you think this is a mistake.", "error")
            return render_template("login.html", email=email), 403
        login_user(u, remember=request.form.get("remember") == "on")
        return redirect(safe_next_url(request.args.get("next")) or url_for("dashboard"))
    return render_template("login.html", email="")


@app.post("/logout")
@login_required
def logout():
    logout_user()
    flash("You have been logged out.", "info")
    return redirect(url_for("home"))


def _reset_serializer():
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="password-reset")


@app.route("/forgot", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
def forgot_password():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        u = User.query.filter_by(email=email).first()
        if u and not u.disabled:
            token = _reset_serializer().dumps({"uid": u.id, "st": u.session_token})
            link = external_url("reset_password", token=token)
            send_email(u.email, "Reset your TreeGigs password",
                       f"Someone (hopefully you) asked to reset your TreeGigs password.\n\n"
                       f"Reset it here (link works for 1 hour):\n{link}\n\n"
                       f"If you didn't ask for this, you can ignore this email.")
        # Same answer either way, so this page can't be used to find out who has an account.
        flash("If that email has an account, a reset link is on its way. Check your inbox and spam folder.", "info")
        return redirect(url_for("login"))
    return render_template("forgot.html")


@app.route("/reset/<token>", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def reset_password(token):
    try:
        data = _reset_serializer().loads(token, max_age=3600)
        u = db.session.get(User, int(data["uid"]))
        if not u or u.session_token != data.get("st"):
            raise BadSignature("stale")
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        flash("That reset link is invalid or has expired. Please request a new one.", "error")
        return redirect(url_for("forgot_password"))

    if request.method == "POST":
        pw = request.form.get("password") or ""
        if len(pw) < MIN_PASSWORD:
            flash(f"Password must be at least {MIN_PASSWORD} characters.", "error")
            return render_template("reset.html", token=token), 400
        if pw != (request.form.get("confirm") or ""):
            flash("Passwords don't match.", "error")
            return render_template("reset.html", token=token), 400
        u.set_password(pw)  # rotates session_token: this link and other sessions stop working
        db.session.commit()
        login_user(u)
        flash("Password updated.", "success")
        return redirect(url_for("dashboard"))
    return render_template("reset.html", token=token)


@app.get("/account")
@login_required
def account():
    prof = None
    if current_user.role == "Contractor":
        prof = ContractorProfile.query.filter_by(contractor_id=current_user.id).first()
        if not prof:
            prof = ContractorProfile(contractor_id=current_user.id, bio="", insured=False, equipment="")
            db.session.add(prof)
            db.session.commit()
    return render_template("account.html", prof=prof)


@app.post("/account/save")
@login_required
def account_save():
    name = (request.form.get("display_name") or "").strip()[:120]
    if not name:
        flash("Name can't be empty.", "error")
        return redirect(url_for("account"))
    current_user.display_name = name
    current_user.phone = (request.form.get("phone") or "").strip()[:40]
    current_user.email_notifications = request.form.get("email_notifications") == "on"

    if current_user.role == "Contractor":
        prof = ContractorProfile.query.filter_by(contractor_id=current_user.id).first()
        if not prof:
            prof = ContractorProfile(contractor_id=current_user.id)
            db.session.add(prof)
        prof.bio = (request.form.get("bio") or "").strip()[:4000]
        prof.insured = request.form.get("insured") == "on"
        prof.equipment = (request.form.get("equipment") or "").strip()[:1000]
        try:
            prof.service_radius_miles = int(parse_number(request.form.get("service_radius_miles"),
                                                         lo=1, hi=500) or 25)
        except ValueError:
            prof.service_radius_miles = 25

    db.session.commit()
    flash("Account updated.", "success")
    return redirect(url_for("account"))


@app.post("/account/password")
@login_required
@limiter.limit("10 per hour")
def account_password():
    if not current_user.check_password(request.form.get("current_password") or ""):
        flash("Current password is incorrect.", "error")
        return redirect(url_for("account"))
    new = request.form.get("new_password") or ""
    if len(new) < MIN_PASSWORD:
        flash(f"New password must be at least {MIN_PASSWORD} characters.", "error")
        return redirect(url_for("account"))
    current_user.set_password(new)  # signs out every other device
    db.session.commit()
    login_user(current_user._get_current_object())  # keep this device signed in (new token)
    flash("Password changed. Other devices have been signed out.", "success")
    return redirect(url_for("account"))


@app.post("/account/role")
@login_required
def set_role():
    role = request.form.get("role", "Customer")
    if role not in ("Customer", "Contractor") or current_user.is_admin:
        abort(400)
    if role == "Contractor" and not ContractorProfile.query.filter_by(contractor_id=current_user.id).first():
        db.session.add(ContractorProfile(contractor_id=current_user.id, bio="", insured=False, equipment=""))
    current_user.role = role
    db.session.commit()
    flash(f"Role updated to {role}.", "success")
    return redirect(url_for("dashboard"))


# =============================================================================
# 6. Pages & gigs
# =============================================================================
@app.get("/")
def home():
    return render_template("home.html")


@app.get("/terms")
def terms():
    return render_template("terms.html")


@app.get("/privacy")
def privacy():
    return render_template("privacy.html")


@app.get("/gigs")
def gigs_list():
    status = request.args.get("status", "Open")
    q = Gig.query.filter(Gig.status != "Cancelled")
    if status in GIG_STATUSES:
        q = q.filter(Gig.status == status)
    else:
        status = "all"
    gigs = q.order_by(Gig.created_at.desc()).limit(300).all()
    return render_template("gigs_list.html", gigs=gigs, status=status)


@app.get("/gigs/map")
def gigs_map():
    status = request.args.get("status", "Open")
    q = Gig.query.filter(Gig.gps_lat.isnot(None), Gig.gps_lng.isnot(None), Gig.status != "Cancelled")
    if status in GIG_STATUSES:
        q = q.filter(Gig.status == status)
    gigs = q.order_by(Gig.created_at.desc()).limit(500).all()
    markers = []
    for g in gigs:
        exact = can_see_private(g)
        # Public visitors get a pin rounded to ~1 km so nobody can find a customer's house.
        markers.append({
            "id": g.id,
            "title": g.title,
            "service_type": g.service_type,
            "lat": g.gps_lat if exact else round(g.gps_lat, 2),
            "lng": g.gps_lng if exact else round(g.gps_lng, 2),
            "approx": not exact,
            "url": url_for("jobs_detail", gig_id=g.id),
        })
    return render_template("gigs_map.html", markers=markers, status=status,
                           center=app.config["MAP_CENTER"])


@app.route("/gigs/new", methods=["GET", "POST"])
@login_required
@role_required("Customer", "Admin")
@limiter.limit("20 per hour", methods=["POST"])
def gigs_new():
    if request.method == "POST":
        f = request.form
        title = (f.get("title") or "").strip()[:255]
        description = (f.get("description") or "").strip()[:5000]
        service_type = (f.get("service_type") or "").strip()
        address = (f.get("address") or "").strip()[:500]
        city = (f.get("city") or "").strip()[:120]

        def fail(msg):
            flash(msg, "error")
            return render_template("gigs_new.html", form=f, service_types=SERVICE_TYPES), 400

        if not (title and description and address and city and f.get("date_requested")):
            return fail("Please fill in every field except price, GPS and photos.")
        if service_type not in SERVICE_TYPES:
            return fail("Please choose a service type.")
        try:
            date_requested = datetime.strptime(f.get("date_requested"), "%Y-%m-%d").date()
        except ValueError:
            return fail("Invalid date.")
        if date_requested < date.today() - timedelta(days=1):
            return fail("Requested date can't be in the past.")
        try:
            price = parse_number(f.get("price_estimate"), lo=0, hi=1_000_000)
        except ValueError:
            return fail("Price estimate must be a number between 0 and 1,000,000.")
        try:
            lat = parse_number(f.get("gps_lat"), lo=-90, hi=90)
            lng = parse_number(f.get("gps_lng"), lo=-180, hi=180)
        except ValueError:
            return fail("GPS coordinates look wrong. Tap 'Auto-fill GPS' or leave them blank.")
        if (lat is None) != (lng is None):
            return fail("Enter both latitude and longitude, or neither.")

        gig = Gig(title=title, description=description, service_type=service_type,
                  address=address, city=city, price_estimate=price, date_requested=date_requested,
                  customer_id=current_user.id, status="Open", gps_lat=lat, gps_lng=lng,
                  fee_percent=app.config["PLATFORM_FEE_PERCENT"])
        db.session.add(gig)
        db.session.commit()

        added, skipped = save_photos(gig, request.files.getlist("photos"))
        if skipped:
            flash_photo_result(0, skipped)
        flash("Gig posted! Contractors can now send you bids.", "success")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    return render_template("gigs_new.html", form={}, service_types=SERVICE_TYPES)


def message_threads(gig):
    """Contractor IDs that have a private thread on this gig (bidders + anyone who messaged)."""
    ids = {b.contractor_id for b in Bid.query.filter_by(gig_id=gig.id)}
    ids |= {cid for (cid,) in db.session.query(Message.contractor_id).filter_by(gig_id=gig.id).distinct()}
    return ids


@app.get("/jobs/<int:gig_id>")
def jobs_detail(gig_id):
    g = db.get_or_404(Gig, gig_id)
    if g.status == "Cancelled" and not can_manage(g):
        abort(404)
    photos = GigPhoto.query.filter_by(gig_id=gig_id).order_by(GigPhoto.uploaded_at.asc()).all()
    accepted = accepted_bid_for_gig(gig_id)
    all_bids = Bid.query.filter_by(gig_id=gig_id).order_by(Bid.bid_amount.asc()).all()

    # Bid amounts are private: the customer sees all of them, a contractor only their own.
    if can_manage(g):
        bids = all_bids
    elif current_user.is_authenticated:
        bids = [b for b in all_bids if b.contractor_id == current_user.id]
    else:
        bids = []
    ratings = {b.contractor_id: contractor_rating(b.contractor_id) for b in bids}
    my_bid = next((b for b in all_bids if current_user.is_authenticated
                   and b.contractor_id == current_user.id), None)

    # Private message thread between the customer and ONE contractor.
    threads, thread_cid, msgs, can_message = [], None, [], False
    if can_manage(g):
        cids = message_threads(g)
        threads = User.query.filter(User.id.in_(cids)).all() if cids else []
        wanted = request.args.get("thread", type=int)
        if wanted in cids:
            thread_cid = wanted
        elif accepted:
            thread_cid = accepted.contractor_id
        elif threads:
            thread_cid = threads[0].id
        can_message = thread_cid is not None
    elif current_user.is_authenticated and current_user.role == "Contractor":
        thread_cid = current_user.id
        can_message = bool(my_bid) or g.status == "Open"
    if thread_cid is not None:
        msgs = (Message.query.filter_by(gig_id=g.id, contractor_id=thread_cid)
                .order_by(Message.created_at.asc()).limit(500).all())

    return render_template(
        "job_detail.html", gig=g, photos=photos, bids=bids, bid_count=len(all_bids),
        ratings=ratings, accepted=accepted, my_bid=my_bid, threads=threads,
        thread_cid=thread_cid, messages=msgs, can_message=can_message,
        accepted_rating=contractor_rating(accepted.contractor_id) if accepted else None,
        review=Review.query.filter_by(gig_id=g.id).first(),
    )


@app.post("/jobs/<int:gig_id>/photos")
@login_required
@limiter.limit("30 per hour")
def add_photos(gig_id):
    gig = db.get_or_404(Gig, gig_id)
    if not can_manage(gig):
        abort(403)
    flash_photo_result(*save_photos(gig, request.files.getlist("photos")))
    return redirect(url_for("jobs_detail", gig_id=gig.id))


@app.post("/jobs/<int:gig_id>/photos/<int:photo_id>/delete")
@login_required
def delete_photo(gig_id, photo_id):
    gig = db.get_or_404(Gig, gig_id)
    photo = db.get_or_404(GigPhoto, photo_id)
    if not can_manage(gig) or photo.gig_id != gig.id:
        abort(403)
    remove_stored_photo(photo.filename)
    db.session.delete(photo)
    db.session.commit()
    flash("Photo removed.", "success")
    return redirect(url_for("jobs_detail", gig_id=gig.id))


@app.post("/jobs/<int:gig_id>/complete")
@login_required
def complete_gig(gig_id):
    gig = db.get_or_404(Gig, gig_id)
    if not can_manage(gig):
        abort(403)
    if gig.status != "In-Progress":
        flash("Only an in-progress job can be marked completed.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))
    gig.status = "Completed"
    gig.completed_at = utcnow()
    db.session.commit()
    accepted = accepted_bid_for_gig(gig.id)
    if accepted:
        notify(accepted.contractor, f"Job completed: {gig.title}",
               f"{gig.customer.name} marked \"{gig.title}\" as completed. Nice work!\n\n"
               f"{external_url('jobs_detail', gig_id=gig.id)}")
    flash("Marked as completed. Please leave a review for your contractor!", "success")
    return redirect(url_for("jobs_detail", gig_id=gig.id))


@app.post("/jobs/<int:gig_id>/cancel")
@login_required
def cancel_gig(gig_id):
    gig = db.get_or_404(Gig, gig_id)
    if not can_manage(gig):
        abort(403)
    if gig.status not in ("Open", "In-Progress"):
        flash("This gig can't be cancelled.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))
    gig.status = "Cancelled"
    db.session.commit()
    for b in Bid.query.filter_by(gig_id=gig.id):
        notify(b.contractor, f"Gig cancelled: {gig.title}",
               f"The customer cancelled \"{gig.title}\". No action is needed.")
    flash("Gig cancelled.", "success")
    return redirect(url_for("dashboard"))


# =============================================================================
# 7. Bids
# =============================================================================
@app.route("/bids/new", methods=["GET", "POST"])
@login_required
@role_required("Contractor", "Admin")
@limiter.limit("30 per hour", methods=["POST"])
def bids_new():
    gig_id = request.values.get("gig_id", type=int)
    if not gig_id:
        abort(400)
    gig = db.get_or_404(Gig, gig_id)

    if gig.status != "Open":
        flash("This gig is no longer open for bids.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))
    if gig.customer_id == current_user.id:
        flash("You can't bid on your own gig.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))
    if Bid.query.filter_by(gig_id=gig.id, contractor_id=current_user.id).first():
        flash("You already bid on this gig. Withdraw your bid first to change it.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    if request.method == "POST":
        try:
            amount = parse_number(request.form.get("bid_amount"), lo=1, hi=1_000_000, required=True)
        except ValueError:
            flash("Bid amount must be between $1 and $1,000,000.", "error")
            return render_template("bid_new.html", gig=gig), 400
        message = (request.form.get("message") or "").strip()[:2000]
        b = Bid(gig_id=gig.id, contractor_id=current_user.id, bid_amount=round(amount, 2), message=message)
        db.session.add(b)
        db.session.commit()
        notify(gig.customer, f"New bid on \"{gig.title}\": ${amount:,.2f}",
               f"{current_user.name} bid ${amount:,.2f} on your gig \"{gig.title}\".\n\n"
               f"{('Their note: ' + message) if message else ''}\n\n"
               f"Review and accept bids here:\n{external_url('jobs_detail', gig_id=gig.id)}")
        flash("Bid submitted. The customer has been notified.", "success")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    return render_template("bid_new.html", gig=gig)


@app.post("/bids/<int:bid_id>/withdraw")
@login_required
def bids_withdraw(bid_id):
    bid = db.get_or_404(Bid, bid_id)
    if bid.contractor_id != current_user.id:
        abort(403)
    if bid.accepted or bid.gig.status != "Open":
        flash("This bid can no longer be withdrawn. Message the customer instead.", "error")
        return redirect(url_for("jobs_detail", gig_id=bid.gig_id))
    gig_id = bid.gig_id
    db.session.delete(bid)
    db.session.commit()
    flash("Bid withdrawn.", "success")
    return redirect(url_for("jobs_detail", gig_id=gig_id))


@app.post("/bids/<int:bid_id>/accept")
@login_required
def bids_accept(bid_id):
    bid = db.get_or_404(Bid, bid_id)
    # Lock the gig row so two accepts at the same moment can't both win (Postgres).
    gig = Gig.query.filter_by(id=bid.gig_id).with_for_update().first_or_404()
    if not can_manage(gig):
        abort(403)
    if gig.status != "Open":
        flash("This gig already has an accepted bid.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    bid.accepted = True
    gig.status = "In-Progress"
    db.session.commit()

    link = external_url("jobs_detail", gig_id=gig.id)
    notify(bid.contractor, f"You won the job: {gig.title}",
           f"{gig.customer.name} accepted your ${bid.bid_amount:,.2f} bid on \"{gig.title}\".\n\n"
           f"Address: {gig.address}\nRequested date: {gig.date_requested}\n\n"
           f"Message the customer to confirm details:\n{link}")
    for other in Bid.query.filter(Bid.gig_id == gig.id, Bid.id != bid.id):
        notify(other.contractor, f"Update on \"{gig.title}\"",
               f"The customer chose another contractor for \"{gig.title}\". Thanks for bidding!")
    flash("Bid accepted. The contractor has been notified.", "success")
    return redirect(url_for("jobs_detail", gig_id=gig.id))


# =============================================================================
# 8. Messages, reviews, contractor profiles
# =============================================================================
@app.post("/jobs/<int:gig_id>/message")
@login_required
@limiter.limit("30 per minute;300 per day")
def send_message(gig_id):
    gig = db.get_or_404(Gig, gig_id)
    if can_manage(gig):
        thread_cid = request.form.get("contractor_id", type=int)
        if thread_cid not in message_threads(gig):
            abort(400)
        recipient = db.session.get(User, thread_cid)
    elif current_user.role == "Contractor":
        thread_cid = current_user.id
        has_bid = Bid.query.filter_by(gig_id=gig.id, contractor_id=current_user.id).first()
        if not has_bid and gig.status != "Open":
            abort(403)
        recipient = gig.customer
    else:
        abort(403)

    body = (request.form.get("body") or "").strip()[:4000]
    if not body:
        flash("Message cannot be empty.", "error")
    else:
        db.session.add(Message(gig_id=gig.id, contractor_id=thread_cid, sender_id=current_user.id, body=body))
        db.session.commit()
        thread_args = {"thread": thread_cid} if recipient and recipient.id == gig.customer_id else {}
        notify(recipient, f"New message about \"{gig.title}\"",
               f"{current_user.name} wrote:\n\n{body}\n\nReply here:\n"
               f"{external_url('jobs_detail', gig_id=gig.id, **thread_args)}#messages")
    return redirect(url_for("jobs_detail", gig_id=gig.id, thread=thread_cid) + "#messages")


@app.get("/contractors/<int:contractor_id>")
def contractor_profile(contractor_id):
    u = db.get_or_404(User, contractor_id)
    if u.role != "Contractor" or u.disabled:
        abort(404)
    prof = ContractorProfile.query.filter_by(contractor_id=u.id).first()
    rating = contractor_rating(u.id)
    reviews = Review.query.filter_by(contractor_id=u.id).order_by(Review.created_at.desc()).limit(50).all()
    jobs_done = (db.session.query(func.count(Gig.id)).select_from(Gig).join(Bid, Bid.gig_id == Gig.id)
                 .filter(Bid.contractor_id == u.id, Bid.accepted.is_(True), Gig.status == "Completed")
                 .scalar())
    return render_template("contractor_profile.html", contractor=u, prof=prof,
                           avg=rating["avg"], count=rating["count"], reviews=reviews, jobs_done=jobs_done)


@app.post("/jobs/<int:gig_id>/review")
@login_required
@role_required("Customer", "Admin")
def leave_review(gig_id):
    gig = db.get_or_404(Gig, gig_id)
    if not can_manage(gig):
        abort(403)
    if gig.status != "Completed":
        flash("You can review only after completion.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))
    accepted = accepted_bid_for_gig(gig.id)
    if not accepted:
        flash("No accepted contractor to review.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))
    stars = request.form.get("stars", type=int)
    if not stars or not 1 <= stars <= 5:
        flash("Stars must be 1–5.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))
    comment = (request.form.get("comment") or "").strip()[:2000]

    review = Review.query.filter_by(gig_id=gig.id).first()
    if review:
        review.stars, review.comment, review.created_at = stars, comment, utcnow()
    else:
        db.session.add(Review(gig_id=gig.id, contractor_id=accepted.contractor_id,
                              customer_id=gig.customer_id, stars=stars, comment=comment))
    db.session.commit()
    flash("Review saved. Thank you!", "success")
    return redirect(url_for("jobs_detail", gig_id=gig.id))


# =============================================================================
# 9. Dashboards, CSV export, admin
# =============================================================================
@app.get("/dashboard")
@login_required
def dashboard():
    if current_user.role == "Contractor":
        sub = db.session.query(Bid.gig_id).filter(Bid.contractor_id == current_user.id)
        gigs_to_quote = (Gig.query.filter(Gig.status == "Open", ~Gig.id.in_(sub),
                                          Gig.customer_id != current_user.id)
                         .order_by(Gig.date_requested.asc()).limit(50).all())
        my_bids = (Bid.query.filter(Bid.contractor_id == current_user.id)
                   .order_by(Bid.created_at.desc()).limit(100).all())
        upcoming = (Gig.query.join(Bid, Bid.gig_id == Gig.id)
                    .filter(Bid.contractor_id == current_user.id, Bid.accepted.is_(True),
                            Gig.status == "In-Progress")
                    .order_by(Gig.date_requested.asc()).all())
        return render_template("dashboard_contractor.html",
                               gigs_to_quote=gigs_to_quote, my_bids=my_bids, upcoming=upcoming)

    if current_user.is_admin and request.args.get("view") != "customer":
        return redirect(url_for("admin"))

    open_gigs = (Gig.query.filter(Gig.customer_id == current_user.id, Gig.status == "Open")
                 .order_by(Gig.created_at.desc()).all())
    bid_counts = dict(db.session.query(Bid.gig_id, func.count(Bid.id))
                      .filter(Bid.gig_id.in_([g.id for g in open_gigs] or [0])).group_by(Bid.gig_id).all())
    upcoming = (Gig.query.filter(Gig.customer_id == current_user.id, Gig.status == "In-Progress")
                .order_by(Gig.date_requested.asc()).all())
    bids_on_my_jobs = (db.session.query(Bid, Gig).join(Gig, Gig.id == Bid.gig_id)
                       .filter(Gig.customer_id == current_user.id, Gig.status == "Open")
                       .order_by(Gig.id.desc(), Bid.bid_amount.asc()).all())
    history_year = _history_rows(current_user.id)
    return render_template("dashboard_customer.html", open_gigs=open_gigs, bid_counts=bid_counts,
                           upcoming=upcoming, bids_on_my_jobs=bids_on_my_jobs,
                           history_year=history_year)


def _history_rows(customer_id):
    since = utcnow() - timedelta(days=365)
    gigs = (Gig.query.filter(Gig.customer_id == customer_id, Gig.status == "Completed",
                             Gig.completed_at.isnot(None), Gig.completed_at >= since)
            .order_by(Gig.completed_at.desc()).all())
    return [(g, accepted_bid_for_gig(g.id)) for g in gigs]


@app.get("/dashboard/export-year.csv")
@login_required
def export_year_csv():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Gig ID", "Title", "Service Type", "Address", "Completed (UTC)", "Contractor", "Amount (USD)"])
    for g, bid in _history_rows(current_user.id):
        w.writerow([g.id, csv_safe(g.title), csv_safe(g.service_type), csv_safe(g.address),
                    g.completed_at.strftime("%Y-%m-%d"),
                    csv_safe(bid.contractor.name if bid else ""),
                    f"{bid.bid_amount:.2f}" if bid else ""])
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=treegigs_past_year.csv"
    return resp


@app.get("/admin")
@login_required
@role_required("Admin")
def admin():
    stats = {
        "users": User.query.count(),
        "contractors": User.query.filter_by(role="Contractor").count(),
        "open_gigs": Gig.query.filter_by(status="Open").count(),
        "completed_gigs": Gig.query.filter_by(status="Completed").count(),
        "bids": Bid.query.count(),
    }
    q = (request.args.get("q") or "").strip().lower()
    users_q = User.query
    if q:
        users_q = users_q.filter(or_(User.email.contains(q), func.lower(User.display_name).contains(q)))
    users = users_q.order_by(User.created_at.desc()).limit(100).all()
    gigs = Gig.query.order_by(Gig.created_at.desc()).limit(100).all()
    return render_template("admin.html", stats=stats, users=users, gigs=gigs, q=q)


@app.post("/admin/users/<int:user_id>/toggle")
@login_required
@role_required("Admin")
def admin_toggle_user(user_id):
    u = db.get_or_404(User, user_id)
    if u.id == current_user.id:
        flash("You can't disable your own account.", "error")
    else:
        u.disabled = not u.disabled
        if u.disabled:
            u.session_token = _new_token()  # kick them out everywhere
        db.session.commit()
        flash(f"{u.email} {'disabled' if u.disabled else 're-enabled'}.", "success")
    return redirect(url_for("admin"))


# =============================================================================
# 10. Infrastructure: uploads, PWA, health, errors, security headers, CLI
# =============================================================================
@app.get("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(UPLOAD_DIR, filename, max_age=60 * 60 * 24 * 30)


@app.get("/sw.js")
def service_worker():
    """Served from the site root so it can control every page (a SW under /static/ can't)."""
    resp = make_response(render_template("sw.js", version=ASSET_VERSION))
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/offline")
def offline():
    return render_template("offline.html")


@app.get("/healthz")
@limiter.exempt
def healthz():
    try:
        db.session.execute(text("SELECT 1"))
        return {"status": "ok"}, 200
    except Exception:
        app.logger.exception("Health check failed")
        return {"status": "db-error"}, 503


ERROR_TEXT = {
    400: ("Bad request", "Something about that request didn't look right."),
    403: ("Not allowed", "You don't have permission to do that."),
    404: ("Not found", "We couldn't find that page. It may have been removed."),
    405: ("Not allowed", "That action isn't available here."),
    413: ("Upload too large", "Those files are too big. Try fewer or smaller photos."),
    429: ("Slow down", "Too many attempts. Please wait a few minutes and try again."),
    500: ("Something went wrong", "An unexpected error happened. Please try again."),
}


@app.errorhandler(CSRFError)
def handle_csrf(e):
    return render_template("error.html", code=400, title="Form expired",
                           message="Your form expired. Go back, refresh the page and try again."), 400


@app.errorhandler(HTTPException)
def handle_http(e):
    title, message = ERROR_TEXT.get(e.code, (e.name, e.description))
    return render_template("error.html", code=e.code, title=title, message=message), e.code


@app.errorhandler(Exception)
def handle_unexpected(e):
    db.session.rollback()
    app.logger.exception("Unhandled error on %s %s", request.method, request.path)
    title, message = ERROR_TEXT[500]
    return render_template("error.html", code=500, title=title, message=message), 500


_IMG_SOURCES = "'self' data: https://tile.openstreetmap.org" + (
    " https://*.blob.vercel-storage.com" if PHOTO_STORAGE == "blob" else "")
CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src " + _IMG_SOURCES,
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(self), camera=(), microphone=()")
    if IS_PRODUCTION:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    # Don't let the browser cache pages with personal info (back button after logout).
    if resp.mimetype == "text/html" and current_user.is_authenticated:
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.cli.command("create-admin")
@click.argument("email")
def create_admin(email):
    """Promote an existing account to Admin:  flask --app app create-admin you@example.com"""
    u = User.query.filter_by(email=email.strip().lower()).first()
    if not u:
        raise click.ClickException(f"No user with email {email}. Sign up on the site first.")
    u.role = "Admin"
    db.session.commit()
    click.echo(f"{u.email} is now an Admin.")


if __name__ == "__main__":
    # Local development only (Termux/laptop). Production runs gunicorn — see render.yaml.
    with app.app_context():
        migrate_upgrade()  # create/upgrade the local SQLite database
    app.run(host=os.getenv("HOST", "127.0.0.1"),
            port=int(os.getenv("PORT", "8000")),
            debug=_env_bool("FLASK_DEBUG", False))
