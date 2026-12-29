"""Public connection facts. A linked credential is not a publishing grant."""
from __future__ import annotations

from myUtils import publish_readiness, token_state


_PUBLIC = ('provider', 'phase', 'ready', 'evidenceFresh', 'reasonCode', 'reason', 'checkedAt',
           'expiresAt', 'nextAttemptAt')


def projection(account, db_path):
    proof = publish_readiness.destination_readiness(account, db_path=db_path)
    public = {key: proof.get(key) for key in _PUBLIC}
    cfg = account.config or {}
    native = token_state.native_state(account) if account.auth_type == 'oauth' or account.platform in {
        'facebook', 'instagram', 'threads'} else None
    if native:
        # Do not mark a normal one-hour renewable grant as a seven-day warning.
        if account.platform in {'twitter', 'youtube', 'tiktok'} and native['state'] == 'expiring':
            expiry = token_state.parse_time(native['token']['expiresAt'])
            if expiry and (expiry - token_state.utc_now()).total_seconds() > 300:
                native['state'] = 'valid' if (cfg.get('_nativeCredentialState') == 'verified'
                                               and native['lastCheckedAt']) else 'unknown'
                native['reason'] = ('Native credentials validated at the last check' if native['state'] == 'valid'
                                    else 'Credentials saved; no recent identity check')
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
    elif linked:
        status = 'connected'
    elif (native or route).get('configured') or account.cookie_path:
        status = 'configured'
    else:
        status = 'missing'
    def stamp(key):
        value = token_state.parse_time(cfg.get(key))
        return value.isoformat() if value else None
    return {'connection': {'status': status, 'connectedAt': stamp('connectedAt'),
                           'lastRefreshAt': stamp('lastAutoRefreshAt') or stamp('accessTokenUpdatedAt'),
                           'nextRetryAt': stamp('_nextMaintenanceAttemptAt')},
            'nativeCredentials': native, 'publishingRoute': route, 'publishReadiness': public}


def verify(account, db_path):
    """Use the same non-publishing provider checks as worker preparation."""
    from myUtils import backup_preparation, preparation_context, profiles
    if not account.enabled:
        raise ValueError('Account is disabled')
    settings = profiles.get_profile(account.profile_id, db_path=db_path).settings
    provider = str((account.config or {}).get('publishingProvider') or 'direct').lower()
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
