import os, csv, io, math
from datetime import datetime, timedelta

from dotenv import load_dotenv
load_dotenv()

from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix
from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, abort, make_response, jsonify, send_from_directory
)
from flask_sqlalchemy import SQLAlchemy
from flask_login import (
    LoginManager, UserMixin, login_user, logout_user,
    login_required, current_user
)
from werkzeug.security import generate_password_hash, check_password_hash
from flask.cli import with_appcontext
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from sqlalchemy import inspect, text
import click
import stripe

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_PATH = os.path.join(BASE_DIR, "treegigs.db")
# On Render, point UPLOAD_DIR at the persistent disk (see render.yaml) — the
# app's own filesystem is wiped on every deploy, which would delete gig photos.
UPLOAD_DIR = os.getenv("UPLOAD_DIR", os.path.join(BASE_DIR, "static", "uploads"))
try:
    os.makedirs(UPLOAD_DIR, exist_ok=True)
except OSError:
    # The pre-deploy step runs without the disk mounted; uploads aren't needed there.
    pass

ALLOWED_EXT = {"png", "jpg", "jpeg", "webp"}

def allowed_file(filename: str) -> bool:
    if "." not in filename:
        return False
    ext = filename.rsplit(".", 1)[1].lower().strip()
    return ext in ALLOWED_EXT

def database_url() -> str:
    url = os.getenv("DATABASE_URL", f"sqlite:///{DB_PATH}")
    # Render/Heroku hand out postgres:// URLs; SQLAlchemy needs an explicit driver.
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url

IS_PRODUCTION = bool(os.getenv("RENDER")) or os.getenv("FLASK_ENV") == "production"

app = Flask(__name__)
# Render terminates HTTPS at its proxy; trust its X-Forwarded-* headers so
# request.scheme/host and client IPs (used by rate limiting) are correct.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "change-this-in-prod")
app.config["SQLALCHEMY_DATABASE_URI"] = database_url()
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25 MB per request (several phone photos)

# Cookie hardening. Keep SESSION_COOKIE_SECURE off only for local plain-HTTP dev.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.getenv("SESSION_COOKIE_SECURE", "true").lower() != "false"
app.config["REMEMBER_COOKIE_HTTPONLY"] = True
app.config["REMEMBER_COOKIE_SECURE"] = app.config["SESSION_COOKIE_SECURE"]

if app.config["SECRET_KEY"] == "change-this-in-prod":
    if IS_PRODUCTION:
        raise RuntimeError("SECRET_KEY must be set in production.")
    app.logger.warning(
        "SECRET_KEY is not set — using an insecure default. "
        "Set the SECRET_KEY environment variable before deploying."
    )

# Stripe Connect
stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "")
app.config["STRIPE_PUBLISHABLE_KEY"] = os.getenv("STRIPE_PUBLISHABLE_KEY", "")
app.config["STRIPE_WEBHOOK_SECRET"] = os.getenv("STRIPE_WEBHOOK_SECRET", "")
app.config["STRIPE_CONNECT_WEBHOOK_SECRET"] = os.getenv("STRIPE_CONNECT_WEBHOOK_SECRET", "")
# Public base URL Stripe redirects back to, e.g. https://treegigs.onrender.com (no trailing slash).
# Falls back to the incoming request's host if unset (fine for local dev).
app.config["APP_BASE_URL"] = os.getenv("APP_BASE_URL", "")

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"

csrf = CSRFProtect(app)
# No global default limit: "50 per hour" for every route locked normal users out
# after ~50 page views and could throttle Stripe's webhook deliveries.
# Sensitive routes carry their own limits below.
limiter = Limiter(get_remote_address, app=app, storage_uri=os.getenv("RATELIMIT_STORAGE_URI", "memory://"))

def absolute_url(path: str) -> str:
    base = app.config["APP_BASE_URL"].rstrip("/") if app.config["APP_BASE_URL"] else request.host_url.rstrip("/")
    return f"{base}{path}"

def parse_money(raw, min_value=None, max_value=1_000_000):
    """Parse a dollar amount from a form field; None if missing/invalid/out of range."""
    try:
        value = round(float(raw), 2)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value > max_value:
        return None
    if min_value is not None and value < min_value:
        return None
    return value

