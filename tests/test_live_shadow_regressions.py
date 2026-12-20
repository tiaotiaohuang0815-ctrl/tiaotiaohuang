"""Regression tests directly captured from live 18-group shadow mode traffic (#171-#230):

1. #196 '25494829撤销130' -> deduct netfee (-130), NOT cancel coupon;
   while #193 '28990587补10撤销卡里10元进群券' STILL cancels coupon + adds netfee!
2. #187 '28034308改一下会员\\n@张珂' -> yinxing_update_level asking for 目标会员等级 (NEVER '无'!).
3. #189 '改成临时卡' -> yinxing_update_level(target_level='临时卡').
4. #190 '改了\\n1\\n1' -> prefilter immediately returns IGNORE (0 LLM calls).
5. #219 '@谭伟顾客本金买不了自制饮品' -> tech/product config question escalates to need_human,
   NEVER replies asking for '8位会员ID、目标会员等级'.
6. #221 '25907252扣3k积分补两百' -> parses points_delta='-3000' and money='200'.
7. HQ#7 '27895784补3027895788补15' -> glued single-line multi-UID split into 2 netfee actions.
8. HQ#10 '28880896@张珂补20网费' & #211 '@A玩吧旋转牛马27479724补10网费..' -> glued @mention stripped safely.
9. HQ#8 sender='工灯湖-周水林' (OCR typo for 千灯湖) -> matches 星美电竞（千灯湖店）(68143)!
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.brain.composite import (
    extract_composite_actions,
    merge_llm_with_deterministic_actions,
    strip_at_mentions,
)
from src.brain.models import CarrierType, IncomingMessage, PlannedAction, SessionType
from src.brain.providers import BaseLLMProvider, LLMRequest, LLMResponse, LLMRouter
from src.brain.store_resolver import StoreResolver
from src.config import ProviderConfig, load_settings
from src.pipeline import AutopilotPipeline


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


def test_live_case_196_revoke_netfee_vs_193_revoke_coupon() -> None:
    # #196: bare '撤销130' (no 券/张) -> netfee deduction -130
    a196 = extract_composite_actions("25494829撤销130")
    assert [a.intent for a in a196] == ["yinxing_netfee_adjust"]
    assert a196[0].fields["uid"] == "25494829"
    assert a196[0].fields["money"] == "-130"

    # Even if 7B misclassifies '25494829撤销130' as yinxing_cancel_coupon, Correction H fixes it!
    fixed = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "25494829", "coupon_keyword": "130"})],
        "25494829撤销130",
    )
    assert [a.intent for a in fixed] == ["yinxing_netfee_adjust"]
    assert fixed[0].fields["money"] == "-130"

    # #193: '28990587补10撤销卡里10元进群券' STILL cancels '10元进群券' BEFORE adding +10 netfee!
    a193 = extract_composite_actions("28990587补10撤销卡里10元进群券")
    assert [a.intent for a in a193] == ["yinxing_cancel_coupon", "yinxing_netfee_adjust"]
    assert a193[0].fields["coupon_keyword"] == "10元进群券"
    assert a193[1].fields["money"] == "10"

    # Even if 7B leaks '-' from '撤销卡里10元进群券' onto money='-10', merge repairs it to '+10'!
    fixed193 = merge_llm_with_deterministic_actions(
        [
            PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "28990587", "coupon_keyword": "卡里10元进群券"}),
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "28990587", "money": "-10"}),
        ],
        "28990587补10撤销卡里10元进群券",
    )
    assert fixed193[0].fields["coupon_keyword"] == "10元进群券"
    assert fixed193[1].fields["money"] == "10"


def test_live_case_221_3k_points_cn_money_and_hq7_glued_pairs_and_glued_mentions() -> None:
    # #221: 3k points + 两百 (and rescue 7B hallucinating target_points='200'!)
    a221 = extract_composite_actions("25907252扣3k积分补两百")
    assert [a.intent for a in a221] == ["yinxing_points_adjust", "yinxing_netfee_adjust"]
    assert a221[0].fields["points_delta"] == "-3000"
    assert a221[1].fields["money"] == "200"
    fixed221 = merge_llm_with_deterministic_actions(
        [
            PlannedAction(intent="yinxing_points_adjust", fields={"uid": "25907252", "target_points": "200"}),
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "25907252", "money": "200"}),
        ],
        "25907252扣3k积分补两百",
    )
    assert fixed221[0].fields.get("points_delta") == "-3000"
    assert "target_points" not in fixed221[0].fields

    # HQ#7: glued single-line multi-UID distinct-amount netfee (and rescue 7B flipping -15!)
    ahq7 = extract_composite_actions("27895784补3027895788补15")
    assert [a.intent for a in ahq7] == ["yinxing_netfee_adjust", "yinxing_netfee_adjust"]
    assert ahq7[0].fields == {"uid": "27895784", "money": "30"}
    assert ahq7[1].fields == {"uid": "27895788", "money": "15"}
    fixed_hq7 = merge_llm_with_deterministic_actions(
        [
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "27895788", "money": "-15"}),
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "27895784", "money": "30"}),
        ],
        "27895784补3027895788补15",
    )
    assert [(a.fields["uid"], a.fields["money"]) for a in fixed_hq7] == [("27895784", "30"), ("27895788", "15")]

    # HQ#10 & #211: glued @mentions must NEVER eat UIDs or '补20网费'
    assert "补20网费" in strip_at_mentions("28880896@张珂补20网费")
    ahq10 = extract_composite_actions("28880896@张珂补20网费")
    assert [a.intent for a in ahq10] == ["yinxing_netfee_adjust"]
    assert ahq10[0].fields["uid"] == "28880896"
    assert ahq10[0].fields["money"] == "20"

    a211 = extract_composite_actions("@A玩吧旋转牛马27479724补10网费..")
    assert [a.intent for a in a211] == ["yinxing_netfee_adjust"]
    assert a211[0].fields["uid"] == "27479724"
    assert a211[0].fields["money"] == "10"

    # #189: 改成临时卡
    a189 = extract_composite_actions("改成临时卡")
    assert [a.intent for a in a189] == ["yinxing_update_level"]
    assert a189[0].fields["target_level"] == "临时卡"


def test_live_case_187_190_219_prefilter_missing_fields_and_member_info_guard(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "live_reg.db"
    settings.ops.alert_webhook_url = ""

    # 1) #190 '改了\n1\n1' -> ignored immediately by prefilter (0 LLM calls!)
    stub_unused = _StubLLM({"message_category": "actionable", "intent": "yinxing_netfee_adjust", "confidence": 0.9})
    pipe190 = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub_unused]))
    out190 = pipe190.handle_message(
        IncomingMessage(
            session_name="【VIP】广州【青柠电竞售后群】",
            session_type=SessionType.GROUP,
            sender_name="青柠电竞(域拓店）",
            carrier_type=CarrierType.TEXT,
            text="改了\n1\n1",
        )
    )
    assert out190.status == "ignored"
    assert out190.provider_used == "prefilter"
    pipe190.store.close()

    # 2) #187 '28034308改一下会员\n@张珂' -> 7B returned member_info + missing=['无']
    #    Must convert to yinxing_update_level and ask for 目标会员等级 (NEVER '无'!)
    stub187 = _StubLLM(
        {
            "message_category": "actionable",
            "intent": "yinxing_member_info",
            "confidence": 0.9,
            "fields": {"uid": "28034308"},
            "missing_fields": ["无"],
            "need_human": False,
            "reason": "改会员",
        }
    )
    settings.app.db_path = "live_reg_187.db"
    pipe187 = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub187]))
    out187 = pipe187.handle_message(
        IncomingMessage(
            session_name="【VIP】广州【青柠电竞售后群】",
            session_type=SessionType.GROUP,
            sender_name="青柠电竞(域拓店）",
            carrier_type=CarrierType.TEXT,
            text="28034308改一下会员\n@张珂",
        )
    )
    assert out187.status == "shadow_ready"
    assert out187.decision is not None and out187.decision.intent == "yinxing_update_level"
    assert "目标会员等级" in (out187.reply_text or "")
    assert "无，" not in (out187.reply_text or "")
    pipe187.store.close()

    # 3) #219 '@谭伟顾客本金买不了自制饮品' -> 7B hallucinated yinxing_member_info + missing=['8位会员ID','目标会员等级']
    #    Must escalate to need_human (NEVER spam reply asking for UID & level!)
    stub219 = _StubLLM(
        {
            "message_category": "actionable",
            "intent": "yinxing_member_info",
            "confidence": 0.9,
            "fields": {},
            "missing_fields": ["8位会员ID", "目标会员等级"],
            "need_human": False,
            "reason": "查询会员信息",
        }
    )
    settings.app.db_path = "live_reg_219.db"
    pipe219 = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub219]))
    out219 = pipe219.handle_message(
        IncomingMessage(
            session_name="【VIP】【西安速酷电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="金涛沱店-马永凡，经理",
            carrier_type=CarrierType.TEXT,
            text="@谭伟顾客本金买不了自制饮品",
        )
    )
    assert out219.status == "need_human"
    assert out219.reply_text is None
    pipe219.store.close()


def test_live_case_hq8_ocr_typo_sender_gongdenghu_matches_qiandenghu() -> None:
    settings = load_settings()
    resolver = StoreResolver(settings.store_aliases, settings.store_catalog)
    clues = resolver.resolve_clues(
        session_name="【VIP】【深圳星美电竞】售后群",
        sender_name="工灯湖-周水林",
        text="25870346扣3000积分补200网费",
    )
    assert clues.explicit_mch_id == "68143"
    assert clues.explicit_server_id == "36047"
    assert "千灯湖" in clues.branch_raw


def test_round2_live_cases_cn_coupon_multi_uid_baoan_huaqiang_and_level_guard(tmp_path: Path) -> None:
    from src.brain.composite import expand_multi_uid_actions, validate_composite_risk
    from src.storage.db import StateStore

    # 1) HQ#15: '26033502，26033503各扣两张五十券补一百' -> Chinese '五十券'->'50', '一百'->'100',
    #    multi-UID expansion (2x2x50 == 2x100 == 200) MUST pass risk guard!
    raw_acts = extract_composite_actions("26033502，26033503各扣两张五十券补一百")
    exp_acts = expand_multi_uid_actions(raw_acts)
    assert [a.intent for a in exp_acts] == [
        "yinxing_cancel_coupon",
        "yinxing_cancel_coupon",
        "yinxing_netfee_adjust",
    ]
    assert exp_acts[0].fields == {"uid": "26033502", "coupon_keyword": "50", "quantity": "2"}
    assert exp_acts[1].fields == {"uid": "26033503", "coupon_keyword": "50", "quantity": "2"}
    assert exp_acts[2].fields["money"] == "100"
    assert validate_composite_risk(exp_acts, "26033502，26033503各扣两张五十券补一百") is None

    # 2) Xi'an Kuyu live case: '26409198，发10元网费和一张3小时包时.'
    akuyu = extract_composite_actions("26409198，发10元网费和一张3小时包时.")
    assert [a.intent for a in akuyu] == ["yinxing_netfee_adjust", "yinxing_issue_coupon"]
    assert akuyu[0].fields["money"] == "10"
    assert akuyu[1].fields["coupon_name"] == "3小时券"
    assert akuyu[1].fields["quantity"] == "1"

    # 3) #259: custom store level name '改星河会员'
    a259 = extract_composite_actions("@谭伟你好，这个27167315改星河会员")
    assert [a.intent for a in a259] == ["yinxing_update_level"]
    assert a259[0].fields["uid"] == "27167315"
    assert a259[0].fields["target_level"] == "星河会员"

    # 4) HQ#11: '宝安华强店陈振宇' -> 星美电竞（华强广场店）(61412), and HQ#10: '惠州云小样东湖店' -> 74519
    settings = load_settings()
    resolver = StoreResolver(settings.store_aliases, settings.store_catalog)
    cl_hq11 = resolver.resolve_clues(
        session_name="【VIP】【深圳星美电竞】售后群",
        sender_name="宝安华强店陈振宇",
        text="26035748各补10好评",
    )
    assert cl_hq11.explicit_mch_id == "61412"
    cl_hq10 = resolver.resolve_clues(
        session_name="【VIP】【深圳酷玩电竞】售后群",
        sender_name="惠州云小样东湖店",
        text="28880896@张珂补20网费",
    )
    assert cl_hq10.explicit_mch_id == "74519"

    # 5) #243: '别的店我也只开了这个就可以\n那麻烦你这边帮我设置一下，谢谢' -> escalate to need_human,
    #    NEVER reply asking for '8位会员ID、目标会员等级'!
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "live_reg_243.db"
    settings.ops.alert_webhook_url = ""
    stub243 = _StubLLM(
        {
            "message_category": "actionable",
            "intent": "yinxing_update_level",
            "confidence": 0.9,
            "fields": {},
            "missing_fields": ["8位会员ID", "目标会员等级"],
            "need_human": False,
            "reason": "设置",
        }
    )
    pipe243 = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub243]))
    out243 = pipe243.handle_message(
        IncomingMessage(
            session_name="【VIP】【西安速酷电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="金涛沱店-马永凡，经理",
            carrier_type=CarrierType.TEXT,
            text="别的店我也只开了这个就可以\n那麻烦你这边帮我设置一下，谢谢",
        )
    )
    assert out243.status == "need_human"
    assert out243.reply_text is None
    pipe243.store.close()

    # 6) Cross-header session dedup: '【VIP】【新疆常青电竞】旺旺吧售后群' == '新疆常青电竞） 旺旺吧售后群'
    st_db = StateStore(tmp_path / "sess_dedup.db")
    st_db.record_message(
        msg_hash="m_cq1",
        session_name="【VIP】【新疆常青电竞】旺旺吧售后群",
        session_type="group",
        sender_name="玖号网咖",
        carrier_type="text",
        content_preview="有提示了",
        msg_time="2026-12-20 19:44:00",
        status="ignored",
    )
    assert st_db.has_recent_similar_message("新疆常青电竞） 旺旺吧售后群", "有提示了") is True
    st_db.close()


def test_round3_evening_peak_ocr_sort_no_netfee_group_and_clear_balance_guard(tmp_path: Path) -> None:
    from src.brain.composite import validate_composite_risk
    from src.listener.ocr import OCRLine
    from src.listener.wecom_uia import WeComListener

    # 1) Horizontal OCR cluster must ALWAYS sort left-to-right even if right fragment sits 0.5px higher!
    def _box(x1: float, y1: float, x2: float, y2: float) -> list[list[float]]:
        return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]

    ocr_lines = [
        OCRLine(text="【VIP】银杏PLUS【魔潮电竞】售后群", score=0.99, box=_box(50, 20, 260, 34)),
        # Right half sits 0.8px higher than left half!
        OCRLine(text="工作人员[陈长生60726]刚刚给会员[3002..", score=0.98, box=_box(150, 41.2, 290, 55.2)),
        OCRLine(text="A玩吧旋转牛马:@", score=0.98, box=_box(50, 42.0, 145, 56.0)),
        # Colon-dropped media/ack preview
        OCRLine(text="【VIP】【大连飞跃电竞】售后群", score=0.99, box=_box(50, 90, 250, 104)),
        OCRLine(text="蜜葉网咖金州店收银-李彤[图片]", score=0.98, box=_box(50, 112, 240, 126)),
    ]
    parsed = WeComListener.parse_session_list_rows(ocr_lines, area_width=320.0)
    assert len(parsed) == 2
    assert parsed[0].sender_name == "A玩吧旋转牛马"
    assert parsed[1].sender_name == "蜜菓网咖金州店收银-李彤"
    assert parsed[1].preview_text == "[图片]"

    # 2) #303 '这里网费清空' -> if wrongly left as yinxing_netfee_adjust(money=-1), risk guard blocks it;
    #    with yinxing_clear_netfee, it passes cleanly!
    risk = validate_composite_risk(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"money": "-1"})],
        raw_text="这里网费清空",
    )
    assert risk is not None and "网费清空/清零" in risk
    assert validate_composite_risk(
        [PlannedAction(intent="yinxing_clear_netfee", fields={"uid": "28535195", "clear_scope": "all"})],
        raw_text="28535195网费清空",
    ) is None

    # 3) '(不补网费）【VIP】【广州桔上电竞】售后群' MUST block auto netfee top-up & escalate!
    settings = load_settings()
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "no_netfee.db"
    settings.ops.alert_webhook_url = ""
    stub_nf = _StubLLM(
        {
            "message_category": "actionable",
            "intent": "yinxing_netfee_adjust",
            "confidence": 0.95,
            "fields": {"uid": "26025620", "money": "20"},
            "missing_fields": [],
            "need_human": False,
            "reason": "补20网费",
        }
    )
    pipe = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[stub_nf]))
    out_block = pipe.handle_message(
        IncomingMessage(
            session_name="(不补网费）【VIP】【广州桔上电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="桔上电竞鹤山店(24小时客服)",
            carrier_type=CarrierType.TEXT,
            text="26025620补20网费",
        )
    )
    assert out_block.status == "need_human"
    assert "不补网费" in (out_block.reason or "")

    # 4) Bot broadcast text without colon still ignored in 0ms by prefilter!
    out_bot = pipe.handle_message(
        IncomingMessage(
            session_name="【VIP】银杏PLUS【魔潮电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="群成员",
            carrier_type=CarrierType.TEXT,
            text="工作人员[陈长生60726]刚刚给会员[30029123]充值",
        )
    )
    assert out_bot.status == "ignored"
    assert out_bot.provider_used == "prefilter"
    pipe.store.close()

    # 5) '南山茂业' -> 71782 (not confused with 74033 东门茂业店!), '26025620核销3个50补150' -> cancel 50x3 + netfee 150!
    resolver = StoreResolver(settings.store_aliases, settings.store_catalog)
    cl_ns = resolver.resolve_clues(
        session_name="【VIP】【深圳星美电竞】售后群",
        sender_name="南山茂业",
        text="26025620核销3个50补150",
    )
    assert cl_ns.explicit_mch_id == "71782"
    acts_ns = extract_composite_actions("26025620核销3个50补150")
    assert [a.intent for a in acts_ns] == ["yinxing_cancel_coupon", "yinxing_netfee_adjust"]
    assert acts_ns[0].fields == {"uid": "26025620", "coupon_keyword": "50", "quantity": "3"}
    assert acts_ns[1].fields["money"] == "150"
    assert validate_composite_risk(acts_ns, "26025620核销3个50补150") is None

    # 6) '桔上电竞鹤山店(24小时客服)' -> 67545 (广东桔上电竞鹤山店)
    cl_js = resolver.resolve_clues(
        session_name="(不补网费）【VIP】【广州桔上电竞】售后群",
        sender_name="桔上电竞鹤山店(24小时客服)",
        text="查会员26025620",
    )
    assert cl_js.explicit_mch_id == "67545"


def test_yinxing_clear_netfee_principal_and_gift_end_to_end(tmp_path: Path) -> None:
    """Verify full netfee clear workflow: 会员信息查询 -> 清除本金(+confirm #ncj-cfm-ok) + 扣除全部赠送(补网费 -赠送)."""
    from src.web_actions.browser import ActionExecutionContext
    from src.web_actions.flow_runner import parse_member_balances_from_logs, register_yaml_flows
    from src.web_actions.registry import ActionRegistry

    # 1) Parsing & 7B rescue
    a_all = extract_composite_actions("28535195网费清空")
    assert [a.intent for a in a_all] == ["yinxing_clear_netfee"]
    assert a_all[0].fields == {"uid": "28535195", "clear_scope": "all"}

    a_both = extract_composite_actions("28535195清除本金和扣除全部赠送")
    assert [a.intent for a in a_both] == ["yinxing_clear_netfee"]
    assert a_both[0].fields == {"uid": "28535195", "clear_scope": "all"}

    a_p = extract_composite_actions("28535195清除本金")
    assert a_p[0].intent == "yinxing_clear_netfee" and a_p[0].fields["clear_scope"] == "principal"

    a_p_amt = extract_composite_actions("28535195清除15.5元本金")
    assert a_p_amt[0].fields == {"uid": "28535195", "clear_scope": "principal", "principal_amount": "15.5"}

    a_g = extract_composite_actions("28535195扣除全部赠送")
    assert a_g[0].intent == "yinxing_clear_netfee" and a_g[0].fields["clear_scope"] == "gift"

    # Rescue 7B hallucinating money='-1' on '这里网费清空' -> upgrades to yinxing_clear_netfee!
    rescued = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"money": "-1"})],
        "这里网费清空",
    )
    assert [a.intent for a in rescued] == ["yinxing_clear_netfee"]
    assert rescued[0].fields["clear_scope"] == "all"

    # 2) Balance parser on real Yinxing tools_router SSE log format
    p_bal, g_bal = parse_member_balances_from_logs(
        ["✅ UID:28535195 | 昵称:小王 | 等级:黄金 | 本金:25.50 | 赠送:18.00 | 积分:300 | 抵扣券余额:0 | 优惠券:2张"],
        uid="28535195",
    )
    assert p_bal == 25.5 and g_bal == 18.0

    # 3) Playwright flow execution: live both / dry-run / zero-principal / balance-read-fail
    class _FakeLoc:
        def __init__(self, page: Any, sel: str) -> None:
            self._p = page
            self._sel = sel
            self.first = self

        def fill(self, val: str) -> None:
            self._p.events.append(("fill", self._sel, val))

        def click(self) -> None:
            self._p.events.append(("click", self._sel))

        def wait_for(self, **_kw: Any) -> None:
            self._p.events.append(("wait_for", self._sel))

        def inner_text(self) -> str:
            return self._p.log_lines[0] if self._p.log_lines else ""

    class _FakeClearPage:
        def __init__(self, log_lines: list[str]) -> None:
            self.url = "http://8.156.41.136:8445/?page=工具"
            self.log_lines = log_lines
            self.events: list[tuple[Any, ...]] = []

        def goto(self, url: str, **_kw: Any) -> None:
            self.url = url
            self.events.append(("goto", url))

        def locator(self, sel: str) -> _FakeLoc:
            return _FakeLoc(self, sel)

        def evaluate(self, script: str, _arg: Any = None) -> Any:
            if "#ncj-store-table" in script:
                return [{"row_index": 0, "is_online": True, "server_id": "36294", "mch_id": "59844", "name": "蜜菓网咖金州店", "city": "大连"}]
            if ".log-body .log-line" in script:
                return list(self.log_lines)
            return []

        def screenshot(self, path: str, **_kw: Any) -> None:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(b"PNG")

    settings = load_settings()
    settings.project_root = tmp_path
    reg = register_yaml_flows(ActionRegistry(), settings.action_flows)
    spec = reg.get("yinxing_clear_netfee")
    assert spec and spec.handler

    # Case A: Live clear BOTH 本金(25.50) + 赠送(18.00)
    page_live = _FakeClearPage(["✅ UID:28535195 | 等级:黄金 | 本金:25.50 | 赠送:18.00 | 积分:300"])
    ctx_live = ActionExecutionContext(page_live, settings, "飞跃群", False, tmp_path / "shots")
    res_live = spec.handler({"store_keyword": "59844", "uid": "28535195", "clear_scope": "all"}, ctx_live)
    assert res_live.success is True and res_live.dry_run is False
    assert ("fill", 'input[data-top="money"]', "25.5") in page_live.events
    assert ("click", '.classic-main button.btn:has-text("清除本金")') in page_live.events
    assert ("click", "#ncj-cfm-ok") in page_live.events
    assert ("fill", 'input[data-top="money"]', "-18") in page_live.events
    assert ("click", '.classic-main button.btn:has-text("补网费")') in page_live.events
    assert "清除本金 25.5 元" in res_live.summary and "扣除全部赠送 -18 元" in res_live.summary

    # Case B: dry_run_writes=True -> queries balances & reports exact plan WITHOUT clicking 清除本金 or 补网费!
    page_dry = _FakeClearPage(["✅ UID:28535195 | 等级:黄金 | 本金:25.50 | 赠送:18.00 | 积分:300"])
    ctx_dry = ActionExecutionContext(page_dry, settings, "飞跃群", True, tmp_path / "shots")
    res_dry = spec.handler({"store_keyword": "59844", "uid": "28535195", "clear_scope": "all"}, ctx_dry)
    assert res_dry.success is True and res_dry.dry_run is True
    assert "清除本金 25.5 元 + 扣除全部赠送 -18 元" in res_dry.summary
    assert not any(ev[0] == "click" and ("清除本金" in str(ev[1]) or "补网费" in str(ev[1]) or "#ncj-cfm-ok" in str(ev[1])) for ev in page_dry.events)

    # Case C: 本金=0, 赠送=18 -> skips 清除本金, ONLY runs 补网费(-18)!
    page_gonly = _FakeClearPage(["✅ UID:28535195 | 等级:黄金 | 本金:0.00 | 赠送:18.00 | 积分:300"])
    ctx_gonly = ActionExecutionContext(page_gonly, settings, "飞跃群", False, tmp_path / "shots")
    res_gonly = spec.handler({"store_keyword": "59844", "uid": "28535195", "clear_scope": "all"}, ctx_gonly)
    assert res_gonly.success is True
    assert not any("清除本金" in str(ev) for ev in page_gonly.events)
    assert ("fill", 'input[data-top="money"]', "-18") in page_gonly.events
    assert ("click", '.classic-main button.btn:has-text("补网费")') in page_gonly.events

    # Case D: Missing balance log -> fails fast safely!
    page_fail = _FakeClearPage(["❌ 查询失败：网络超时"])
    ctx_fail = ActionExecutionContext(page_fail, settings, "飞跃群", False, tmp_path / "shots")
    res_fail = spec.handler({"store_keyword": "59844", "uid": "28535195", "clear_scope": "all"}, ctx_fail)
    assert res_fail.success is False
    assert "未能从「会员信息查询」日志中读取" in (res_fail.error or "")


