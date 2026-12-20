"""Tests for external-group message-type recognition (no @me required), dedup, debounce, shadow mode, and ops."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.brain.models import CarrierType, IncomingMessage, SessionType
from src.brain.providers import BaseLLMProvider, LLMRequest, LLMResponse, LLMRouter
from src.config import ProviderConfig, load_settings
from src.listener.message_types import detect_carrier_type, is_outgoing_bubble
from src.listener.ocr import OCRLine
from src.listener.wecom_uia import DebounceBuffer, WeComListener
from src.ops.runtime import RateLimiter, is_paused
from src.pipeline import AutopilotPipeline
from src.storage.db import StateStore


class FakeLLMProvider(BaseLLMProvider):
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        super().__init__(
            ProviderConfig(
                name="fake-llm",
                protocol="openai_compatible",
                enabled=True,
                model="fake",
                api_key="fake-key",
                supports_vision=True,
            )
        )
        self._responses = list(responses)
        self.requests_seen: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests_seen.append(request)
        payload = self._responses.pop(0)
        return LLMResponse(
            provider_name=self.name,
            protocol=self.protocol,
            model=self.config.model,
            raw_text=str(payload),
            parsed_json=payload,
        )


def _make_pipeline(tmp_path: Path, fake_responses: list[dict[str, Any]]) -> tuple[AutopilotPipeline, FakeLLMProvider]:
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.app.db_path = "test.db"
    settings.app.log_dir = "logs"
    settings.app.screenshot_dir = "logs/shots"
    settings.ops.alert_webhook_url = ""

    fake_provider = FakeLLMProvider(fake_responses)
    router = LLMRouter(settings.llm, providers=[fake_provider])
    pipeline = AutopilotPipeline(settings, llm_router=router)
    return pipeline, fake_provider


def test_external_group_no_at_me_actionable_and_shadow_mode(tmp_path: Path) -> None:
    pipeline, fake = _make_pipeline(
        tmp_path,
        [
            {
                "message_category": "actionable",
                "intent": "echo_lookup",
                "confidence": 0.94,
                "fields": {"query_key": "[PHONE_1]"},
                "missing_fields": [],
                "need_human": False,
                "reason": "客户在外部群未@我，但明确请求查询手机号对应的业务进度",
            }
        ],
    )
    msg = IncomingMessage(
        session_name="大客户华东外部群",
        session_type=SessionType.GROUP,
        sender_name="张总",
        carrier_type=CarrierType.TEXT,
        text="麻烦帮查下 13900001111 的单子到哪一步了",
        is_at_me=False,
    )
    outcome = pipeline.handle_message(msg)

    # PII must be masked before reaching LLM, then unmasked for Web action & reply!
    assert "13900001111" not in fake.requests_seen[0].user_prompt
    assert "[PHONE_1]" in fake.requests_seen[0].user_prompt

    assert outcome.status == "shadow_ready"
    assert outcome.action_result is not None
    assert outcome.action_result.success is True
    assert "13900001111" in (outcome.reply_text or "")

    # Duplicate message must be skipped cleanly
    dup = pipeline.handle_message(msg)
    assert dup.status == "duplicate"
    assert len(fake.requests_seen) == 1
    pipeline.store.close()


def test_external_group_message_type_prefilter_ignores_system_emoji_chitchat(tmp_path: Path) -> None:
    pipeline, fake = _make_pipeline(tmp_path, [])

    samples = [
        ("王五邀请李四加入了群聊", CarrierType.SYSTEM),
        ("[玫瑰][强]", CarrierType.EMOJI),
        ("好的谢谢！", CarrierType.TEXT),
    ]
    for idx, (text, expected_carrier) in enumerate(samples):
        detected = detect_carrier_type(text)
        assert detected == expected_carrier
        msg = IncomingMessage(
            session_name="售后外部群",
            session_type=SessionType.GROUP,
            sender_name=f"客户{idx}",
            carrier_type=detected,
            text=text,
            is_at_me=False,
        )
        outcome = pipeline.handle_message(msg)
        assert outcome.status == "ignored"
        assert outcome.provider_used == "prefilter"

    # None of those trivial messages should waste an LLM call
    assert len(fake.requests_seen) == 0

    # Compound message that starts with "好的" but contains a real request MUST NOT be prefiltered!
    assert pipeline.brain.classifier.prefilter(
        IncomingMessage(
            session_name="售后外部群",
            session_type=SessionType.GROUP,
            sender_name="客户X",
            carrier_type=CarrierType.TEXT,
            text="好的，顺便帮我查一下单号 A999",
            is_at_me=False,
        )
    ) is None
    pipeline.store.close()


def test_sensitive_keyword_and_voice_escalate_to_human(tmp_path: Path) -> None:
    pipeline, fake = _make_pipeline(tmp_path, [])

    complaint = IncomingMessage(
        session_name="外部客户群A",
        session_type=SessionType.GROUP,
        sender_name="李女士",
        carrier_type=CarrierType.TEXT,
        text="你们一直不处理，我要去12315投诉退款",
    )
    out1 = pipeline.handle_message(complaint)
    assert out1.status == "need_human"

    voice = IncomingMessage(
        session_name="外部客户群A",
        session_type=SessionType.GROUP,
        sender_name="李女士",
        carrier_type=detect_carrier_type("[语音] 12''"),
        text="[语音] 12''",
    )
    out2 = pipeline.handle_message(voice)
    assert out2.status == "need_human"

    pending = pipeline.store.list_pending_human()
    assert len(pending) == 2
    assert len(fake.requests_seen) == 0
    pipeline.store.close()


def test_debounce_merges_consecutive_customer_messages() -> None:
    buf = DebounceBuffer(debounce_seconds=4.0)
    m1 = IncomingMessage(
        session_name="客户A",
        session_type=SessionType.DIRECT,
        sender_name="客户A",
        text="你好在吗",
    )
    m2 = IncomingMessage(
        session_name="客户A",
        session_type=SessionType.DIRECT,
        sender_name="客户A",
        text="查下单号 A888",
    )
    buf.push(m1, now=100.0)
    assert buf.pop_ready(now=102.0) == []
    buf.push(m2, now=102.5)
    assert buf.pop_ready(now=105.0) == []
    ready = buf.pop_ready(now=107.0)
    assert len(ready) == 1
    assert "你好在吗" in ready[0].text
    assert "查下单号 A888" in ready[0].text


def test_outgoing_bubble_filtering_prevents_self_reply_loop(tmp_path: Path) -> None:
    settings = load_settings()
    store = StateStore(tmp_path / "bubble.db")
    listener = WeComListener(settings, store)

    # Area width = 1000. Left bubble at x=200 (incoming), right bubble at x=820 (self outgoing).
    lines = [
        OCRLine(text="帮我查下订单", score=0.98, box=[[100, 100], [300, 100], [300, 130], [100, 130]]),
        OCRLine(text="好的马上为您查", score=0.98, box=[[720, 160], [920, 160], [920, 190], [720, 190]]),
    ]
    assert is_outgoing_bubble(200, 1000) is False
    assert is_outgoing_bubble(820, 1000) is True

    msg = listener.build_message_from_ocr_lines(
        lines,
        area_width=1000.0,
        session_name="客户B",
        session_type=SessionType.DIRECT,
    )
    assert msg is not None
    assert "帮我查下订单" in msg.text
    assert "好的马上为您查" not in msg.text
    store.close()


def test_rate_limiter_and_pause_switch(tmp_path: Path) -> None:
    settings = load_settings()
    settings.ops.max_replies_per_session_per_minute = 2
    settings.ops.max_replies_global_per_hour = 3
    rl = RateLimiter(settings.ops, settings.sender)

    assert rl.allow("群1", now=1000.0)[0] is True
    rl.record("群1", now=1000.0)
    assert rl.allow("群1", now=1010.0)[0] is True
    rl.record("群1", now=1010.0)
    # 3rd reply to same session within 60s blocked
    assert rl.allow("群1", now=1020.0)[0] is False
    # Another session still allowed until global cap
    assert rl.allow("群2", now=1020.0)[0] is True
    rl.record("群2", now=1020.0)
    assert rl.allow("群3", now=1025.0)[0] is False

    pause_path = tmp_path / "PAUSE"
    assert is_paused(pause_path) is False
    pause_path.write_text("paused", encoding="utf-8")
    assert is_paused(pause_path) is True
