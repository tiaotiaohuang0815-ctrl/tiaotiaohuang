"""Tests for PrintWindow passive shadow scan, OCR watermark/session parsing,
external enterprise tags (@轻酷电竞), internal colleagues, and zero-backend shadow guarantee.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.brain.models import CarrierType, IncomingMessage, SessionType
from src.brain.providers import BaseLLMProvider, LLMRequest, LLMResponse, LLMRouter
from src.brain.store_resolver import StoreResolver, is_ignored_sender
from src.config import ProviderConfig, load_settings
from src.listener.ocr import OCRLine, RedDotCandidate
from src.listener.wecom_uia import DebounceBuffer, WeComListener, normalize_ocr_session_name
from src.pipeline import AutopilotPipeline
from src.storage.db import StateStore
from src.web_ui.server import create_app


class _StubLLM(BaseLLMProvider):
    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(
            ProviderConfig(
                name="stub-llm",
                protocol="openai_compatible",
                enabled=True,
                model="stub",
                api_key="test",
            )
        )
        self.payload = payload

    def complete(self, request: LLMRequest) -> LLMResponse:
        return LLMResponse(
            provider_name=self.name,
            protocol=self.config.protocol,
            model=self.config.model,
            raw_text=str(self.payload),
            parsed_json=self.payload,
        )


class _ExplodingPlaywrightExecutor:
    """Raises AssertionError if ANY browser execution is attempted during shadow trial."""

    def __init__(self, base_executor: Any) -> None:
        self._base = base_executor
        self.execute_calls = 0

    def has_action(self, name: str) -> bool:
        return self._base.has_action(name)

    def list_action_specs(self) -> list[dict[str, Any]]:
        return self._base.list_action_specs()

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        self.execute_calls += 1
        raise AssertionError("Shadow trial MUST NOT call PlaywrightExecutor.execute() when shadow_skip_web_browser=True!")

    def close(self) -> None:
        pass


def test_ocr_session_normalization_and_header_merge() -> None:
    assert normalize_ocr_session_name("【VIP】【江西怒喵电竟】售后群 外部") == "【VIP】【江西怒喵电竞】售后群"
    assert normalize_ocr_session_name("【VIP]］【深圳BE电竞]】售后群 外部") == "【VIP】【深圳BE电竞】售后群"

    lines = [
        OCRLine(text="[VIP] 深圳", score=0.95, box=[[16, 15], [90, 15], [90, 32], [16, 32]]),
        OCRLine(text="【轻酷电竞]】售后群", score=0.95, box=[[99, 15], [260, 15], [260, 32], [99, 32]]),
        OCRLine(text="由企业微信用户创建的外部群", score=0.90, box=[[8, 40], [220, 40], [220, 52], [8, 52]]),
    ]
    assert WeComListener.parse_header_from_ocr_lines(lines) == "【VIP】深圳【轻酷电竞】售后群"


def test_parse_session_list_rows_extracts_whitelisted_previews() -> None:
    lines = [
        OCRLine(text="16", score=0.99, box=[[42, 136], [60, 136], [60, 150], [42, 150]]),
        OCRLine(text="【VIP】【深圳星美电竞]］ 售后群 外部", score=0.95, box=[[73, 145], [287, 145], [287, 160], [73, 160]]),
        OCRLine(text="壹方城店-杨艳菲：25921543扣两张50的券补100（万象店）", score=0.94, box=[[67, 165], [350, 165], [350, 178], [67, 178]]),
        OCRLine(text="1分钟前", score=0.95, box=[[430, 165], [474, 165], [474, 178], [430, 178]]),
    ]
    dots = [RedDotCandidate(x=52, y=143, area=200.0)]
    rows = WeComListener.parse_session_list_rows(lines, area_width=484.0, red_dots=dots)
    assert len(rows) == 1
    assert rows[0].session_name == "【VIP】【深圳星美电竞】售后群"
    assert rows[0].sender_name == "壹方城店-杨艳菲"
    assert "25921543" in rows[0].preview_text
    assert rows[0].has_red_dot is True


def test_watermark_filtering_and_external_company_and_colleague_parsing(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    store = StateStore(tmp_path / "test.db")
    try:
        listener = WeComListener(settings, store)
        lines = [
            # Tilted background watermark (dy=35 over dx=180 -> tilt ~ 0.19 > 0.12)
            OCRLine(text="TM玩吧-黄龙@重庆玩吧1123", score=0.88, box=[[68, 120], [248, 85], [250, 100], [70, 135]]),
            # Real customer with external enterprise WeCom suffix @轻酷电竞
            OCRLine(text="轻酷棋牌+电竞京基百纳店@轻酷电竞", score=0.95, box=[[9, 200], [215, 200], [215, 215], [9, 215]]),
            OCRLine(text="28991518补20", score=0.98, box=[[19, 230], [109, 230], [109, 246], [19, 246]]),
            # Bottom WeCom UI chrome
            OCRLine(text="问大圆：总结新消息>", score=0.95, box=[[200, 300], [312, 300], [312, 315], [200, 315]]),
        ]
        msg = listener.build_message_from_ocr_lines(
            lines,
            area_width=502.0,
            session_name="【VIP】深圳【轻酷电竞】售后群",
            session_type=SessionType.GROUP,
        )
        assert msg is not None
        assert msg.sender_name == "轻酷棋牌+电竞京基百纳店@轻酷电竞"
        assert msg.text == "28991518补20"
        assert "重庆玩吧" not in msg.text
        assert "问大圆" not in msg.text

        # If colleague 许太仁 already replied 好了 after the customer, latest block belongs to colleague
        lines_with_staff = lines + [
            OCRLine(text="许太仁", score=0.97, box=[[7, 260], [48, 260], [48, 274], [7, 274]]),
            OCRLine(text="好了", score=0.99, box=[[16, 290], [46, 290], [46, 305], [16, 305]]),
        ]
        msg_staff = listener.build_message_from_ocr_lines(
            lines_with_staff,
            area_width=502.0,
            session_name="【VIP】深圳【轻酷电竞】售后群",
            session_type=SessionType.GROUP,
        )
        assert msg_staff is not None
        assert msg_staff.sender_name == "许太仁"
        assert msg_staff.text == "好了"
    finally:
        store.close()


def test_real_qingku_and_xingmei_store_matching_and_staff_filter() -> None:
    settings = load_settings()
    resolver = StoreResolver(settings.store_aliases, settings.store_catalog)

    # 1) External @轻酷电竞 with '+' in brand name -> 轻酷电竞沙井京基百纳店 (70291)
    c1 = resolver.resolve_clues(
        session_name="【VIP】深圳【轻酷电竞】售后群",
        sender_name="轻酷棋牌+电竞京基百纳店 @轻酷电竞",
        text="28991518补20",
    )
    assert c1.explicit_mch_id == "70291"

    # 2) Be电竞福田中洲湾客服 inside 轻酷电竞 group -> 轻酷电竞福田中洲湾店 (70289)
    c2 = resolver.resolve_clues(
        session_name="【VIP】深圳【轻酷电竞】售后群",
        sender_name="Be电竞福田中洲湾客服 @微信",
        text="28985284补30的网费",
    )
    assert c2.explicit_mch_id == "70289"

    # 3) External @轻酷电竞 壹城中心店-前台 -> 轻酷电竞壹城中心店 (70308)
    c3 = resolver.resolve_clues(
        session_name="【VIP】深圳【轻酷电竞】售后群",
        sender_name="轻酷电竞壹城中心店-前台 @轻酷电竞",
        text="28059892 补两张4小时的券 过期了",
    )
    assert c3.explicit_mch_id == "70308"

    # 4) Body explicitly overrides nickname store (壹方城店 -> 万象店 = 36070)
    c4 = resolver.resolve_clues(
        session_name="【VIP】【深圳星美电竞】售后群",
        sender_name="壹方城店-杨艳菲",
        text="25921543扣两张50的券补100（万象店）",
    )
    assert c4.explicit_mch_id == "36070"

    # 5) Colleagues inside parentheses / with space are ignored
    pats = settings.store_aliases.ignore_sender_patterns
    assert is_ignored_sender("李建文(TM玩吧-李建文)", pats) is True
    assert is_ignored_sender("TM 玩吧-谭伟", pats) is True
    assert is_ignored_sender("许太仁", pats) is True


def test_shadow_trial_never_touches_yinxing_web_backend(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "shadow_safe.db"
    settings.ops.alert_webhook_url = ""

    stub = _StubLLM(
        {
            "message_category": "actionable",
            "intent": "yinxing_netfee_adjust",
            "confidence": 0.96,
            "fields": {"uid": "28991518", "money": "20", "remark": "补网费"},
            "missing_fields": [],
            "need_human": False,
            "reason": "客户申请补20网费",
        }
    )
    base_pipe = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub]))
    guard_exec = _ExplodingPlaywrightExecutor(base_pipe.action_executor)
    base_pipe.action_executor = guard_exec
    base_pipe.brain.action_executor = guard_exec

    msg = IncomingMessage(
        session_name="【VIP】深圳【轻酷电竞】售后群",
        session_type=SessionType.GROUP,
        sender_name="轻酷棋牌+电竞京基百纳店 @轻酷电竞",
        carrier_type=CarrierType.TEXT,
        text="28991518补20",
    )
    outcome = base_pipe.handle_message(msg)
    assert guard_exec.execute_calls == 0
    assert outcome.status == "shadow_ready"
    assert outcome.action_result is not None
    assert outcome.action_result.dry_run is True
    assert "70291" in outcome.action_result.summary
    assert "未操作银杏后台" in outcome.action_result.summary
    assert outcome.reply_text and "28991518" in outcome.reply_text
    base_pipe.store.close()


def test_control_panel_listener_and_overview_endpoints() -> None:
    app = create_app()
    client = TestClient(app)
    r_ov = client.get("/api/overview")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert "listener" in ov
    assert ov["shadow_skip_web_browser"] is True
    assert ov["whitelist_counts"]["group_exact"] >= 6

    r_lst = client.get("/api/listener/status?check_window=false")
    assert r_lst.status_code == 200
    assert "running" in r_lst.json()


def test_debounce_ignores_repeated_identical_hash_from_passive_poll() -> None:
    buf = DebounceBuffer(debounce_seconds=4.0)
    m = IncomingMessage(
        session_name="【VIP】【深圳星美电竞】售后群",
        session_type=SessionType.GROUP,
        sender_name="壹方城店-杨艳菲",
        carrier_type=CarrierType.TEXT,
        text="25921543扣两张50的券补100（万象店）",
        msg_hash="hash_same_1",
    )
    assert buf.push(m, now=0.0) is True
    # Re-observing the same message on the 2s poll MUST NOT reset the timer or duplicate text
    assert buf.push(m, now=2.0) is False
    assert buf.pop_ready(now=3.5) == []
    ready = buf.pop_ready(now=4.1)
    assert len(ready) == 1
    assert ready[0].text == "25921543扣两张50的券补100（万象店）"
