from scripts.fast_index import chunk_doc


def test_fast_index_chunks_abstract_only_metadata_records():
    abstract = "This study examines central bank gold demand and reserve allocation. " * 20
    records, inputs = chunk_doc({
        "id": "doc-abstract",
        "title": "Gold and central bank demand",
        "canonical_url": "https://doi.org/10.1000/example",
        "abstract": abstract,
        "index_text": abstract,
        "index_scope": "abstract_only",
        "content_type": "metadata_only",
        "score_total": 70,
    })
    assert records
    assert len(records) == len(inputs)
    assert all(item["metadata"]["evidence_scope"] == "abstract_only" for item in records)
    assert all("central bank gold demand" in item for item in inputs)


def test_fast_index_marks_extracted_pdf_as_full_text():
    body = "Gold prices and real interest rates are analysed in this paper. " * 30
    records, _ = chunk_doc({
        "id": "doc-full",
        "title": "Gold and real yields",
        "canonical_url": "https://example.org/gold",
        "index_text": body,
        "index_scope": "full_text",
        "content_type": "application/pdf",
        "score_total": 80,
    })
    assert records
    assert all(item["metadata"]["evidence_scope"] == "full_text" for item in records)



def test_fast_index_chunks_metadata_only_records_as_bibliographic_leads():
    records, inputs = chunk_doc({
        "id": "doc-metadata",
        "title": "Gold demand and reserves",
        "canonical_url": "https://doi.org/10.1000/metadata",
        "index_text": "Title: Gold demand and reserves\\nAuthor: A Researcher\\nDOI: 10.1000/metadata",
        "index_scope": "metadata_only",
        "content_type": "metadata_only",
        "score_total": 50,
    })
    assert records and inputs
    assert all(item["metadata"]["evidence_scope"] == "metadata_only" for item in records)
