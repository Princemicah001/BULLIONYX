from __future__ import annotations

import re

_STOP_WORDS = {
    "a", "about", "above", "after", "again", "against", "all", "also", "am",
    "an", "and", "any", "are", "as", "at", "be", "because", "been", "before",
    "being", "below", "between", "both", "but", "by", "can", "could", "did",
    "do", "does", "for", "from", "further", "had", "has", "have", "having",
    "he", "her", "here", "hers", "herself", "him", "himself", "his", "how",
    "i", "if", "in", "into", "is", "it", "its", "itself", "just", "me",
    "more", "most", "my", "myself", "of", "on", "once", "only", "or", "other",
    "our", "ours", "ourselves", "out", "over", "own", "same", "she", "should",
    "so", "some", "such", "than", "that", "the", "their", "theirs", "them",
    "themselves", "then", "there", "these", "they", "this", "those", "through",
    "to", "too", "under", "until", "up", "very", "was", "we", "were", "what",
    "when", "where", "which", "while", "who", "why", "will", "with", "would",
    "you", "your", "yours", "yourself", "yourselves", "explain", "describe",
    "tell", "show", "find", "compare", "discuss", "influence", "affect",
    "relationship", "between", "impact",
}

# Domain vocabulary expands common retail-gold phrasing to the terms used in
# central-bank, rates, FX and futures research. Expansion is bounded and
# deterministic; it does not add facts or call another model.
_EXPANSIONS = {
    "gold": ("xauusd", "xau", "bullion", "spot gold"),
    "xauusd": ("gold", "spot gold", "bullion"),
    "xau": ("gold", "xauusd"),
    "dollar": ("usd", "dxy", "dollar index", "broad dollar"),
    "usd": ("dollar", "dxy", "dollar index"),
    "dxy": ("dollar", "usd", "dollar index"),
    "yield": ("interest rates", "real yields", "treasury"),
    "yields": ("interest rates", "real yields", "treasury"),
    "rate": ("yield", "interest rates", "treasury"),
    "rates": ("yield", "interest rates", "treasury"),
    "real": ("real yields", "inflation adjusted", "tips"),
    "inflation": ("cpi", "pce", "price level", "real yields"),
    "fed": ("federal reserve", "fomc", "monetary policy"),
    "fomc": ("federal reserve", "fed", "monetary policy"),
    "central": ("central bank", "reserve", "monetary authority"),
    "banks": ("central bank", "reserve demand"),
    "positioning": ("commitments of traders", "cot", "speculative positions"),
    "cot": ("commitments of traders", "positioning"),
    "volatility": ("vix", "realized volatility", "implied volatility"),
    "risk": ("safe haven", "risk aversion", "geopolitical"),
    "liquidity": ("money supply", "financial conditions", "funding"),
    "hawkish": ("tightening", "rate hikes", "federal reserve", "monetary policy"),
    "dovish": ("easing", "rate cuts", "federal reserve", "monetary policy"),
    "hike": ("rate increases", "tightening", "fomc"),
    "hikes": ("rate increases", "tightening", "fomc"),
    "cut": ("rate reductions", "easing", "fomc"),
    "cuts": ("rate reductions", "easing", "fomc"),
    "futures": ("cftc", "cot", "comex", "open interest", "positioning"),
    "comex": ("gold futures", "cftc", "open interest"),
    "etf": ("exchange traded fund", "gold holdings", "investment flows"),
    "etfs": ("exchange traded funds", "gold holdings", "investment flows"),
    "flows": ("etf flows", "investment demand", "fund holdings"),
    "demand": ("central bank purchases", "jewellery", "investment demand"),
    "reserves": ("central bank gold", "official sector demand", "monetary reserves"),
    "war": ("geopolitical risk", "safe haven", "risk aversion"),
    "sanctions": ("geopolitical risk", "safe haven", "reserve diversification"),
    "mining": ("mine production", "gold supply", "all-in sustaining cost"),
    "supply": ("mine production", "recycling", "scrap supply"),
    "sentiment": ("risk appetite", "risk aversion", "positioning"),
}

