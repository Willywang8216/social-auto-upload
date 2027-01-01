"""Synthetic-only auth regressions: no provider/network/config/runtime DB access."""
from __future__ import annotations

import asyncio
import base64
import json
import multiprocessing
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from myUtils import meta_auth, threads_auth, profiles, token_state, token_maintenance, oauth_state
from myUtils import instagram_login_auth as ig_auth
from myUtils.worker import PublishWorker


@pytest.fixture
def auth_db(tmp_path, monkeypatch):
    from db.createTable import bootstrap
    import sau_backend as backend
    from myUtils.security import SecurityPolicy
    db = tmp_path / 'auth.db'
    bootstrap(db)
    monkeypatch.setenv('SAU_DB_PATH', str(db))
    monkeypatch.setenv('SAU_CONFIG_ENCRYPTION_KEY', base64.b64encode(b'A' * 32).decode())
    monkeypatch.setattr(backend, '_current_db_path', lambda: db)
    monkeypatch.setitem(backend.app.config, 'SAU_APP_CONFIG', None)
    monkeypatch.setitem(backend.app.config, 'SECURITY_POLICY', SecurityPolicy(tokens=frozenset(), cors_origins=()))
    monkeypatch.setitem(backend.app.config, 'TESTING', True)
    profile = profiles.create_profile('Auth synthetic', db_path=db)
    return SimpleNamespace(db=db, backend=backend, client=backend.app.test_client(), profile=profile)


def add(env, platform='threads', config=None, **kwargs):
    return profiles.add_account(env.profile.id, platform, kwargs.pop('name', platform), auth_type='oauth',
                                config=config or {}, db_path=env.db, **kwargs)


def stored(env, account):
    return profiles.get_account(account.id, db_path=env.db)


def future(days=60):
    return (token_state.utc_now() + timedelta(days=days)).isoformat(timespec='seconds')


def flags():
    return {key: True if key == '_needsReconnect' else 5 if 'Failures' in key else 'old' for key in token_state.FAILURE_KEYS}


def mock_meta(monkeypatch, pages):
    monkeypatch.setattr(meta_auth, 'build_authorize_url_from_env', lambda **kw: 'https://www.facebook.com/dialog/oauth')
    monkeypatch.setattr(meta_auth, 'exchange_code_for_token', lambda **kw: {'access_token': 'oauth-short', 'expires_in': 3600})
    monkeypatch.setattr(meta_auth, 'exchange_for_long_lived_token', lambda **kw: {'access_token': 'oauth-long', 'expires_in': 5184000})
    monkeypatch.setattr(meta_auth, 'debug_token_info', lambda **kw: {'is_valid': True, 'expires_at': 0})
    monkeypatch.setattr(meta_auth, 'fetch_managed_pages', lambda **kw: {'data': pages})


def mock_threads(monkeypatch, identity='thread-1'):
    monkeypatch.setattr(threads_auth, 'build_authorize_url_from_env', lambda **kw: 'https://threads.net/oauth/authorize')
    monkeypatch.setattr(threads_auth, 'exchange_code_for_token', lambda **kw: {'access_token': 'threads-short', 'user_id': identity})
    monkeypatch.setattr(threads_auth, 'exchange_for_long_lived_token', lambda **kw: {'access_token': 'threads-long', 'expires_in': 5184000})
    monkeypatch.setattr(threads_auth, 'refresh_long_lived_token', lambda **kw: {'access_token': 'threads-refreshed', 'expires_in': 5184000})
    monkeypatch.setattr(threads_auth, 'fetch_me', lambda **kw: {'id': identity, 'username': 'same-brand'})


def start(env, account):
    provider = 'meta' if account.platform in {'facebook', 'instagram'} else 'threads'
    response = env.client.post(f'/oauth/{provider}/start', json={'accountId': account.id, 'profileId': account.profile_id})
    assert response.status_code == 200, response.get_json()
    return response.get_json()['data']['state']


def page(page_id, ig_id=None):
    result = {'id': page_id, 'name': 'Synthetic ' + page_id, 'access_token': 'page-secret-' + page_id}
    if ig_id:
        result['instagram_business_account'] = {'id': ig_id, 'username': 'synthetic_' + ig_id}
    return result


def mock_instagram_exchange(monkeypatch, identity='ig-direct'):
    monkeypatch.setenv(ig_auth.CLIENT_ID_ENV, 'ig-app')
    monkeypatch.setenv(ig_auth.CLIENT_SECRET_ENV, 'ig-app-secret')
    monkeypatch.setattr(ig_auth, 'exchange_code', Mock(return_value={'access_token': 'ig-short-secret'}))
    monkeypatch.setattr(ig_auth, 'exchange_long_lived', Mock(return_value={
        'access_token': 'ig-long-secret', 'expires_in': 5184000}))
    monkeypatch.setattr(ig_auth, 'fetch_me', Mock(return_value={
        'user_id': identity, 'username': 'direct_user', 'account_type': 'BUSINESS',
        'followers_count': 0, 'media_count': 12}))
    monkeypatch.setattr(meta_auth, 'exchange_code_for_token', Mock(side_effect=AssertionError('wrong OAuth route')))


def start_instagram(env, account, username='@Direct_User'):
    response = env.client.post('/oauth/meta/start', json={
        'accountId': account.id, 'profileId': account.profile_id, 'authMode': 'instagram_login',
        'expectedInstagramUsername': username})
    assert response.status_code == 200
    return response.get_json()['data']['state']


@pytest.mark.parametrize('old_config', [{}, {
    'accessToken': 'page-token', 'metaUserAccessToken': 'fb-user-token',
    'pageId': 'old-page', 'igUserId': 'old-facebook-ig', 'metaUserDataAccessExpiresAt': '2001-01-01',
    'dataAccessExpiresAt': '2001-01-01', 'connectedAt': '2001-01-01',
}])
def test_instagram_login_callback_persists_verified_credential(auth_db, monkeypatch, old_config):
    mock_instagram_exchange(monkeypatch)
    unrelated = add(auth_db, 'facebook', config={'accessToken': 'unrelated-token', 'pageId': 'another-page'})
    account = add(auth_db, 'instagram', config=old_config)
    state = start_instagram(auth_db, account)
    response = auth_db.client.get('/oauth/meta/callback', query_string={'state': state, 'code': 'synthetic'})
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'no-store'
    html = response.get_data(as_text=True)
    assert "type: 'sau:meta-oauth', ok: true" in html
    assert 'ig-long-secret' not in html and 'ig-short-secret' not in html
    ig_auth.fetch_me.assert_called_once_with(access_token='ig-long-secret')
    updated = stored(auth_db, account)
    cfg = updated.config
    assert updated.auth_type == 'oauth'
    assert cfg['authMode'] == cfg['credentialSource'] == 'instagram_login'
    assert cfg['igUserId'] == 'ig-direct' and cfg['instagramUserName'] == 'direct_user'
    assert cfg['accessToken'] == 'ig-long-secret'
    assert cfg['instagramAccountType'] == 'BUSINESS' and cfg['followersCount'] == 0 and cfg['mediaCount'] == 12
    assert token_state.native_state(updated)['state'] == 'valid'
    assert not any(cfg.get(key) for key in ('pageId', 'metaUserAccessToken', 'metaUserDataAccessExpiresAt', 'dataAccessExpiresAt'))
    assert stored(auth_db, unrelated).config == unrelated.config
    with sqlite3.connect(auth_db.db) as conn:
        assert conn.execute('SELECT status FROM meta_oauth_requests WHERE state_token=?', (state,)).fetchone()[0] == 'completed'
        raw_cfg = conn.execute('SELECT config_json FROM accounts WHERE id=?', (account.id,)).fetchone()[0]
        assert 'ig-long-secret' not in raw_cfg


def test_instagram_login_reauth_wrong_identity_never_overwrites(auth_db, monkeypatch):
    mock_instagram_exchange(monkeypatch, 'wrong-ig-id')
    account = add(auth_db, 'instagram', config={
        'authMode': 'instagram_login', 'accessToken': 'original-credential', 'igUserId': 'original-ig-id'})
    state = start_instagram(auth_db, account)
    response = auth_db.client.get('/oauth/meta/callback', query_string={'state': state, 'code': 'synthetic'})
    assert response.status_code == 400
    assert stored(auth_db, account).config == account.config


