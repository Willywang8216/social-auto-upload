"""Campaign routes, lifted out of the monolith.

Prep, publish, generation, validation, approval and the two exports. Bodies are
moved verbatim; only the decorator changes.

The campaign helpers they call are still in ``sau_backend`` and reached through
``legacy_bridge``, which defers the lookup because the monolith calls
``init_extensions(app)`` inside its own module body -- a module-level import here
would be a circular import. ``_remote_url_platforms()`` is a constant, so it gets
an accessor rather than a wrapper.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from flask import Blueprint, Response, jsonify, request

from myUtils import (
    account_validation,
    content_generator,
    content_rules,
    google_sheets,
    humanize,
    llm_client,
    media_asset_service,
    media_copy_check,
    media_remote_storage,
    sheet_export_service,
)
from myUtils import campaigns as campaign_store
from myUtils import media_groups as media_group_store
from myUtils import profiles as profile_registry

from ..legacy_bridge import legacy

campaigns_bp = Blueprint("sau_campaigns", __name__)


def _remote_url_platforms():
    return legacy("_REMOTE_URL_PLATFORMS")


def _account_audience_language(*args, **kwargs):
    return legacy("_account_audience_language")(*args, **kwargs)

def _artifact_payloads_for_platform(*args, **kwargs):
    return legacy("_artifact_payloads_for_platform")(*args, **kwargs)

def _campaign_payload(*args, **kwargs):
    return legacy("_campaign_payload")(*args, **kwargs)

def _current_db_path(*args, **kwargs):
    return legacy("_current_db_path")(*args, **kwargs)

def _default_sheet_title(*args, **kwargs):
    return legacy("_default_sheet_title")(*args, **kwargs)

def _first_media_reference_for_group(*args, **kwargs):
    return legacy("_first_media_reference_for_group")(*args, **kwargs)

def _derive_watermark_spec(*args, **kwargs):
    return legacy("_derive_watermark_spec")(*args, **kwargs)


def _generate_account_draft(*args, **kwargs):
    return legacy("_generate_account_draft")(*args, **kwargs)

def _job_to_payload(*args, **kwargs):
    return legacy("_job_to_payload")(*args, **kwargs)

def _load_media_group_files(*args, **kwargs):
    return legacy("_load_media_group_files")(*args, **kwargs)

def _prepare_campaign_media_artifacts(*args, **kwargs):
    return legacy("_prepare_campaign_media_artifacts")(*args, **kwargs)

def _read_json_body(*args, **kwargs):
    return legacy("_read_json_body")(*args, **kwargs)

def _workspace_scope(*args, **kwargs):
    return legacy("_workspace_scope")(*args, **kwargs)


@campaigns_bp.route("/campaigns/prepare", methods=["POST"])
def campaigns_prepare():
    db_path = _current_db_path()
    workspace_id = _workspace_scope()
    try:
        data = _read_json_body()
        profile_id = int(data.get("profileId"))
        media_group_id = int(data.get("mediaGroupId"))
        profile = profile_registry.get_profile(
            profile_id, workspace_id=workspace_id, db_path=db_path
        )
        media_group = media_group_store.get_media_group(
            media_group_id, workspace_id=workspace_id, db_path=db_path
        )
        selected_account_ids = data.get("selectedAccountIds")
        if selected_account_ids is None:
            account_rows = profile_registry.list_accounts(
                profile_id=profile_id,
                enabled=True,
                workspace_id=workspace_id,
                db_path=db_path,
            )
        else:
            if not isinstance(selected_account_ids, list):
                raise ValueError("selectedAccountIds must be a list")
            account_rows = [
                profile_registry.get_account(
                    int(account_id), workspace_id=workspace_id, db_path=db_path
                )
                for account_id in selected_account_ids
            ]
            account_rows = [
                account for account in account_rows
                if account.profile_id == profile_id and account.enabled
            ]
        if not account_rows:
            raise ValueError("No enabled accounts selected for this profile")

        watermark_spec = _derive_watermark_spec(profile, data)
        if any(account.platform in _remote_url_platforms() for account in account_rows):
            _explicit_remote = data.get("uploadToRemote")
            upload_to_remote = (
                bool(_explicit_remote)
                if _explicit_remote is not None
                else media_remote_storage.is_any_backend_configured()
            )
            if not upload_to_remote:
                raise ValueError(
                    "此發佈需要可公開存取的媒體 URL（TikTok/Meta/Threads 以 URL 抓取媒體）；"
                    "請設定 SAU_SHARE_*（tgstate）或 DO_SPACES_* 物件儲存後再試。"
                )

        invalid_accounts = []
        for account in account_rows:
            validation = account_validation.validate_structured_account_config(
                platform=account.platform,
                auth_type=account.auth_type,
                config=account.config or {},
                cookie_path=account.cookie_path,
                profile_settings=profile.settings or {},
            )
            if not validation.valid:
                invalid_accounts.append(f"{account.account_name} ({account.platform}): {'; '.join(validation.errors)}")
        if invalid_accounts:
            raise ValueError("選取帳號設定不完整：" + " | ".join(invalid_accounts))

        campaign = campaign_store.create_campaign(
            profile_id,
            media_group_id,
            status=campaign_store.CAMPAIGN_PREPARING,
            selected_account_ids=[account.id for account in account_rows],
            metadata={
                "title": data.get("title", ""),
                "notes": data.get("notes", ""),
                "requestedPlatforms": sorted({account.platform for account in account_rows}),
            },
            sheet_spreadsheet_id=data.get("spreadsheetId"),
            sheet_title=str(data.get("sheetTitle", "") or "") or None,
            workspace_id=workspace_id,
            db_path=db_path,
        )

        media_files = _load_media_group_files(media_group_id, db_path=db_path)
        grouped_accounts: dict[str, list[profile_registry.Account]] = {}
        for account in account_rows:
            grouped_accounts.setdefault(account.platform, []).append(account)

        media_context = _prepare_campaign_media_artifacts(
            campaign.id,
            profile,
            media_files,
            data,
            selected_platforms=set(grouped_accounts.keys()),
            db_path=db_path,
        )

        created_posts: list[campaign_store.CampaignPost] = []
        for platform, platform_accounts in grouped_accounts.items():
            for account in platform_accounts:
                draft = _generate_account_draft(
                    account,
                    profile,
                    media_group,
                    data,
                    media_context,
                )
                sheet_row = {}
                if profile_registry.platform_supports_sheet_export(platform):
                    sheet_image_urls = media_context.get("imageUrls") or None
                    sheet_video_url = media_context.get("videoUrl") or ""
                    if sheet_image_urls and sheet_video_url:
                        # The downstream sheet import format accepts either images
                        # or one video URL per row, never both. Prefer the video
                        # when the group contains mixed media so the row remains
                        # importable.
                        sheet_image_urls = None
                    sheet_row = content_rules.build_sheet_row(
                        message=draft["message"],
                        platform=platform,
                        link=str(data.get("link", "") or ""),
                        image_urls=sheet_image_urls,
                        video_url=sheet_video_url,
                        schedule=data.get("schedule"),
                        watermark="Default" if _derive_watermark_spec(profile, data) else "",
                        first_comment=str(draft.get("firstComment", "") or ""),
                        # Prefer the alt text the LLM wrote for the actual
                        # media; fall back to an operator-supplied option. The
                        # generated value was previously discarded here, so the
                        # sheet row shipped with an empty AltText for every post.
                        alt_text=str(draft.get("altText") or data.get("altText", "") or ""),
                        post_preset=str((account.config or {}).get("sheetPostPreset", "") or ""),
                    )
                created_posts.append(
                    campaign_store.add_campaign_post(
                        campaign.id,
                        platform,
                        account_ids=[account.id],
                        draft=draft,
                        sheet_row=sheet_row,
                        status=campaign_store.CAMPAIGN_POST_READY,
                        db_path=db_path,
                    )
                )

        sheet_title = campaign.sheet_title or _default_sheet_title(profile)
        spreadsheet_id = campaign.sheet_spreadsheet_id
        if data.get("exportToSheet", True):
            exportable_rows = [
                post.sheet_row
                for post in created_posts
                if post.sheet_row
            ]
            if exportable_rows:
                export_result = google_sheets.GoogleSheetsClient.from_env().export_rows(
                    sheet_title=sheet_title,
                    rows=exportable_rows,
                    spreadsheet_id=spreadsheet_id,
                )
                spreadsheet_id = export_result.spreadsheet_id
                sheet_title = export_result.sheet_title

        campaign = campaign_store.update_campaign(
            campaign.id,
            status=campaign_store.CAMPAIGN_PREPARED,
            metadata={
                **(campaign.metadata or {}),
                "transcriptText": media_context.get("transcriptText", ""),
            },
            sheet_spreadsheet_id=spreadsheet_id,
            sheet_title=sheet_title,
            prepared_at=datetime.now().isoformat(timespec="seconds"),
            last_error=None,
            db_path=db_path,
        )
    except LookupError as exc:
        return jsonify({"code": 404, "msg": str(exc), "data": None}), 404
    except Exception as exc:  # noqa: BLE001
        if "campaign" in locals():
            campaign_store.update_campaign(
                campaign.id,
                status=campaign_store.CAMPAIGN_NEEDS_REVIEW,
                last_error=str(exc),
                db_path=db_path,
            )
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400

    return jsonify({"code": 200, "msg": "prepared", "data": _campaign_payload(campaign, db_path=db_path)}), 200


@campaigns_bp.route("/campaigns/<int:campaign_id>", methods=["GET"])
def campaigns_get(campaign_id):
    db_path = _current_db_path()
    try:
        campaign = campaign_store.get_campaign(
            campaign_id, workspace_id=_workspace_scope(), db_path=db_path
        )
    except LookupError:
        return jsonify({"code": 404, "msg": "Campaign not found", "data": None}), 404
    return jsonify(
        {"code": 200, "msg": "ok", "data": _campaign_payload(campaign, db_path=db_path)}
    ), 200


@campaigns_bp.route("/campaigns/<int:campaign_id>/posts/<int:post_id>", methods=["PATCH"])
def campaigns_posts_patch(campaign_id, post_id):
    db_path = _current_db_path()
    try:
        campaign_store.get_campaign(
            campaign_id, workspace_id=_workspace_scope(), db_path=db_path
        )
        post = campaign_store.get_campaign_post(post_id, db_path=db_path)
        if post.campaign_id != campaign_id:
            raise LookupError("Campaign post not found")
        data = _read_json_body()
        updated = campaign_store.update_campaign_post(
            post_id,
            account_ids=data.get("accountIds") if isinstance(data.get("accountIds"), list) else None,
            draft=data.get("draft") if isinstance(data.get("draft"), dict) else None,
            sheet_row=data.get("sheetRow") if isinstance(data.get("sheetRow"), dict) else None,
            status=data.get("status"),
            last_published_job_id=data.get("lastPublishedJobId", campaign_store._UNSET),
            db_path=db_path,
        )
    except LookupError:
        return jsonify({"code": 404, "msg": "Campaign post not found", "data": None}), 404
    except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "updated", "data": updated.to_dict()}), 200


@campaigns_bp.route("/campaigns/<int:campaign_id>/publish", methods=["POST"])
def campaigns_publish(campaign_id):
    db_path = _current_db_path()
    workspace_id = _workspace_scope()
    try:
        campaign = campaign_store.get_campaign(
            campaign_id, workspace_id=workspace_id, db_path=db_path
        )
    except LookupError:
        return jsonify({"code": 404, "msg": "Campaign not found", "data": None}), 404

    from myUtils import publication_groups
    try:
        result = publication_groups.publish_saved_campaign(campaign, db_path=db_path,
            load_media_files=_load_media_group_files,
            artifact_payloads_for_platform=_artifact_payloads_for_platform, job_to_payload=_job_to_payload)
    except publication_groups.PublicationGroupConflict as exc:
        return jsonify({"code": 409, "msg": str(exc), "data": None}), 409
    except (ValueError, TypeError, LookupError, OSError) as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": getattr(exc, "details", None)}), 400
    queued_jobs, skipped = result["jobs"], result["skipped"]

    # A publish pass that queues nothing must not un-schedule a campaign that
    # already has queued posts. This is the same rule the prep paths apply:
    # re-running publish after every account was disabled (or after the posts
    # were already queued) reports "no publishable posts" while the campaign is
    # in fact still scheduled.
    already_queued = False
    if not queued_jobs:
        try:
            already_queued = campaign_store.campaign_has_queued_posts(
                campaign.id, db_path=db_path
            )
        except Exception:  # noqa: BLE001 - status must never break the response
            already_queued = False
    succeeded = bool(queued_jobs) or already_queued
    campaign = campaign_store.update_campaign(
        campaign.id,
        status=campaign_store.CAMPAIGN_PUBLISHING if succeeded else campaign_store.CAMPAIGN_NEEDS_REVIEW,
        published_at=datetime.now().isoformat(timespec="seconds") if succeeded else campaign.published_at,
        last_error=None if succeeded else "No publishable posts were queued",
        db_path=db_path,
    )
    return jsonify(
        {
            "code": 200,
            "msg": "queued",
            "data": {
                "campaign": _campaign_payload(campaign, db_path=db_path),
                "jobs": queued_jobs,
                "skipped": skipped,
            },
        }
    ), 200


@campaigns_bp.route("/api/campaigns/<int:campaign_id>/generate", methods=["POST"])
def api_campaign_generate(campaign_id):
    """Generate platform-specific content for a campaign using LLM."""
    data = request.get_json(force=True) if request.is_json else {}
    platforms = data.get("platforms")

    db_path = _current_db_path()

    try:
        campaign = campaign_store.get_campaign(
            campaign_id, workspace_id=_workspace_scope()
        )
    except (ValueError, Exception):
        return jsonify({"error": "Campaign not found"}), 404

    try:
        profile = profile_registry.get_profile(campaign.profile_id)
    except (ValueError, Exception):
        return jsonify({"error": "Profile not found"}), 404

    profile_dict = profile.to_dict()
    profile_settings = profile_dict.get("settings") or {}
    profile_dict.update(profile_settings)

    try:
        mg = media_group_store.get_media_group(campaign.media_group_id)
        mg_dict = mg.to_dict()
    except (ValueError, Exception):
        mg_dict = {"name": "unknown", "notes": ""}

    media_info = {
        "topic": mg_dict.get("content_theme", "") or mg_dict.get("name", ""),
        "key_points": "",
        "transcript": "",
        "mood": "",
    }
    try:
        items = media_group_store.list_items(campaign.media_group_id)
        for item in items:
            assets = media_asset_service.list_media_assets(limit=1)
            if assets:
                analysis = assets[0].content_analysis
                if analysis:
                    media_info.update(analysis)
                if assets[0].transcript_text:
                    media_info["transcript"] = assets[0].transcript_text
                break
    except Exception:
        pass

    account_ids = campaign.selected_account_ids or []
    if not account_ids:
        account_ids = [a.id for a in profile_registry.list_accounts(campaign.profile_id)]

    accounts = []
    for aid in account_ids:
        try:
            acc = profile_registry.get_account(aid)
            if platforms and acc.platform not in platforms:
                continue
            accounts.append(acc)
        except (ValueError, Exception):
            continue

    if not accounts:
        return jsonify({"error": "No accounts found for generation"}), 400

    # One media reference for the whole group, resolved before the loop so every
    # platform's copy is checked against the same picture.
    media_reference = _first_media_reference_for_group(
        getattr(campaign, "media_group_id", None), db_path=db_path
    )

    generated_posts = []
    for acc in accounts:
        context = {
            "user_notes": mg_dict.get("notes", "") or mg_dict.get("user_notes", ""),
            "subreddit": acc.config.get("subreddits", [""])[0] if acc.platform == "reddit" else "",
            "language": _account_audience_language(acc, profile),
        }
        if acc.platform == "youtube":
            from myUtils import youtube_links
            context["_youtubeAllowedLinks"] = youtube_links.links_for_account(acc, profile=profile)

        system_prompt, user_prompt = content_generator.build_generation_context(
            profile_dict, media_info, acc.platform, context
        )
        # Pass 1 of the operator's humanizer rules: ask for human-sounding copy
        # up front. Pass 2 (myUtils.humanize.humanize_fields) repairs whatever
        # still comes out machine-flavoured.
        user_prompt = user_prompt + humanize.HUMANIZE_INSTRUCTION

        try:
            result = llm_client.generate_chat_completion(
                system_prompt, user_prompt, temperature=0.7
            )
            raw_content = result.content
            parsed = content_generator.parse_llm_response(raw_content, acc.platform)
            if acc.platform == "youtube":
                from myUtils import youtube_links
                parsed = youtube_links.sanitize_draft(parsed, allowed_links=context["_youtubeAllowedLinks"], add_footer=True)
            errors = content_generator.validate_post(acc.platform, parsed)
            # Advisory copy-vs-media review: hold the post for a human only when
            # the copy plainly contradicts the media, so matching items (the
            # large majority) never reach the review queue.
            if media_reference:
                verdict = media_copy_check.check_copy_against_media(
                    media=media_reference, copy=parsed, platform=acc.platform
                )
                if verdict.get("contradicts"):
                    errors = list(errors) + [media_copy_check.review_note(verdict)]

            post = content_generator.create_prepared_post(
                campaign_id=campaign_id,
                media_group_id=campaign.media_group_id,
                profile_id=campaign.profile_id,
                platform=acc.platform,
                account_id=acc.id,
                target_name=acc.account_name,
                message=parsed.get("message", ""),
                title=parsed.get("title", ""),
                description=parsed.get("description", ""),
                first_comment=parsed.get("first_comment", ""),
                hashtags=json.dumps(parsed.get("hashtags", [])),
                link=(context["_youtubeAllowedLinks"][0] if context["_youtubeAllowedLinks"] else "") if acc.platform == "youtube" else profile_dict.get("default_link", ""),
                image_urls=",".join(parsed.get("image_urls", [])),
                video_url=parsed.get("video_url", ""),
                alt_text=parsed.get("alt_text", ""),
                status="needs_review" if errors else "generated",
                validation_errors=errors,
                llm_raw_output={"raw": raw_content, "parsed": parsed},
                char_count=len(parsed.get("message", "")),
                workspace_id=_workspace_scope(),
            )
            generated_posts.append(post.to_dict())
        except Exception as e:
            generated_posts.append({
                "platform": acc.platform,
                "account_id": acc.id,
                "error": str(e),
                "status": "failed",
            })

    return jsonify({"posts": generated_posts, "count": len(generated_posts)})


@campaigns_bp.route("/api/campaigns/<int:campaign_id>/validate", methods=["POST"])
def api_campaign_validate(campaign_id):
    workspace_id = _workspace_scope()
    posts = content_generator.list_prepared_posts(
        campaign_id=campaign_id, workspace_id=workspace_id
    )
    results = []
    for post in posts:
        post_data = post.to_dict()
        errors = content_generator.validate_post(post.platform, post_data)
        media_reference = _first_media_reference_for_group(
            getattr(post, "media_group_id", None), db_path=_current_db_path()
        )
        if media_reference:
            verdict = media_copy_check.check_copy_against_media(
                media=media_reference, copy=post_data, platform=post.platform
            )
            if verdict.get("contradicts"):
                errors = list(errors) + [media_copy_check.review_note(verdict)]
        if errors:
            content_generator.update_prepared_post(
                post.id, workspace_id=workspace_id,
                validation_errors=errors, status="needs_review",
            )
        results.append({"id": post.id, "platform": post.platform, "errors": errors, "valid": not errors})
    return jsonify({"results": results, "total": len(results), "valid": sum(1 for r in results if r["valid"])})


@campaigns_bp.route("/api/campaigns/<int:campaign_id>/approve", methods=["POST"])
def api_campaign_approve(campaign_id):
    data = request.get_json(force=True) if request.is_json else {}
    post_ids = data.get("post_ids")

    workspace_id = _workspace_scope()
    posts = content_generator.list_prepared_posts(
        campaign_id=campaign_id, workspace_id=workspace_id
    )
    approved = 0
    for post in posts:
        if post_ids and post.id not in post_ids:
            continue
        if post.validation_errors:
            continue
        content_generator.update_prepared_post(
            post.id, workspace_id=workspace_id, status="approved"
        )
        approved += 1

    return jsonify({"approved": approved, "total": len(posts)})


@campaigns_bp.route("/api/campaigns/<int:campaign_id>/posts", methods=["GET"])
def api_campaign_posts(campaign_id):
    platform = request.args.get("platform")
    status = request.args.get("status")
    posts = content_generator.list_prepared_posts(
        campaign_id=campaign_id, platform=platform, status=status,
        workspace_id=_workspace_scope(),
    )
    return jsonify([p.to_dict() for p in posts])


@campaigns_bp.route("/api/campaigns/<int:campaign_id>/posts/<int:post_id>", methods=["PATCH"])
def api_update_prepared_post(campaign_id, post_id):
    data = request.get_json(force=True)
    if not data:
        return jsonify({"error": "Invalid or missing JSON body"}), 400
    # Prevent clients from directly setting status (must go through validate/approve flow)
    data.pop("status", None)
    try:
        post = content_generator.update_prepared_post(
            post_id, workspace_id=_workspace_scope(), **data
        )
        return jsonify(post.to_dict())
    except ValueError:
        return jsonify({"error": "Post not found"}), 404


@campaigns_bp.route("/api/campaigns/<int:campaign_id>/export/google-sheet", methods=["POST"])
def api_campaign_export_sheet(campaign_id):
    data = request.get_json(force=True) if request.is_json else {}
    profile_slug = data.get("profile_slug", "default")
    spreadsheet_id = data.get("spreadsheet_id")
    workspace_id = _workspace_scope()

    try:
        campaign = campaign_store.get_campaign(
            campaign_id, workspace_id=workspace_id
        )
    except (ValueError, Exception):
        return jsonify({"error": "Campaign not found"}), 404

    posts = content_generator.list_prepared_posts(
        campaign_id=campaign_id, status="approved", workspace_id=workspace_id
    )
    if not posts:
        return jsonify({"error": "No approved posts to export"}), 400

    rows = sheet_export_service.build_sheet_rows(posts)

    all_errors = []
    for i, row in enumerate(rows):
        errors = sheet_export_service.validate_sheet_row(row)
        if errors:
            all_errors.append({"row": i, "errors": errors})

    if all_errors:
        return jsonify({"errors": all_errors, "message": "Validation failed"}), 400

    sheet_name = sheet_export_service.generate_sheet_name(profile_slug)

    try:
        result = sheet_export_service.export_to_google_sheet(
            rows, sheet_name, spreadsheet_id=spreadsheet_id,
            folder_id=data.get("folder_id"),
        )
        export = sheet_export_service.create_sheet_export(
            campaign_id=campaign_id,
            profile_id=campaign.profile_id,
            sheet_name=sheet_name,
            spreadsheet_id=result.get("spreadsheet_id", ""),
            spreadsheet_url=result.get("spreadsheet_url", ""),
            row_count=result.get("row_count", len(rows)),
            status="completed",
            workspace_id=workspace_id,
        )
        return jsonify(export.to_dict())
    except Exception as e:
        export = sheet_export_service.create_sheet_export(
            campaign_id=campaign_id,
            profile_id=campaign.profile_id,
            sheet_name=sheet_name,
            status="failed",
            error_message=str(e),
            workspace_id=workspace_id,
        )
        return jsonify({"error": str(e), "export": export.to_dict()}), 500


@campaigns_bp.route("/api/campaigns/<int:campaign_id>/export/csv", methods=["GET"])
def api_campaign_export_csv(campaign_id):
    workspace_id = _workspace_scope()
    posts = content_generator.list_prepared_posts(
        campaign_id=campaign_id, status="approved", workspace_id=workspace_id
    )
    if not posts:
        return jsonify({"error": "No approved posts to export"}), 400

    rows = sheet_export_service.build_sheet_rows(posts)
    csv_bytes = sheet_export_service.generate_csv_bytes(rows)

    try:
        campaign = campaign_store.get_campaign(campaign_id, workspace_id=workspace_id)
        profile = profile_registry.get_profile(campaign.profile_id)
        filename = f"{sheet_export_service.generate_sheet_name(profile.slug)}.csv"
    except Exception:
        filename = f"campaign-{campaign_id}.csv"

    # Sanitize filename for Content-Disposition header
    from werkzeug.utils import secure_filename
    safe_filename = secure_filename(filename) or f"campaign-{campaign_id}.csv"

    return Response(
        csv_bytes,
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )
