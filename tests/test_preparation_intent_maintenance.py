"""Credential maintenance is not a change of publishing intent.

The worker maintenance tick refreshes account credentials every few minutes
(`token_state.commit_success`), rewriting ``accounts.last_checked_at`` and the
``accessTokenUpdatedAt`` / ``_nativeCredentialCheckedAt`` / ``_credentialRevision``
keys inside ``config_json``. ``_preparation_intent`` exists to abort when the
*publishing* intent changes during a long encode, but its comment already says a
token refresh is not an intent change - and the implementation did not honour
that for these fields.

Evidence that this was real: target 10801 (youtube, account 110) failed with
"Publishing intent changed during preprocessing" after a 16-minute encode; the
account was refreshed at 22:08:08, squarely inside that window, with
``_credentialRevision`` at 717.

The guard must keep its teeth: message, media selection, destination and account
status/auth_type still change the digest.
"""
import json

from scripts import preprocess_failed_targets as prep


def _state(**overrides):
    state = {
        "target": {
            "id": 10801,
            "status": "failed",
            "file_ref": "campaign_post:10800",
            "account_ref": "account:110",
            "checkpoint_json": json.dumps({"payload": {"message": "hello"}}),
            "schedule_at": "2026-11-30T00:00:00",
        },
        "account": {
            "id": 110,
            "status": 1,
            "auth_type": "oauth",
            "profile_id": 4,
            "last_checked_at": "2026-11-30T20:00:00",
            "config_json": json.dumps({
                "channelId": "UC0APXUHKspMvS91CJ18qWzQ",
                "accessTokenUpdatedAt": "2026-11-30T20:00:00",
                "_nativeCredentialCheckedAt": "2026-11-30T20:00:00",
                "_lastTokenSelfCheckAt": "2026-11-30T20:00:00",
                "_credentialRevision": 700,
                "_nativeCredentialState": "verified",
            }),
        },
        "job": {"id": 1, "platform": "youtube",
                "payload_json": json.dumps({"message": "hello", "title": "Surgery recovery"})},
        "policy": {"provider": "native"},
    }
    state.update(overrides)
    return state


def test_credential_maintenance_churn_does_not_change_the_intent():
    before = prep._preparation_intent(_state())
    after_state = _state()
    after_state["account"]["last_checked_at"] = "2026-11-30T22:08:08"
    cfg = json.loads(after_state["account"]["config_json"])
    cfg.update({
        "accessTokenUpdatedAt": "2026-11-30T22:08:08+00:00",
        "_nativeCredentialCheckedAt": "2026-11-30T22:08:08",
        "_lastTokenSelfCheckAt": "2026-11-30T22:08:08",
        "_credentialRevision": 717,
        "_nativeCredentialState": "verified",
    })
    after_state["account"]["config_json"] = json.dumps(cfg)
    assert prep._preparation_intent(after_state) == before


def test_a_changed_message_still_changes_the_intent():
    before = prep._preparation_intent(_state())
    after = _state()
    after["job"]["payload_json"] = json.dumps({"message": "EDITED COPY", "title": "Surgery recovery"})
    assert prep._preparation_intent(after) != before


def test_a_changed_media_selection_still_changes_the_intent():
    before = prep._preparation_intent(_state())
    after = _state()
    after["target"]["file_ref"] = "campaign_post:99999"
    assert prep._preparation_intent(after) != before


def test_a_changed_destination_still_changes_the_intent():
    before = prep._preparation_intent(_state())
    after = _state()
    after["target"]["account_ref"] = "account:128"
    assert prep._preparation_intent(after) != before


def test_a_disabled_account_still_changes_the_intent():
    before = prep._preparation_intent(_state())
    after = _state()
    after["account"]["status"] = 0
    assert prep._preparation_intent(after) != before


def test_a_reauthorised_account_still_changes_the_intent():
    before = prep._preparation_intent(_state())
    after = _state()
    after["account"]["auth_type"] = "manual"
    assert prep._preparation_intent(after) != before


def test_the_pending_branch_stays_fully_strict():
    before_state = _state()
    before_state["target"]["status"] = "pending"
    after_state = _state()
    after_state["target"]["status"] = "pending"
    after_state["account"]["last_checked_at"] = "2026-11-30T22:08:08"
    assert prep._preparation_intent(after_state) != prep._preparation_intent(before_state)
