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


def test_vecm_table_annotation_preserves_row_and_equation_column_alignment():
    from gie.rag import _vecm_table_annotation

    passage = (
        "Error Correction: D(KURS) D(INFLASIIDN) D(INFLASIAS) D(BIRATE) D(FEDRATE) "
        "CointEq1 0.000650 -0.005544 -0.002904 0.000564 -0.001140 "
        "(0.00116) (0.00188) (0.00100) (0.00071) (0.00059) "
        "[0.56188] [-2.94842] [-2.91657] [0.79152] [-1.92642] "
        "D(KURS(-1)) -0.335601 0.023968 0.011996 0.142111 0.205583 "
        "(0.16809) (0.27338) (0.14477) (0.10351) (0.08600) "
        "[-1.99659] [0.08767] [0.08286] [1.37296] [2.39052] "
        "D(INFLASIIDN(-1)) 0.106215 -0.175645 0.067284 0.024030 0.055696 "
        "(0.09396) (0.15282) (0.08093) (0.05786) (0.04807) "
        "[1.13042] [-1.14937] [0.83139] [0.41531] [1.15855] "
        "D(INFLASIAS(-1)) 0.044861 -0.333907 -0.386245 0.072741 -0.032727 "
        "(0.20586) (0.33482) (0.17731) (0.12677) (0.10533) "
        "[0.21792] [-0.99727] [-2.17833] [0.57381] [-0.31072] "
        "D(BIRATE(-1)) -0.024848 0.434242 0.014375 0.135322 -0.132469 "
        "(0.28117) (0.45730) (0.24217) (0.17314) (0.14386) "
        "[-0.08837] [0.94958] [0.05936] [0.78156] [-0.92084] "
        "D(FEDRATE(-1)) 0.212935 0.497859 0.214084 0.347075 0.780078 "
        "(0.26679) (0.43391) (0.22979) (0.16429) (0.13650) "
        "[0.79814] [1.14738] [0.93166] [2.11261] [5.71491]"
    )

    mapped = _vecm_table_annotation(passage)

    assert mapped is not None
    assert "Row COINTEQ1: D(KURS): coefficient=0.000650" in mapped
    assert (
        "Row D(INFLASIIDN(-1)): D(KURS): coefficient=0.106215; "
        "standard_error=0.09396; t_statistic=1.13042"
    ) in mapped
    assert (
        "Row D(INFLASIAS(-1)): D(KURS): coefficient=0.044861; "
        "standard_error=0.20586; t_statistic=0.21792"
    ) in mapped
    assert (
        "Row D(BIRATE(-1)): D(KURS): coefficient=-0.024848; "
        "standard_error=0.28117; t_statistic=-0.08837"
    ) in mapped
    assert (
        "Row D(FEDRATE(-1)): D(KURS): coefficient=0.212935; "
        "standard_error=0.26679; t_statistic=0.79814"
    ) in mapped
    assert "D(INFLASIIDN): coefficient=-0.005544" in mapped



