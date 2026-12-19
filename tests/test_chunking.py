from gie.chunking import semantic_chunks


def test_chunks_preserve_content_and_have_indices():
    text = "# Gold Market\n\n" + "Gold prices respond to real yields and the US dollar. " * 150
    chunks = semantic_chunks(text, max_tokens=100, overlap_tokens=15)
    assert len(chunks) > 1
    assert [c.index for c in chunks] == list(range(len(chunks)))
    assert all(c.content.strip() for c in chunks)
    assert all(c.approx_tokens > 0 for c in chunks)


def test_chunk_configuration_validation():
    try:
        semantic_chunks("Some text.", max_tokens=50)
        assert False, "Expected ValueError"
    except ValueError:
        pass
