"""Tests covering all 6 real WeCom screenshot scenarios:
- Chain group + nickname store + multi-store brand/online disambiguation (BE电竞南岭汇佳店 vs 轻酷电竞南岭店 / 57548 vs 71901)
- Chain group + nickname store without brand prefix + batch 4 UIDs (岭悦荟店 陈灵儿, 各补17电脑重启)
- Chain group + no-store nickname + explicit store stuck to level in body (活着太饿了: 28555606 改一下临时会员螠蛇店)
- Single-store group with bracketed [银杏Plus] tag + no nickname remarks + reward top-up (【VIP】[银杏Plus]双子星电竞 -> 71356)
- Whole-group alias binding and staff/bot sender filtering (TM玩吧-张珂, A玩吧旋转牛马)
- Progressive Playwright search cascade & ambiguity escalation
"""

from __future__ import annotations

import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from src.brain.models import SessionType
from src.brain.store_resolver import (
    StoreAliasConfig,
    StoreAliasesSettings,
    StoreCandidate,
    StoreResolver,
    parse_group_title,
)
from src.config import load_settings
from src.listener.ocr import OCRLine
from src.listener.wecom_uia import WeComListener
from src.storage.db import StateStore
from src.web_actions.browser import ActionExecutionContext
from src.web_actions.flow_runner import register_yaml_flows
from src.web_actions.registry import ActionRegistry
from src.web_ui.server import create_app
from tests.test_yinxing_workflows import _FakeYinxingPage


def test_parse_group_title_chain_and_single_store() -> None:
    assert parse_group_title("【VIP】【深圳BE电竞】售后群") == ("深圳", "BE电竞")
    assert parse_group_title("【VIP】【深圳星美电竞】售后群") == ("深圳", "星美电竞")
    assert parse_group_title("【重要客户】【绵阳半糖电竞】售后群") == ("绵阳", "半糖电竞")
    # Single store: [银杏Plus] is a product tag, store name is OUTSIDE the brackets!
    assert parse_group_title("【VIP】[银杏Plus]双子星电竞") == ("", "双子星电竞")
    assert parse_group_title("【VIP】[银杏Plus]深圳双子星电竞售后群") == ("深圳", "双子星电竞")


def test_screenshot1_and_4_be_nanling_disambiguation_and_alias() -> None:
    resolver = StoreResolver()
    clues = resolver.resolve_clues(
        session_name="【VIP】【深圳BE电竞】售后群",
        sender_name="BE电竞（南岭汇佳店）客服 @微信",
        text="28535195补20停车费",
    )
    assert clues.brand == "BE电竞"
    assert clues.city == "深圳"
    assert clues.branch_source == "nickname"
    assert clues.branch_clean == "南岭汇佳"
    assert clues.branch_core == "南岭"
    assert "BE电竞 南岭汇佳" in clues.search_queries
    assert "BE电竞 南岭" in clues.search_queries

    # Case A: Screenshot 4 with 57548 offline, 71901 online, 70294 wrong brand online -> selects 71901!
    cands_one_online = [
        StoreCandidate(row_index=0, server_id="36294", mch_id="57548", name="BE电竞南岭店", city="深圳", is_online=False),
        StoreCandidate(row_index=1, server_id="36294", mch_id="71901", name="BE电竞南岭店", city="深圳", is_online=True),
        StoreCandidate(row_index=2, server_id="36294", mch_id="70294", name="轻酷电竞南岭店", city="深圳", is_online=True),
    ]
    res_a = resolver.disambiguate(clues, cands_one_online, query_used="南岭")
    assert res_a.status == "matched"
    assert res_a.selected is not None
    assert res_a.selected.mch_id == "71901"

    # Case B: Both 57548 and 71901 online -> MUST safely escalate as ambiguous (never guess!)
    cands_both_online = [
        StoreCandidate(row_index=0, server_id="36294", mch_id="57548", name="BE电竞南岭店", city="深圳", is_online=True),
        StoreCandidate(row_index=1, server_id="36294", mch_id="71901", name="BE电竞南岭店", city="深圳", is_online=True),
        StoreCandidate(row_index=2, server_id="36294", mch_id="70294", name="轻酷电竞南岭店", city="深圳", is_online=True),
    ]
    res_b = resolver.disambiguate(clues, cands_both_online, query_used="BE电竞 南岭")
    assert res_b.status == "ambiguous"
    assert res_b.selected is None
    assert "57548" in res_b.reason and "71901" in res_b.reason

    # Case C: With alias configured -> resolves straight to 71901 even when both online!
    resolver_aliased = StoreResolver(
        StoreAliasesSettings(
            aliases=[
                StoreAliasConfig(
                    name="BE电竞南岭汇佳店",
                    enabled=True,
                    match_group="BE电竞",
                    match_keywords=["南岭汇佳"],
                    server_id="36294",
                    mch_id="71901",
                    store_name="BE电竞南岭店",
                )
            ]
        )
    )
    clues_c = resolver_aliased.resolve_clues(
        session_name="【VIP】【深圳BE电竞】售后群",
        sender_name="BE电竞（南岭汇佳店）客服 @微信",
        text="28535195补20停车费",
    )
    assert clues_c.explicit_mch_id == "71901"
    res_c = resolver_aliased.disambiguate(clues_c, cands_both_online, query_used="71901")
    assert res_c.status == "matched"
    assert res_c.selected is not None and res_c.selected.mch_id == "71901"


