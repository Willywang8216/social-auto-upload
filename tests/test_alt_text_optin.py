"""Losing alt text must be an explicit, recorded decision rather than a dead end."""
import pytest

from myUtils import publish_admission as admission


def _artifact():
    return {"local_path": "/tmp/x.jpg", "artifact_kind": "image",
            "metadata": {"width": 100, "height": 100}}


def _payload(accept):
    payload = {"message": "hello", "artifacts": [_artifact()],
               "draft": {"message": "hello", "altText": "a described image"}}
    if accept:
        payload["acceptAltTextLoss"] = True
    return payload


def test_alt_text_loss_is_refused_without_the_opt_in():
    with pytest.raises(Exception) as exc:
        admission.validate_intent(_payload(False), platform="twitter", effective_provider="direct")
    assert "altText" in str(exc.value) or "alt_text" in str(exc.value)


def test_alt_text_loss_is_accepted_with_the_opt_in():
    # No exception once the operator has explicitly accepted losing the alt text.
    admission.validate_intent(_payload(True), platform="twitter", effective_provider="direct")
