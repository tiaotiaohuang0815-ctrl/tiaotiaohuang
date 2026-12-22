"""Comprehensive tests for multi-action composite Yinxing workflows:
1. 核销四张50卷补200@许太仁 (multi-coupon cancel + netfee + @mention & UID sanitization + 7B drop recovery)
2. 金额不一致风控拦截 (核销两张50补200 -> need_human)
3. 一句话三连操作: 补网费 + 发券 + 改等级
4. 扣积分补网费 (deduction-first ordering + real points math + insufficient-points fail-fast abort)
5. 扣券再补券 (cancel coupon + reissue coupon + insufficient-coupon fail-fast abort)
6. 影子试跑零银杏后台调用验证
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.brain.composite import (
    extract_composite_actions,
    parse_cn_int,
    strip_at_mentions,
    validate_composite_risk,
)
from src.brain.models import CarrierType, IncomingMessage, SessionType
from src.brain.providers import BaseLLMProvider, LLMRequest, LLMResponse, LLMRouter
from src.config import ProviderConfig, load_settings
from src.pipeline import AutopilotPipeline
from src.web_actions.browser import ActionExecutionContext
from src.web_actions.flow_runner import register_yaml_flows
from src.web_actions.registry import ActionRegistry
from src.web_ui.server import create_app


class _StubLLM(BaseLLMProvider):
    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(
            ProviderConfig(
                name="stub-7b",
                protocol="openai_compatible",
                enabled=True,
                model="qwen2.5-vl-7b-stub",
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


class _FakeDialog:
    def __init__(self, page: "_FakeMultiPage") -> None:
        self._page = page

    def accept(self) -> None:
        self._page.dialogs_accepted.append(True)


class _FakeIndexedLocator:
    def __init__(self, page: "_FakeMultiPage", selector: str, idx: int | None = None) -> None:
        self._page = page
        self._selector = selector
        self._idx = idx

    @property
    def first(self) -> "_FakeIndexedLocator":
        return _FakeIndexedLocator(self._page, self._selector, 0)

    def nth(self, idx: int) -> "_FakeIndexedLocator":
        return _FakeIndexedLocator(self._page, self._selector, idx)

    def count(self) -> int:
        if ".cp-chk" in self._selector:
            return self._page.available_coupons
        return 1

    def wait_for(self, **kwargs: Any) -> None:
        self._page.events.append(("wait_for", self._selector))

    def fill(self, value: str) -> None:
        self._page.events.append(("fill", self._selector, value))
        if "积分" in self._selector:
            self._page.current_points_value = value

    def input_value(self) -> str:
        if "积分" in self._selector:
            return self._page.current_points_value
        return ""

    def click(self) -> None:
        self._page.events.append(("click", self._selector, self._idx))
        if "取消" in self._selector and self._page._dialog_handler is not None:
            h = self._page._dialog_handler
            self._page._dialog_handler = None
            h(_FakeDialog(self._page))

    def dblclick(self) -> None:
        self._page.events.append(("dblclick", self._selector))

    def inner_text(self) -> str:
        return self._page.log_text


class _FakeMultiPage:
    def __init__(self, *, available_coupons: int = 4, current_points: str = "2500", log_text: str = "✅ 操作成功") -> None:
        self.url = "http://8.156.41.136:8445/?page=优惠券"
        self.available_coupons = available_coupons
        self.current_points_value = current_points
        self.log_text = log_text
        self.events: list[tuple[Any, ...]] = []
        self.dialogs_accepted: list[bool] = []
        self._dialog_handler: Any = None

    def goto(self, url: str, **kwargs: Any) -> None:
        self.url = url
        self.events.append(("goto", url))

    def once(self, event_name: str, handler: Any) -> None:
        if event_name == "dialog":
            self._dialog_handler = handler

    def locator(self, selector: str) -> _FakeIndexedLocator:
        return _FakeIndexedLocator(self, selector)

    def evaluate(self, script: str, arg: Any = None) -> Any:
        if "#ncj-store-table" in script:
            return [
                {
                    "row_index": 0,
                    "is_online": True,
                    "server_id": "36047",
                    "mch_id": "36070",
                    "name": "星美电竞(万象店)",
                    "city": "深圳",
                }
            ]
        if "tr[data-cid]" in script:
            return [
                {
                    "cid": f"cid_{i}",
                    "grant_time": f"2026-12-20 10:0{i}:00",
                    "expire_time": f"2026-12-2{i + 1} 23:59:59",
                    "name": "50元网费赠送券",
                    "face_value": "50.00",
                    "store_name": "星美电竞(万象店)",
                    "status": "待使用",
                    "remark": "1",
                }
                for i in range(self.available_coupons)
            ]
        return None

    def screenshot(self, path: str, full_page: bool = False) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"PNG")


def test_chinese_numerals_at_mention_strip_and_composite_extraction() -> None:
    assert parse_cn_int("四") == 4
    assert parse_cn_int("两") == 2
    assert parse_cn_int("十二") == 12
    assert strip_at_mentions("26001386核销四张50卷补200@许太仁\u2005") == "26001386核销四张50卷补200"

    # 1) 核销四张50卷补200
    a1 = extract_composite_actions("26001386核销四张50卷补200@许太仁\u2005")
    assert [a.intent for a in a1] == ["yinxing_cancel_coupon", "yinxing_netfee_adjust"]
    assert a1[0].fields["uid"] == "26001386"
    assert a1[0].fields["coupon_keyword"] == "50"
    assert a1[0].fields["quantity"] == "4"
    assert a1[1].fields["money"] == "200"
    assert validate_composite_risk(a1) is None

    # 2) Customer-explicit promo write-off + bonus topup (e.g. '25864052 核销一张100补20') executes as instructed!
    a_promo = extract_composite_actions("25864052核销一张100补20")
    assert [a.intent for a in a_promo] == ["yinxing_cancel_coupon", "yinxing_netfee_adjust"]
    assert a_promo[0].fields["coupon_keyword"] == "100"
    assert a_promo[1].fields["money"] == "20"
    assert validate_composite_risk(a_promo, "25864052核销一张100补20") is None

    # 3) Three-in-one: 补网费 + 发券 + 改等级
    a3 = extract_composite_actions("28535195补20网费，发一张10元饮品券，再改成黄金会员")
    assert [a.intent for a in a3] == [
        "yinxing_netfee_adjust",
        "yinxing_issue_coupon",
        "yinxing_update_level",
    ]
    assert a3[0].fields["money"] == "20"
    assert a3[1].fields["coupon_name"] == "10元饮品券"
    assert a3[1].fields["quantity"] == "1"
    assert a3[2].fields["target_level"] == "黄金会员"

    # 4) 扣积分补网费 (even written in reverse order, deduction MUST be sorted FIRST!)
    a4 = extract_composite_actions("28991518补20网费，扣1000积分")
    assert [a.intent for a in a4] == ["yinxing_points_adjust", "yinxing_netfee_adjust"]
    assert a4[0].fields["points_delta"] == "-1000"
    assert a4[1].fields["money"] == "20"

    # 5) 扣券再补券
    a5 = extract_composite_actions("28059892核销一张4小时券再补发一张6小时券")
    assert [a.intent for a in a5] == ["yinxing_cancel_coupon", "yinxing_issue_coupon"]
    assert a5[0].fields["coupon_keyword"] == "4小时券"
    assert a5[0].fields["quantity"] == "1"
    assert a5[1].fields["coupon_name"] == "6小时券"
    assert a5[1].fields["quantity"] == "1"


def test_7b_drop_recovery_and_uid_sanitization_in_shadow_mode(tmp_path: Path) -> None:
    """Even if a local 7B model drops '核销四张50卷' and leaks '许太仁' into uid,
    the composite safety guard repairs uid and executes BOTH steps in deduction-first order!
    """
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "comp_shadow.db"
    settings.ops.alert_webhook_url = ""

    # Simulate exact real 7B mistake observed earlier: missed cancel_coupon & leaked 许太仁 into uid
    stub_7b = _StubLLM(
        {
            "message_category": "actionable",
            "intent": "yinxing_netfee_adjust",
            "confidence": 0.95,
            "fields": {"uid": "26001386,许太仁", "money": "200"},
            "missing_fields": [],
            "need_human": False,
            "reason": "补200网费",
        }
    )
    pipe = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub_7b]))

    # Guard against any real browser launch
    browser_calls = 0

    def _forbid_exec(*args: Any, **kwargs: Any) -> Any:
        nonlocal browser_calls
        browser_calls += 1
        raise AssertionError("Shadow trial must not touch Yinxing Web backend!")

    pipe.action_executor.execute = _forbid_exec  # type: ignore[method-assign]

    outcome = pipe.handle_message(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="星美电竞（万象店）客服 @微信",
            carrier_type=CarrierType.TEXT,
            text="26001386核销四张50卷补200@许太仁\u2005",
        )
    )
    assert browser_calls == 0
    assert outcome.status == "shadow_ready"
    assert outcome.decision is not None
    assert [a.intent for a in outcome.decision.actions] == ["yinxing_cancel_coupon", "yinxing_netfee_adjust"]
    assert outcome.decision.actions[0].fields["uid"] == "26001386"
    assert outcome.decision.actions[0].fields["quantity"] == "4"
    assert outcome.decision.actions[0].fields["matched_mch_id"] == "36070"
    assert outcome.decision.actions[1].fields["uid"] == "26001386"
    assert outcome.decision.actions[1].fields["money"] == "200"
    assert "许太仁" not in (outcome.reply_text or "")
    assert "[1/2]" in (outcome.reply_text or "") and "[2/2]" in (outcome.reply_text or "")
    pipe.store.close()


def test_multi_coupon_checkbox_and_points_shortage_fail_fast(tmp_path: Path) -> None:
    """Browser-level verification:
    - 4 coupons available -> checks 4 checkboxes [0,1,2,3] & succeeds
    - Only 2 coupons available when 4 requested -> FAILS immediately (never submits!)
    - Points 2500 - 1000 -> fills '1500' & succeeds
    - Points 600 - 1000 -> FAILS immediately (insufficient points!)
    """
    settings = load_settings()
    settings.project_root = tmp_path
    reg = register_yaml_flows(ActionRegistry(), settings.action_flows)

    cancel_spec = reg.get("yinxing_cancel_coupon")
    points_spec = reg.get("yinxing_points_adjust")
    assert cancel_spec and cancel_spec.handler
    assert points_spec and points_spec.handler

    # 1) 4 coupons available -> checks exact 4 boxes (0, 1, 2, 3) and clicks 取消
    page_ok = _FakeMultiPage(available_coupons=5, log_text="✅ 作废成功(4张)")
    ctx_ok = ActionExecutionContext(page_ok, settings, "星美群", False, tmp_path / "shots")
    res_ok = cancel_spec.handler(
        {"store_keyword": "36070", "uid": "26001386", "coupon_keyword": "50", "quantity": "4"},
        ctx_ok,
    )
    assert res_ok.success is True
    chk_clicks = [e for e in page_ok.events if e[0] == "click" and ".cp-chk" in str(e[1])]
    assert [str(c[1]) for c in chk_clicks] == [
        f'.classic-main tbody tr[data-cid="cid_{i}"] .cp-chk' for i in range(4)
    ]
    assert page_ok.dialogs_accepted == [True]

    # 2) Only 2 coupons available when 4 requested -> aborts BEFORE clicking 取消!
    page_short = _FakeMultiPage(available_coupons=2)
    ctx_short = ActionExecutionContext(page_short, settings, "星美群", False, tmp_path / "shots")
    res_short = cancel_spec.handler(
        {"store_keyword": "36070", "uid": "26001386", "coupon_keyword": "50", "quantity": "4"},
        ctx_short,
    )
    assert res_short.success is False
    assert "不足" in (res_short.error or "")
    assert not any(e[0] == "click" and "取消" in str(e[1]) for e in page_short.events)

    # 3) Points 2500 - 1000 -> fills 1500 and clicks 修改积分
    page_pts = _FakeMultiPage(current_points="2500", log_text="✅ 积分 2500 → 1500")
    ctx_pts = ActionExecutionContext(page_pts, settings, "轻酷群", False, tmp_path / "shots")
    res_pts = points_spec.handler(
        {"store_keyword": "36070", "uid": "28991518", "points_delta": "-1000"},
        ctx_pts,
    )
    assert res_pts.success is True
    assert ("fill", 'label.ifield:has-text("积分") input', "1500") in page_pts.events
    assert any(e[0] == "click" and "修改积分" in str(e[1]) for e in page_pts.events)

    # 4) Points 600 - 1000 -> aborts BEFORE clicking 修改积分!
    page_low = _FakeMultiPage(current_points="600")
    ctx_low = ActionExecutionContext(page_low, settings, "轻酷群", False, tmp_path / "shots")
    res_low = points_spec.handler(
        {"store_keyword": "36070", "uid": "28991518", "points_delta": "-1000"},
        ctx_low,
    )
    assert res_low.success is False
    assert "积分不足" in (res_low.error or "")
    assert not any(e[0] == "click" and "修改积分" in str(e[1]) for e in page_low.events)


def test_composite_fail_fast_stops_step2_when_step1_fails(tmp_path: Path) -> None:
    """In real execution mode, if Step 1 (deduct points / cancel coupons) fails,
    Step 2 (top-up netfee) MUST NEVER execute!
    """
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = False
    settings.web_actions.shadow_skip_web_browser = False
    settings.web_actions.dry_run_writes = False
    settings.app.db_path = "failfast.db"
    settings.ops.alert_webhook_url = ""

    stub = _StubLLM(
        {
            "message_category": "actionable",
            "confidence": 0.95,
            "actions": [
                {"intent": "yinxing_points_adjust", "fields": {"uid": "28991518", "points_delta": "-1000"}},
                {"intent": "yinxing_netfee_adjust", "fields": {"uid": "28991518", "money": "20"}},
            ],
            "reason": "扣1000积分补20网费",
        }
    )
    pipe = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub]))

    executed: list[str] = []

    def _fake_execute(action_name: str, fields: dict[str, Any], **kwargs: Any) -> Any:
        from src.brain.models import ActionResult

        executed.append(action_name)
        if action_name == "yinxing_points_adjust":
            return ActionResult(success=False, action_name=action_name, error="会员积分不足：当前 600 < 1000")
        return ActionResult(success=True, action_name=action_name, summary="已补20网费")

    pipe.action_executor.execute = _fake_execute  # type: ignore[method-assign]

    outcome = pipe.handle_message(
        IncomingMessage(
            session_name="【VIP】深圳【轻酷电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="轻酷棋牌+电竞京基百纳店 @轻酷电竞",
            carrier_type=CarrierType.TEXT,
            text="28991518扣1000积分补20网费",
        )
    )
    assert outcome.status == "need_human"
    assert executed == ["yinxing_points_adjust"]  # Step 2 (yinxing_netfee_adjust) MUST NOT be called!
    assert "中止后续步骤" in outcome.reason
    pipe.store.close()


def test_simulator_api_all_composite_presets() -> None:
    app = create_app()
    client = TestClient(app)

    cases = [
        (
            "【VIP】【深圳星美电竞】售后群",
            "星美电竞（万象店）客服 @微信",
            "26001386核销四张50卷补200@许太仁 ",
            ["yinxing_cancel_coupon", "yinxing_netfee_adjust"],
            "shadow_ready",
        ),
        (
            "【VIP】【深圳BE电竞】售后群",
            "BE电竞（南岭汇佳店）客服 @微信",
            "28535195补20网费，发一张10元饮品券，再改成黄金会员",
            ["yinxing_netfee_adjust", "yinxing_issue_coupon", "yinxing_update_level"],
            "shadow_ready",
        ),
        (
            "【VIP】深圳【轻酷电竞】售后群",
            "轻酷棋牌+电竞京基百纳店 @轻酷电竞",
            "28991518扣1000积分补20网费",
            ["yinxing_points_adjust", "yinxing_netfee_adjust"],
            "shadow_ready",
        ),
        (
            "【VIP】深圳【轻酷电竞】售后群",
            "轻酷电竞壹城中心店-前台 @轻酷电竞",
            "28059892核销一张4小时券再补发一张6小时券",
            ["yinxing_cancel_coupon", "yinxing_issue_coupon"],
            "shadow_ready",
        ),
        (
            "【VIP】【深圳星美电竞】售后群",
            "星美电竞（万象店）客服 @微信",
            "25864052核销一张100补20",
            ["yinxing_cancel_coupon", "yinxing_netfee_adjust"],
            "shadow_ready",
        ),
    ]
    for sess, sender, text, expected_intents, expected_status in cases:
        r = client.post(
            "/api/simulate",
            json={
                "session_name": sess,
                "session_type": "group",
                "sender_name": sender,
                "carrier_type": "text",
                "text": text,
                "mode": "offline_rule_test",
                "save_to_db": False,
            },
        )
        assert r.status_code == 200
        out = r.json()["outcome"]
        assert out["status"] == expected_status, f"Failed for {text}: {out}"
        assert [a["intent"] for a in out["decision"]["actions"]] == expected_intents


def test_production_shadow_edge_cases_and_llm_post_corrections(tmp_path: Path) -> None:
    """Regression suite built directly from the 155 real shadow-trial messages."""
    from src.brain.composite import merge_llm_with_deterministic_actions
    from src.brain.models import PlannedAction

    # 1) Shorthand without '券' / without '核销' + LLM misclassified as issue_coupon -> corrected!
    p1 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_issue_coupon", fields={"uid": "25991730", "coupon_name": "50", "quantity": "1"})],
        "25991730一张50补50",
    )
    assert [a.intent for a in p1] == ["yinxing_cancel_coupon", "yinxing_netfee_adjust"]
    assert p1[0].fields["coupon_keyword"] == "50" and p1[0].fields["quantity"] == "1"
    assert p1[1].fields["money"] == "50"

    # 2) '25622359核销一张20补20' (omitted '券')
    p2 = extract_composite_actions("25622359核销一张20补20")
    assert [a.intent for a in p2] == ["yinxing_cancel_coupon", "yinxing_netfee_adjust"]
    assert p2[0].fields["coupon_keyword"] == "20" and p2[1].fields["money"] == "20"

    # 3) '26022593扣3张补150' -> infers 50元券 x3 + 补150 AND strips hallucinated points_adjust from 7B!
    p3 = merge_llm_with_deterministic_actions(
        [
            PlannedAction(intent="yinxing_points_adjust", fields={"uid": "26022593", "points_delta": "-300"}),
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "26022593", "money": "150"}),
        ],
        "26022593扣3张补150",
    )
    assert [a.intent for a in p3] == ["yinxing_cancel_coupon", "yinxing_netfee_adjust"]
    assert p3[0].fields["coupon_keyword"] == "50" and p3[0].fields["quantity"] == "3"
    assert p3[1].fields["money"] == "150"

    # 4) '26005658扣掉全部积分补200' -> forces target_points=0 FIRST even if 7B copied '200' into target_points!
    p4 = merge_llm_with_deterministic_actions(
        [
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "26005658", "money": "200"}),
            PlannedAction(intent="yinxing_points_adjust", fields={"uid": "26005658", "target_points": "200"}),
        ],
        "26005658扣掉全部积分补200",
    )
    assert [a.intent for a in p4] == ["yinxing_points_adjust", "yinxing_netfee_adjust"]
    assert p4[0].fields["target_points"] == "0" and p4[1].fields["money"] == "200"

    # 5) '25408561补10（活动）' misclassified as issue_coupon -> corrected to netfee_adjust!
    p5 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_issue_coupon", fields={"uid": "25408561", "coupon_name": "(活动)"})],
        "25408561补10（活动）",
    )
    assert [a.intent for a in p5] == ["yinxing_netfee_adjust"]
    assert p5[0].fields["money"] == "10" and p5[0].fields.get("remark") == "活动"

    # 6) '27971777帮忙补6小时' misclassified as 6 yuan netfee -> corrected to 6小时券!
    p6 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "27971777", "money": "6"})],
        "27971777帮忙补6小时",
    )
    assert [a.intent for a in p6] == ["yinxing_issue_coupon"]
    assert p6[0].fields["coupon_name"] == "6小时券"

    # 7) Multi-line different UID + different amount -> split into 2 netfee actions!
    p7 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "28977147,28991781", "money": "88,-9"})],
        "28977147补88网费\n28991781补9元网费",
    )
    assert [(a.intent, a.fields["uid"], a.fields["money"]) for a in p7] == [
        ("yinxing_netfee_adjust", "28977147", "88"),
        ("yinxing_netfee_adjust", "28991781", "9"),
    ]

    # 8) Glued 24-digit UIDs for single-UID coupon cancel -> expanded into 3 sequential actions!
    p8 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "26035662,26035665,26035664", "coupon_keyword": "饮料券"})],
        "260356622603566526035664各核销一张饮料券",
    )
    assert [(a.intent, a.fields["uid"], a.fields["coupon_keyword"]) for a in p8] == [
        ("yinxing_cancel_coupon", "26035662", "饮料券"),
        ("yinxing_cancel_coupon", "26035665", "饮料券"),
        ("yinxing_cancel_coupon", "26035664", "饮料券"),
    ]

    # 9) Wildcard '核销所有券补250' and OCR-typo negative sign '夜9元网费' -> MUST block & escalate!
    r_all = validate_composite_risk(extract_composite_actions("26035691核销所有券补250"), "26035691核销所有券补250")
    assert r_all is not None and "所有" in r_all

    r_ocr_neg = validate_composite_risk(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "28991781", "money": "-9"})],
        "28991781夜9元网费",
    )
    assert r_ocr_neg is not None and "OCR" in r_ocr_neg

    # 10) 5-minute semantic dedup catches OCR jitter but ALLOWS legitimately different amounts!
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "dedup_test.db"
    settings.ops.alert_webhook_url = ""

    stub = _StubLLM(
        {
            "message_category": "actionable",
            "intent": "yinxing_netfee_adjust",
            "confidence": 0.95,
            "fields": {"uid": "28991781", "money": "9"},
            "missing_fields": [],
            "need_human": False,
            "reason": "补9元网费",
        }
    )
    pipe = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub]))
    m1 = IncomingMessage(
        session_name="【VIP】深圳【轻酷电竞】售后群",
        session_type=SessionType.GROUP,
        sender_name="轻酷电竞民治店",
        carrier_type=CarrierType.TEXT,
        text="28991781补9元网费",
    )
    o1 = pipe.handle_message(m1)
    assert o1.status == "shadow_ready"

    # OCR 1-char jitter ('售后群外' + '轻醋' + '夜9元') within 5 min -> skipped as duplicate!
    m2 = IncomingMessage(
        session_name="【VIP】深圳【轻酷电竞】售后群外",
        session_type=SessionType.GROUP,
        sender_name="轻醋电竞民治店",
        carrier_type=CarrierType.TEXT,
        text="28991781夜9元网费",
    )
    o2 = pipe.handle_message(m2)
    assert o2.status == "duplicate"

    # Legitimate different amount (20 instead of 9) for same UID -> MUST NOT be treated as duplicate!
    stub.payload = {
        "message_category": "actionable",
        "intent": "yinxing_netfee_adjust",
        "confidence": 0.95,
        "fields": {"uid": "28991781", "money": "20"},
        "missing_fields": [],
        "need_human": False,
        "reason": "补20元网费",
    }
    m3 = IncomingMessage(
        session_name="【VIP】深圳【轻酷电竞】售后群",
        session_type=SessionType.GROUP,
        sender_name="轻酷电竞民治店",
        carrier_type=CarrierType.TEXT,
        text="28991781补20元网费",
    )
    o3 = pipe.handle_message(m3)
    assert o3.status == "shadow_ready"
    pipe.store.close()