def test_screenshot2_and_3_nickname_vs_body_store_extraction() -> None:
    resolver = StoreResolver()

    # Screenshot 1b: BE电竞吉祥店小客服 @微信
    c_jx = resolver.resolve_clues(
        session_name="【VIP】【深圳BE电竞】售后群",
        sender_name="BE电竞吉祥店小客服 @微信",
        text="28985883补10网费 机器故障",
    )
    assert c_jx.branch_source == "nickname"
    assert c_jx.branch_core == "吉祥"
    assert c_jx.search_queries[0] == "BE电竞 吉祥"

    # Screenshot 2: 岭悦荟店 陈灵儿 @微信 (no brand in nickname, brand in group title)
    c_lyh = resolver.resolve_clues(
        session_name="【VIP】【深圳星美电竞】售后群",
        sender_name="岭悦荟店 陈灵儿 @微信",
        text="25688959，25688962，25688961，25688963各补17电脑重启",
    )
    assert c_lyh.brand == "星美电竞"
    assert c_lyh.branch_source == "nickname"
    assert c_lyh.branch_clean == "岭悦荟"
    assert c_lyh.search_queries[0] == "星美电竞 岭悦荟"

    # Screenshot 3: 活着太饿了 @微信 (no store in nickname, store stuck after 临时会员 in body)
    c_ys = resolver.resolve_clues(
        session_name="【重要客户】【绵阳半糖电竞】售后群",
        sender_name="活着太饿了 @微信",
        text="28555606 改一下临时会员螠蛇店",
    )
    assert c_ys.brand == "半糖电竞"
    assert c_ys.city == "绵阳"
    assert c_ys.branch_source == "text"
    assert c_ys.branch_raw == "螠蛇店"
    assert c_ys.branch_core == "螠蛇"
    assert c_ys.search_queries[0] == "半糖电竞 螠蛇"


def test_screenshot5_and_6_single_store_without_nickname_remarks() -> None:
    resolver = StoreResolver()
    clues = resolver.resolve_clues(
        session_name="【VIP】[银杏Plus]双子星电竞",
        sender_name="小u郁 @微信",
        text="出红奖励20",
    )
    assert clues.brand == "双子星电竞"
    assert clues.branch_source == "group"
    assert clues.search_queries == ["双子星电竞"]

    res = resolver.disambiguate(
        clues,
        [StoreCandidate(row_index=0, server_id="49742", mch_id="71356", name="双子星电竞", city="", is_online=True)],
        query_used="双子星电竞",
    )
    assert res.status == "matched"
    assert res.selected is not None and res.selected.mch_id == "71356"

    # Whole single-store group alias binding with empty match_keywords
    resolver_whole = StoreResolver(
        StoreAliasesSettings(
            aliases=[
                StoreAliasConfig(
                    name="双子星电竞单店直绑",
                    enabled=True,
                    match_group="双子星电竞",
                    match_keywords=[],
                    server_id="49742",
                    mch_id="71356",
                    store_name="双子星电竞",
                )
            ]
        )
    )
    clues_w = resolver_whole.resolve_clues(
        session_name="【VIP】[银杏Plus]双子星电竞",
        sender_name="我肚子不饿 @微信",
        text="出红奖励20",
    )
    assert clues_w.branch_source == "alias"
    assert clues_w.explicit_mch_id == "71356"


