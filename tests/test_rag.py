from gie.rag import _prepare_evidence, _validate_citations
from gie.evaluation import normalize_doi


def test_prepare_evidence_reuses_one_source_label_for_multiple_chunks():
    rows = [
        {
            "document_id": "doc-1", "title": "Gold and real rates", "canonical_url": "https://example.org/paper",
            "original_url": "https://example.org/paper", "doi": "10.1000/example", "author": "A Author",
            "published_at": "2019-01-01", "source_name": "Example Journal", "source_domain": "example.org",
            "source_category": "journal", "document_type": "article", "score_total": 80, "score_band": "A",
            "rights_review": "open_license_verified", "heading": "Results", "chunk_index": 0,
            "content": "The first passage reports an empirical result.",
        },
        {
            "document_id": "doc-1", "title": "Gold and real rates", "canonical_url": "https://example.org/paper",
            "original_url": "https://example.org/paper", "doi": "10.1000/example", "author": "A Author",
            "published_at": "2019-01-01", "source_name": "Example Journal", "source_domain": "example.org",
            "source_category": "journal", "document_type": "article", "score_total": 80, "score_band": "A",
            "rights_review": "open_license_verified", "heading": "Limitations", "chunk_index": 1,
            "content": "The second passage reports limitations.",
        },
    ]
    sources, context = _prepare_evidence(rows, 10000)
    assert len(sources) == 1
    assert sources[0]["label"] == "S1"
    assert context.count("[S1]") == 2
    assert "empirical result" in context and "limitations" in context


def test_unknown_citation_labels_are_flagged_and_replaced():
    text, unknown = _validate_citations("The paper says this [S1], and more [S9].", {"S1"})
    assert unknown == ["S9"]
    assert "[S1]" in text
    assert "[unverified citation]" in text


def test_doi_normalization_handles_doi_url_and_case():
    assert normalize_doi("https://doi.org/10.1016/J.INTFIN.2018.12.014") == "10.1016/j.intfin.2018.12.014"


def test_metadata_only_records_are_labelled_abstract_only():
    row = {
        "document_id": "doc-abstract", "title": "Gold and real rates",
        "canonical_url": "https://example.org/abstract", "original_url": "https://example.org/abstract",
        "doi": "10.1000/abstract", "author": "A Author", "published_at": "2020-01-01",
        "source_name": "Example Journal", "source_domain": "example.org",
        "source_category": "journal", "document_type": "article", "content_type": "metadata_only",
        "score_total": 70, "score_band": "B", "rights_review": "open_license_verified",
        "heading": "Abstract", "chunk_index": 0, "content": "The abstract reports a study of gold and interest rates."
    }
    sources, context = _prepare_evidence([row], 10000)
    assert sources[0]["evidence_scope"] == "abstract_only"
    assert "ABSTRACT ONLY" in context
