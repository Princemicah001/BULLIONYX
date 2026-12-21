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


def test_grouped_gold_macro_query_uses_compact_concept_anchors():
    query = grouped_tsquery(
        "How do US real interest rates and the dollar influence gold prices?"
    )
    assert query
    assert " & " in query
    assert "(gold | xauusd | xau | bullion)" in query
    assert "(dollar | usd | dxy)" in query
    assert "(interest | rate | rates | yield | yields | treasury | tips | birate | fedrate)" in query
    assert "inflasiidn" not in query


def test_generic_prices_word_does_not_displace_interest_rate_anchor():
    query = grouped_tsquery(
        "How do US real interest rates and the dollar influence gold prices?"
    )
    assert "interest" in query
    assert "treasury" in query
    assert "inflasiidn" not in query


def test_grouped_query_uses_rupiah_as_a_selective_currency_anchor():
    query = grouped_tsquery(
        "Explain the methodology for Indonesian inflation and interest rates against the Rupiah USD exchange rate."
    )
    assert query
    assert "(rupiah | idr)" in query
    assert "(inflation | cpi | pce | inflasiidn | inflasias)" in query
    assert "methodology" in query


def test_results_intent_is_not_crowded_out_by_fed_policy_terms():
    query = grouped_tsquery(
        "According to the paper, what short-run effects did BI and Fed rates have? "
        "Include Rupiah exchange rate, inflation, Table 4 coefficients and t-statistics."
    )
    groups = query.split(" & ")
    assert len(groups) == 4
    assert "(rupiah | idr)" in groups[0]
    assert "(inflation | cpi | pce | inflasiidn | inflasias)" in groups[1]
    assert "interest" in groups[2]
    assert "table" in groups[3]
    assert "coefficient" in groups[3]
    assert "statistics" in groups[3]
    assert "federal" not in query
    assert "fomc" not in query
    assert "federal" not in query
    assert "fomc" not in query


def test_grouped_query_adds_results_intent_for_table_questions():
    query = grouped_tsquery(
        "According to the paper, what short-run effects are reported in Table 4? Include coefficients and t-statistics."
    )
    assert query
    groups = query.split(" & ")
    assert len(groups) == 2
    assert groups[0] == "(table | coefficient | coefficients | estimate | estimates | short | long)"
    assert groups[1] == "(statistic | statistics | standard | errors | significance | pvalue)"


def test_grouped_query_recognizes_table_variable_abbreviations():
    query = grouped_tsquery(
        "Indonesian inflation, Bank Indonesia rate, Fed rate and Rupiah exchange rate."
    )
    assert "(rupiah | idr)" in query
    assert "inflation" in query
    assert "birate" in query
    assert "fedrate" in query


def test_grouped_query_rejects_single_concept_as_broad_fallback():
    assert grouped_tsquery("COT positioning") == ""


def test_grouped_query_rejects_single_concept_as_broad_fallback():
    assert grouped_tsquery("COT positioning") == ""



def test_methodology_query_boosts_method_and_diagnostic_chunks():
    from gie.search import passage_relevance_boost

    query = (
        "Explain the methodology, variables, sample observations, econometric model "
        "and statistical tests used in the study."
    )
    method_chunk = passage_relevance_boost(
        query,
        None,
        "III. METHOD. This research uses a quantitative method. Variables used are "
        "Rupiah exchange rate, inflation and interest rates. Quarterly data."
    )
    test_chunk = passage_relevance_boost(
        query,
        "2. Cointegration Test",
        "Johansen cointegration test. Included observations: 42 after adjustments."
    )
    abstract_chunk = passage_relevance_boost(
        query,
        None,
        "This study analyses inflation and interest rates over 2013 to 2023 using VECM."
    )
    assert method_chunk > abstract_chunk
    assert test_chunk > 0


def test_abstract_only_error_correction_phrase_is_not_treated_as_table():
    from gie.search import passage_relevance_boost

    query = "What short-run coefficients and t-statistics are reported in Table 4?"
    abstract = passage_relevance_boost(
        query,
        None,
        "This study uses the Vector Error Correction Model to examine the Rupiah exchange rate."
    )
    table = passage_relevance_boost(
        query,
        "VECM Model",
        "Vector Error Correction Estimates. Standard errors in parentheses and t-statistics in brackets. D(KURS)."
    )
    assert table > abstract


