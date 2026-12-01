"""Profile routes, lifted out of the monolith.

Same shape as ``sau_accounts``: auth is global middleware, so the handlers move
without carrying a guard, and the helpers they call are resolved through the
legacy bridge at call time rather than imported at module load. Importing them
would be circular -- ``sau_backend`` calls ``init_extensions(app)`` inside its
own module body, which registers this blueprint.

Route bodies are moved verbatim: same paths, same responses, same error text.
"""
from __future__ import annotations

import sqlite3

from flask import Blueprint, jsonify, request

from myUtils import profiles as profile_registry
from myUtils import secret_redaction

from ..legacy_bridge import legacy


def _account_payload(*args, **kwargs):
    return legacy("_account_payload")(*args, **kwargs)


def _current_db_path(*args, **kwargs):
    return legacy("_current_db_path")(*args, **kwargs)


def _profile_payload(*args, **kwargs):
    return legacy("_profile_payload")(*args, **kwargs)


def _read_json_body(*args, **kwargs):
    return legacy("_read_json_body")(*args, **kwargs)


def _validate_account_payload(*args, **kwargs):
    return legacy("_validate_account_payload")(*args, **kwargs)


def _workspace_scope(*args, **kwargs):
    return legacy("_workspace_scope")(*args, **kwargs)


profiles_bp = Blueprint("sau_profiles", __name__)


@profiles_bp.route("/profiles", methods=["GET"])
def profiles_list():
    db_path = _current_db_path()
    items = profile_registry.list_profiles(workspace_id=_workspace_scope(), db_path=db_path)
    return jsonify(
        {"code": 200, "msg": "ok", "data": [_profile_payload(item) for item in items]}
    ), 200


@profiles_bp.route("/profiles", methods=["POST"])
def profiles_create():
    try:
        data = _read_json_body()
        name = str(data.get("name", "")).strip()
        if not name:
            raise ValueError("name is required")
        profile = profile_registry.create_profile(
            name,
            description=str(data.get("description", "") or ""),
            settings=data.get("settings") if isinstance(data.get("settings"), dict) else None,
            workspace_id=_workspace_scope(),
            db_path=_current_db_path(),
        )
    except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "created", "data": _profile_payload(profile)}), 200


@profiles_bp.route("/profiles/<int:profile_id>", methods=["GET"])
def profiles_get(profile_id):
    try:
        profile = profile_registry.get_profile(
            profile_id, workspace_id=_workspace_scope(), db_path=_current_db_path()
        )
    except LookupError:
        return jsonify({"code": 404, "msg": "Profile not found", "data": None}), 404
    return jsonify({"code": 200, "msg": "ok", "data": _profile_payload(profile)}), 200


@profiles_bp.route("/profiles/<int:profile_id>", methods=["PATCH"])
def profiles_patch(profile_id):
    try:
        data = _read_json_body()
        profile = profile_registry.update_profile(
            profile_id,
            name=data.get("name"),
            description=data.get("description"),
            settings=data.get("settings") if isinstance(data.get("settings"), dict) else None,
            workspace_id=_workspace_scope(),
            db_path=_current_db_path(),
        )
    except LookupError:
        return jsonify({"code": 404, "msg": "Profile not found", "data": None}), 404
    except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "updated", "data": _profile_payload(profile)}), 200


@profiles_bp.route("/profiles/<int:profile_id>", methods=["DELETE"])
def profiles_delete(profile_id):
    try:
        profile_registry.delete_profile(
            profile_id, workspace_id=_workspace_scope(), db_path=_current_db_path()
        )
    except LookupError:
        return jsonify({"code": 404, "msg": "Profile not found", "data": None}), 404
    except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "deleted", "data": None}), 200


@profiles_bp.route("/profiles/<int:profile_id>/accounts", methods=["GET"])
def profile_accounts_list(profile_id):
    db_path = _current_db_path()
    try:
        profile_registry.get_profile(profile_id, workspace_id=_workspace_scope(), db_path=db_path)
    except LookupError:
        return jsonify({"code": 404, "msg": "Profile not found", "data": None}), 404

    enabled = request.args.get("enabled")
    enabled_filter = None
    if enabled is not None:
        enabled_filter = enabled.lower() in {"1", "true", "yes", "y"}
    items = profile_registry.list_accounts(
        profile_id=profile_id,
        platform=request.args.get("platform"),
        enabled=enabled_filter,
        db_path=db_path,
    )
    return jsonify(
        {"code": 200, "msg": "ok", "data": [_account_payload(item) for item in items]}
    ), 200


@profiles_bp.route("/profiles/<int:profile_id>/accounts", methods=["POST"])
def profile_accounts_create(profile_id):
    try:
        data = _read_json_body()
        # Drop any round-tripped redaction sentinels so they are never persisted.
        if isinstance(data.get("config"), dict):
            data["config"] = secret_redaction.strip_redaction_sentinels(data["config"])
            data['config'] = {key: value for key, value in data['config'].items()
                              if not key.startswith('_') and key not in {
                                  'accessTokenExpiryMode', 'metaTokenExpiryMode',
                                  'accessTokenExpiresAtEpoch', 'metaTokenExpiresAtEpoch',
                                  'dataAccessExpiresAt', 'dataAccessExpiresAtEpoch',
                                  'metaUserDataAccessExpiresAt', 'metaUserDataAccessExpiresAtEpoch'}}
        account_name = str(data.get("accountName", "")).strip()
        platform = str(data.get("platform", "")).strip().lower()
        if not account_name:
            raise ValueError("accountName is required")
        if not platform:
            raise ValueError("platform is required")
        # Reject creating an account under a profile owned by another workspace.
        profile_registry.get_profile(profile_id, workspace_id=_workspace_scope(), db_path=_current_db_path())
        validation = _validate_account_payload(data, db_path=_current_db_path(), profile_id=profile_id)
        if not validation.valid:
            raise ValueError("; ".join(validation.errors))
        try:
            account = profile_registry.add_account(
                profile_id,
                platform,
                account_name,
                cookie_path=data.get("cookiePath"),
                auth_type=str(data.get("authType") or ("oauth" if profile_registry.platform_defaults_to_oauth(platform) else "cookie")),
                config=data.get("config") if isinstance(data.get("config"), dict) else None,
                enabled=bool(data.get("enabled", True)),
                status=int(data.get("status", 0) or 0),
                db_path=_current_db_path(),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"Account '{account_name}' already exists for {platform} in this profile. Delete the existing one first or use a different name.")
    except LookupError:
        return jsonify({"code": 404, "msg": "Profile not found", "data": None}), 404
    except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "created", "data": _account_payload(account)}), 200
