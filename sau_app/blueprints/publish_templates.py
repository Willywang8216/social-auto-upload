"""Publish-template routes, lifted out of the monolith.

Same shape as the other slices: auth is global middleware, so the handlers move
without a guard, and the three request helpers they need are resolved through the
legacy bridge at call time. Importing them at module load would be circular --
``sau_backend`` calls ``init_extensions(app)`` inside its own module body, which
registers this blueprint.

``_template_payload`` comes along because these five routes are its only callers
in this tree; ``mcp_server/tools/templates.py`` keeps its own copy for the MCP
surface and is untouched.

Route bodies are moved verbatim: same paths, same responses, same error text.
"""
from __future__ import annotations

from flask import Blueprint, jsonify

from myUtils import publish_templates as template_store

from ..legacy_bridge import legacy


def _current_db_path(*args, **kwargs):
    return legacy("_current_db_path")(*args, **kwargs)


def _read_json_body(*args, **kwargs):
    return legacy("_read_json_body")(*args, **kwargs)


def _workspace_scope(*args, **kwargs):
    return legacy("_workspace_scope")(*args, **kwargs)


def _template_payload(template):
    return {
        "id": template.id,
        "name": template.name,
        "slug": template.slug,
        "description": template.description,
        "config": template.config or {},
        "includedSettings": template.included_settings or [],
        "createdAt": template.created_at,
        "updatedAt": template.updated_at,
    }


publish_templates_bp = Blueprint("sau_publish_templates", __name__)


@publish_templates_bp.route("/publish-templates", methods=["GET"])
def publish_templates_list():
    db_path = _current_db_path()
    rows = template_store.list_templates(
        workspace_id=_workspace_scope(), db_path=db_path
    )
    return jsonify({
        "code": 200,
        "msg": "ok",
        "data": {"templates": [_template_payload(t) for t in rows]},
    }), 200


@publish_templates_bp.route("/publish-templates", methods=["POST"])
def publish_templates_create():
    db_path = _current_db_path()
    try:
        data = _read_json_body()
        template = template_store.create_template(
            name=str(data.get("name") or "").strip(),
            description=str(data.get("description") or "").strip(),
            config=data.get("config") if isinstance(data.get("config"), dict) else {},
            included_settings=data.get("includedSettings") if isinstance(data.get("includedSettings"), list) else None,
            workspace_id=_workspace_scope(),
            db_path=db_path,
        )
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "created", "data": _template_payload(template)}), 200


@publish_templates_bp.route("/publish-templates/<int:template_id>", methods=["GET"])
def publish_templates_get(template_id):
    db_path = _current_db_path()
    try:
        template = template_store.get_template(
            template_id, workspace_id=_workspace_scope(), db_path=db_path
        )
    except LookupError as exc:
        return jsonify({"code": 404, "msg": str(exc), "data": None}), 404
    return jsonify({"code": 200, "msg": "ok", "data": _template_payload(template)}), 200


@publish_templates_bp.route("/publish-templates/<int:template_id>", methods=["PATCH"])
def publish_templates_update(template_id):
    db_path = _current_db_path()
    try:
        # Ownership gate: a template in another workspace is 404 before update.
        template_store.get_template(
            template_id, workspace_id=_workspace_scope(), db_path=db_path
        )
        data = _read_json_body()
        kwargs: dict = {"db_path": db_path}
        if "name" in data:
            kwargs["name"] = str(data.get("name") or "").strip()
        if "description" in data:
            kwargs["description"] = str(data.get("description") or "").strip()
        if "config" in data:
            kwargs["config"] = data.get("config") if isinstance(data.get("config"), dict) else {}
        if "includedSettings" in data:
            kwargs["included_settings"] = data.get("includedSettings") if isinstance(data.get("includedSettings"), list) else []
        template = template_store.update_template(template_id, **kwargs)
    except LookupError as exc:
        return jsonify({"code": 404, "msg": str(exc), "data": None}), 404
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "updated", "data": _template_payload(template)}), 200


@publish_templates_bp.route("/publish-templates/<int:template_id>", methods=["DELETE"])
def publish_templates_delete(template_id):
    db_path = _current_db_path()
    try:
        template_store.get_template(
            template_id, workspace_id=_workspace_scope(), db_path=db_path
        )
        template_store.delete_template(template_id, db_path=db_path)
    except LookupError as exc:
        return jsonify({"code": 404, "msg": str(exc), "data": None}), 404
    return jsonify({"code": 200, "msg": "deleted", "data": None}), 200
