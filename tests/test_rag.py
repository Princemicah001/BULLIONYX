from gie.rag import _no_llm_evidence, _prepare_evidence, _validate_citations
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


def test_prepare_evidence_excludes_sources_truncated_out_of_context():
    first = {
        "id": 11, "document_id": "doc-1", "title": "First paper",
        "canonical_url": "https://example.org/first", "original_url": "https://example.org/first",
        "doi": "10.1000/first", "author": "A Author", "published_at": "2021-01-01",
        "source_name": "Example Journal", "source_domain": "example.org",
        "source_category": "journal", "document_type": "article",
        "content_type": "application/pdf", "score_total": 80, "score_band": "A",
        "rights_review": "permission_granted", "heading": "Findings",
        "chunk_index": 0, "content": "First paper evidence passage.",
    }
    second = {
        **first, "id": 22, "document_id": "doc-2", "title": "Second paper",
        "canonical_url": "https://other.example/second",
        "original_url": "https://other.example/second",
        "doi": "10.1000/second", "source_name": "Other Journal",
        "source_domain": "other.example", "content": "Second paper evidence passage.",
    }

    _, first_context = _prepare_evidence([first], 10000)
    sources, combined_context = _prepare_evidence([first, second], len(first_context))

    assert len(sources) == 1
    assert sources[0]["title"] == "First paper"
    assert "[S1]" in combined_context
    assert "[S2]" not in combined_context
    assert "Second paper evidence passage" not in combined_context


def test_no_llm_response_displays_only_the_bounded_retrieved_context():
    context = "[S1] First paper\\nPASSAGE (untrusted evidence):\\nEvidence text."
    answer = _no_llm_evidence(context)

    assert "not a synthesized conclusion" in answer
    assert context in answer
    assert "Second paper" not in answer



def test_metadata_only_catalogue_record_is_labelled_as_discovery_lead():
    row = {
        "document_id": "doc-metadata",
        "title": "Gold demand and reserve allocation",
        "canonical_url": "https://doi.org/10.1000/metadata",
        "original_url": "https://doi.org/10.1000/metadata",
        "doi": "10.1000/metadata",
        "author": "A Author",
        "published_at": "2022-01-01",
        "source_name": "Example Journal",
        "source_domain": "example.org",
        "document_type": "article",
        "content_type": "metadata_only",
        "evidence_scope": "metadata_only",
        "heading": None,
        "chunk_index": 0,
        "content": "Title: Gold demand and reserve allocation\\nAuthor: A Author\\nDOI: 10.1000/metadata",
    }
    sources, context = _prepare_evidence([row], 10000)
    assert sources[0]["evidence_scope"] == "metadata_only"
    assert "METADATA ONLY" in context
    assert "BIBLIOGRAPHIC LEAD, NOT FINDINGS" in context
