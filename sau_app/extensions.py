"""Idempotent wiring of the factory-layer extensions onto a Flask app.

``init_extensions(app)`` is called from two places — the legacy monolith at
import time and ``sau_app.create_app()`` — so it must be safe to run more than
once. A flag on ``app.config`` guards against double registration (which Flask
would otherwise reject for the health blueprint).
"""

from __future__ import annotations

import logging
from typing import Callable, Mapping

from flask import Flask

from . import observability
from .config import AppConfig, load_config
from .health import READINESS_CHECKS_KEY, health_bp
from .security import (
    install_authorization,
    install_rate_limiting,
    install_security_headers,
)

_INIT_FLAG = "SAU_EXTENSIONS_INITIALIZED"
_LOGGER = logging.getLogger("sau.extensions")

ReadinessCheck = Callable[[], object]


def init_extensions(app: Flask, *, environ: Mapping[str, str] | None = None) -> AppConfig:
    """Attach config, observability, and the health blueprint to ``app`` once.

    Returns the resolved :class:`AppConfig`. In production a missing/unsafe
    setting raises :class:`~sau_app.config.ConfigError` (fail closed); in dev and
    test the same issues are logged as warnings and startup continues.
    """

    existing = app.config.get("SAU_APP_CONFIG")
    if app.config.get(_INIT_FLAG) and isinstance(existing, AppConfig):
        return existing

    config = load_config(environ)
    app.config["SAU_APP_CONFIG"] = config
    app.config["SAU_REQUEST_ID_HEADER"] = config.request_id_header
    if config.secret_key:
        app.config.setdefault("SECRET_KEY", config.secret_key)
    app.config.setdefault(READINESS_CHECKS_KEY, {})

    for warning in config.warnings:
        _LOGGER.warning("[config] %s", warning)

    observability.install(app, header_name=config.request_id_header)

    # Hardening. Registered here (before the legacy bearer gate, which
    # sau_backend installs later) so an unauthenticated flood is throttled
    # rather than answered with a cheap 401. Headers use setdefault, so a
    # route that already set one of them keeps its value.
    install_security_headers(app)
    install_rate_limiting(app)

    # Tenancy middleware resolves the per-request AuthContext and (only for
    # session-cookie requests) enforces CSRF/Origin. Inert under the default
    # legacy mode. Registered after request-id so its before_request runs early,
    # before the legacy auth gate.
    from .tenancy import install_tenancy  # local import: pulls in the SQLAlchemy stack

    install_tenancy(app)

    # Role enforcement for session callers. Registered after tenancy (so
    # ``g.auth_ctx`` is resolved) and before the legacy bearer gate, so a
    # permission failure surfaces as 403 instead of being masked by a 401.
    install_authorization(app)
    if "sau_health" not in app.blueprints:
        app.register_blueprint(health_bp)

    # Public legal pages. Static documents that must be readable without a
    # session, so they are registered with the other unconditional blueprints.
    from .blueprints.legal import legal_bp

    if "sau_legal" not in app.blueprints:
        app.register_blueprint(legal_bp)

    # Hashed Vite chunks, icons, robots and sitemap. Served by the app so the
    # no-store policy cannot be lost to a proxy default.
    from .blueprints.static_assets import static_bp

    if "sau_static" not in app.blueprints:
        app.register_blueprint(static_bp)

    # Account CRUD, health, maintenance and cookie import. Auth is global
    # middleware, so these need no per-route guard.
    from .blueprints.accounts import accounts_bp

    if "sau_accounts" not in app.blueprints:
        app.register_blueprint(accounts_bp)

    # Campaign prep, publish, generation, validation and exports.
    from .blueprints.campaigns import campaigns_bp

    if "sau_campaigns" not in app.blueprints:
        app.register_blueprint(campaigns_bp)

    # Direct upload, Spaces registration, the multipart ceremony, media assets.
    from .blueprints.media import media_bp

    if "sau_media" not in app.blueprints:
        app.register_blueprint(media_bp)

    # Profile CRUD and the accounts nested under a profile.
    from .blueprints.profiles import profiles_bp

    if "sau_profiles" not in app.blueprints:
        app.register_blueprint(profiles_bp)

    # Publish-template CRUD.
    from .blueprints.publish_templates import publish_templates_bp

    if "sau_publish_templates" not in app.blueprints:
        app.register_blueprint(publish_templates_bp)

    # Social inbox: capability matrix, threads, drafts, replies and DMs.
    from .blueprints.social import social_bp

    if "sau_social" not in app.blueprints:
        app.register_blueprint(social_bp)

    # Media-group creation and listing.
    from .blueprints.media_groups import media_groups_bp

    if "sau_media_groups" not in app.blueprints:
        app.register_blueprint(media_groups_bp)

    # Google login blueprint — a no-op unless SAU_GOOGLE_LOGIN_ENABLED is set.
    from .auth import register_auth  # local import: pulls in SQLAlchemy/auth stack

    register_auth(app, config)

    # Always wire the authenticated status surface; generation and owner release
    # remain separately disabled until explicitly configured by the maintainer.
    from .repurpose import register as register_repurpose
    register_repurpose(app)

    app.config[_INIT_FLAG] = True
    return config


def register_readiness_check(app: Flask, name: str, check: ReadinessCheck) -> None:
    """Register a named readiness probe consulted by ``GET /readyz``."""

    checks = app.config.setdefault(READINESS_CHECKS_KEY, {})
    checks[name] = check
