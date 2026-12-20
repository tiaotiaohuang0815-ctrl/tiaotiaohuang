"""Tests for universal multi-API providers, fallback chain, local reserved slot, and PII masking."""

from __future__ import annotations

import json

import httpx
import pytest

from src.brain.pii import PIIMasker
from src.brain.providers import (
    AnthropicProvider,
    GeminiProvider,
    LLMError,
    LLMRequest,
    LLMRouter,
    LocalReservedProvider,
    OpenAICompatibleProvider,
    ProviderDisabledError,
    extract_json_object,
)
from src.config import LLMConfig, ProviderConfig


def test_extract_json_object_handles_markdown_fence() -> None:
    raw = '分析结果如下：\n```json\n{"message_category": "actionable", "confidence": 0.95}\n```'
    parsed = extract_json_object(raw)
    assert parsed["message_category"] == "actionable"
    assert parsed["confidence"] == 0.95


def test_pii_masker_round_trip() -> None:
    masker = PIIMasker()
    src = "我手机号是13812345678，邮箱test@example.com，身份证11010119900101123X，再发一次13812345678"
    masked = masker.mask_text(src)
    assert "13812345678" not in masked
    assert "test@example.com" not in masked
    assert "11010119900101123X" not in masked
    assert "[PHONE_1]" in masked
    assert "[EMAIL_1]" in masked
    assert "[ID_1]" in masked
    assert masker.unmask_text(masked) == src

    unmasked_obj = masker.unmask_obj({"phone": "[PHONE_1]", "tags": ["[EMAIL_1]"]})
    assert unmasked_obj == {"phone": "13812345678", "tags": ["test@example.com"]}


def test_all_cloud_protocols_and_fallback_chain() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        # 1) Gemini returns 429 rate limit -> should fail over
        if "generativelanguage.googleapis.com" in url:
            return httpx.Response(429, json={"error": "quota exceeded"})
        # 2) OpenAI-compatible (e.g. DeepSeek) returns 503 -> should fail over
        if "api.deepseek.com" in url:
            return httpx.Response(503, text="service unavailable")
        # 3) Anthropic succeeds!
        if "api.anthropic.com" in url:
            return httpx.Response(
                200,
                json={
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "message_category": "actionable",
                                    "intent": "echo_lookup",
                                    "confidence": 0.91,
                                    "fields": {"query_key": "A10086"},
                                    "need_human": False,
                                    "reason": "客户查询单号",
                                }
                            ),
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected URL: {url}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = LLMConfig(max_retries_per_provider=1)
    providers = [
        GeminiProvider(
            ProviderConfig(
                name="gemini-main",
                protocol="gemini",
                enabled=True,
                model="gemini-2.5-flash",
                api_key="test-gemini-key",
                supports_vision=True,
            ),
            http_client=client,
        ),
        OpenAICompatibleProvider(
            ProviderConfig(
                name="deepseek-backup",
                protocol="openai_compatible",
                enabled=True,
                base_url="https://api.deepseek.com/v1",
                model="deepseek-chat",
                api_key="test-ds-key",
            ),
            http_client=client,
        ),
        AnthropicProvider(
            ProviderConfig(
                name="claude-backup",
                protocol="anthropic",
                enabled=True,
                base_url="https://api.anthropic.com",
                model="claude-3-5-haiku-latest",
                api_key="test-claude-key",
                supports_vision=True,
            ),
            http_client=client,
        ),
        LocalReservedProvider(
            ProviderConfig(
                name="local-reserved",
                protocol="local_reserved",
                enabled=False,
                base_url="http://127.0.0.1:11434/v1",
                model="gemma3:12b",
            ),
            http_client=client,
        ),
    ]
    router = LLMRouter(cfg, providers=providers)
    statuses = {s["name"]: s for s in router.list_provider_status()}
    assert statuses["local-reserved"]["ready"] is False
    assert statuses["local-reserved"]["status"] == "reserved_not_deployed"

    resp = router.complete(LLMRequest(system_prompt="sys", user_prompt="user", expect_json=True))
    assert resp.provider_name == "claude-backup"
    assert resp.parsed_json is not None
    assert resp.parsed_json["intent"] == "echo_lookup"
    assert len(calls) == 3
    client.close()


def test_openai_compatible_and_local_reserved_activation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        # Simulate a gateway that rejects response_format on first attempt
        if "response_format" in body and "custom-gw" in str(request.url):
            return httpx.Response(400, json={"error": "response_format not supported"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"message_category": "ignore", "confidence": 0.99, "reason": "闲聊"}'
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    p_custom = OpenAICompatibleProvider(
        ProviderConfig(
            name="custom-gw",
            protocol="openai_compatible",
            enabled=True,
            base_url="https://custom-gw.example/v1",
            model="qwen-plus",
            api_key="sk-test",
        ),
        http_client=client,
    )
    resp = p_custom.complete(LLMRequest(system_prompt="s", user_prompt="u", expect_json=True))
    assert resp.parsed_json["message_category"] == "ignore"

    # Disabled local_reserved raises ProviderDisabledError if invoked directly
    p_local_off = LocalReservedProvider(
        ProviderConfig(
            name="local-reserved",
            protocol="local_reserved",
            enabled=False,
            base_url="http://127.0.0.1:11434/v1",
            model="gemma3:12b",
        ),
        http_client=client,
    )
    with pytest.raises(ProviderDisabledError):
        p_local_off.complete(LLMRequest(system_prompt="s", user_prompt="u"))

    # When enabled later, local_reserved seamlessly speaks OpenAI-compatible local API
    p_local_on = LocalReservedProvider(
        ProviderConfig(
            name="local-reserved",
            protocol="local_reserved",
            enabled=True,
            base_url="http://127.0.0.1:11434/v1",
            model="gemma3:12b",
        ),
        http_client=client,
    )
    assert p_local_on.is_ready() == (True, "ready")
    resp_local = p_local_on.complete(LLMRequest(system_prompt="s", user_prompt="u", expect_json=True))
    assert resp_local.parsed_json["message_category"] == "ignore"
    client.close()


def test_router_errors_cleanly_when_no_provider_ready() -> None:
    cfg = LLMConfig(
        providers=[
            ProviderConfig(
                name="gemini-no-key",
                protocol="gemini",
                enabled=True,
                model="gemini-2.5-flash",
                api_key="",
            ),
            ProviderConfig(
                name="local-reserved",
                protocol="local_reserved",
                enabled=False,
                base_url="http://127.0.0.1:11434/v1",
                model="gemma3:12b",
            ),
        ]
    )
    router = LLMRouter(cfg)
    with pytest.raises(LLMError, match="No ready LLM providers"):
        router.complete(LLMRequest(system_prompt="s", user_prompt="u"))
