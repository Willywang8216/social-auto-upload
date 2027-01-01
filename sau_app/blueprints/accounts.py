"""Account routes, lifted out of the monolith.

Auth is global middleware (installed by ``sau_app.extensions``), not per-route
decorators, so these handlers move without carrying a guard with them.

The account-specific helpers they call are still in ``sau_backend`` and imported
here deliberately: this is a one-way dependency from a blueprint to the
monolith, which is the wrong direction long-term but far safer than moving
~400 lines of account logic in the same change. ``sau_app.accounts_service`` is
the follow-up that reverses it.

Route bodies are moved verbatim -- same paths, same responses, same error text.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, jsonify, request

from myUtils import account_events, prepared_publishers, secret_redaction, token_state
from myUtils import account_connection
from myUtils import profiles as profile_registry
from utils.conf_defaults import BASE_DIR

from ..legacy_bridge import legacy


def _account_payload(*args, **kwargs):
    return legacy("_account_payload")(*args, **kwargs)


def _batch_account_operation(*args, **kwargs):
    return legacy("_batch_account_operation")(*args, **kwargs)


def _cookie_path_is_allowed(*args, **kwargs):
    return legacy("_cookie_path_is_allowed")(*args, **kwargs)


def _current_db_path(*args, **kwargs):
    return legacy("_current_db_path")(*args, **kwargs)


def _import_cookies_for_account(*args, **kwargs):
    return legacy("_import_cookies_for_account")(*args, **kwargs)


def _read_json_body(*args, **kwargs):
    return legacy("_read_json_body")(*args, **kwargs)


def _run_account_connection_check(*args, **kwargs):
    return legacy("_run_account_connection_check")(*args, **kwargs)


def _run_account_token_refresh(*args, **kwargs):
    return legacy("_run_account_token_refresh")(*args, **kwargs)


def _run_refreshable_account_maintenance(*args, **kwargs):
    return legacy("_run_refreshable_account_maintenance")(*args, **kwargs)


def _validate_account_payload(*args, **kwargs):
    return legacy("_validate_account_payload")(*args, **kwargs)


def _workspace_scope(*args, **kwargs):
    return legacy("_workspace_scope")(*args, **kwargs)


def _maintenance_state():
    return legacy("_ACCOUNT_MAINTENANCE_STATE")

accounts_bp = Blueprint("sau_accounts", __name__)


@accounts_bp.route('/accounts/<int:account_id>/import-cookies', methods=['POST'])
def import_cookies(account_id):
    """Import cookies from browser DevTools (tab-separated) or JSON array."""
    try:
        account = profile_registry.get_account(
            account_id, workspace_id=_workspace_scope(), db_path=_current_db_path()
        )
    except (ValueError, LookupError):
        return jsonify({"code": 404, "msg": "Account not found", "data": None}), 404

    body = request.get_json(silent=True) or {}
    raw = str(body.get('cookies') or '').strip()
    if not raw:
        return jsonify({"code": 400, "msg": "No cookie data provided", "data": None}), 400

    cookies = []
    raw = raw.strip()

    # Try JSON array first (EditThisCookie / Cookie-Editor export)
    if raw.startswith('['):
        try:
            import json as _json
            arr = _json.loads(raw)
            if isinstance(arr, list):
                for item in arr:
                    if not isinstance(item, dict) or 'name' not in item or 'value' not in item:
                        continue
                    cookies.append({
                        'name': str(item['name']),
                        'value': str(item['value']),
                        'domain': str(item.get('domain') or ''),
                        'path': str(item.get('path') or '/'),
                        'expires': item.get('expires', -1),
                        'httpOnly': bool(item.get('httpOnly', False)),
                        'secure': bool(item.get('secure', False)),
                        'sameSite': str(item.get('sameSite') or 'Lax'),
                    })
        except Exception:
            pass

    # Tab-separated: Chrome DevTools "Copy all" format
    if not cookies:
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split('\t')
            # Skip header row
            if len(parts) < 2 or parts[0].lower() in ('name', 'key'):
                continue
            if len(parts) >= 2:
                name, value = parts[0], parts[1]
                domain = parts[2] if len(parts) > 2 else ''
                path = parts[3] if len(parts) > 3 else '/'
                expires_raw = parts[4] if len(parts) > 4 else '-1'
                try:
                    expires = int(float(expires_raw))
                except (ValueError, TypeError):
                    expires = -1
                http_only = parts[5].lower() == 'true' if len(parts) > 5 else False
                secure = parts[6].lower() == 'true' if len(parts) > 6 else False
                same_site = parts[7] if len(parts) > 7 else 'Lax'
                cookies.append({
                    'name': name,
                    'value': value,
                    'domain': domain,
                    'path': path,
                    'expires': expires,
                    'httpOnly': http_only,
                    'secure': secure,
                    'sameSite': same_site or 'Lax',
                })

    if not cookies:
        return jsonify({"code": 400, "msg": "No valid cookies found in input", "data": None}), 400

    storage_state = {"cookies": cookies, "origins": []}
    import json as _json
    payload_bytes = _json.dumps(storage_state, ensure_ascii=False).encode('utf-8')

    try:
        from myUtils.security import CookieValidationError, validate_storage_state
        validate_storage_state(payload_bytes)
    except CookieValidationError as exc:
        return jsonify({"code": 400, "msg": f"Invalid cookie data: {exc}", "data": None}), 400

    cookie_path = account.cookie_path
    if not cookie_path:
        profile = profile_registry.get_profile(account.profile_id, db_path=_current_db_path())
        cookie_path = str(profile_registry.resolve_cookie_path(account.platform, profile.slug, account.account_name))
        profile_registry.update_account(account.id, cookie_path=cookie_path, db_path=_current_db_path())

    if not _cookie_path_is_allowed(Path(cookie_path)):
        return jsonify({"code": 400, "msg": "Invalid cookie path", "data": None}), 400

    from myUtils.cookie_storage import write_cookie
    write_cookie(Path(cookie_path), payload_bytes)

    profile_registry.update_account(account.id, status=1, db_path=_current_db_path())

    return jsonify({
        "code": 200,
        "msg": f"Imported {len(cookies)} cookies",
        "data": {"cookieCount": len(cookies)},
    }), 200


@accounts_bp.route("/accounts/validate-config", methods=["POST"])
def accounts_validate_config():
    db_path = _current_db_path()
    try:
        data = _read_json_body()
        profile_id = data.get("profileId")
        result = _validate_account_payload(
            data,
            db_path=db_path,
            profile_id=int(profile_id) if profile_id not in (None, "") else None,
            perform_live_checks=bool(data.get("performLiveChecks", False)),
        )
    except (ValueError, TypeError) as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "ok", "data": result.to_dict()}), 200


@accounts_bp.route("/accounts/<int:account_id>/check-connection", methods=["POST"])
def accounts_check_connection(account_id):
    db_path = _current_db_path()
    try:
        # Tenant isolation: 404 for accounts owned by another workspace.
        profile_registry.get_account(account_id, workspace_id=_workspace_scope(), db_path=db_path)
        updated = _run_account_connection_check(account_id=account_id, db_path=db_path)
    except LookupError:
        return jsonify({"code": 404, "msg": "Account not found", "data": None}), 404
    except Exception as exc:  # noqa: BLE001
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400

    return jsonify({"code": 200, "msg": "checked", "data": _account_payload(updated)}), 200


@accounts_bp.route("/accounts/<int:account_id>/refresh-token", methods=["POST"])
def accounts_refresh_token(account_id):
    db_path = _current_db_path()
    try:
        profile_registry.get_account(account_id, workspace_id=_workspace_scope(), db_path=db_path)
        updated = _run_account_token_refresh(account_id=account_id, db_path=db_path)
    except LookupError:
        return jsonify({"code": 404, "msg": "Account not found", "data": None}), 404
    except Exception as exc:  # noqa: BLE001
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400

    return jsonify({"code": 200, "msg": "refreshed", "data": _account_payload(updated)}), 200


@accounts_bp.route("/accounts/batch/check-connections", methods=["POST"])
def accounts_batch_check_connections():
    db_path = _current_db_path()
    data = request.get_json(silent=True) or {}
    raw_ids = data.get('accountIds') or []
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"code": 400, "msg": "accountIds must be a non-empty array", "data": None}), 400
    try:
        account_ids = [int(value) for value in raw_ids if value not in (None, '')]
    except (TypeError, ValueError):
        return jsonify({"code": 400, "msg": "accountIds must contain integers", "data": None}), 400
    result = _batch_account_operation(account_ids=account_ids, db_path=db_path, operation='check')
    return jsonify({"code": 200, "msg": "ok", "data": result}), 200


@accounts_bp.route("/accounts/batch/refresh-tokens", methods=["POST"])
def accounts_batch_refresh_tokens():
    db_path = _current_db_path()
    data = request.get_json(silent=True) or {}
    raw_ids = data.get('accountIds') or []
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"code": 400, "msg": "accountIds must be a non-empty array", "data": None}), 400
    try:
        account_ids = [int(value) for value in raw_ids if value not in (None, '')]
    except (TypeError, ValueError):
        return jsonify({"code": 400, "msg": "accountIds must contain integers", "data": None}), 400
    result = _batch_account_operation(account_ids=account_ids, db_path=db_path, operation='refresh')
    return jsonify({"code": 200, "msg": "ok", "data": result}), 200


@accounts_bp.route("/accounts/events", methods=["GET"])
def accounts_events_list():
    db_path = _current_db_path()
    raw_account_id = request.args.get('accountId')
    raw_profile_id = request.args.get('profileId')
    platform = str(request.args.get('platform') or '').strip().lower() or None
    limit = max(1, min(int(request.args.get('limit', 25) or 25), 200))
    account_id = int(raw_account_id) if raw_account_id not in (None, '') else None
    profile_id = int(raw_profile_id) if raw_profile_id not in (None, '') else None
    events = account_events.list_events(
        limit=limit,
        account_id=account_id,
        profile_id=profile_id,
        platform=platform,
        workspace_id=_workspace_scope(),
        db_path=db_path,
    )
    return jsonify({"code": 200, "msg": "ok", "data": [event.to_dict() for event in events]}), 200


@accounts_bp.route("/accounts/health-summary", methods=["GET"])
def accounts_health_summary():
    db_path = _current_db_path()
    accounts = profile_registry.list_accounts(db_path=db_path)
    refresh_platforms = {profile_registry.PLATFORM_TIKTOK, profile_registry.PLATFORM_YOUTUBE, profile_registry.PLATFORM_THREADS}
    check_platforms = {profile_registry.PLATFORM_FACEBOOK, profile_registry.PLATFORM_INSTAGRAM, profile_registry.PLATFORM_THREADS, profile_registry.PLATFORM_TELEGRAM, profile_registry.PLATFORM_DISCORD}

    from myUtils.publish_readiness import destination_readiness
    destination_states = {account.id: destination_readiness(account, db_path=db_path) for account in accounts}

    def _derive_state(account):
        readiness = destination_states[account.id]
        if readiness.get("ready") is True:
            return 'ready'
        config = dict(account.config or {})
        has_credential = bool(config.get('accessToken') or config.get('accessTokenEnv')
            or config.get('botTokenEnv') or config.get('webhookUrlEnv') or account.cookie_path)
        if has_credential or readiness.get('reasonCode') != 'configuration_required':
            return 'configured'
        return 'missing'

    now_utc = prepared_publishers._utc_now()
    summary = {
        'total': len(accounts),
        'ready': 0,
        'configured': 0,
        'missing': 0,
        'refreshable': 0,
        'checkable': 0,
        'byPlatform': {},
        'expirySummary': {
            'overdue': 0,
            'expiringWithin24h': 0,
            'expiringWithin7d': 0,
            'reconnectRequired': 0,
        },
        'expiringAccounts': [],
        'destinationReadiness': [dict(destination_states[account.id], accountId=account.id,
                                     profileId=account.profile_id) for account in accounts],
    }

    def _account_expiry_snapshot(account):
        config = dict(account.config or {})
        is_meta = account.platform in {profile_registry.PLATFORM_FACEBOOK, profile_registry.PLATFORM_INSTAGRAM}
        if is_meta and not config.get('metaUserAccessToken'):
            return None, False, False
        refreshable = account.platform in refresh_platforms or (is_meta and bool(config.get('metaUserAccessToken')))
        if not refreshable:
            return None, False, False
        expiry_raw = config.get('metaUserAccessTokenExpiresAt') if is_meta else config.get('accessTokenExpiresAt')
        if not expiry_raw:
            expiry_raw = config.get('accessTokenExpiresAt')
        expires_at = prepared_publishers._parse_iso_datetime(str(expiry_raw or ''))
        reconnect_required = bool(is_meta and expires_at is not None and expires_at <= now_utc)
        return expires_at, refreshable, reconnect_required

    for account in accounts:
        state = _derive_state(account)
        summary[state] += 1
        expires_at, is_refreshable, reconnect_required = _account_expiry_snapshot(account)
        if is_refreshable:
            summary['refreshable'] += 1
        if account.platform in check_platforms and not is_refreshable:
            summary['checkable'] += 1
        bucket = summary['byPlatform'].setdefault(account.platform, {'total': 0, 'ready': 0, 'configured': 0, 'missing': 0, 'overdue': 0, 'expiringWithin7d': 0})
        bucket['total'] += 1
        bucket[state] += 1
        if expires_at is not None:
            seconds_remaining = int((expires_at - now_utc).total_seconds())
            if seconds_remaining <= 0:
                summary['expirySummary']['overdue'] += 1
                bucket['overdue'] += 1
                if reconnect_required:
                    summary['expirySummary']['reconnectRequired'] += 1
            elif seconds_remaining <= 24 * 3600:
                summary['expirySummary']['expiringWithin24h'] += 1
                summary['expirySummary']['expiringWithin7d'] += 1
                bucket['expiringWithin7d'] += 1
            elif seconds_remaining <= 7 * 24 * 3600:
                summary['expirySummary']['expiringWithin7d'] += 1
                bucket['expiringWithin7d'] += 1
            if seconds_remaining <= 7 * 24 * 3600:
                summary['expiringAccounts'].append({
                    'accountId': account.id,
                    'profileId': account.profile_id,
                    'platform': account.platform,
                    'accountName': account.account_name,
                    'expiresAt': expires_at.isoformat(),
                    'secondsRemaining': seconds_remaining,
                    'requiresReconnect': reconnect_required,
                    'recommendedAction': 'reconnect' if reconnect_required else 'refresh',
                })

    recent_events = account_events.list_events(limit=10, workspace_id=_workspace_scope(), db_path=db_path)
    event_totals = {'total': len(recent_events), 'ok': 0, 'error': 0}
    for event in recent_events:
        if event.status == 'ok':
            event_totals['ok'] += 1
        elif event.status == 'error':
            event_totals['error'] += 1

    return jsonify({
        "code": 200,
        "msg": "ok",
        "data": {
            **summary,
            'recentEventTotals': event_totals,
            'expiringAccounts': sorted(summary['expiringAccounts'], key=lambda item: item['secondsRemaining'])[:10],
            'recentEvents': [event.to_dict() for event in recent_events],
        },
    }), 200


@accounts_bp.route("/accounts/maintenance/run", methods=["POST"])
def accounts_maintenance_run():
    db_path = _current_db_path()
    data = request.get_json(silent=True) or {}
    raw_account_ids = data.get('accountIds')
    raw_profile_id = data.get('profileId')
    dry_run = bool(data.get('dryRun', False))
    expiring_within_seconds = int(data.get('expiringWithinSeconds', 300) or 300)
    max_accounts = max(1, min(int(data.get('maxAccounts', 50) or 50), 500))
    platforms = data.get('platforms') if isinstance(data.get('platforms'), list) else None
    account_ids = None
    if isinstance(raw_account_ids, list):
        try:
            account_ids = [int(value) for value in raw_account_ids if value not in (None, '')]
        except (TypeError, ValueError):
            return jsonify({'code': 400, 'msg': 'accountIds must contain integers', 'data': None}), 400
    profile_id = int(raw_profile_id) if raw_profile_id not in (None, '') else None
    result = _run_refreshable_account_maintenance(
        db_path=db_path,
        dry_run=dry_run,
        expiring_within_seconds=expiring_within_seconds,
        max_accounts=max_accounts,
        profile_id=profile_id,
        account_ids=account_ids,
        platforms=platforms,
        mode='auto',
    )
    _maintenance_state()['lastResult'] = result
    _maintenance_state()['lastFinishedAt'] = datetime.now().isoformat(timespec='seconds')
    return jsonify({'code': 200, 'msg': 'ok', 'data': result}), 200


@accounts_bp.route("/accounts/maintenance/status", methods=["GET"])
def accounts_maintenance_status():
    return jsonify({'code': 200, 'msg': 'ok', 'data': dict(_maintenance_state())}), 200


@accounts_bp.route("/accounts/tiktok/refresh-stale", methods=["POST"])
def accounts_refresh_stale_tiktok_tokens():
    db_path = _current_db_path()
    data = request.get_json(silent=True) or {}
    raw_account_id = data.get('accountId')
    raw_profile_id = data.get('profileId')
    dry_run = bool(data.get('dryRun', False))
    expiring_within_seconds = int(data.get('expiringWithinSeconds', 300) or 300)
    max_accounts = max(1, min(int(data.get('maxAccounts', 50) or 50), 200))
    account_ids = [int(raw_account_id)] if raw_account_id not in (None, '') else None
    profile_id = int(raw_profile_id) if raw_profile_id not in (None, '') else None
    result = _run_refreshable_account_maintenance(
        db_path=db_path,
        dry_run=dry_run,
        expiring_within_seconds=expiring_within_seconds,
        max_accounts=max_accounts,
        profile_id=profile_id,
        account_ids=account_ids,
        platforms=[profile_registry.PLATFORM_TIKTOK],
        mode='auto',
    )
    return jsonify({'code': 200, 'msg': 'ok', 'data': result}), 200


@accounts_bp.route("/accounts/<int:account_id>", methods=["PATCH"])
def accounts_patch(account_id):
    try:
        data = _read_json_body()
        existing = profile_registry.get_account(
            account_id, workspace_id=_workspace_scope(), db_path=_current_db_path()
        )
        new_profile_id = data.get("profileId", existing.profile_id)
        # Merge config: start with existing, overlay with incoming fields.
        # Strip redaction sentinels first so a resubmitted masked secret keeps
        # the stored value instead of overwriting it.
        existing_config = dict(existing.config or {})
        incoming_config = data.get("config")
        if isinstance(incoming_config, dict):
            incoming_config = secret_redaction.strip_redaction_sentinels(incoming_config)
            # Client config is not evidence of provider validation/revocation.
            incoming_config = {key: value for key, value in incoming_config.items()
                               if not key.startswith('_') and key not in {
                                   'accessTokenExpiryMode', 'metaTokenExpiryMode',
                                   'accessTokenExpiresAtEpoch', 'metaTokenExpiresAtEpoch',
                                   'dataAccessExpiresAt', 'dataAccessExpiresAtEpoch',
                                   'metaUserDataAccessExpiresAt', 'metaUserDataAccessExpiresAtEpoch'}}
            existing_config.update(incoming_config)
        if new_profile_id != existing.profile_id:
            profile_registry.get_profile(int(new_profile_id), workspace_id=_workspace_scope(), db_path=_current_db_path())
        merged = {
            "platform": existing.platform,
            "authType": data.get("authType", existing.auth_type),
            "config": existing_config,
            "cookiePath": data.get("cookiePath", existing.cookie_path),
        }
        validation = _validate_account_payload(merged, db_path=_current_db_path(), profile_id=new_profile_id)
        if not validation.valid:
            raise ValueError("; ".join(validation.errors))
        resolved_auth_type = data.get("authType")
        account = profile_registry.update_account(
            account_id,
            profile_id=data.get('profileId'),
            account_name=data.get("accountName"),
            cookie_path=data.get("cookiePath"),
            auth_type=resolved_auth_type,
            config_patch=incoming_config if isinstance(incoming_config, dict) else None,
            enabled=data.get("enabled"),
            status=data.get("status"),
            nickname=data.get("nickname"),
            account_group=data.get("accountGroup"),
            workspace_id=_workspace_scope(),
            db_path=_current_db_path(),
        )
    except LookupError:
        return jsonify({"code": 404, "msg": "Account not found", "data": None}), 404
    except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
        return jsonify({"code": 400, "msg": str(exc), "data": None}), 400
    return jsonify({"code": 200, "msg": "updated", "data": _account_payload(account)}), 200


@accounts_bp.route("/api/accounts", methods=["GET"])
def api_accounts():
    """Return all accounts with cookie status and expiry, matching the
    redesigned frontend's expected shape. Workspace-scoped in enforced mode.

    Query params:
      * ``platform`` — exact platform slug
      * ``group`` — exact ``account_group`` (use the empty string to fetch
        only ungrouped accounts; the response includes ``accountGroup``
        so the frontend can re-bucket the rows)
      * ``q`` — case-insensitive substring matched against ``nickname`` or
        ``account_name``. Frontend filtering is local and fast, but this
        param lets the MCP server and any external consumer fetch a
        pre-narrowed list in one roundtrip.
    """
    db_path = _current_db_path()
    platform_filter = request.args.get("platform") or None
    # ``group=""`` is a real sentinel for "ungrouped" — collapse only when the
    # param is absent, not when it was passed empty.
    group_filter: str | None
    if "group" in request.args:
        group_filter = request.args.get("group") or ""
    else:
        group_filter = None
    search_filter = request.args.get("q") or None
    rows = profile_registry.list_accounts(
        workspace_id=_workspace_scope(),
        platform=platform_filter,
        account_group=group_filter,
        search=search_filter,
        db_path=db_path,
    )
    out = []
    for a, facts in account_connection.projections(rows, db_path):
        config = a.config or {}
        platform = a.platform or ""
        account_name = a.account_name or ""
        handle = ""
        if platform == "facebook":
            handle = config.get("facebookPageName") or ""
        elif platform == "instagram":
            handle = config.get("instagramUserName") or ""
        elif platform == "threads":
            handle = config.get("threadsUserName") or ""
        elif platform == "tiktok":
            handle = config.get("displayName") or config.get("openId") or ""
        elif platform == "youtube":
            handle = config.get("channelTitle") or ""
        elif platform == "twitter":
            handle = config.get("twitterUserName") or ""
        elif platform == "bluesky":
            handle = config.get("handle") or ""
        elif platform in ("telegram", "discord", "nw_sw_blog", "teaching_blog", "patreon"):
            handle = account_name or ""

        # Derive cookie status from expiry
        expiry_raw = ""
        is_meta = platform in ("facebook", "instagram")
        if is_meta:
            expiry_raw = config.get("metaUserAccessTokenExpiresAt") or config.get("accessTokenExpiresAt") or ""
        elif platform in ("tiktok", "youtube", "threads", "twitter"):
            expiry_raw = config.get("accessTokenExpiresAt") or ""

        auth_type = getattr(a, "auth_type", "") or "cookie"
        is_oauth = auth_type == "oauth"

        cookie_status = "valid"
        expires_human = "session"
        if expiry_raw:
            try:
                exp_dt = prepared_publishers._parse_iso_datetime(expiry_raw)
                if exp_dt:
                    left = (exp_dt - prepared_publishers._utc_now()).total_seconds()
                    if left <= 0:
                        cookie_status = "expired"
                        expires_human = "expired"
                    else:
                        # OAuth tokens have short lifetimes (1-2h) and auto-refresh.
                        # Only flag as "soon" when actually close to expiring (< 5 min).
                        # Cookie sessions last weeks, so keep the 24h warning window.
                        soon_threshold = 300 if is_oauth else 86400
                        if left <= soon_threshold:
                            cookie_status = "soon"
                        # Human-readable remaining time
                        if left < 3600:
                            expires_human = f"in {int(left // 60)} min"
                        elif left < 86400:
                            expires_human = f"in {int(left // 3600)} hours"
                        else:
                            d = int(left // 86400)
                            expires_human = f"in {d} days"
            except Exception:
                pass
        native = facts['nativeCredentials']
        if native is not None:
            cookie_status = {'reconnect_required': 'invalid', 'expired': 'expired', 'missing': 'missing',
                             'unknown': 'unknown', 'warning': 'unknown', 'expiring': 'soon', 'valid': 'valid'}.get(native['state'], 'unknown')
            # Keep legacy fields, without a fake ten-year or expired label for
            # unknown/revoked credentials. Separate page/user facts are below.
            if native['token']['mode'] == 'never':
                expires_human = 'never (provider-verified)'
            elif native['token']['mode'] == 'unknown':
                expires_human = 'unknown'

        # Extract avatar URL from config (stored by OAuth callbacks / token refreshes)
        avatar_url = config.get("avatarUrl") or config.get("avatar_url") or config.get("profileImageUrl") or ""

        out.append({
            "id": a.id,
            "platform": platform,
            "name": account_name,
            "nickname": getattr(a, "nickname", "") or "",
            "accountGroup": getattr(a, "account_group", "") or "",
            "handle": handle,
            "avatarUrl": avatar_url,
            # Surface the actual profile name + slug + id so the UI can render a
            # real "Profile: NW" chip and a working profile filter. Previously
            # the SQL didn't JOIN the profiles table, so this always fell back
            # to "default" — operators couldn't tell which profile owned the
            # account they were reconnecting.
            "profileId": a.profile_id,
            "profileName": getattr(a, "profile_name", "") or "",
            "profileSlug": getattr(a, "profile_slug", "") or "",
            "profile": getattr(a, "profile_name", "") or "",
            "authType": getattr(a, "auth_type", "") or "cookie",
            "authMode": config.get("authMode") or ("facebook_login" if platform == "instagram" and is_oauth else ""),
            "posts": 0,
            "cookieStatus": cookie_status,
            "expiresAt": expires_human,
            'enabled': bool(a.enabled),
            **facts,
        })
    return jsonify({"code": 200, "data": out, "msg": "ok"})


@accounts_bp.route("/api/accounts/profiles", methods=["GET"])
def api_account_profiles():
    """Return distinct profiles that own at least one account.

    Used by the Accounts tab UI to populate the profile filter dropdown with
    per-profile platform/account counts. Profiles that own zero accounts are
    omitted — they're not useful as a filter bucket.
    """
    db_path = _current_db_path()
    profiles = profile_registry.list_account_profiles(
        workspace_id=_workspace_scope(), db_path=db_path
    )
    return jsonify({"code": 200, "data": profiles, "msg": "ok"})


@accounts_bp.route("/api/accounts/groups", methods=["GET"])
def api_account_groups():
    """Return distinct account groups (workspace-scoped) for the group filter."""
    db_path = _current_db_path()
    groups = profile_registry.list_account_groups(
        workspace_id=_workspace_scope(), db_path=db_path
    )
    return jsonify({"code": 200, "data": groups, "msg": "ok"})


@accounts_bp.route("/api/accounts/health", methods=["GET"])
def api_accounts_health():
    """Per-platform readiness summary."""
    db_path = _current_db_path()
    rows = profile_registry.list_accounts(workspace_id=_workspace_scope(), db_path=db_path)
    agg = {}
    for a, facts in account_connection.projections(rows, db_path):
        h = agg.setdefault(a.platform, {"id": a.platform, "ready": 0, "total": 0})
        h["total"] += 1
        proof = facts['publishReadiness']
        if a.enabled and proof['ready'] and proof['evidenceFresh']:
            h["ready"] += 1
    for h in agg.values():
        h["pct"] = round(100 * h["ready"] / h["total"]) if h["total"] else 0
    return jsonify({"code": 200, "data": list(agg.values()), "msg": "ok"})


@accounts_bp.route("/api/accounts/<int:account_id>/check", methods=["POST"])
def api_account_check(account_id):
    """Check an account's connection / cookie validity."""
    try:
        account = profile_registry.get_account(
            account_id, workspace_id=_workspace_scope(), db_path=_current_db_path()
        )
    except LookupError:
        return jsonify({"code": 404, "msg": "Account not found", "data": None}), 404
    body = request.get_json(silent=True) or {}
    if isinstance(body, dict) and body.get('destination') is True:
        try:
            proof = account_connection.verify(account, _current_db_path())
        except Exception:
            return jsonify({'code': 422, 'msg': 'Publishing access could not be verified. Check the destination, permissions or retry later.', 'data': None}), 422
        return jsonify({'code': 200, 'msg': 'ok', 'data': {'accountId': account.id, 'publishReadiness': proof}}), 200
    try:
        result = _run_account_connection_check(account_id=account_id, db_path=_current_db_path())
        return jsonify({"code": 200, "data": {"ok": True, "message": "Connection valid"}, "msg": "ok"})
    except Exception as exc:
        return jsonify({"code": 400, "data": {"ok": False, "message": str(exc)}, "msg": str(exc)}), 400


