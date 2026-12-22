"""Tests for multi-colleague shift coordination (重庆玩吧) and editable post-action quick reply phrases."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.brain.colleague_duty import (
    ColleagueDutyConfig,
    is_colleague_done_reply,
    is_company_colleague,
    parse_company_members_from_ocr_lines,
)
from src.brain.models import ActionResult, CarrierType, IncomingMessage, SessionType
from src.brain.providers import BaseLLMProvider, LLMRequest, LLMResponse, LLMRouter
from src.brain.router import BusinessBrain
from src.config import ProviderConfig, QuickPhraseGroupConfig, load_settings
from src.listener.ocr import OCRLine
from src.listener.wecom_uia import DebounceBuffer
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
                api_key="sk-stub",
            )
        )
        self._payload = payload

    def complete(self, request: LLMRequest) -> LLMResponse:
        return LLMResponse(
            provider_name=self.name,
            protocol=self.protocol,
            model=self.config.model,
            raw_text=json.dumps(self._payload, ensure_ascii=False),
            parsed_json=self._payload,
        )


class _SpyExecutor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def list_action_specs(self) -> list[dict[str, Any]]:
        return [
            {"name": "yinxing_netfee_adjust", "description": "补扣网费", "requires_browser": True},
            {"name": "yinxing_issue_coupon", "description": "发放优惠券", "requires_browser": True},
            {"name": "yinxing_cancel_coupon", "description": "核销作废券", "requires_browser": True},
            {"name": "yinxing_update_level", "description": "修改会员等级", "requires_browser": True},
            {"name": "yinxing_clear_treat", "description": "删除请客关联", "requires_browser": True},
        ]

    def has_action(self, name: str) -> bool:
        return name in {s["name"] for s in self.list_action_specs()}

    def execute(self, action_name: str, fields: dict[str, Any], session_name: str = "") -> ActionResult:
        self.calls.append((action_name, dict(fields)))
        return ActionResult(
            success=True,
            action_name=action_name,
            dry_run=False,
            summary=f"操作成功 {fields.get('uid', '')}",
            data={**fields, "op_result": "操作成功"},
        )


def _box(x1: float, y1: float, x2: float, y2: float) -> list[list[float]]:
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]


def test_colleague_roster_and_member_pane_discovery() -> None:
    cfg = ColleagueDutyConfig()

    # Every colleague shown under '重庆玩吧 >' in the user's screenshot is recognized
    for colleague in (
        "会咬人的兔子",
        "李博文(TM玩吧-李博文)",
        "李浩翔",
        "TM 玩吧-谭伟",
        "TM玩吧-陈睿",
        "TM玩吧-黄龙",
        "TM玩吧-柯云枫",
        "Tm玩吧-李柏林",
        "TM玩吧-刘林",
        "TM玩吧-向航",
        "TM玩吧-夏申奥",
        "TM玩吧-张珂",
        "TM玩吧-张坤",
        "TM玩吧-赵淇",
        "TM玩吧-郑郝",
        "小齐-15823245716",
        "谢继-18580096622",
        "许太仁",
        "新同事@重庆玩吧",
    ):
        assert is_company_colleague(colleague, cfg), f"Expected colleague: {colleague}"

    # External store customers & rival bots must NEVER match as company colleagues
    for non_colleague in (
        "万达店-小琳@微信",
        "星美电竞（永旺店）客服",
        "桔上电竞鹤山店(24小时客服)",
        "A玩吧旋转牛马",
        "群成员",
    ):
        assert not is_company_colleague(non_colleague, cfg), f"False positive colleague: {non_colleague}"

    # Right-side WeCom '群成员' OCR parser extracts 重庆玩吧 members and stops before external section
    ocr_lines = [
        OCRLine(text="群成员·56", score=0.99, box=_box(10, 10, 120, 26)),
        OCRLine(text="重庆玩吧 >", score=0.99, box=_box(10, 46, 120, 62)),
        OCRLine(text="会咬人的兔...", score=0.98, box=_box(28, 78, 130, 94)),
        OCRLine(text="群主", score=0.98, box=_box(150, 78, 185, 94)),
        OCRLine(text="TM玩吧-新值班员", score=0.99, box=_box(28, 108, 150, 124)),
        OCRLine(text="小齐-15823245716", score=0.99, box=_box(28, 138, 160, 154)),
        OCRLine(text="王五值班号", score=0.99, box=_box(28, 168, 130, 184)),
        OCRLine(text="微信 >", score=0.99, box=_box(10, 200, 90, 216)),
        OCRLine(text="万达店-小琳", score=0.99, box=_box(28, 230, 130, 246)),
    ]
    discovered = parse_company_members_from_ocr_lines(ocr_lines, company_name="重庆玩吧")
    assert "会咬人的兔" in discovered
    assert "TM玩吧-新值班员" in discovered
    assert "小齐-15823245716" in discovered
    assert "王五值班号" in discovered
    assert "万达店-小琳" not in discovered
    assert is_company_colleague("王五值班号", cfg, discovered_names=discovered)


def test_colleague_done_reply_cancels_debounce_midflight_and_human_queue(tmp_path: Path) -> None:
    cfg = ColleagueDutyConfig()

    # 1) Completion phrase classifier
    for done_txt in ("好了", "好啦", "@万达店-小琳 好了", "已补", "已发", "改好了", "作废好了", "OK", "可以了", "好了1"):
        assert is_colleague_done_reply(done_txt, cfg), f"Should detect done: {done_txt}"
    for not_done in ("哪个店？", "会员号发一下", "左上角截图", "有的", "怎么回事？"):
        assert not is_colleague_done_reply(not_done, cfg), f"Should NOT detect done: {not_done}"

    # 2) DebounceBuffer immediately cancels pending customer message when 重庆玩吧 colleague replies '好了'
    dbuf = DebounceBuffer(debounce_seconds=4.0, colleague_duty=cfg)
    dbuf.push(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="万达店-小琳@微信",
            carrier_type=CarrierType.TEXT,
            text="26001386补20网费",
            msg_hash="c1",
        ),
        now=100.0,
    )
    dbuf.push(
        IncomingMessage(
            session_name="【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="谢继-18580096622",
            carrier_type=CarrierType.TEXT,
            text="好了",
            msg_hash="s1",
        ),
        now=101.5,
    )
    ready = dbuf.pop_ready(now=110.0)
    # Customer message was cancelled; only the colleague's '好了' remains (which prefilter ignores in 0ms)
    assert all(m.sender_name != "万达店-小琳@微信" for m in ready)

    # Non-done colleague question ('哪个店？') must NOT cancel customer's buffered request!
    dbuf2 = DebounceBuffer(debounce_seconds=4.0, colleague_duty=cfg)
    dbuf2.push(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="万达店-小琳@微信",
            carrier_type=CarrierType.TEXT,
            text="26001386补20网费",
            msg_hash="c2",
        ),
        now=200.0,
    )
    dbuf2.push(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="TM玩吧-张珂",
            carrier_type=CarrierType.TEXT,
            text="哪个店？",
            msg_hash="s2",
        ),
        now=201.0,
    )
    ready2 = dbuf2.pop_ready(now=210.0)
    assert any(m.sender_name == "万达店-小琳@微信" for m in ready2)

    # 3) Mid-flight pre-execution guard aborts BEFORE touching Yinxing browser if colleague replied during 7B inference!
    settings = load_settings()
    settings.app.shadow_mode = False
    settings.web_actions.shadow_skip_web_browser = False
    settings.web_actions.dry_run_writes = False
    spy_exec = _SpyExecutor()
    brain = BusinessBrain(
        settings,
        LLMRouter(
            settings.llm,
            providers=[
                _StubLLM(
                    {
                        "message_category": "actionable",
                        "intent": "yinxing_netfee_adjust",
                        "confidence": 0.95,
                        "fields": {"uid": "26001386", "money": "20"},
                        "missing_fields": [],
                        "need_human": False,
                        "reason": "补20网费",
                    }
                )
            ],
        ),
        spy_exec,
        colleague_handled_checker=lambda sess, since: {
            "company": "重庆玩吧",
            "colleague": "TM玩吧-张珂",
            "reply": "好了",
        },
    )
    out = brain.process(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="万达店-小琳@微信",
            carrier_type=CarrierType.TEXT,
            text="26001386补20网费",
            msg_hash="live_abort_1",
        )
    )
    assert out.status == "ignored"
    assert len(spy_exec.calls) == 0
    assert "重庆玩吧" in (out.reason or "") and "TM玩吧-张珂" in (out.reason or "")

    # 4) Auto-resolve pending human_queue items in same group when colleague replies '好了'
    st = StateStore(tmp_path / "duty.db")
    try:
        qid = st.enqueue_human(
            msg_hash="hq_1",
            session_name="【VIP】【深圳星美电竞】售后群",
            reason="待人工确认",
            context={"sender_name": "万达店-小琳", "text": "26001386补20网费"},
        )
        n_res = st.auto_resolve_recent_human_queue_by_colleague(
            session_name="【深圳星美电竞】售后群",
            colleague_name="小齐-15823245716",
            reply_text="好了",
            company_name="重庆玩吧",
        )
        assert n_res == 1
        item = st.get_human_item(qid)
        assert item is not None and item["resolved"] == 1
        assert item["resolution"]["resolution_mode"] == "colleague_handled"
        assert item["resolution"]["colleague_name"] == "小齐-15823245716"
    finally:
        st.close()


def test_editable_quick_reply_phrases_and_api_persistence(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")

    # 1) Direct BusinessBrain quick-phrase routing (positive vs negative, rotate strategy, plain oral phrases)
    settings = load_settings(tmp_path)
    settings.app.shadow_mode = False
    settings.web_actions.shadow_skip_web_browser = False
    settings.web_actions.dry_run_writes = False
    settings.reply_global.use_quick_phrases = True
    settings.reply_global.quick_phrase_strategy = "rotate"
    settings.quick_phrases = [
        QuickPhraseGroupConfig(
            id="qp_add",
            label="补网费",
            intent="yinxing_netfee_adjust",
            condition="positive",
            enabled=True,
            phrases=["补好了", "已补 {money} 元，请查收"],
        ),
        QuickPhraseGroupConfig(
            id="qp_ded",
            label="扣网费",
            intent="yinxing_netfee_adjust",
            condition="negative",
            enabled=True,
            phrases=["扣好了（扣{abs_money}元）"],
        ),
        QuickPhraseGroupConfig(
            id="qp_lvl",
            label="改等级",
            intent="yinxing_update_level",
            condition="any",
            enabled=True,
            phrases=["改好了"],
        ),
    ]
    spy = _SpyExecutor()
    brain_add = BusinessBrain(
        settings,
        LLMRouter(
            settings.llm,
            providers=[
                _StubLLM(
                    {
                        "message_category": "actionable",
                        "intent": "yinxing_netfee_adjust",
                        "confidence": 0.95,
                        "fields": {"uid": "26001386", "money": "20"},
                        "missing_fields": [],
                        "need_human": False,
                    }
                )
            ],
        ),
        spy,
    )
    msg_add = IncomingMessage(
        session_name="【VIP】【深圳星美电竞】售后群",
        session_type=SessionType.GROUP,
        sender_name="万达店-小琳@微信",
        carrier_type=CarrierType.TEXT,
        text="26001386补20网费",
        msg_hash="qp_t1",
    )
    r1 = brain_add.process(msg_add)
    r2 = brain_add.process(msg_add.model_copy(update={"msg_hash": "qp_t2"}))
    assert r1.reply_text == "补好了"
    assert r2.reply_text == "已补 20 元，请查收"

    # Negative netfee hits the 'negative' quick phrase group!
    brain_ded = BusinessBrain(
        settings,
        LLMRouter(
            settings.llm,
            providers=[
                _StubLLM(
                    {
                        "message_category": "actionable",
                        "intent": "yinxing_netfee_adjust",
                        "confidence": 0.95,
                        "fields": {"uid": "26001386", "money": "-15"},
                        "missing_fields": [],
                        "need_human": False,
                    }
                )
            ],
        ),
        spy,
    )
    r_ded = brain_ded.process(
        IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="万达店-小琳@微信",
            carrier_type=CarrierType.TEXT,
            text="26001386扣15元网费",
            msg_hash="qp_t3",
        )
    )
    assert r_ded.reply_text == "扣好了（扣15元）"

    # 2) Web UI API round-trip: edit quick_phrases & colleague_duty via PUT /api/reply-logic and verify /api/simulate uses them!
    client = TestClient(create_app(project_root=tmp_path))
    got = client.get("/api/reply-logic")
    assert got.status_code == 200
    body = got.json()
    assert body["colleague_duty"]["company_name"] == "重庆玩吧"
    assert len(body["quick_phrases"]) >= 10

    # Edit netfee positive quick phrase to custom '好嘞，网费已补好~' and add a new duty colleague '新值班同事A'
    for qp in body["quick_phrases"]:
        if qp["intent"] == "yinxing_netfee_adjust" and qp["condition"] == "positive":
            qp["phrases"] = ["好嘞，网费已补好~"]
    body["colleague_duty"]["colleague_names"].append("新值班同事A")

    put_res = client.put(
        "/api/reply-logic",
        json={
            "reply_global": body["reply_global"],
            "rules": body["rules"],
            "quick_phrases": body["quick_phrases"],
            "colleague_duty": body["colleague_duty"],
            "templates": body["templates"],
            "group_policy": body["group_policy"],
            "min_confidence": body["min_confidence"],
            "mask_pii": body["mask_pii"],
            "sensitive_keywords": body["sensitive_keywords"],
        },
    )
    assert put_res.status_code == 200 and put_res.json()["ok"] is True

    # Reload via GET and verify persistence
    got2 = client.get("/api/reply-logic").json()
    assert "新值班同事A" in got2["colleague_duty"]["colleague_names"]
    pos_qp = next(
        qp for qp in got2["quick_phrases"] if qp["intent"] == "yinxing_netfee_adjust" and qp["condition"] == "positive"
    )
    assert pos_qp["phrases"] == ["好嘞，网费已补好~"]

    # Simulate a netfee top-up and verify the bot replies using our newly edited custom quick phrase!
    sim = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】【深圳星美电竞】售后群",
            "session_type": "group",
            "sender_name": "万达店-小琳@微信",
            "text": "26001386补20网费",
            "mode": "offline_rule_test",
        },
    )
    assert sim.status_code == 200
    assert sim.json()["outcome"]["reply_text"] == "好嘞，网费已补好~"


def test_human_queue_reprocess_preview_brake_and_execute(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify 1-stop human correction -> immediate re-recognition -> preview / brake / real execute + memory!"""
    from src.web_actions.browser import PlaywrightExecutor

    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    app = create_app(project_root=tmp_path)
    client = TestClient(app)

    # Seed a realistic escalated item matching the user's screenshot (#179: missing UID & wrong sign)
    st = StateStore(tmp_path / "data" / "autopilot.db")
    try:
        st.record_message(
            msg_hash="mh_179",
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type="group",
            sender_name="王六六",
            carrier_type="text",
            content_preview="麻烦帮我把这人账号的余额退了，1288网费",
            msg_time="",
            status="need_human",
        )
        qid = st.enqueue_human(
            msg_hash="mh_179",
            session_name="【VIP】【深圳星美电竞】售后群",
            reason="余额退款/缺8位会员ID",
            context={
                "sender_name": "王六六",
                "text": "麻烦帮我把这人账号的余额退了，1288网费",
                "decision": {
                    "message_category": "need_human",
                    "intent": "yinxing_netfee_adjust",
                    "fields": {"money": "1288"},
                },
            },
        )
    finally:
        st.close()

    # 1) Preview WITHOUT 8-digit UID -> cleanly warns missing 8位会员ID!
    p_missing = client.post(
        f"/api/human-queue/{qid}/reprocess",
        json={
            "resolution_mode": "bind_store",
            "server_id": "36047",
            "mch_id": "57828",
            "store_name": "星美电竞(万达店)",
            "corrected_text": "扣1288网费",
            "execute_mode": "preview",
            "use_llm_fallback": False,
        },
    ).json()
    assert p_missing["ok"] is False
    assert "8位会员ID" in p_missing["missing_fields"]

    # 2) Preview WITH corrected instruction '26001386 扣1288网费' -> ready=True + negative quick phrase!
    #    Even if a stale pre-selected wrong intent ('yinxing_cancel_coupon') is passed with intent_manually_edited=False,
    #    rewriting corrected_text takes priority over the stale intent!
    p_ok = client.post(
        f"/api/human-queue/{qid}/reprocess",
        json={
            "resolution_mode": "bind_store",
            "server_id": "36047",
            "mch_id": "57828",
            "store_name": "星美电竞(万达店)",
            "intent": "yinxing_cancel_coupon",
            "intents": ["yinxing_cancel_coupon"],
            "intent_manually_edited": False,
            "corrected_text": "26001386 扣1288网费",
            "execute_mode": "preview",
            "use_llm_fallback": False,
        },
    ).json()
    assert p_ok["ok"] is True
    assert p_ok["store"]["mch_id"] == "57828"
    assert len(p_ok["actions"]) == 1
    assert p_ok["actions"][0]["intent"] == "yinxing_netfee_adjust"
    assert p_ok["actions"][0]["fields"]["uid"] == "26001386"
    assert p_ok["actions"][0]["fields"]["money"] == "-1288"
    assert "-1288" in p_ok["suggested_reply"] and "扣" in p_ok["suggested_reply"]

    # Mock PlaywrightExecutor.execute so we verify BOTH 'brake' and 'execute' modes deterministically without Chrome!
    exec_calls: list[tuple[str, dict[str, Any], bool]] = []

    def _fake_exec(self: Any, action_name: str, fields: dict[str, Any], session_name: str = "", max_retries: int = 1) -> ActionResult:
        is_dry = bool(self.settings.web_actions.dry_run_writes)
        exec_calls.append((action_name, dict(fields), is_dry))
        return ActionResult(
            success=True,
            action_name=action_name,
            dry_run=is_dry,
            summary="已停在提交前一步" if is_dry else "已实机扣除 -1288 元",
            data={**fields, "op_result": "操作成功"},
        )

    monkeypatch.setattr(PlaywrightExecutor, "execute", _fake_exec)
    monkeypatch.setattr(PlaywrightExecutor, "close", lambda self: None)

    # 3) Brake mode: saves memory + fills form with dry_run_writes=True + keeps queue open awaiting confirmation!
    r_brake = client.post(
        f"/api/human-queue/{qid}/reprocess",
        json={
            "resolution_mode": "bind_store",
            "server_id": "36047",
            "mch_id": "57828",
            "store_name": "星美电竞(万达店)",
            "corrected_text": "26001386 扣1288网费",
            "execute_mode": "brake",
            "save_memory": True,
            "use_llm_fallback": False,
        },
    ).json()
    assert r_brake["ok"] is True and r_brake["mode"] == "brake"
    assert r_brake["memory_count"] >= 1
    assert exec_calls[-1][0] == "yinxing_netfee_adjust" and exec_calls[-1][2] is True

    # 4) Real execute mode: runs with dry_run_writes=False, resolves queue item, returns quick reply phrase!
    r_exec = client.post(
        f"/api/human-queue/{qid}/reprocess",
        json={
            "resolution_mode": "bind_store",
            "server_id": "36047",
            "mch_id": "57828",
            "store_name": "星美电竞(万达店)",
            "corrected_text": "26001386 扣1288网费",
            "execute_mode": "execute",
            "save_memory": True,
            "use_llm_fallback": False,
        },
    ).json()
    assert r_exec["ok"] is True and r_exec["mode"] == "execute"
    assert exec_calls[-1][0] == "yinxing_netfee_adjust" and exec_calls[-1][2] is False
    assert "-1288" in r_exec["suggested_reply"]

    st2 = StateStore(tmp_path / "data" / "autopilot.db")
    try:
        item_after = st2.get_human_item(qid)
        assert item_after is not None and item_after["resolved"] == 1
        assert item_after["resolution"]["resolution_mode"] == "reprocess_execute"
        assert item_after["resolution"]["corrected_text"] == "26001386 扣1288网费"
        msg_after = st2.get_message("mh_179")
        assert msg_after is not None and msg_after["status"] == "shadow_ready"
        assert msg_after["reply_text"] == r_exec["suggested_reply"]
    finally:
        st2.close()