def test_deterministic_vecm_answer_uses_requested_equation_column_and_predictor_rows():
    from gie.rag import _deterministic_vecm_table_answer

    passage = (
        "Error Correction: D(KURS) D(INFLASIIDN) D(INFLASIAS) D(BIRATE) D(FEDRATE) "
        "CointEq1 0.000650 -0.005544 -0.002904 0.000564 -0.001140 "
        "(0.00116) (0.00188) (0.00100) (0.00071) (0.00059) "
        "[0.56188] [-2.94842] [-2.91657] [0.79152] [-1.92642] "
        "D(KURS(-1)) -0.335601 0.023968 0.011996 0.142111 0.205583 "
        "(0.16809) (0.27338) (0.14477) (0.10351) (0.08600) "
        "[-1.99659] [0.08767] [0.08286] [1.37296] [2.39052] "
        "D(INFLASIIDN(-1)) 0.106215 -0.175645 0.067284 0.024030 0.055696 "
        "(0.09396) (0.15282) (0.08093) (0.05786) (0.04807) "
        "[1.13042] [-1.14937] [0.83139] [0.41531] [1.15855] "
        "D(INFLASIAS(-1)) 0.044861 -0.333907 -0.386245 0.072741 -0.032727 "
        "(0.20586) (0.33482) (0.17731) (0.12677) (0.10533) "
        "[0.21792] [-0.99727] [-2.17833] [0.57381] [-0.31072] "
        "D(BIRATE(-1)) -0.024848 0.434242 0.014375 0.135322 -0.132469 "
        "(0.28117) (0.45730) (0.24217) (0.17314) (0.14386) "
        "[-0.08837] [0.94958] [0.05936] [0.78156] [-0.92084] "
        "D(FEDRATE(-1)) 0.212935 0.497859 0.214084 0.347075 0.780078 "
        "(0.26679) (0.43391) (0.22979) (0.16429) (0.13650) "
        "[0.79814] [1.14738] [0.93166] [2.11261] [5.71491]"
    )
    rows = [{"content": passage, "chunk_index": 17, "document_id": "doc-1"}]
    sources = [{"label": "S1", "title": "Example VECM paper"}]

    answer = _deterministic_vecm_table_answer(
        "Report the four macroeconomic lagged predictors in the D(KURS) equation in Table 4. "
        "Give each coefficient, t-statistic and 5% significance. Exclude D(KURS(-1)).",
        rows,
        sources,
    )

    assert answer is not None
    assert "| D(INFLASIIDN(-1)) | 0.106215 | 1.13042 | No |" in answer
    assert "| D(INFLASIAS(-1)) | 0.044861 | 0.21792 | No |" in answer
    assert "| D(BIRATE(-1)) | -0.024848 | -0.08837 | No |" in answer
    assert "| D(FEDRATE(-1)) | 0.212935 | 0.79814 | No |" in answer
    assert "0.023968" not in answer
    assert "0.011996" not in answer
    assert "0.142111" not in answer
    assert "0.205583" not in answer


def test_deterministic_vecm_answer_fails_closed_when_table_is_incomplete():
    from gie.rag import _deterministic_vecm_table_answer

    incomplete = (
        "Error Correction: D(KURS) D(INFLASIIDN) "
        "CointEq1 0.000650 -0.005544 (0.00116) (0.00188) [0.56188] [-2.94842] "
        "D(INFLASIIDN(-1)) 0.106215 -0.175645 (0.09396) (0.15282) [1.13042] [-1.14937]"
    )
    result = _deterministic_vecm_table_answer(
        "Extract the four macroeconomic lagged predictors from Table 4, with coefficients and t-statistics for the D(KURS) equation.",
        [{"content": incomplete, "chunk_index": 1}],
        [{"label": "S1"}],
    )
    assert result is not None
    assert "does not contain a complete, parseable set" in result
    assert "No numerical answer is generated" in result



def test_table_number_four_does_not_trigger_four_predictor_requirement():
    from gie.rag import _deterministic_vecm_table_answer

    partial_but_valid = (
        "Error Correction: D(KURS) D(INFLASIIDN) "
        "CointEq1 0.000650 -0.005544 (0.00116) (0.00188) [0.56188] [-2.94842] "
        "D(INFLASIIDN(-1)) 0.106215 -0.175645 (0.09396) (0.15282) [1.13042] [-1.14937]"
    )
    result = _deterministic_vecm_table_answer(
        "Extract the D(INFLASIIDN(-1)) coefficient and t-statistic for the D(KURS) equation in Table 4.",
        [{"content": partial_but_valid, "chunk_index": 1}],
        [{"label": "S1"}],
    )
    assert result is not None
    assert "0.106215" in result
    assert "1.13042" in result


