"""Local queue boundaries; no real credentials, network or submitted content."""
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from db.createTable import bootstrap
from myUtils import jobs, publish_admission as admission
from sau_core import contract


@pytest.fixture(scope='module')
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp('dispatch') / 'template.db'
    bootstrap(path)
    return path


@pytest.fixture
def queue(tmp_path, template):
    import shutil
    path = tmp_path / 'queue.db'
    shutil.copyfile(template, path)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=OFF')
        conn.execute("INSERT INTO campaigns(id,profile_id,media_group_id,status) VALUES(1,1,1,'publishing')")
        conn.execute("INSERT INTO campaign_posts(id,campaign_id,platform) VALUES(1,1,'facebook')")
        add(conn, 1)
        yield conn, path


def add(conn, n, name='sfw_example.mp4'):
    body = json.dumps({'contentRating':'sfw', 'artifacts':[{'local_path':name}]})
    conn.execute("INSERT INTO publish_jobs(id,idempotency_key,platform,payload_json,status,total_targets) "
                 "VALUES(?,?,'facebook',?,'pending',1)", (n, str(n), body))
    conn.execute("INSERT INTO publish_job_targets(id,job_id,account_ref,file_ref,status,checkpoint_json) "
                 "VALUES(?,?,'operator','campaign_post:1','pending','{}')", (n,n))


@pytest.mark.parametrize('status', ['cancelled','failed','preparing','draft','needs_review'])
def test_campaign_blocks_warm_and_dispatch_but_never_receipt(queue,status):
    db, path = queue
    db.execute('UPDATE campaigns SET status=?', (status,))
    assert not jobs.has_claimable_targets(db_path=path)
    db.execute("UPDATE publish_job_targets SET schedule_at=datetime('now','+1 minute'),checkpoint_json=?",
               (json.dumps({'admission':{'mode':jobs.PROSPECTIVE_ADMISSION_MODE}}),))
    assert not jobs.claim_next_targets(db_path=path, prepare_ahead_seconds=300)
    db.execute("UPDATE publish_job_targets SET status='awaiting_delivery',delivery_state='awaiting_delivery',checkpoint_json=?",
               (json.dumps({'provider_receipt':{'id':'recorded'}}),))
    db.execute("UPDATE publish_jobs SET payload_json=?", (json.dumps({'contentRating':'nsfw'}),))
    target, = jobs.claim_next_targets(db_path=path)
    assert target.attempts == 0 and target.checkpoint['provider_receipt']['id'] == 'recorded'


def test_late_cancellation_and_stale_shift(queue):
    db,path = queue
    item, = jobs.claim_next_targets(db_path=path)
    payload={'artifacts':[{'local_path':'sfw_example.mp4'}]}
    assert jobs.dispatch_hold(item,'facebook',payload,db_path=path) is None
    db.execute("UPDATE campaigns SET status='cancelled'")
    assert jobs.dispatch_hold(item,'facebook',payload,db_path=path)
    jobs.cancel_job(item.job_id, db_path=path)
    cancelled = jobs.get_target(item.id, db_path=path)
    assert cancelled.error_category == 'operator_cancelled' and cancelled.last_error
    from myUtils.delivery import LeaseLost
    with pytest.raises(LeaseLost):
        jobs.dispatch_hold(item,'facebook',payload,db_path=path)
    add(db,2)
    db.execute("UPDATE publish_job_targets SET schedule_at='2030-01-01T01:00:00' WHERE id=2")
    plan = SimpleNamespace(status='pending', target_id=2, job_id=2, account_ref='operator',
                           original='2030-01-01T00:00:00', new='2030-01-02T01:00:00')
    assert not jobs.apply_planned_shift(db, plan)
    plan.original='2030-01-01T01:00:00'
    assert jobs.apply_planned_shift(db, plan)
    assert not jobs.apply_planned_shift(db, plan)
    cancelled = jobs.cancel_target(2,db_path=path)
    assert cancelled.error_category == 'operator_cancelled' and cancelled.last_error


def test_disallowed_item_cannot_starve_later_valid_intent(queue):
    db,path = queue
    db.execute('UPDATE publish_job_targets SET checkpoint_json=?',
               (json.dumps({'payload':{'artifacts':[{'local_path':'sensitive__nsfw.mp4'}]}}),))
    assert not jobs.has_claimable_targets(db_path=path)
    add(db,2)
    assert jobs.has_claimable_targets(db_path=path)
    assert [t.id for t in jobs.claim_next_targets(db_path=path)] == [2]


def test_claim_lookup_keeps_exact_refs_and_contract_results(queue):
    db,_ = queue
    db.execute("UPDATE campaigns SET status='draft'")
    for i,ref in enumerate(['campaign_post:01','campaign_post:1x','campaign_post:1','text','other:1'],2):
        add(db,i)
        db.execute('UPDATE publish_job_targets SET file_ref=? WHERE id=?',(ref,i))
    for fn in (jobs._claimable_clause, contract.claimable_clause):
        where,params=fn('2026-12-26')
        assert [r[0] for r in db.execute('SELECT id FROM publish_job_targets WHERE '+where+' ORDER BY id',params)] == [2,3,5,6]
    assert 'cp.id = CAST' in jobs._claimable_clause('2026-12-26')[0]


