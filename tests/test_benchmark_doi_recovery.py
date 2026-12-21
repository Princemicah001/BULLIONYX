import pytest

from gie.benchmark_doi_recovery import (
    candidate_from_crossref,
    candidate_from_openalex,
    is_supported_open_license,
)


def test_supported_open_licences_are_strictly_allowlisted():
    assert is_supported_open_license("https://creativecommons.org/licenses/by/4.0/")
    assert is_supported_open_license("https://creativecommons.org/licenses/by-sa/4.0/")
    assert is_supported_open_license("https://creativecommons.org/publicdomain/zero/1.0/")
    assert not is_supported_open_license("https://creativecommons.org/licenses/by-nc/4.0/")
    assert not is_supported_open_license("https://creativecommons.org/licenses/by-nc-nd/4.0/")
    assert not is_supported_open_license("http://creativecommons.org/licenses/by/4.0/")


def test_openalex_recovery_selects_a_pdf_only_with_supported_license():
    candidate = candidate_from_openalex("10.3390/economies12090229", {
        "id": "https://openalex.org/W123",
        "doi": "https://doi.org/10.3390/economies12090229",
        "title": "Gold and exchange rates",
        "publication_year": 2024,
        "type": "article",
        "authorships": [],
        "open_access": {"is_oa": True},
        "abstract_inverted_index": {"Gold": [0], "responds": [1]},
        "primary_location": {
            "landing_page_url": "https://www.mdpi.com/2227-7099/12/9/229",
            "pdf_url": "https://www.mdpi.com/2227-7099/12/9/229/pdf",
            "license": "cc-by",
            "source": {"display_name": "Economies", "homepage_url": "https://www.mdpi.com"},
        },
        "locations": [],
    })

    assert candidate.doi == "10.3390/economies12090229"
    assert candidate.url.endswith("/pdf")
    assert candidate.licence_url == "https://creativecommons.org/licenses/by/4.0/"
    assert candidate.metadata["full_text_available"] is True
    assert candidate.metadata["discovery_method"] == "openalex_api"


def test_openalex_does_not_select_a_restricted_pdf():
    candidate = candidate_from_openalex("10.1000/restricted", {
        "id": "https://openalex.org/W456",
        "doi": "https://doi.org/10.1000/restricted",
        "title": "Restricted paper",
        "publication_year": 2020,
        "type": "article",
        "authorships": [],
        "open_access": {"is_oa": True},
        "primary_location": {
            "landing_page_url": "https://publisher.example/article",
            "pdf_url": "https://publisher.example/article.pdf",
            "license": "cc-by-nc-nd",
            "source": {"display_name": "Publisher"},
        },
        "locations": [],
    })

    assert candidate.url == "https://doi.org/10.1000/restricted"
    assert candidate.metadata["full_text_available"] is False
    assert "pdf_url" not in candidate.metadata
    assert candidate.licence_url is None


def test_openalex_doi_mismatch_is_rejected():
    with pytest.raises(ValueError, match="DOI mismatch"):
        candidate_from_openalex("10.1000/expected", {
            "doi": "https://doi.org/10.1000/other",
            "title": "Wrong work",
        })


def test_crossref_recovery_uses_only_explicit_licensed_pdf_links():
    candidate = candidate_from_crossref("10.3390/economies12090229", {
        "DOI": "10.3390/economies12090229",
        "title": ["Gold and exchange rates"],
        "author": [{"given": "A", "family": "Researcher"}],
        "published-print": {"date-parts": [[2024, 9, 1]]},
        "abstract": "<jats:p>Abstract text.</jats:p>",
        "URL": "https://doi.org/10.3390/economies12090229",
        "link": [{
            "URL": "https://publisher.example/article.pdf",
            "content-type": "application/pdf",
        }],
        "license": [{"URL": "https://creativecommons.org/licenses/by/4.0/"}],
    })

    assert candidate.url.endswith(".pdf")
    assert candidate.metadata["full_text_available"] is True
    assert candidate.licence_url == "https://creativecommons.org/licenses/by/4.0/"


def test_crossref_recovery_keeps_unlicensed_items_metadata_only():
    candidate = candidate_from_crossref("10.1000/restricted", {
        "DOI": "10.1000/restricted",
        "title": ["Restricted paper"],
        "author": [],
        "URL": "https://doi.org/10.1000/restricted",
        "link": [{
            "URL": "https://publisher.example/article.pdf",
            "content-type": "application/pdf",
        }],
        "license": [],
    })

    assert candidate.url == "https://doi.org/10.1000/restricted"
    assert candidate.metadata["full_text_available"] is False
    assert "pdf_link" not in candidate.metadata