def test_round4_live_shadow_audit_fixes(tmp_path: Path) -> None:
    """Regression suite covering all 12+ bugs from Round-4 228-message live shadow audit."""
    from src.brain.composite import deduplicate_actions, sanitize_action_fields, validate_composite_risk
    from src.listener.ocr import OCRLine
    from src.listener.wecom_uia import DebounceBuffer, WeComListener, normalize_ocr_session_name

    # 1) #457 & #463: Debounce OCR-jitter line collapse + deduplicate_actions + >2000 money risk guard
    dbuf = DebounceBuffer(debounce_seconds=1.0)
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="登良石某",
            carrier_type=CarrierType.TEXT,
            text="@张珂25880892补200忘记下机",
            msg_hash="h1",
        ),
        now=100.0,
    )
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="登良石某",
            carrier_type=CarrierType.TEXT,
            text="@张25880892补200忘记下机",
            msg_hash="h2",
        ),
        now=100.5,
    )
    ready1 = dbuf.pop_ready(now=103.0)
    assert len(ready1) == 1
    assert "\n" not in ready1[0].text
    assert "25880892补200忘记下机" in ready1[0].text

    dbuf.push(
        IncomingMessage(
            session_name="【VIP】【西安酷娱电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="兰博电竞前台",
            carrier_type=CarrierType.TEXT,
            text="26480418补10网费",
            msg_hash="h3",
        ),
        now=200.0,
    )
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】【西安酷娱电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="兰博电竞前台",
            carrier_type=CarrierType.TEXT,
            text="2648041810网费",
            msg_hash="h4",
        ),
        now=200.4,
    )
    ready2 = dbuf.pop_ready(now=203.0)
    assert len(ready2) == 1
    assert ready2[0].text == "26480418补10网费"

    # Distinct UIDs in same debounce window MUST NEVER be collapsed!
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="龙华百佳华曾慧琳",
            carrier_type=CarrierType.TEXT,
            text="26035813扣一张饮品券",
            msg_hash="h5",
        ),
        now=300.0,
    )
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="龙华百佳华曾慧琳",
            carrier_type=CarrierType.TEXT,
            text="26002580核销3张50卷补150",
            msg_hash="h6",
        ),
        now=300.3,
    )
    ready3 = dbuf.pop_ready(now=303.0)
    assert len(ready3) == 1 and ready3[0].text == "26035813扣一张饮品券\n26002580核销3张50卷补150"

    # Second defense: deduplicate_actions + >2000 money risk guard
    duped = deduplicate_actions(
        [
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "25880892", "money": "200"}),
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "25880892", "money": "200"}),
        ]
    )
    assert len(duped) == 1
    assert validate_composite_risk(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "26480418", "money": "2648041810"})],
        raw_text="2648041810网费",
    ) is not None

    # 2) #389/#393/#402: Store resolution — 龙华百佳华 -> 60009 (NOT 坂田百佳华 56865!), plus newly added chains
    settings = load_settings()
    resolver = StoreResolver(settings.store_aliases, settings.store_catalog)
    assert resolver.resolve_clues(session_name="【VIP】【深圳星美电竞】售后群", sender_name="龙华百佳华曾慧琳", text="26002580核销3张50卷补150").explicit_mch_id == "60009"
    assert resolver.resolve_clues(session_name="【VIP】【深圳星美电竞】售后群", sender_name="坂田百佳华小王", text="26002580补20网费").explicit_mch_id == "56865"
    assert resolver.resolve_clues(session_name="【VIP】【深圳星美电竞】售后群", sender_name="宝安华强店陈振宇", text="26002580补20网费").explicit_mch_id == "61412"
    assert resolver.resolve_clues(session_name="【VIP】【陕西宝鸡七鱼电竞】售后群", sender_name="七鱼万达店高宇", text="26291432补21网费").explicit_mch_id == "65618"
    assert resolver.resolve_clues(session_name="【VIP】新【新疆智盈电竞】售后群", sender_name="英吉沙县新时空电竞网咖一网管", text="25553141补包夜").explicit_mch_id == "64930"
    assert resolver.resolve_clues(session_name="【VIP】【西安酷娱电竞】售后群", sender_name="向日葵梵魔店", text="25957867补20").explicit_mch_id == "56590"
    assert resolver.resolve_clues(session_name="【VIP】【西安酷娱电竞】售后群", sender_name="兰博电竞前台", text="26480418补10网费").explicit_mch_id == "72659"
    # Strict chain isolation: '绿道电竞虎猫店' speaking inside 深圳酷玩电竞群 MUST NOT cross-match 绿道 67755 -> escalate to human!
    cl_humao_kw = resolver.resolve_clues(session_name="【VIP】【深圳酷玩电竞】售后群", sender_name="绿道电竞虎猫店", text="28883883补8元网费")
    assert cl_humao_kw.explicit_mch_id == "" and cl_humao_kw.catalog_match.get("status") == "ambiguous"
    assert resolver.resolve_clues(session_name="【VIP】佛山【绿道电竞】售后群", sender_name="绿道电竞虎猫店", text="28883883补8元网费").explicit_mch_id == "67755"
    assert resolver.resolve_clues(session_name="【VIP】【深圳酷玩电竞】售后群", sender_name="云小样东湖店前台", text="28883883补8元网费").explicit_mch_id == "74519"
    assert resolver.resolve_clues(session_name="【VIP】【新疆玖伍电竞】售后群", sender_name="一网亦家王超", text="把id26503626早场卷清一下").explicit_mch_id == "66981"

    # 3) #389 multi-line mixed-intent isolation (ZERO UID bleed!)
    acts_389 = merge_llm_with_deterministic_actions(
        [
            PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "26035813,26002580", "coupon_keyword": "饮品券", "quantity": "1"}),
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "26035813,26002580", "money": "150"}),
        ],
        "26035813扣一张饮品券\n26002580核销3张50卷补150",
    )
    assert [(a.intent, a.fields.get("uid"), a.fields.get("coupon_keyword") or a.fields.get("money")) for a in acts_389] == [
        ("yinxing_cancel_coupon", "26035813", "饮品券"),
        ("yinxing_cancel_coupon", "26002580", "50"),
        ("yinxing_netfee_adjust", "26002580", "150"),
    ]
    assert validate_composite_risk(acts_389, "26035813扣一张饮品券\n26002580核销3张50卷补150") is None

    # 4) #469 truncated multi-line UID -> isolated & escalated by risk guard
    txt_469 = "永劫无间比赛参与奖25484711 25484711..\n冠军25523405补100"
    acts_469 = extract_composite_actions(txt_469)
    assert all("25484711" not in str(a.fields.get("uid") or "") for a in acts_469)
    risk_469 = validate_composite_risk(acts_469, txt_469)
    assert risk_469 is not None and "截断" in risk_469

    # 5) #500, #361, #482, #310, #322 risk blocks
    assert validate_composite_risk(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "25890128", "money": "50"})],
        raw_text="25890128扣张50的卷补50\n沙井转到华强@谭伟",
    ) is not None
    assert validate_composite_risk(
        [PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "26327639", "coupon_keyword": "胶囊房券"})],
        raw_text="把梦境26327639的胶囊房卷转到梦境26190602",
    ) is not None
    assert validate_composite_risk(
        [PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "25528860", "coupon_keyword": "抵扣券"})],
        raw_text="25528860抵扣卷改通用",
    ) is not None
    assert validate_composite_risk(
        [PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "26025620", "coupon_keyword": "350150"})],
        raw_text="26025620核销350150",
    ) is not None
    assert validate_composite_risk(
        [PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "26025620", "coupon_keyword": "350元150"})],
        raw_text="26025620核销350元150",
    ) is not None

    # 6) #382 bogus placeholder coupon_name='1' / '1张券' stripped
    for bogus_cn in ("1", "1张券", "一张券"):
        san_382 = sanitize_action_fields(
            PlannedAction(intent="yinxing_issue_coupon", fields={"uid": "28228357", "coupon_name": bogus_cn, "quantity": "1"}),
            "28228357这个也发一张",
        )
        assert "coupon_name" not in san_382.fields

    # 7) #505 OCR '名补' + 2 coupons split & multi-UID expanded!
    acts_505 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_issue_coupon", fields={"uid": "25694031,25693867", "coupon_name": "6小时包时和夜机", "quantity": "2"})],
        "2569403125693867名补2个6小时包时和6个夜机",
    )
    assert len(acts_505) == 4
    assert [(a.fields["uid"], a.fields["coupon_name"], a.fields["quantity"]) for a in acts_505] == [
        ("25694031", "6小时券", "2"),
        ("25693867", "6小时券", "2"),
        ("25694031", "夜机券", "6"),
        ("25693867", "夜机券", "6"),
    ]

    # 8) #440 promo keyword '58得118券' preserved & hallucinated issue_coupon dropped!
    acts_440 = merge_llm_with_deterministic_actions(
        [
            PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "28932555", "coupon_keyword": "58", "quantity": "2"}),
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "28932555", "money": "62"}),
            PlannedAction(intent="yinxing_issue_coupon", fields={"uid": "28932555", "coupon_name": "58得118券", "quantity": "2"}),
        ],
        "28932555补62网费取消2张58得118的券",
    )
    assert [a.intent for a in acts_440] == ["yinxing_cancel_coupon", "yinxing_netfee_adjust"]
    assert acts_440[0].fields["coupon_keyword"] == "58得118券"
    assert acts_440[0].fields["quantity"] == "2"
    assert acts_440[1].fields["money"] == "62"
    assert validate_composite_risk(acts_440, "28932555补62网费取消2张58得118的券") is None

    # 9) #545 '把id26503626早场卷清一下' -> cancel_coupon('早场券'), including 7B clear_netfee rescue!
    acts_545 = extract_composite_actions("技术麻烦把id26503626早场卷清一下，谢谢")
    assert len(acts_545) == 1
    assert acts_545[0].intent == "yinxing_cancel_coupon"
    assert acts_545[0].fields == {"uid": "26503626", "coupon_keyword": "早场券", "quantity": "1"}
    rescued_545 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_clear_netfee", fields={"uid": "26503626", "clear_scope": "all"})],
        "技术麻烦把id26503626早场卷清一下，谢谢",
    )
    assert len(rescued_545) == 1 and rescued_545[0].intent == "yinxing_cancel_coupon"
    assert rescued_545[0].fields["coupon_keyword"] == "早场券"

    # 10) OCR session name & colon-dropped '@' nickname repair
    assert normalize_ocr_session_name("【VIP】【深切切关电竞】售后群") == "【VIP】【深圳圳天电竞】售后群"
    assert normalize_ocr_session_name("【VIP】矩阵PIus【济南丰盛电竞】售后群") == "【VIP】矩阵Plus【济南丰盛电竞】售后群"
    assert normalize_ocr_session_name("【VIP】银香PLUS【非凡电竞】售后群") == "【VIP】银杏PLUS【非凡电竞】售后群"
    assert normalize_ocr_session_name("(不补网费】【VIP】【广州桔上电竞】售后群") == "(不补网费)【VIP】【广州桔上电竞】售后群"
    assert normalize_ocr_session_name("【VIP】【 【新A爱电竞】售后群") == "【VIP】【新疆AI爱电竞】售后群"

    def _box(x1: float, y1: float, x2: float, y2: float) -> list[list[float]]:
        return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]

    parsed_452 = WeComListener.parse_session_list_rows(
        [
            OCRLine(text="【VIP】矩阵PIus【济南丰盛电竞】售后群", score=0.99, box=_box(50, 20, 270, 34)),
            OCRLine(text="丰盛电竞@银座吧台电话15662662837[图片]", score=0.98, box=_box(50, 42, 270, 56)),
        ],
        area_width=320.0,
    )
    assert len(parsed_452) == 1
    assert parsed_452[0].session_name == "【VIP】矩阵Plus【济南丰盛电竞】售后群"
    assert parsed_452[0].sender_name == "丰盛电竞@银座吧台电话15662662837"
    assert parsed_452[0].preview_text == "[图片]"

    # 11) Pipeline guards: #372/#400/#408 refund prefilter + #507/#525/#324/#458 router false-trigger guards
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "round4.db"
    settings.ops.alert_webhook_url = ""

    def _run_with_stub(payload: dict[str, Any], text: str, sender: str = "七鱼万达店高宇") -> Any:
        pipe = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[_StubLLM(payload)]))
        try:
            return pipe.handle_message(
                IncomingMessage(
                    session_name="【VIP】【陕西宝鸡七鱼电竞】售后群",
                    session_type=SessionType.GROUP,
                    sender_name=sender,
                    carrier_type=CarrierType.TEXT,
                    text=text,
                )
            )
        finally:
            pipe.store.close()

    # Prefilter refund escalations (0ms, no LLM needed)
    for refund_txt in (
        "26784285这个账号的30网费充值退一下款",
        "25957867麻烦退一下500刚充值的台球费再消除一下",
        "麻烦退一下再废除刚才那个500的卷",
    ):
        out_r = _run_with_stub({"message_category": "actionable", "intent": "yinxing_netfee_adjust", "confidence": 0.9, "fields": {}}, refund_txt)
        assert out_r.status == "need_human" and out_r.provider_used == "prefilter"

    # #507 '然后过期的券全部清除一下' misclassified as yinxing_clear_netfee -> need_human
    out_507 = _run_with_stub(
        {"message_category": "actionable", "intent": "yinxing_clear_netfee", "confidence": 0.9, "fields": {"clear_scope": "all"}},
        "然后过期的券全部清除一下",
    )
    assert out_507.status == "need_human" and "非清空网费" in (out_507.reason or "")

    # #525 '已过期的怎么弄' misclassified as yinxing_cancel_coupon -> need_human
    out_525 = _run_with_stub(
        {"message_category": "actionable", "intent": "yinxing_cancel_coupon", "confidence": 0.9, "fields": {}},
        "已过期的怎么弄",
    )
    assert out_525.status == "need_human" and "咨询类问题" in (out_525.reason or "")

    # #324 '5667358007现在就两个收不到' misclassified as yinxing_netfee_adjust -> need_human
    out_324 = _run_with_stub(
        {"message_category": "actionable", "intent": "yinxing_netfee_adjust", "confidence": 0.9, "fields": {}},
        "5667358007现在就两个收不到",
    )
    assert out_324.status == "need_human" and "非补扣网费" in (out_324.reason or "")

    # #458 '@谭伟@张珂28324174' bare UID misclassified as yinxing_member_info -> need_human
    out_458 = _run_with_stub(
        {"message_category": "actionable", "intent": "yinxing_member_info", "confidence": 0.9, "fields": {"uid": "28324174"}},
        "@谭伟@张珂28324174",
    )
    assert out_458.status == "need_human" and "仅发送了会员ID" in (out_458.reason or "")


