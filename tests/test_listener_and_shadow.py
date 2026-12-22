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
    assert isinstance(ov["shadow_skip_web_browser"], bool)
    assert ov["dry_run_writes"] is True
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


def test_dynamic_vertical_pane_divider_prevents_left_edge_clipping(tmp_path: Path) -> None:
    """Auto-snapping horizontal ROI to the crisp 1px WeCom splitter prevents chopping '万象店' -> '象店'."""
    import numpy as np
    from src.listener.wecom_uia import WindowRect

    settings = load_settings()
    store = StateStore(tmp_path / "div.db")
    listener = WeComListener(settings, store)

    # Synthetic 1225x707 WeCom frame with session/chat divider at x=480 (0.3918) and right sidebar at x=1040 (0.8490)
    bgr = np.full((707, 1225, 3), 246, dtype=np.uint8)
    bgr[:, 480, :] = 224
    bgr[:, 1040, :] = 228
    rect = WindowRect(0, 0, 1225, 707, hwnd=1)

    sl = listener.get_roi_norm(rect, "session_list", window_bgr=bgr)
    hdr = listener.get_roi_norm(rect, "chat_header", window_bgr=bgr)
    msg = listener.get_roi_norm(rect, "message_area", window_bgr=bgr)

    assert abs(sl[2] - (478 / 1225)) < 0.002
    assert abs(hdr[0] - (483 / 1225)) < 0.002
    assert abs(msg[0] - (483 / 1225)) < 0.002
    assert abs(msg[2] - (1038 / 1225)) < 0.002
    store.close()


def test_poll_passive_shadow_handles_multiple_sidebar_rows_and_image_tracking(tmp_path: Path) -> None:
    """Regression: `_poll_passive_shadow` must cleanly process sidebar whitelisted rows including `[图片]` (CarrierType imported)."""
    import numpy as np
    from src.listener.ocr import OCRLine
    from src.listener.wecom_uia import WindowRect

    settings = load_settings()
    settings.app.debounce_seconds = 0.0
    store = StateStore(tmp_path / "passive.db")

    class _StubInspector:
        def crop_bgr(self, bgr, norm):
            return bgr[:200, :400], b"PNG"

        def detect_red_dots(self, _bgr):
            return []

        def read_text_lines(self, _bgr):
            return [
                OCRLine(text="【VIP】【深圳BE电竞】售后群", score=0.99, box=[[60, 20], [320, 20], [320, 38], [60, 38]]),
                OCRLine(text="南岭汇佳店客服: [图片]", score=0.99, box=[[60, 42], [260, 42], [260, 58], [60, 58]]),
                OCRLine(text="【VIP】佛山【绿道电竞】售后群", score=0.99, box=[[60, 90], [320, 90], [320, 108], [60, 108]]),
                OCRLine(text="金沙洲店: 25159879补20网费", score=0.99, box=[[60, 112], [290, 112], [290, 128], [60, 128]]),
            ]

    listener = WeComListener(settings, store, inspector=_StubInspector())  # type: ignore[arg-type]
    listener.capture_window_bgr = lambda rect, prefer_print_window=True: np.full((700, 1200, 3), 245, dtype=np.uint8)  # type: ignore[method-assign]
    listener.read_chat_header = lambda rect, window_bgr=None: ""  # type: ignore[method-assign]

    msgs = listener._poll_passive_shadow(WindowRect(0, 0, 1200, 700, hwnd=1))
    assert len(msgs) == 2
    by_sess = {m.session_name: m for m in msgs}
    assert by_sess["【VIP】【深圳BE电竞】售后群"].carrier_type.value == "image"
    assert "25159879补20网费" in by_sess["【VIP】佛山【绿道电竞】售后群"].text
    store.close()


