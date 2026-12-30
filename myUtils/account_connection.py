"""Public connection facts. A linked credential is not a publishing grant."""
from __future__ import annotations

from myUtils import publish_readiness, token_state


_PUBLIC = ('provider', 'phase', 'ready', 'evidenceFresh', 'reasonCode', 'reason', 'checkedAt',
           'expiresAt', 'nextAttemptAt')


def display_native(account):
    """Operator advice only. The admission path still blocks expired credentials."""
    native = token_state.native_state(account)
    cfg = account.config or {}
    if account.platform not in ('twitter', 'youtube', 'tiktok'):
        return native
    now = token_state.utc_now()
    access = token_state.parse_time(native['token']['expiresAt'])
    data = token_state.parse_time(native['token']['dataAccessExpiresAt'])
    refresh = token_state.parse_time(cfg.get('refreshTokenExpiresAt'))
    if (not account.enabled or not (cfg.get('refreshToken') or cfg.get('refreshTokenEnv'))
            or (refresh and refresh <= now) or (data and data <= now)
            or native['state'] in ('reconnect_required', 'configuration_required')
            or (account.platform == 'tiktok' and str(cfg.get('publishingProvider')).lower() == 'sociamonials')):
        return native
    if native['state'] == 'expired' and access and access <= now:
        native.update(reconnectRequired=False,
                      reason='Access token expired. Waiting for renewal; publishing is not confirmed.')
    elif (native['state'] == 'expiring' and access and (access - now).total_seconds() > 300
          and all(not deadline or (deadline - now).total_seconds() > 172800 for deadline in (refresh, data))):
        checked = token_state.parse_time(native['lastCheckedAt'])
        if cfg.get('_nativeCredentialState') == 'verified' and checked and checked <= now:
            native.update(state='valid', reason='Native credentials validated at the last check')
        else:
            native.update(state='unknown', reason='Credentials saved; no recent identity check')
    return native


def projections(accounts, db_path):
    accounts = list(accounts)
    proofs = publish_readiness.destination_batch(accounts, db_path=db_path)
    return [(account, _facts(account, proof)) for account, proof in zip(accounts, proofs, strict=True)]


def projection(account, db_path):
    return _facts(account, publish_readiness.destination_readiness(account, db_path=db_path))


def _facts(account, proof):
    public = {key: proof.get(key) for key in _PUBLIC}
    cfg = account.config or {}
    native = display_native(account) if account.auth_type == 'oauth' or account.platform in {
        'facebook', 'instagram', 'threads'} else None
    if native:
        route = token_state.publishing_route(account, native)
    else:
        route = {'provider': proof.get('provider'), 'enabled': bool(account.enabled),
                 'configured': bool((proof.get('nativeHealth') or {}).get('configured'))}
    connected_at = token_state.parse_time(cfg.get('connectedAt'))
    if native:
        linked = native['configured'] and (connected_at is not None or native['state'] == 'valid'
                                            or cfg.get('_nativeCredentialState') in ('ok', 'verified'))
    else:
        linked = bool(account.status == 1 and (account.cookie_path or cfg))
    reconnect = bool(native and native['reconnectRequired'])
    if not account.enabled:
        status = 'disabled'
    elif reconnect:
        status = 'reconnect_required'
    elif native and native['state'] == 'expired':
        status = 'renewal_pending'
    elif linked:
        status = 'connected'
    elif (native or route).get('configured') or account.cookie_path:
        status = 'configured'
    else:
        status = 'missing'
    def stamp(key):
        value = token_state.parse_time(cfg.get(key))
        return value.isoformat() if value else None
    last = token_state.latest_refresh(cfg)
    retry = token_state.parse_time(cfg.get('_nextMaintenanceAttemptAt'))
    retryable = (account.enabled and native and not reconnect and retry and retry > token_state.utc_now()
                 and not (account.platform == 'tiktok' and route.get('provider') == 'sociamonials'))
    return {'connection': {'status': status, 'connectedAt': stamp('connectedAt'),
                           'lastRefreshAt': last.isoformat() if last else None,
                           'tokenUpdatedAt': stamp('accessTokenUpdatedAt'),
                           'refreshExpiresAt': stamp('refreshTokenExpiresAt'),
                           'nextRetryAt': retry.isoformat() if retryable else None},
            'nativeCredentials': native, 'publishingRoute': route, 'publishReadiness': public}


def verify(account, db_path):
    """Use the same non-publishing provider checks as worker preparation."""
    from myUtils import backup_preparation, preparation_context, profiles
    if not account.enabled:
        raise ValueError('Account is disabled')
    settings = profiles.get_profile(account.profile_id, db_path=db_path).settings
    provider = str((account.config or {}).get('publishingProvider') or 'direct').strip().lower()
    publish_readiness.begin_destination_recheck(account, settings, db_path=db_path)
    if provider == 'sociamonials':
        backup_preparation.resolve_constraints(platform=account.platform, account=account,
                                               settings=settings, db_path=db_path)
    elif provider == 'direct':
        preparation_context.verify_native_destination(account, settings=settings, db_path=db_path)
    else:
        raise ValueError('Unknown destination')
    proof = projection(account, db_path)['publishReadiness']
    if not (proof['ready'] and proof['evidenceFresh']):
        raise ValueError('Destination remains unverified')
    return proof
