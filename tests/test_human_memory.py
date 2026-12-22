"""End-to-end tests for human-in-the-loop self-learning memory:
1) Same-person store memory (sender_store) + explicit text-store override safety invariant
2) Same-branch colleague recall (keyword_store) on duplicate-mch_id ambiguity (#02 酷玩电竞富民店)
3) Similar message intent memory (intent_case) with fresh dynamic UID/money extraction
4) Direct FAQ reply memory (reply_case), ignore_sender, ignore_case, toggle & delete APIs
5) Live LLM few-shot memory hint injection in MessageClassifier prompt
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.brain.memory import HumanResolutionRequest, MemoryEngine, normalize_text_template
from src.brain.models import CarrierType, IncomingMessage, SessionType
from src.brain.providers import BaseLLMProvider, LLMRequest, LLMResponse, LLMRouter
from src.brain.store_catalog import CatalogStore, ChainCatalog, StoreCatalogSettings
from src.config import ProviderConfig, load_settings, save_store_catalog_yaml
from src.pipeline import AutopilotPipeline
from src.web_ui.server import create_app


def test_same_person_store_memory_and_explicit_text_override(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    save_store_catalog_yaml(
        tmp_path,
        StoreCatalogSettings(
            chains=[
                ChainCatalog(
                    id="chain_bantang",
                    name="绵阳半糖电竞",
                    brand="半糖电竞",
                    city="绵阳",
                    group_patterns=["半糖电竞"],
                    stores=[
                        CatalogStore(server_id="24819", mch_id="67562", name="半糖电竞哈雷店", city="绵阳", enabled=True, is_online=True),
                        CatalogStore(server_id="24819", mch_id="67565", name="半糖电竞腾讯店", city="绵阳", enabled=True, is_online=True),
                        CatalogStore(server_id="24819", mch_id="67569", name="半糖电竞螠蛇店", city="绵阳", enabled=True, is_online=True),
                    ],
                )
            ]
        ),
    )

    client = TestClient(create_app(project_root=tmp_path))

    # 1) First time: '活着太饿了' has NO branch in nickname or text -> MUST escalate to human queue with candidates!
    r1 = client.post(
        "/api/simulate",
        json={
            "session_name": "【重要客户】【绵阳半糖电竞】售后群",
            "session_type": "group",
            "sender_name": "活着太饿了 @微信",
            "text": "28555606 补20网费",
            "mode": "offline_rule_test",
            "save_to_db": True,
        },
    )
    assert r1.status_code == 200
    assert r1.json()["outcome"]["status"] == "need_human"

    logs = client.get("/api/logs").json()
    assert len(logs["human_queue"]) == 1
    q_item = logs["human_queue"][0]
    assert len(q_item["context"]["candidate_stores"]) >= 3

    # 2) Human identifies '活着太饿了' belongs to '半糖电竞哈雷店 (24819/67562)' -> auto-generates sender_store memory!
    r_res = client.post(
        f"/api/human-queue/{q_item['id']}/resolve",
        json={
            "resolution_mode": "bind_store",
            "scope": "group",
            "server_id": "24819",
            "mch_id": "67562",
            "store_name": "半糖电竞哈雷店",
            "remember_sender_store": True,
            "remember_keyword_store": False,
            "note": "确认该员工属于哈雷店",
        },
    )
    assert r_res.status_code == 200
    assert r_res.json()["memory_count"] == 1
    assert r_res.json()["created_memories"][0]["memory_type"] == "sender_store"

    # 3) Next time: SAME person sends another netfee request (no store in text) -> auto-resolves to 67562!
    r2 = client.post(
        "/api/simulate",
        json={
            "session_name": "【重要客户】【绵阳半糖电竞】售后群",
            "session_type": "group",
            "sender_name": "活着太饿了 @微信",
            "text": "29998888 补35网费 电脑重启",
            "mode": "offline_rule_test",
            "save_to_db": False,
        },
    )
    out2 = r2.json()["outcome"]
    assert out2["status"] == "shadow_ready"
    assert out2["decision"]["fields"]["matched_mch_id"] == "67562"
    assert out2["decision"]["fields"]["matched_server_id"] == "24819"
    assert out2["decision"]["fields"]["uid"] == "29998888"
    assert out2["decision"]["fields"]["money"] == "35"
    assert out2["decision"]["fields"]["_memory_hit"]["memory_type"] == "sender_store"

    # Verify hit_count incremented in persistent memory table
    mems = client.get("/api/memories").json()
    assert mems["total"] == 1
    assert mems["total_hits"] >= 1

    # 4) SAFETY INVARIANT: Same person EXPLICITLY names ANOTHER store ('螠蛇店') in body text
    #    -> explicit text store MUST override default sender_store memory!
    r3 = client.post(
        "/api/simulate",
        json={
            "session_name": "【重要客户】【绵阳半糖电竞】售后群",
            "session_type": "group",
            "sender_name": "活着太饿了 @微信",
            "text": "28555606 改一下临时会员螠蛇店",
            "mode": "offline_rule_test",
            "save_to_db": False,
        },
    )
    out3 = r3.json()["outcome"]
    assert out3["status"] == "shadow_ready"
    assert out3["decision"]["fields"]["matched_mch_id"] == "67569"
    assert out3["decision"]["fields"]["matched_store_name"] == "半糖电竞螠蛇店"


def test_keyword_store_memory_generalizes_to_other_colleague_at_same_branch(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    # Real #02 scenario: 深圳轻网联盟 has TWO online duplicate records for 酷玩电竞（富民店） on 36294
    save_store_catalog_yaml(
        tmp_path,
        StoreCatalogSettings(
            chains=[
                ChainCatalog(
                    id="chain_qingwang",
                    name="深圳轻网联盟",
                    brand="轻网联盟",
                    city="深圳",
                    group_patterns=["轻网联盟"],
                    stores=[
                        CatalogStore(server_id="36294", mch_id="63768", name="酷玩电竞（富民店）", city="深圳", enabled=True, is_online=True),
                        CatalogStore(server_id="36294", mch_id="67264", name="深圳酷玩电竞（富民店）", city="深圳", enabled=True, is_online=True),
                        CatalogStore(server_id="73703", mch_id="67264", name="深圳酷玩电竞（富民店）", city="深圳", enabled=True, is_online=False),
                    ],
                )
            ]
        ),
    )

    client = TestClient(create_app(project_root=tmp_path))

    # 1) First time: '酷玩电竞（富民店）-24H值班' hits ambiguity -> escalated to human queue
    r1 = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】【深圳轻网联盟】售后群",
            "session_type": "group",
            "sender_name": "酷玩电竞（富民店）-24H值班",
            "text": "27760624补发15网费 谢谢",
            "mode": "offline_rule_test",
            "save_to_db": True,
        },
    )
    assert r1.json()["outcome"]["status"] == "need_human"
    q_id = client.get("/api/logs").json()["human_queue"][0]["id"]

    # 2) Human picks 36294/67264 -> generates BOTH sender_store AND keyword_store memories!
    r_res = client.post(
        f"/api/human-queue/{q_id}/resolve",
        json={
            "resolution_mode": "bind_store",
            "scope": "group",
            "server_id": "36294",
            "mch_id": "67264",
            "store_name": "深圳酷玩电竞（富民店）",
            "remember_sender_store": True,
            "remember_keyword_store": True,
        },
    )
    assert r_res.json()["memory_count"] == 2
    types = {m["memory_type"] for m in r_res.json()["created_memories"]}
    assert types == {"sender_store", "keyword_store"}

    # 3) Next time: A DIFFERENT colleague at the SAME branch ('酷玩电竞（富民店）-晚班小李') messages
    #    -> auto-resolves to 36294/67264 via keyword_store memory!
    r2 = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】【深圳轻网联盟】售后群",
            "session_type": "group",
            "sender_name": "酷玩电竞（富民店）-晚班小李",
            "text": "28881111 补发20网费",
            "mode": "offline_rule_test",
            "save_to_db": False,
        },
    )
    out2 = r2.json()["outcome"]
    assert out2["status"] == "shadow_ready"
    assert out2["decision"]["fields"]["matched_mch_id"] == "67264"
    assert out2["decision"]["fields"]["_memory_hit"]["memory_type"] == "keyword_store"


def test_similar_intent_reply_and_ignore_memories_with_toggle_and_delete(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    client = TestClient(create_app(project_root=tmp_path))

    # Create a human queue item directly via pipeline (simulating novel slang '给安排个五杀彩金15')
    settings = load_settings(tmp_path)
    from src.storage.db import StateStore

    db = StateStore(tmp_path / settings.app.db_path)
    qid_intent = db.enqueue_human(
        msg_hash="h_slang_1",
        session_name="【VIP】[银杏Plus]双子星电竞",
        reason="低置信度，无法判断业务意图",
        context={
            "sender_name": "小u郁",
            "text": "28881234 给安排个五杀彩金15",
            "suggested_template": normalize_text_template("28881234 给安排个五杀彩金15"),
        },
    )
    qid_faq = db.enqueue_human(
        msg_hash="h_faq_1",
        session_name="【重要客户】芸鹿【天空电竞】售后群",
        reason="业务咨询需人工答复",
        context={
            "sender_name": "贺飞13732929191",
            "text": "就是客人下机后，有租赁商品的给员工小程序一个提成怎么开",
        },
    )
    qid_ign = db.enqueue_human(
        msg_hash="h_ign_1",
        session_name="【VIP】【深圳BE电竞】售后群",
        reason="待确认发送人",
        context={
            "sender_name": "外包巡检播报员",
            "text": "巡检播报：所有机器正常",
        },
    )
    db.close()

    # 1) Human resolves slang -> intent_case (yinxing_netfee_adjust, global)
    r_i = client.post(
        f"/api/human-queue/{qid_intent}/resolve",
        json={
            "resolution_mode": "bind_intent",
            "scope": "global",
            "intent": "yinxing_netfee_adjust",
            "remember_similar_case": True,
        },
    )
    assert r_i.json()["memory_count"] == 1
    intent_mem_id = r_i.json()["created_memories"][0]["id"]

    # Similar message from ANOTHER customer with NEW UID & NEW amount -> auto-resolves with FRESH dynamic fields!
    r_sim = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】[银杏Plus]双子星电竞",
            "session_type": "group",
            "sender_name": "另一位前台",
            "text": "29997777 给安排个五杀彩金30",
            "mode": "offline_rule_test",
        },
    )
    out_sim = r_sim.json()["outcome"]
    assert out_sim["status"] == "shadow_ready"
    assert out_sim["provider_used"] == "memory"
    assert out_sim["decision"]["intent"] == "yinxing_netfee_adjust"
    assert out_sim["decision"]["fields"]["uid"] == "29997777"
    assert out_sim["decision"]["fields"]["money"] == "30"
    assert out_sim["decision"]["fields"]["matched_mch_id"] == "71356"

    # 2) Human resolves FAQ -> reply_case
    client.post(
        f"/api/human-queue/{qid_faq}/resolve",
        json={
            "resolution_mode": "direct_reply",
            "scope": "global",
            "reply_template": "您好，租赁商品提成可在后台「员工小程序-提成配置」中开启，开启后下机自动结算。",
        },
    )
    r_faq = client.post(
        "/api/simulate",
        json={
            "session_name": "【重要客户】芸鹿【天空电竞】售后群",
            "session_type": "group",
            "sender_name": "店长小陈",
            "text": "请问客人下机后，租赁商品的给员工小程序提成怎么开？",
            "mode": "offline_rule_test",
        },
    )
    assert r_faq.json()["outcome"]["status"] == "shadow_ready"
    assert r_faq.json()["outcome"]["provider_used"] == "memory"
    assert "提成配置" in r_faq.json()["outcome"]["reply_text"]

    # 3) Human marks sender ignored -> ignore_sender
    client.post(
        f"/api/human-queue/{qid_ign}/resolve",
        json={"resolution_mode": "ignore_sender", "scope": "group"},
    )
    r_ign = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】【深圳BE电竞】售后群",
            "session_type": "group",
            "sender_name": "外包巡检播报员 @微信",
            "text": "28985882 补10网费",
            "mode": "offline_rule_test",
        },
    )
    assert r_ign.json()["outcome"]["status"] == "ignored"
    assert r_ign.json()["outcome"]["provider_used"] == "memory"

    # 4) Toggle disable -> memory stops firing; delete -> removed cleanly
    assert client.post(f"/api/memories/{intent_mem_id}/toggle", json={"enabled": False}).json()["ok"] is True
    r_test_off = client.post(
        "/api/memories/test",
        json={
            "session_name": "【VIP】[银杏Plus]双子星电竞",
            "sender_name": "另一位前台",
            "text": "29997777 给安排个五杀彩金30",
        },
    ).json()
    assert r_test_off["case_hit"] is None
    assert client.delete(f"/api/memories/{intent_mem_id}").json()["ok"] is True


def test_human_multi_intent_resolution_and_composite_memory_recall(tmp_path: Path) -> None:
    """Human resolves a multi-intent queue item (e.g. 核销券 + 修改等级) -> stores canonical '+' composite memory and recalls BOTH steps."""
    from src.storage.db import StateStore

    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    app = create_app(project_root=tmp_path)
    client = TestClient(app)

    store = StateStore(tmp_path / "data" / "autopilot.db")
    try:
        qid = store.enqueue_human(
            msg_hash="multi_intent_case_1",
            session_name="【VIP】【深圳BE电竞】售后群",
            reason="消息涉及多个复合动作，待人工确认意图",
            context={
                "sender_name": "BE电竞（南岭汇佳店）客服 @微信",
                "text": "26036075 给安排改成临时会员，同时核销一张50元券",
            },
        )
    finally:
        store.close()

    # Pass intents in reverse order (level first, cancel second) -> backend auto-orders deduction/cancel first!
    r_res = client.post(
        f"/api/human-queue/{qid}/resolve",
        json={
            "resolution_mode": "bind_intent",
            "scope": "group",
            "intents": ["yinxing_update_level", "yinxing_cancel_coupon"],
            "note": "复合动作测试：先核销券再改等级",
        },
    )
    assert r_res.status_code == 200
    body = r_res.json()
    assert body["memory_count"] == 1
    assert body["created_memories"][0]["resolved_intent"] == "yinxing_cancel_coupon+yinxing_update_level"

    # Similar new message with different UID & target level -> recalls composite memory with BOTH actions ordered properly
    r_sim = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】【深圳BE电竞】售后群",
            "session_type": "group",
            "sender_name": "BE电竞（南岭汇佳店）客服 @微信",
            "text": "29998888 给安排改成白银会员，同时核销一张50元券",
            "mode": "offline_rule_test",
        },
    )
    assert r_sim.status_code == 200
    out = r_sim.json()["outcome"]
    assert out["status"] == "shadow_ready"
    assert out["decision"]["intent"] == "yinxing_cancel_coupon+yinxing_update_level"
    actions = out["decision"]["actions"]
    assert len(actions) == 2
    assert actions[0]["intent"] == "yinxing_cancel_coupon"
    assert actions[1]["intent"] == "yinxing_update_level"
    assert actions[0]["fields"]["uid"] == "29998888"
    assert actions[1]["fields"]["target_level"] == "白银会员"


class _CapturePromptLLM(BaseLLMProvider):
    def __init__(self) -> None:
        super().__init__(
            ProviderConfig(
                name="capture-llm",
                protocol="openai_compatible",
                enabled=True,
                model="mock",
                api_key="sk-mock",
            )
        )
        self.last_system_prompt = ""

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.last_system_prompt = request.system_prompt
        payload: dict[str, Any] = {
            "message_category": "actionable",
            "intent": "yinxing_netfee_adjust",
            "confidence": 0.92,
            "fields": {"uid": "29991111", "money": "25", "remark": "五杀彩金"},
            "missing_fields": [],
            "need_human": False,
            "reason": "参考人工历史记忆识别为补网费",
        }
        return LLMResponse(
            provider_name=self.name,
            protocol=self.protocol,
            model="mock",
            raw_text=json.dumps(payload, ensure_ascii=False),
            parsed_json=payload,
        )


def test_live_llm_prompt_receives_human_verified_memory_hints(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    settings = load_settings(tmp_path)
    settings.app.shadow_mode = True
    settings.app.db_path = "llm_mem.db"

    llm = _CapturePromptLLM()
    pipe = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[llm]))
    spec = pipe.registry.get("yinxing_netfee_adjust")
    assert spec is not None
    spec.requires_browser = False
    spec.handler = lambda fields, _ctx: __import__("src.brain.models", fromlist=["ActionResult"]).ActionResult(
        success=True, action_name="yinxing_netfee_adjust", summary="OK", data=fields
    )

    # Seed one learned intent memory
    mem_engine = MemoryEngine(pipe.store)
    mem_engine.learn_from_human_resolution(
        queue_item={
            "id": 1,
            "session_name": "【VIP】[银杏Plus]双子星电竞",
            "context": {"sender_name": "小u郁", "text": "28881234 给安排个五杀彩金15"},
        },
        req=HumanResolutionRequest(
            resolution_mode="bind_intent",
            scope="global",
            intent="yinxing_netfee_adjust",
            note="五杀彩金统一按补网费处理",
        ),
    )

    out = pipe.handle_message(
        IncomingMessage(
            session_name="【VIP】[银杏Plus]双子星电竞",
            session_type=SessionType.GROUP,
            sender_name="小u郁",
            carrier_type=CarrierType.TEXT,
            text="29991111 麻烦安排一下五杀彩金25",
        )
    )
    assert out.status == "shadow_ready"
    assert "历史人工纠偏记忆参考" in llm.last_system_prompt
    assert "五杀彩金统一按补网费处理" in llm.last_system_prompt
    pipe.store.close()