def test_forged_projection_rejected(queue):
    db,path = queue
    spec = jobs.JobSpec(platform='bluesky',payload={'message':'text'},targets=[('legacy','text',None)])
    normalized,snapshot = admission.prepare_job_spec(spec,db_path=path)
    normalized.payload['publishReadiness']['verifiedAt']='2030-01-01'
    with pytest.raises(admission.AdmissionError, match='readiness'):
        admission.validate_admission_snapshot(db,normalized,snapshot)


@pytest.mark.parametrize('state', ['pending', 'retrying'])
def test_legacy_receipt_obeys_backoff_parent_and_exclusion_but_never_recreates(queue, state):
    db, path = queue
    db.execute("UPDATE campaigns SET status='cancelled'")
    db.execute("UPDATE publish_jobs SET payload_json='{}'")
    receipt = {'provider_receipt': {'id': 'done', 'provider': 'facebook', 'status': 'delivered'}}
    db.execute("UPDATE publish_job_targets SET status=?, schedule_at='2100-01-01', "
               "next_attempt_at='2100-01-02', checkpoint_json=?", (state, json.dumps(receipt)))
    assert not jobs.has_claimable_targets(db_path=path)
    db.execute('UPDATE publish_job_targets SET next_attempt_at=NULL')
    db.execute("UPDATE publish_jobs SET status='blocked'")
    assert not jobs.has_claimable_targets(db_path=path)
    db.execute("UPDATE publish_jobs SET status='pending'")
    assert not jobs.claim_next_targets(db_path=path, excluded_accounts=['operator'])
    assert jobs.has_claimable_targets(db_path=path)
    target, = jobs.claim_next_targets(db_path=path)
    assert target.attempts == 0 and target.checkpoint == receipt
    import asyncio
    from unittest.mock import Mock
    from myUtils.worker import PublishWorker
    provider = Mock(side_effect=AssertionError('duplicate submission'))
    asyncio.run(PublishWorker(provider, db_path=path)._run_target_inline(target))
    provider.assert_not_called()
    assert jobs.get_target(target.id, db_path=path).status == 'succeeded'


def test_incomplete_receipt_requires_review_instead_of_create(queue):
    import asyncio
    from unittest.mock import Mock
    from myUtils.worker import PublishWorker
    db, path = queue
    db.execute('UPDATE publish_job_targets SET checkpoint_json=?',
               (json.dumps({'provider_receipt': {'provider': 'facebook'}}),))
    target, = jobs.claim_next_targets(db_path=path)
    provider = Mock(side_effect=AssertionError('missing receipt is not permission to submit'))
    asyncio.run(PublishWorker(provider, db_path=path)._run_target_inline(target))
    provider.assert_not_called()
    assert jobs.get_target(target.id, db_path=path).status == 'needs_review'


def test_unknown_campaign_media_is_visible_without_a_claim(queue, monkeypatch):
    db, path = queue
    monkeypatch.setattr(jobs, '_now_iso', lambda: '2027-01-01T00:00:00')
    db.execute("UPDATE publish_jobs SET payload_json=?", (json.dumps({
        'contentRating': 'sfw', 'artifacts': [{'local_path': 'image1of1.jpg'}]}),))
    db.execute("UPDATE publish_job_targets SET schedule_at='2026-12-26T01:00:00'")
    assert not jobs.claim_next_targets(db_path=path)
    target = jobs.get_target(1, db_path=path)
    assert (target.status, target.attempts, target.last_error) == ('pending', 0, None)
    assert target.schedule_at == '2026-12-26T01:00:00'
    readiness = target.to_dict()['readiness']
    assert readiness['ready'] is False and readiness['reasonCode'] == 'media_classification_required'
    from sau_backend import _scheduled_target_payload
    listed, = jobs.list_scheduled_targets(db_path=path)
    assert _scheduled_target_payload(*listed)['readiness']['reasonCode'] == readiness['reasonCode']
    from myUtils.queue_doctor import explain_unclaimable
    assert 'media_classification_required' in explain_unclaimable(db, '2027-01-01')[0]['reasons']
    assert not jobs.claim_next_targets(db_path=path)
    assert target == jobs.get_target(1, db_path=path)


def test_capacity_hold_is_visible_and_expires_without_consuming_attempt(queue, monkeypatch):
    db, path = queue
    monkeypatch.setattr(jobs, 'DAILY_PUBLISH_CAP', 1)
    monkeypatch.setattr(jobs, '_now_iso', lambda: '2030-01-01T10:00:00')
    db.execute("UPDATE publish_job_targets SET status='succeeded',finished_at='2030-01-01T02:00:00'")
    add(db, 2)
    db.execute("UPDATE publish_job_targets SET file_ref='sfw_repeat.mp4',schedule_at='2030-01-01T09:00:00' WHERE id=2")
    assert not jobs.claim_next_targets(db_path=path)
    target = jobs.get_target(2, db_path=path)
    assert target.attempts == 0 and target.status == 'pending'
    assert target.to_dict()['readiness']['reasonCode'] == 'daily_publish_cap'
    monkeypatch.setattr(jobs, '_now_iso', lambda: '2030-01-02T00:00:00')
    assert target.to_dict()['readiness'] == {}
    claimed, = jobs.claim_next_targets(db_path=path)
    assert claimed.id == 2 and claimed.attempts == 1 and not claimed.checkpoint.get('queue_hold')
