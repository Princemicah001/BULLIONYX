import pytest

from gie.rerank import reciprocal_rank_fusion


def test_rrf_promotes_results_ranked_well_by_both_retrievers():
    vector = [
        {"id": 1, "title": "vector first", "vector_score": 0.9},
        {"id": 2, "title": "both strong", "vector_score": 0.8},
    ]
    lexical = [
        {"id": 2, "title": "both strong", "text_score": 0.7},
        {"id": 3, "title": "text first", "text_score": 0.6},
    ]
    result = reciprocal_rank_fusion(vector, lexical, k=60)
    assert result[0]["id"] == 2
    assert result[0]["combined_score"] > result[1]["combined_score"]
    assert result[0]["vector_rank"] == 2
    assert result[0]["text_rank"] == 1


def test_rrf_rejects_invalid_weights():
    with pytest.raises(ValueError):
        reciprocal_rank_fusion([], [], vector_weight=0, text_weight=0)
