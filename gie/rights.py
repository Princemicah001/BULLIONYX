"""Shared validation for auditable document-rights review decisions."""
from __future__ import annotations

import re
from urllib.parse import urlsplit


RIGHTS_CLEARED_STATES = {
    "approved_internal_indexing",
    "public_domain",
    "open_license_verified",
    "permission_granted",
}


def is_https_url(value: str | None) -> bool:
    if not value:
        return False
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    return parsed.scheme.lower() == "https" and bool(parsed.netloc)


def is_supported_open_license_url(value: str | None) -> bool:
    """Recognise only CC BY, CC BY-SA and CC0 URLs accepted by the crawler."""
    if not is_https_url(value):
        return False
    parsed = urlsplit(str(value).strip())
    if (parsed.hostname or "").lower() != "creativecommons.org":
        return False
    path = parsed.path.rstrip("/")
    return bool(
        re.fullmatch(r"/licenses/(?:by|by-sa)/(?:1\.0|2\.0|2\.5|3\.0|4\.0)(?:/legalcode)?", path)
        or re.fullmatch(r"/publicdomain/zero/1\.0(?:/legalcode)?|/licenses/zero/1\.0(?:/legalcode)?", path)
    )


def validate_rights_decision(
    rights_review: str,
    rights_notes: str | None,
    evidence_url: str | None,
    evidence_license_url: str | None,
) -> None:
    if rights_review in RIGHTS_CLEARED_STATES:
        if not rights_notes or not rights_notes.strip():
            raise ValueError("A reviewer note is required for a cleared rights state")
        if not is_https_url(evidence_url):
            raise ValueError("A public HTTPS rights evidence URL is required")
    if evidence_url and not is_https_url(evidence_url):
        raise ValueError("Rights evidence URL must be an absolute HTTPS URL")
    if evidence_license_url and not is_https_url(evidence_license_url):
        raise ValueError("Rights licence URL must be an absolute HTTPS URL")
    if rights_review == "open_license_verified":
        if not is_supported_open_license_url(evidence_license_url):
            raise ValueError(
                "open_license_verified requires an allowlisted CC BY, CC BY-SA or CC0 licence URL"
            )
