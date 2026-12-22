"""Tests for automatic Yinxing store catalog discovery, enrichment, runtime auto-bind & API."""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.brain.store_catalog import CatalogStore, ChainCatalog, StoreCatalogSettings
from src.brain.store_resolver import StoreResolver
from src.config import load_settings, save_store_catalog_yaml
from src.ops.catalog_sync import (
    auto_bind_group_from_cache,
    discover_chain_for_group,
    enrich_existing_chain,
    match_master_stores_for_brand,
    save_cached_master_stores,
    sync_catalog_with_yinxing,
)
from src.web_ui.server import create_app


def _sample_master_stores() -> list[CatalogStore]:
    return [
        # Qingdao vs Yangjiang generic brand collision
        CatalogStore(server_id="31816", mch_id="69291", name="绿洲电竞酒店", city="山东 青岛市"),
        CatalogStore(server_id="49742", mch_id="67219", name="绿洲电竞", city="广东 阳江市"),
        # Multi-city same-province chain on dedicated server 59966
        CatalogStore(server_id="59966", mch_id="68144", name="G-PARK电竞公园(中贸广场店)", city="陕西 西安市"),
        CatalogStore(server_id="59966", mch_id="68200", name="G-PARK电竞公园(宝鸡吾悦店)", city="陕西 宝鸡市"),
        CatalogStore(server_id="59966", mch_id="68201", name="G-PARK电竞公园(渭南万达店)", city="陕西 渭南市"),
        # Xi'an Ji Dianjing (migrated server 24819) vs unrelated Shandong store
        CatalogStore(server_id="24819", mch_id="73887", name="EXTREME?极电竞", city="陕西 西安市"),
        CatalogStore(server_id="31816", mch_id="69292", name="青岛极电竞馆", city="山东 青岛市"),
        # Alliance sub-brand new branch + unrelated Shenzhen store
        CatalogStore(server_id="73703", mch_id="74519", name="云小样电竞(东湖店)", city="广东 深圳市"),
        CatalogStore(server_id="73703", mch_id="74520", name="云小样电竞(西丽新店)", city="广东 深圳市"),
        CatalogStore(server_id="73703", mch_id="74999", name="云小样电竞(已停用老店)", city="广东 深圳市"),
        CatalogStore(server_id="73703", mch_id="75001", name="完全无关品牌电竞馆", city="广东 深圳市"),
    ]


def test_match_master_stores_cross_province_and_regional_chain():
    master = _sample_master_stores()

    # Qingdao 绿洲电竞 must NOT pull Yangjiang 绿洲电竞
    qd = match_master_stores_for_brand(master, brand="绿洲电竞", city="青岛")
    assert [(s.server_id, s.mch_id) for s in qd] == [("31816", "69291")]

    # Xi'an G-Park on dedicated Shaanxi server 59966 keeps Xi'an + Baoji + Weinan branches
    gp = match_master_stores_for_brand(master, brand="G-Park电竞公园", city="西安")
    assert {s.mch_id for s in gp} == {"68144", "68200", "68201"}

    # Xi'an 极电竞 must NOT pull Qingdao 极电竞
    ji = match_master_stores_for_brand(master, brand="极电竞", city="西安")
    assert [(s.server_id, s.mch_id) for s in ji] == [("24819", "73887")]


def test_enrich_existing_chain_normal_and_alliance():
    master = _sample_master_stores()

    # Normal chain keeps existing aliases/enabled and appends newly migrated store
    ji_chain = ChainCatalog(
        id="chain_ji_xian",
        name="西安极电竞",
        brand="极电竞",
        city="西安",
        group_patterns=["极电竞"],
        stores=[
            CatalogStore(
                server_id="31816",
                mch_id="68500",
                name="极电竞老服店",
                city="西安",
                aliases=["老极电竞"],
                enabled=False,
            )
        ],
    )
    added = enrich_existing_chain(ji_chain, master)
    assert added == 1
    assert ji_chain.stores[0].enabled is False
    assert ji_chain.stores[0].aliases == ["老极电竞"]
    assert any(s.server_id == "24819" and s.mch_id == "73887" for s in ji_chain.stores)

    # Alliance chain enriches member sub-brand 云小样电竞, skips deprecated, never adds unrelated brand
    alliance = ChainCatalog(
        id="chain_qingwang_shenzhen",
        name="深圳轻网联盟",
        brand="轻网联盟",
        city="深圳",
        group_patterns=["轻网联盟"],
        stores=[
            CatalogStore(server_id="73703", mch_id="74519", name="云小样电竞(东湖店)", city="广东 深圳市"),
        ],
    )
    added_al = enrich_existing_chain(alliance, master)
    assert added_al == 1
    mids = {s.mch_id for s in alliance.stores}
    assert mids == {"74519", "74520"}
    assert "74999" not in mids  # deprecated skipped
    assert "75001" not in mids  # unrelated brand skipped


