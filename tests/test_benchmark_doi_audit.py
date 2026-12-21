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
        "human_decision": "missing",
        "rights_review": "pending_human_review",
        "rights_evidence_url": None,
        "chunk_count": 4,
        "research_chunk_count": 4,
    }]) == "retrieval_eligible"


def test_indexed_record_without_chunks_is_not_searchable():
    assert classify_records([{
        "status": "indexed",
        "rights_review": "pending_human_review",
        "rights_evidence_url": None,
        "chunk_count": 0,
    }]) == "indexed_but_excluded"



def test_metadata_only_indexed_doi_is_a_searchable_lead_not_evidence_coverage():
    assert classify_records([{
        "status": "indexed",
        "rights_review": "pending_human_review",
        "chunk_count": 1,
        "research_chunk_count": 0,
    }]) == "metadata_only_lead"