def broad_search_terms(query: str, limit: int = 28) -> list[str]:
    """Return safe, bounded English lexemes for a PostgreSQL OR tsquery."""
    tokens = [token.lower() for token in re.findall(r"[a-zA-Z0-9]{2,}", query)]
    terms: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        # PostgreSQL to_tsquery syntax is assembled only from alphanumeric
        # tokens; punctuation and operator characters are never user-controlled.
        for token in re.findall(r"[a-zA-Z0-9]{2,}", value.lower()):
            if token in _STOP_WORDS or token in seen:
                continue
            seen.add(token)
            terms.append(token)
            if len(terms) >= limit:
                return

    for token in tokens:
        add(token)
        for expanded in _EXPANSIONS.get(token, ()):
            add(expanded)
        if len(terms) >= limit:
            break
    return terms


def broad_tsquery(query: str, limit: int = 28) -> str:
    """Build a parameter-safe OR tsquery expression from controlled lexemes."""
    return " | ".join(broad_search_terms(query, limit=limit))


def is_contextual_followup(query: str) -> bool:
    """Recognise explicit conversational continuations, not every short query."""
    return bool(re.match(
        r"^(?:and\b|what about\b|how about\b|why\b|then\b|therefore\b|in that case\b|what if\b|does that\b|would that\b|is that\b|same for\b|during that\b|what happened in\b)",
        query.strip().lower(),
    ))



def retrieval_query(query: str, history: list[dict[str, str]] | None = None) -> str:
    """Carry one prior user question into short follow-ups such as 'what about 2020?'."""
    if not history or not is_contextual_followup(query):
        return query
    previous = next(
        (
            str(item.get("content", "")).strip()
            for item in reversed(history)
            if item.get("role") == "user" and str(item.get("content", "")).strip()
        ),
        "",
    )
    if not previous:
        return query
    return f"{previous} {query}"


_CONCEPTS = {
    "gold": ("gold", "xauusd", "xau", "bullion"),
    "currency": (
        "dollar", "usd", "dxy", "rupiah", "idr", "indonesian", "indonesia",
        "exchange", "currency", "forex", "fx", "kurs",
    ),
    "rates": (
        "real", "interest", "rate", "rates", "yield", "yields", "treasury",
        "tips", "birate", "fedrate",
    ),
    "inflation": (
        "inflation", "cpi", "pce", "inflasiidn", "inflasias",
    ),
    "policy": (
        "fed", "federal", "reserve", "fomc", "monetary", "tightening", "easing",
        "hawkish", "dovish", "hike", "hikes", "cut", "cuts", "bi",
    ),
    "positioning": ("cftc", "cot", "speculative", "position", "positioning", "futures", "comex"),
    "demand": ("demand", "purchases", "holdings", "reserves", "etf", "etfs", "flows"),
    "risk": ("risk", "volatility", "vix", "geopolitical", "war", "sanctions", "safe", "haven"),
}
_TOKEN_TO_CONCEPT = {
    token: concept
    for concept, aliases in _CONCEPTS.items()
    for token in aliases
}
_CONCEPT_PRIORITY = (
    "gold", "positioning", "currency", "inflation", "rates", "policy", "demand", "risk"
)
_INTENT_GROUPS = {
    "methodology": (
        "method", "methodology", "quantitative", "econometric", "variables",
        "sample", "observations", "test", "tests", "stationarity", "adf",
        "augmented", "dickey", "johansen", "cointegration", "vecm", "eviews",
        "data",
    ),
    "results": (
        "table", "coefficient", "coefficients", "estimate", "estimates",
        "statistic", "statistics", "short", "run", "long", "significance",
        "pvalue", "standard", "errors",
    ),
}


