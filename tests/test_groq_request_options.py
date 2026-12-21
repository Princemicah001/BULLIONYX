from gie.rag import _model_request_options


def test_gpt_oss_uses_supported_groq_reasoning_controls():
    options = _model_request_options("openai/gpt-oss-20b")
    assert options == {
        "extra_body": {
            "reasoning_effort": "low",
            "include_reasoning": False,
        }
    }
    assert "reasoning_format" not in options["extra_body"]


def test_gpt_oss_120b_uses_the_same_supported_reasoning_controls():
    options = _model_request_options("openai/gpt-oss-120b")
    assert options["extra_body"]["reasoning_effort"] == "low"
    assert options["extra_body"]["include_reasoning"] is False


def test_non_gpt_oss_models_receive_no_gpt_oss_specific_parameters():
    assert _model_request_options("llama-3.3-70b-versatile") == {}
