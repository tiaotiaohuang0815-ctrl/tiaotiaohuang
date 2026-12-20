"""Tests for chain-scoped store catalog export/import, lexical+pinyin fuzzy matching, and LLM tiebreaker."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.brain.models import CarrierType, IncomingMessage, SessionType
from src.brain.providers import BaseLLMProvider, LLMRequest, LLMResponse, LLMRouter
from src.brain.store_catalog import (
    CatalogStore,
    ChainCatalog,
    StoreCatalogMatcher,
    StoreCatalogSettings,
    export_chain_csv,
    parse_stores_import,
)
from src.config import ProviderConfig, load_settings
from src.pipeline import AutopilotPipeline
from src.web_ui.server import create_app


def test_parse_stores_import_csv_tsv_json_and_export() -> None:
    # 1) Excel TSV copy-paste with Chinese headers + filter
    tsv = (
        "服务器ID\t商户ID\t网吧名称\t城市\t俗称\n"
        "36294\t71901\tBE电竞南岭店\t深圳\t南岭汇佳/南岭\n"
        "36294\t70294\t轻酷电竞南岭店\t深圳\t\n"
    )
    be_only = parse_stores_import(tsv, filter_keyword="BE电竞")
    assert len(be_only) == 1
    assert be_only[0].mch_id == "71901"
    assert "南岭汇佳" in be_only[0].aliases

    # 2) Yinxing /api/account/stores JSON format
    yinxing_json = json.dumps(
        {
            "items": [
                {"server_id": "49742", "mch_id": "71356", "name": "双子星电竞", "city": ""},
                {"server_id": "49742", "mch_id": "71357", "name": "双子星电竞二店", "city": ""},
            ]
        },
        ensure_ascii=False,
    )
    szx = parse_stores_import(yinxing_json, filter_server_id="49742")
    assert [s.mch_id for s in szx] == ["71356", "71357"]

    # 3) CSV export round-trip
    chain = ChainCatalog(id="c1", name="双子星", stores=szx)
    csv_out = export_chain_csv(chain)
    assert "71356" in csv_out and "双子星电竞" in csv_out


def test_scoped_chain_fuzzy_matching_pinyin_and_single_store_group_in_chain() -> None:
    cfg = StoreCatalogSettings(
        chains=[
            ChainCatalog(
                id="be",
                name="深圳BE电竞",
                brand="BE电竞",
                city="深圳",
                group_patterns=["BE电竞"],
                stores=[
                    CatalogStore(server_id="36294", mch_id="71901", name="BE电竞南岭店", city="深圳", aliases=["南岭汇佳"], enabled=True),
                    # Disabled legacy duplicate store should NEVER interfere
                    CatalogStore(server_id="36294", mch_id="57548", name="BE电竞南岭店", city="深圳", enabled=False),
                    CatalogStore(server_id="36294", mch_id="71902", name="BE电竞吉祥店", city="深圳", enabled=True),
                ],
            ),
            ChainCatalog(
                id="szx_chain",
                name="双子星连锁",
                brand="",
                city="",
                group_patterns=["双子星电竞"],
                stores=[
                    CatalogStore(server_id="49742", mch_id="71356", name="双子星电竞", enabled=True),
                    CatalogStore(server_id="49742", mch_id="71357", name="双子星电竞二店", aliases=["二店"], enabled=True),
                ],
            ),
        ]
    )
    matcher = StoreCatalogMatcher(cfg)

    # 1) Nickname '南岭汇佳店' -> 71901 (57548 is disabled!)
    r1 = matcher.match(
        session_name="【VIP】【深圳BE电竞】售后群",
        sender_name="BE电竞（南岭汇佳店）客服 @微信",
        text="28535195补20停车费",
    )
    assert r1.status == "matched" and r1.selected is not None
    assert r1.selected.mch_id == "71901"
    assert r1.source == "nickname"

    # 2) Pinyin typo tolerance: '吉羊店' -> 'BE电竞吉祥店' (71902)
    r2 = matcher.match(
        session_name="【VIP】【深圳BE电竞】售后群",
        sender_name="BE电竞吉羊店小客服 @微信",
        text="28985883补10网费",
    )
    assert r2.status == "matched" and r2.selected is not None
    assert r2.selected.mch_id == "71902"

    # 3) Separately pulled single-store group inside a multi-store chain:
    #    No nickname / no store in body -> falls through to group title '双子星电竞' -> matches 71356 cleanly!
    r3 = matcher.match(
        session_name="【VIP】[银杏Plus]双子星电竞",
        sender_name="小u郁 @微信",
        text="出红奖励20",
    )
    assert r3.status == "matched" and r3.selected is not None
    assert r3.selected.mch_id == "71356"
    assert r3.source == "group"

    # 4) Same single-store group, but text explicitly names '二店' -> text overrides group title -> matches 71357!
    r4 = matcher.match(
        session_name="【VIP】[银杏Plus]双子星电竞",
        sender_name="小u郁 @微信",
        text="29740932 二店补20",
    )
    assert r4.status == "matched" and r4.selected is not None
    assert r4.selected.mch_id == "71357"
    assert r4.source == "text"


class _MockTieLLM(BaseLLMProvider):
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        super().__init__(
            ProviderConfig(
                name="mock-live-llm",
                protocol="openai_compatible",
                enabled=True,
                model="mock",
                api_key="sk-mock",
            )
        )
        self._responses = list(responses)

    def complete(self, request: LLMRequest) -> LLMResponse:
        payload = self._responses.pop(0)
        return LLMResponse(
            provider_name=self.name,
            protocol=self.protocol,
            model="mock",
            raw_text=json.dumps(payload, ensure_ascii=False),
            parsed_json=payload,
        )


def test_closed_list_llm_tiebreaker_and_hallucination_rejection(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    settings = load_settings(tmp_path)
    settings.app.shadow_mode = True
    settings.app.db_path = "tie.db"
    settings.store_catalog = StoreCatalogSettings(
        fuzzy_min_score=0.62,
        fuzzy_margin=0.12,
        use_llm_tiebreaker=True,
        chains=[
            ChainCatalog(
                id="dongmen",
                name="东门连锁",
                brand="星火电竞",
                group_patterns=["星火电竞"],
                stores=[
                    CatalogStore(server_id="1001", mch_id="80001", name="星火电竞东门一店", enabled=True),
                    CatalogStore(server_id="1001", mch_id="80002", name="星火电竞东门二店", enabled=True),
                ],
            )
        ],
    )

    # Case A: LLM tiebreaker picks valid mch_id from closed list -> succeeds!
    llm_ok = _MockTieLLM(
        [
            # 1st call: classify message
            {
                "message_category": "actionable",
                "intent": "yinxing_member_info",
                "confidence": 0.93,
                "fields": {"uid": "28535195", "store_keyword": "东门店"},
                "missing_fields": [],
                "need_human": False,
                "reason": "查询会员信息",
            },
            # 2nd call: closed-list tiebreaker picks 80002
            {"mch_id": "80002", "confidence": 0.90, "reason": "客服提到新开东门分店即东门二店"},
        ]
    )
    pipe_ok = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[llm_ok]))
    # Replace browser action with quick in-memory stub to verify resolved exact mch_id
    captured: dict[str, Any] = {}
    orig_spec = pipe_ok.registry.get("yinxing_member_info")
    assert orig_spec is not None
    orig_spec.requires_browser = False

    def _stub_handler(fields: dict[str, Any], _ctx: Any):
        from src.brain.models import ActionResult

        captured.update(fields)
        return ActionResult(success=True, action_name="yinxing_member_info", summary="OK")

    orig_spec.handler = _stub_handler

    out_ok = pipe_ok.handle_message(
        IncomingMessage(
            session_name="【VIP】【星火电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="东门店客服 @微信",
            carrier_type=CarrierType.TEXT,
            text="查会员 28535195",
        )
    )
    assert out_ok.status == "shadow_ready"
    assert captured["matched_mch_id"] == "80002"
    assert captured["store_keyword"] == "80002"
    pipe_ok.store.close()

    # Case B: LLM hallucinates an unknown mch_id '99999' -> MUST be rejected and escalated to human!
    llm_bad = _MockTieLLM(
        [
            {
                "message_category": "actionable",
                "intent": "yinxing_member_info",
                "confidence": 0.93,
                "fields": {"uid": "28535195", "store_keyword": "东门店"},
                "missing_fields": [],
                "need_human": False,
                "reason": "查询会员信息",
            },
            {"mch_id": "99999", "confidence": 0.95, "reason": "编造的ID"},
        ]
    )
    pipe_bad = AutopilotPipeline(settings, llm_router=LLMRouter(settings.llm, providers=[llm_bad]))
    out_bad = pipe_bad.handle_message(
        IncomingMessage(
            session_name="【VIP】【星火电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name="东门店客服 @微信",
            carrier_type=CarrierType.TEXT,
            text="查会员 28535195 再次",
        )
    )
    assert out_bad.status == "need_human"
    assert "歧义" in out_bad.reason
    pipe_bad.store.close()


def test_store_catalog_web_ui_endpoints(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    client = TestClient(create_app(project_root=tmp_path))

    cat = client.get("/api/store-catalog").json()
    assert len(cat["chains"]) >= 3

    # Test import endpoint
    r_imp = client.post(
        "/api/store-catalog/import",
        json={
            "raw_text": "server_id,mch_id,name,city\n18001,41201,半糖电竞螠蛇店,绵阳\n18001,41209,极光网咖螠蛇店,绵阳",
            "filter_keyword": "半糖电竞",
        },
    )
    assert r_imp.status_code == 200
    assert r_imp.json()["count"] == 1
    assert r_imp.json()["stores"][0]["mch_id"] == "41201"

    # Test fuzzy match endpoint against default BE chain
    r_test = client.post(
        "/api/store-catalog/test",
        json={
            "session_name": "【VIP】【深圳BE电竞】售后群",
            "sender_name": "BE电竞（南岭汇佳店）客服 @微信",
            "text": "28535195补20停车费",
        },
    )
    assert r_test.status_code == 200
    assert r_test.json()["status"] == "matched"
    assert r_test.json()["selected"]["mch_id"] == "71901"

    # Test CSV download export
    r_exp = client.get("/api/store-catalog/export/chain_be_shenzhen")
    assert r_exp.status_code == 200
    assert "71901" in r_exp.text


def test_cross_server_migration_prefers_server_with_most_online_stores() -> None:
    # Scenario: 星美电竞 migrated from old server 24819 -> new server 36047.
    # Even if old server 24819 STILL has 1 lingering online store (60111), new server 36047 has 3 online stores!
    cfg = StoreCatalogSettings(
        prefer_active_server=True,
        chains=[
            ChainCatalog(
                id="xm",
                name="深圳星美电竞",
                brand="星美电竞",
                city="深圳",
                group_patterns=["星美电竞"],
                stores=[
                    # Old server 24819: 1 online, 1 offline
                    CatalogStore(server_id="24819", mch_id="60111", name="星美电竞岭悦荟店", city="深圳", enabled=True, is_online=True),
                    CatalogStore(server_id="24819", mch_id="60112", name="星美电竞坂田百佳华店", city="深圳", enabled=True, is_online=False),
                    # New migrated server 36047: 3 online -> dominant active server!
                    CatalogStore(server_id="36047", mch_id="59155", name="星美电竞（岭悦荟店）", city="深圳", enabled=True, is_online=True),
                    CatalogStore(server_id="36047", mch_id="59156", name="星美电竞（坂田百佳华店）", city="深圳", enabled=True, is_online=True),
                    CatalogStore(server_id="36047", mch_id="59157", name="星美电竞（龙岗店）", city="深圳", enabled=True, is_online=True),
                ],
            )
        ],
    )
    matcher = StoreCatalogMatcher(cfg)
    res = matcher.match(
        session_name="【VIP】【深圳星美电竞】售后群",
        sender_name="岭悦",
        text="25688959，25688962各补17电脑重启",
    )
    assert res.status == "matched"
    assert res.dominant_server_id == "36047"
    assert res.selected is not None
    assert res.selected.server_id == "36047"
    assert res.selected.mch_id == "59155"
    assert "36047" in res.reason

    # Tie safety: if both servers have EQUAL online store counts (1 vs 1), MUST escalate as ambiguous!
    cfg_tied = StoreCatalogSettings(
        prefer_active_server=True,
        chains=[
            ChainCatalog(
                id="xm_tie",
                name="星美平票",
                brand="星美电竞",
                group_patterns=["星美电竞"],
                stores=[
                    CatalogStore(server_id="24819", mch_id="60111", name="星美电竞岭悦荟店", enabled=True, is_online=True),
                    CatalogStore(server_id="36047", mch_id="59155", name="星美电竞（岭悦荟店）", enabled=True, is_online=True),
                ],
            )
        ],
    )
    res_tie = StoreCatalogMatcher(cfg_tied).match(
        session_name="【VIP】【深圳星美电竞】售后群",
        sender_name="岭悦",
        text="25688959补17",
    )
    assert res_tie.status == "ambiguous"
    assert res_tie.dominant_server_id == ""


def test_catalog_protects_multi_store_hq_and_filters_disabled_and_noise_nicknames() -> None:
    # 1) Multi-store chain with '[学校店]半糖电竞天骄店' + no branch in text/nickname -> MUST escalate as ambiguous
    cfg = StoreCatalogSettings(
        chains=[
            ChainCatalog(
                id="bt",
                name="绵阳半糖电竞",
                brand="半糖电竞",
                city="绵阳",
                group_patterns=["半糖电竞"],
                stores=[
                    CatalogStore(server_id="24819", mch_id="62904", name="半糖电竞", enabled=True, is_online=True),
                    CatalogStore(server_id="24819", mch_id="62905", name="半糖电竞-天骄旗舰店", city="绵阳", enabled=True, is_online=True),
                    CatalogStore(server_id="24819", mch_id="67562", name="半糖电竞哈雷店", city="绵阳", enabled=True, is_online=True),
                    CatalogStore(server_id="24819", mch_id="67565", name="半糖电竞腾讯店", city="绵阳", enabled=True, is_online=True),
                    CatalogStore(server_id="24819", mch_id="67566", name="[学校店]半糖电竞天骄店", city="绵阳", enabled=True, is_online=True),
                ],
            ),
            ChainCatalog(
                id="zd",
                name="乐平战地网咖",
                brand="战地网咖",
                city="乐平",
                group_patterns=["战地网咖"],
                stores=[
                    CatalogStore(server_id="63264", mch_id="62106", name="乐平战地网咖（禁止使用）", city="乐平", enabled=True),
                    CatalogStore(server_id="63264", mch_id="65778", name="乐平市战地网咖", city="乐平", enabled=True),
                ],
            ),
            ChainCatalog(
                id="xm_panda",
                name="战斗熊猫",
                brand="",
                group_patterns=["战斗熊猫"],
                stores=[
                    CatalogStore(server_id="49742", mch_id="70260", name="战斗熊猫网咖", enabled=True),
                    CatalogStore(server_id="49742", mch_id="71559", name="战斗熊猫二店", enabled=True),
                ],
            ),
            ChainCatalog(
                id="ld",
                name="佛山绿道电竞",
                brand="绿道电竞",
                city="佛山",
                group_patterns=["绿道电竞"],
                stores=[
                    CatalogStore(server_id="46530", mch_id="53633", name="绿道电竞", city="佛山", enabled=True),
                    CatalogStore(server_id="46530", mch_id="53865", name="绿道电竞【金沙州店】", city="佛山", enabled=True),
                    CatalogStore(server_id="46530", mch_id="57643", name="绿道电竞【嘉洲店】", city="佛山", enabled=True),
                ],
            ),
        ]
    )
    matcher = StoreCatalogMatcher(cfg)

    # Multi-store chain with random personal nickname -> ambiguous, NEVER picks HQ or [学校店]
    r_bt = matcher.match(
        session_name="【重要客户】【绵阳半糖电竞】售后群",
        sender_name="活着太饿了",
        text="@张坤",
    )
    assert r_bt.status == "ambiguous"
    assert r_bt.selected is None

    # Deprecated '（禁止使用）' store beaten cleanly by '乐平市战地网咖' (65778)
    r_zd = matcher.match(
        session_name="超顽【乐平战地网咖】售后群",
        sender_name="战地网咖.:",
        text="赠送10元网费",
    )
    assert r_zd.status == "matched" and r_zd.selected is not None and r_zd.selected.mch_id == "65778"

    # Random personal nickname '小王' must NOT block single-store group title '战斗熊猫二店' (71559)
    r_pd = matcher.match(
        session_name="【重要客户】银杏PLUS【战斗熊猫二店】售后群",
        sender_name="小王",
        text="28881234补15网费",
    )
    assert r_pd.status == "matched" and r_pd.selected is not None and r_pd.selected.mch_id == "71559"

    # Real homophone typo '金沙洲店' matches DB '绿道电竞【金沙州店】' (53865) via pinyin
    r_ld = matcher.match(
        session_name="【VIP】佛山【绿道电竞】售后群",
        sender_name="金沙洲店",
        text="25570505补25网费",
    )
    assert r_ld.status == "matched" and r_ld.selected is not None and r_ld.selected.mch_id == "53865"