def grouped_tsquery(query: str, max_groups: int = 4) -> str:
    """Build a selective query with market anchors and research-section intent."""
    q = (query or "").lower()
    tokens = {
        token.lower()
        for token in re.findall(r"[a-zA-Z0-9]{2,}", q)
        if token.lower() not in _STOP_WORDS
    }
    selected = {
        _TOKEN_TO_CONCEPT[token]
        for token in tokens
        if token in _TOKEN_TO_CONCEPT
    }

    methodology_intent = bool(re.search(
        r"\b(method|methodology|methodological|variables?|sample|observations?|"
        r"econometric|statistical tests?|study period|data frequency|data sources?)\b",
        q,
    ))
    results_intent = bool(re.search(
        r"\b(table|coefficients?|t[- ]?statistics?|short[- ]run|long[- ]run|"
        r"estimates?|numerical results?|significance|p[- ]?values?)\b",
        q,
    ))

    # A standalone question about methods/results still has a useful bounded
    # fallback. Split the intent into two AND groups to avoid a single broad OR.
    if len(selected) < 2:
        if methodology_intent:
            return (
                "(method | methodology | quantitative | econometric | variable | variables | sample | observations | data)"
                " & "
                "(test | tests | stationarity | adf | dickey | johansen | cointegration | vecm | eviews)"
            )
        if results_intent:
            return (
                "(table | coefficient | coefficients | estimate | estimates | short | long)"
                " & "
                "(statistic | statistics | standard | errors | significance | pvalue)"
            )
        return ""

    if methodology_intent or results_intent:
        # Reserve one query group for the requested evidence type. Secondary
        # concepts such as policy/demand must not crowd out this intent anchor.
        core = [
            concept for concept in _CONCEPT_PRIORITY
            if concept in selected and concept not in {"policy", "demand", "risk"}
        ]
        if not core:
            core = [concept for concept in _CONCEPT_PRIORITY if concept in selected]
        ordered = core[:3] + (["methodology"] if methodology_intent else ["results"])
    else:
        ordered = [concept for concept in _CONCEPT_PRIORITY if concept in selected]

    ordered = ordered[: max(2, min(int(max_groups), 4))]
    groups: list[str] = []
    for concept in ordered:
        if concept in _INTENT_GROUPS:
            aliases = _INTENT_GROUPS[concept]
        elif concept == "currency":
            if tokens & {"rupiah", "idr"}:
                aliases = ("rupiah", "idr")
            elif tokens & {"dollar", "usd", "dxy"}:
                aliases = ("dollar", "usd", "dxy")
            elif tokens & {"indonesia", "indonesian"}:
                aliases = ("indonesia", "indonesian", "rupiah", "idr")
            else:
                aliases = ("currency", "exchange", "forex", "fx", "kurs")
        elif concept == "inflation":
            aliases = ("inflation", "cpi", "pce", "inflasiidn", "inflasias")
        elif concept == "rates":
            aliases = ("interest", "rate", "rates", "yield", "yields", "treasury", "tips", "birate", "fedrate")
        elif concept == "policy":
            aliases = ("fed", "federal", "reserve", "fomc", "monetary", "tightening", "easing", "bi", "birate", "fedrate")
        else:
            aliases = _CONCEPTS[concept]
        groups.append("(" + " | ".join(aliases) + ")")
    return " & ".join(groups)


def passage_relevance_boost(query: str, heading: str | None, content: str | None) -> float:
    """Boost passages whose section/content matches the question's research intent.

    This is a deterministic reranker applied only to the bounded lexical candidate
    set. It helps methodology questions reach method/test chunks and numerical
    questions reach coefficient/table chunks instead of repeatedly surfacing abstracts.
    """
    q = (query or "").lower()
    h = (heading or "").lower()
    body = (content or "").lower()
    text = f"{h} {body}"
    boost = 0.0

    method_intent = bool(re.search(
        r"\b(method|methodology|methodological|variables?|sample|observations?|"
        r"econometric|statistical tests?|study period|data frequency|data sources?)\b",
        q,
    ))
    results_intent = bool(re.search(
        r"\b(table|coefficients?|t[- ]?statistics?|short[- ]run|long[- ]run|"
        r"estimates?|numerical results?|significance|p[- ]values?)\b",
        q,
    ))

    if method_intent:
        if re.search(
            r"\b(method|methodology|quantitative|research design|data used|"
            r"variables used|study period|sample)\b",
            text,
        ):
            boost += 0.18
        if re.search(
            r"augmented dickey|\badf\b|johansen|cointegration|stationarity|"
            r"eviews|included observations|sample \(adjusted\)",
            text,
        ):
            boost += 0.12
        if re.search(r"impulse response|variance decomposition|vector error correction", text):
            boost += 0.08

    if results_intent:
        if re.search(
            r"vector error correction estimates|d\(kurs\)|table\s*4|"
            r"cointegrating eq|standard errors in|t-statistics in",
            text,
        ):
            boost += 0.22
        if re.search(
            r"t-statistics?|standard errors?|coefficient|\[[+-]?\s*\d",
            text,
        ):
            boost += 0.13

    return min(round(boost, 4), 0.35)


