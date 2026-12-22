"""Tests for Visual Control Panel REST APIs and dynamic YAML action flow runner."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.config import ActionFlowConfig, FlowFieldConfig, FlowStepConfig, load_settings
from src.web_actions.browser import ActionExecutionContext
from src.web_actions.flow_runner import register_yaml_flows, render_mustache, simulate_flow_plan
from src.web_actions.registry import ActionRegistry
from src.web_ui.server import create_app


def _copy_project_configs(tmp_path: Path) -> Path:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    return tmp_path


class _FakeLocator:
    def __init__(self, page: "_FakePage", selector: str) -> None:
        self._page = page
        self._selector = selector
        self.first = self

    def fill(self, value: str) -> None:
        self._page.events.append(("fill", self._selector, value))

    def click(self) -> None:
        self._page.events.append(("click", self._selector))

    def press(self, key: str) -> None:
        self._page.events.append(("press", self._selector, key))

    def wait_for(self, **_kwargs: Any) -> None:
        self._page.events.append(("wait_selector", self._selector))

    def inner_text(self) -> str:
        self._page.events.append(("extract_text", self._selector))
        return "已发货-顺丰SF999"


class _FakePage:
    def __init__(self) -> None:
        self.url = "https://erp.example.com/orders"
        self.events: list[tuple[Any, ...]] = []

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url
        self.events.append(("goto", url))

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def screenshot(self, path: str, **_kwargs: Any) -> None:
        Path(path).write_bytes(b"PNG")
        self.events.append(("screenshot", path))


def test_dynamic_flow_runner_read_and_write_dry_run_guard(tmp_path: Path) -> None:
    assert render_mustache("https://a.com/{{id}}?p={{phone}}", {"id": "A1", "phone": "138"}) == "https://a.com/A1?p=138"

    read_flow = ActionFlowConfig(
        name="custom_order_read",
        title="查单",
        risk_level="read",
        required_fields=[FlowFieldConfig(name="order_no", label="订单号")],
        summary_template="订单 {{order_no}} 状态：{{logistics}}",
        steps=[
            FlowStepConfig(type="goto", url="https://erp.example.com/q={{order_no}}"),
            FlowStepConfig(type="extract_text", selector=".status", save_as="logistics"),
        ],
    )
    write_flow = ActionFlowConfig(
        name="custom_ticket_write",
        title="创建工单",
        risk_level="write",
        required_fields=[FlowFieldConfig(name="order_no", label="订单号")],
        summary_template="已提交 {{order_no}}",
        steps=[
            FlowStepConfig(type="goto", url="https://erp.example.com/new"),
            FlowStepConfig(type="fill", selector="#order", value="{{order_no}}"),
            FlowStepConfig(type="click", label="最终提交", selector="#submit", is_final_submit=True),
        ],
    )

    plan = simulate_flow_plan(read_flow, {"order_no": "X100"})
    assert plan["steps"][0]["resolved_url"] == "https://erp.example.com/q=X100"
    assert "X100" in plan["preview_summary"]

    reg = register_yaml_flows(ActionRegistry(), [read_flow, write_flow])
    settings = load_settings(_copy_project_configs(tmp_path))

    # Execute read flow against fake Playwright page
    page_r = _FakePage()
    ctx_r = ActionExecutionContext(page_r, settings, "测试群", False, tmp_path / "shots")
    res_r = reg.get("custom_order_read").handler({"order_no": "A100"}, ctx_r)
    assert res_r.success is True
    assert res_r.summary == "订单 A100 状态：已发货-顺丰SF999"

    # Execute write flow with dry_run_writes=True -> MUST stop BEFORE clicking #submit!
    page_w = _FakePage()
    ctx_w = ActionExecutionContext(page_w, settings, "测试群", True, tmp_path / "shots")
    res_w = reg.get("custom_ticket_write").handler({"order_no": "A100"}, ctx_w)
    assert res_w.success is True
    assert res_w.dry_run is True
    assert ("click", "#submit") not in page_w.events
    assert ("fill", "#order", "A100") in page_w.events


def test_web_ui_endpoints_roundtrip_and_simulator(tmp_path: Path) -> None:
    root = _copy_project_configs(tmp_path)
    app = create_app(project_root=root)
    client = TestClient(app)

    # 1) HTML & Overview
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "WeCom Autopilot" in r_index.text

    r_ov = client.get("/api/overview")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert ov["shadow_mode"] is True
    assert ov["group_require_at_me"] is False

    # 2) Toggle shadow mode & emergency pause
    assert client.post("/api/control/pause", json={"enabled": True}).json()["paused"] is True
    assert (root / "PAUSE").exists()
    assert client.post("/api/control/pause", json={"enabled": False}).json()["paused"] is False

    # 3) Reply logic edit & persist
    rl = client.get("/api/reply-logic").json()
    rl["rules"].append(
        {
            "id": "rule_invoice",
            "name": "发票开具咨询",
            "intent": "yinxing_member_info",
            "enabled": True,
            "trigger_hint": "客户申请开具发票并提供会员号",
            "reply_mode": "template",
            "template": "您好，会员信息核查完成：{summary}",
            "llm_guidance": "",
        }
    )
    rl["sensitive_keywords"].append("报警")
    r_save_rl = client.put(
        "/api/reply-logic",
        json={
            "reply_global": rl["reply_global"],
            "rules": rl["rules"],
            "templates": rl["templates"],
            "group_policy": rl["group_policy"],
            "min_confidence": 0.75,
            "mask_pii": rl["mask_pii"],
            "sensitive_keywords": rl["sensitive_keywords"],
        },
    )
    assert r_save_rl.status_code == 200
    reloaded_rl = client.get("/api/reply-logic").json()
    assert any(r["id"] == "rule_invoice" for r in reloaded_rl["rules"])
    assert "报警" in reloaded_rl["sensitive_keywords"]

    # 4) Action flows save & dry-plan preview
    af = client.get("/api/action-flows").json()
    assert len(af["flows"]) >= 4
    r_prev = client.post(
        "/api/action-flows/preview",
        json={
            "flow": af["flows"][0],
            "sample_fields": {"store_keyword": "朝阳店", "uid": "12345678", "money": "20"},
            "run_browser": False,
        },
    )
    assert r_prev.status_code == 200
    assert "12345678" in r_prev.json()["plan"]["preview_summary"]
    assert "http://8.156.41.136:8445/?page=工具" == r_prev.json()["plan"]["steps"][0]["resolved_url"]

    # 5) Providers API key stored in .env (NOT plaintext in settings.yaml)
    pr = client.get("/api/providers").json()
    pr["providers"][0]["new_api_key"] = "secret-gemini-demo-123"
    r_save_pr = client.put("/api/providers", json=pr)
    assert r_save_pr.status_code == 200
    assert "secret-gemini-demo-123" in (root / ".env").read_text(encoding="utf-8")
    assert "secret-gemini-demo-123" not in (root / "config" / "settings.yaml").read_text(encoding="utf-8")
    pr_after = client.get("/api/providers").json()
    assert pr_after["providers"][0]["has_api_key"] is True

    # 6) Simulator sandbox (offline rule test -> actionable + ignore + escalate + resolve)
    r_sim_netfee = client.post(
        "/api/simulate",
        json={
            "session_name": "朝阳店外部群",
            "session_type": "group",
            "sender_name": "店长甲",
            "carrier_type": "auto",
            "text": "朝阳店 会员12345678 麻烦补20元网费",
            "mode": "offline_rule_test",
            "save_to_db": True,
        },
    )
    assert r_sim_netfee.status_code == 200
    assert r_sim_netfee.json()["outcome"]["status"] == "shadow_ready"
    assert r_sim_netfee.json()["outcome"]["decision"]["intent"] == "yinxing_netfee_adjust"
    assert "12345678" in r_sim_netfee.json()["outcome"]["reply_text"]

    r_sim_chat = client.post(
        "/api/simulate",
        json={
            "session_name": "华东外部群",
            "session_type": "group",
            "text": "好的谢谢！",
            "mode": "offline_rule_test",
        },
    )
    assert r_sim_chat.json()["outcome"]["status"] == "ignored"

    r_sim_esc = client.post(
        "/api/simulate",
        json={
            "session_name": "华东外部群",
            "session_type": "group",
            "text": "我要投诉你们并报警",
            "mode": "offline_rule_test",
            "save_to_db": True,
        },
    )
    assert r_sim_esc.json()["outcome"]["status"] == "need_human"

    logs = client.get("/api/logs").json()
    assert len(logs["human_queue"]) == 1
    hq_id = logs["human_queue"][0]["id"]
    assert client.post(f"/api/human-queue/{hq_id}/resolve").status_code == 200
    assert len(client.get("/api/logs").json()["human_queue"]) == 0

    # Verify visual shadow-feed API returns structured traces & browser simulation steps
    assert "trace" in r_sim_netfee.json()
    sim_trace = r_sim_netfee.json()["trace"]
    assert sim_trace["outcome_kind"] == "shadow_executed"
    assert len(sim_trace["workflow_steps"]) == 1
    assert len(sim_trace["workflow_steps"][0]["browser_steps"]) >= 4
    assert any(st["is_final_submit"] for st in sim_trace["workflow_steps"][0]["browser_steps"])

    r_sim_combo = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】【深圳BE电竞】售后群",
            "session_type": "group",
            "sender_name": "BE电竞（南岭汇佳店）客服 @微信",
            "carrier_type": "auto",
            "text": "26001386核销四张50卷补200",
            "mode": "offline_rule_test",
            "save_to_db": True,
        },
    )
    assert r_sim_combo.status_code == 200
    combo_trace = r_sim_combo.json()["trace"]
    assert combo_trace["is_composite"] is True
    assert len(combo_trace["workflow_steps"]) == 2
    assert combo_trace["workflow_steps"][0]["intent"] == "yinxing_cancel_coupon"
    assert combo_trace["workflow_steps"][1]["intent"] == "yinxing_netfee_adjust"
    assert combo_trace["store"]["status"] == "matched"

    feed = client.get("/api/shadow-feed?status=actionable&limit=20").json()
    assert feed["counts"]["shadow_ready"] >= 2
    assert feed["counts"]["composite"] >= 1
    assert len(feed["traces"]) >= 3

    combo_feed = client.get("/api/shadow-feed?status=shadow_ready&composite_only=true").json()
    assert len(combo_feed["traces"]) == 1
    assert combo_feed["traces"][0]["is_composite"] is True
    assert len(combo_feed["traces"][0]["workflow_steps"]) == 2
    assert len(combo_feed["traces"][0]["workflow_steps"][0]["browser_steps"]) >= 4

    search_feed = client.get("/api/shadow-feed?status=actionable&q=26001386").json()
    assert len(search_feed["traces"]) == 1
    assert "26001386" in search_feed["traces"][0]["content_preview"]

    # Verify need_human traces carry inline human_queue metadata + available_intents and support only_unresolved filter
    r_sim_esc2 = client.post(
        "/api/simulate",
        json={
            "session_name": "【VIP】【深圳BE电竞】售后群",
            "session_type": "group",
            "sender_name": "神秘店员",
            "text": "28535195补20停车费",
            "mode": "offline_rule_test",
            "save_to_db": True,
        },
    )
    assert r_sim_esc2.json()["outcome"]["status"] == "need_human"
    nh_feed = client.get("/api/shadow-feed?status=need_human&only_unresolved=true").json()
    assert len(nh_feed["available_intents"]) >= 1
    assert len(nh_feed["traces"]) == 1
    hq_meta = nh_feed["traces"][0]["human_queue"]
    assert hq_meta is not None and hq_meta["resolved"] is False
    assert len(hq_meta["candidate_stores"]) >= 1
    # Resolve inline via existing endpoint and confirm only_unresolved hides it while full view shows resolved=True
    r_res = client.post(
        f"/api/human-queue/{hq_meta['queue_id']}/resolve",
        json={"resolution_mode": "just_resolve"},
    )
    assert r_res.status_code == 200
    assert len(client.get("/api/shadow-feed?status=need_human&only_unresolved=true").json()["traces"]) == 0
    all_nh = client.get("/api/shadow-feed?status=need_human&only_unresolved=false").json()["traces"]
    assert any(t["human_queue"] and t["human_queue"]["queue_id"] == hq_meta["queue_id"] and t["human_queue"]["resolved"] for t in all_nh)
