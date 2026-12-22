"""Tests for Shadow Live Feed quick filters, batch operations, and safe scoped clearing."""

from __future__ import annotations

import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from src.config import load_settings
from src.storage.db import StateStore
from src.web_ui.server import create_app


def _setup_test_project(tmp_path: Path) -> tuple[Path, StateStore]:
    src_root = Path(__file__).resolve().parent.parent
    dst = tmp_path / "proj"
    (dst / "config").mkdir(parents=True, exist_ok=True)
    for name in ("settings.yaml", "replies.yaml", "action_flows.yaml", "uia_selectors.yaml", "store_aliases.yaml", "store_catalog.yaml"):
        if (src_root / "config" / name).exists():
            shutil.copy2(src_root / "config" / name, dst / "config" / name)

    settings = load_settings(dst)
    store = StateStore(dst / settings.app.db_path)

    # Seed 1 learned memory to prove clear/delete NEVER erases memories!
    store.upsert_memory(
        memory_type="sender_store",
        scope_group="【VIP】【深圳星美电竞】售后群",
        sender_name="岭悦",
        server_id="36047",
        mch_id="54779",
        store_name="星美电竞(永旺店)",
        note="preserve-me",
    )

    # Record 1: dry_run_brake awaiting confirm (fast_rule)
    store.record_message(
        msg_hash="h_brake",
        session_name="【VIP】深圳【轻酷电竞】售后群",
        session_type="group",
        sender_name="轻酷南头店",
        carrier_type="text",
        content_preview="28868482 补20网费",
        msg_time="23:07",
        status="need_human",
    )
    store.update_status("h_brake", "need_human", intent="yinxing_netfee_adjust", confidence=0.95)
    store.add_audit_log(
        "h_brake",
        "brain_processed",
        {
            "status": "need_human",
            "provider_used": "fast_rule",
            "decision": {"message_category": "actionable", "intent": "yinxing_netfee_adjust", "fields": {"uid": "28868482", "money": "20"}},
            "action_result": {"success": True, "dry_run": True, "action_name": "yinxing_netfee_adjust", "summary": "提交前刹车", "data": {}},
            "reason": "高风险写操作已执行到提交前一步（dry_run_writes=true）",
        },
    )
    store.enqueue_human(
        msg_hash="h_brake",
        session_name="【VIP】深圳【轻酷电竞】售后群",
        reason="dry_run_writes=true",
        context={
            "sender_name": "轻酷南头店",
            "text": "28868482 补20网费",
            "action_result": {"dry_run": True},
        },
    )

    # Record 2: store_ambiguous
    store.record_message(
        msg_hash="h_ambig",
        session_name="【VIP】【深圳圳天电竞】售后群",
        session_type="group",
        sender_name="蛇口店客服",
        carrier_type="text",
        content_preview="28930450 核销一张饮品券",
        msg_time="23:10",
        status="need_human",
    )
    store.update_status("h_ambig", "need_human", intent="yinxing_cancel_coupon", confidence=0.9)
    store.add_audit_log(
        "h_ambig",
        "brain_processed",
        {
            "status": "need_human",
            "provider_used": "local-lmstudio",
            "decision": {"message_category": "actionable", "intent": "yinxing_cancel_coupon", "fields": {"uid": "28930450"}},
            "reason": "连锁门店清单匹配存在歧义，已拦截转人工",
        },
    )
    store.enqueue_human(
        msg_hash="h_ambig",
        session_name="【VIP】【深圳圳天电竞】售后群",
        reason="门店歧义",
        context={"sender_name": "蛇口店客服", "text": "28930450 核销一张饮品券"},
    )

    # Record 3: LLM offline error
    store.record_message(
        msg_hash="h_offline",
        session_name="【VIP】【深圳星美电竞】售后群",
        session_type="group",
        sender_name="万达店",
        carrier_type="text",
        content_preview="这个咋弄",
        msg_time="23:01",
        status="need_human",
    )
    store.add_audit_log(
        "h_offline",
        "brain_processed",
        {
            "status": "need_human",
            "provider_used": None,
            "reason": "大模型调用全部失败: local-lmstudio network error: [WinError 10061] 由于目标计算机积极拒绝",
        },
    )
    store.enqueue_human(
        msg_hash="h_offline",
        session_name="【VIP】【深圳星美电竞】售后群",
        reason="WinError 10061",
        context={"sender_name": "万达店", "text": "这个咋弄"},
    )

    # Record 4: ignored message
    store.record_message(
        msg_hash="h_ign",
        session_name="【VIP】【深圳星美电竞】售后群",
        session_type="group",
        sender_name="许太仁",
        carrier_type="text",
        content_preview="好了",
        msg_time="23:12",
        status="ignored",
    )
    return dst, store


