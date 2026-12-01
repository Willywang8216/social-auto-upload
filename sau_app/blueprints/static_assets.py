"""Static shell and asset files served by the application itself.

The SPA is served by this app rather than only by a proxy, so two rules matter:

* hashed Vite chunks must never be cached downstream -- the edge should
  revalidate and short-circuit with a 304, because the filename already changes
  when the content does. Serving a stale chunk against a new shell is the classic
  white-screen failure.
* icons, robots and sitemap are content-stable, but they are still served
  no-store so a rebrand cannot be masked by a cached copy.

The SPA shell itself stays in the monolith for now: it is entangled with the
deep-link fallback at the end of the request chain, and mixing that into a
static-file module would hide a routing concern inside an asset concern.
"""
from __future__ import annotations

from pathlib import Path

from flask import Blueprint, send_from_directory

from .. import public_assets

#: ``sau_app/blueprints/static_assets.py`` -> repository root.
ROOT = Path(__file__).resolve().parents[2]

static_bp = Blueprint("sau_static", __name__)

_FULL_NO_STORE = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}
_CACHE_CONTROL_ONLY = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}


@static_bp.route("/assets/<path:filename>")
def custom_static(filename):
    response = send_from_directory(str(public_assets.assets_dir(ROOT)), filename)
    response.headers.update(_FULL_NO_STORE)
    return response


def _serve_public(filename: str, headers: dict):
    directory, name = public_assets.public_asset(ROOT, filename)
    response = send_from_directory(str(directory), name)
    response.headers.update(headers)
    return response


@static_bp.route("/favicon.ico")
def favicon():
    return _serve_public("vite.svg", _FULL_NO_STORE)


@static_bp.route("/vite.svg")
def vite_svg():
    return _serve_public("vite.svg", _FULL_NO_STORE)


@static_bp.route("/socialupload-app-icon.png")
def app_icon():
    return _serve_public("socialupload-app-icon.png", _FULL_NO_STORE)


@static_bp.route("/robots.txt")
def robots_txt():
    return _serve_public("robots.txt", _CACHE_CONTROL_ONLY)


@static_bp.route("/sitemap.xml")
def sitemap_xml():
    return _serve_public("sitemap.xml", _CACHE_CONTROL_ONLY)