def test_answer_uses_deterministic_vecm_path_without_calling_llm(monkeypatch):
    from types import SimpleNamespace
    import gie.rag as rag

    passage = (
        "Error Correction: D(KURS) D(INFLASIIDN) D(INFLASIAS) D(BIRATE) D(FEDRATE) "
        "CointEq1 0.000650 -0.005544 -0.002904 0.000564 -0.001140 "
        "(0.00116) (0.00188) (0.00100) (0.00071) (0.00059) "
        "[0.56188] [-2.94842] [-2.91657] [0.79152] [-1.92642] "
        "D(KURS(-1)) -0.335601 0.023968 0.011996 0.142111 0.205583 "
        "(0.16809) (0.27338) (0.14477) (0.10351) (0.08600) "
        "[-1.99659] [0.08767] [0.08286] [1.37296] [2.39052] "
        "D(INFLASIIDN(-1)) 0.106215 -0.175645 0.067284 0.024030 0.055696 "
        "(0.09396) (0.15282) (0.08093) (0.05786) (0.04807) "
        "[1.13042] [-1.14937] [0.83139] [0.41531] [1.15855] "
        "D(INFLASIAS(-1)) 0.044861 -0.333907 -0.386245 0.072741 -0.032727 "
        "(0.20586) (0.33482) (0.17731) (0.12677) (0.10533) "
        "[0.21792] [-0.99727] [-2.17833] [0.57381] [-0.31072] "
        "D(BIRATE(-1)) -0.024848 0.434242 0.014375 0.135322 -0.132469 "
        "(0.28117) (0.45730) (0.24217) (0.17314) (0.14386) "
        "[-0.08837] [0.94958] [0.05936] [0.78156] [-0.92084] "
        "D(FEDRATE(-1)) 0.212935 0.497859 0.214084 0.347075 0.780078 "
        "(0.26679) (0.43391) (0.22979) (0.16429) (0.13650) "
        "[0.79814] [1.14738] [0.93166] [2.11261] [5.71491]"
    )
    row = {
        "id": 17, "document_id": "doc-1", "title": "VECM paper",
        "canonical_url": "https://example.org/paper", "original_url": "https://example.org/paper",
        "doi": "10.1000/example", "author": "A Author", "published_at": "2025-01-01",
        "source_name": "Example Journal", "source_domain": "example.org",
        "source_category": "journal", "document_type": "article",
        "content_type": "application/pdf", "score_total": 80, "score_band": "A",
        "rights_review": "permission_granted", "evidence_scope": "full_text",
        "heading": "VECM results", "chunk_index": 17, "combined_score": 2.7,
        "content": passage,
    }

    monkeypatch.setattr(rag, "retrieve", lambda *args, **kwargs: [row])
    monkeypatch.setattr(
        "gie.config.get_settings",
        lambda: SimpleNamespace(rag_min_score=0.0, rag_context_char_limit=20000),
    )

    result = rag.answer(
        "Report the four macroeconomic lagged predictors in the D(KURS) equation in Table 4, "
        "with coefficients and t-statistics. Exclude D(KURS(-1))."
    )

    assert result["answer_method"] == "deterministic_vecm_table_extraction"
    assert result["llm_used"] is False
    assert result["citation_validation"]["validation_level"] == "deterministic_structured_table_extraction"
    assert "0.106215" in result["answer"]
    assert "0.044861" in result["answer"]
    assert "-0.024848" in result["answer"]
    assert "0.212935" in result["answer"]
    assert "0.023968" not in result["answer"]



def test_deterministic_vecm_table_answer_cites_document_that_contains_selected_table():
    from gie.rag import _deterministic_vecm_table_answer

    passage = (
        "Error Correction: D(KURS) D(INFLASIIDN) D(INFLASIAS) D(BIRATE) D(FEDRATE) "
        "CointEq1 0.000650 -0.005544 -0.002904 0.000564 -0.001140 "
        "(0.00116) (0.00188) (0.00100) (0.00071) (0.00059) "
        "[0.56188] [-2.94842] [-2.91657] [0.79152] [-1.92642] "
        "D(KURS(-1)) -0.335601 0.023968 0.011996 0.142111 0.205583 "
        "(0.16809) (0.27338) (0.14477) (0.10351) (0.08600) "
        "[-1.99659] [0.08767] [0.08286] [1.37296] [2.39052] "
        "D(INFLASIIDN(-1)) 0.106215 -0.175645 0.067284 0.024030 0.055696 "
        "(0.09396) (0.15282) (0.08093) (0.05786) (0.04807) "
        "[1.13042] [-1.14937] [0.83139] [0.41531] [1.15855] "
        "D(INFLASIAS(-1)) 0.044861 -0.333907 -0.386245 0.072741 -0.032727 "
        "(0.20586) (0.33482) (0.17731) (0.12677) (0.10533) "
        "[0.21792] [-0.99727] [-2.17833] [0.57381] [-0.31072] "
        "D(BIRATE(-1)) -0.024848 0.434242 0.014375 0.135322 -0.132469 "
        "(0.28117) (0.45730) (0.24217) (0.17314) (0.14386) "
        "[-0.08837] [0.94958] [0.05936] [0.78156] [-0.92084] "
        "D(FEDRATE(-1)) 0.212935 0.497859 0.214084 0.347075 0.780078 "
        "(0.26679) (0.43391) (0.22979) (0.16429) (0.13650) "
        "[0.79814] [1.14738] [0.93166] [2.11261] [5.71491]"
    )
    result = _deterministic_vecm_table_answer(
        "Extract the four macroeconomic lagged predictors from Table 4 in the D(KURS) equation.",
        [{"document_id": "second-paper", "content": passage, "chunk_index": 17}],
        [
            {"label": "S1", "document_id": "first-paper"},
            {"label": "S2", "document_id": "second-paper"},
        ],
    )

    assert result is not None
    assert "[S2]" in result
    assert "[S1]" not in result



