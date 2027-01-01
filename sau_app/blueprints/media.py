"""Media upload and asset routes, lifted out of the monolith.

Direct upload, DigitalOcean Spaces registration, the multipart ceremony (init,
presign, part proxy, complete) and the media-asset API. Bodies are moved
verbatim; only the decorator changes.

The upload helpers remain in ``sau_backend`` and are reached through
``legacy_bridge``, which resolves on every call so tests can still patch them.
"""
from __future__ import annotations

import logging
import uuid
from pathlib import Path

from flask import Blueprint, jsonify, request

from myUtils import media_asset_service, media_size, watermark_service
from myUtils import media_groups as media_group_store
from myUtils.sqlite_utils import connect as _db_connection
from utils.conf_defaults import BASE_DIR

from ..legacy_bridge import legacy

media_bp = Blueprint("sau_media", __name__)


def _current_db_path(*args, **kwargs):
    return legacy("_current_db_path")(*args, **kwargs)

def _ensure_legacy_db_ready(*args, **kwargs):
    return legacy("_ensure_legacy_db_ready")(*args, **kwargs)

def _is_valid_upload_key(*args, **kwargs):
    return legacy("_is_valid_upload_key")(*args, **kwargs)

def _read_json_body(*args, **kwargs):
    return legacy("_read_json_body")(*args, **kwargs)

def _safe_upload_filename(*args, **kwargs):
    return legacy("_safe_upload_filename")(*args, **kwargs)

def _verified_stored_object(*args, **kwargs):
    return legacy("_verified_stored_object")(*args, **kwargs)

def _workspace_scope(*args, **kwargs):
    return legacy("_workspace_scope")(*args, **kwargs)


@media_bp.route('/upload/direct', methods=['POST'])
def upload_direct():
    """Generate a presigned upload URL for direct client-to-DO-Spaces upload.

    The client POSTs {filename, content_type} and receives {upload_url, public_url, key}.
    The client then PUTs the file directly to upload_url, bypassing the Flask server.
    """
    try:
        data = _read_json_body()
        filename = str(data.get("filename", "")).strip()
        content_type = str(data.get("content_type", "video/mp4")).strip()
        if not filename:
            return jsonify({"code": 400, "msg": "filename is required", "data": None}), 400

        safe_name = _safe_upload_filename(filename)
        import uuid as _uuid
        key = f"uploads/{_uuid.uuid4()}_{safe_name}"
        from myUtils import do_spaces
        result = do_spaces.generate_presigned_upload_url(key, content_type)
        return jsonify({"code": 200, "msg": "ok", "data": result}), 200
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    except Exception as exc:
        logging.getLogger(__name__).exception("upload_direct failed")
        return jsonify({"code": 500, "msg": str(exc), "data": None}), 500


@media_bp.route('/upload/file', methods=['POST'])
def upload_file_to_spaces():
    """Upload a file to DO Spaces via the backend (proxied upload).

    Accepts multipart/form-data with a 'file' field.
    Returns {key, public_url} on success.
    This avoids CORS issues with direct browser-to-Spaces uploads.
    """
    try:
        if 'file' not in request.files:
            return jsonify({"code": 400, "msg": "No file provided", "data": None}), 400

        f = request.files['file']
        if not f.filename:
            return jsonify({"code": 400, "msg": "Empty filename", "data": None}), 400

        import uuid as _uuid
        import tempfile
        import os as _os
        from werkzeug.utils import secure_filename
        safe_name = secure_filename(f.filename) or "file"
        key = f"uploads/{_uuid.uuid4()}_{safe_name}"

        # Save to temp file, then upload to Spaces
        with tempfile.NamedTemporaryFile(delete=False, suffix='.upload') as tmp:
            tmp_path = tmp.name
            f.save(tmp_path)

        try:
            from myUtils import do_spaces
            content_type = f.content_type or 'application/octet-stream'
            public_url = do_spaces.upload_file(tmp_path, key, content_type)
            size_bytes = int(_os.path.getsize(tmp_path))
            byte_facts = media_size.byte_facts(size_bytes)

            # The bytes are in storage; the library row must land too, or the
            # file is invisible to the product while the caller believes the
            # upload succeeded. A failure here is REPORTED, not logged and
            # ignored — that silent success was the bug.
            db_path = _ensure_legacy_db_ready()
            with _db_connection(db_path) as conn:
                conn.execute(
                    "INSERT INTO file_records (filename, filesize, file_path, size_bytes, storage_key, storage_cdn_url) VALUES (?, ?, ?, ?, ?, ?)",
                    (safe_name, byte_facts["filesize"], key, byte_facts["size_bytes"], key, public_url),
                )
                conn.commit()

            return jsonify({
                "code": 200,
                "msg": "ok",
                "data": {"key": key, "public_url": public_url},
            }), 200
        finally:
            _os.unlink(tmp_path)
    except Exception as exc:
        logging.getLogger(__name__).exception("upload_file_to_spaces failed")
        return jsonify({"code": 500, "msg": str(exc), "data": None}), 500


