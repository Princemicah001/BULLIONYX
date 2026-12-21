import pytest

from gie.rights import (
    is_supported_open_license_url,
    validate_rights_decision,
)


def test_open_license_allowlist_accepts_cc_by_sa_and_cc0():
    assert is_supported_open_license_url("https://creativecommons.org/licenses/by/4.0/")
    assert is_supported_open_license_url("https://creativecommons.org/licenses/by-sa/4.0/")
    assert is_supported_open_license_url("https://creativecommons.org/publicdomain/zero/1.0/")


def test_open_license_allowlist_rejects_nc_nd_and_http():
    assert not is_supported_open_license_url("https://creativecommons.org/licenses/by-nc/4.0/")
    assert not is_supported_open_license_url("https://creativecommons.org/licenses/by-nc-nd/4.0/")
    assert not is_supported_open_license_url("http://creativecommons.org/licenses/by/4.0/")


def test_cleared_rights_require_a_source_evidence_url_and_review_note():
    with pytest.raises(ValueError, match="evidence URL"):
        validate_rights_decision(
            "approved_internal_indexing",
            "Reviewed",
            None,
            None,
        )
    with pytest.raises(ValueError, match="reviewer note"):
        validate_rights_decision(
            "permission_granted",
            None,
            "https://publisher.example/terms",
            None,
        )


def test_open_license_state_requires_an_allowlisted_exact_license_url():
    with pytest.raises(ValueError, match="allowlisted"):
        validate_rights_decision(
            "open_license_verified",
            "Publisher licence page checked",
            "https://publisher.example/article",
            "https://creativecommons.org/licenses/by-nc-nd/4.0/",
        )
    validate_rights_decision(
        "open_license_verified",
        "Publisher licence page checked",
        "https://publisher.example/article",
        "https://creativecommons.org/licenses/by/4.0/",
    )


def test_non_cleared_pending_state_does_not_require_evidence():
    validate_rights_decision(
        "pending_human_review",
        None,
        None,
        None,
    )
