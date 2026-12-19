from __future__ import annotations
from datetime import date, datetime, timezone
from typing import Any
import re

# The scoring model is deliberately explainable. Scores are triage estimates, not truth labels.
WEIGHTS = {
    "authority": 0.25,
    "methodology": 0.25,
    "relevance": 0.20,
    "verifiability": 0.15,
    "recency": 0.10,
    "completeness": 0.05,
}

HIGH_VALUE_TERMS = {
    "gold", "xauusd", "xau", "precious metals", "bullion", "gold price", "gold market",
    "real yield", "real interest rate", "us dollar", "dxy", "dollar index", "treasury yield",
    "federal reserve", "fomc", "inflation", "cpi", "pce", "monetary policy", "central bank",
    "gold futures", "commitments of traders", "cftc", "safe haven", "risk aversion",
    "liquidity", "market microstructure", "volatility", "regime", "futures positioning",
}
METHOD_TERMS = {
    "methodology", "method", "data", "sample", "regression", "model", "empirical", "results",
    "robustness", "out-of-sample", "statistical", "econometric", "references", "bibliography",
    "hypothesis", "dataset", "observation", "standard error", "confidence interval",
}
VERIFICATION_TERMS = {"doi", "references", "bibliography", "source", "data availability", "appendix", "citations"}


def _date_value(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    try:
        if re.fullmatch(r"\d{4}", raw):
            return date(int(raw), 1, 1)
        if re.fullmatch(r"\d{4}-\d{2}", raw):
            year, month = map(int, raw.split("-"))
            return date(year, month, 1)
        return date.fromisoformat(raw[:10])
    except (ValueError, TypeError):
        return None


def score_document(metadata: dict[str, Any], text: str = "") -> dict[str, Any]:
    title = str(metadata.get("title") or "")
    abstract = str(metadata.get("abstract") or "")
    content = (title + " " + abstract + " " + text[:30000]).lower()
    words = re.findall(r"[a-z0-9]+", content)
    unique_words = set(words)

    authority = float(metadata.get("authority_base") or 55)
    authority = max(0, min(100, authority))

    method_hits = sum(1 for term in METHOD_TERMS if term in content)
    methodology = min(100.0, 25.0 + method_hits * 9.0)
    if metadata.get("document_type") in {"peer_reviewed_article", "working_paper", "research_report"}:
        methodology = min(100.0, methodology + 12)
    if len(text) < 1200:
        methodology *= 0.65

    term_hits = [term for term in HIGH_VALUE_TERMS if term in content]
    relevance = min(100.0, 15.0 + len(term_hits) * 7.0)
    if any(term in content for term in ("gold price", "gold market", "xauusd", "precious metals")):
        relevance = min(100.0, relevance + 20)

    verification_hits = sum(1 for term in VERIFICATION_TERMS if term in content)
    has_author = bool(metadata.get("author") or metadata.get("authors"))
    has_date = bool(_date_value(metadata.get("published_at")))
    has_doi = bool(metadata.get("doi")) or "doi.org/" in content
    verifiability = 20.0 + verification_hits * 10 + (15 if has_author else 0) + (15 if has_date else 0) + (20 if has_doi else 0)
    verifiability = min(100.0, verifiability)

    published = _date_value(metadata.get("published_at"))
    if not published:
        recency = 45.0
    else:
        age_days = max(0, (date.today() - published).days)
        # Historical foundational research remains useful; recency is intentionally only 10%.
        recency = max(15.0, 100.0 * (0.5 ** (age_days / (365.25 * 12))))
        if metadata.get("source_category") in {"official_data", "central_bank", "economic_data"}:
            recency = max(10.0, 100.0 * (0.5 ** (age_days / (365.25 * 4))))

    completeness = 15.0
    if len(text) >= 2000:
        completeness += 35
    if len(text) >= 10000:
        completeness += 25
    if len(unique_words) >= 500:
        completeness += 25
    completeness = min(100.0, completeness)

    components = {
        "authority": round(authority, 2),
        "methodology": round(methodology, 2),
        "relevance": round(relevance, 2),
        "verifiability": round(verifiability, 2),
        "recency": round(recency, 2),
        "completeness": round(completeness, 2),
    }
    total = round(sum(components[k] * WEIGHTS[k] for k in WEIGHTS), 2)

    if total >= 80:
        band = "A — high priority"
        recommendation = "accept_for_human_review"
    elif total >= 65:
        band = "B — useful candidate"
        recommendation = "review"
    elif total >= 50:
        band = "C — low priority"
        recommendation = "quarantine"
    else:
        band = "D — weak candidate"
        recommendation = "quarantine"

    # Confidence describes how complete the metadata/extraction is, not confidence in a trading claim.
    confidence_points = 0
    confidence_points += 15 if title.strip() else 0
    confidence_points += 15 if metadata.get("author") or metadata.get("authors") else 0
    confidence_points += 15 if published is not None else 0
    confidence_points += 15 if metadata.get("doi") else 0
    confidence_points += 20 if len(text.strip()) >= 2000 else (10 if len(text.strip()) >= 500 else 0)
    confidence_points += 10 if verification_hits >= 2 else (5 if verification_hits == 1 else 0)
    confidence_points += 10 if metadata.get("source_category") else 0
    confidence_label = "high" if confidence_points >= 75 else "medium" if confidence_points >= 50 else "low"

    return {
        "total": total,
        "band": band,
        "scoring_confidence": {"score": confidence_points, "label": confidence_label,
                               "meaning": "Metadata/extraction completeness only; not factual certainty or probability of profit."},
        "recommendation": recommendation,
        "components": components,
        "weights": WEIGHTS,
        "matched_relevance_terms": term_hits,
        "methodology_term_hits": method_hits,
        "word_count": len(words),
        "scoring_note": "Heuristic triage only. It does not establish factual correctness, peer review, predictive value or trading edge. Human review is required.",
    }
