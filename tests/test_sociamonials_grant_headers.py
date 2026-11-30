"""Honour the two safe upload headers, refuse every credential-bearing one.

Target 7650 (Twitter via Sociamonials) failed with "Upload grant requests
unsupported headers; no credentials will be forwarded" because the provider's
grant required ``Content-Length`` alongside ``Content-Type``, and the guard
accepted *only* content-type. Both are set by this process and neither is a
credential, so accepting them cannot leak anything - while authorization,
cookie and x-* headers must stay refused.
"""
import pytest

from myUtils import sociamonials_fallback as sf


def _grant(**over):
    grant = {
        "upload_id": 1,
        "workspace_registration_id": 7,
        "method": "PUT",
        "media_type": "video",
        "mode": "single",
        "max_bytes": 1000,
        "expires_at": "2099-01-01T00:00:00Z",
        "required_headers": {"Content-Type": "video/mp4"},
    }
    grant.update(over)
    return grant


def test_content_type_only_is_accepted():
    sf._validate_grant(_grant(), ws="7", kind="video", size=10)


def test_content_length_is_accepted():
    sf._validate_grant(_grant(required_headers={"Content-Type": "video/mp4",
                                                "Content-Length": "10"}),
                       ws="7", kind="video", size=10)


def test_authorization_header_is_still_refused():
    with pytest.raises(sf.SociamonialsFallbackError) as exc:
        sf._validate_grant(_grant(required_headers={"Authorization": "Bearer x"}),
                           ws="7", kind="video", size=10)
    assert "unsupported headers" in str(exc.value)


def test_cookie_header_is_still_refused():
    with pytest.raises(sf.SociamonialsFallbackError):
        sf._validate_grant(_grant(required_headers={"Cookie": "a=b"}),
                           ws="7", kind="video", size=10)


def test_unknown_custom_header_is_still_refused():
    with pytest.raises(sf.SociamonialsFallbackError):
        sf._validate_grant(_grant(required_headers={"x-ms-blob-type": "BlockBlob"}),
                           ws="7", kind="video", size=10)


def test_a_plain_sequence_of_safe_names_is_accepted():
    """The provider returns required_headers as a list, not a mapping."""
    sf._validate_grant(_grant(required_headers=["Content-Type", "Content-Length"]),
                       ws="7", kind="video", size=10)


def test_a_sequence_containing_a_credential_is_refused():
    with pytest.raises(sf.SociamonialsFallbackError) as exc:
        sf._validate_grant(_grant(required_headers=["Content-Type", "Authorization"]),
                           ws="7", kind="video", size=10)
    assert "authorization" in str(exc.value.details.get("unexpectedHeaders", []))


def test_absent_required_headers_are_accepted():
    sf._validate_grant(_grant(required_headers=None), ws="7", kind="video", size=10)


def test_an_unparsable_required_headers_value_is_refused():
    with pytest.raises(sf.SociamonialsFallbackError):
        sf._validate_grant(_grant(required_headers=42), ws="7", kind="video", size=10)
