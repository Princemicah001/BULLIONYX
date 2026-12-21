import json

import pytest

from gie import evaluation


def test_normalize_doi_removes_doi_prefix_and_url():
    assert evaluation.normalize_doi(" DOI: https://doi.org/10.1016/ABC.2020.001 ") == "10.1016/abc.2020.001"


def test_document_ranking_metrics_are_calculated_at_document_level():
    metrics = evaluation._case_metrics(
        ["10.1000/irrelevant", "10.1000/relevant", "10.1000/other"],
        {"10.1000/relevant"},
        top_k=4,
    )

    assert metrics["hit"] is True
    assert metrics["first_relevant_rank"] == 2
    assert metrics["precision_at_k"] == 0.25
    assert metrics["recall_at_k"] == 1.0
    assert metrics["reciprocal_rank"] == 0.5
    assert metrics["ndcg_at_k"] == pytest.approx(1 / 1.5849625007)


def test_evaluation_separates_missing_corpus_documents_from_ranking_failures(tmp_path, monkeypatch):
    dataset = tmp_path / "benchmark.jsonl"
    dataset.write_text(
        "\n".join([
            json.dumps({
                "topic": "present",
                "question": "Question with indexed answer",
                "expected_dois": ["10.1000/present"],
            }),
            json.dumps({
                "topic": "missing",
                "question": "Question whose paper is not indexed",
                "expected_dois": ["10.1000/missing"],
            }),
        ]),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        evaluation,
        "_indexed_corpus_dois",
        lambda: {"10.1000/present"},
    )

    def ranked(question, top_k):
        if question == "Question with indexed answer":
            return ["10.1000/present"], ["Relevant paper"]
        return [], []

    monkeypatch.setattr(evaluation, "_ranked_document_dois", ranked)

    result = evaluation.evaluate_retrieval(dataset, top_k=4)

    assert result["questions"] == 2
    assert result["evaluated_questions"] == 1
    assert result["questions_without_indexed_relevant_documents"] == 1
    assert result["corpus_doi_coverage"] == 0.5
    assert result["hit_rate_at_k"] == 1.0
    assert result["end_to_end_hit_rate_at_k"] == 0.5
    assert result["per_question"][0]["hit"] is True
    assert result["per_question"][1]["hit"] is None
    assert result["per_question"][1]["expected_dois_missing_from_index"] == ["10.1000/missing"]


def test_evaluation_rejects_invalid_or_empty_expected_doi_lists(tmp_path):
    dataset = tmp_path / "invalid.jsonl"
    dataset.write_text(
        json.dumps({"question": "Bad case", "expected_dois": ["not a DOI"]}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no valid DOI"):
        evaluation.evaluate_retrieval(dataset)


def test_empty_evaluation_dataset_is_rejected(tmp_path):
    dataset = tmp_path / "empty.jsonl"
    dataset.write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="empty"):
        evaluation.evaluate_retrieval(dataset)



def test_benchmark_ranking_ignores_metadata_only_leads(monkeypatch):
    monkeypatch.setattr(
        evaluation,
        "retrieve",
        lambda question, top_k: [
            {
                "document_id": "catalogue",
                "doi": "10.1000/catalogue",
                "title": "Metadata-only paper",
                "evidence_scope": "metadata_only",
            },
            {
                "document_id": "abstract",
                "doi": "10.1000/abstract",
                "title": "Abstract-backed paper",
                "evidence_scope": "abstract_only",
            },
        ],
    )
    dois, titles = evaluation._ranked_document_dois("gold and real yields", 8)
    assert dois == ["10.1000/abstract"]
    assert titles == ["Abstract-backed paper"]