def test_answer_falls_back_to_retrieved_evidence_when_groq_client_fails(monkeypatch):
    from types import SimpleNamespace
    import sys
    import gie.rag as rag

    row = {
        "id": 17,
        "document_id": "doc-1",
        "title": "Gold and real rates",
        "canonical_url": "https://example.org/paper",
        "original_url": "https://example.org/paper",
        "doi": "10.1000/example",
        "author": "A Author",
        "published_at": "2024-01-01",
        "source_name": "Example Journal",
        "source_domain": "example.org",
        "source_category": "journal",
        "document_type": "article",
        "content_type": "application/pdf",
        "score_total": 80,
        "score_band": "A",
        "rights_review": "permission_granted",
        "evidence_scope": "full_text",
        "heading": "Results",
        "chunk_index": 2,
        "combined_score": 0.9,
        "content": "The paper reports that real yields and gold returns are negatively associated in its sample.",
    }

    class BrokenOpenAI:
        def __init__(self, **kwargs):
            raise RuntimeError("simulated provider outage")

    monkeypatch.setattr(rag, "retrieve", lambda *args, **kwargs: [row])
    monkeypatch.setattr(
        "gie.config.get_settings",
        lambda: SimpleNamespace(
            rag_min_score=0.0,
            rag_context_char_limit=12000,
            llm_api_key="configured",
            llm_model="openai/gpt-oss-20b",
            llm_base_url="https://api.groq.com/openai/v1",
            rag_llm_timeout_seconds=10,
        ),
    )
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=BrokenOpenAI))

    result = rag.answer("Summarize the research evidence on gold and real yields.")

    assert result["answer_method"] == "retrieval_only_fallback"
    assert result["llm_attempted"] is True
    assert result["llm_used"] is False
    assert result["generation_error"] == "RuntimeError"
    assert "simulated provider outage" not in result["answer"]
    assert "retrieved passages" in result["answer"]
    assert result["citation_validation"]["claim_entailment_verified"] is False



def test_answer_metadata_uses_selected_table_document_citation(monkeypatch):
    from types import SimpleNamespace
    import gie.rag as rag

    first = {
        "id": 1, "document_id": "first-paper", "title": "General macro paper",
        "canonical_url": "https://example.org/first", "original_url": "https://example.org/first",
        "doi": "10.1000/first", "author": "First Author", "published_at": "2024-01-01",
        "source_name": "First Journal", "source_domain": "example.org",
        "source_category": "journal", "document_type": "article",
        "content_type": "application/pdf", "score_total": 80, "score_band": "A",
        "rights_review": "permission_granted", "evidence_scope": "full_text",
        "heading": "Introduction", "chunk_index": 1, "combined_score": 2.0,
        "content": "General background about macroeconomic variables.",
    }
    table = {
        **first,
        "id": 2, "document_id": "second-paper", "title": "Target VECM paper",
        "canonical_url": "https://example.org/second",
        "original_url": "https://example.org/second",
        "doi": "10.1000/second", "author": "Second Author",
        "source_name": "Second Journal", "heading": "VECM results",
        "chunk_index": 17, "combined_score": 1.8,
        "content": (
            "Error Correction: D(KURS) D(INFLASIIDN) D(INFLASIAS) D(BIRATE) D(FEDRATE) "
            "CointEq1 0.000650 -0.005544 -0.002904 0.000564 -0.001140 "
            "(0.00116) (0.00188) (0.00100) (0.00071) (0.00059) "
            "[0.56188] [-2.94842] [-2.91657] [0.79152] [-1.92642] "
            "D(KURS(-1)) -0.335601 0.023968 0.011996 0.142111 0.205583 "
            "(0.16809) (0.27338) (0.14477) (0.10351) (0.08600) "
            "[-1.99659] [0.08767] [0.08286] [1.37296] [2.39052] "
            "D(INFLASIIDN(-1)) 0.106215 -0.175645 0.067284 0.024030 0.055696 "
            "(0.09396) (0.15282) (0.08093) (0.05786) (0.04807) "
            "[1.13042] [-1.14937] [0.83139] [0.41531] [1.15855] "
            "D(INFLASIAS(-1)) 0.044861 -0.333907 -0.386245 0.072741 -0.032727 "
            "(0.20586) (0.33482) (0.17731) (0.12677) (0.10533) "
            "[0.21792] [-0.99727] [-2.17833] [0.57381] [-0.31072] "
            "D(BIRATE(-1)) -0.024848 0.434242 0.014375 0.135322 -0.132469 "
            "(0.28117) (0.45730) (0.24217) (0.17314) (0.14386) "
            "[-0.08837] [0.94958] [0.05936] [0.78156] [-0.92084] "
            "D(FEDRATE(-1)) 0.212935 0.497859 0.214084 0.347075 0.780078 "
            "(0.26679) (0.43391) (0.22979) (0.16429) (0.13650) "
            "[0.79814] [1.14738] [0.93166] [2.11261] [5.71491]"
        ),
    }

    monkeypatch.setattr(rag, "retrieve", lambda *args, **kwargs: [first, table])
    monkeypatch.setattr(
        "gie.config.get_settings",
        lambda: SimpleNamespace(rag_min_score=0.0, rag_context_char_limit=20000),
    )

    result = rag.answer(
        "Report the four macroeconomic lagged predictors in the D(KURS) equation in Table 4."
    )

    assert result["sources"][0]["label"] == "S1"
    assert result["sources"][1]["label"] == "S2"
    assert result["citation_validation"]["used_labels"] == ["S2"]
    assert result["citation_validation"]["valid"] is True
    assert result["citation_validation"]["claim_entailment_verified"] is True



