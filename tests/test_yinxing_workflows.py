"""End-to-end tests for the 4 core Yinxing Web workflows:
1. 补扣网费 (yinxing_netfee_adjust)
2. 发券 (yinxing_issue_coupon)
3. 作废券 (yinxing_cancel_coupon)
4. 修改等级 (yinxing_update_level)
+ 只读会员查询 (yinxing_member_info)
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.config import load_settings
from src.web_actions.browser import ActionExecutionContext
from src.web_actions.flow_runner import register_yaml_flows
from src.web_actions.registry import ActionRegistry
from src.web_ui.server import create_app


class _FakeDialog:
    def __init__(self) -> None:
        self.accepted = False

    def accept(self) -> None:
        self.accepted = True


class _FakeYinxingLocator:
    def __init__(self, page: "_FakeYinxingPage", selector: str) -> None:
        self._page = page
        self._selector = selector
        self.first = self

    def fill(self, value: str) -> None:
        self._page.events.append(("fill", self._selector, value))

    def click(self) -> None:
        self._page.events.append(("click", self._selector))
        if self._page._dialog_handler is not None:
            dlg = _FakeDialog()
            handler = self._page._dialog_handler
            self._page._dialog_handler = None
            handler(dlg)
            self._page.dialogs_accepted.append(dlg.accepted)

    def dblclick(self) -> None:
        self._page.events.append(("dblclick", self._selector))

    def select_option(self, label: str | None = None, value: str | None = None) -> None:
        # Simulate exact match failing for short alias "黄金" so fuzzy evaluate fallback is exercised
        if label == "黄金会员" or value == "黄金会员":
            self._page.events.append(("select_option", self._selector, label or value))
            return
        raise RuntimeError("exact option not found")

    def evaluate(self, _script: str, needle: str) -> str | None:
        if "黄金" in needle:
            self._page.events.append(("select_option_fuzzy", self._selector, "黄金会员"))
            return "黄金会员"
        return None

    def wait_for(self, **kwargs: Any) -> None:
        self._page.events.append(("wait_selector", self._selector, kwargs.get("state", "visible")))

    def inner_text(self) -> str:
        self._page.events.append(("extract_text", self._selector))
        return self._page.log_text


class _FakeYinxingPage:
    def __init__(
        self,
        log_text: str,
        store_rows_by_query: dict[str, list[dict[str, Any]]] | None = None,
        deduct_items: list[dict[str, Any]] | None = None,
    ) -> None:
        self.url = "http://8.156.41.136:8445/"
        self.log_text = log_text
        self.events: list[tuple[Any, ...]] = []
        self._dialog_handler: Any = None
        self.dialogs_accepted: list[bool] = []
        self._last_mch_query: str = ""
        self._store_rows_by_query = store_rows_by_query
        self._deduct_items = deduct_items
        self.deduct_keep_set: list[str] | None = None

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url
        self.events.append(("goto", url))

    def once(self, event: str, handler: Any) -> None:
        if event == "dialog":
            self._dialog_handler = handler

    def locator(self, selector: str) -> _FakeYinxingLocator:
        return _FakeYinxingLocator(self, selector)

    def evaluate(self, script: str, arg: Any = None) -> Any:
        if "keepSet" in script:
            self.deduct_keep_set = list(arg or [])
            self.events.append(("select_deduct_cidx", tuple(sorted(self.deduct_keep_set))))
            return None
        if ".chk-list .chk-item" in script:
            if self._deduct_items is not None:
                return self._deduct_items
            return [
                {
                    "cidx": "0",
                    "name": "50元网费抵扣券",
                    "money": "50.00",
                    "id": "D1001",
                    "text": "50元网费抵扣券 · 余额 50.00 元 · ID:D1001",
                    "checked": True,
                },
                {
                    "cidx": "1",
                    "name": "20元通用抵扣券",
                    "money": "20.00",
                    "id": "D1002",
                    "text": "20元通用抵扣券 · 余额 20.00 元 · ID:D1002",
                    "checked": True,
                },
            ]
        if "data-issue-cand" in script:
            return [
                {
                    "row_index": 0,
                    "id": "88001",
                    "type": "网费赠送券",
                    "name": "全区域10元网费赠送券",
                    "limit": "不限",
                }
            ]
        if "tr[data-cid]" in script:
            return [
                {
                    "cid": "99001",
                    "grant_time": "2026-12-20 10:00:00",
                    "expire_time": "2026-12-30 23:59:59",
                    "name": "10元网费赠送券",
                    "face_value": "10.00",
                    "store_name": "朝阳店",
                    "status": "待使用",
                    "remark": "1",
                }
            ]
        # Track the latest fill into input[data-top="mch_id"]
        q = ""
        for ev in reversed(self.events):
            if ev[0] == "fill" and ev[1] == 'input[data-top="mch_id"]':
                q = str(ev[2])
                break
        if self._store_rows_by_query is not None:
            return self._store_rows_by_query.get(q, [])
        return [
            {
                "row_index": 0,
                "is_online": True,
                "server_id": "36294",
                "mch_id": "71901",
                "name": q or "朝阳店",
                "city": "深圳",
            }
        ]

    def screenshot(self, path: str, **_kwargs: Any) -> None:
        Path(path).write_bytes(b"PNG")
        self.events.append(("screenshot", path))


def _load_real_flows(tmp_path: Path):
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    settings = load_settings(tmp_path)
    reg = register_yaml_flows(ActionRegistry(), settings.action_flows)
    return settings, reg


def test_yinxing_netfee_adjust_add_deduct_and_dry_run(tmp_path: Path) -> None:
    settings, reg = _load_real_flows(tmp_path)
    spec = reg.get("yinxing_netfee_adjust")
    assert spec is not None and spec.handler is not None

    # 1) Live execute: deduct -15 with empty remark -> defaults to "1"
    page = _FakeYinxingPage("✅ 会员[12345678] [-15元]：扣除成功!")
    ctx = ActionExecutionContext(page, settings, "朝阳店群", False, tmp_path / "shots")
    res = spec.handler({"store_keyword": "朝阳店", "uid": "12345678", "money": "-15"}, ctx)
    assert res.success is True
    assert res.dry_run is False
    assert ("fill", 'input[data-top="money"]', "-15") in page.events
    assert ("fill", 'label.ifield:has-text("网费备注") input', "1") in page.events
    assert ("click", '.classic-main button.btn:has-text("补网费")') in page.events
    assert "扣除成功!" in res.summary

    # 2) dry_run_writes=True -> stops right BEFORE clicking 补网费
    page_dry = _FakeYinxingPage("")
    ctx_dry = ActionExecutionContext(page_dry, settings, "朝阳店群", True, tmp_path / "shots")
    res_dry = spec.handler({"store_keyword": "朝阳店", "uid": "12345678", "money": "20"}, ctx_dry)
    assert res_dry.dry_run is True
    assert ("click", '.classic-main button.btn:has-text("补网费")') not in page_dry.events


def test_yinxing_issue_coupon_uses_dblclick_and_quantity(tmp_path: Path) -> None:
    settings, reg = _load_real_flows(tmp_path)
    spec = reg.get("yinxing_issue_coupon")
    assert spec is not None and spec.handler is not None

    page = _FakeYinxingPage("✅ 发券成功：发放成功")
    ctx = ActionExecutionContext(page, settings, "朝阳店群", False, tmp_path / "shots")
    res = spec.handler(
        {
            "store_keyword": "朝阳店",
            "uid": "12345678",
            "coupon_name": "10元网费赠送券",
            "quantity": "2",
        },
        ctx,
    )
    assert res.success is True
    assert ("goto", "http://8.156.41.136:8445/?page=发券") in page.events
    assert ("dblclick", 'tr[data-issue-cand="0"]') in page.events
    assert ("fill", 'input[data-cart-qty="0"]', "2") in page.events
    assert ("click", '.classic-main button.btn:has-text("发放优惠券")') in page.events
    assert "发券成功" in res.summary


def test_yinxing_cancel_coupon_filters_and_accepts_confirm_dialog(tmp_path: Path) -> None:
    settings, reg = _load_real_flows(tmp_path)
    spec = reg.get("yinxing_cancel_coupon")
    assert spec is not None and spec.handler is not None

    page = _FakeYinxingPage("✅ 作废成功")
    ctx = ActionExecutionContext(page, settings, "朝阳店群", False, tmp_path / "shots")
    res = spec.handler(
        {
            "store_keyword": "朝阳店",
            "uid": "12345678",
            "coupon_keyword": "10元网费",
        },
        ctx,
    )
    assert res.success is True
    assert ("click", '.classic-main button.btn:has-text("同步门店信息")') in page.events
    assert ("click", '.classic-main button.btn:has-text("查询门店优惠券")') in page.events
    assert ("click", '.classic-main tbody tr[data-cid="99001"] .cp-chk') in page.events
    assert ("click", '.classic-main button.btn:has-text("取消")') in page.events
    assert page.dialogs_accepted == [True]
    assert "作废成功" in res.summary


def test_yinxing_update_level_queries_first_and_fuzzy_selects(tmp_path: Path) -> None:
    settings, reg = _load_real_flows(tmp_path)
    spec = reg.get("yinxing_update_level")
    assert spec is not None and spec.handler is not None

    page = _FakeYinxingPage("✅ 会员[12345678] → [黄金会员]：操作成功")
    ctx = ActionExecutionContext(page, settings, "朝阳店群", False, tmp_path / "shots")
    res = spec.handler(
        {
            "store_keyword": "朝阳店",
            "uid": "12345678",
            "target_level": "黄金",
        },
        ctx,
    )
    assert res.success is True
    idx_query = page.events.index(("click", '.classic-main button.btn:has-text("会员信息查询")'))
    idx_select = page.events.index(("select_option_fuzzy", 'label.ifield:has-text("改成等级") select', "黄金会员"))
    idx_submit = page.events.index(("click", '.classic-main button.btn:has-text("修改会员等级")'))
    assert idx_query < idx_select < idx_submit
    # <option> inside closed <select> MUST use state="attached" (Playwright treats <option> as hidden)
    assert ("wait_selector", 'label.ifield:has-text("改成等级") select option[data-gp]', "attached") in page.events
    assert "操作成功" in res.summary


def test_yinxing_simulator_recognizes_all_four_core_workflows(tmp_path: Path) -> None:
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    client = TestClient(create_app(project_root=tmp_path))

    cases = [
        ("朝阳店 会员12345678 补20元网费", "yinxing_netfee_adjust", "20"),
        ("朝阳店 12345678 刚才多补了扣15元网费", "yinxing_netfee_adjust", "-15"),
        ("给朝阳店会员 12345678 补发2张10元网费赠送券", "yinxing_issue_coupon", "10元网费赠送券"),
        ("朝阳店 12345678 把那张10元网费赠送券作废一下", "yinxing_cancel_coupon", "10元网费赠送券"),
        ("朝阳店 12345678 把会员等级改成黄金会员", "yinxing_update_level", "黄金会员"),
    ]
    for text, expected_intent, expected_snippet in cases:
        res = client.post(
            "/api/simulate",
            json={
                "session_name": "朝阳店售后外部群",
                "session_type": "group",
                "text": text,
                "mode": "offline_rule_test",
            },
        )
        assert res.status_code == 200
        out = res.json()["outcome"]
        assert out["status"] == "shadow_ready", f"Failed on {text}: {out}"
        assert out["decision"]["intent"] == expected_intent
        assert expected_snippet in (out["reply_text"] or "")


def test_yinxing_four_new_tool_workflows_execute_and_dry_run(tmp_path: Path) -> None:
    """Verify the 4 newly added `?page=工具` workflows:
    1. yinxing_clear_treat (删除未使用的请客关联 — no confirm dialog)
    2. yinxing_unbind_member (解绑 — with confirm dialog)
    3. yinxing_clear_deduct_coupons (清零抵扣券 — with confirm dialog)
    4. yinxing_select_clear_deduct_coupons (选择清除抵扣券 — modal checkbox filtering + confirm dialog)
    """
    settings, reg = _load_real_flows(tmp_path)

    # 1) 删除未使用的请客关联
    spec_treat = reg.get("yinxing_clear_treat")
    assert spec_treat is not None and spec_treat.handler is not None
    p1 = _FakeYinxingPage("✅ 会员[26036075] 已删除未使用的请客关联")
    r1 = spec_treat.handler(
        {"store_keyword": "朝阳店", "uid": "26036075"},
        ActionExecutionContext(p1, settings, "朝阳店群", False, tmp_path / "shots"),
    )
    assert r1.success is True and r1.dry_run is False
    assert ("click", '.classic-main button.btn:text-is("删除未使用的请客关联")') in p1.events
    assert p1.dialogs_accepted == []
    p1_dry = _FakeYinxingPage("")
    r1_dry = spec_treat.handler(
        {"store_keyword": "朝阳店", "uid": "26036075"},
        ActionExecutionContext(p1_dry, settings, "朝阳店群", True, tmp_path / "shots"),
    )
    assert r1_dry.dry_run is True
    assert ("click", '.classic-main button.btn:text-is("删除未使用的请客关联")') not in p1_dry.events

    # 2) 会员解绑
    spec_unbind = reg.get("yinxing_unbind_member")
    assert spec_unbind is not None and spec_unbind.handler is not None
    p2 = _FakeYinxingPage("✅ 会员[26036075] 解绑成功")
    r2 = spec_unbind.handler(
        {"store_keyword": "朝阳店", "uid": "26036075"},
        ActionExecutionContext(p2, settings, "朝阳店群", False, tmp_path / "shots"),
    )
    assert r2.success is True and r2.dry_run is False
    assert ("click", '.classic-main button.btn:text-is("解绑")') in p2.events
    assert p2.dialogs_accepted == [True]

    # 3) 清零抵扣券
    spec_clear_d = reg.get("yinxing_clear_deduct_coupons")
    assert spec_clear_d is not None and spec_clear_d.handler is not None
    p3 = _FakeYinxingPage("✅ 会员[26036075] 抵扣券已全部清零")
    r3 = spec_clear_d.handler(
        {"store_keyword": "朝阳店", "uid": "26036075"},
        ActionExecutionContext(p3, settings, "朝阳店群", False, tmp_path / "shots"),
    )
    assert r3.success is True and r3.dry_run is False
    assert ("click", '.classic-main button.btn:text-is("清零抵扣券")') in p3.events
    assert p3.dialogs_accepted == [True]

    # 4a) 选择清除抵扣券 — keyword='50' keeps only cidx='0' and stops before #ncj-do-clear-sel in dry_run
    spec_sel_d = reg.get("yinxing_select_clear_deduct_coupons")
    assert spec_sel_d is not None and spec_sel_d.handler is not None
    p4_dry = _FakeYinxingPage("")
    r4_dry = spec_sel_d.handler(
        {"store_keyword": "朝阳店", "uid": "26036075", "deduct_keyword": "50"},
        ActionExecutionContext(p4_dry, settings, "朝阳店群", True, tmp_path / "shots"),
    )
    assert r4_dry.success is True and r4_dry.dry_run is True
    assert p4_dry.deduct_keep_set == ["0"]
    assert ("click", "#ncj-do-clear-sel") not in p4_dry.events

    # 4b) 选择清除抵扣券 — live submit clicks #ncj-do-clear-sel and accepts dialog
    p4_live = _FakeYinxingPage("✅ 已清除选中的 1 张抵扣券")
    r4_live = spec_sel_d.handler(
        {"store_keyword": "朝阳店", "uid": "26036075", "deduct_keyword": "20"},
        ActionExecutionContext(p4_live, settings, "朝阳店群", False, tmp_path / "shots"),
    )
    assert r4_live.success is True and r4_live.dry_run is False
    assert p4_live.deduct_keep_set == ["1"]
    assert ("click", "#ncj-do-clear-sel") in p4_live.events
    assert p4_live.dialogs_accepted == [True]

    # 4c) 选择清除抵扣券 — no matching deduct coupon fails cleanly for human review
    p4_miss = _FakeYinxingPage("")
    r4_miss = spec_sel_d.handler(
        {"store_keyword": "朝阳店", "uid": "26036075", "deduct_keyword": "100"},
        ActionExecutionContext(p4_miss, settings, "朝阳店群", False, tmp_path / "shots"),
    )
    assert r4_miss.success is False
    assert "未找到匹配" in (r4_miss.error or "")


def test_four_new_tool_workflows_composite_and_simulator(tmp_path: Path) -> None:
    from src.brain.composite import extract_composite_actions, validate_composite_risk

    # Single extraction (including real Xingmei phrasing '重置一下请客')
    a1 = extract_composite_actions("26036075 删除未使用的请客关联")
    assert [(a.intent, a.fields.get("uid")) for a in a1] == [("yinxing_clear_treat", "26036075")]
    a1b = extract_composite_actions("25996347重置一下请客")
    assert [(a.intent, a.fields.get("uid")) for a in a1b] == [("yinxing_clear_treat", "25996347")]

    a2 = extract_composite_actions("26036075 麻烦解绑一下")
    assert [(a.intent, a.fields.get("uid")) for a in a2] == [("yinxing_unbind_member", "26036075")]

    # 美团绑定 / 抖音绑定 MUST NOT match yinxing_unbind_member
    assert not any(a.intent == "yinxing_unbind_member" for a in extract_composite_actions("26036075 清除美团绑定"))

    a3 = extract_composite_actions("26036075 清零抵扣券")
    assert [(a.intent, a.fields.get("uid")) for a in a3] == [("yinxing_clear_deduct_coupons", "26036075")]
    assert validate_composite_risk(a3, raw_text="26036075 清零抵扣券") is None

    a4 = extract_composite_actions("26036075 选择清除50元抵扣券")
    assert len(a4) == 1 and a4[0].intent == "yinxing_select_clear_deduct_coupons"
    assert a4[0].fields.get("deduct_keyword") == "50"

    # Composite combo: 清零抵扣券 + 改为临时卡 (deduct runs BEFORE level update!)
    combo = extract_composite_actions("26036075 改为临时卡，清零抵扣券")
    assert [a.intent for a in combo] == ["yinxing_clear_deduct_coupons", "yinxing_update_level"]
    assert combo[1].fields.get("target_level") == "临时卡"

    # Offline simulator recognizes all 4 new flows
    src_cfg = Path(__file__).resolve().parents[1] / "config"
    shutil.copytree(src_cfg, tmp_path / "config")
    client = TestClient(create_app(project_root=tmp_path))
    for text, expected_intent in [
        ("朝阳店 26036075 删除未使用的请客关联", "yinxing_clear_treat"),
        ("朝阳店 26036075 会员解绑一下", "yinxing_unbind_member"),
        ("朝阳店 26036075 清零抵扣券", "yinxing_clear_deduct_coupons"),
        ("朝阳店 26036075 选择清除50元抵扣券", "yinxing_select_clear_deduct_coupons"),
    ]:
        res = client.post(
            "/api/simulate",
            json={
                "session_name": "朝阳店售后外部群",
                "session_type": "group",
                "text": text,
                "mode": "offline_rule_test",
            },
        )
        assert res.status_code == 200
        out = res.json()["outcome"]
        assert out["status"] == "shadow_ready", f"Failed on {text}: {out}"
        assert out["decision"]["intent"] == expected_intent