@media_bp.route('/upload/register', methods=['POST'])
def upload_register():
    """Register a file that was uploaded directly to object storage.

    Called after a direct presigned PUT succeeds, so the file appears in 素材庫.
    POST {filename, key}.

    ``public_url`` and ``size`` from the client are deliberately IGNORED: the
    object is HEAD-verified and the URL is derived from the configured backend.
    Otherwise a caller could register an arbitrary address for the app to serve
    (or fetch later) and a size that was never actually uploaded.
    """
    try:
        data = _read_json_body()
        filename = str(data.get("filename", "")).strip()
        key = str(data.get("key", "")).strip()
        if not key or not filename:
            return jsonify({"code": 400, "msg": "filename and key required", "data": None}), 400

        # Strict key validation: must match uploads/<uuid>_<safe_filename>
        if not _is_valid_upload_key(key):
            return jsonify({"code": 400, "msg": "invalid key format: must be uploads/<uuid>_<filename>", "data": None}), 400

        safe_name = _safe_upload_filename(filename)
        db_path = _ensure_legacy_db_ready()
        size_bytes, verified_url = _verified_stored_object(key, db_path=db_path)
        byte_facts = media_size.byte_facts(size_bytes)
        with _db_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO file_records (filename, filesize, file_path, size_bytes, storage_key, storage_cdn_url) VALUES (?, ?, ?, ?, ?, ?)",
                (safe_name, byte_facts["filesize"], key, byte_facts["size_bytes"], key, verified_url),
            )
            conn.commit()
        return jsonify({"code": 200, "msg": "ok", "data": {"size": size_bytes}}), 200
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    except Exception as exc:
        logging.getLogger(__name__).exception("upload_register failed")
        return jsonify({"code": 500, "msg": str(exc), "data": None}), 500


@media_bp.route('/upload/multipart/init', methods=['POST'])
def multipart_upload_init():
    """Initiate a multipart upload to DO Spaces.

    POST {filename, content_type, size}
    Returns {upload_id, key, part_size, part_count}
    """
    try:
        data = _read_json_body()
        filename = str(data.get("filename", "")).strip()
        content_type = str(data.get("content_type", "video/mp4")).strip()
        size = int(data.get("size", 0))
        if not filename:
            return jsonify({"code": 400, "msg": "filename is required", "data": None}), 400

        import uuid as _uuid
        safe_name = _safe_upload_filename(filename)
        key = f"uploads/{_uuid.uuid4()}_{safe_name}"

        from myUtils import do_spaces
        client = do_spaces._default_client()
        result = client.create_multipart_upload(key, content_type)

        # Calculate part size: 10MB per part, minimum 5MB (S3 requirement)
        part_size = max(10 * 1024 * 1024, 5 * 1024 * 1024)
        # For very large files, use larger parts to keep part count reasonable
        if size > 500 * 1024 * 1024:
            part_size = 25 * 1024 * 1024
        elif size > 100 * 1024 * 1024:
            part_size = 15 * 1024 * 1024
        part_count = (size + part_size - 1) // part_size if size > 0 else 1

        return jsonify({
            "code": 200,
            "msg": "ok",
            "data": {
                "upload_id": result["upload_id"],
                "key": key,
                "part_size": part_size,
                "part_count": part_count,
                "public_url": client.cdn_url_for(key),
            },
        }), 200
    except Exception as exc:
        logging.getLogger(__name__).exception("multipart_upload_init failed")
        return jsonify({"code": 500, "msg": str(exc), "data": None}), 500