def test_vecm_significance_threshold_is_not_borrowed_from_another_document():
    from gie.rag import _deterministic_vecm_table_answer

    first_document = {
        "document_id": "first-paper",
        "content": "This unrelated paper reports a critical value of t [1.75].",
    }
    second_document = {
        "document_id": "second-paper",
        "chunk_index": 17,
        "content": (
            "Error Correction: D(KURS) D(INFLASIIDN) D(INFLASIAS) D(BIRATE) D(FEDRATE) "
            "CointEq1 0.000650 -0.005544 -0.002904 0.000564 -0.001140 "
            "(0.00116) (0.00188) (0.00100) (0.00071) (0.00059) "
            "[0.56188] [-2.94842] [-2.91657] [0.79152] [-1.92642] "
            "D(KURS(-1)) -0.335601 0.023968 0.011996 0.142111 0.205583 "
            "(0.16809) (0.27338) (0.14477) (0.10351) (0.08600) "
            "[-1.99659] [0.08767] [0.08286] [1.37296] [2.39052] "
            "D(INFLASIIDN(-1)) 0.106215 -0.175645 0.067284 0.024030 0.055696 "
            "(0.09396) (0.15282) (0.08093) (0.05786) (0.04807) "
            "[1.13042] [-1.14937] [0.83139] [0.41531] [1.15855] "
            "D(INFLASIAS(-1)) 0.044861 -0.333907 -0.386245 0.072741 -0.032727 "
            "(0.20586) (0.33482) (0.17731) (0.12677) (0.10533) "
            "[0.21792] [-0.99727] [-2.17833] [0.57381] [-0.31072] "
            "D(BIRATE(-1)) -0.024848 0.434242 0.014375 0.135322 -0.132469 "
            "(0.28117) (0.45730) (0.24217) (0.17314) (0.14386) "
            "[-0.08837] [0.94958] [0.05936] [0.78156] [-0.92084] "
            "D(FEDRATE(-1)) 0.212935 0.497859 0.214084 0.347075 0.780078 "
            "(0.26679) (0.43391) (0.22979) (0.16429) (0.13650) "
            "[0.79814] [1.14738] [0.93166] [2.11261] [5.71491]"
        ),
    }

    answer = _deterministic_vecm_table_answer(
        "Extract the four macroeconomic lagged predictors in the D(KURS) equation from Table 4.",
        [first_document, second_document],
        [
            {"label": "S1", "document_id": "first-paper"},
            {"label": "S2", "document_id": "second-paper"},
        ],
    )

    assert answer is not None
    assert "conventional two-sided 5% threshold of approximately ±1.96" in answer
    assert "±1.75" not in answer
    assert "[S2]" in answer