def test_progressive_playwright_cascade_and_wecom_ocr_nickname(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    settings = load_settings(tmp_path)
    reg = register_yaml_flows(ActionRegistry(), settings.action_flows)
    spec = reg.get("yinxing_netfee_adjust")
    assert spec is not None and spec.handler is not None

    # Simulate: "BE电竞 南岭汇佳" returns 0 rows -> auto-falls back to "BE电竞 南岭" -> picks row 1 (71901 online)!
    page = _FakeYinxingPage(
        "✅ 会员[28535195] [20元]：赠送成功!",
        store_rows_by_query={
            "BE电竞 南岭汇佳": [],
            "BE电竞 南岭": [
                {"row_index": 0, "is_online": False, "server_id": "36294", "mch_id": "57548", "name": "BE电竞南岭店", "city": "深圳"},
                {"row_index": 1, "is_online": True, "server_id": "36294", "mch_id": "71901", "name": "BE电竞南岭店", "city": "深圳"},
                {"row_index": 2, "is_online": True, "server_id": "36294", "mch_id": "70294", "name": "轻酷电竞南岭店", "city": "深圳"},
            ],
        },
    )
    clues = StoreResolver(settings.store_aliases).resolve_clues(
        session_name="【VIP】【深圳BE电竞】售后群",
        sender_name="BE电竞（南岭汇佳店）客服 @微信",
        text="28535195补20停车费",
    )
    ctx = ActionExecutionContext(page, settings, "【VIP】【深圳BE电竞】售后群", False, tmp_path / "shots")
    res = spec.handler(
        {
            "store_keyword": clues.search_queries[0],
            "uid": "28535195",
            "money": "20",
            "remark": "停车费",
            "_store_clues": clues.model_dump(),
        },
        ctx,
    )
    assert res.success is True
    assert ("click", '#ncj-store-table tbody tr[data-idx="1"]') in page.events
    assert "BE电竞南岭店(71901)" in res.summary

    # Verify WeCom OCR extracts real group sender nickname above message bubble
    store = StateStore(tmp_path / "ocr.db")
    listener = WeComListener(settings, store)
    ocr_lines = [
        OCRLine(text="1:51", score=0.99, box=[[450, 50], [500, 50], [500, 70], [450, 70]]),
        OCRLine(text="BE电竞（南岭汇佳店）客服 @微信", score=0.97, box=[[40, 90], [320, 90], [320, 115], [40, 115]]),
        OCRLine(text="28535195补20停车费", score=0.98, box=[[40, 125], [260, 125], [260, 155], [40, 155]]),
    ]
    msg = listener.build_message_from_ocr_lines(
        ocr_lines,
        area_width=1000.0,
        session_name="【VIP】【深圳BE电竞】售后群",
        session_type=SessionType.GROUP,
    )
    assert msg is not None
    assert msg.sender_name == "BE电竞（南岭汇佳店）客服 @微信"
    assert msg.text == "28535195补20停车费"
    store.close()


def test_simulator_api_all_real_screenshots_and_staff_filter(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    client = TestClient(create_app(project_root=tmp_path))

    # 1) Screenshot 1: staff notice ignored cleanly
    r_staff = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】【深圳BE电竞】售后群",
            "session_type": "group",
            "sender_name": "TM玩吧-张珂",
            "text": "尊敬的业主/小伙伴，晚上好！我们即将下班...",
            "mode": "offline_rule_test",
        },
    )
    assert r_staff.json()["outcome"]["status"] == "ignored"
    assert r_staff.json()["outcome"]["provider_used"] == "prefilter"

    # 2) Screenshot 2: batch 4 UIDs + 岭悦荟店 from nickname
    r_batch = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】【深圳星美电竞】售后群",
            "session_type": "group",
            "sender_name": "岭悦荟店 陈灵儿 @微信",
            "text": "25688959，25688962，25688961，25688963各补17电脑重启",
            "mode": "offline_rule_test",
        },
    )
    out_batch = r_batch.json()["outcome"]
    assert out_batch["status"] == "shadow_ready"
    assert out_batch["decision"]["fields"]["uid"] == "25688959,25688962,25688961,25688963"
    assert out_batch["decision"]["fields"]["money"] == "17"
    # Bound chain catalog resolves via active migrated server 36047 -> exact mch_id 59155 (星美电竞（岭悦荟店）)!
    assert out_batch["decision"]["fields"]["matched_mch_id"] == "59155"
    assert out_batch["decision"]["fields"]["matched_server_id"] == "36047"
    assert out_batch["decision"]["fields"]["store_keyword"] == "59155"

    # 3) Screenshot 3: 活着太饿了 + 正文螠蛇店 + 临时会员
    r_lvl = client.post(
        "/api/simulate",
        json={
            "session_name": "【重要客户】【绵阳半糖电竞】售后群",
            "session_type": "group",
            "sender_name": "活着太饿了 @微信",
            "text": "28555606 改一下临时会员螠蛇店",
            "mode": "offline_rule_test",
        },
    )
    out_lvl = r_lvl.json()["outcome"]
    assert out_lvl["status"] == "shadow_ready"
    assert out_lvl["decision"]["intent"] == "yinxing_update_level"
    assert out_lvl["decision"]["fields"]["target_level"] == "临时会员"
    # Bound chain_bantang_mianyang resolves '螠蛇店' directly to real store '半糖电竞蝰蛇店' (mch_id 67779)!
    assert out_lvl["decision"]["fields"]["store_keyword"] == "67779"
    assert out_lvl["decision"]["fields"]["matched_mch_id"] == "67779"

    # 4) Screenshot 5: single store without nickname + reward top-up (missing UID asks customer; with UID executes!)
    r_single_no_uid = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】[银杏Plus]双子星电竞",
            "session_type": "group",
            "sender_name": "我肚子不饿 @微信",
            "text": "出红奖励20",
            "mode": "offline_rule_test",
        },
    )
    assert "8位会员ID" in (r_single_no_uid.json()["outcome"]["reply_text"] or "")

    r_single_ok = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】[银杏Plus]双子星电竞",
            "session_type": "group",
            "sender_name": "小u郁 @微信",
            "text": "29740932 出红奖励20",
            "mode": "offline_rule_test",
        },
    )
    out_single = r_single_ok.json()["outcome"]
    assert out_single["status"] == "shadow_ready"
    assert out_single["decision"]["fields"]["matched_mch_id"] == "71356"
    assert out_single["decision"]["fields"]["matched_store_name"] == "双子星电竞"
    assert out_single["decision"]["fields"]["money"] == "20"
    assert out_single["decision"]["fields"]["remark"] == "出红奖励"


