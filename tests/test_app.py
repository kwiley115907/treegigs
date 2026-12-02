"""End-to-end tests for TreeGigs. Run with:  python -m pytest -q"""
import io
import os
import re
import subprocess
import sys

import pytest

from conftest import appmod, login, make_client, png_bytes, post_gig, signup

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


# Each helper reads the database in its own short app context (like a separate request),
# so tests always see what the app actually saved.
def first(model, **filters):
    with appmod.app.app_context():
        return model.query.filter_by(**filters).first()


def count(model, **filters):
    with appmod.app.app_context():
        return model.query.filter_by(**filters).count()


def get_gig(gig_id):
    return first(appmod.Gig, id=gig_id)


def user(email):
    return first(appmod.User, email=email)


def setup_marketplace(app):
    """A customer with one open gig, plus two contractors with accounts."""
    cust, a, b = make_client(app), make_client(app), make_client(app)
    signup(cust, "cust@x.com", name="Carla Customer")
    signup(a, "a@x.com", role="Contractor", name="Alpha Trees")
    signup(b, "b@x.com", role="Contractor", name="Bravo Arbor")
    r = post_gig(cust)
    gig_id = int(re.search(r"/jobs/(\d+)", r.headers["Location"]).group(1))
    return cust, a, b, gig_id


# ---------------------------------------------------------------- infrastructure
def test_health_and_security_headers(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json == {"status": "ok"}
    r = client.get("/")
    assert r.status_code == 200
    assert "script-src 'self'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Frame-Options"] == "DENY"


