"""Tests for hosting-specific behaviour: Vercel (Blob, inline email, build step) and DB URLs."""
import io
import json
import os
import re
import subprocess
import sys
import tomllib

import pytest

from conftest import appmod, make_client, post_gig, signup

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def first(model, **filters):
    with appmod.app.app_context():
        return model.query.filter_by(**filters).first()


def clean_env(**extra):
    """Environment for a child process without any test/hosting variables leaking in."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("VERCEL", "BLOB_", "DATABASE_", "POSTGRES_", "REDIS", "RATELIMIT"))
           and k not in ("APP_ENV", "SECRET_KEY", "UPLOAD_DIR")}
    env.update(extra)
    return env


# ------------------------------------------------------------------ database URLs
def test_database_url_variants():
    f = appmod.database_url_from_env
    assert f({}) == ""
    # Render / Neon style
    assert f({"DATABASE_URL": "postgres://u:p@h:5432/db"}) == "postgresql+psycopg://u:p@h:5432/db"
    assert f({"DATABASE_URL": "postgresql://u:p@h/db?sslmode=require"}) == \
        "postgresql+psycopg://u:p@h/db?sslmode=require"
    # Supabase-on-Vercel style: POSTGRES_URL with params psycopg would reject
    url = f({"POSTGRES_URL": "postgres://u:p@pooler.supabase.com:6543/postgres?sslmode=require&supa=base-pooler.x"})
    assert url == "postgresql+psycopg://u:p@pooler.supabase.com:6543/postgres?sslmode=require"
    assert f({"DATABASE_URL": "sqlite:///x.db"}) == "sqlite:///x.db"


def test_requirements_txt_matches_pyproject():
    """Vercel reads pyproject.toml; Render/Termux read requirements.txt. They must agree."""
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as fh:
        pyproject = tomllib.load(fh)["project"]["dependencies"]
    with open(os.path.join(ROOT, "requirements.txt")) as fh:
        reqs = [line.split("#")[0].strip() for line in fh]
    assert sorted(pyproject) == sorted(r for r in reqs if r)


def test_vercel_json_is_valid():
    with open(os.path.join(ROOT, "vercel.json")) as fh:
        cfg = json.load(fh)
    assert "app.py" in cfg["functions"]


# ------------------------------------------------------------------ simulated Vercel boot
def test_app_configures_itself_on_vercel(tmp_path):
    """Import the app with the variables Vercel provides and check the settings it picks."""
    pytest.importorskip("psycopg")  # not installed on Termux
    code = (
        "import json, app; c = app.app.config; print(json.dumps({"
        "'storage': app.PHOTO_STORAGE, 'max': c['MAX_CONTENT_LENGTH'], 'async': c['EMAIL_ASYNC'],"
        "'site': c['SITE_URL'], 'csp': app.CSP, 'rl': c['RATELIMIT_STORAGE_URI'],"
        "'db': c['SQLALCHEMY_DATABASE_URI'], 'pool': c['SQLALCHEMY_ENGINE_OPTIONS'].get('pool_size')}))"
    )
    env = clean_env(
        VERCEL="1", VERCEL_ENV="production", VERCEL_PROJECT_PRODUCTION_URL="treegigs.example.com",
        VERCEL_GIT_COMMIT_SHA="abcdef1234567", APP_ENV="production", SECRET_KEY="x",
        POSTGRES_URL="postgres://u:p@h/db?supa=base-pooler.x", BLOB_READ_WRITE_TOKEN="vercel_blob_rw_fake",
        REDIS_URL="rediss://default:pw@example.upstash.io:6379",
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    cfg = json.loads(out.stdout.strip().splitlines()[-1])
    assert cfg["storage"] == "blob"
    assert cfg["max"] == 4 * 1024 * 1024            # under Vercel's ~4.5 MB request cap
    assert cfg["async"] is False                     # email sent before the function replies
    assert cfg["site"] == "https://treegigs.example.com"
    assert "https://*.blob.vercel-storage.com" in cfg["csp"]
    assert cfg["rl"].startswith("rediss://")
    assert cfg["db"] == "postgresql+psycopg://u:p@h/db" and cfg["pool"] == 2

    # Without a Blob store, uploads are switched off instead of silently vanishing.
    env.pop("BLOB_READ_WRITE_TOKEN")
    out = subprocess.run([sys.executable, "-c", "import app; print(app.PHOTO_STORAGE)"],
                         cwd=ROOT, env=env, capture_output=True, text=True)
    assert out.stdout.strip().splitlines()[-1] == "disabled"
    # Production without a database URL must refuse to start (no SQLite on a read-only disk).
    env.pop("POSTGRES_URL")
    out = subprocess.run([sys.executable, "-c", "import app"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert out.returncode != 0 and "DATABASE_URL" in out.stderr


def test_pages_render_when_static_folder_is_not_bundled(tmp_path):
    """On Vercel the CDN serves public/; if it isn't in the function bundle, pages must still work."""
    import shutil
    for name in ("app.py", "templates", "migrations"):
        src = os.path.join(ROOT, name)
        (shutil.copytree if os.path.isdir(src) else shutil.copy)(src, tmp_path / name)
    code = ("import app; c = app.app.test_client(); r = c.get('/'); "
            "print(r.status_code, b'/static/css/style.css' in r.data)")
    env = clean_env(DATABASE_URL=f"sqlite:///{tmp_path / 'x.db'}", UPLOAD_DIR=str(tmp_path / "u"))
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert out.stdout.strip().splitlines()[-1] == "200 True", out.stderr


