"""Tests for cross-message context fusion (#1610, #1901), multimodal image+text fusion, WeCom quoting, and 1-click runtime switches."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.brain.models import CarrierType, IncomingMessage, SessionType
from src.brain.providers import BaseLLMProvider, LLMRequest, LLMResponse, LLMRouter
from src.config import ProviderConfig, load_settings
from src.listener.ocr import OCRLine
from src.listener.wecom_uia import WeComListener
from src.pipeline import AutopilotPipeline
from src.sender.wecom_sender import find_quote_menu_item, find_quote_target_line
from src.storage.db import StateStore
from src.web_ui.server import create_app


class _QueueStubLLM(BaseLLMProvider):
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        super().__init__(
            ProviderConfig(
                name="stub-vlm",
                protocol="openai_compatible",
                enabled=True,
                model="stub",
                api_key="stub",
                supports_vision=True,
            )
        )
        self._responses = list(responses)
        self.calls: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        payload = self._responses.pop(0) if self._responses else {}
        return LLMResponse(
            raw_text=json.dumps(payload, ensure_ascii=False),
            parsed_json=payload,
            provider_name=self.name,
            protocol=self.config.protocol,
            model=self.config.model,
        )


def test_real_case_1610_inherits_same_sender_uid_from_persistent_context(tmp_path: Path) -> None:
    """Real case #1606 -> #1610:
    13:07:26 '24472574撤销普单8小时包时卷'
    13:08:29 '补一张豪华单人包8小时卷' (same sender) -> MUST inherit uid=24472574 and NOT ask for UID!
    """
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "ctx_1610.db"
    settings.ops.alert_webhook_url = ""

    store = StateStore(tmp_path / "ctx_1610.db")
    # Seed #1606 sent 63s earlier by the exact same sender
    store.record_message(
        msg_hash="hash_1606",
        session_name="【VIP】佛山【绿道电竞】售后群",
        session_type="group",
        sender_name="绿道电竞嘉洲店前台",
        carrier_type="text",
        content_preview="24472574撤销普单8小时包时卷",
        msg_time="21:07",
        status="need_human",
    )

    # Even if 7B forgets to copy 24472574 into fields.uid, deterministic same-sender fusion backfills it!
    stub = _QueueStubLLM(
        [
            {
                "message_category": "actionable",
                "intent": "yinxing_issue_coupon",
                "confidence": 0.92,
                "fields": {"coupon_name": "豪华单人包8小时券", "quantity": "1"},
                "missing_fields": ["8位会员ID"],
                "need_human": False,
                "reason": "客户要求补发豪华单人包8小时券",
            }
        ]
    )
    pipe = AutopilotPipeline(settings, store=store, llm_router=LLMRouter(settings.llm, providers=[stub]))
    out = pipe.handle_message(
        IncomingMessage(
            session_name="【VIP】佛山【绿道电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="绿道电竞嘉洲店前台",
            carrier_type=CarrierType.TEXT,
            text="补一张豪华单人包8小时卷",
        )
    )
    assert out.status == "shadow_ready"
    assert out.decision is not None
    assert out.decision.fields.get("uid") == "24472574"
    assert out.decision.fields.get("_uid_from_context") is True
    assert not out.decision.missing_fields
    # Verify same_sender_recent_context was also passed to the LLM prompt!
    assert stub.calls and "24472574" in stub.calls[0].user_prompt


def test_real_case_1901_followup_with_prior_image_escalates_instead_of_guessing_netfee(tmp_path: Path) -> None:
    """Real case #1880/#1885 -> #1901:
    Same sender sent '[图片]' + '@许太仁哥补一张三包5小时的', then 4m later sends '哥帮忙补一下吧'.
    MUST NOT hallucinate netfee_adjust and ask customer for '网费金额'; MUST escalate cleanly with context!
    """
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "ctx_1901.db"
    settings.ops.alert_webhook_url = ""

    store = StateStore(tmp_path / "ctx_1901.db")
    store.record_message(
        msg_hash="hash_1880",
        session_name="(不补网费）【VIP】【广州桔上电竞】售后群",
        session_type="group",
        sender_name="桔上电竞(敏捷广场店）",
        carrier_type="image",
        content_preview="[图片]",
        msg_time="22:54",
        status="ignored",
    )
    store.record_message(
        msg_hash="hash_1885",
        session_name="(不补网费）【VIP】【广州桔上电竞】售后群",
        session_type="group",
        sender_name="桔上电竞（敏捷广场店）",
        carrier_type="text",
        content_preview="[图片]\n@许太仁哥补一张三包5小时的",
        msg_time="22:56",
        status="need_human",
    )

    stub = _QueueStubLLM(
        [
            {
                "message_category": "actionable",
                "intent": "yinxing_netfee_adjust",
                "confidence": 0.90,
                "fields": {},
                "missing_fields": ["8位会员ID", "网费金额"],
                "need_human": False,
                "reason": "客户请求帮忙补网费",
            }
        ]
    )
    pipe = AutopilotPipeline(settings, store=store, llm_router=LLMRouter(settings.llm, providers=[stub]))
    out = pipe.handle_message(
        IncomingMessage(
            session_name="(不补网费）【VIP】【广州桔上电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="桔上电竞（敏捷广场店）",
            carrier_type=CarrierType.TEXT,
            text="哥帮忙补一下吧",
        )
    )
    assert out.status == "need_human"
    assert "上下文" in out.reason and "补一张三包5小时的" in out.reason


def test_context_uid_inheritance_stops_after_colleague_completed_previous_ticket(tmp_path: Path) -> None:
    """If a colleague already replied '好了' after an older UID, NEVER inherit that finished UID!"""
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "ctx_boundary.db"
    settings.ops.alert_webhook_url = ""

    store = StateStore(tmp_path / "ctx_boundary.db")
    store.record_message(
        msg_hash="old_uid",
        session_name="【VIP】佛山【绿道电竞】售后群",
        session_type="group",
        sender_name="绿道电竞嘉洲店前台",
        carrier_type="text",
        content_preview="24472574补20网费",
        msg_time="21:00",
        status="shadow_ready",
    )
    store.record_message(
        msg_hash="colleague_ok",
        session_name="【VIP】佛山【绿道电竞】售后群",
        session_type="group",
        sender_name="许太仁",
        carrier_type="text",
        content_preview="好了",
        msg_time="21:01",
        status="ignored",
    )

    stub = _QueueStubLLM(
        [
            {
                "message_category": "actionable",
                "intent": "yinxing_issue_coupon",
                "confidence": 0.92,
                "fields": {"coupon_name": "8小时券", "quantity": "1"},
                "missing_fields": ["8位会员ID"],
                "need_human": False,
                "reason": "发8小时券",
            }
        ]
    )
    pipe = AutopilotPipeline(settings, store=store, llm_router=LLMRouter(settings.llm, providers=[stub]))
    out = pipe.handle_message(
        IncomingMessage(
            session_name="【VIP】佛山【绿道电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="绿道电竞嘉洲店前台",
            carrier_type=CarrierType.TEXT,
            text="再补一张8小时券",
        )
    )
    assert out.decision is not None
    assert not out.decision.fields.get("uid")
    assert "8位会员ID" in out.decision.missing_fields


def test_multimodal_image_and_text_fusion_extracts_uid_and_money(tmp_path: Path) -> None:
    """When customer sends image + short follow-up text ('帮补一下'), Vision pre-pass fuses image UID + money."""
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "ctx_vlm.db"
    settings.ops.alert_webhook_url = ""

    stub = _QueueStubLLM(
        [
            # Stage 1: Vision pre-pass extracts UID + money from screenshot
            {
                "uid": "28868482",
                "money": "50",
                "coupon_or_item": None,
                "has_image_bubble": True,
                "image_text": "微信充值50元未到账 会员号28868482",
            },
            # Stage 2: Text classifier receives fused prompt and outputs complete action!
            {
                "message_category": "actionable",
                "intent": "yinxing_netfee_adjust",
                "confidence": 0.96,
                "fields": {"uid": "28868482", "money": "50", "remark": "充值未到账"},
                "missing_fields": [],
                "need_human": False,
                "reason": "结合图片与文字补50网费",
            },
        ]
    )
    pipe = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub]))
    out = pipe.handle_message(
        IncomingMessage(
            session_name="【VIP】深圳【轻酷电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="轻酷电竞民治店",
            carrier_type=CarrierType.TEXT,
            text="哥帮忙补一下",
            image_bytes=b"FAKEPNG",
        )
    )
    assert out.status == "shadow_ready"
    assert out.decision is not None
    assert out.decision.fields.get("uid") == "28868482"
    assert out.decision.fields.get("money") == "50"
    assert len(stub.calls) == 2
    assert "图中金额:50" in stub.calls[1].user_prompt and "28868482" in stub.calls[1].user_prompt


def test_open_chat_merges_same_sender_across_interleaved_bot_message(tmp_path: Path) -> None:
    """In open chat, if bot 'A玩吧旋转牛马' replies between customer's UID bubble and follow-up text, merge still connects them."""
    settings = load_settings()
    store = StateStore(tmp_path / "chat_merge.db")
    listener = WeComListener(settings, store)

    def _box(x1: float, y1: float, x2: float, y2: float) -> list[list[float]]:
        return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]

    lines = [
        OCRLine(text="嘉洲店前台 @微信", score=0.98, box=_box(16, 40, 140, 54)),
        OCRLine(text="24472574", score=0.99, box=_box(28, 66, 120, 82)),
        OCRLine(text="A玩吧旋转牛马 @微信", score=0.98, box=_box(16, 120, 160, 134)),
        OCRLine(text="用户【嘉洲店前台】等待回复 (1/3)", score=0.98, box=_box(28, 146, 260, 162)),
        OCRLine(text="嘉洲店前台 @微信", score=0.98, box=_box(16, 200, 140, 214)),
        OCRLine(text="补一张豪华单人包8小时卷", score=0.99, box=_box(28, 226, 240, 242)),
    ]
    msg = listener.build_message_from_ocr_lines(
        lines,
        area_width=600.0,
        session_name="【VIP】佛山【绿道电竞】售后群",
        session_type=SessionType.GROUP,
        image_bytes=b"FAKEPNG",
    )
    assert msg is not None
    assert "24472574" in msg.text and "豪华单人包8小时卷" in msg.text