def test_service_worker_served_from_root(client):
    r = client.get("/sw.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["Content-Type"]
    assert "const CACHE = 'tg-" in r.get_data(as_text=True)


def test_error_pages_are_friendly(client):
    r = client.get("/nope")
    assert r.status_code == 404 and b"couldn" in r.data


def test_migrations_match_models(tmp_path):
    """The Alembic migrations must build exactly the schema the models describe."""
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{tmp_path / 'm.db'}",
               UPLOAD_DIR=str(tmp_path / "u"))
    flask = [sys.executable, "-m", "flask", "--app", "app", "db"]
    up = subprocess.run(flask + ["upgrade"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert up.returncode == 0, up.stderr
    check = subprocess.run(flask + ["check"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


# ---------------------------------------------------------------- auth
def test_signup_validation(client):
    r = client.post("/signup", data={"email": "x@x.com", "password": "short", "display_name": "X", "agree": "on"})
    assert r.status_code == 400 and b"at least 8" in r.data
    r = client.post("/signup", data={"email": "x@x.com", "password": "password123", "display_name": "X"})
    assert r.status_code == 400 and b"Terms" in r.data
    assert signup(client, "x@x.com").status_code == 302
    other = make_client(client.application)
    assert signup(other, "X@X.com").status_code == 400  # duplicate, case-insensitive


def test_login_logout_and_safe_redirect(app, client):
    signup(client, "c@x.com")
    client.post("/logout")
    assert client.get("/logout").status_code == 405  # GET logout no longer allowed
    r = client.post("/login?next=https://evil.example/phish", data={"email": "c@x.com", "password": "password123"})
    assert r.headers["Location"].endswith("/dashboard")  # external "next" ignored
    client.post("/logout")
    r = client.post("/login?next=/gigs", data={"email": "c@x.com", "password": "password123"})
    assert r.headers["Location"].endswith("/gigs")
    client.post("/logout")
    assert login(client, "c@x.com", "wrong-password").status_code == 401


def test_csrf_is_enforced(app, client):
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        r = client.post("/login", data={"email": "a@b.c", "password": "whatever1"})
        assert r.status_code == 400 and b"Form expired" in r.data
    finally:
        app.config["WTF_CSRF_ENABLED"] = False


def test_password_reset_flow(app, client, outbox):
    signup(client, "r@x.com")
    other_device = make_client(app)
    login(other_device, "r@x.com")
    client.post("/logout")

    r = client.post("/forgot", data={"email": "nobody@x.com"})
    assert r.status_code == 302 and outbox == []  # same response, no email, no account leak
    client.post("/forgot", data={"email": "r@x.com"})
    assert len(outbox) == 1
    link = re.search(r"(/reset/\S+)", outbox[0]["body"]).group(1)

    r = client.post(link, data={"password": "brand-new-pass", "confirm": "brand-new-pass"})
    assert r.status_code == 302
    assert client.post(link, data={"password": "another-pass1", "confirm": "another-pass1"}).status_code == 302
    # Old device was signed out by the password change.
    assert other_device.get("/dashboard").status_code == 302
    client.post("/logout")
    assert login(client, "r@x.com", "password123").status_code == 401
    assert login(client, "r@x.com", "brand-new-pass").status_code == 302


def test_reset_link_is_single_use(app, client, outbox):
    signup(client, "s@x.com")
    client.post("/logout")
    client.post("/forgot", data={"email": "s@x.com"})
    link = re.search(r"(/reset/\S+)", outbox[0]["body"]).group(1)
    client.post(link, data={"password": "brand-new-pass", "confirm": "brand-new-pass"})
    client.post("/logout")
    r = client.get(link)
    assert r.status_code == 302 and r.headers["Location"].endswith("/forgot")


def test_rate_limit_on_login(app, client):
    appmod.limiter.enabled = True
    codes = [login(client, "nobody@x.com", "wrongpass1").status_code for _ in range(12)]
    assert codes[:10] == [401] * 10 and codes[-1] == 429


# ---------------------------------------------------------------- the marketplace
def test_full_marketplace_flow(app, outbox):
    cust, a, b, gig_id = setup_marketplace(app)
    url = f"/jobs/{gig_id}"

    # Privacy: public sees the city only, contractors see the street address.
    public = make_client(app).get(url).get_data(as_text=True)
    assert "Corpus Christi" in public and "123 Secret St" not in public
    assert "123 Secret St" in a.get(url).get_data(as_text=True)
    assert "123 Secret St" not in make_client(app).get("/gigs").get_data(as_text=True)

    # Two contractors bid; the customer gets an email for each.
    assert a.post("/bids/new", data={"gig_id": gig_id, "bid_amount": "1200", "message": "Includes haul-away"}).status_code == 302
    assert b.post("/bids/new", data={"gig_id": gig_id, "bid_amount": "999.50"}).status_code == 302
    assert [m["to"] for m in outbox] == ["cust@x.com", "cust@x.com"]
    assert a.post("/bids/new", data={"gig_id": gig_id, "bid_amount": "1100"}).status_code == 302
    assert count(appmod.Bid, gig_id=gig_id) == 2  # no double bids

    # Bid amounts are private between each contractor and the customer.
    page_a = a.get(url).get_data(as_text=True)
    assert "1,200.00" in page_a and "999.50" not in page_a
    page_cust = cust.get(url).get_data(as_text=True)
    assert "1,200.00" in page_cust and "999.50" in page_cust

    # Message threads are private per contractor.
    a.post(f"{url}/message", data={"body": "Can I see the tree Tuesday?"})
    b.post(f"{url}/message", data={"body": "Bravo private question"})
    assert "Bravo private question" not in a.get(url).get_data(as_text=True)
    assert "Can I see the tree Tuesday?" not in b.get(url).get_data(as_text=True)
    a_id = user("a@x.com").id
    assert "Can I see the tree Tuesday?" in cust.get(f"{url}?thread={a_id}").get_data(as_text=True)
    cust.post(f"{url}/message", data={"body": "Tuesday works", "contractor_id": a_id})
    assert "Tuesday works" in a.get(url).get_data(as_text=True)
    assert "Tuesday works" not in b.get(url).get_data(as_text=True)

    # Not done yet: can't complete or review an Open gig.
    cust.post(f"{url}/complete")
    assert get_gig(gig_id).status == "Open"

    # Accept A's bid. A second accept must be refused.
    bid_a = first(appmod.Bid, contractor_id=a_id)
    bid_b = first(appmod.Bid, contractor_id=user("b@x.com").id)
    outbox.clear()
    cust.post(f"/bids/{bid_a.id}/accept")
    assert get_gig(gig_id).status == "In-Progress"
    cust.post(f"/bids/{bid_b.id}/accept")
    assert first(appmod.Bid, id=bid_b.id).accepted is False
    assert {m["to"] for m in outbox} == {"a@x.com", "b@x.com"}
    assert "123 Secret St" in next(m for m in outbox if m["to"] == "a@x.com")["body"]

    # Contractors can't accept bids or complete someone else's gig.
    assert b.post(f"/bids/{bid_b.id}/accept").status_code == 403
    assert b.post(f"{url}/complete").status_code == 403

    # Complete + review, which shows up on the contractor's public profile.
    cust.post(f"{url}/complete")
    assert get_gig(gig_id).status == "Completed"
    cust.post(f"{url}/review", data={"stars": "5", "comment": "Great work"})
    cust.post(f"{url}/review", data={"stars": "4", "comment": "Updated"})
    assert count(appmod.Review) == 1
    prof = make_client(app).get(f"/contractors/{a_id}").get_data(as_text=True)
    assert "4.0/5" in prof and "1 job completed" in prof

    # CSV export uses the real accepted amount.
    csv_text = cust.get("/dashboard/export-year.csv").get_data(as_text=True)
    assert "Alpha Trees" in csv_text and "1200.00" in csv_text


def test_bid_validation(app):
    cust, a, _, gig_id = setup_marketplace(app)
    for bad in ["-5", "0", "inf", "nan", "abc", "1e9"]:
        r = a.post("/bids/new", data={"gig_id": gig_id, "bid_amount": bad})
        assert r.status_code == 400, bad
    assert count(appmod.Bid) == 0
    # A customer who switches to contractor can't bid on their own gig.
    cust.post("/account/role", data={"role": "Contractor"})
    cust.post("/bids/new", data={"gig_id": gig_id, "bid_amount": "100"})
    assert count(appmod.Bid) == 0


def test_withdraw_then_rebid(app):
    _, a, _, gig_id = setup_marketplace(app)
    a.post("/bids/new", data={"gig_id": gig_id, "bid_amount": "500"})
    bid = first(appmod.Bid)
    a.post(f"/bids/{bid.id}/withdraw")
    assert count(appmod.Bid) == 0
    a.post("/bids/new", data={"gig_id": gig_id, "bid_amount": "450"})
    assert first(appmod.Bid).bid_amount == 450


def test_cancel_hides_gig_and_notifies(app, outbox):
    cust, a, _, gig_id = setup_marketplace(app)
    a.post("/bids/new", data={"gig_id": gig_id, "bid_amount": "500"})
    outbox.clear()
    assert a.post(f"/jobs/{gig_id}/cancel").status_code == 403
    cust.post(f"/jobs/{gig_id}/cancel")
    assert get_gig(gig_id).status == "Cancelled"
    assert [m["to"] for m in outbox] == ["a@x.com"]
    assert make_client(app).get(f"/jobs/{gig_id}").status_code == 404
    assert "Remove dead oak" not in make_client(app).get("/gigs?status=all").get_data(as_text=True)


def test_bad_form_input_never_crashes(app, client):
    signup(client, "c@x.com")
    for field, value in [("price_estimate", "abc"), ("gps_lat", "999"), ("gps_lat", "north"),
                         ("date_requested", "not-a-date"), ("service_type", "Hacking")]:
        r = post_gig(client, **{field: value})
        assert r.status_code == 400, (field, value)
    assert count(appmod.Gig) == 0


def test_map_page_renders_and_escapes_titles(app):
    cust = make_client(app)
    signup(cust, "c@x.com")
    post_gig(cust, title="</script><script>alert(1)</script>")
    r = make_client(app).get("/gigs/map")
    assert r.status_code == 200  # used to crash with "Gig is not JSON serializable"
    html = r.get_data(as_text=True)
    assert "<script>alert(1)" not in html
    assert '"lat": 27.71' in html and "27.712345" not in html  # public pin is approximate


def test_contractor_cannot_post_gig(app, client):
    signup(client, "k@x.com", role="Contractor")
    assert post_gig(client).status_code == 403


# ---------------------------------------------------------------- photos
def test_photo_upload_resizes_and_strips_gps(app, client):
    Image = pytest.importorskip("PIL.Image")
    signup(client, "p@x.com")
    # A big JPEG carrying GPS EXIF data, like a phone photo.
    exif = Image.Exif()
    exif[0x8825] = {1: "N", 2: (27.0, 42.0, 44.0)}  # GPSInfo
    buf = io.BytesIO()
    Image.new("RGB", (3000, 2000), (10, 120, 40)).save(buf, "JPEG", exif=exif)
    buf.seek(0)
    assert Image.open(io.BytesIO(buf.getvalue())).getexif().get(0x8825)

    post_gig(client, photos=[(buf, "IMG_0001.jpg"), (io.BytesIO(b"<html>evil</html>"), "evil.jpg"),
                             (png_bytes(), "script.exe")])
    assert count(appmod.GigPhoto) == 1  # fake JPEG and .exe rejected
    photo = first(appmod.GigPhoto)
    stored = os.path.join(appmod.UPLOAD_DIR, photo.filename)
    img = Image.open(stored)
    assert max(img.size) == appmod.PHOTO_MAX_SIDE
    assert not img.getexif()  # GPS + all metadata gone
    assert client.get(f"/uploads/{photo.filename}").status_code == 200


# ---------------------------------------------------------------- admin
def test_admin_can_disable_user(app):
    admin, bad = make_client(app), make_client(app)
    signup(admin, "admin@x.com")
    signup(bad, "spammer@x.com")
    runner = app.test_cli_runner()
    assert "now an Admin" in runner.invoke(args=["create-admin", "admin@x.com"]).output
    assert admin.get("/admin").status_code == 200
    assert bad.get("/admin").status_code == 403
    admin.post(f"/admin/users/{user('spammer@x.com').id}/toggle")
    assert bad.get("/dashboard").status_code == 302  # kicked out immediately
    assert login(bad, "spammer@x.com").status_code == 403


def test_csv_blocks_formula_injection():
    assert appmod.csv_safe("=HYPERLINK(\"http://x\")").startswith("'")
    assert appmod.csv_safe("Normal name") == "Normal name"