def parse_coord(raw, limit):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or abs(value) > limit:
        return None
    return value

def save_photos(gig, files) -> int:
    added = 0
    for f in files:
        if not f or not f.filename or not allowed_file(f.filename):
            continue
        safe = secure_filename(f.filename)
        stamp = datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
        stored = f"gig{gig.id}_{stamp}_{safe}"
        f.save(os.path.join(UPLOAD_DIR, stored))
        db.session.add(GigPhoto(gig_id=gig.id, filename=stored))
        added += 1
    return added

@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if app.config["SESSION_COOKIE_SECURE"]:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp

@app.context_processor
def inject_now():
    return {"current_year": datetime.utcnow().year}

@app.errorhandler(stripe.StripeError)
def stripe_error(e):
    app.logger.exception("Stripe API error: %s", e)
    flash("Our payment provider returned an error — please try again in a minute.", "error")
    return redirect(request.referrer or url_for("dashboard"))

@app.errorhandler(413)
def too_large(_e):
    flash("Upload too large — keep photos under 25 MB total per upload.", "error")
    return redirect(request.referrer or url_for("home"))

# ---------------- Models ----------------
class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(32), nullable=False, default="Customer")  # Customer | Contractor | Admin
    display_name = db.Column(db.String(120))
    phone = db.Column(db.String(40))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Stripe Connect (contractors only): the connected account that receives payouts.
    stripe_account_id = db.Column(db.String(255))
    stripe_charges_enabled = db.Column(db.Boolean, default=False, nullable=False)

    def set_password(self, pw): self.password_hash = generate_password_hash(pw)
    def check_password(self, pw): return check_password_hash(self.password_hash, pw)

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
    address = db.Column(db.Text, nullable=False)
    gps_lat = db.Column(db.Float)
    gps_lng = db.Column(db.Float)
    price_estimate = db.Column(db.Float)
    date_requested = db.Column(db.Date, nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    status = db.Column(db.String(32), nullable=False, default="Open")  # Open | In-Progress | Completed
    completed_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # payment
    payment_status = db.Column(db.String(32), default="Unpaid", nullable=False)  # Unpaid | Pending | Paid
    fee_percent = db.Column(db.Float, default=10.0, nullable=False)
    stripe_checkout_session_id = db.Column(db.String(255))
    stripe_payment_intent_id = db.Column(db.String(255))

class GigPhoto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    gig_id = db.Column(db.Integer, db.ForeignKey("gig.id"), nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)

class Bid(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    gig_id = db.Column(db.Integer, db.ForeignKey("gig.id"), nullable=False, index=True)
    contractor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    bid_amount = db.Column(db.Float, nullable=False)
    message = db.Column(db.Text)
    accepted = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

class Message(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    gig_id = db.Column(db.Integer, db.ForeignKey("gig.id"), nullable=False, index=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Review(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    gig_id = db.Column(db.Integer, db.ForeignKey("gig.id"), nullable=False, index=True)
    contractor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    stars = db.Column(db.Integer, nullable=False)  # 1..5
    comment = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

@login_manager.user_loader
def load_user(uid): return User.query.get(int(uid))

# ---------------- CLI ----------------
@app.cli.command("init-db")
@with_appcontext
def init_db():
    db.create_all()
    click.echo("Database initialized.")

def _col_exists(conn, table, col):
    # Inspect through the same connection: a second connection would block on the
    # lock our own ALTER TABLE holds (deadlocks on Postgres).
    return col in [c["name"] for c in inspect(conn).get_columns(table)]

@app.cli.command("upgrade-db")
@with_appcontext
def upgrade_db():
    """
    Adds new tables/columns without dropping data. Works against sqlite (local
    dev) and Postgres (Render) since it goes through SQLAlchemy's engine
    instead of the sqlite3 module directly.
    """
    db.create_all()  # picks up any brand-new tables

    additions = [
        ("user", "phone", "VARCHAR(40)"),
        ("user", "stripe_account_id", "VARCHAR(255)"),
        ("user", "stripe_charges_enabled", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("gig", "payment_status", "VARCHAR(32) NOT NULL DEFAULT 'Unpaid'"),
        ("gig", "fee_percent", "REAL NOT NULL DEFAULT 10.0"),
        ("gig", "stripe_checkout_session_id", "VARCHAR(255)"),
        ("gig", "stripe_payment_intent_id", "VARCHAR(255)"),
    ]
    engine = db.engine
    quote = engine.dialect.identifier_preparer.quote  # "user" is a reserved word in Postgres
    with engine.begin() as conn:
        for table, col, coltype in additions:
            if not _col_exists(conn, table, col):
                conn.execute(text(f"ALTER TABLE {quote(table)} ADD COLUMN {quote(col)} {coltype}"))
                click.echo(f"Added {table}.{col}")
    click.echo("Upgrade complete.")

@app.cli.command("create-admin")
@click.argument("email")
@click.password_option()
@with_appcontext
def create_admin(email, password):
    """Create an Admin user, or promote an existing one: flask create-admin you@example.com"""
    email = email.strip().lower()
    u = User.query.filter_by(email=email).first()
    if u:
        u.role = "Admin"
        click.echo(f"Promoted {email} to Admin (password unchanged).")
    else:
        u = User(email=email, role="Admin", display_name="Admin")
        u.set_password(password)
        db.session.add(u)
        click.echo(f"Created Admin {email}.")
    db.session.commit()

# ---------------- Helpers ----------------
def role_required(*roles):
    def deco(fn):
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                return login_manager.unauthorized()
            if current_user.role not in roles:
                abort(403)
            return fn(*args, **kwargs)
        wrapped.__name__ = fn.__name__
        return wrapped
    return deco

def accepted_bid_for_gig(gig_id: int):
    return Bid.query.filter_by(gig_id=gig_id, accepted=True).first()

def can_view_gig(gig: Gig) -> bool:
    if not current_user.is_authenticated:
        return False
    if current_user.role == "Admin":
        return True
    if gig.customer_id == current_user.id:
        return True
    # contractor who placed bid can view
    b = Bid.query.filter_by(gig_id=gig.id, contractor_id=current_user.id).first()
    return b is not None

# ---------------- Auth ----------------
@app.route("/signup", methods=["GET", "POST"])
@limiter.limit("20 per hour")
def signup():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = (request.form.get("password") or "").strip()
        display_name = (request.form.get("display_name") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        role = request.form.get("role") or "Customer"
        if role not in ("Customer", "Contractor"): role = "Customer"

        if not email or not password:
            flash("Email and password are required", "error")
            return redirect(url_for("signup"))
        if len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
            return redirect(url_for("signup"))
        if User.query.filter_by(email=email).first():
            flash("Email already registered", "error")
            return redirect(url_for("signup"))

        u = User(email=email, display_name=display_name, phone=phone, role=role)
        u.set_password(password)
        db.session.add(u)
        db.session.commit()

        # auto-create contractor profile
        if role == "Contractor":
            prof = ContractorProfile(contractor_id=u.id, bio="", insured=False, equipment="", service_radius_miles=25)
            db.session.add(prof); db.session.commit()

        login_user(u)
        return redirect(url_for("dashboard"))
    return render_template("signup.html")

@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def login():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = (request.form.get("password") or "").strip()
        u = User.query.filter_by(email=email).first()
        if not u or not u.check_password(password):
            flash("Invalid credentials", "error")
            return redirect(url_for("login"))
        login_user(u)
        return redirect(url_for("dashboard"))
    return render_template("login.html")

@app.get("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("home"))

# ---------------- Pages ----------------
@app.get("/")
def home():
    return render_template("home.html")

@app.get("/healthz")
def healthz():
    db.session.execute(text("SELECT 1"))
    return jsonify(ok=True)

@app.get("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(UPLOAD_DIR, filename, max_age=7 * 24 * 3600)

@app.get("/terms")
def terms():
    return render_template("terms.html")

@app.get("/privacy")
def privacy():
    return render_template("privacy.html")

@app.get("/account")
@login_required
def account():
    prof = None
    if current_user.role == "Contractor":
        prof = ContractorProfile.query.filter_by(contractor_id=current_user.id).first()
        if not prof:
            prof = ContractorProfile(contractor_id=current_user.id, bio="", insured=False, equipment="", service_radius_miles=25)
            db.session.add(prof); db.session.commit()
    return render_template("account.html", prof=prof)

@app.post("/account/save")
@login_required
def account_save():
    current_user.display_name = (request.form.get("display_name") or "").strip()
    current_user.phone = (request.form.get("phone") or "").strip()

    # contractor profile fields
    if current_user.role == "Contractor":
        prof = ContractorProfile.query.filter_by(contractor_id=current_user.id).first()
        if not prof:
            prof = ContractorProfile(contractor_id=current_user.id)
            db.session.add(prof)
        prof.bio = (request.form.get("bio") or "").strip()
        prof.insured = (request.form.get("insured") == "on")
        prof.equipment = (request.form.get("equipment") or "").strip()
        try:
            prof.service_radius_miles = int(request.form.get("service_radius_miles") or "25")
        except Exception:
            prof.service_radius_miles = 25

    db.session.commit()
    flash("Account updated.", "success")
    return redirect(url_for("account"))

@app.post("/account/role")
@login_required
def set_role():
    role = request.form.get("role", "Customer")
    if role not in ("Customer", "Contractor"):
        abort(400)

    # if switching to contractor, ensure profile exists
    if role == "Contractor" and current_user.role != "Contractor":
        prof = ContractorProfile.query.filter_by(contractor_id=current_user.id).first()
        if not prof:
            db.session.add(ContractorProfile(contractor_id=current_user.id, bio="", insured=False, equipment="", service_radius_miles=25))

    current_user.role = role
    db.session.commit()
    flash(f"Role updated to {role}", "success")
    return redirect(url_for("dashboard"))

# ---------------- Stripe Connect (contractor payouts) ----------------
@app.get("/connect/onboard")
@login_required
@role_required("Contractor")
def connect_onboard():
    if not stripe.api_key:
        flash("Payments aren't configured on this server yet.", "error")
        return redirect(url_for("account"))

    if not current_user.stripe_account_id:
        account_obj = stripe.Account.create(
            type="express",
            email=current_user.email,
            capabilities={
                "card_payments": {"requested": True},
                "transfers": {"requested": True},
            },
        )
        current_user.stripe_account_id = account_obj.id
        db.session.commit()

    link = stripe.AccountLink.create(
        account=current_user.stripe_account_id,
        refresh_url=absolute_url(url_for("connect_onboard")),
        return_url=absolute_url(url_for("connect_return")),
        type="account_onboarding",
    )
    return redirect(link.url, code=303)

@app.get("/connect/return")
@login_required
@role_required("Contractor")
def connect_return():
    if current_user.stripe_account_id:
        account_obj = stripe.Account.retrieve(current_user.stripe_account_id)
        current_user.stripe_charges_enabled = bool(account_obj.charges_enabled)
        db.session.commit()
        if current_user.stripe_charges_enabled:
            flash("Stripe is connected — you can now get paid directly for accepted jobs.", "success")
        else:
            flash("Almost done — Stripe still needs a few more onboarding details from you.", "error")
    return redirect(url_for("account"))

# ---------------- Gigs ----------------
@app.get("/gigs")
def gigs_list():
    q = Gig.query.order_by(Gig.created_at.desc())
    status = request.args.get("status")
    if status:
        q = q.filter(Gig.status == status)
    gigs = q.limit(300).all()
    return render_template("gigs_list.html", gigs=gigs)

@app.get("/gigs/map")
def gigs_map():
    status = request.args.get("status")
    q = Gig.query
    if status:
        q = q.filter(Gig.status == status)
    gigs = q.order_by(Gig.created_at.desc()).limit(500).all()
    # only show gigs with lat/lng on map markers. Coordinates are rounded to
    # ~1 km so the public map doesn't pinpoint a customer's house.
    gigs_markers = [
        {"id": g.id, "title": g.title, "service_type": g.service_type,
         "gps_lat": round(g.gps_lat, 2), "gps_lng": round(g.gps_lng, 2)}
        for g in gigs if g.gps_lat is not None and g.gps_lng is not None
    ]
    return render_template("gigs_map.html", gigs=gigs_markers, status=status or "")

@app.route("/gigs/new", methods=["GET", "POST"])
@login_required
@role_required("Customer", "Admin")
def gigs_new():
    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        description = (request.form.get("description") or "").strip()
        service_type = (request.form.get("service_type") or "").strip()
        address = (request.form.get("address") or "").strip()
        price_estimate = request.form.get("price_estimate")
        date_requested_str = request.form.get("date_requested")
        lat = request.form.get("gps_lat"); lng = request.form.get("gps_lng")

        if not (title and description and service_type and address and date_requested_str):
            flash("All fields except price are required", "error")
            return redirect(url_for("gigs_new"))

        try:
            date_requested = datetime.strptime(date_requested_str, "%Y-%m-%d").date()
        except Exception:
            flash("Invalid date", "error")
            return redirect(url_for("gigs_new"))

        gig = Gig(
            title=title,
            description=description,
            service_type=service_type,
            address=address,
            price_estimate=parse_money(price_estimate, min_value=0) if price_estimate else None,
            date_requested=date_requested,
            customer_id=current_user.id,
            status="Open",
            gps_lat=parse_coord(lat, 90),
            gps_lng=parse_coord(lng, 180),
        )
        db.session.add(gig)
        db.session.commit()

        save_photos(gig, request.files.getlist("photos"))
        db.session.commit()

        flash("Gig posted.", "success")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    return render_template("gigs_new.html")

@app.get("/jobs/<int:gig_id>")
def jobs_detail(gig_id):
    g = Gig.query.get_or_404(gig_id)
    bids = Bid.query.filter_by(gig_id=gig_id).order_by(Bid.created_at.desc()).all()
    photos = GigPhoto.query.filter_by(gig_id=gig_id).order_by(GigPhoto.uploaded_at.desc()).all()
    accepted = accepted_bid_for_gig(gig_id)
    msgs = Message.query.filter_by(gig_id=gig_id).order_by(Message.created_at.asc()).limit(300).all()

    # compute contractor rating + payout readiness if accepted bid exists
    contractor_rating = None
    contractor_stripe_ready = False
    if accepted:
        agg = db.session.query(db.func.avg(Review.stars), db.func.count(Review.id)).filter(Review.contractor_id == accepted.contractor_id).first()
        avg, cnt = agg[0], agg[1]
        contractor_rating = {"avg": float(avg) if avg else None, "count": int(cnt)}

        contractor = User.query.get(accepted.contractor_id)
        contractor_stripe_ready = bool(contractor and contractor.stripe_account_id and contractor.stripe_charges_enabled)

    paid = request.args.get("paid")
    if paid == "1" and g.payment_status != "Paid":
        flash("Payment received — confirming with Stripe, this page will update shortly.", "success")
    elif paid == "0":
        flash("Payment was cancelled.", "error")

    return render_template(
        "job_detail.html",
        gig=g,
        bids=bids,
        photos=photos,
        accepted=accepted,
        messages=msgs,
        contractor_rating=contractor_rating,
        contractor_stripe_ready=contractor_stripe_ready,
        # Chat is private to the customer, contractors who bid, and admins.
        can_chat=can_view_gig(g),
    )

# ---------------- Photos (additional uploads after posting) ----------------
@app.post("/jobs/<int:gig_id>/photos")
@login_required
def add_photos(gig_id):
    gig = Gig.query.get_or_404(gig_id)
    if current_user.role != "Admin" and gig.customer_id != current_user.id:
        abort(403)

    added = save_photos(gig, request.files.getlist("photos"))
    db.session.commit()
    flash(f"Added {added} photo(s).", "success")
    return redirect(url_for("jobs_detail", gig_id=gig.id))

# ---------------- Bids ----------------
@app.route("/bids/new", methods=["GET", "POST"])
@login_required
@role_required("Contractor", "Admin")
def bids_new():
    gig_id = request.args.get("gig_id") or request.form.get("gig_id")
    if not gig_id:
        abort(400)
    gig = Gig.query.get_or_404(int(gig_id))

    if gig.status != "Open":
        flash("This gig is no longer open for bids.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))
    if gig.customer_id == current_user.id:
        flash("You can't bid on your own gig.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    if request.method == "POST":
        # Stripe's minimum charge is $0.50, so anything under $1 can't be paid.
        bid_amount = parse_money(request.form.get("bid_amount"), min_value=1)
        if bid_amount is None:
            flash("Enter a bid between $1 and $1,000,000.", "error")
            return redirect(url_for("bids_new", gig_id=gig.id))

        message = request.form.get("message", "")
        existing = Bid.query.filter_by(gig_id=gig.id, contractor_id=current_user.id).first()
        if existing:
            flash("You already bid on this gig.", "error")
            return redirect(url_for("jobs_detail", gig_id=gig.id))

        b = Bid(gig_id=gig.id, contractor_id=current_user.id, bid_amount=bid_amount, message=message)
        db.session.add(b)
        db.session.commit()
        flash("Bid submitted.", "success")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    return render_template("bid_new.html", gig=gig)

@app.post("/bids/<int:bid_id>/accept")
@login_required
def bids_accept(bid_id):
    bid = Bid.query.get_or_404(bid_id)
    gig = Gig.query.get_or_404(bid.gig_id)
    if current_user.role != "Admin" and gig.customer_id != current_user.id:
        abort(403)
    if gig.status != "Open":
        flash("A bid has already been accepted for this gig.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    bid.accepted = True
    gig.status = "In-Progress"
    gig.payment_status = "Pending"

    for other in Bid.query.filter(Bid.gig_id == gig.id, Bid.id != bid.id).all():
        other.accepted = False

    db.session.commit()
    flash("Bid accepted. Gig moved to In-Progress.", "success")
    return redirect(url_for("jobs_detail", gig_id=gig.id))

@app.post("/jobs/<int:gig_id>/complete")
@login_required
def complete_gig(gig_id):
    gig = Gig.query.get_or_404(gig_id)
    if current_user.role != "Admin" and gig.customer_id != current_user.id:
        abort(403)
    if gig.status != "In-Progress":
        flash("Only in-progress jobs can be marked completed.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))
    gig.status = "Completed"
    gig.completed_at = datetime.utcnow()
    db.session.commit()
    flash("Marked as Completed.", "success")
    return redirect(url_for("jobs_detail", gig_id=gig.id))

# ---------------- Payments (Stripe Checkout + Connect) ----------------
@app.post("/jobs/<int:gig_id>/checkout")
@login_required
@limiter.limit("10 per minute")
def create_checkout(gig_id):
    gig = Gig.query.get_or_404(gig_id)
    if current_user.role != "Admin" and gig.customer_id != current_user.id:
        abort(403)

    bid = accepted_bid_for_gig(gig.id)
    if not bid:
        flash("No accepted bid to pay for.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    if gig.payment_status == "Paid":
        flash("This job is already paid.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    contractor = User.query.get(bid.contractor_id)
    if not contractor or not contractor.stripe_account_id or not contractor.stripe_charges_enabled:
        flash("The contractor hasn't finished payment setup yet — ask them to connect Stripe in their account.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    if not stripe.api_key:
        flash("Payments aren't configured on this server yet.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    total_cents = round(bid.bid_amount * (1 + gig.fee_percent / 100.0) * 100)
    fee_cents = round(bid.bid_amount * (gig.fee_percent / 100.0) * 100)

    session = stripe.checkout.Session.create(
        mode="payment",
        payment_method_types=["card"],
        line_items=[{
            "price_data": {
                "currency": "usd",
                "product_data": {"name": f"TreeGigs job #{gig.id}: {gig.title}"},
                "unit_amount": total_cents,
            },
            "quantity": 1,
        }],
        payment_intent_data={
            "application_fee_amount": fee_cents,
            "transfer_data": {"destination": contractor.stripe_account_id},
        },
        client_reference_id=str(gig.id),
        metadata={"gig_id": str(gig.id)},
        success_url=absolute_url(url_for("jobs_detail", gig_id=gig.id)) + "?paid=1",
        cancel_url=absolute_url(url_for("jobs_detail", gig_id=gig.id)) + "?paid=0",
    )
    gig.stripe_checkout_session_id = session.id
    db.session.commit()
    return redirect(session.url, code=303)

@app.post("/webhooks/stripe")
@csrf.exempt
def stripe_webhook():
    payload = request.data
    sig_header = request.headers.get("Stripe-Signature", "")
    # Stripe signs "your account" and "connected accounts" endpoints with
    # different secrets; accept either.
    event = None
    for secret in (app.config["STRIPE_WEBHOOK_SECRET"], app.config["STRIPE_CONNECT_WEBHOOK_SECRET"]):
        if not secret:
            continue
        try:
            event = stripe.Webhook.construct_event(payload, sig_header, secret)
            break
        except Exception:
            continue
    if event is None:
        abort(400)

    if event["type"] in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        session_obj = event["data"]["object"]
        gig_id = session_obj.get("client_reference_id") or (session_obj.get("metadata") or {}).get("gig_id")
        # "completed" can fire before delayed payment methods actually settle.
        if gig_id and session_obj.get("payment_status") == "paid":
            gig = Gig.query.get(int(gig_id))
            if gig:
                gig.payment_status = "Paid"
                gig.stripe_payment_intent_id = session_obj.get("payment_intent")
                db.session.commit()

    elif event["type"] == "account.updated":
        # Contractor finished (or lost) Stripe onboarding outside our return URL.
        account_obj = event["data"]["object"]
        u = User.query.filter_by(stripe_account_id=account_obj.get("id")).first()
        if u:
            u.stripe_charges_enabled = bool(account_obj.get("charges_enabled"))
            db.session.commit()

    return jsonify(received=True), 200

# ---------------- Messaging ----------------
@app.post("/jobs/<int:gig_id>/message")
@login_required
@limiter.limit("30 per minute")
def send_message(gig_id):
    gig = Gig.query.get_or_404(gig_id)
    if not can_view_gig(gig):
        abort(403)

    body = (request.form.get("body") or "").strip()
    if not body:
        flash("Message cannot be empty.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    db.session.add(Message(gig_id=gig.id, sender_id=current_user.id, body=body))
    db.session.commit()
    return redirect(url_for("jobs_detail", gig_id=gig.id))

# ---------------- Contractor profile + reviews ----------------
@app.get("/contractors/<int:contractor_id>")
def contractor_profile(contractor_id):
    u = User.query.get_or_404(contractor_id)
    if u.role != "Contractor":
        abort(404)
    prof = ContractorProfile.query.filter_by(contractor_id=u.id).first()
    agg = db.session.query(db.func.avg(Review.stars), db.func.count(Review.id)).filter(Review.contractor_id == u.id).first()
    avg, cnt = agg[0], agg[1]
    reviews = Review.query.filter_by(contractor_id=u.id).order_by(Review.created_at.desc()).limit(50).all()
    return render_template("contractor_profile.html", contractor=u, prof=prof, avg=avg, count=cnt, reviews=reviews)

@app.post("/jobs/<int:gig_id>/review")
@login_required
@role_required("Customer", "Admin")
def leave_review(gig_id):
    gig = Gig.query.get_or_404(gig_id)
    if gig.customer_id != current_user.id and current_user.role != "Admin":
        abort(403)
    if gig.status != "Completed":
        flash("You can review only after completion.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    accepted = accepted_bid_for_gig(gig.id)
    if not accepted:
        flash("No accepted contractor to review.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    try:
        stars = int(request.form.get("stars"))
    except Exception:
        stars = 0
    if stars < 1 or stars > 5:
        flash("Stars must be 1–5.", "error")
        return redirect(url_for("jobs_detail", gig_id=gig.id))

    comment = (request.form.get("comment") or "").strip()

    # one review per gig
    existing = Review.query.filter_by(gig_id=gig.id, customer_id=current_user.id).first()
    if existing:
        existing.stars = stars
        existing.comment = comment
        existing.created_at = datetime.utcnow()
    else:
        db.session.add(Review(
            gig_id=gig.id,
            contractor_id=accepted.contractor_id,
            customer_id=current_user.id,
            stars=stars,
            comment=comment
        ))
    db.session.commit()
    flash("Review saved.", "success")
    return redirect(url_for("jobs_detail", gig_id=gig.id))

# ---------------- Dashboard + CSV ----------------
@app.get("/dashboard")
@login_required
def dashboard():
    if current_user.role == "Contractor":
        sub = db.session.query(Bid.gig_id).filter(Bid.contractor_id == current_user.id)
        gigs_to_quote = (Gig.query.filter(Gig.status == "Open").filter(~Gig.id.in_(sub))
                         .order_by(Gig.date_requested.asc()).limit(50).all())
        my_bids = (Bid.query.filter(Bid.contractor_id == current_user.id)
                   .order_by(Bid.created_at.desc()).limit(100).all())
        upcoming = (db.session.query(Gig).join(Bid, Bid.gig_id == Gig.id)
                    .filter(Bid.contractor_id == current_user.id, Bid.accepted == True)
                    .filter(Gig.status == "In-Progress")
                    .order_by(Gig.date_requested.asc()).all())
        return render_template("dashboard_contractor.html",
                               gigs_to_quote=gigs_to_quote, my_bids=my_bids, upcoming=upcoming)

    # Customer
    today = datetime.utcnow().date()
    past_year = today - timedelta(days=365)
    upcoming = (Gig.query.filter(Gig.customer_id == current_user.id, Gig.status == "In-Progress")
                .order_by(Gig.date_requested.asc()).all())
    bids_on_my_jobs = (db.session.query(Bid, Gig).join(Gig, Gig.id == Bid.gig_id)
                       .filter(Gig.customer_id == current_user.id, Gig.status.in_(["Open", "In-Progress"]))
                       .order_by(Gig.id.desc(), Bid.created_at.desc()).all())
    history_year = (Gig.query.filter(Gig.customer_id == current_user.id, Gig.status == "Completed")
                    .filter(Gig.completed_at.isnot(None),
                            Gig.completed_at >= datetime.combine(past_year, datetime.min.time()))
                    .order_by(Gig.completed_at.desc()).all())
    return render_template("dashboard_customer.html",
                           upcoming=upcoming, bids_on_my_jobs=bids_on_my_jobs,
                           history_year=history_year, past_year_date=past_year)

@app.get("/dashboard/export-year.csv")
@login_required
def export_year_csv():
    if current_user.role != "Customer":
        abort(403)
    today = datetime.utcnow().date()
    past_year = today - timedelta(days=365)
    rows = (Gig.query.filter(Gig.customer_id == current_user.id, Gig.status == "Completed")
            .filter(Gig.completed_at.isnot(None),
                    Gig.completed_at >= datetime.combine(past_year, datetime.min.time()))
            .order_by(Gig.completed_at.desc()).all())
    buf = io.StringIO(); w = csv.writer(buf)
    w.writerow(["Gig ID","Title","Service Type","Completed At (UTC)","Estimate"])
    for g in rows:
        w.writerow([g.id, g.title, g.service_type,
                    g.completed_at.strftime("%Y-%m-%d %H:%M") if g.completed_at else "",
                    f"{g.price_estimate or ''}"])
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "text/csv"
    resp.headers["Content-Disposition"] = "attachment; filename=treegigs_year_history.csv"
    return resp

# ---------------- On-phone cache reset ----------------
@app.get("/dev")
def dev_tools():
    return """
    <h3>Dev Tools</h3>
    <button onclick="force()">Force update (clear SW + caches)</button>
    <script>
    async function force(){
      if ('serviceWorker' in navigator) {
        const regs = await navigator.serviceWorker.getRegistrations();
        for (const r of regs) { await r.unregister(); }
      }
      if (window.caches) {
        const keys = await caches.keys();
        for (const k of keys) { await caches.delete(k); }
      }
      localStorage.clear(); sessionStorage.clear();
      location.reload(true);
    }
    </script>
    """

if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", os.getenv("FLASK_RUN_PORT", "8000")))
    app.run(host=host, port=port)
