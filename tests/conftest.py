"""Test setup: a throwaway SQLite DB + upload folder, CSRF and rate limits off by default."""
import io
import os
import sys
import tempfile

import pytest

_tmp = tempfile.mkdtemp(prefix="treegigs-test-")
os.environ.update({
    "APP_ENV": "testing",
    "DATABASE_URL": f"sqlite:///{os.path.join(_tmp, 'test.db')}",
    "UPLOAD_DIR": os.path.join(_tmp, "uploads"),
})
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import app as appmod  # noqa: E402


@pytest.fixture()
def app():
    flask_app = appmod.app
    flask_app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, MAIL_OUTBOX=[])
    appmod.limiter.enabled = False  # the rate-limit test switches it back on
    appmod.limiter.reset()
    with flask_app.app_context():
        appmod.db.drop_all()
        appmod.db.create_all()
    # No app context is held open during the test: each request gets its own, like production.
    yield flask_app


@pytest.fixture()
def outbox(app):
    return app.config["MAIL_OUTBOX"]


@pytest.fixture()
def client(app):
    return app.test_client()


def make_client(app):
    return app.test_client()


def signup(client, email, role="Customer", password="password123", name=None):
    return client.post("/signup", data={
        "email": email, "password": password, "role": role,
        "display_name": name or email.split("@")[0], "agree": "on",
    })


def login(client, email, password="password123"):
    return client.post("/login", data={"email": email, "password": password})


def post_gig(client, **over):
    data = {
        "title": "Remove dead oak", "description": "Big oak near fence",
        "service_type": "Take-Down (Hardwood)", "address": "123 Secret St",
        "city": "Corpus Christi, TX 78412", "date_requested": "2099-01-01",
        "gps_lat": "27.712345", "gps_lng": "-97.345678",
    }
    data.update(over)
    return client.post("/gigs/new", data=data, content_type="multipart/form-data")


def png_bytes(size=(50, 40)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, (20, 200, 90)).save(buf, "PNG")
    buf.seek(0)
    return buf
