from gie.search import broad_search_terms, broad_tsquery, grouped_tsquery, retrieval_query


def test_gold_query_expands_financial_market_synonyms():
    terms = broad_search_terms(
        "How do US real interest rates and the dollar influence gold prices?"
    )
    assert {"gold", "xauusd", "xau", "dollar", "usd", "dxy", "yield"} <= set(terms)


def test_broad_tsquery_contains_only_controlled_lexemes_and_or_operators():
    query = broad_tsquery("XAU/USD; DXY (real yields) OR gold")
    assert query
    assert all(part.strip().isalnum() for part in query.split("|"))
    assert " | " in query


def test_query_expansion_is_bounded():
    terms = broad_search_terms(
        "gold dollar yields inflation central bank positioning volatility liquidity",
        limit=10,
    )
    assert 0 < len(terms) <= 10


def test_short_followup_reuses_previous_user_topic():
    history = [
        {"role": "user", "content": "Explain the relationship between real yields and XAUUSD."},
        {"role": "assistant", "content": "The retrieved studies compare gold and real rates."},
    ]
    expanded = retrieval_query("What about 2020?", history)
    assert "real yields and XAUUSD" in expanded
    assert "What about 2020?" in expanded


def test_standalone_question_does_not_mix_previous_topic():
    history = [{"role": "user", "content": "Explain real yields and gold."}]
    query = "How does CFTC speculative positioning relate to gold returns?"
    assert retrieval_query(query, history) == query

def test_short_new_topic_does_not_inherit_previous_question():
    history = [{"role": "user", "content": "Explain real yields and gold."}]
    query = "COT positioning?"
    assert retrieval_query(query, history) == query


def test_grouped_gold_macro_query_uses_and_between_concepts():
    query = grouped_tsquery(
        "How do US real interest rates and the dollar influence gold prices?"
    )
    assert query
    assert " & " in query
    assert "(real | interest | rate | rates | yield | yields | treasury | tips | birate | fedrate)" in query
    assert "(dollar | usd | dxy | rupiah | idr | indonesian | indonesia | exchange | currency | forex | fx | kurs)" in query
    assert "(gold | xauusd | xau | bullion)" in query


def test_grouped_query_supports_rupiah_inflation_and_interest_rate_research():
    query = grouped_tsquery(
        "Explain the methodology for Indonesian inflation and interest rates against the Rupiah USD exchange rate."
    )
    assert query
    assert "(inflation | cpi | pce | price | prices | inflasiidn | inflasias)" in query
    assert "(real | interest | rate | rates | yield | yields | treasury | tips | birate | fedrate)" in query
    assert "(dollar | usd | dxy | rupiah | idr | indonesian | indonesia | exchange | currency | forex | fx | kurs)" in query


def test_grouped_query_recognizes_table_variable_abbreviations():
    query = grouped_tsquery(
        "Indonesian inflation, Bank Indonesia rate, Fed rate and Rupiah exchange rate."
    )
    assert "inflasiidn" in query
    assert "birate" in query
    assert "fedrate" in query
    assert "kurs" in query


def test_grouped_query_rejects_single_concept_as_broad_fallback():
    assert grouped_tsquery("COT positioning") == ""
