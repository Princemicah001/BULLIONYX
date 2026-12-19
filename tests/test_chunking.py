from gie.chunking import semantic_chunks


def test_chunks_preserve_content_and_have_indices():
    text = "# Gold Market\n\n" + "Gold prices respond to real yields and the US dollar. " * 150
    chunks = semantic_chunks(text, max_tokens=100, overlap_tokens=15)
    assert len(chunks) > 1
    assert [c.index for c in chunks] == list(range(len(chunks)))
    assert all(c.content.strip() for c in chunks)
    assert all(0 < c.approx_tokens <= 100 for c in chunks)


def test_chunk_configuration_validation():
    try:
        semantic_chunks("Some text.", max_tokens=50)
        assert False, "Expected ValueError"
    except ValueError:
        pass


def test_long_single_sentence_is_split_to_respect_budget():
    sentence = " ".join(["gold"] * 1200) + "."
    chunks = semantic_chunks(sentence, max_tokens=80, overlap_tokens=10)
    assert len(chunks) > 1
    assert all(chunk.approx_tokens <= 80 for chunk in chunks)
    # Overlap is allowed, but no source words may disappear.
    reconstructed = " ".join(chunk.content for chunk in chunks)
    for word in sentence.split():
        assert word in reconstructed


def test_decimal_and_common_abbreviations_do_not_force_false_sentence_splits():
    text = "Dr. Smith reports a 3.5 percent move in gold. The result differs, e.g. across regimes."
    chunks = semantic_chunks(text, max_tokens=100, overlap_tokens=10)
    joined = " ".join(chunk.content for chunk in chunks)
    assert "Dr. Smith" in joined
    assert "3.5 percent" in joined
    assert "e.g. across regimes" in joined


def test_oversized_unbroken_token_is_bounded():
    text = "x" * 1800
    chunks = semantic_chunks(text, max_tokens=80, overlap_tokens=10)
    assert len(chunks) > 1
    assert all(chunk.approx_tokens <= 80 for chunk in chunks)
