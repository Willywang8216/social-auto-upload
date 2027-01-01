import pytest

from myUtils import media_size


def test_byte_facts_uses_mib_for_the_legacy_display_column():
    assert media_size.byte_facts(64_377) == {"size_bytes": 64_377, "filesize": 0.06}
    assert media_size.byte_facts(2 * 1024 * 1024) == {
        "size_bytes": 2 * 1024 * 1024, "filesize": 2.0
    }


@pytest.mark.parametrize("value", [0, -1, None, 1.5, "10", True])
def test_byte_facts_rejects_non_positive_or_non_integer(value):
    with pytest.raises(media_size.InvalidSize):
        media_size.byte_facts(value)


def test_expected_size_bytes_prefers_size_bytes():
    assert media_size.expected_size_bytes({"size_bytes": 10, "filesize": 999}) == 10


def test_expected_size_bytes_ignores_fractional_mib_but_measures_the_file(tmp_path):
    path = tmp_path / "source.png"
    path.write_bytes(b"x" * 64_377)
    assert media_size.expected_size_bytes({"size_bytes": None, "filesize": 0.06}, path) == 64_377
    assert media_size.expected_size_bytes({"size_bytes": None, "filesize": 0.06}, None) is None


def test_expected_size_bytes_accepts_integral_legacy_bytes_only_when_they_match(tmp_path):
    path = tmp_path / "source.png"
    path.write_bytes(b"x" * 64_377)
    assert media_size.expected_size_bytes({"size_bytes": None, "filesize": 64_377}, path) == 64_377
    assert media_size.expected_size_bytes({"size_bytes": None, "filesize": 64_378}, path) == 64_377
