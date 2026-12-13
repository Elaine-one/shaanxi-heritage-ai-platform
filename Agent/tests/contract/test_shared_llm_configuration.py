"""Single model namespace: defaults, stale-key isolation and request consumption."""
import pytest

from Agent.runtime.model_provider import (
    CanonicalLlmConfigError, ModelCallRequest, OpenAICompatibleProvider,
    load_canonical_llm_config,
)


def settings(**overrides):
    return {"LLM_PROVIDER": "dashscope", "LLM_API_KEY": "test-only",
            "LLM_MODEL": "chosen-model", **overrides}


def test_primary_config_uses_shared_provider_address_and_optional_defaults():
    cfg = load_canonical_llm_config(settings())
    assert cfg.base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    # max_tokens 缺省 0 = 不设 provider 侧上限，单步上限由内核按剩余预算派生
    assert (cfg.model, cfg.temperature, cfg.max_tokens) == ("chosen-model", 0.7, 0)
    assert (cfg.timeout_seconds, cfg.max_retries, cfg.retry_backoff_seconds) == (120, 2, 1.0)


@pytest.mark.parametrize("provider,model,base_url", [
    ("dashscope", "qwen3.7-flash", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    ("deepseek", "deepseek-chat", "https://api.deepseek.com/v1"),
    ("openai", "gpt-4o", "https://api.openai.com/v1"),
])
def test_canonical_model_can_switch_provider_without_a_second_env_namespace(
    provider, model, base_url
):
    cfg = load_canonical_llm_config(settings(LLM_PROVIDER=provider, LLM_MODEL=model))
    assert cfg.provider == provider
    assert cfg.model == model
    assert cfg.base_url == base_url


def test_stale_namespace_neither_activates_nor_overrides_shared_config():
    stale = {"HERITAGE_CANONICAL_LLM_MODEL": "wrong-model",
             "HERITAGE_CANONICAL_LLM_API_KEY": "wrong-key"}
    assert load_canonical_llm_config(stale) is None
    cfg = load_canonical_llm_config({**settings(), **stale})
    assert cfg.model == "chosen-model" and cfg.api_key == "test-only"


def test_partial_primary_never_borrows_stale_credentials():
    with pytest.raises(CanonicalLlmConfigError):
        load_canonical_llm_config({"LLM_PROVIDER": "dashscope",
                                  "HERITAGE_CANONICAL_LLM_API_KEY": "stale"})


@pytest.mark.parametrize("provider", ["custom", "openai_compatible"])
def test_generic_provider_requires_explicit_endpoint(provider):
    with pytest.raises(CanonicalLlmConfigError):
        load_canonical_llm_config(settings(LLM_PROVIDER=provider))
    cfg = load_canonical_llm_config(settings(LLM_PROVIDER=provider,
                                           LLM_BASE_URL="https://example.test/v1"))
    assert cfg.base_url == "https://example.test/v1"


def test_shared_provider_defaults_have_one_owner():
    from Agent.core.llm_defaults import PROVIDER_DEFAULTS
    from Agent.runtime import model_provider
    assert model_provider.PROVIDER_DEFAULTS is PROVIDER_DEFAULTS


@pytest.mark.parametrize("key,value", [
    ("LLM_TEMPERATURE", "nan"), ("LLM_TEMPERATURE", "inf"),
    ("LLM_TEMPERATURE", "-1"), ("LLM_TEMPERATURE", "3"),
    ("LLM_MAX_TOKENS", "-1"), ("LLM_MAX_TOKENS", "1.5"),
    ("LLM_RETRY_BACKOFF_SECONDS", "nan"),
    ("LLM_RETRY_BACKOFF_SECONDS", "inf"),
])
def test_invalid_runtime_values_fail_before_client_creation(key, value):
    with pytest.raises(CanonicalLlmConfigError):
        load_canonical_llm_config(settings(**{key: value}))


def test_temperature_and_output_limit_reach_both_transport_call_paths():
    class Transport:
        def build_chat_payload(self, request):
            return {"messages": [], "stream": False}
    provider = OpenAICompatibleProvider(Transport(), model_name="chosen-model",
                                        temperature=0.2, max_tokens=1234)
    request = ModelCallRequest(messages=(), tools=(), run_id="run", thread_id="thread")
    payload = provider._payload(request)
    assert payload["model"] == "chosen-model"
    assert payload["temperature"] == 0.2 and payload["max_tokens"] == 1234
    provider = OpenAICompatibleProvider(Transport(), model_name="chosen-model", max_tokens=0)
    assert "max_tokens" not in provider._payload(request)
