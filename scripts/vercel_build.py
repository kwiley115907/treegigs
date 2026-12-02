"""Vercel build step: apply database migrations before a production deploy goes live.

Preview deployments skip this so experimental branches can never change the
production database. If a migration fails, the build fails and the previous
version keeps serving traffic.
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

env = os.getenv("VERCEL_ENV", "")
if env != "production":
    print(f"[treegigs] VERCEL_ENV={env or 'unset'}: skipping database migrations (production only).")
    sys.exit(0)

# Migrations are safest over a direct (non-pooled) connection when the provider offers one.
direct = os.getenv("DATABASE_URL_UNPOOLED") or os.getenv("POSTGRES_URL_NON_POOLING")
if direct:
    os.environ["DATABASE_URL"] = direct

from flask_migrate import upgrade  # noqa: E402

from app import app  # noqa: E402

with app.app_context():
    upgrade()
print("[treegigs] Database migrations applied.")
