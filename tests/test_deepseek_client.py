import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(relative_path: str, module_name: str):
    module_path = REPO_ROOT / relative_path
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def test_anthropic_like_response_includes_stop_reason():
    _load_module("src/common/llm/base_client.py", "src.common.llm.base_client")
    deepseek_module = _load_module(
        "src/common/llm/deepseek_client.py",
        "src.common.llm.deepseek_client_under_test",
    )

    client = deepseek_module.DeepSeekClient.__new__(deepseek_module.DeepSeekClient)
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(
                    role="assistant",
                    content="hello",
                    tool_calls=None,
                ),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=5),
    )

    normalized = client._to_anthropic_like_response(response)

    assert normalized.stop_reason == "stop"
    assert normalized.usage.input_tokens == 3
    assert normalized.usage.output_tokens == 5
    assert any(block.type == "text" and block.text == "hello" for block in normalized.content)


def _normalized_usage(module, usage):
    client = module.DeepSeekClient.__new__(module.DeepSeekClient)
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(role="assistant", content="hi", tool_calls=None),
            )
        ],
        usage=usage,
    )
    return client._to_anthropic_like_response(response).usage


def test_anthropic_like_response_carries_deepseek_cache_hit_miss_fields():
    _load_module("src/common/llm/base_client.py", "src.common.llm.base_client")
    deepseek_module = _load_module(
        "src/common/llm/deepseek_client.py",
        "src.common.llm.deepseek_client_under_test",
    )

    normalized = _normalized_usage(
        deepseek_module,
        SimpleNamespace(
            prompt_tokens=5814,
            completion_tokens=8,
            prompt_cache_hit_tokens=5760,
            prompt_cache_miss_tokens=54,
        ),
    )

    assert normalized.input_tokens == 5814
    assert normalized.output_tokens == 8
    assert normalized.cache_hit_input_tokens == 5760
    assert normalized.cache_miss_input_tokens == 54


def test_anthropic_like_response_falls_back_to_nested_cached_tokens():
    _load_module("src/common/llm/base_client.py", "src.common.llm.base_client")
    deepseek_module = _load_module(
        "src/common/llm/deepseek_client.py",
        "src.common.llm.deepseek_client_under_test",
    )

    normalized = _normalized_usage(
        deepseek_module,
        SimpleNamespace(
            prompt_tokens=5814,
            completion_tokens=8,
            prompt_tokens_details=SimpleNamespace(cached_tokens=5760),
        ),
    )

    assert normalized.input_tokens == 5814
    assert normalized.cache_hit_input_tokens == 5760
    assert normalized.cache_miss_input_tokens == 5814 - 5760


def test_anthropic_like_response_handles_dict_usage_with_no_cache_fields():
    _load_module("src/common/llm/base_client.py", "src.common.llm.base_client")
    deepseek_module = _load_module(
        "src/common/llm/deepseek_client.py",
        "src.common.llm.deepseek_client_under_test",
    )

    normalized = _normalized_usage(
        deepseek_module,
        {"prompt_tokens": 100, "completion_tokens": 7},
    )

    assert normalized.input_tokens == 100
    assert normalized.output_tokens == 7
    # No cache info reported -> (0, 0) at the client layer. Downstream accounting
    # (TopicEditor._extract_usage) treats an absent cache split as all-miss.
    assert normalized.cache_hit_input_tokens == 0
    assert normalized.cache_miss_input_tokens == 0


def _load_deepseek_under_test():
    _load_module("src/common/llm/base_client.py", "src.common.llm.base_client")
    return _load_module(
        "src/common/llm/deepseek_client.py",
        "src.common.llm.deepseek_client_under_test",
    )


def test_apply_reasoning_maps_thinking_to_modal_effort():
    deepseek_module = _load_deepseek_under_test()
    client = deepseek_module.DeepSeekClient.__new__(deepseek_module.DeepSeekClient)

    # Reasoning on (default) must send an explicit effort: the Modal server
    # ignores DeepSeek's native ``thinking`` extra and reasons only when
    # ``reasoning_effort`` says so.
    enabled = {}
    client._apply_reasoning(enabled, None, True)
    assert enabled["reasoning_effort"] == "high"

    # A per-request effort wins over the default.
    explicit = {}
    client._apply_reasoning(explicit, "low", True)
    assert explicit["reasoning_effort"] == "low"

    # Disabling thinking turns reasoning off even if an effort was supplied.
    disabled = {}
    client._apply_reasoning(disabled, "high", False)
    assert disabled["reasoning_effort"] == "none"


def test_client_base_url_defaults_to_modal_and_honors_env_override(monkeypatch):
    deepseek_module = _load_deepseek_under_test()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)

    default_client = deepseek_module.DeepSeekClient()
    assert "modal.direct" in str(default_client.client.base_url)
    assert "deepseek-v4-1-flash" in str(default_client.client.base_url)

    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://example.test/v1")
    overridden = deepseek_module.DeepSeekClient()
    assert str(overridden.client.base_url).rstrip("/") == "https://example.test/v1"


def _capture_client(module, captured):
    class _Completions:
        async def create(self, **params):
            captured.update(params)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(
                            role="assistant", content="ok", tool_calls=None
                        ),
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            )

    client = module.DeepSeekClient.__new__(module.DeepSeekClient)
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    return client


def test_generate_chat_completion_sends_reasoning_effort(monkeypatch):
    """The reasoning knobs must reach the wire, not merely the helper."""
    import asyncio

    deepseek_module = _load_deepseek_under_test()
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
    monkeypatch.setenv("LLM_THINKING_ENABLED", "true")

    captured = {}
    client = _capture_client(deepseek_module, captured)

    out = asyncio.run(
        client.generate_chat_completion(
            model="deepseek-ai/DeepSeek-V4.1-Flash-1017",
            system_prompt="s",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=16,
        )
    )

    assert out == "ok"
    # The Modal server reasons only when ``reasoning_effort`` is present.
    assert captured["reasoning_effort"] == "high"
    assert captured["model"] == "deepseek-ai/DeepSeek-V4.1-Flash-1017"


def test_generate_chat_completion_turns_reasoning_off_when_thinking_disabled(monkeypatch):
    import asyncio

    deepseek_module = _load_deepseek_under_test()
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)

    captured = {}
    client = _capture_client(deepseek_module, captured)

    asyncio.run(
        client.generate_chat_completion(
            model="deepseek-ai/DeepSeek-V4.1-Flash-1017",
            system_prompt="s",
            messages=[{"role": "user", "content": "hi"}],
            thinking_enabled=False,
        )
    )

    assert captured["reasoning_effort"] == "none"