@accounts_bp.route("/accounts/import-cookies", methods=["POST"])
def accounts_import_cookies():
    """Import cookies for a platform account (JSON or Netscape format).

    Creates the account in the database if it doesn't already exist,
    then writes the parsed cookies to the cookie store.
    """
    try:
        b = request.get_json(force=True) or {}
        platform = b.get("platform")
        account = b.get("account") or "imported"
        # Prefer profileId over the (free-text) profile name — that way the
        # operator picks the right row and we don't silently fall through to
        # the first profile in the list, which used to be "default".
        profile_id_input = b.get("profileId")
        profile_name = b.get("profile") or ""
        fmt = b.get("format", "json")
        payload = b.get("payload", "")
        if not platform:
            return jsonify({"code": 400, "msg": "platform is required", "data": None}), 400
        if not payload:
            return jsonify({"code": 400, "msg": "No cookie data provided", "data": None}), 400

        db_path = _current_db_path()

        # Find or create the account in the database
        existing = None
        workspace = _workspace_scope()
        try:
            all_accounts = profile_registry.list_accounts(workspace_id=workspace, db_path=db_path)
            for a in all_accounts:
                if a.platform == platform and a.account_name == account:
                    existing = a
                    break
        except Exception:
            pass

        # Resolve the target profile strictly inside this workspace. An
        # unknown profile is a client error, never a silent fallback to
        # profiles[0] or a hard-coded id.
        profiles = profile_registry.list_profiles(workspace_id=workspace, db_path=db_path)
        target_profile_id = None
        if isinstance(profile_id_input, int):
            target_profile_id = profile_id_input
        elif profile_name:
            for p in profiles:
                if p.name == profile_name or p.slug == profile_name:
                    target_profile_id = p.id
                    break
        if target_profile_id is None or not any(p.id == target_profile_id for p in profiles):
            return jsonify({"code": 400, "msg": "A valid profile in this workspace is required", "data": None}), 400

        if existing is None:
            try:
                existing = profile_registry.add_account(
                    profile_id=target_profile_id,
                    platform=platform,
                    account_name=account,
                    auth_type="cookie",
                    db_path=db_path,
                )
            except Exception as create_exc:
                logging.getLogger(__name__).warning("add_account failed (will retry lookup): %s", create_exc)
                # Account may have been created by a concurrent request
                all_accounts = profile_registry.list_accounts(db_path=db_path)
                for a in all_accounts:
                    if a.platform == platform and a.account_name == account:
                        existing = a
                        break

        if existing is None:
            logging.getLogger(__name__).error("accounts_import_cookies: could not create or find account platform=%s account=%s", platform, account)
            return jsonify({"code": 500, "msg": "Failed to create or find account", "data": None}), 500

        # If the existing account was created earlier under a different
        # profile, move it to the profile the operator actually picked here.
        if existing.profile_id != target_profile_id and target_profile_id:
            try:
                profile_registry.update_account(
                    existing.id, profile_id=target_profile_id, db_path=db_path
                )
            except Exception:
                pass

        # Use the (resolved) profile name as the cookie-file slug so each
        # profile gets its own cookie bucket — matches what the OAuth/manual
        # flows already do.
        resolved_profile = profile_name
        if not resolved_profile:
            for p in profiles:
                if p.id == target_profile_id:
                    resolved_profile = p.name
                    break
        if not resolved_profile:
            resolved_profile = "default"

        # Import cookies
        result = _import_cookies_for_account(platform, account, resolved_profile, fmt, payload, db_path=db_path)
        # Update account cookie_path and status
        safe_name = f"{resolved_profile}__{platform}__{account}".replace("/", "_")
        cookie_path = Path(BASE_DIR / "cookiesFile" / f"{safe_name}.cookie")
        profile_registry.update_account(
            existing.id,
            cookie_path=str(cookie_path),
            status=1,
            db_path=db_path,
        )
        result["accountId"] = existing.id
        return jsonify({"code": 200, "data": result, "msg": "ok"})
    except Exception as exc:
        import traceback
        logging.getLogger(__name__).error("Cookie import failed: %s\n%s", exc, traceback.format_exc())
        return jsonify({"code": 500, "msg": str(exc), "data": None}), 500