def test_live_brake_audit_regressions(tmp_path: Path) -> None:
    """Cover 4 bugs caught during live brake-mode audit:
    1) >=54px gap between customer bubble and missed-header colleague '好了' does NOT glue '好了' onto customer message.
    2) Semicolon OCR glitch ('李博文;好了') splits into sender='李博文', preview='好了'.
    3) Exact explicit_mch_id ('61412') NEVER falls back to clicking an unrelated HQ row ('36047') on loadStores race.
    4) '27719833反20网费' parses deterministically as +20 netfee top-up.
    """
    from src.brain.composite import extract_composite_actions
    from src.brain.store_resolver import StoreCandidate, StoreClues, StoreResolver
    from src.listener.ocr import OCRLine

    settings = load_settings()
    store = StateStore(tmp_path / "live_audit.db")
    listener = WeComListener(settings, store)

    # 1) Missed faint-gray header gap >= 54px separates colleague '好了' from customer's level request
    ocr_lines = [
        OCRLine(text="华强店李方竹@微信", score=0.99, box=[[14, 200], [150, 200], [150, 218], [14, 218]]),
        OCRLine(text="26036160改团购会员", score=0.99, box=[[24, 232], [180, 232], [180, 248], [24, 248]]),
        OCRLine(text="好了", score=0.99, box=[[21, 302], [51, 302], [51, 318], [21, 318]]),
    ]
    msg = listener.build_message_from_ocr_lines(
        ocr_lines,
        area_width=530.0,
        session_name="【VIP】【深圳星美电竞】售后群",
        session_type=SessionType.GROUP,
    )
    assert msg is not None
    assert msg.text == "好了"
    assert msg.sender_name == "群成员"

    # 2) Semicolon OCR glitch splits colleague sender cleanly
    rows = listener.parse_session_list_rows(
        [
            OCRLine(text="【VIP】佛山【绿道电竞】售后群", score=0.99, box=[[60, 20], [320, 20], [320, 38], [60, 38]]),
            OCRLine(text="李博文;好了", score=0.99, box=[[60, 42], [160, 42], [160, 58], [60, 58]]),
        ],
        area_width=400.0,
    )
    assert len(rows) == 1
    assert rows[0].sender_name == "李博文"
    assert rows[0].preview_text == "好了"

    # 3) Explicit mch_id='61412' MUST NOT match HQ '36047' if 61412 is absent from unfiltered rows
    resolver = StoreResolver(settings.store_aliases, settings.store_catalog)
    clues = StoreClues(
        session_name="【VIP】【深圳星美电竞】售后群",
        brand="星美电竞",
        city="深圳",
        branch_raw="星美电竞（华强广场店）",
        branch_clean="华强广场",
        branch_core="华强广场",
        explicit_mch_id="61412",
        explicit_server_id="36047",
    )
    res = resolver.disambiguate(
        clues,
        [StoreCandidate(row_index=0, server_id="36047", mch_id="36047", name="星美电竞", city="广东 深圳 罗湖", is_online=True)],
        query_used="61412",
    )
    assert res.status == "not_found"

    # 4) '27719833反20网费' -> +20 netfee
    acts = extract_composite_actions("27719833反20网费")
    assert len(acts) == 1 and acts[0].intent == "yinxing_netfee_adjust"
    assert acts[0].fields.get("uid") == "27719833" and acts[0].fields.get("money") == "20"

    # 5) #1357: Context-UID leak shield — explicit UID in raw_text blocks leaked UID from recent_context!
    from src.brain.composite import merge_llm_with_deterministic_actions
    from src.brain.models import PlannedAction

    leaked_llm = [
        PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "26036161,26012825", "coupon_keyword": "50", "quantity": "2"}),
        PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "26036161,26012825", "money": "100"}),
    ]
    cleaned = merge_llm_with_deterministic_actions(leaked_llm, "26036161扣两张50的卷补100")
    assert all(a.fields.get("uid") == "26036161" for a in cleaned)
    assert len(cleaned) == 2

    # 6) #1361: Trivial '好了' with attached open-chat screenshot MUST still be ignored in 0ms!
    from src.brain.classifier import MessageClassifier
    from src.brain.providers import LLMRouter

    clf = MessageClassifier(LLMRouter(settings.llm), settings.llm, settings.group_policy)
    ack_msg = IncomingMessage(
        session_name="【VIP】【深圳星美电竞】售后群",
        session_type=SessionType.GROUP,
        sender_name="群成员",
        carrier_type=CarrierType.TEXT,
        text="好了",
        image_bytes=b"FAKE_CHAT_PANE_PNG",
    )
    fast = clf.prefilter(ack_msg)
    assert fast is not None and fast.message_category.value == "ignore"

    # 7) #1366: LLM store tiebreaker grounding rejects hallucinated 致远网吧-智盈电竞 for unrelated a电竞娱乐综合体七月
    from src.brain.router import BusinessBrain
    from src.brain.store_catalog import CatalogStore

    st_zhiyuan = CatalogStore(server_id="56136", mch_id="65765", name="致远网吧-智盈电竞", city="乌鲁木齐")
    assert BusinessBrain._tiebreaker_pick_is_grounded(
        st_zhiyuan, chain_brand="智盈电竞", sender_name="a电竞娱乐综合体七月", text="@TM玩吧-李博文补40网费"
    ) is False
    st_jixiang = CatalogStore(server_id="36294", mch_id="70001", name="BE电竞（吉祥店）", city="深圳")
    assert BusinessBrain._tiebreaker_pick_is_grounded(
        st_jixiang, chain_brand="BE电竞", sender_name="吉羊店-小王", text="26036161补20"
    ) is True
    store.close()