@media_bp.route('/upload/multipart/presign', methods=['POST'])
def multipart_upload_presign():
    """Generate presigned URLs for one or more parts.

    POST {key, upload_id, part_numbers: [1, 2, 3, ...]}
    Returns {urls: {1: "https://...", 2: "https://...", ...}}
    """
    try:
        data = _read_json_body()
        key = str(data.get("key", "")).strip()
        upload_id = str(data.get("upload_id", "")).strip()
        part_numbers = data.get("part_numbers", [])
        if not key or not upload_id or not part_numbers:
            return jsonify({"code": 400, "msg": "key, upload_id, part_numbers required", "data": None}), 400

        from myUtils import do_spaces
        client = do_spaces._default_client()
        urls = {}
        for pn in part_numbers:
            urls[pn] = client.generate_presigned_part_url(key, upload_id, int(pn))

        return jsonify({"code": 200, "msg": "ok", "data": {"urls": urls}}), 200
    except Exception as exc:
        logging.getLogger(__name__).exception("multipart_upload_presign failed")
        return jsonify({"code": 500, "msg": str(exc), "data": None}), 500


@media_bp.route('/upload/multipart/complete', methods=['POST'])
def multipart_upload_complete():
    """Complete a multipart upload.

    POST {key, upload_id, parts: [{PartNumber: 1, ETag: "..."}, ...]}
    Returns {public_url}
    """
    try:
        data = _read_json_body()
        key = str(data.get("key", "")).strip()
        upload_id = str(data.get("upload_id", "")).strip()
        parts = data.get("parts", [])
        if not key or not upload_id or not parts:
            return jsonify({"code": 400, "msg": "key, upload_id, parts required", "data": None}), 400

        # Validate key pattern
        import re as _re
        if not _re.match(r'^uploads/[0-9a-f-]{36}_', key):
            return jsonify({"code": 400, "msg": "Invalid key format", "data": None}), 400

        from myUtils import do_spaces
        client = do_spaces._default_client()
        public_url = client.complete_multipart_upload(key, upload_id, parts)

        # Verify the assembled object, then persist the library row. Both must
        # succeed before this reports completion: the swallowed insert left the
        # file invisible while the caller believed the upload had finished, and
        # the URL is re-derived rather than echoed from the request.
        filename = key.split('_', 1)[1] if '_' in key else key.split('/')[-1]
        db_path = _ensure_legacy_db_ready()
        size_bytes, public_url = _verified_stored_object(key, db_path=db_path)
        byte_facts = media_size.byte_facts(size_bytes)
        with _db_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO file_records (filename, filesize, file_path, size_bytes, storage_key, storage_cdn_url) VALUES (?, ?, ?, ?, ?, ?)",
                (filename, byte_facts["filesize"], key, byte_facts["size_bytes"], key, public_url),
            )
            conn.commit()

        return jsonify({"code": 200, "msg": "ok", "data": {"public_url": public_url}}), 200
    except Exception as exc:
        logging.getLogger(__name__).exception("multipart_upload_complete failed")
        return jsonify({"code": 500, "msg": str(exc), "data": None}), 500


@media_bp.route('/upload/multipart/part-proxy', methods=['POST'])
def multipart_upload_part_proxy():
    """Proxy a single multipart part upload through the backend.

    Accepts multipart/form-data with 'file' field plus query params:
      key, upload_id, part_number
    Returns {etag, part_number}
    Used as fallback when direct presigned PUT to DO Spaces fails (CORS).
    """
    try:
        if 'file' not in request.files:
            return jsonify({"code": 400, "msg": "No file provided", "data": None}), 400

        key = request.form.get('key', '').strip()
        upload_id = request.form.get('upload_id', '').strip()
        part_number = int(request.form.get('part_number', 0))
        if not key or not upload_id or not part_number:
            return jsonify({"code": 400, "msg": "key, upload_id, part_number required", "data": None}), 400

        # Validate key pattern (must start with uploads/ and contain a UUID)
        import re as _re
        if not _re.match(r'^uploads/[0-9a-f-]{36}_', key):
            return jsonify({"code": 400, "msg": "Invalid key format", "data": None}), 400
        # Validate part_number range (S3 allows 1-10000)
        if not (1 <= part_number <= 10000):
            return jsonify({"code": 400, "msg": "part_number must be 1-10000", "data": None}), 400

        import tempfile, os
        f = request.files['file']
        with tempfile.NamedTemporaryFile(delete=False, suffix='.part') as tmp:
            tmp_path = tmp.name
            f.save(tmp_path)

        try:
            from myUtils import do_spaces
            client = do_spaces._default_client()
            s3 = client._get_client()
            with open(tmp_path, 'rb') as fp:
                resp = s3.upload_part(
                    Bucket=client.bucket,
                    Key=key,
                    PartNumber=part_number,
                    UploadId=upload_id,
                    Body=fp,
                )
            etag = resp["ETag"]
            return jsonify({
                "code": 200,
                "msg": "ok",
                "data": {"etag": etag, "part_number": part_number},
            }), 200
        finally:
            os.unlink(tmp_path)
    except Exception as exc:
        logging.getLogger(__name__).exception("multipart_upload_part_proxy failed")
        return jsonify({"code": 500, "msg": str(exc), "data": None}), 500


