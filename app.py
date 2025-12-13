import os, csv, io, sqlite3
from datetime import datetime, timedelta
from werkzeug.utils import secure_filename

from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, abort, make_response
)
from flask_sqlalchemy import SQLAlchemy
from flask_login import (
    LoginManager, UserMixin, login_user, logout_user,
    login_required, current_user
)
from werkzeug.security import generate_password_hash, check_password_hash
from flask.cli import with_appcontext
import click

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_PATH = os.path.join(BASE_DIR, "treegigs.db")
UPLOAD_DIR = os.path.join(BASE_DIR, "static", "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

ALLOWED_EXT = {"png", "jpg", "jpeg", "webp"}

def allowed_file(filename: str) -> bool:
    if "." not in filename:
        return False
    ext = filename.rsplit(".", 1)[1].lower().strip()
    return ext in ALLOWED_EXT

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "change-this-in-prod")
app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL", f"sqlite:///{DB_PATH}")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# payment placeholders (replace later)
app.config["PAYPAL_CHECKOUT_URL"] = os.getenv("PAYPAL_CHECKOUT_URL", "https://www.paypal.com/")
app.config["STRIPE_CHECKOUT_URL"] = os.getenv("STRIPE_CHECKOUT_URL", "https://checkout.stripe.com/")

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"

# ---------------- Models ----------------
class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(32), nullable=False, default="Customer")  # Customer | Contractor | Admin
    display_name = db.Column(db.String(120))
    phone = db.Column(db.String(40))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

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

    # payment fields (placeholder)
    payment_status = db.Column(db.String(32), default="Unpaid", nullable=False)  # Unpaid | Pending | Paid
    fee_percent = db.Column(db.Float, default=10.0, nullable=False)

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

def _col_exists(db_file, table, col):
    con = sqlite3.connect(db_file)
    try:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()]
        return col in cols
    finally:
        con.close()

@app.cli.command("upgrade-db")
@with_appcontext
def upgrade_db():
    """
    Adds columns/tables safely for sqlite. For new tables, db.create_all() handles them.
    For new columns in existing tables, we ALTER.
    """
    uri = app.config["SQLALCHEMY_DATABASE_URI"]
    if not uri.startswith("sqlite:///"):
        click.echo("Upgrader supports sqlite:/// only.")
        return
    f = uri.replace("sqlite:///", "")

    # ensure new tables exist
    db.create_all()

    con = sqlite3.connect(f); cur = con.cursor()
    try:
        # user table additions
        if not _col_exists(f, "user", "phone"):
            cur.execute("ALTER TABLE user ADD COLUMN phone TEXT")
            click.echo("Added user.phone")

        # gig payment columns
        if not _col_exists(f, "gig", "payment_status"):
            cur.execute("ALTER TABLE gig ADD COLUMN payment_status TEXT NOT NULL DEFAULT 'Unpaid'")
            click.echo("Added gig.payment_status")
        if not _col_exists(f, "gig", "fee_percent"):
            cur.execute("ALTER TABLE gig ADD COLUMN fee_percent REAL NOT NULL DEFAULT 10.0")
            click.echo("Added gig.fee_percent")

        con.commit()
        click.echo("Upgrade complete.")
    finally:
        con.close()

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
    # only show gigs with lat/lng on map markers
    gigs_markers = [g for g in gigs if g.gps_lat is not None and g.gps_lng is not None]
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
            price_estimate=float(price_estimate) if price_estimate else None,
            date_requested=date_requested,
            customer_id=current_user.id,
            status="Open",
            gps_lat=float(lat) if lat else None,
            gps_lng=float(lng) if lng else None,
        )
        db.session.add(gig)
        db.session.commit()

        # handle photos (multiple)
        files = request.files.getlist("photos")
        for f in files:
            if not f or not f.filename:
                continue
            if not allowed_file(f.filename):
                continue
            safe = secure_filename(f.filename)
            stamp = datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
            stored = f"gig{gig.id}_{stamp}_{safe}"
            f.save(os.path.join(UPLOAD_DIR, stored))
            db.session.add(GigPhoto(gig_id=gig.id, filename=stored))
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

    # compute contractor rating if accepted bid exists
    contractor_rating = None
    contractor_id = accepted.contractor_id if accepted else None
    if contractor_id:
        agg = db.session.query(db.func.avg(Review.stars), db.func.count(Review.id)).filter(Review.contractor_id == contractor_id).first()
        avg, cnt = agg[0], agg[1]
        contractor_rating = {"avg": float(avg) if avg else None, "count": int(cnt)}

    return render_template(
        "job_detail.html",
        gig=g,
        bids=bids,
        photos=photos,
        accepted=accepted,
        messages=msgs,
        contractor_rating=contractor_rating,
        paypal_url=app.config["PAYPAL_CHECKOUT_URL"],
        stripe_url=app.config["STRIPE_CHECKOUT_URL"],
    )

# ---------------- Photos (additional uploads after posting) ----------------
@app.post("/jobs/<int:gig_id>/photos")
@login_required
def add_photos(gig_id):
    gig = Gig.query.get_or_404(gig_id)
    if current_user.role != "Admin" and gig.customer_id != current_user.id:
        abort(403)

    files = request.files.getlist("photos")
    added = 0
    for f in files:
        if not f or not f.filename:
            continue
        if not allowed_file(f.filename):
            continue
        safe = secure_filename(f.filename)
        stamp = datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
        stored = f"gig{gig.id}_{stamp}_{safe}"
        f.save(os.path.join(UPLOAD_DIR, stored))
        db.session.add(GigPhoto(gig_id=gig.id, filename=stored))
        added += 1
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

    if request.method == "POST":
        try:
            bid_amount = float(request.form.get("bid_amount"))
        except Exception:
            flash("Invalid bid amount", "error")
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

    bid.accepted = True
    gig.status = "In-Progress"
    gig.payment_status = "Pending"  # payment placeholder state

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
    gig.status = "Completed"
    gig.completed_at = datetime.utcnow()
    db.session.commit()
    flash("Marked as Completed.", "success")
    return redirect(url_for("jobs_detail", gig_id=gig.id))

# ---------------- Messaging ----------------
@app.post("/jobs/<int:gig_id>/message")
@login_required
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
        sub = db.session.query(Bid.gig_id).filter(Bid.contractor_id == current_user.id).subquery()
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
