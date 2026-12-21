from __future__ import annotations

import json

import pytest

from scripts.chat_server import parse_chat_request


def test_chat_request_accepts_short_queries_supported_by_retrieval():
    question, top_k, history = parse_chat_request(
        json.dumps({"question": "COT?", "top_k": 8}).encode()
    )
    assert question == "COT?"
    assert top_k == 8
    assert history == []


def test_chat_request_rejects_single_character_question():
    with pytest.raises(ValueError, match="2 to 4,000"):
        parse_chat_request(b'{"question":"x"}')


def test_chat_request_caps_top_k_and_history():
    history = [
        {"role": "user", "content": f"q{i}"}
        for i in range(12)
    ]
    question, top_k, cleaned = parse_chat_request(
        json.dumps({"question": "gold", "top_k": 99, "history": history}).encode()
    )
    assert question == "gold"
    assert top_k == 20
    assert len(cleaned) == 8


def test_chat_request_rejects_invalid_json():
    with pytest.raises(ValueError, match="valid UTF-8 JSON"):
        parse_chat_request(b"{not-json")


def test_chat_request_rejects_non_object_json():
    with pytest.raises(ValueError, match="must be an object"):
        parse_chat_request(b'["gold"]')


def test_chat_request_rejects_oversized_body():
    with pytest.raises(ValueError, match="64 KB"):
        parse_chat_request(b"x" * (64 * 1024 + 1))