@media_bp.route("/api/media/assets", methods=["GET"])
def api_list_media_assets():
    media_type = request.args.get("media_type")
    upload_status = request.args.get("upload_status")
    processing_status = request.args.get("processing_status")
    limit = max(1, min(request.args.get("limit", 200, type=int), 1000))
    offset = max(0, request.args.get("offset", 0, type=int))
    assets = media_asset_service.list_media_assets(
        media_type=media_type,
        upload_status=upload_status,
        processing_status=processing_status,
        limit=limit,
        offset=offset,
        workspace_id=_workspace_scope(),
    )
    return jsonify([a.to_dict() for a in assets])


@media_bp.route("/api/media/assets/<int:asset_id>", methods=["GET"])
def api_get_media_asset(asset_id):
    try:
        asset = media_asset_service.get_media_asset(asset_id, workspace_id=_workspace_scope())
        return jsonify(asset.to_dict())
    except ValueError:
        return jsonify({"error": "Not found"}), 404


@media_bp.route("/api/media/assets/<int:asset_id>", methods=["DELETE"])
def api_delete_media_asset(asset_id):
    try:
        media_asset_service.get_media_asset(asset_id, workspace_id=_workspace_scope())
    except ValueError:
        return jsonify({"error": "Not found"}), 404
    media_asset_service.delete_media_asset(asset_id, workspace_id=_workspace_scope())
    return jsonify({"ok": True})


@media_bp.route("/api/media/upload/batch", methods=["POST"])
def api_batch_upload():
    """Upload multiple files and create MediaAsset records."""
    from werkzeug.utils import secure_filename

    ALLOWED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tiff',
                          '.mp4', '.mov', '.avi', '.mkv', '.wmv', '.flv', '.webm', '.m4v',
                          '.mp3', '.wav', '.ogg', '.aac', '.flac', '.m4a'}

    uploaded_files = request.files.getlist("files")
    if not uploaded_files:
        return jsonify({"error": "No files provided"}), 400

    upload_dir = Path(BASE_DIR) / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    assets = []
    errors = []

    for f in uploaded_files:
        filename = f.filename or "unnamed"
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            errors.append({"filename": filename, "error": f"Unsupported file type: {ext}"})
            continue
        safe_base = secure_filename(filename) or "unnamed"
        safe_name = f"{uuid.uuid4().hex}_{safe_base}"
        local_path = upload_dir / safe_name
        try:
            f.save(str(local_path))
        except Exception as e:
            errors.append({"filename": filename, "error": str(e)})
            continue

        asset = media_asset_service.create_media_asset(
            workspace_id=_workspace_scope(),
            original_filename=filename,
            local_original_path=str(local_path),
            file_size=local_path.stat().st_size,
        )
        media_asset_service.update_media_asset(
            asset.id,
            upload_status=media_asset_service.UPLOAD_STATUS_UPLOADED,
        )
        assets.append(media_asset_service.get_media_asset(asset.id))

    result = {"assets": [a.to_dict() for a in assets], "count": len(assets)}
    if errors:
        result["errors"] = errors
    return jsonify(result), 201 if assets else 400