def test_instagram_login_rejects_other_browser_account_on_source_switch(auth_db, monkeypatch):
    mock_instagram_exchange(monkeypatch)
    account = add(auth_db, 'instagram', config={
        'accessToken': 'original-page-token', 'pageId': 'page-1', 'igUserId': 'facebook-ig-1'})
    state = start_instagram(auth_db, account, 'intended_user')
    response = auth_db.client.get('/oauth/meta/callback', query_string={
        'state': state, 'code': 'synthetic', 'expectedInstagramUsername': 'direct_user'})
    assert response.status_code == 400
    assert 'different username' in response.get_data(as_text=True)
    assert stored(auth_db, account).config == account.config
    with sqlite3.connect(auth_db.db) as conn:
        assert conn.execute('SELECT status FROM meta_oauth_requests WHERE state_token=?', (state,)).fetchone()[0] == 'error'


@pytest.mark.parametrize('username', [None, '', 'https://instagram.com/direct_user', 'direct_user@example.invalid'])
def test_instagram_login_invalid_expected_username_never_starts(auth_db, username):
    account = add(auth_db, 'instagram')
    response = auth_db.client.post('/oauth/meta/start', json={
        'accountId': account.id, 'profileId': account.profile_id, 'authMode': 'instagram_login',
        'expectedInstagramUsername': username})
    assert response.status_code == 400
    assert 'Instagram username' in response.get_json()['msg']
    with sqlite3.connect(auth_db.db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM meta_oauth_requests WHERE account_id=?', (account.id,)).fetchone()[0] == 0


@pytest.mark.parametrize('status,code,reconnect', [(400, 190, True), (429, 4, False)])
def test_instagram_login_health_classifies_provider_response(auth_db, monkeypatch, status, code, reconnect):
    provider = Mock()
    provider.get.return_value = Mock(status_code=status, json=Mock(return_value={
        'error': {'code': code, 'message': 'provider says do not expose TEST-SECRET-BODY'}}))
    monkeypatch.setattr(ig_auth, '_get_session', lambda session=None: provider)
    account = add(auth_db, 'instagram', config={
        'authMode': 'instagram_login', 'accessToken': 'ig-health-credential',
        'igUserId': 'ig-direct', 'accessTokenExpiresAt': future()})
    response = auth_db.client.post(f'/accounts/{account.id}/check-connection')
    assert response.status_code != 200
    assert 'TEST-SECRET-BODY' not in response.get_data(as_text=True)
    assert [call.args[0] for call in provider.get.call_args_list] == [ig_auth.ME_URL]
    cfg = stored(auth_db, account).config
    assert bool(cfg.get('_needsReconnect')) == reconnect
    assert cfg['_nativeCredentialState'] == ('reconnect_required' if reconnect else 'warning')
    assert cfg['accessToken'] == 'ig-health-credential' and cfg['igUserId'] == 'ig-direct'


def test_instagram_login_worker_refresh_persists_exact_identity(auth_db, monkeypatch):
    account = add(auth_db, 'instagram', config={
        'authMode': 'instagram_login', 'accessToken': 'before-refresh',
        'igUserId': 'ig-direct', 'accessTokenExpiresAt': future(1)})
    assert token_maintenance.meta_maintenance_due(account.config)
    refresh = Mock(return_value={'access_token': 'after-refresh', 'expires_in': 5184000})
    me = Mock(return_value={'user_id': 'ig-direct'})
    monkeypatch.setattr(ig_auth, 'refresh_long_lived', refresh)
    monkeypatch.setattr(ig_auth, 'fetch_me', me)
    PublishWorker(lambda *a: None, db_path=auth_db.db)._refresh_account(account)
    refresh.assert_called_once_with(access_token='before-refresh', session=None)
    me.assert_called_once_with(access_token='after-refresh', session=None)
    cfg = stored(auth_db, account).config
    assert cfg['accessToken'] == 'after-refresh' and cfg['lastAutoRefreshAt']
    assert cfg['igUserId'] == 'ig-direct' and cfg['_nativeCredentialState'] == 'verified'
    assert not token_maintenance.meta_maintenance_due(cfg)


@pytest.mark.parametrize('flow', ['oauth', 'manual', 'worker'])
def test_threads_success_clears_all_failure_state_without_enabling(auth_db, monkeypatch, flow):
    mock_threads(monkeypatch)
    account = add(auth_db, config={'accessToken': 'old', 'threadUserId': 'thread-1', **flags()}, enabled=False)
    if flow == 'oauth':
        state = start(auth_db, account)
        response = auth_db.client.get(f'/oauth/threads/callback?state={state}&code=synthetic')
        assert response.status_code == 200
        assert 'threads-long' not in response.get_data(as_text=True)
    elif flow == 'manual':
        response = auth_db.client.post(f'/accounts/{account.id}/refresh-token')
        assert response.status_code == 200, response.get_json()
    else:
        PublishWorker(lambda *a: None, db_path=auth_db.db)._refresh_account(account)
    updated = stored(auth_db, account)
    assert not updated.enabled
    assert all(key not in updated.config for key in token_state.FAILURE_KEYS)
    assert updated.config['_credentialRevision'] == 1
    assert updated.config['_nativeCredentialState'] == 'verified'
    assert updated.config['_lastTokenSelfCheckAt']


@pytest.mark.parametrize('platform,selected', [('facebook', 'p2'), ('instagram', 'i2')])
def test_picker_saves_server_candidates_once_and_never_exposes_tokens(auth_db, monkeypatch, platform, selected):
    pages = [page('p1', 'i1'), page('p2', 'i2')]
    mock_meta(monkeypatch, pages)
    account = add(auth_db, platform)
    state = start(auth_db, account)
    response = auth_db.client.get(f'/oauth/meta/callback?state={state}&code=synthetic')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'sau:meta-oauth-selection' in html
    assert 'ok:true' not in html
    for secret in ['oauth-short', 'oauth-long', 'page-secret-p1', 'page-secret-p2', 'TOKEN_DATA']:
        assert secret not in html
    assert not stored(auth_db, account).config.get('accessToken')
    with sqlite3.connect(auth_db.db) as conn:
        raw = conn.execute('SELECT result_json FROM meta_oauth_requests WHERE state_token = ?', (state,)).fetchone()[0]
    assert 'oauth-long' not in raw and 'page-secret-p2' not in raw
    pending = auth_db.backend.meta_review.get_oauth_request(state, db_path=auth_db.db)
    public = auth_db.backend._oauth_request_to_status(pending)
    assert 'candidates' not in public and 'binding' not in public and 'userAccessToken' not in public
    response = auth_db.client.post('/oauth/meta/select', json={'state': state, 'selectedId': selected})
    assert response.status_code == 200, response.get_json()
    result = response.get_json()['data']
    assert result['accountId'] == account.id and result['status'] == 'ok'
    updated = stored(auth_db, account)
    assert updated.config['pageId'] == 'p2'
    assert updated.config['accessToken'] == 'page-secret-p2'
    if platform == 'instagram':
        assert updated.config['igUserId'] == 'i2'
    assert 'page-secret' not in json.dumps(result)
    revision = updated.config['_credentialRevision']
    assert auth_db.client.post('/oauth/meta/select', json={'state': state, 'selectedId': selected}).status_code == 409
    assert auth_db.client.get(f'/oauth/meta/callback?state={state}&code=synthetic').status_code == 400
    assert stored(auth_db, account).config['_credentialRevision'] == revision
    with sqlite3.connect(auth_db.db) as conn:
        final = conn.execute('SELECT result_json FROM meta_oauth_requests WHERE state_token = ?', (state,)).fetchone()[0]
    assert 'candidates' not in final and 'sau:enc:' not in final


def test_picker_rejects_browser_tokens_unverified_id_wrong_scope_and_auth(auth_db, monkeypatch):
    from myUtils.security import SecurityPolicy
    mock_meta(monkeypatch, [page('p1'), page('p2')])
    account = add(auth_db, 'facebook')
    state = start(auth_db, account)
    auth_db.client.get(f'/oauth/meta/callback?state={state}&code=synthetic')
    body = {'state': state, 'selectedId': 'p1'}
    assert auth_db.client.post('/oauth/meta/select', json={**body, 'accessToken': 'browser-forged'}).status_code == 400
    assert auth_db.client.post('/oauth/meta/select', json={**body, 'selectedId': 'not-verified'}).status_code == 400
    monkeypatch.setattr(auth_db.backend, '_workspace_scope', lambda: 'other-workspace')
    assert auth_db.client.post('/oauth/meta/select', json=body).status_code == 404
    monkeypatch.setattr(auth_db.backend, '_workspace_scope', lambda: None)
    monkeypatch.setitem(auth_db.backend.app.config, 'SECURITY_POLICY', SecurityPolicy(tokens=frozenset({'synthetic-bearer'}), cors_origins=()))
    assert auth_db.client.post('/oauth/meta/select', json=body).status_code == 401
    assert not stored(auth_db, account).config.get('accessToken')


@pytest.mark.parametrize('stage', ['callback', 'selection'])
def test_oauth_state_expiry_and_profile_move_prevent_write(auth_db, monkeypatch, stage):
    mock_meta(monkeypatch, [page('p1'), page('p2')])
    account = add(auth_db, 'facebook')
    state = start(auth_db, account)
    if stage == 'selection':
        auth_db.client.get(f'/oauth/meta/callback?state={state}&code=synthetic')
    with sqlite3.connect(auth_db.db) as conn:
        conn.execute("UPDATE meta_oauth_requests SET requested_at = '2000-01-01' WHERE state_token = ?", (state,))
    response = auth_db.client.get(f'/oauth/meta/callback?state={state}&code=synthetic') if stage == 'callback' else (
        auth_db.client.post('/oauth/meta/select', json={'state': state, 'selectedId': 'p1'}))
    assert response.status_code in {400, 409}
    assert not stored(auth_db, account).config.get('accessToken')
    state2 = start(auth_db, account)
    other = profiles.create_profile('Other profile', db_path=auth_db.db)
    profiles.update_account(account.id, profile_id=other.id, db_path=auth_db.db)
    assert auth_db.client.get(f'/oauth/meta/callback?state={state2}&code=synthetic').status_code == 400
    assert not stored(auth_db, account).config.get('accessToken')


def test_start_requires_exact_profile_and_workspace(auth_db, monkeypatch):
    mock_threads(monkeypatch)
    account = add(auth_db, config={'threadUserId': 'thread-1'})
    assert auth_db.client.post('/oauth/threads/start', json={'accountId': account.id, 'profileId': 999}).status_code == 400
    monkeypatch.setattr(auth_db.backend, '_workspace_scope', lambda: 'other-workspace')
    assert auth_db.client.post('/oauth/threads/start', json={'accountId': account.id}).status_code == 404


@pytest.mark.parametrize('platform', ['facebook', 'instagram'])
@pytest.mark.parametrize('flow', ['oauth', 'manual', 'worker'])
def test_missing_configured_identity_never_retargets(auth_db, monkeypatch, platform, flow):
    mock_meta(monkeypatch, [page('different-page', 'different-ig')])
    config = {'pageId': 'wanted-page', 'accessToken': 'usable-old-page', 'metaUserAccessToken': 'usable-old-user',
              'metaUserAccessTokenExpiresAt': future(), 'accessTokenExpiresAt': future()}
    if platform == 'instagram':
        config['igUserId'] = 'wanted-ig'
    account = add(auth_db, platform, config)
    if flow == 'oauth':
        state = start(auth_db, account)
        assert auth_db.client.get(f'/oauth/meta/callback?state={state}&code=synthetic').status_code == 400
    elif flow == 'manual':
        assert auth_db.client.post(f'/accounts/{account.id}/refresh-token').status_code == 400
    else:
        PublishWorker(lambda *a: None, db_path=auth_db.db)._refresh_account(account)
    updated = stored(auth_db, account)
    for key, value in config.items():
        assert updated.config[key] == value
    assert '_credentialRevision' not in updated.config


def test_threads_identity_mismatch_does_not_replace_good_credentials(auth_db, monkeypatch):
    mock_threads(monkeypatch, identity='wrong-brand')
    account = add(auth_db, config={'threadUserId': 'configured-brand', 'accessToken': 'keep-old'})
    state = start(auth_db, account)
    assert auth_db.client.get(f'/oauth/threads/callback?state={state}&code=synthetic').status_code == 400
    assert stored(auth_db, account).config == account.config


def test_meta_long_lived_failure_is_not_short_token_success(auth_db, monkeypatch):
    mock_meta(monkeypatch, [page('p1')])
    account = add(auth_db, 'facebook', {'pageId': 'p1', 'accessToken': 'keep-page', 'metaUserAccessToken': 'keep-user'})
    def failed(**kw):
        raise TimeoutError('url?access_token=do-not-log')
    monkeypatch.setattr(meta_auth, 'exchange_for_long_lived_token', failed)
    state = start(auth_db, account)
    response = auth_db.client.get(f'/oauth/meta/callback?state={state}&code=synthetic')
    assert response.status_code == 400
    assert 'do-not-log' not in response.get_data(as_text=True)
    assert stored(auth_db, account).config == account.config


def test_page_and_user_expiry_are_independent(auth_db, monkeypatch):
    mock_meta(monkeypatch, [page('p1')])
    data_deadline = int((token_state.utc_now() + timedelta(days=80)).timestamp())
    user_deadline = int((token_state.utc_now() + timedelta(days=60)).timestamp())
    monkeypatch.setattr(meta_auth, 'debug_token_info', lambda *, access_token, **kw: {
        'is_valid': True, 'expires_at': user_deadline if access_token == 'oauth-long' else 0,
        'data_access_expires_at': data_deadline})
    account = add(auth_db, 'facebook')
    state = start(auth_db, account)
    assert auth_db.client.get(f'/oauth/meta/callback?state={state}&code=synthetic').status_code == 200
    cfg = stored(auth_db, account).config
    assert cfg['metaTokenExpiryMode'] == 'expiring' and cfg['accessTokenExpiryMode'] == 'never'
    assert cfg['metaTokenExpiresAtEpoch'] == user_deadline and cfg['accessTokenExpiresAtEpoch'] == 0
    assert cfg['accessTokenExpiresAt'] != cfg['metaUserAccessTokenExpiresAt']
    assert cfg['metaUserDataAccessExpiresAtEpoch'] == data_deadline


def test_page_sync_failure_preserves_all_old_tokens_and_is_not_success(auth_db, monkeypatch):
    mock_meta(monkeypatch, [])
    account = add(auth_db, 'instagram', {'pageId': 'p1', 'igUserId': 'i1', 'accessToken': 'keep-page',
                                        'metaUserAccessToken': 'keep-user', 'metaUserAccessTokenExpiresAt': future(1)})
    monkeypatch.setattr(meta_auth, 'debug_token_info', lambda **kw: {'is_valid': True, 'expires_at': int((token_state.utc_now() + timedelta(days=1)).timestamp())})
    monkeypatch.setattr(meta_auth, 'refresh_instagram_user_token', lambda **kw: {'access_token': 'discard-new-user', 'expires_in': 5184000})
    monkeypatch.setattr(meta_auth, 'fetch_managed_pages', Mock(side_effect=TimeoutError()))
    response = auth_db.client.post(f'/accounts/{account.id}/refresh-token')
    assert response.status_code == 400
    cfg = stored(auth_db, account).config
    assert cfg['accessToken'] == 'keep-page' and cfg['metaUserAccessToken'] == 'keep-user'
    assert not cfg.get('_needsReconnect') and not cfg.get('lastManualRefreshAt')


def _reconnect_in_other_process(db_path, account_id, token):
    # Only the path of this test's synthetic database is passed to the child.
    db = Path(db_path)
    account = profiles.get_account(account_id, db_path=db)
    profiles.update_account(account_id, config_patch={'publishingProvider': 'sociamonials', 'customRoute': 'preserve'}, db_path=db)
    token_state.require_saved(token_state.commit_success(account, {'accessToken': token}, db_path=db))


@pytest.mark.parametrize('same_token', [False, True])
def test_cross_process_reconnect_discards_stale_success_and_failure(auth_db, same_token):
    account = add(auth_db, config={'threadUserId': 'thread-1', 'accessToken': 'old', 'tenantConfig': {'keep': True}})
    new_token = 'old' if same_token else 'reconnected'
    process = multiprocessing.get_context('spawn').Process(target=_reconnect_in_other_process,
        args=(str(auth_db.db), account.id, new_token))
    process.start()
    process.join(20)
    if process.is_alive():
        process.terminate()
        process.join()
    assert process.exitcode == 0
    assert token_state.commit_success(account, {'accessToken': 'stale-success'}, db_path=auth_db.db) is None
    assert token_state.commit_failure(account, token_state.provider_error({'code': 190}), db_path=auth_db.db) is None
    updated = stored(auth_db, account)
    assert updated.config['accessToken'] == new_token
    assert updated.config['publishingProvider'] == 'sociamonials'
    assert updated.config['tenantConfig'] == {'keep': True}
    assert not updated.config.get('_needsReconnect')
    assert updated.config['_credentialRevision'] == 1
    with sqlite3.connect(auth_db.db) as conn:
        raw = conn.execute('SELECT config_json FROM accounts WHERE id = ?', (account.id,)).fetchone()[0]
    assert 'sau:enc:v1:' in raw and 'stale-success' not in raw


@pytest.mark.parametrize('failure', [False, True])
def test_manual_and_worker_inflight_results_cannot_overwrite_reconnect(auth_db, monkeypatch, failure):
    mock_threads(monkeypatch)
    account = add(auth_db, config={'accessToken': 'old', 'threadUserId': 'thread-1'})
    def inflight(**kw):
        current = stored(auth_db, account)
        token_state.commit_success(current, {'accessToken': 'reconnected-new'}, db_path=auth_db.db)
        if failure:
            raise token_state.provider_error({'code': 190, 'error_subcode': 460})
        return {'access_token': 'old-refresh-result', 'expires_in': 5184000}
    monkeypatch.setattr(threads_auth, 'refresh_long_lived_token', inflight)
    assert auth_db.client.post(f'/accounts/{account.id}/refresh-token').status_code == 400
    cfg = stored(auth_db, account).config
    assert cfg['accessToken'] == 'reconnected-new' and not cfg.get('_needsReconnect')
    # Repeat through the independent worker caller.
    PublishWorker(lambda *a: None, db_path=auth_db.db)._refresh_account(stored(auth_db, account))
    cfg = stored(auth_db, account).config
    assert cfg['accessToken'] == 'reconnected-new' and not cfg.get('_needsReconnect')


def test_route_and_disabled_changes_merge_with_slow_refresh(auth_db, monkeypatch):
    mock_threads(monkeypatch)
    account = add(auth_db, config={'accessToken': 'old', 'threadUserId': 'thread-1'})
    def inflight(**kw):
        profiles.update_account(account.id, enabled=False, nickname='New label',
            config_patch={'publishingProvider': 'sociamonials', 'sociamonials': {'network': 'th', 'profile_refs': ['one']}}, db_path=auth_db.db)
        return {'access_token': 'fresh', 'expires_in': 5184000}
    monkeypatch.setattr(threads_auth, 'refresh_long_lived_token', inflight)
    PublishWorker(lambda *a: None, db_path=auth_db.db)._refresh_account(account)
    updated = stored(auth_db, account)
    assert updated.config['accessToken'] == 'fresh'
    assert updated.config['publishingProvider'] == 'sociamonials'
    assert not updated.enabled and updated.nickname == 'New label'


def test_metadata_only_update_cannot_write_a_previously_read_config(auth_db, monkeypatch):
    account = add(auth_db, config={'accessToken': 'old', 'threadUserId': 'thread-1'})
    real_get = profiles.get_account
    injected = False
    def interleaved(*args, **kwargs):
        nonlocal injected
        result = real_get(*args, **kwargs)
        if not injected:
            injected = True
            token_state.commit_success(result, {'accessToken': 'concurrent-token'}, db_path=auth_db.db)
        return result
    monkeypatch.setattr(profiles, 'get_account', interleaved)
    profiles.update_account(account.id, nickname='Keep name', db_path=auth_db.db)
    updated = real_get(account.id, db_path=auth_db.db)
    assert updated.config['accessToken'] == 'concurrent-token'
    assert updated.nickname == 'Keep name'


def test_worker_periodically_reads_never_tokens_without_exchange(auth_db, monkeypatch):
    mock_meta(monkeypatch, [page('p1')])
    exchange = Mock(side_effect=AssertionError('a periodic read must not rotate a valid never token'))
    monkeypatch.setattr(meta_auth, 'exchange_for_long_lived_token', exchange)
    account = add(auth_db, 'facebook', {'pageId': 'p1', 'accessToken': 'page', 'metaUserAccessToken': 'user',
        'metaTokenExpiryMode': 'never', 'metaUserAccessTokenExpiresAt': future(3650),
        '_lastTokenSelfCheckAt': (token_state.utc_now() - timedelta(hours=13)).isoformat()})
    worker = PublishWorker(lambda *a: None, db_path=auth_db.db)
    assert worker._is_account_stale(account)
    asyncio.run(worker._run_maintenance_tick())
    exchange.assert_not_called()
    updated = stored(auth_db, account)
    assert updated.config['_nativeCredentialState'] == 'verified'
    assert not worker._is_account_stale(updated)
    cfg = dict(updated.config, metaUserDataAccessExpiresAt=future(1),
               _lastTokenSelfCheckAt=(token_state.utc_now() - timedelta(hours=2)).isoformat())
    assert token_maintenance.meta_maintenance_due(cfg)


def test_threads_minimum_refresh_age_is_enforced(auth_db, monkeypatch):
    mock_threads(monkeypatch)
    account = add(auth_db, config={'accessToken': 'newly-minted', 'threadUserId': 'thread-1',
        'accessTokenExpiresAt': future(1), 'accessTokenUpdatedAt': token_state.iso_now()})
    assert not PublishWorker(lambda *a: None, db_path=auth_db.db)._is_account_stale(account)
    refresh = Mock(side_effect=AssertionError('too young'))
    monkeypatch.setattr(threads_auth, 'refresh_long_lived_token', refresh)
    response = auth_db.client.post(f'/accounts/{account.id}/refresh-token')
    assert response.status_code == 400
    refresh.assert_not_called()
    assert not stored(auth_db, account).config.get('_needsReconnect')


def test_native_future_revocation_and_managed_configuration_are_separate(auth_db):
    account = add(auth_db, 'facebook', {'pageId': 'p1', 'accessToken': 'invalid-future-token',
        'accessTokenExpiresAt': future(), '_needsReconnect': True,
        '_nativeCredentialError': {'reason': 'Provider rejected credential', 'code': 190, 'subcode': 460},
        'publishingProvider': 'sociamonials', 'sociamonials': {'network': 'fb', 'profile_refs': ['configured-destination']}})
    response = auth_db.client.get('/api/accounts')
    item = next(a for a in response.get_json()['data'] if a['id'] == account.id)
    assert item['nativeCredentials']['state'] == 'reconnect_required'
    assert item['nativeCredentials']['token']['expiresAt'] == account.config['accessTokenExpiresAt']
    assert item['nativeCredentials']['providerSubcode'] == 460
    assert item['publishingRoute']['state'] == 'configured'
    assert item['publishingRoute']['validation'] == 'not_checked'
    assert item['publishingRoute']['availability'] == 'unknown'
    assert item['cookieStatus'] == 'invalid'
    assert 'invalid-future-token' not in response.get_data(as_text=True)


def test_browser_cannot_clear_failure_or_assert_native_validation(auth_db):
    account = add(auth_db, config={'threadUserId': 'thread-1', 'accessToken': 'old', '_needsReconnect': True})
    response = auth_db.client.patch(f'/accounts/{account.id}', json={'config': {
        '_needsReconnect': False, '_credentialRevision': 999, '_nativeCredentialState': 'verified',
        'accessTokenExpiryMode': 'never', 'publishingProvider': 'direct'}})
    assert response.status_code == 200, response.get_json()
    cfg = stored(auth_db, account).config
    assert cfg['_needsReconnect'] is True
    assert cfg.get('_nativeCredentialState') != 'verified'
    assert cfg.get('_credentialRevision') != 999
    assert cfg.get('accessTokenExpiryMode') != 'never'


@pytest.mark.parametrize('status,code,terminal', [(400, 190, True), (400, 10, True), (429, 190, False), (503, 190, False), (400, 999, False)])
def test_threads_http_errors_keep_structured_codes_without_secrets(status, code, terminal):
    response = SimpleNamespace(status_code=status, json=lambda: {'error': {
        'code': code, 'error_subcode': 460, 'message': 'access_token=secret'}}, raise_for_status=lambda: None)
    session = SimpleNamespace(get=lambda *a, **kw: response)
    with pytest.raises(threads_auth.ThreadsOAuthError) as caught:
        threads_auth.refresh_long_lived_token(access_token='synthetic', session=session)
    assert caught.value.terminal is terminal
    assert caught.value.error_code == code and caught.value.error_subcode == 460
    assert 'secret' not in str(caught.value)


def test_worker_five_timeouts_are_bounded_backoff_not_permanent_reauth(auth_db, monkeypatch):
    account = add(auth_db, config={'accessToken': 'still-usable', 'threadUserId': 'thread-1', 'accessTokenExpiresAt': future(3)})
    worker = PublishWorker(lambda *a: None, db_path=auth_db.db)
    alert = Mock()
    monkeypatch.setattr(worker, '_alert_needs_reconnect', alert)
    for _ in range(5):
        snapshot = stored(auth_db, account)
        worker._handle_refresh_failure(snapshot, snapshot.config, TimeoutError('access_token=redact-me'))
    cfg = stored(auth_db, account).config
    assert cfg['_maintenanceFailures'] == 5
    assert not cfg.get('_needsReconnect')
    assert cfg['accessTokenExpiresAt'] == account.config['accessTokenExpiresAt']
    delay = (token_state.parse_time(cfg['_nextMaintenanceAttemptAt']) - token_state.utc_now()).total_seconds()
    assert 0 < delay <= 21600
    assert 'redact-me' not in cfg['_lastMaintenanceError']
    alert.assert_not_called()


@pytest.mark.parametrize('platform', ['facebook', 'instagram'])
def test_publish_time_page_sync_refuses_another_page(auth_db, monkeypatch, platform):
    from myUtils import prepared_publishers
    cfg = {'accessToken': 'old-page', 'metaUserAccessToken': 'user', 'pageId': 'configured-page', 'igUserId': 'same-ig'}
    mock_meta(monkeypatch, [page('different-page', 'same-ig')])
    with pytest.raises(token_state.CredentialError):
        prepared_publishers._rederive_meta_page_token(cfg, platform)
    assert cfg['accessToken'] == 'old-page' and cfg['pageId'] == 'configured-page'


def test_pending_selection_is_bound_to_credential_revision_and_principal(auth_db, monkeypatch):
    mock_meta(monkeypatch, [page('p1'), page('p2')])
    account = add(auth_db, 'facebook')
    monkeypatch.setattr(auth_db.backend, '_oauth_principal_id', lambda: 'owner-a')
    state = start(auth_db, account)
    auth_db.client.get(f'/oauth/meta/callback?state={state}&code=synthetic')
    monkeypatch.setattr(auth_db.backend, '_oauth_principal_id', lambda: 'owner-b')
    assert auth_db.client.post('/oauth/meta/select', json={'state': state, 'selectedId': 'p1'}).status_code == 404
    monkeypatch.setattr(auth_db.backend, '_oauth_principal_id', lambda: 'owner-a')
    token_state.commit_success(account, {'pageId': 'p2', 'accessToken': 'reconnected-page'}, db_path=auth_db.db)
    assert auth_db.client.post('/oauth/meta/select', json={'state': state, 'selectedId': 'p1'}).status_code == 409
    assert stored(auth_db, account).config['accessToken'] == 'reconnected-page'


def test_ambiguous_instagram_candidates_are_not_first_match(monkeypatch):
    with pytest.raises(token_state.CredentialError):
        token_maintenance.meta_candidates([page('p1', 'same-ig'), page('p2', 'same-ig')],
                                           'instagram', {'igUserId': 'same-ig'}, require_identity=True)


def test_failed_introspection_never_becomes_success_in_worker(auth_db, monkeypatch):
    account = add(auth_db, 'facebook', {'pageId': 'p1', 'accessToken': 'page', 'metaUserAccessToken': 'user',
                                      'accessTokenExpiresAt': future(), 'metaUserAccessTokenExpiresAt': future()})
    mock_meta(monkeypatch, [page('p1')])
    monkeypatch.setattr(meta_auth, 'debug_token_info', lambda **kw: {'is_valid': False, 'expires_at': 0,
        'error': {'code': 190, 'error_subcode': 460}})
    PublishWorker(lambda *a: None, db_path=auth_db.db)._refresh_account(account)
    cfg = stored(auth_db, account).config
    assert cfg['_needsReconnect']
    assert cfg['_nativeCredentialError']['subcode'] == 460
    assert cfg['metaUserAccessTokenExpiresAt'] == account.config['metaUserAccessTokenExpiresAt']
    assert not cfg.get('metaTokenExpiryMode')


def test_ig_rate_limit_does_not_fall_back_to_another_exchange(monkeypatch):
    response = SimpleNamespace(status_code=429, json=lambda: {'error': {'code': 4, 'is_transient': True}},
                               raise_for_status=lambda: None)
    fallback = Mock()
    monkeypatch.setattr(meta_auth, 'exchange_for_long_lived_token', fallback)
    with pytest.raises(meta_auth.MetaOAuthError) as caught:
        meta_auth.refresh_instagram_user_token(access_token='synthetic', session=SimpleNamespace(get=lambda *a, **kw: response))
    assert not caught.value.terminal
    fallback.assert_not_called()


def test_connection_check_discards_old_oauth_credential_generation(auth_db, monkeypatch):
    from myUtils import prepared_publishers
    account = add(auth_db, 'twitter', {'accessToken': 'old', 'twitterAuthType': 'api', 'twitterUserId': 'same-user'})
    def checked_old_token(config):
        token_state.commit_success(account, {'accessToken': 'reconnected'}, db_path=auth_db.db)
        return {'data': {'id': 'same-user', 'username': 'old-check-name'}}
    monkeypatch.setattr(prepared_publishers, 'validate_twitter_config_live', checked_old_token)
    response = auth_db.client.post(f'/accounts/{account.id}/check-connection')
    assert response.status_code == 400
    cfg = stored(auth_db, account).config
    assert cfg['accessToken'] == 'reconnected'
    assert not cfg.get('twitterUserName')
    assert not cfg.get('_maintenanceFailures')


def test_oauth_status_scopes_explicit_account_and_auto_discovery(auth_db, monkeypatch):
    mock_meta(monkeypatch, [page('private-page')])
    account = add(auth_db, 'facebook', {'pageId': 'private-page', 'accessToken': 'private-token'}, name='private-account')
    state = start(auth_db, account)
    monkeypatch.setattr(auth_db.backend, '_workspace_scope', lambda: 'another-workspace')
    response = auth_db.client.get(f'/admin/oauth/status?platform=facebook&accountId={account.id}')
    assert response.status_code == 404
    assert state not in response.get_data(as_text=True)
    response = auth_db.client.get('/admin/oauth/status?platform=facebook')
    assert response.status_code == 200
    data = response.get_json()['data']
    assert data['accountId'] is None and data['account'] is None and data['lastRequest'] is None
    assert 'private-account' not in response.get_data(as_text=True)
    assert state not in response.get_data(as_text=True)


def test_oauth_status_rejects_platform_mismatch_and_invalid_account_id(auth_db):
    account = add(auth_db, 'facebook')
    assert auth_db.client.get(f'/admin/oauth/status?platform=threads&accountId={account.id}').status_code == 404
    assert auth_db.client.get('/admin/oauth/status?platform=facebook&accountId=bad-id').status_code == 400


def test_oauth_status_hides_other_principal_live_state_and_event_capabilities(auth_db, monkeypatch):
    mock_meta(monkeypatch, [page('p1')])
    account = add(auth_db, 'facebook')
    monkeypatch.setattr(auth_db.backend, '_oauth_principal_id', lambda: 'owner-a')
    state = start(auth_db, account)
    auth_db.backend.account_events.record_event(
        account_id=account.id, profile_id=account.profile_id, platform='facebook', account_name=account.account_name,
        action='oauth_start', status='ok', summary='Synthetic OAuth start',
        metadata={'state': state, 'authorizeUrl': f'https://example.invalid/authorize?state={state}'}, db_path=auth_db.db)
    monkeypatch.setattr(auth_db.backend, '_oauth_principal_id', lambda: 'owner-b')
    response = auth_db.client.get(f'/admin/oauth/status?platform=facebook&accountId={account.id}')
    assert response.status_code == 200
    assert response.get_json()['data']['lastRequest'] is None
    assert state not in response.get_data(as_text=True)
    monkeypatch.setattr(auth_db.backend, '_oauth_principal_id', lambda: 'owner-a')
    own = auth_db.client.get(f'/admin/oauth/status?platform=facebook&accountId={account.id}').get_json()['data']
    assert own['lastRequest']['state'] == state
    assert state not in json.dumps(own['recentEvents'])


@pytest.mark.parametrize('platform', ['facebook', 'instagram', 'threads'])
def test_oauth_status_respects_reconnect_flag_despite_future_expiry(auth_db, platform):
    cfg = {'accessToken': 'revoked', 'pageId': 'p1', 'igUserId': 'i1', 'threadUserId': 't1',
           'accessTokenExpiresAt': future(), '_needsReconnect': True,
           '_nativeCredentialError': {'reason': 'Provider rejected credential', 'code': 190, 'subcode': 460}}
    account = add(auth_db, platform, cfg)
    response = auth_db.client.get(f'/admin/oauth/status?platform={platform}&accountId={account.id}')
    assert response.status_code == 200
    data = response.get_json()['data']
    assert data['reconnectRequired'] is True and data['recommendedAction'] == 'reconnect'
    assert data['nativeCredentials']['state'] == 'reconnect_required'
    assert data['nativeCredentials']['providerSubcode'] == 460
    assert stored(auth_db, account).config['accessTokenExpiresAt'] == cfg['accessTokenExpiresAt']


def test_oauth_status_uses_data_access_deadline_for_nonexpiring_token(auth_db):
    expired = (token_state.utc_now() - timedelta(days=1)).isoformat()
    account = add(auth_db, 'facebook', {'pageId': 'p1', 'accessToken': 'page',
        'accessTokenExpiresAt': future(3650), 'accessTokenExpiryMode': 'never', 'dataAccessExpiresAt': expired})
    data = auth_db.client.get(f'/admin/oauth/status?platform=facebook&accountId={account.id}').get_json()['data']
    assert data['reconnectRequired'] is True and data['recommendedAction'] == 'reconnect'
    assert data['expiresAt'] == expired and data['nativeCredentials']['token']['mode'] == 'never'


def test_read_check_does_not_discard_inflight_single_use_refresh(auth_db, monkeypatch):
    from myUtils import prepared_publishers
    account = profiles.add_account(auth_db.profile.id, 'twitter', 'synthetic-x', auth_type='api',
        config={'accessToken': 'old-access', 'refreshToken': 'consumed-in-flight', 'twitterAuthType': 'api',
                'twitterUserId': 'same-user', 'accessTokenExpiresAt': future(), '_needsReconnect': True}, db_path=auth_db.db)
    snapshot = token_state.fingerprint(account)
    monkeypatch.setattr(prepared_publishers, 'validate_twitter_config_live', lambda cfg: {
        'data': {'id': 'same-user', 'username': 'same-brand', 'name': 'Synthetic X'}})
    response = auth_db.client.post(f'/accounts/{account.id}/check-connection')
    assert response.status_code == 200, response.get_json()
    checked = stored(auth_db, account)
    assert token_state.fingerprint(checked) == snapshot
    assert checked.auth_type == 'api' and not checked.config.get('_needsReconnect')
    assert checked.config['_nativeCredentialState'] == 'verified'
    refreshed = token_state.commit_success(account, {'accessToken': 'fresh-access', 'refreshToken': 'next-single-use'}, db_path=auth_db.db)
    assert refreshed is not None
    assert refreshed.config['refreshToken'] == 'next-single-use'
    assert refreshed.config['twitterUserName'] == 'same-brand'


def test_validation_that_synchronizes_changed_credentials_still_advances(auth_db):
    account = add(auth_db, config={'accessToken': 'old', 'threadUserId': 'same-thread'})
    changed = token_state.commit_validation(account, {'accessToken': 'changed'}, db_path=auth_db.db)
    assert changed.config['_credentialRevision'] == 1
    assert token_state.commit_success(account, {'accessToken': 'stale'}, db_path=auth_db.db) is None


@pytest.mark.parametrize('http_error', [False, True])
@pytest.mark.parametrize('concurrent_reconnect', [False, True])
def test_x_publish_refresh_rejection_is_failure_not_success(auth_db, monkeypatch, http_error, concurrent_reconnect):
    from myUtils import prepared_publishers
    account = add(auth_db, 'twitter', {'accessToken': 'old-access', 'refreshToken': 'old-refresh',
        'twitterAuthType': 'api', 'twitterUserId': 'same-user', 'accessTokenExpiresAt': '2000-01-01T00:00:00+00:00'})
    rejection = RuntimeError('access_token=synthetic-secret')
    if http_error:
        rejection.response = SimpleNamespace(status_code=400, json=lambda: {'error': 'invalid_grant'})
    else:
        rejection.error_code = 'invalid_grant'
    def reject(*args, **kwargs):
        if concurrent_reconnect:
            token_state.require_saved(token_state.commit_success(account, {
                'accessToken': 'reconnected-access', 'refreshToken': 'reconnected-refresh'}, db_path=auth_db.db))
        raise rejection
    monkeypatch.setattr(prepared_publishers, 'refresh_twitter_token_single_flight', reject)
    session = Mock()
    with pytest.raises(prepared_publishers.PreparedPublishError):
        prepared_publishers.publish_twitter_sync(account, {'_db_path': str(auth_db.db), 'message': 'synthetic'}, session=session)
    cfg = stored(auth_db, account).config
    if concurrent_reconnect:
        assert cfg['accessToken'] == 'reconnected-access' and cfg['refreshToken'] == 'reconnected-refresh'
        assert not cfg.get('_needsReconnect') and cfg['_nativeCredentialState'] == 'verified'
    else:
        assert cfg['_needsReconnect'] is True and cfg['_nativeCredentialState'] == 'reconnect_required'
        assert cfg['_nativeCredentialError']['code'] == 'invalid_grant'
        assert cfg['accessToken'] == 'old-access' and cfg['refreshToken'] == 'old-refresh'
        assert cfg['accessTokenExpiresAt'] == account.config['accessTokenExpiresAt']
        assert not cfg.get('_credentialRevision')
    assert 'synthetic-secret' not in json.dumps(cfg)
    session.get.assert_not_called()
    session.post.assert_not_called()


def test_debug_token_subcode_alias_is_retained():
    verdict = token_state.provider_error({'code': 190, 'subcode': 460}, invalid=True)
    assert verdict.terminal and verdict.error_code == 190 and verdict.error_subcode == 460


@pytest.mark.parametrize('platform', ['twitter', 'tiktok', 'youtube'])
def test_renewal_retains_rotation_without_claiming_identity(auth_db, monkeypatch, platform):
    from myUtils import prepared_publishers as pub, tiktok_auth
    account = add(auth_db, platform, {'accessToken': 'old', 'refreshToken': 'before', 'openId': 'owner',
        'channelId': 'ch', 'clientId': 'client', 'clientSecret': 'fake', 'twitterUserId': 'owner'})
    grant = {'access_token': 'unverified', 'refresh_token': 'after', 'expires_in': 3600}
    timeout = TimeoutError('sensitive-detail')
    http = Mock()
    http.post.return_value.status_code = 200
    http.post.return_value.json.return_value = grant
    http.get.side_effect = timeout
    monkeypatch.setattr(pub, '_get_session', lambda *args: http)
    monkeypatch.setattr(pub, 'refresh_twitter_access_token', Mock(return_value=grant))
    monkeypatch.setattr(tiktok_auth, 'refresh_access_token', Mock(return_value=grant))
    monkeypatch.setattr(tiktok_auth, 'fetch_user_info', Mock(side_effect=timeout))
    worker = PublishWorker(Mock(), db_path=auth_db.db)
    worker._renew_due(account)
    current = stored(auth_db, account)
    cfg = current.config
    assert cfg['refreshToken'] == 'after' and cfg['accessToken'] == 'old'
    assert cfg['_credentialRevision'] == 1 and cfg['_nativeCredentialState'] == 'warning'
    assert not cfg.get('_needsReconnect') and not worker._maintenance_due(current)
    assert not cfg.get('lastAutoRefreshAt') and 'sensitive-detail' not in json.dumps(cfg)
    assert token_state.commit_failure(account, token_state.provider_error('invalid_grant'), db_path=auth_db.db) is None
    if platform == 'youtube':
        assert http.get.call_args.kwargs['params']['mine'] == 'true'


def test_disabled_lock_and_reconnect_win_over_stale_renewal(auth_db, monkeypatch):
    from myUtils import auto_renewal, tiktok_auth
    worker = PublishWorker(Mock(), db_path=auth_db.db)
    account = add(auth_db, 'tiktok', {'refreshToken': 'before', 'openId': 'owner'})
    grant = Mock(return_value={'access_token': 'issued', 'refresh_token': 'after', 'open_id': 'owner'})
    monkeypatch.setattr(tiktok_auth, 'refresh_access_token', grant)
    monkeypatch.setattr(tiktok_auth, 'fetch_user_info', Mock(return_value={'data': {'user': {'open_id': 'owner'}}}))
    with auto_renewal.account_flight(account, auth_db.db) as acquired:
        assert acquired
        worker._renew_due(account)
        with pytest.raises(ValueError, match='already running'):
            auth_db.backend._run_account_token_refresh(account_id=account.id, db_path=auth_db.db)
    profiles.update_account(account.id, enabled=False, db_path=auth_db.db)
    worker._renew_due(account)
    profiles.update_account(account.id, enabled=True, db_path=auth_db.db)
    token_state.commit_success(account, {'refreshToken': 'new-login'}, db_path=auth_db.db)
    worker._renew_due(account)
    grant.assert_not_called()
    worker._renew_due(stored(auth_db, account))
    grant.assert_called_once_with(refresh_token='new-login', session=None)
    current = stored(auth_db, account)
    assert current.config['refreshToken'] == 'after' and not current.config['accessTokenExpiresAt']
    assert not worker._maintenance_due(current)


def test_mismatched_tiktok_identity_never_replaces_grant(auth_db, monkeypatch):
    from myUtils import tiktok_auth
    account = add(auth_db, 'tiktok', {'refreshToken': 'before', 'openId': 'owner'})
    monkeypatch.setattr(tiktok_auth, 'refresh_access_token', Mock(return_value={
        'access_token': 'other', 'refresh_token': 'rotated', 'open_id': 'owner'}))
    monkeypatch.setattr(tiktok_auth, 'fetch_user_info', Mock(return_value={'data': {'user': {'open_id': 'other'}}}))
    worker = PublishWorker(Mock(), db_path=auth_db.db)
    worker._alert_needs_reconnect = Mock()
    worker._renew_due(account)
    current = stored(auth_db, account)
    assert current.config['refreshToken'] == 'before' and current.config['_needsReconnect']
    assert not worker._maintenance_due(current)
    worker._alert_needs_reconnect.assert_called_once()


def test_legacy_threads_selfcheck_does_not_extend_expiry(auth_db, monkeypatch):
    mock_threads(monkeypatch)
    refresh = Mock(side_effect=AssertionError('must not rotate'))
    monkeypatch.setattr(threads_auth, 'refresh_long_lived_token', refresh)
    account = add(auth_db, config={'_nativeCredentialState': 'ok', 'threadUserId': 'thread-1',
        'connectedAt': token_state.iso_now(), 'accessToken': 'new', 'accessTokenExpiresAt': future(39)})
    worker = PublishWorker(Mock(), db_path=auth_db.db)
    assert not worker._is_account_stale(account) and worker._maintenance_due(account)
    worker._renew_due(account)
    current = stored(auth_db, account)
    assert not worker._maintenance_due(current)
    assert current.config['accessTokenExpiresAt'] == account.config['accessTokenExpiresAt']
    assert current.config['_nativeCredentialState'] == 'verified' and 'lastAutoRefreshAt' not in current.config
    refresh.assert_not_called()


@pytest.mark.parametrize('busy', [False, True])
def test_worker_elapsed_time_renewal_never_overlaps(auth_db, busy):
    from unittest.mock import AsyncMock
    async def drive():
        worker = PublishWorker(Mock(), db_path=auth_db.db)
        release = asyncio.Event()
        worker._run_maintenance_tick = AsyncMock(side_effect=release.wait)
        if busy:
            worker._tasks.update(asyncio.create_task(release.wait()) for _ in range(worker._config.max_concurrent))
        worker._renewal_due = 0
        await worker._tick()
        await asyncio.sleep(0)
        assert worker._maintenance_counter == 0 and worker._renewal_due > 0
        worker._renewal_due = 0
        await worker._tick()
        release.set()
        await worker._finish_shutdown()
        worker._run_maintenance_tick.assert_awaited_once()
        assert worker._maintenance_task is None
    asyncio.run(drive())


@pytest.mark.parametrize('provider,key', [('twitter', 'twitterUserId'), ('youtube', 'channelId'), ('tiktok', 'openId')])
@pytest.mark.parametrize('outcome', ['ok', 'wrong', 'denied', 'stale'])
def test_bound_popup_end_to_end(auth_db, monkeypatch, provider, key, outcome):
    from myUtils import x_auth, tiktok_auth, youtube_auth
    account = add(auth_db, provider, {key: 'owner', 'accessToken': 'unchanged'})
    auth = {'twitter': x_auth, 'youtube': youtube_auth, 'tiktok': tiktok_auth}[provider]
    url = 'https://provider.invalid/authorize'
    monkeypatch.setattr(auth, 'build_authorize_url_from_env', Mock(return_value=(url, 'verifier', '') if provider == 'twitter' else url))
    identity = 'stranger' if outcome == 'wrong' else 'owner'
    grant = Mock(return_value={'access_token': 'access-private', 'refresh_token': 'refresh-private',
                               'expires_in': 3600, 'open_id': 'owner'})
    monkeypatch.setattr(auth, 'exchange_code_for_token', grant)
    if provider == 'youtube':
        monkeypatch.setattr(auth, 'fetch_my_channels', Mock(return_value={'items': [{'id': identity}]}))
    else:
        monkeypatch.setattr(auth, 'fetch_user_info', Mock(return_value={'data': {'id': identity, 'user': {'open_id': identity}}}))
    client = auth_db.client
    started = client.post(f'/oauth/{provider}/start', json={'accountId': account.id, 'profileId': account.profile_id,
        'redirectUri': f'https://site.invalid/oauth/{provider}/callback'})
    assert started.status_code == 200, started.get_json()
    state = started.get_json()['data']['state']
    status_url = f'/admin/oauth/status?platform={provider}&accountId={account.id}'
    assert client.get(status_url).get_json()['data']['lastRequest']['state'] == state
    if outcome == 'stale':
        token_state.commit_success(account, {'accessToken': 'new-login'}, db_path=auth_db.db)
    query = 'error=denied' if outcome == 'denied' else 'code=synthetic'
    callback = f'/oauth/{provider}/callback?state={state}&{query}'
    html = client.get(callback).get_data(as_text=True)
    assert 'window.close()' in html and f'sau:{provider}-oauth' in html
    assert ('ok: true' in html) == (outcome == 'ok')
    client.get(callback)
    assert grant.call_count == int(outcome in {'ok', 'wrong'})
    response = client.get(status_url)
    assert all(value not in html + response.get_data(as_text=True) for value in ('access-private', 'refresh-private', 'verifier'))
    cfg = stored(auth_db, account).config
    if outcome == 'stale':
        assert cfg['accessToken'] == 'new-login'
        return
    last = response.get_json()['data']['lastRequest']
    assert last['state'] == state and last['accountId'] == account.id
    assert last['status'] == ('completed' if outcome == 'ok' else 'error')
    assert cfg['accessToken'] == ('access-private' if outcome == 'ok' else 'unchanged')
    assert cfg[key] == 'owner'


def test_accounts_check_requires_current_grant_and_exact_channel(auth_db, monkeypatch):
    from myUtils import prepared_publishers as pub
    client = auth_db.client
    add(auth_db, 'threads', {'connectedAt': token_state.iso_now(), '_nativeCredentialState': 'ok',
        'accessToken': 'secret-value', 'threadUserId': 'one'})
    account = add(auth_db, 'youtube', {'connectedAt': token_state.iso_now(), 'channelId': 'mine',
        'accessToken': 'secret-value', 'accessTokenExpiresAt': future(1)})
    rows = client.get('/api/accounts').get_json()['data']
    assert len(rows) == 2 and 'secret-value' not in json.dumps(rows)
    assert all(row['connection']['status'] == 'connected' and not row['publishReadiness']['ready'] for row in rows)
    http = Mock()
    monkeypatch.setattr(pub, '_get_session', lambda *args: http)
    def reply(data):
        r = Mock(status_code=200)
        r.json.return_value = data
        return r
    valid = reply({'scope': 'https://www.googleapis.com/auth/youtube.upload', 'expires_in': '90'})
    http.get.side_effect = [reply({'scope': 'readonly', 'expires_in': 3600}), valid,
        reply({'items': [{'id': 'wrong'}]}), valid, reply({'items': [{'id': 'mine'}]})]
    endpoint = f'/api/accounts/{account.id}/check'
    for status in [422, 422, 200]:
        res = client.post(endpoint, json={'destination': True})
        assert res.status_code == status, res.get_json()
    proof = res.get_json()['data']['publishReadiness']
    assert proof['ready'] and proof['evidenceFresh'] and proof['expiresAt']
    assert 0 < (token_state.parse_time(proof['expiresAt']) - token_state.utc_now()).total_seconds() <= 90
    assert http.get.call_count == 5 and not http.post.called
    def ready():
        return sum(r['ready'] for r in client.get('/api/accounts/health').get_json()['data'])
    assert ready() == 1
    # A negative recheck must not leave the previous 15-minute authorization
    # usable, even if its expiry has not yet been reached.
    http.get.side_effect = [reply({'scope': 'readonly', 'expires_in': 3600}), valid,
                            reply({'items': [{'id': 'mine'}]})]
    assert client.post(endpoint, json={'destination': True}).status_code == 422
    assert ready() == 0 and not http.post.called
    assert stored(auth_db, account).config['accessToken'] == 'secret-value'
    assert client.post(endpoint, json={'destination': True}).status_code == 200
    assert ready() == 1
    with sqlite3.connect(auth_db.db) as conn:
        conn.execute("UPDATE publish_destination_readiness SET expires_at='2000-01-01 00:00:00'")
    assert ready() == 0


def test_analytics_reads_owner_without_rotating_or_forwarding_bearer(auth_db, monkeypatch):
    import requests
    from myUtils import analytics_store, analytics_sync, do_spaces, tiktok_auth
    from myUtils.analytics import tiktok_analytics
    add(auth_db, 'tiktok', {'accessToken': 'wrong-account'}, name='other')
    owner = add(auth_db, 'tiktok', {'accessToken': 'owner-access', 'refreshToken': 'single-use'})
    grant = Mock(side_effect=AssertionError('analytics should never rotate credentials'))
    monkeypatch.setattr(tiktok_auth, 'refresh_access_token', grant)
    listing = Mock(return_value=[])
    monkeypatch.setattr(tiktok_analytics, 'list_videos', listing)
    monkeypatch.setattr(analytics_sync, '_store_videos', Mock(return_value=0))
    assert analytics_sync._sync_tiktok(owner, auth_db.db, Mock()) == 0
    assert listing.call_args.args[0] == 'owner-access'
    analytics_store.upsert_video(account_id=owner.id, platform='tiktok', platform_video_id='123', db_path=auth_db.db)
    monkeypatch.setattr(do_spaces, 'exists', lambda key: False)
    query = Mock()
    query.return_value.json.return_value = {'data': {'videos': [{'id': '123', 'cover_image_url': 'https://cdn.invalid/test'}]}}
    image = Mock(return_value=Mock(ok=False, status_code=403, content=b''))
    monkeypatch.setattr(requests, 'post', query)
    monkeypatch.setattr(requests, 'get', image)
    assert auth_db.client.get('/analytics/thumbnail/unknown').status_code == 404
    assert auth_db.client.get('/analytics/thumbnail/123').status_code == 302
    assert query.call_args.kwargs['headers']['Authorization'] == 'Bearer owner-access'
    assert 'Authorization' not in image.call_args.kwargs.get('headers', {})
    grant.assert_not_called()


@pytest.mark.parametrize('platform,key,listing', [
    ('facebook', 'pageId', 'list_page_videos'), ('instagram', 'igUserId', 'list_ig_media'),
    ('threads', 'threadUserId', 'list_threads_posts'), ('youtube', 'channelId', 'list_channel_videos')])
def test_analytics_never_exchanges_tokens(monkeypatch, platform, key, listing):
    import importlib
    import requests
    from myUtils import analytics_sync
    module = importlib.import_module(f'myUtils.analytics.{platform}_analytics')
    fetch = Mock(return_value=[])
    monkeypatch.setattr(module, listing, fetch)
    monkeypatch.setattr(analytics_sync, '_store_videos', Mock(return_value=0))
    exchange = Mock(side_effect=AssertionError('analytics must not rotate'))
    monkeypatch.setattr(requests, 'get', exchange)
    monkeypatch.setattr(requests, 'post', exchange)
    session = Mock(get=exchange, post=exchange)
    account = SimpleNamespace(enabled=True, config={key: 'owner', 'accessToken': 'saved',
        'accessTokenExpiresAt': future(1), 'refreshToken': 'single-use'})
    assert analytics_sync._SYNC_FUNCTIONS[platform](account, None, session) == 0
    assert 'saved' in fetch.call_args.args
    exchange.assert_not_called()
    account.config['accessTokenExpiresAt'] = future(-1)
    with pytest.raises(ValueError, match='expired'):
        analytics_sync._SYNC_FUNCTIONS[platform](account, None, session)


def test_paused_renewal_does_not_dirty_previous_release(tmp_path):
    import subprocess
    from myUtils.auto_renewal import grant_lock
    from scripts.release_checks import clean_revision

    def git(*args):
        return subprocess.check_output(['git', '-C', str(tmp_path), *args], text=True).strip()

    git('init', '-q')
    (tmp_path / '.gitignore').write_bytes((Path(__file__).parents[1] / '.gitignore').read_bytes())
    git('add', '.gitignore')
    git('-c', 'user.name=fixture', '-c', 'user.email=test@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '-qm', 'baseline')
    db = tmp_path / 'db' / 'database.db'
    db.parent.mkdir()
    db.touch()
    (db.parent / 'publish.pause').write_text('candidate')
    baseline = clean_revision(tmp_path)
    with grant_lock(1, db) as first, grant_lock(1, db) as contender, grant_lock(2, db) as other:
        assert first and not contender and other
        assert clean_revision(tmp_path) == baseline
    assert len(list((tmp_path / 'logs' / 'oauth-locks').glob('*.lock'))) == 2
    assert clean_revision(tmp_path) == baseline
    (db.parent / 'unrelated.lock').touch()
    with pytest.raises(ValueError, match='dirty'):
        clean_revision(tmp_path)


def test_paused_worker_cannot_start_external_maintenance(auth_db, monkeypatch):
    from unittest.mock import AsyncMock
    from myUtils import auto_renewal, credential_health
    marker = auth_db.db.with_name('publish.pause')
    monkeypatch.setenv('SAU_PAUSE_CLAIMS_FILE', str(marker))
    marker.write_text('hold')
    worker = PublishWorker(Mock(), db_path=auth_db.db)
    worker._renewal_due = 0
    account = add(auth_db, 'youtube', {'channelId': 'mine', 'refreshToken': 'saved'})
    worker._refresh_account = Mock()
    lock = Mock(side_effect=AssertionError('paused worker must not even open a lock'))
    monkeypatch.setattr(auto_renewal, 'account_flight', lock)
    worker._renew_due(account)
    worker._refresh_account.assert_not_called()
    probe = Mock()
    monkeypatch.setattr(credential_health, 'run_sweep', probe)
    asyncio.run(worker._run_maintenance_tick())
    probe.assert_not_called()
    with pytest.raises(ValueError, match='paused'):
        auth_db.backend._run_account_token_refresh(account_id=account.id, db_path=auth_db.db, mode='auto')
    async def drive():
        worker._run_maintenance_tick = AsyncMock()
        await worker._tick()
        assert worker._maintenance_task is None
        marker.unlink()
        await worker._tick()
        await worker._maintenance_task
        worker._run_maintenance_tick.assert_awaited_once()
        await worker._finish_shutdown()
    asyncio.run(drive())


@pytest.mark.parametrize('mode', ['auto', 'manual'])
def test_meta_read_without_rotation_keeps_original_update_time(monkeypatch, mode):
    mock_meta(monkeypatch, [page('p1')])
    cfg = {'pageId': 'p1', 'accessToken': 'page-secret-p1', 'metaUserAccessToken': 'user',
           'accessTokenUpdatedAt': future(-10)}
    patch = token_maintenance.maintain_meta(cfg, 'facebook', mode=mode)
    assert patch['lastConnectionCheckAt']
    assert {'accessTokenUpdatedAt', 'lastAutoRefreshAt', 'lastManualRefreshAt'}.isdisjoint(patch)


def test_account_status_distinguishes_renewal_wait_and_terminal_reconnect(auth_db):
    client = auth_db.client
    account = add(auth_db, 'youtube', {'accessToken': 'expired', 'refreshToken': 'renewable', 'channelId': 'one',
        'accessTokenExpiresAt': future(-1), 'connectedAt': future(-8), 'lastAutoRefreshAt': future(-3),
        'lastManualRefreshAt': future(-2), 'accessTokenUpdatedAt': future(-2), '_nextMaintenanceAttemptAt': future(1)})
    card = client.get('/api/accounts').get_json()['data'][0]
    assert card['connection']['status'] == 'renewal_pending' and card['connection']['nextRetryAt']
    assert card['connection']['lastRefreshAt'] == account.config['lastManualRefreshAt']
    assert not card['nativeCredentials']['reconnectRequired'] and not card['publishReadiness']['ready']
    url = f'/admin/oauth/status?platform=youtube&accountId={account.id}'
    assert client.get(url).get_json()['data']['recommendedAction'] == 'refresh'
    token_state.commit_failure(account, token_state.provider_error('invalid_grant'), db_path=auth_db.db)
    card = client.get('/api/accounts').get_json()['data'][0]
    assert card['connection']['status'] == 'reconnect_required' and not card['connection']['nextRetryAt']
    assert client.get(url).get_json()['data']['recommendedAction'] == 'reconnect'