def _make_temp_project(tmp_path: Path) -> Path:
    src_root = Path(__file__).resolve().parent.parent
    dst = tmp_path / "proj"
    (dst / "config").mkdir(parents=True, exist_ok=True)
    for name in ("settings.yaml", "replies.yaml", "action_flows.yaml", "uia_selectors.yaml", "store_aliases.yaml"):
        if (src_root / "config" / name).exists():
            shutil.copy2(src_root / "config" / name, dst / "config" / name)
    save_store_catalog_yaml(dst, StoreCatalogSettings(chains=[]))
    return dst


def test_runtime_auto_bind_from_cache_and_immediate_resolve(tmp_path: Path):
    proj = _make_temp_project(tmp_path)
    save_cached_master_stores(proj, _sample_master_stores())

    settings = load_settings(proj)
    assert len(settings.store_catalog.chains) == 0

    group = "【VIP】西安【G-Park电竞公园】售后群"
    with patch("src.ops.catalog_sync.probe_stores_online_fast", return_value={"59966:68144": True}):
        new_ch = auto_bind_group_from_cache(settings, group)

    assert new_ch is not None
    assert len(new_ch.stores) == 3

    # StoreResolver immediately resolves branch to exact mch_id using the newly auto-bound chain!
    resolver = StoreResolver(settings.store_aliases, settings.store_catalog)
    clues = resolver.resolve_clues(
        session_name=group,
        sender_name="中贸店-谢小波",
        text="26001386补20网费",
    )
    assert clues.explicit_mch_id == "68144"
    assert clues.explicit_server_id == "59966"

    # Persisted to config/store_catalog.yaml as well
    reloaded = load_settings(proj)
    assert len(reloaded.store_catalog.chains) == 1