def test_wecom_quote_target_and_menu_detection() -> None:
    def _box(x1: float, y1: float, x2: float, y2: float) -> list[list[float]]:
        return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]

    msg_lines = [
        OCRLine(text="民治店 @微信", score=0.98, box=_box(16, 40, 120, 54)),
        OCRLine(text="28868482 补20网费", score=0.99, box=_box(28, 66, 210, 82)),
        OCRLine(text="龙华店 @微信", score=0.98, box=_box(16, 130, 120, 144)),
        OCRLine(text="28991111 补50网费", score=0.99, box=_box(28, 156, 210, 172)),
    ]
    hit = find_quote_target_line(
        msg_lines,
        area_width=600.0,
        quote_text="28868482 补20网费",
        quote_sender="民治店",
    )
    assert hit is not None and "28868482" in hit.text

    menu_lines = [
        OCRLine(text="复制", score=0.99, box=_box(10, 10, 80, 28)),
        OCRLine(text="转发", score=0.99, box=_box(10, 42, 80, 60)),
        OCRLine(text="引用", score=0.99, box=_box(10, 74, 80, 92)),
        OCRLine(text="收藏", score=0.99, box=_box(10, 106, 80, 124)),
    ]
    q_btn = find_quote_menu_item(menu_lines)
    assert q_btn is not None and q_btn.text == "引用"


def test_runtime_flags_api_persists_brake_and_quote_switches(tmp_path: Path) -> None:
    # Copy minimal config into tmp_path so we never mutate real config/settings.yaml in tests
    import shutil

    src_root = Path(__file__).resolve().parents[1]
    shutil.copytree(src_root / "config", tmp_path / "config")
    app = create_app(tmp_path)
    client = TestClient(app)

    r1 = client.post(
        "/api/control/runtime-flags",
        json={"dry_run_writes": False, "quote_original_message": True, "shadow_mode": True},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True
    assert d1["dry_run_writes"] is False
    assert d1["quote_original_message"] is True

    ov = client.get("/api/overview").json()
    assert ov["dry_run_writes"] is False
    assert ov["quote_original_message"] is True