def test_23_real_group_edge_cases_provinces_short_brand_alliance_and_deprecated_stores() -> None:
    resolver = StoreResolver()

    # 1) Province prefix + bracketed suffix + county prefix + partner prefix
    assert parse_group_title("【VIP】【江西怒喵电竞】售后群") == ("江西", "怒喵电竞")
    assert parse_group_title("【VIP】【新疆趣丸电竞】售后群") == ("新疆", "趣丸电竞")
    assert parse_group_title("【重要客户】【东莞首漫电竞售后群】") == ("东莞", "首漫电竞")
    assert parse_group_title("【重要客户】【淮滨暴风电竞】售后群") == ("淮滨", "暴风电竞")
    assert parse_group_title("超顽【乐平战地网咖】售后群") == ("乐平", "战地网咖")
    assert parse_group_title("【重要客户】芸鹿【天空电竞】售后群") == ("", "天空电竞")

    # 2) Short-brand prefix stripping: '潮缇胜和店-成心怡' -> branch '胜和', NOT '潮缇'!
    c_ct = resolver.resolve_clues(
        session_name="【重要客户】【东莞潮缇电竞】售后群",
        sender_name="潮缇胜和店-成心怡",
        text="@向航 你好 25311022补发一下三角洲20",
    )
    assert c_ct.branch_clean == "胜和"
    assert c_ct.search_queries[0] == "潮缇电竞 胜和"

    # 3) Safe tail stripping: '缘分店' -> '缘分' (never mutilates '分店' into single char '缘')
    c_yf = resolver.resolve_clues(
        session_name="【重要客户】【惠州艺启电竞】银杏售后群",
        sender_name="缘分店 小彤",
        text="谢谢",
    )
    assert c_yf.branch_clean == "缘分"
    assert c_yf.search_queries[0] == "艺启电竞 缘分"

    # 4) 3-char homophone typo tolerance in search chain: '金沙洲店' -> adds '绿道电竞 金沙' for DB '金沙州店'
    c_ld = resolver.resolve_clues(
        session_name="【VIP】佛山【绿道电竞】售后群",
        sender_name="金沙洲店",
        text="25570505补25网费",
    )
    assert c_ld.city == "佛山" and c_ld.brand == "绿道电竞"
    assert "绿道电竞 金沙" in c_ld.search_queries

    # 5) Alliance sub-brand + cross-city nickname override
    c_qw = resolver.resolve_clues(
        session_name="【VIP】【深圳轻网联盟】售后群",
        sender_name="酷玩电竞（富民店）-24H值班",
        text="27760624补发15网费",
    )
    assert c_qw.sub_brand == "酷玩电竞"
    assert c_qw.search_queries[0] == "酷玩电竞 富民"

    c_km = resolver.resolve_clues(
        session_name="【重要客户】【汕头酷猫联盟】售后群",
        sender_name="深圳坪洲店_前台",
        text="坪洲店 客户ID：29321409 10网费",
    )
    assert c_km.city == "深圳"
    assert "酷猫 坪洲" in c_km.search_queries

    # 6) Non-'店' member venue inside alliance/chain nickname ('网翼网咖王珂19556416941')
    c_wy = resolver.resolve_clues(
        session_name="【重要客户】【广州奇聚恒泰电竞】售后群",
        sender_name="网翼网咖王珂19556416941",
        text="25571071补16元网费备注打车报销",
    )
    assert c_wy.sub_brand == "网翼网咖"
    assert c_wy.search_queries[0] == "广州 网翼网咖"

    # 7) Deprecated ('禁止使用') and empty-server ('') record filtering
    c_zd = resolver.resolve_clues(
        session_name="超顽【乐平战地网咖】售后群",
        sender_name="战地网咖.:",
        text="赠送10元网费",
    )
    r_zd = resolver.disambiguate(
        c_zd,
        [
            StoreCandidate(row_index=0, server_id="63264", mch_id="62106", name="乐平战地网咖（禁止使用）", city="江西 景德镇 乐平"),
            StoreCandidate(row_index=1, server_id="63264", mch_id="65778", name="乐平市战地网咖", city="江西 景德镇 乐平"),
        ],
        query_used="乐平 战地网咖",
    )
    assert r_zd.status == "matched" and r_zd.selected is not None and r_zd.selected.mch_id == "65778"

    c_tk = resolver.resolve_clues(
        session_name="【重要客户】芸鹿【天空电竞】售后群",
        sender_name="贺飞13732929191",
        text="询问功能",
    )
    r_tk = resolver.disambiguate(
        c_tk,
        [
            StoreCandidate(row_index=0, server_id="", mch_id="69123", name="天空电竞", city="江苏 南通 海门"),
            StoreCandidate(row_index=1, server_id="49551", mch_id="71413", name="天空电竞", city="江西 南昌 东湖"),
        ],
        query_used="天空电竞",
    )
    assert r_tk.status == "matched" and r_tk.selected is not None and r_tk.selected.mch_id == "71413"

    # 8) Bot '小助手' is ignored by default
    assert resolver.is_ignored_sender("小助手") is True