def test_shadow_quick_filters_batch_and_clear(tmp_path: Path):
    proj, store = _setup_test_project(tmp_path)
    store.close()

    app = create_app(proj)
    client = TestClient(app)

    # 1) Subfilter: dry_run_brake
    r_brake = client.get("/api/shadow-feed?status=need_human&subfilter=dry_run_brake").json()
    assert [t["msg_hash"] for t in r_brake["traces"]] == ["h_brake"]

    # 2) Subfilter: store_ambiguous
    r_ambig = client.get("/api/shadow-feed?status=need_human&subfilter=store_ambiguous").json()
    assert [t["msg_hash"] for t in r_ambig["traces"]] == ["h_ambig"]

    # 3) Subfilter: fast_rule
    r_fast = client.get("/api/shadow-feed?status=actionable&subfilter=fast_rule").json()
    assert [t["msg_hash"] for t in r_fast["traces"]] == ["h_brake"]

    # 4) Subfilter: llm_offline (even when hide_llm_offline=true, explicit chip shows offline errors!)
    r_off = client.get("/api/shadow-feed?status=need_human&hide_llm_offline=true&subfilter=llm_offline").json()
    assert [t["msg_hash"] for t in r_off["traces"]] == ["h_offline"]

    # 5) Intent filter
    r_int = client.get("/api/shadow-feed?status=actionable&intent=yinxing_cancel_coupon").json()
    assert [t["msg_hash"] for t in r_int["traces"]] == ["h_ambig"]

    # 6) Batch ignore_case on h_ambig -> resolves + creates learned memory!
    b_ign = client.post(
        "/api/shadow-feed/batch",
        json={"action": "ignore_case", "msg_hashes": ["h_ambig"]},
    ).json()
    assert b_ign["ok"] is True
    assert b_ign["affected"] == 1
    assert b_ign["memories_created"] >= 1

    # 7) Batch resolve on h_brake -> resolves cleanly
    b_res = client.post(
        "/api/shadow-feed/batch",
        json={"action": "resolve", "msg_hashes": ["h_brake"]},
    ).json()
    assert b_res["ok"] is True
    assert b_res["affected"] == 1

    # 8) Clear llm_offline removes ONLY h_offline
    c_off = client.post("/api/shadow-feed/clear", json={"scope": "llm_offline"}).json()
    assert c_off["ok"] is True
    assert c_off["deleted_messages"] == 1

    # 9) Batch delete h_ign
    b_del = client.post(
        "/api/shadow-feed/batch",
        json={"action": "delete", "msg_hashes": ["h_ign"]},
    ).json()
    assert b_del["ok"] is True
    assert b_del["deleted_messages"] == 1

    # 10) Clear all removes remaining traces while PRESERVING learned_memories!
    c_all = client.post("/api/shadow-feed/clear", json={"scope": "all"}).json()
    assert c_all["ok"] is True
    assert c_all["counts"]["all"] == 0

    mems = client.get("/api/memories").json()
    assert mems["total"] >= 2  # original 'preserve-me' + newly learned ignore_case memory both intact!