def test_table_query_boosts_vecm_coefficient_chunks():
    from gie.search import passage_relevance_boost

    query = (
        "What short-run effects are reported in Table 4? Include coefficients "
        "and t-statistics."
    )
    table_chunk = passage_relevance_boost(
        query,
        "3. VECM Model",
        "Vector Error Correction Estimates. D(KURS) 0.106215 [1.13042] "
        "D(BIRATE) -0.024848 [-0.08837]."
    )
    abstract_chunk = passage_relevance_boost(
        query,
        None,
        "The study uses a VECM model to analyse the Rupiah exchange rate."
    )
    assert table_chunk > abstract_chunk
    assert table_chunk > 0


def test_explicit_single_paper_question_allows_more_same_document_passages():
    from gie.search import query_requests_single_document_detail

    assert query_requests_single_document_detail(
        "According to the paper, what does Table 4 report?"
    )
    assert query_requests_single_document_detail(
        "Explain the methodology used in the study."
    )
    assert not query_requests_single_document_detail(
        "How do real interest rates influence gold prices?"
    )



def test_extract_doi_from_text_and_strip_trailing_punctuation():
    from gie.search import extract_doi

    assert extract_doi(
        "According to DOI 10.47191/jefms/v8-i5-72, explain the method."
    ) == "10.47191/jefms/v8-i5-72"
    assert extract_doi("No DOI appears here.") is None


def test_paper_followup_resolves_doi_from_prior_user_turn():
    from gie.search import resolve_reference_doi

    history = [
        {"role": "user", "content": "Find DOI 10.47191/jefms/v8-i5-72."},
        {"role": "assistant", "content": "I found the paper."},
    ]
    assert resolve_reference_doi(
        "According to the paper, what does Table 4 report?", history
    ) == "10.47191/jefms/v8-i5-72"


def test_table_number_followup_resolves_doi_from_history():
    from gie.search import resolve_reference_doi

    history = [
        {"role": "user", "content": "Analyze DOI 10.47191/jefms/v8-i5-72."}
    ]
    assert resolve_reference_doi(
        "Extract the coefficients from Table 4.", history
    ) == "10.47191/jefms/v8-i5-72"


def test_independent_question_does_not_inherit_doi_from_history():
    from gie.search import resolve_reference_doi

    history = [
        {"role": "user", "content": "Find DOI 10.47191/jefms/v8-i5-72."}
    ]
    assert resolve_reference_doi(
        "How do real yields influence gold prices?", history
    ) is None


def test_doi_scoped_table_score_prefers_estimate_table_over_abstract():
    from gie.search import passage_intent_score

    query = (
        "According to DOI 10.47191/jefms/v8-i5-72, extract the short-run "
        "coefficients and t-statistics from Table 4."
    )
    abstract = passage_intent_score(
        query,
        None,
        "The study uses the Vector Error Correction Model. US inflation has "
        "a significant short-term effect with t statistic -2.17833."
    )
    table = passage_intent_score(
        query,
        "3. VECM Model",
        "Vector Error Correction Estimates. Standard errors in parentheses "
        "and t-statistics in brackets. D(KURS) D(INFLASIIDN) D(INFLASIAS) "
        "D(BIRATE) D(FEDRATE). 0.106215 [1.13042] 0.044861 [0.21792] "
        "-0.024848 [-0.08837] 0.212935 [0.79814]."
    )
    assert table > abstract + 0.5


def test_doi_scoped_methodology_score_prefers_method_and_test_chunks():
    from gie.search import passage_intent_score

    query = (
        "According to DOI 10.47191/jefms/v8-i5-72, explain the methodology, "
        "study period, variables, observations, model and statistical tests."
    )
    abstract = passage_intent_score(
        query, None,
        "This study examines inflation and interest rates using the VECM method."
    )
    method = passage_intent_score(
        query, None,
        "III. METHOD. This research uses a quantitative method with quarterly "
        "data from 2013Q1 to 2023Q4. Variables used are Rupiah exchange rate, "
        "Indonesian inflation, US inflation, BI Rate and FED Rate. VECM in EViews 12."
    )
    adf = passage_intent_score(
        query, "1. Data Stationarity Test",
        "Augmented Dickey-Fuller (ADF) test. All series were tested at level and first difference."
    )
    johansen = passage_intent_score(
        query, "2. Cointegration Test",
        "Johansen cointegration test. Included observations: 42 after adjustments."
    )
    assert method > abstract
    assert adf > abstract
    assert johansen > abstract