@media_bp.route("/api/media/assets/<int:asset_id>/process", methods=["POST"])
def api_process_media_asset(asset_id):
    """Process a media asset: watermark, thumbnail, audio extraction."""
    data = request.get_json(force=True) if request.is_json else {}
    watermark_config_id = data.get("watermark_config_id")

    try:
        asset = media_asset_service.get_media_asset(asset_id, workspace_id=_workspace_scope())
    except ValueError:
        return jsonify({"error": "Asset not found"}), 404

    if not asset.local_original_path or not Path(asset.local_original_path).exists():
        return jsonify({"error": "Local file not found"}), 400

    media_asset_service.update_media_asset(
        asset_id, processing_status=media_asset_service.PROCESSING_STATUS_PROCESSING
    )

    try:
        source = Path(asset.local_original_path)
        processed_dir = Path(BASE_DIR) / "processed"
        processed_dir.mkdir(parents=True, exist_ok=True)

        wm_config = None
        if watermark_config_id:
            wm_config = watermark_service.get_watermark_config(watermark_config_id)
        else:
            configs = watermark_service.list_watermark_configs()
            if configs:
                wm_config = configs[0]

        if asset.media_type == media_asset_service.MEDIA_TYPE_VIDEO:
            if wm_config and wm_config.enabled:
                output_path = processed_dir / f"{source.stem}_watermarked{source.suffix}"
                watermark_service.apply_video_watermark(source, output_path, wm_config)
                media_asset_service.update_media_asset(
                    asset_id, local_processed_path=str(output_path)
                )
            thumb_path = processed_dir / f"{source.stem}_thumb.jpg"
            watermark_service.generate_thumbnail(source, thumb_path)
            media_asset_service.update_media_asset(
                asset_id, thumbnail_public_url=str(thumb_path)
            )
            audio_path = processed_dir / f"{source.stem}_audio.wav"
            try:
                watermark_service.extract_audio(source, audio_path)
            except Exception:
                pass

        elif asset.media_type == media_asset_service.MEDIA_TYPE_IMAGE:
            if wm_config and wm_config.enabled:
                output_path = processed_dir / f"{source.stem}_watermarked{source.suffix}"
                watermark_service.apply_image_watermark(source, output_path, wm_config)
                media_asset_service.update_media_asset(
                    asset_id, local_processed_path=str(output_path)
                )

        media_asset_service.update_media_asset(
            asset_id, processing_status=media_asset_service.PROCESSING_STATUS_PROCESSED
        )
        return jsonify(media_asset_service.get_media_asset(asset_id).to_dict())

    except Exception as e:
        media_asset_service.update_media_asset(
            asset_id, processing_status=media_asset_service.PROCESSING_STATUS_FAILED
        )
        return jsonify({"error": str(e)}), 500


@media_bp.route("/api/media/assets/<int:asset_id>/upload-rclone", methods=["POST"])
def api_upload_asset_rclone(asset_id):
    data = request.get_json(force=True) if request.is_json else {}
    profile_slug = data.get("profile_slug", "default")

    try:
        asset = media_asset_service.get_media_asset(asset_id, workspace_id=_workspace_scope())
    except ValueError:
        return jsonify({"error": "Asset not found"}), 404

    try:
        remote_path = media_asset_service.upload_asset_to_rclone(asset, profile_slug)
        public_url = media_asset_service.resolve_public_url(asset)
        media_asset_service.update_media_asset(asset_id, public_url=public_url)
        return jsonify({"remote_path": remote_path, "public_url": public_url})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@media_bp.route("/api/media-groups/<int:group_id>", methods=["PATCH"])
def api_update_media_group(group_id):
    try:
        media_group_store.get_media_group(group_id, workspace_id=_workspace_scope(), db_path=_current_db_path())
    except LookupError:
        return jsonify({"error": "Media group not found"}), 404
    data = request.get_json(force=True)
    allowed = {"name", "notes", "profile_id", "group_type", "content_theme", "user_notes", "status"}
    updates = {k: v for k, v in data.items() if k in allowed}
    if not updates:
        return jsonify({"error": "No valid fields"}), 400
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [group_id]
    db_path = _current_db_path()
    with _db_connection(db_path) as conn:
        conn.execute(f"UPDATE media_groups SET {set_clause}, updated_at = CURRENT_TIMESTAMP WHERE id = ?", values)
        conn.commit()
    return jsonify({"ok": True})


@media_bp.route("/api/media-groups/<int:group_id>/items/reorder", methods=["PATCH"])
def api_reorder_media_group_items(group_id):
    try:
        media_group_store.get_media_group(group_id, workspace_id=_workspace_scope(), db_path=_current_db_path())
    except LookupError:
        return jsonify({"error": "Media group not found"}), 404
    data = request.get_json(force=True)
    items = data.get("items", [])
    if not items:
        return jsonify({"error": "No items provided"}), 400
    db_path = _current_db_path()
    with _db_connection(db_path) as conn:
        for item in items:
            conn.execute(
                "UPDATE media_group_items SET sort_order = ? WHERE id = ? AND media_group_id = ?",
                (item.get("sort_order", 0), item.get("id"), group_id),
            )
        conn.commit()
    return jsonify({"ok": True})