def test_round5_live_shadow_audit_fixes(tmp_path: Path) -> None:
    """Regression suite for Round-5 live shadow fixes (debounce sender isolation, HQ tiebreaker guard, HK branch, OCR)."""
    from src.listener.message_types import detect_carrier_type
    from src.listener.ocr import OCRLine
    from src.listener.wecom_uia import DebounceBuffer, WeComListener, normalize_ocr_session_name
    from src.storage.db import StateStore

    # 1) IGN#608 / IGN#604: Fast colleague reply ('TM玩吧-张珂: 好了') MUST NOT merge into or overwrite customer's message!
    dbuf = DebounceBuffer(
        debounce_seconds=2.0,
        ignore_sender_patterns=[r"TM\s*玩吧[-—_\s]", r"^A玩吧", r"^许太仁$"],
    )
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】深圳【橙子电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="橙子电竞南油店客服",
            carrier_type=CarrierType.TEXT,
            text="28522599三角洲摸到非洲之心送88网费",
            msg_hash="cust_1",
        ),
        now=100.0,
    )
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】深圳【橙子电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="TM玩吧-张珂",
            carrier_type=CarrierType.TEXT,
            text="好了",
            msg_hash="staff_1",
        ),
        now=101.2,
    )
    ready = dbuf.pop_ready(now=105.0)
    assert len(ready) == 2
    by_sender = {m.sender_name: m.text for m in ready}
    assert by_sender["橙子电竞南油店客服"] == "28522599三角洲摸到非洲之心送88网费"
    assert by_sender["TM玩吧-张珂"] == "好了"

    # Same sender with 1-char OCR nickname jitter ('丰盛电竞-蒸幼' vs '丰盛电竞-幼') STILL merges & collapses!
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】矩阵Plus【济南丰盛电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="丰盛电竞-蒸幼",
            carrier_type=CarrierType.TEXT,
            text="26480418补10网费",
            msg_hash="jit_1",
        ),
        now=200.0,
    )
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】矩阵Plus【济南丰盛电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="丰盛电竞-幼",
            carrier_type=CarrierType.TEXT,
            text="2648041810网费",
            msg_hash="jit_2",
        ),
        now=200.5,
    )
    ready_jit = dbuf.pop_ready(now=205.0)
    assert len(ready_jit) == 1 and ready_jit[0].text == "26480418补10网费"

    # 2) Store catalog: HK 旺角店 from group title + Round-5 enriched stores
    settings = load_settings()
    resolver = StoreResolver(settings.store_aliases, settings.store_catalog)
    assert (
        resolver.resolve_clues(
            session_name="【VIP】【星美电竞】香港（旺角店）售后群",
            sender_name="前台-黄思琦",
            text="26013640补30",
        ).explicit_mch_id
        == "69809"
    )
    assert (
        resolver.resolve_clues(
            session_name="【VIP】【新疆智盈电竞】售后群",
            sender_name="阿勤泰市壹佳行动盒子",
            text="26412381补个包夜",
        ).explicit_mch_id
        == "68636"
    )
    assert (
        resolver.resolve_clues(
            session_name="【VIP】【新疆常青电竞】旺旺吧售后群",
            sender_name="星时空电竞-糖糖@微信",
            text="28535195补一张全场3个小时的券",
        ).explicit_mch_id
        == "70592"
    )
    assert (
        resolver.resolve_clues(
            session_name="【VIP】【山东头蛇电竞】售后群",
            sender_name="黑马店马穹窝",
            text="28535195补20",
        ).explicit_mch_id
        == "58295"
    )

    # 3) #594: _try_llm_store_tiebreaker MUST NEVER pick Chain HQ stub '57118' when sender branch isn't in catalog!
    settings.project_root = tmp_path
    settings.app.shadow_mode = True
    settings.web_actions.shadow_skip_web_browser = True
    settings.app.db_path = "round5_hq.db"
    settings.ops.alert_webhook_url = ""

    class _HQPickingStub(_StubLLM):
        def __init__(self) -> None:
            super().__init__({})
            self.calls = 0

        def complete(self, req: Any) -> Any:
            self.calls += 1
            if self.calls == 1:
                return _StubLLM(
                    {
                        "message_category": "actionable",
                        "intent": "yinxing_issue_coupon",
                        "confidence": 0.95,
                        "fields": {"uid": "26412381", "coupon_name": "包夜券", "quantity": "1"},
                        "missing_fields": [],
                        "need_human": False,
                        "reason": "补包夜券",
                    }
                ).complete(req)
            # 2nd call is store tiebreaker: intentionally try to return Chain HQ 57118!
            assert '"57118"' not in req.system_prompt
            return _StubLLM({"mch_id": "57118", "confidence": 0.99, "reason": "尝试选总店"}).complete(req)

    pipe = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[_HQPickingStub()]))
    out_hq = pipe.handle_message(
        IncomingMessage(
            session_name="【VIP】【新疆智盈电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="阿克苏完全陌生新店前台",
            carrier_type=CarrierType.TEXT,
            text="26412381补个包夜",
        )
    )
    pipe.store.close()
    assert out_hq.status == "need_human"
    assert "歧义" in (out_hq.reason or "")

    # 4) #588/#579: '3个小时' + '全场4小时' parsing & trailing-punctuation stable msg_hash
    acts_579 = extract_composite_actions("27979001麻烦补一张全场4小时，顾客不小.")
    assert len(acts_579) == 1 and acts_579[0].fields["coupon_name"] == "全场4小时券"
    acts_588 = extract_composite_actions("28535195补一张全场3个小时的券")
    assert len(acts_588) == 1 and acts_588[0].intent == "yinxing_issue_coupon"
    assert "3" in acts_588[0].fields["coupon_name"] and "小时" in acts_588[0].fields["coupon_name"]

    def _box(x1: float, y1: float, x2: float, y2: float) -> list[list[float]]:
        return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]

    st_db = StateStore(tmp_path / "h.db")
    listener = WeComListener(settings, st_db)
    m_a = listener.build_message_from_ocr_lines(
        [
            OCRLine(text="星时空电竞-糖糖@微信", score=0.99, box=_box(10, 10, 180, 24)),
            OCRLine(text="补一张全场3个小时的券", score=0.99, box=_box(20, 40, 220, 56)),
        ],
        area_width=400.0,
        session_name="【VIP】【新疆常青电竞】旺旺吧售后群",
        session_type=SessionType.GROUP,
    )
    m_b = listener.build_message_from_ocr_lines(
        [
            OCRLine(text="星时空电竞-糖糖@微信", score=0.99, box=_box(10, 10, 180, 24)),
            OCRLine(text="补一张全场3个小时的券，", score=0.99, box=_box(20, 40, 220, 56)),
        ],
        area_width=400.0,
        session_name="【VIP】【新疆常青电竞】旺旺吧售后群",
        session_type=SessionType.GROUP,
    )
    st_db.close()
    assert m_a is not None and m_b is not None and m_a.msg_hash == m_b.msg_hash

    # 5) OCR session-name & '退出了死部群聊' system notice repairs + Round-6 polishes
    assert normalize_ocr_session_name("【VIP】新【新疆智盈电竞】售后群") == "【VIP】【新疆智盈电竞】售后群"
    assert normalize_ocr_session_name("【VIP】【新疆常青电竞】旺旺吧售后群外都") == "【VIP】【新疆常青电竞】旺旺吧售后群"
    assert normalize_ocr_session_name("(不补网费【VIP】【广州桔上电竞】售后群") == "(不补网费)【VIP】【广州桔上电竞】售后群"
    assert normalize_ocr_session_name("【VIP】【星美电】香港(旺角店】售后群") == "【VIP】【星美电竞】香港（旺角店）售后群"
    assert normalize_ocr_session_name("【VIP】【青岛Xone电竞】银香售后群") == "【VIP】【青岛Xone电竞】银杏售后群"
    assert normalize_ocr_session_name("【VIP】【新通常青电竞】旺旺吧售后群") == "【VIP】【新疆常青电竞】旺旺吧售后群"
    assert detect_carrier_type("微信的枫的最后一包退出了死部群聊！") == CarrierType.SYSTEM

    # 6) Round-6 newly bound chains + colon-dropped spaced nickname + pure sender-echo prefilter
    assert resolver.resolve_clues(session_name="【VIP】【青岛Xone电竞】银杏售后群", sender_name="X-0ne尚嘉中心15253250020", text="26001386补20").explicit_mch_id == "72825"
    assert resolver.resolve_clues(session_name="【VIP】【西安三疯电竞】售后群", sender_name="洋东店连金达18317389607", text="26001386补20").explicit_mch_id == "69652"
    assert resolver.resolve_clues(session_name="【VIP】SIX电竞银杏售后群", sender_name="SIX闽江二路新店", text="26001386补20").explicit_mch_id == "67058"
    assert resolver.resolve_clues(session_name="【VIP】【安徽E族电竞连锁】售后群", sender_name="梦境孙荣", text="26001386补20").explicit_mch_id == "70108"
    assert resolver.resolve_clues(session_name="【VIP】【深圳圳天电竞】售后群", sender_name="红桂店客服", text="26001386补20").explicit_mch_id == "42948"
    # Strict chain isolation: sister-brand nickname in another chain's group must NOT auto-jump across chains!
    cl_iso = resolver.resolve_clues(session_name="【VIP】【深圳BE电竞】售后群", sender_name="绿道电竞虎猫店", text="28882265补15")
    assert cl_iso.explicit_mch_id == "" and cl_iso.catalog_match.get("status") == "ambiguous"

    parsed_665 = WeComListener.parse_session_list_rows(
        [
            OCRLine(text="【VIP】【西安三疯电竞】售后群", score=0.99, box=_box(50, 20, 260, 34)),
            OCRLine(text="邮电大学 砚歌好的", score=0.98, box=_box(50, 42, 220, 56)),
        ],
        area_width=320.0,
    )
    assert len(parsed_665) == 1 and parsed_665[0].sender_name == "邮电大学 砚歌" and parsed_665[0].preview_text == "好的"

    # Pure sender-name echo ('乌市小炸电竞' / '[图片]\n乌市小炸电竞') ignored in 0ms by prefilter!
    pipe_echo = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[_StubLLM({})]))
    out_echo = pipe_echo.handle_message(
        IncomingMessage(
            session_name="【VIP】【新疆趣丸电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="乌市小炸电竞",
            carrier_type=CarrierType.TEXT,
            text="[图片]\n乌市小炸电竞",
        )
    )
    pipe_echo.store.close()
    assert out_echo.status == "ignored" and out_echo.provider_used == "prefilter"

    # 7) Round-7 live fixes: #688 bare UID '24811030' misclassified as netfee -> need_human;
    #    #689 '补99代600' -> issue_coupon('99代600券') & OCR '衫99代600' netfee blocked; '干鸟电竞' -> 74371!
    from src.brain.composite import validate_composite_risk
    from src.listener.wecom_uia import normalize_ocr_sender_name

    pipe_688 = AutopilotPipeline(
        settings,
        llm_router=LLMRouter(
            settings.llm,
            providers=[
                _StubLLM(
                    {
                        "message_category": "actionable",
                        "intent": "yinxing_netfee_adjust",
                        "confidence": 0.9,
                        "fields": {"uid": "24811030"},
                        "missing_fields": ["网费金额"],
                        "need_human": False,
                        "reason": "裸ID",
                    }
                )
            ],
        ),
    )
    out_688 = pipe_688.handle_message(
        IncomingMessage(
            session_name="【VIP】【安徽E族电竞连锁】售后群",
            session_type=SessionType.GROUP,
            sender_name="ez电竞",
            carrier_type=CarrierType.TEXT,
            text="24811030",
        )
    )
    pipe_688.store.close()
    assert out_688.status == "need_human" and "仅发送了会员ID" in (out_688.reason or "")

    acts_689 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "25723707", "money": "99"})],
        "25723707补99代600",
    )
    assert [a.intent for a in acts_689] == ["yinxing_issue_coupon"]
    assert acts_689[0].fields["coupon_name"] == "99代600券"
    risk_689 = validate_composite_risk(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "25723707", "money": "99"})],
        raw_text="25723707衫99代600",
    )
    assert risk_689 is not None and "99代600" in risk_689
    assert normalize_ocr_sender_name("干鸟电竞-秦瑜") == "千鸟电竞-秦瑜"
    assert (
        resolver.resolve_clues(
            session_name="【VIP】【新疆常青电竞】旺旺吧售后群",
            sender_name=normalize_ocr_sender_name("干鸟电竞-秦瑜"),
            text="26001386补20",
        ).explicit_mch_id
        == "74371"
    )

    # 8) Patrol #1 live fixes: #712 ('25799688扣掉果盘的卷退回1500积分' -> cancel '果盘券' + points_delta='+1500', NOT target_points='1500'!),
    #    #717 ('26087832.26142612帮忙补个包夜' -> BOTH UIDs expanded!), #700 ('补一个小时网费' -> risk blocked!), #707 ('99.代600的'!)
    acts_712 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_points_adjust", fields={"uid": "25799688", "target_points": "1500"})],
        "25799688扣掉果盘的卷退回1500积分",
    )
    assert [a.intent for a in acts_712] == ["yinxing_cancel_coupon", "yinxing_points_adjust"]
    assert acts_712[0].fields["coupon_keyword"] == "果盘券"
    assert acts_712[1].fields.get("points_delta") == "+1500"
    assert "target_points" not in acts_712[1].fields

    acts_717 = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_issue_coupon", fields={"uid": "26087832", "coupon_name": "包夜券", "quantity": "1"})],
        "26087832.26142612帮忙补个包夜",
    )
    assert [(a.fields["uid"], a.fields["coupon_name"]) for a in acts_717] == [
        ("26087832", "包夜券"),
        ("26142612", "包夜券"),
    ]

    # #700: '补一个小时网费 / 加1小时网费' strips guessed money='1' so bot naturally asks '网费金额'!
    pipe_700 = AutopilotPipeline(
        settings,
        llm_router=LLMRouter(
            settings.llm,
            providers=[
                _StubLLM(
                    {
                        "message_category": "actionable",
                        "intent": "yinxing_netfee_adjust",
                        "confidence": 0.9,
                        "fields": {"money": "1"},
                        "missing_fields": ["8位会员ID"],
                        "need_human": False,
                        "reason": "补一小时网费",
                    }
                )
            ],
        ),
    )
    out_700 = pipe_700.handle_message(
        IncomingMessage(
            session_name="【VIP】【安徽E族电竞连锁】售后群",
            session_type=SessionType.GROUP,
            sender_name="ez电竞",
            carrier_type=CarrierType.TEXT,
            text="补一个小时网费吧加上正好包夜了",
        )
    )
    pipe_700.store.close()
    assert out_700.status == "shadow_ready"
    assert "8位会员ID" in (out_700.reply_text or "") and "网费金额" in (out_700.reply_text or "")

    risk_707 = validate_composite_risk(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"money": "99"})],
        raw_text="99.代600的",
    )
    assert risk_707 is not None and "99.代600" in risk_707
