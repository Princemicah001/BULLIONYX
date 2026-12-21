from gie.benchmark_doi_audit import classify_records


def test_classify_missing_doi_record():
    assert classify_records([]) == "not_in_database"


def test_classify_record_present_but_not_indexed():
    assert classify_records([{
        "status": "scored",
        "human_decision": "accept",
        "rights_review": "approved_internal_indexing",
    }]) == "present_but_not_indexed"


def test_classify_indexed_but_excluded_from_retrieval():
    assert classify_records([{
        "status": "indexed",
        "human_decision": "accept",
        "rights_review": "pending_human_review",
    }]) == "indexed_but_excluded"


def test_classify_retrieval_eligible_record():
    assert classify_records([{
        "status": "indexed",
        "human_decision": "accept",
        "rights_review": "approved_internal_indexing",
        "rights_evidence_url": "https://publisher.example/licence",
    }]) == "retrieval_eligible"


def test_indexed_record_without_rights_evidence_is_excluded():
    assert classify_records([{
        "status": "indexed",
        "curation_decision": "accept",
        "rights_review": "approved_internal_indexing",
        "rights_evidence_url": None,
    }]) == "indexed_but_excluded"
