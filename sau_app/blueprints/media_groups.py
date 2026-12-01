"""Media-group routes, lifted out of the monolith.

The three handlers are the source text moved verbatim: only the decorator prefix
changed. The helpers they call resolve through the legacy bridge at call time
because ``sau_backend`` registers this blueprint from inside its own module body.
"""
from __future__ import annotations

import sqlite3

from flask import Blueprint, jsonify

from myUtils import media_groups as media_group_store

from ..legacy_bridge import legacy


def _current_db_path(*args, **kwargs):
    return legacy("_current_db_path")(*args, **kwargs)


def _ensure_file_record_for_path(*args, **kwargs):
    return legacy("_ensure_file_record_for_path")(*args, **kwargs)


def _media_group_payload(*args, **kwargs):
    return legacy("_media_group_payload")(*args, **kwargs)


def _read_json_body(*args, **kwargs):
    return legacy("_read_json_body")(*args, **kwargs)


def _workspace_scope(*args, **kwargs):
    return legacy("_workspace_scope")(*args, **kwargs)


media_groups_bp = Blueprint("sau_media_groups", __name__)



@media_groups_bp.route("/media-groups", methods=["POST"])
def media_groups_create():
    try:
        data = _read_json_body()
        name = str(data.get("name", "")).strip()
        if not name:
            raise ValueError("name is required")
        db_path = _current_db_path()
        group = media_group_store.create_media_group(
            name,
            notes=str(data.get("notes", "") or ""),
            primary_video_file_id=data.get("primaryVideoFileId"),
            workspace_id=_workspace_scope(),
            db_path=db_path,
        )
        items = data.get("items") or []
        if not isinstance(items, list):
            raise ValueError("items must be a list")
        if items:
            media_group_store.replace_media_group_items(
                group.id,
                [
                    (
                        int(item["fileRecordId"])
                        if "fileRecordId" in item
                        else _ensure_file_record_for_path(str(item["filePath"]), db_path=db_path),
                        str(item.get("role", "attachment")),
                    )
                    for item in items
                ],
                db_path=db_path,
            )
        payload = _media_group_payload(
            media_group_store.get_media_group(group.id, db_path=db_path),
            items=media_group_store.list_media_group_items(group.id, db_path=db_path),
        )
    except (LookupError, ValueError, TypeError, sqlite3.IntegrityError, KeyError) as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "created", "data": payload}), 200


@media_groups_bp.route("/media-groups", methods=["GET"])
def media_groups_list():
    db_path = _current_db_path()
    groups = media_group_store.list_media_groups(workspace_id=_workspace_scope(), db_path=db_path)
    data = []
    for group in groups:
        items = media_group_store.list_media_group_items(group.id, db_path=db_path)
        data.append(_media_group_payload(group, items=items))
    return jsonify({"code": 200, "msg": "ok", "data": data}), 200


@media_groups_bp.route("/media-groups/<int:media_group_id>", methods=["GET"])
def media_groups_get(media_group_id):
    db_path = _current_db_path()
    try:
        group = media_group_store.get_media_group(
            media_group_id, workspace_id=_workspace_scope(), db_path=db_path
        )
    except LookupError:
        return jsonify({"code": 404, "msg": "Media group not found", "data": None}), 404
    items = media_group_store.list_media_group_items(media_group_id, db_path=db_path)
    return jsonify(
        {"code": 200, "msg": "ok", "data": _media_group_payload(group, items=items)}
    ), 200
