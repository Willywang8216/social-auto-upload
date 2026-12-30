"""Account-level single flight and short-lived OAuth grant maintenance."""
from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path

from myUtils import prepared_publishers as publishers, tiktok_auth, token_state
from myUtils.token_maintenance import identity_error


@contextlib.contextmanager
def grant_lock(account_id, db_path):
    """Never hold a SQLite transaction across provider I/O. A crashed worker
    releases the OS lock automatically. Keep the empty inode for future users.
    """
    db = Path(db_path).resolve()
    # In the deployed layout both roles mount the same logs/ and db/.
    # A new file beside db/database.db dirties the *previous* release tree
    # during paused verification. Never relax the deployer's clean-tree gate.
    directory = db.parent
    if directory.name == 'db':
        directory = directory.parent / 'logs' / 'oauth-locks'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.resolve() != directory:
            raise ValueError('OAuth lock directory must not be aliased')
    path = directory / f'.{db.name}.renew-{int(account_id)}.lock'
    if path.is_symlink():
        raise ValueError('Invalid OAuth lock path')
    with path.open('a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            yield False
            return
        yield True


@contextlib.contextmanager
def account_flight(account, db_path):
    with grant_lock(account.id, db_path) as acquired:
        if not acquired or account.platform != 'twitter':
            yield acquired
            return
        lock = publishers.twitter_refresh_lock(account.id)
        if not lock.acquire(blocking=False):
            yield False
            return
        try:
            yield True
        finally:
            lock.release()


def _duration(payload, key):
    try:
        if not isinstance(payload.get(key), bool) and int(payload[key]) > 0:
            return publishers._token_expiry_from_payload(payload, key)
    except (KeyError, ValueError, TypeError, OverflowError):
        pass
    return ''


def _grant(config, payload, rotation):
    """Remember an issued replacement even if the later profile read times out."""
    now = token_state.iso_now()
    replacement = payload.get('refresh_token')
    if isinstance(replacement, str) and replacement.strip() and replacement.strip() != config.get('refreshToken'):
        rotation.update(refreshToken=replacement.strip(), refreshTokenUpdatedAt=now,
                        refreshTokenExpiresAt=_duration(payload, 'refresh_token_expires_in')
                        or _duration(payload, 'refresh_expires_in'))
    access = payload.get('access_token')
    if not isinstance(access, str) or not access.strip():
        raise token_state.CredentialError('Token endpoint returned no access credential', kind='transient')
    expiry = _duration(payload, 'expires_in')
    patch = dict(rotation, accessToken=access.strip(), accessTokenUpdatedAt=now,
                 lastAutoRefreshAt=now, accessTokenExpiresAt=expiry,
                 accessTokenExpiryMode='expiring' if expiry else 'unknown',
                 accessTokenExpiresAtEpoch=int(token_state.parse_time(expiry).timestamp()) if expiry else None)
    refresh_expiry = _duration(payload, 'refresh_token_expires_in') or _duration(payload, 'refresh_expires_in')
    if refresh_expiry:
        patch['refreshTokenExpiresAt'] = refresh_expiry
    for source, target in (('scope', 'scope'), ('token_type', 'tokenType')):
        if payload.get(source):
            patch[target] = payload[source]
    return patch


def maintain_tiktok(config, rotation, *, session=None):
    payload = tiktok_auth.refresh_access_token(refresh_token=config['refreshToken'].strip(), session=session)
    expected = str(config.get('openId') or '').strip()
    issued = str(payload.get('open_id') or '').strip()
    if expected and issued and issued != expected:
        raise identity_error('TikTok grant returned a different identity')
    patch = _grant(config, payload, rotation)
    profile = tiktok_auth.fetch_user_info(access_token=patch['accessToken'], session=session)
    user = profile.get('data', {}).get('user', {})
    verified = str(user.get('open_id') or '').strip()
    if not user or not (verified or issued):
        raise token_state.CredentialError('TikTok profile has no verified identity', kind='transient')
    if verified and ((expected and expected != verified) or (issued and issued != verified)):
        raise identity_error('TikTok profile returned a different identity')
    patch['openId'] = verified or issued
    for source, target in (('display_name', 'displayName'), ('avatar_url', 'avatarUrl')):
        if user.get(source):
            patch[target] = user[source]
    return patch


def maintain_twitter(config, rotation):
    # Caller holds publishers.twitter_refresh_lock through persistence. Use the
    # raw grant here so a response missing expires_in cannot inherit old expiry.
    result = publishers.refresh_twitter_access_token(config)
    patch = _grant(config, result, rotation)
    metadata = publishers._apply_twitter_token_payload({}, {'me': result.get('me')})
    expected = str(config.get('twitterUserId') or '').strip()
    if not metadata.get('twitterUserId'):
        raise token_state.CredentialError('X profile check incomplete; retry scheduled', kind='transient')
    if expected and metadata['twitterUserId'] != expected:
        raise identity_error('X profile returned a different identity')
    return {**metadata, **patch}


def maintain_youtube(config, rotation):
    expected = str(config.get('channelId') or '').strip()
    if not expected:
        raise token_state.provider_error('configuration_missing')
    # Record any rotation *before* the separate channel read can fail.
    result = publishers.refresh_youtube_access_token(config, on_grant=lambda grant: _grant(config, grant, rotation))
    patch = _grant(config, result, rotation)
    channels = (result.get('channel') or {}).get('items')
    if not isinstance(channels, list) or not channels or any(not item.get('id') for item in channels):
        raise token_state.CredentialError('YouTube returned no verifiable channel', kind='transient')
    if len(channels) != 1 or channels[0]['id'] != expected:
        raise identity_error('YouTube authorization returned a different channel')
    snippet = channels[0].get('snippet') or {}
    if snippet.get('title'):
        patch['channelTitle'] = snippet['title']
    avatar = ((snippet.get('thumbnails') or {}).get('default') or {}).get('url')
    if avatar:
        patch['avatarUrl'] = avatar
    return patch


def maintain_short(platform, config, rotation, *, mode='auto', session=None):
    refresh = str(publishers._config_value(config, 'refreshToken') or '').strip()
    if not refresh:
        raise token_state.provider_error('configuration_missing')
    resolved = {**config, 'refreshToken': refresh}
    if platform == 'tiktok':
        patch = maintain_tiktok(resolved, rotation, session=session)
    elif platform == 'youtube':
        patch = maintain_youtube(resolved, rotation)
    elif platform == 'twitter':
        patch = maintain_twitter(resolved, rotation)
    else:
        raise ValueError('Unsupported refresh platform')
    if mode != 'auto':
        patch['lastManualRefreshAt'] = patch.pop('lastAutoRefreshAt')
    return patch


def renew_for_publish(snapshot, db_path, *, session):
    """TikTok pre-submit rotation. Never cross a reconnect or submit on uncertainty."""
    from myUtils import profiles
    with account_flight(snapshot, db_path) as acquired:
        if not acquired:
            raise publishers.PreparedPublishError('TikTok renewal in progress; retry shortly', retryable=True)
        account = profiles.get_account(snapshot.id, db_path=db_path)
        cfg = account.config or {}
        if (not account.enabled or account.platform != 'tiktok' or cfg.get('_needsReconnect')
                or token_state.fingerprint(account) != token_state.fingerprint(snapshot)):
            raise publishers.PreparedPublishError('TikTok credentials changed; recheck before publishing', retryable=False)
        retry = token_state.parse_time(cfg.get('_nextMaintenanceAttemptAt'))
        if retry and retry > token_state.utc_now():
            raise publishers.PreparedPublishError('TikTok renewal is cooling down', retryable=True)
        rotation = {}
        try:
            patch = maintain_short('tiktok', cfg, rotation, session=session)
            saved = token_state.require_saved(token_state.commit_validation(account, patch, db_path=db_path))
        except Exception as exc:
            token_state.commit_failure(account, exc, db_path=db_path, rotation=rotation, backoff_base=120)
            raise publishers.PreparedPublishError(token_state.safe_error(exc),
                retryable=not token_state.classify_failure(exc)['terminal']) from None
        snapshot.config = dict(saved.config)
        return dict(saved.config)


def exchange_login(account, flow, code):
    """Exchange the claimed code and verify the exact owner before persistence."""
    from myUtils import x_auth, youtube_auth
    cfg = account.config or {}
    provider = account.platform
    args = dict(code=code, redirect_uri=flow.redirect_uri)
    if provider == 'youtube':
        grant = youtube_auth.exchange_code_for_token(**args,
            client_id_env=cfg.get('clientIdEnv') or youtube_auth.CLIENT_ID_ENV,
            client_secret_env=cfg.get('clientSecretEnv') or youtube_auth.CLIENT_SECRET_ENV)
    elif provider == 'twitter':
        grant = x_auth.exchange_code_for_token(**args, code_verifier=flow.code_verifier)
    elif provider == 'tiktok':
        grant = tiktok_auth.exchange_code_for_token(**args)
    else:
        raise ValueError('Unexpected OAuth provider')
    patch = _grant(cfg, grant, {})
    patch.pop('lastAutoRefreshAt')
    patch['connectedAt'] = token_state.iso_now()
    token = patch['accessToken']
    if provider == 'youtube':
        items = youtube_auth.fetch_my_channels(access_token=token).get('items') or []
        if len(items) != 1:
            raise identity_error('Choose exactly one YouTube channel')
        key, identity = 'channelId', items[0].get('id')
        snippet = items[0].get('snippet') or {}
        patch['channelTitle'] = snippet.get('title') or cfg.get('channelTitle', '')
        avatar = ((snippet.get('thumbnails') or {}).get('default') or {}).get('url')
        if avatar:
            patch['avatarUrl'] = avatar
        if not (patch.get('refreshToken') or publishers._config_value(cfg, 'refreshToken')):
            raise ValueError('Offline access is required')
    elif provider == 'twitter':
        if 'offline.access' in flow.scopes and not str(grant.get('refresh_token') or '').strip():
            raise ValueError('X did not issue offline access')
        me = x_auth.fetch_user_info(access_token=token)
        patch.update(publishers._apply_twitter_token_payload({}, {'me': me}))
        patch['twitterAuthType'] = 'api'
        key, identity = 'twitterUserId', patch.get('twitterUserId')
    else:
        info = tiktok_auth.fetch_user_info(access_token=token)
        user = (info.get('data') or {}).get('user') or {}
        issued = str(grant.get('open_id') or '').strip()
        verified = str(user.get('open_id') or '').strip()
        if not user or (issued and verified and issued != verified):
            raise identity_error('TikTok response did not verify the granted account')
        key, identity = 'openId', verified or issued
        patch.update(displayName=user.get('display_name') or '', avatarUrl=user.get('avatar_url') or '')
    identity = str(identity or '').strip()
    if not identity or (cfg.get(key) and str(cfg[key]).strip() != identity):
        raise identity_error('Authorization returned a different or missing account identity')
    patch[key] = identity
    return token_state.credential_changes(cfg, patch)