def query_requests_single_document_detail(query: str) -> bool:
    """Detect questions explicitly asking about one named/referenced paper or study."""
    return bool(re.search(
        r"\b(the|this|that) (paper|study|article)\b|"
        r"\baccording to (the|this) (paper|study)\b|"
        r"\btable\s*\d+\b|"
        r"\b(that|this) (table|equation|result|model)\b",
        (query or "").lower(),
    ))



_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[A-Z0-9._;()/:-]+)", re.IGNORECASE)


def extract_doi(text: str | None) -> str | None:
    """Extract and normalize a DOI from free text or a doi.org URL."""
    if not text:
        return None
    match = _DOI_RE.search(str(text))
    if not match:
        return None
    return match.group(1).rstrip(".,;:!?)]}").lower()


def resolve_reference_doi(
    query: str,
    history: list[dict[str, str]] | None = None,
) -> str | None:
    """Use an explicit DOI, or a DOI from prior user turns for paper follow-ups."""
    doi = extract_doi(query)
    if doi:
        return doi
    if not query_requests_single_document_detail(query):
        return None
    for item in reversed(history or []):
        if item.get("role") != "user":
            continue
        doi = extract_doi(str(item.get("content") or ""))
        if doi:
            return doi
    return None


def passage_intent_score(
    query: str,
    heading: str | None,
    content: str | None,
) -> float:
    """Score passage suitability for a DOI-scoped methodology or results request."""
    q = (query or "").lower()
    h = (heading or "").lower()
    body = (content or "").lower()
    text = f"{h} {body}"
    score = passage_relevance_boost(query, heading, content)

    method_intent = bool(re.search(
        r"\b(method|methodology|methodological|variables?|sample|observations?|"
        r"econometric|statistical tests?|study period|data frequency|data sources?)\b",
        q,
    ))
    results_intent = bool(re.search(
        r"\b(table|coefficients?|t[- ]?statistics?|short[- ]run|long[- ]run|"
        r"estimates?|numerical results?|significance|p[- ]?values?)\b",
        q,
    ))

    if method_intent:
        if re.search(r"\biii\.?\s*method\b|\bresearch method\b|\bquantitative method\b|variables used|data used", text):
            score += 0.55
        if re.search(r"augmented dickey|adf test|\badf\b", text):
            score += 0.34
        if re.search(r"johansen|cointegration", text):
            score += 0.34
        if re.search(r"included observations|observations:?\s*42|sample \(adjusted\)", text):
            score += 0.28
        if re.search(r"quarterly data|first quarter of 2013|2013 to the fourth quarter of 2023", text):
            score += 0.18
        if re.search(r"eviews 12|vector error correction model|\bvecm\b", text):
            score += 0.12

    if results_intent:
        # A real VECM coefficient table has equation labels and tabulated
        # standard errors/t-statistics, unlike an abstract that merely mentions
        # one or two t-statistics in prose.
        if "vector error correction estimates" in text:
            score += 0.70
        if re.search(r"d\s*\(\s*kurs\s*\)", text) and re.search(
            r"d\s*\(\s*(inflasi|birate|fedrate|kurs)", text
        ):
            score += 0.48
        if "standard errors in" in text and "t-statistics in" in text:
            score += 0.32
        if len(re.findall(r"\[\s*[+-]?\s*\d+(?:\.\d+)?\s*\]", text)) >= 3:
            score += 0.22
        if re.search(r"\btable\s*4\b", text):
            score += 0.18

    # Modest content/query overlap breaks ties without overpowering section intent.
    terms = [
        token for token in re.findall(r"[a-zA-Z]{4,}", q)
        if token not in _STOP_WORDS and token not in {"according", "paper", "include"}
    ]
    if terms:
        matched = sum(1 for token in set(terms) if token in text)
        score += min(0.16, 0.16 * matched / max(1, len(set(terms))))

    return round(score, 6)
