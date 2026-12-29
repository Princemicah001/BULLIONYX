    candle = journal.get_state("xau_candle_intelligence_state", {})
    candle = candle if isinstance(candle, dict) else {}
    return {
        "symbol": "XAUUSD",
        "retained_events": len(history),
        "returned_events": min(requested_limit, len(history)),
        "retention_limit": 1500,
        "summary": summary,
        "events": history[-requested_limit:],
        "candle_pattern_evaluations": candle.get("pattern_evaluations", []),
        "candle_pattern_evaluation_counts": candle.get("pattern_evaluation_counts", {}),
        "candle_pattern_rejection_counts": candle.get("pattern_rejection_counts", {}),
        "candle_level_watches": candle.get("level_watches", []),
    }