# ------------------------------------------------------------------ Vercel Blob photos
class FakeBlob:
    def __init__(self):
        self.stored, self.deleted = {}, []

    def put_blob(self, pathname, body, *, access, content_type=None, cache_control_max_age=None, **kw):
        assert access == "public" and content_type == "image/jpeg"
        url = f"https://store123.public.blob.vercel-storage.com/{pathname}"
        self.stored[url] = bytes(body)

        class Result:
            pass
        r = Result()
        r.url = url
        return r

    def delete_blob(self, url):
        self.deleted.append(url)


def test_photos_go_to_vercel_blob(app, monkeypatch):
    Image = pytest.importorskip("PIL.Image")
    fake = FakeBlob()
    monkeypatch.setattr(appmod, "PHOTO_STORAGE", "blob")
    monkeypatch.setattr(appmod, "_blob_api", lambda: fake)
    client = make_client(app)
    signup(client, "b@x.com")
    buf = io.BytesIO()
    Image.new("RGB", (2400, 1800), (1, 2, 3)).save(buf, "JPEG")
    buf.seek(0)
    r = post_gig(client, photos=[(buf, "yard.jpg")])
    gig_id = int(re.search(r"/jobs/(\d+)", r.headers["Location"]).group(1))

    photo = first(appmod.GigPhoto, gig_id=gig_id)
    assert photo.filename.startswith(f"https://store123.public.blob.vercel-storage.com/gigs/{gig_id}/")
    stored = Image.open(io.BytesIO(fake.stored[photo.filename]))
    assert max(stored.size) == appmod.PHOTO_MAX_SIDE and not stored.getexif()
    assert photo.filename in client.get(f"/jobs/{gig_id}").get_data(as_text=True)

    client.post(f"/jobs/{gig_id}/photos/{photo.id}/delete")
    assert fake.deleted == [photo.filename]
    assert first(appmod.GigPhoto, gig_id=gig_id) is None


def test_photo_uploads_disabled_without_storage(app, monkeypatch):
    monkeypatch.setattr(appmod, "PHOTO_STORAGE", "disabled")
    client = make_client(app)
    signup(client, "d@x.com")
    assert b'name="photos"' not in client.get("/gigs/new").data
    r = post_gig(client, photos=[(io.BytesIO(b"x"), "a.jpg")])
    assert r.status_code == 302  # gig still posted
    page = client.get(r.headers["Location"]).get_data(as_text=True)
    assert "saved without photos" in page
    assert first(appmod.GigPhoto) is None


# ------------------------------------------------------------------ email on Vercel
def test_email_is_sent_inline_when_async_is_off(app, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("smtp.example.com", 587)

        def starttls(self, context):
            pass

        def login(self, user, pw):
            assert user == "apikey"

        def send_message(self, msg):
            sent.append(msg)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(appmod.smtplib, "SMTP", FakeSMTP)
    app.config.update(MAIL_OUTBOX=None, SMTP_HOST="smtp.example.com", SMTP_USERNAME="apikey",
                      SMTP_PASSWORD="secret", EMAIL_ASYNC=False, SITE_URL="https://treegigs.example.com")
    try:
        client = make_client(app)
        signup(client, "mail@x.com")
        client.post("/logout")
        client.post("/forgot", data={"email": "mail@x.com"})
        assert len(sent) == 1  # delivered before the response returned
        assert "https://treegigs.example.com/reset/" in sent[0].get_content()
    finally:
        app.config.update(SMTP_HOST="", SMTP_USERNAME="", SMTP_PASSWORD="", EMAIL_ASYNC=True, SITE_URL="")


# ------------------------------------------------------------------ Vercel build step
def test_build_script_only_migrates_production(tmp_path):
    script = os.path.join(ROOT, "scripts", "vercel_build.py")
    out = subprocess.run([sys.executable, script], cwd=ROOT, capture_output=True, text=True,
                         env=clean_env(VERCEL_ENV="preview"))
    assert out.returncode == 0 and "skipping database migrations" in out.stdout

    db_file = tmp_path / "prod.db"
    env = clean_env(VERCEL_ENV="production", APP_ENV="production", SECRET_KEY="x",
                    DATABASE_URL=f"sqlite:///{db_file}", UPLOAD_DIR=str(tmp_path / "u"))
    out = subprocess.run([sys.executable, script], cwd=ROOT, capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    assert "migrations applied" in out.stdout and db_file.exists()