def test_full_auto_sync_and_api_endpoints(tmp_path: Path):
    proj = _make_temp_project(tmp_path)
    master = _sample_master_stores()
    online_map = {
        "31816:69291": True,
        "59966:68144": True,
        "59966:68200": True,
        "59966:68201": False,
    }

    def _fake_probe(_settings, stores):
        for s in stores:
            k = f"{s.server_id}:{s.mch_id}"
            if k in online_map:
                s.is_online = online_map[k]
        return online_map

    app = create_app(proj)
    client = TestClient(app)

    with (
        patch("src.ops.catalog_sync.fetch_yinxing_master_and_online", return_value=(master, {}, "")),
        patch("src.ops.catalog_sync.probe_stores_online_fast", side_effect=_fake_probe),
    ):
        resp = client.post(
            "/api/store-catalog/auto-sync",
            json={
                "extra_groups": [
                    "【VIP】矩阵Plus【青岛绿洲电竞】售后群",
                    "【VIP】西安【G-Park电竞公园】售后群",
                ],
                "add_to_whitelist": True,
                "refresh_existing_chains": True,
                "probe_online": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["added_chain_count"] >= 2
        assert body["online_store_count"] >= 3
        assert body["offline_store_count"] >= 1

        st_resp = client.get("/api/store-catalog/sync-status")
        assert st_resp.status_code == 200
        st_body = st_resp.json()
        assert st_body["chain_count"] >= 2
        assert st_body["online_store_count"] >= 3
        assert st_body["auto_sync_enabled"] is True
        assert st_body["auto_bind_new_groups"] is True


def test_wecom_scroll_scan_filter_roi_dedup_and_bottom_stop(tmp_path: Path):
    import numpy as np

    from src.listener.wecom_uia import (
        SessionRowPreview,
        WeComListener,
        WindowRect,
        is_valid_scanned_session_title,
        normalize_scroll_roi,
    )
    from src.storage.db import StateStore

    # Title filtering rejects timestamps, announcements, clipped previews, system rows
    assert is_valid_scanned_session_title("【VIP】西安【G-Park电竞公园】售后群") is True
    assert is_valid_scanned_session_title("【VIP】战龙电竞嘿牛问题处理") is True
    assert is_valid_scanned_session_title("8.45") is False
    assert is_valid_scanned_session_title("许太仁：好了") is False
    assert is_valid_scanned_session_title("【群公告】TM玩吧-赵淇：尊敬的业主小伙伴，早上好！") is False
    assert is_valid_scanned_session_title("【有人@我】101电竞店长-焦学：0k可以了") is False
    assert is_valid_scanned_session_title("文件传输助手") is False
    assert is_valid_scanned_session_title("[图片]") is False

    # ROI normalization clamps & rejects degenerate boxes
    assert normalize_scroll_roi([0.4, 0.9, 0.05, 0.15]) == [0.05, 0.15, 0.4, 0.9]
    assert normalize_scroll_roi([0.1, 0.1, 0.11, 0.11]) is None

    proj = _make_temp_project(tmp_path)
    settings = load_settings(proj)
    store = StateStore(":memory:")
    listener = WeComListener(settings, store)

    # Simulate 4 captures across scrolling:
    # - page 0 has clipped preview + BE + 新疆常青 + 一店
    # - page 1 has 二店 (1-char branch diff MUST NOT be dropped!) + 合肥红猪 + 甘肃九号
    # - page 2 -> page 3 -> page 4 hit bottom
    pages_rows = [
        [
            SessionRowPreview("许太仁：好了", "", "", False, 10.0),
            SessionRowPreview("【VIP】【深圳BE电竞】售后群", "", "", False, 50.0),
            SessionRowPreview("【VIP】【深圳星美电竞一店】售后群", "", "", False, 90.0),
        ],
        [
            SessionRowPreview("【VIP】【深圳星美电竞二店】售后群", "", "", False, 10.0),  # 1-char branch diff MUST be kept!
            SessionRowPreview("【VIP】【合肥红猪网咖】售后群", "", "", False, 50.0),
            SessionRowPreview("【VIP】【甘肃九号电竞】售后群", "", "", False, 90.0),
        ],
        [
            SessionRowPreview("【VIP】【合肥红猪网咖】售后群", "", "", False, 50.0),
            SessionRowPreview("【VIP】【甘肃九号电竞】售后群", "", "", False, 90.0),
        ],
        [
            SessionRowPreview("【VIP】【合肥红猪网咖】售后群", "", "", False, 50.0),
            SessionRowPreview("【VIP】【甘肃九号电竞】售后群", "", "", False, 90.0),
        ],
    ]
    call_idx = {"n": 0}
    wheel_calls: list[tuple[int, int, int, int]] = []
    fake_frame = np.zeros((400, 600, 3), dtype=np.uint8)

    def _fake_parse(*_args, **_kwargs):
        i = min(call_idx["n"], len(pages_rows) - 1)
        call_idx["n"] += 1
        return pages_rows[i]

    def _fake_wheel(hwnd: int, sx: int, sy: int, *, notches: int) -> None:
        wheel_calls.append((hwnd, sx, sy, notches))

    rect = WindowRect(left=100, top=200, right=1100, bottom=1000, hwnd=9999)
    with (
        patch.object(listener, "find_window", return_value=(9999, rect)),
        patch.object(listener, "capture_window_bgr", return_value=fake_frame),
        patch.object(listener.inspector, "read_text_lines", return_value=[]),
        patch.object(listener, "parse_session_list_rows", side_effect=_fake_parse),
        patch.object(listener, "_post_wheel_scroll", side_effect=_fake_wheel),
    ):
        res = listener.scan_session_list_with_scroll(
            scroll_pages=10,
            scroll_roi=[0.10, 0.20, 0.40, 0.90],
            notches_per_page=10,
            step_delay_seconds=0.01,
            return_to_start=True,
        )

    assert res["ok"] is True
    assert res["reached_bottom"] is True
    assert res["pages_scanned"] == 5
    assert res["scroll_steps"] == 4
    assert res["roi_used"] == [0.1, 0.2, 0.4, 0.9]
    assert res["titles"] == [
        "【VIP】【深圳BE电竞】售后群",
        "【VIP】【深圳星美电竞一店】售后群",
        "【VIP】【深圳星美电竞二店】售后群",
        "【VIP】【合肥红猪网咖】售后群",
        "【VIP】【甘肃九号电竞】售后群",
    ]
    # Scroll center = (100 + 1000*0.25, 200 + 800*0.55) = (350, 640); 4 down (-10) + 1 inverse return (+40)
    assert wheel_calls == [
        (9999, 350, 640, -10),
        (9999, 350, 640, -10),
        (9999, 350, 640, -10),
        (9999, 350, 640, -10),
        (9999, 350, 640, 40),
    ]
    store.close()


def test_parse_session_list_clipped_preview_never_swallows_next_store_group():
    from src.listener.ocr import OCRLine
    from src.listener.wecom_uia import WeComListener

    # Top-edge clipped preview line sits 22px above a single-store group without 【VIP】/售后群
    lines = [
        OCRLine(text="许太仁：好了", score=0.98, box=[[80, 4], [200, 4], [200, 18], [80, 18]]),
        OCRLine(text="双子星电竞", score=0.99, box=[[80, 26], [220, 26], [220, 42], [80, 42]]),
        OCRLine(text="小u郁: 出红奖励20", score=0.97, box=[[80, 48], [260, 48], [260, 62], [80, 62]]),
    ]
    rows = WeComListener.parse_session_list_rows(lines, area_width=400.0, red_dots=[])
    titles = [r.session_name for r in rows]
    assert "双子星电竞" in titles


def test_synced_groups_and_manual_scan_api_lifecycle(tmp_path: Path):
    import time as _time

    from src.listener.wecom_uia import WeComListener

    proj = _make_temp_project(tmp_path)
    save_cached_master_stores(proj, _sample_master_stores())
    app = create_app(proj)
    client = TestClient(app)

    # 1) Synced groups endpoint returns exact whitelist + chain bindings cleanly
    sg = client.get("/api/store-catalog/synced-groups")
    assert sg.status_code == 200
    sg_body = sg.json()
    assert sg_body["ok"] is True
    assert sg_body["exact_whitelist_count"] >= 1
    assert isinstance(sg_body["items"], list)

    # 2) Manual scroll scan start -> status -> stop accumulates groups across frames!
    frames = [
        {"ok": True, "titles": ["【VIP】【深圳星美电竞一店】售后群"], "roi_used": [0.05, 0.11, 0.43, 0.99]},
        {
            "ok": True,
            "titles": ["【VIP】【深圳星美电竞一店】售后群", "【VIP】【深圳星美电竞二店】售后群", "【VIP】矩阵Plus【青岛绿洲电竞】售后群"],
            "roi_used": [0.05, 0.11, 0.43, 0.99],
        },
    ]
    idx = {"n": 0}

    def _fake_single_frame(self, **_kwargs):
        i = min(idx["n"], len(frames) - 1)
        idx["n"] += 1
        return frames[i]

    with patch.object(WeComListener, "scan_single_frame_titles", _fake_single_frame):
        r_start = client.post("/api/store-catalog/manual-scan/start", json={"max_duration_seconds": 30})
        assert r_start.status_code == 200
        assert r_start.json()["ok"] is True
        assert r_start.json()["active"] is True

        _time.sleep(0.45)
        r_stat = client.get("/api/store-catalog/manual-scan/status")
        assert r_stat.status_code == 200
        assert r_stat.json()["count"] >= 3

        r_stop = client.post("/api/store-catalog/manual-scan/stop")
        assert r_stop.status_code == 200
        stop_body = r_stop.json()
        assert stop_body["ok"] is True
        assert stop_body["active"] is False
        assert stop_body["manual_mode"] is True
        names = [g["session_name"] for g in stop_body["groups"]]
        assert "【VIP】【深圳星美电竞一店】售后群" in names
        assert "【VIP】【深圳星美电竞二店】售后群" in names
        assert "【VIP】矩阵Plus【青岛绿洲电竞】售后群" in names


def test_multi_group_efficiency_fast_rule_prefilter_and_pixel_diff(tmp_path: Path):
    import numpy as np

    from src.brain.classifier import MessageClassifier
    from src.brain.models import CarrierType, IncomingMessage, MessageCategory, SessionType
    from src.brain.providers import LLMRouter
    from src.listener.wecom_uia import WeComListener, normalize_ocr_session_name
    from src.web_actions.flow_runner import register_yaml_flows
    from src.web_actions.registry import ActionRegistry

    proj = _make_temp_project(tmp_path)
    settings = load_settings(proj)
    reg = register_yaml_flows(ActionRegistry(), settings.action_flows)
    action_specs = reg.list_specs()

    class _FailIfCalledRouter(LLMRouter):
        def complete(self, request):  # type: ignore[override]
            raise AssertionError("Slow 7B LLM should NOT be called for fast_rule / prefilter cases!")

    clf = MessageClassifier(
        llm_router=_FailIfCalledRouter(settings.llm, providers=[]),
        llm_config=settings.llm,
        group_policy=settings.group_policy,
        ignore_sender_patterns=settings.store_aliases.ignore_sender_patterns,
        colleague_duty=settings.store_aliases.colleague_duty,
    )

    def _msg(txt: str, sender: str = "万达店-前台") -> IncomingMessage:
        return IncomingMessage(
            session_name="【VIP】【深圳星美电竞】售后群",
            session_type=SessionType.GROUP,
            sender_name=sender,
            carrier_type=CarrierType.TEXT,
            text=txt,
        )

    # 1) 0ms fast_rule bypasses slow 7B GPU on unambiguous structured orders!
    d1, p1 = clf.classify(_msg("26001386补20网费"), available_actions=action_specs)
    assert p1 == "fast_rule" and d1.intent == "yinxing_netfee_adjust" and d1.fields["money"] == "20"

    d2, p2 = clf.classify(_msg("25864052核销两张50券补100"), available_actions=action_specs)
    assert p2 == "fast_rule" and d2.intent == "yinxing_cancel_coupon+yinxing_netfee_adjust"

    d3, p3 = clf.classify(_msg("26001386重置一下请客"), available_actions=action_specs)
    assert p3 == "fast_rule" and d3.intent == "yinxing_clear_treat"

    # 2) 0ms prefilter handles real 62-group noise without touching 7B GPU!
    for ign_txt in ("图片】\n[图片]", "好的麻烦了", "谢谢[抱拳]", "四季蒲公英电竞的凤八店-孟凡泽睿邀请入了外部群聊"):
        di, pi = clf.classify(_msg(ign_txt), available_actions=action_specs)
        assert pi == "prefilter" and di.message_category == MessageCategory.IGNORE, ign_txt

    for esc_txt in ("@TM玩吧-季博文同意一下", "下单烤肠没有提成，烤肠帮忙加一下提成1块", "你好这个券用不了", "这个咋弄呢", "矿山路店"):
        de, pe = clf.classify(_msg(esc_txt), available_actions=action_specs)
        assert pe == "prefilter" and de.message_category == MessageCategory.NEED_HUMAN, esc_txt

    # 3) Missing closing bracket before 售后群 repaired cleanly
    assert normalize_ocr_session_name("【VIP】【深圳圳天电竞 售后群") == "【VIP】【深圳圳天电竞】售后群"
    assert normalize_ocr_session_name("【西安四季蒲公英 售后群") == "【西安四季蒲公英】售后群"

    # 4) Pixel-diff incremental OCR cache skips unchanged frames and detects modified frames
    frame_a = np.full((200, 300, 3), 240, dtype=np.uint8)
    changed1, thumb1 = WeComListener._region_changed(None, frame_a)
    assert changed1 is True
    changed2, thumb2 = WeComListener._region_changed(thumb1, frame_a.copy())
    assert changed2 is False
    frame_b = frame_a.copy()
    frame_b[40:120, 40:200] = 30
    changed3, _ = WeComListener._region_changed(thumb2, frame_b)
    assert changed3 is True



