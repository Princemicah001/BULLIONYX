from gie.scoring import score_document, WEIGHTS


def test_weights_sum_to_one():
    assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9


def test_gold_research_scores_relevance():
    score = score_document({
        "title": "Gold price and US real interest rates",
        "author": "Researcher",
        "published_at": "2024-01-01",
        "doi": "10.1000/example",
        "authority_base": 95,
        "document_type": "peer_reviewed_article",
    }, ("This empirical study presents methodology, data, regression, results, references, "
        "robustness tests and an out-of-sample model of the relationship between gold prices, "
        "real yields, the US dollar, inflation and Federal Reserve monetary policy. ") * 30)
    assert score["total"] > 65
    assert score["components"]["relevance"] > 50
    assert score["recommendation"] in {"accept_for_human_review", "review"}


def test_low_relevance_is_not_promoted_as_high_quality():
    score = score_document({"title": "A gardening guide", "authority_base": 20}, "Plants need water and sunlight." * 20)
    assert score["components"]["relevance"] < 40
    assert score["total"] < 50


def test_scoring_confidence_is_metadata_completeness_not_profit_probability():
    score = score_document({"title": "Gold research", "source_category": "scholarly"}, "Gold price study. " * 200)
    assert score["scoring_confidence"]["label"] in {"low", "medium", "high"}
    assert "not factual certainty" in score["scoring_confidence"]["meaning"]
