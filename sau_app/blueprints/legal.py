"""Public legal documents.

These must be real static files rather than the SPA shell: platform review teams
and anyone who cannot sign in have to be able to read them, and the deletion
instructions are only useful if they are reachable without an account. Served
with no-store so a stale copy cannot outlive a policy change.
"""
from __future__ import annotations

from pathlib import Path

from flask import Blueprint, send_from_directory

from .. import public_assets

#: ``sau_app/blueprints/legal.py`` -> repository root.
ROOT = Path(__file__).resolve().parents[2]

legal_bp = Blueprint("sau_legal", __name__)

_NO_STORE = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


def _serve(filename: str):
    directory, name = public_assets.public_asset(ROOT, filename)
    response = send_from_directory(str(directory), name)
    response.headers.update(_NO_STORE)
    return response


@legal_bp.route("/privacy")
@legal_bp.route("/privacy/")
@legal_bp.route("/privacy-policy.html")
def privacy_page():
    return _serve("privacy-policy.html")


@legal_bp.route("/terms")
@legal_bp.route("/terms/")
@legal_bp.route("/terms-of-service.html")
def terms_page():
    return _serve("terms-of-service.html")


@legal_bp.route("/data-deletion")
@legal_bp.route("/data-deletion/")
@legal_bp.route("/data-deletion.html")
def data_deletion_page():
    """The deletion instructions, readable without signing in."""
    return _serve("data-deletion.html")
