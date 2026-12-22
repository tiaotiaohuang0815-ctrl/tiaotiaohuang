"""Comprehensive unit & flow-runner tests for the 4 Yinxing smart coupon business rules:

坑 1: Cancel coupon fuzzy-matches ONLY on `优惠券名称 + 面额 + 状态=待使用` (immune to 2026-12-20 date bug),
      and checks BOTH sub-store (`查询门店优惠券`) AND main-chain (`查询主连锁优惠券`).
坑 2: Issue coupon runs progressive search (`2小时`/`两小时`, `3小时`/`三小时`, `5小时`/`五小时`,
      `通宵`/`夜机`/`包夜`, `早包`/`早鸟`/`早机`/`包早`), strictly excludes limited-claim (`限领`) and
      expired/disabled coupons, defaults to 「全区域」 when multiple exist, and escalates with a ready-made
      all-area creation spec when no suitable coupon exists.
坑 3: Issue coupon ONLY queries sub-store (`查询子门店优惠券`); cancel coupon checks sub-store + main-chain.
坑 4: Coupon-swap combos like `核销「20」 补5小时` / `核销20补五小时` / `核销一张20补通宵` parse,
      order safely, rescue 7B netfee hallucinations, and fail-fast cleanly.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from src.brain.composite import (
    extract_composite_actions,
    merge_llm_with_deterministic_actions,
    validate_composite_risk,
)
from src.brain.coupon_matcher import (
    ExistingCouponRow,
    IssueCouponCandidate,
    build_issue_search_queries,
    match_existing_coupons_to_cancel,
    select_issue_coupon_candidate,
)
from src.brain.models import PlannedAction
from src.config import load_settings
from src.web_actions.browser import ActionExecutionContext
from src.web_actions.flow_runner import register_yaml_flows, simulate_flow_plan
from src.web_actions.registry import ActionRegistry


class _FakeDialog:
    def __init__(self, page: "_SmartCouponFakePage") -> None:
        self._page = page

    def accept(self) -> None:
        self._page.dialogs_accepted.append(True)


class _FakeLoc:
    def __init__(self, page: "_SmartCouponFakePage", selector: str) -> None:
        self._page = page
        self._selector = selector
        self.first = self

    def fill(self, value: str) -> None:
        self._page.events.append(("fill", self._selector, value))
        if "优惠券名" in self._selector:
            self._page.last_issue_query = value

    def click(self) -> None:
        self._page.events.append(("click", self._selector))
        if "查询门店优惠券" in self._selector:
            self._page.active_cancel_pool = "sub"
        elif "查询主连锁优惠券" in self._selector:
            self._page.active_cancel_pool = "main"
        elif "取消" in self._selector and self._page._dialog_handler is not None:
            h = self._page._dialog_handler
            self._page._dialog_handler = None
            h(_FakeDialog(self._page))

    def dblclick(self) -> None:
        self._page.events.append(("dblclick", self._selector))

    def wait_for(self, **_kwargs: Any) -> None:
        self._page.events.append(("wait_selector", self._selector))

    def inner_text(self) -> str:
        return self._page.log_text


class _SmartCouponFakePage:
    def __init__(
        self,
        *,
        sub_cancel_rows: list[dict[str, Any]] | None = None,
        main_cancel_rows: list[dict[str, Any]] | None = None,
        issue_rows_by_query: dict[str, list[dict[str, Any]]] | None = None,
        log_text: str = "✅ 操作成功",
    ) -> None:
        self.url = "http://8.156.41.136:8445/?page=优惠券"
        self.sub_cancel_rows = sub_cancel_rows or []
        self.main_cancel_rows = main_cancel_rows or []
        self.issue_rows_by_query = issue_rows_by_query or {}
        self.log_text = log_text
        self.active_cancel_pool = "sub"
        self.last_issue_query = ""
        self.events: list[tuple[Any, ...]] = []
        self.dialogs_accepted: list[bool] = []
        self._dialog_handler: Any = None

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url
        self.events.append(("goto", url))

    def once(self, event: str, handler: Any) -> None:
        if event == "dialog":
            self._dialog_handler = handler

    def locator(self, selector: str) -> _FakeLoc:
        return _FakeLoc(self, selector)

    def evaluate(self, script: str, _arg: Any = None) -> Any:
        if "#ncj-store-table" in script:
            return [
                {
                    "row_index": 0,
                    "is_online": True,
                    "server_id": "36294",
                    "mch_id": "71901",
                    "name": "BE电竞(南岭汇佳店)",
                    "city": "深圳",
                }
            ]
        if "tr[data-cid]" in script:
            return (
                self.main_cancel_rows
                if self.active_cancel_pool == "main"
                else self.sub_cancel_rows
            )
        if "data-issue-cand" in script:
            return self.issue_rows_by_query.get(self.last_issue_query, [])
        return []

    def screenshot(self, path: str, **_kwargs: Any) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"PNG")


# =============================================================================
# 坑 1: Cancel coupon column-only matching + 2026-12-20 date immunity + ambiguity
# =============================================================================


def test_cancel_matcher_immune_to_2026_date_and_skips_used_coupons() -> None:
    rows = [
        ExistingCouponRow(
            cid="101",
            name="50元网费赠送券",
            face_value="50.00",
            grant_time="2026-12-20 09:00:00",
            expire_time="2026-12-28 23:59:59",
            status="待使用",
        ),
        ExistingCouponRow(
            cid="102",
            name="20元网费赠送券",
            face_value="20.00",
            grant_time="2026-12-20 09:10:00",
            expire_time="2026-12-29 23:59:59",
            status="已使用",
        ),
        ExistingCouponRow(
            cid="103",
            name="20元网费抵扣券",
            face_value="20.00",
            grant_time="2026-12-20 09:20:00",
            expire_time="2026-12-30 23:59:59",
            status="待使用",
        ),
    ]
    res = match_existing_coupons_to_cancel(rows, "20", quantity=1)
    assert res.status == "matched"
    assert [r.cid for r in res.selected] == ["103"]


def test_cancel_matcher_prefers_earliest_expire_and_escalates_ambiguous_types() -> None:
    # 1) Identical coupon type -> pick earliest expiring 2 first
    same_rows = [
        ExistingCouponRow(cid="c_late", name="50元网费券", face_value="50", expire_time="2026-12-31", status="待使用"),
        ExistingCouponRow(cid="c_first", name="50元网费券", face_value="50", expire_time="2026-12-22", status="待使用"),
        ExistingCouponRow(cid="c_mid", name="50元网费券", face_value="50", expire_time="2026-12-25", status="待使用"),
    ]
    res = match_existing_coupons_to_cancel(same_rows, "50", quantity=2)
    assert res.status == "matched"
    assert [r.cid for r in res.selected] == ["c_first", "c_mid"]

    # 2) Two distinct unused 20-yuan coupon types -> ambiguous -> escalate!
    ambig_rows = [
        ExistingCouponRow(cid="a1", name="20元饮品券", face_value="20", status="待使用"),
        ExistingCouponRow(cid="a2", name="20元网费赠送券", face_value="20", status="待使用"),
    ]
    res_amb = match_existing_coupons_to_cancel(ambig_rows, "20", quantity=1)
    assert res_amb.status == "ambiguous"
    assert "多种不同待使用券" in res_amb.reason


def test_cancel_matcher_handles_cn_hours_and_overnight_morning_synonyms() -> None:
    rows = [
        ExistingCouponRow(cid="h3", name="全区域三小时时长券", face_value="0", status="待使用"),
        ExistingCouponRow(cid="tx", name="全区域通宵券", face_value="0", status="待使用"),
        ExistingCouponRow(cid="zb", name="全区域早包券", face_value="0", status="待使用"),
    ]
    assert match_existing_coupons_to_cancel(rows, "3小时券", 1).selected[0].cid == "h3"
    assert match_existing_coupons_to_cancel(rows, "夜机", 1).selected[0].cid == "tx"
    assert match_existing_coupons_to_cancel(rows, "早鸟", 1).selected[0].cid == "zb"


# =============================================================================
# 坑 1 & 坑 3: Dual-pool cancel in Playwright flow (子门店优先 -> 自动切主连锁)
# =============================================================================


def test_cancel_flow_auto_falls_back_from_sub_store_to_main_chain(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    reg = register_yaml_flows(ActionRegistry(), settings.action_flows)
    cancel_spec = reg.get("yinxing_cancel_coupon")
    assert cancel_spec and cancel_spec.handler

    # Sub-store only has a 50-yuan coupon (on 2026-12-20!), while main-chain holds the 20-yuan coupon
    page = _SmartCouponFakePage(
        sub_cancel_rows=[
            {
                "cid": "sub_50",
                "grant_time": "2026-12-20 11:00:00",
                "expire_time": "2026-12-30",
                "name": "50元网费赠送券",
                "face_value": "50.00",
                "status": "待使用",
            }
        ],
        main_cancel_rows=[
            {
                "cid": "main_20",
                "grant_time": "2026-12-20 11:05:00",
                "expire_time": "2026-12-30",
                "name": "20元通用网费券",
                "face_value": "20.00",
                "status": "待使用",
            }
        ],
        log_text="✅ 作废成功(主连锁)",
    )
    ctx = ActionExecutionContext(page, settings, "BE群", False, tmp_path / "shots")
    res = cancel_spec.handler(
        {"store_keyword": "71901", "uid": "28535195", "coupon_keyword": "20", "quantity": "1"},
        ctx,
    )
    assert res.success is True
    assert ("click", '.classic-main button.btn:has-text("查询门店优惠券")') in page.events
    assert ("click", '.classic-main button.btn:has-text("查询主连锁优惠券")') in page.events
    assert ("click", '.classic-main tbody tr[data-cid="main_20"] .cp-chk') in page.events
    assert ("click", '.classic-main tbody tr[data-cid="sub_50"] .cp-chk') not in page.events
    assert page.dialogs_accepted == [True]
    assert "【主连锁】" in res.summary
    assert "20元通用网费券" in res.summary


def test_cancel_flow_aborts_if_neither_single_pool_has_enough(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    reg = register_yaml_flows(ActionRegistry(), settings.action_flows)
    cancel_spec = reg.get("yinxing_cancel_coupon")
    assert cancel_spec and cancel_spec.handler

    # Sub-store has 1, main-chain has 1, user requests 2 -> must NOT half-cancel!
    page = _SmartCouponFakePage(
        sub_cancel_rows=[{"cid": "s1", "name": "50元券", "face_value": "50", "status": "待使用"}],
        main_cancel_rows=[{"cid": "m1", "name": "50元券", "face_value": "50", "status": "待使用"}],
    )
    ctx = ActionExecutionContext(page, settings, "BE群", False, tmp_path / "shots")
    res = cancel_spec.handler(
        {"store_keyword": "71901", "uid": "28535195", "coupon_keyword": "50", "quantity": "2"},
        ctx,
    )
    assert res.success is False
    assert "子门店与主连锁均未找到足够" in (res.error or "")
    assert not any(ev[0] == "click" and "取消" in str(ev[1]) for ev in page.events)


# =============================================================================
# 坑 2 & 坑 3: Issue coupon progressive queries, limit/expiry filter, all-area priority, sub-store ONLY
# =============================================================================


def test_build_issue_search_queries_hours_and_overnight_morning_keywords() -> None:
    assert build_issue_search_queries("5小时券") == ["5小时", "五小时", "小时"]
    assert build_issue_search_queries("2小时") == ["2小时", "两小时", "二小时", "小时"]
    assert build_issue_search_queries("三小时券") == ["3小时", "三小时", "小时"]
    assert build_issue_search_queries("夜机券") == ["夜机", "通宵", "包夜", "夜场", "夜"]
    assert build_issue_search_queries("通宵") == ["通宵", "夜机", "包夜", "夜场", "夜"]
    assert build_issue_search_queries("早鸟券") == ["早鸟", "早机", "早包", "包早", "早场", "上午", "早"]
    assert build_issue_search_queries("早机") == ["早机", "早包", "早鸟", "包早", "早场", "上午", "早"]
    assert build_issue_search_queries("早包券") == ["早包", "早机", "早鸟", "包早", "早场", "上午", "早"]


def test_issue_selector_excludes_limited_expired_and_prefers_all_area() -> None:
    today = date(2026, 12, 20)
    cands = [
        IssueCouponCandidate(row_index=0, id="1", type="时长券", name="全区域5小时时长券", limit="每人限领 1 张"),
        IssueCouponCandidate(
            row_index=1,
            id="2",
            type="时长券",
            name="全区域5小时时长券(截止2026-11-30)",
            limit="不限",
        ),
        IssueCouponCandidate(row_index=2, id="3", type="时长券", name="大厅5小时时长券", limit="不限"),
        IssueCouponCandidate(row_index=3, id="4", type="时长券", name="5小时时长券", limit="不限"),
        IssueCouponCandidate(row_index=4, id="5", type="时长券", name="全区域5小时时长券", limit="不限"),
    ]
    res = select_issue_coupon_candidate(cands, "5小时券", today=today)
    assert res.status == "matched"
    assert res.selected is not None
    assert res.selected.id == "5"
    assert res.selected.row_index == 4
    # Limited, expired, and zone-restricted rows must all be recorded in rejected
    rej_ids = {r["id"] for r in res.rejected}
    assert {"1", "2", "3"}.issubset(rej_ids)


def test_issue_selector_rejects_when_only_limited_or_zone_restricted_exist() -> None:
    today = date(2026, 12, 20)
    cands = [
        IssueCouponCandidate(row_index=0, id="10", type="时长券", name="大厅5小时时长券", limit="不限"),
        IssueCouponCandidate(row_index=1, id="11", type="时长券", name="包间5小时时长券", limit="不限"),
        IssueCouponCandidate(row_index=2, id="12", type="时长券", name="全区域5小时体验券", limit="每日限领 1 张"),
    ]
    res = select_issue_coupon_candidate(cands, "5小时券", today=today)
    assert res.status == "need_create_or_human"
    assert res.selected is None
    assert res.create_suggestion["suggested_name"] == "全区域5小时时长券"
    assert res.create_suggestion["duration_minutes"] == 300
    assert res.create_suggestion["requires_owner_qr"] is True


def test_issue_selector_honors_explicit_zone_when_customer_asks() -> None:
    cands = [
        IssueCouponCandidate(row_index=0, id="20", type="时长券", name="畅享单人包包天券", limit="不限"),
        IssueCouponCandidate(row_index=1, id="21", type="时长券", name="大厅包天券", limit="不限"),
    ]
    res = select_issue_coupon_candidate(cands, "畅享单人包的包天券", today=date(2026, 12, 20))
    assert res.status == "matched"
    assert res.selected is not None and res.selected.id == "20"


def test_issue_flow_sub_store_only_and_progressive_cn_numeral_and_synonym_fallback(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    reg = register_yaml_flows(ActionRegistry(), settings.action_flows)
    issue_spec = reg.get("yinxing_issue_coupon")
    assert issue_spec and issue_spec.handler

    # Case A: "5小时" returns empty -> falls back to "五小时" -> finds 全区域五小时时长券 -> dblclicks row 1!
    page_cn = _SmartCouponFakePage(
        issue_rows_by_query={
            "5小时": [],
            "五小时": [
                {"row_index": 0, "id": "501", "type": "时长券", "name": "五小时体验券", "limit": "每人限领 1 张"},
                {"row_index": 1, "id": "502", "type": "时长券", "name": "全区域五小时时长券", "limit": "不限"},
            ],
        },
        log_text="✅ 发券成功",
    )
    ctx_cn = ActionExecutionContext(page_cn, settings, "BE群", False, tmp_path / "shots")
    res_cn = issue_spec.handler(
        {"store_keyword": "71901", "uid": "28535195", "coupon_name": "5小时券", "quantity": "1"},
        ctx_cn,
    )
    assert res_cn.success is True
    assert ("dblclick", 'tr[data-issue-cand="1"]') in page_cn.events
    assert "全区域五小时时长券" in res_cn.summary
    # Strict 坑 3 invariant: NEVER queries main store!
    assert not any("查询主门店优惠券" in str(ev) for ev in page_cn.events)

    # Case B: "早鸟券" -> "早鸟" empty -> falls back to "早包" -> finds 全区域早包券!
    page_mb = _SmartCouponFakePage(
        issue_rows_by_query={
            "早鸟": [],
            "早包": [
                {"row_index": 0, "id": "601", "type": "时长券", "name": "全区域早包券", "limit": "不限"},
            ],
        },
        log_text="✅ 发券成功",
    )
    ctx_mb = ActionExecutionContext(page_mb, settings, "BE群", False, tmp_path / "shots")
    res_mb = issue_spec.handler(
        {"store_keyword": "71901", "uid": "28535195", "coupon_name": "早鸟券", "quantity": "1"},
        ctx_mb,
    )
    assert res_mb.success is True
    assert ("dblclick", 'tr[data-issue-cand="0"]') in page_mb.events
    assert "全区域早包券" in res_mb.summary
    assert not any("查询主门店优惠券" in str(ev) for ev in page_mb.events)

    # Case C: No eligible unlimited all-area coupon -> aborts BEFORE clicking 发放优惠券 & returns create draft!
    page_none = _SmartCouponFakePage(
        issue_rows_by_query={
            "5小时": [
                {"row_index": 0, "id": "701", "type": "时长券", "name": "包间5小时券", "limit": "不限"},
                {"row_index": 1, "id": "702", "type": "时长券", "name": "全区域5小时券", "limit": "每人限领 1 张"},
            ],
            "五小时": [],
        },
    )
    ctx_none = ActionExecutionContext(page_none, settings, "BE群", False, tmp_path / "shots")
    res_none = issue_spec.handler(
        {"store_keyword": "71901", "uid": "28535195", "coupon_name": "5小时券", "quantity": "1"},
        ctx_none,
    )
    assert res_none.success is False
    assert "优惠券添加" in (res_none.error or "")
    assert res_none.data.get("_coupon_create_suggestion", {}).get("suggested_name") == "全区域5小时时长券"
    assert not any(ev[0] == "click" and "发放优惠券" in str(ev[1]) for ev in page_none.events)
    assert not any("查询主门店优惠券" in str(ev) for ev in page_none.events)


# =============================================================================
# 坑 4: Coupon-swap combos (`核销「20」 补5小时`, `补通宵/夜机/早鸟/早机/早包/三小时`)
# =============================================================================


def test_coupon_swap_and_overnight_morning_composite_parsing() -> None:
    # 1) Exact user example: 核销「20」 补5小时
    a1 = extract_composite_actions("28535195核销「20」 补5小时")
    assert [a.intent for a in a1] == ["yinxing_cancel_coupon", "yinxing_issue_coupon"]
    assert a1[0].fields == {"uid": "28535195", "coupon_keyword": "20", "quantity": "1"}
    assert a1[1].fields == {"uid": "28535195", "coupon_name": "5小时券", "quantity": "1"}
    assert validate_composite_risk(a1, "28535195核销「20」 补5小时") is None

    # 2) Unquoted & Chinese numeral variants
    a2 = extract_composite_actions("28535195核销20补五小时")
    assert [a.intent for a in a2] == ["yinxing_cancel_coupon", "yinxing_issue_coupon"]
    assert a2[0].fields["coupon_keyword"] == "20"
    assert a2[1].fields["coupon_name"] == "5小时券"

    # 3) With 张: must NOT be eaten by shorthand netfee exchange regex!
    a3 = extract_composite_actions("28535195核销一张20补5小时")
    assert [a.intent for a in a3] == ["yinxing_cancel_coupon", "yinxing_issue_coupon"]
    assert a3[0].fields["coupon_keyword"] == "20"
    assert a3[0].fields["quantity"] == "1"
    assert a3[1].fields["coupon_name"] == "5小时券"

    # 4) Cancel 20 + issue 通宵 / 夜机 / 早鸟 / 早机 / 早包
    for kw, expected_cname in [
        ("通宵", "通宵券"),
        ("夜机", "夜机券"),
        ("早包", "早包券"),
        ("早鸟", "早鸟券"),
        ("早机", "早机券"),
    ]:
        acts = extract_composite_actions(f"28535195核销「20」补{kw}")
        assert [a.intent for a in acts] == ["yinxing_cancel_coupon", "yinxing_issue_coupon"], kw
        assert acts[0].fields["coupon_keyword"] == "20"
        assert acts[1].fields["coupon_name"] == expected_cname

        single = extract_composite_actions(f"28535195补两张{kw}")
        assert [a.intent for a in single] == ["yinxing_issue_coupon"], kw
        assert single[0].fields["coupon_name"] == expected_cname
        assert single[0].fields["quantity"] == "2"

    # 5) 2小时 / 三小时 single issues
    h2 = extract_composite_actions("28535195补2小时")
    assert [a.intent for a in h2] == ["yinxing_issue_coupon"]
    assert h2[0].fields["coupon_name"] == "2小时券"

    h3 = extract_composite_actions("28535195补三小时")
    assert [a.intent for a in h3] == ["yinxing_issue_coupon"]
    assert h3[0].fields["coupon_name"] == "3小时券"

    # 6) 7B hallucination rescue: if 7B mistakes '核销「20」补5小时' for netfee(money='5')
    rescued = merge_llm_with_deterministic_actions(
        [PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": "28535195", "money": "5"})],
        "28535195核销「20」 补5小时",
    )
    assert [a.intent for a in rescued] == ["yinxing_cancel_coupon", "yinxing_issue_coupon"]
    assert rescued[0].fields["coupon_keyword"] == "20"
    assert rescued[1].fields["coupon_name"] == "5小时券"

    # 6b) 7B swapped/copied coupon_keyword rescue (observed live on Qwen2.5-VL-7B: put '早包' into cancel!)
    rescued_swap = merge_llm_with_deterministic_actions(
        [
            PlannedAction(intent="yinxing_cancel_coupon", fields={"uid": "28535195", "coupon_keyword": "早包"}),
            PlannedAction(intent="yinxing_issue_coupon", fields={"uid": "28535195", "coupon_name": "早包券"}),
        ],
        "28535195核销「20」补早包",
    )
    assert [a.intent for a in rescued_swap] == ["yinxing_cancel_coupon", "yinxing_issue_coupon"]
    assert rescued_swap[0].fields["coupon_keyword"] == "20"
    assert rescued_swap[1].fields["coupon_name"] == "早包券"

    # 7) Must NOT break '28535195扣20网费' (still netfee deduction!)
    ded = extract_composite_actions("28535195扣20网费")
    assert [a.intent for a in ded] == ["yinxing_netfee_adjust"]
    assert ded[0].fields["money"] == "-20"

    # 8) Preview / dry-run simulator shows progressive queries & dual-pool rules cleanly
    settings = load_settings()
    issue_flow = next(f for f in settings.action_flows if f.name == "yinxing_issue_coupon")
    cancel_flow = next(f for f in settings.action_flows if f.name == "yinxing_cancel_coupon")
    sim_i = simulate_flow_plan(issue_flow, {"store_keyword": "南岭汇佳店", "uid": "28535195", "coupon_name": "5小时券"})
    sim_c = simulate_flow_plan(cancel_flow, {"store_keyword": "南岭汇佳店", "uid": "28535195", "coupon_keyword": "20"})
    iss_step = next(s for s in sim_i["steps"] if s["type"] == "select_yinxing_issue_coupon")
    can_step = next(s for s in sim_c["steps"] if s["type"] == "select_yinxing_cancel_coupons")
    assert iss_step["search_queries"] == ["5小时", "五小时", "小时"]
    assert "仅限子门店" in iss_step["pool"]
    assert len(can_step["pools"]) == 2


def test_semantic_dedup_does_not_swallow_distinct_short_coupon_requests_for_same_uid(tmp_path: Path) -> None:
    from src.storage.db import StateStore

    store = StateStore(tmp_path / "dedup_test.db")
    store.record_message(
        msg_hash="h1",
        session_name="【VIP】【深圳BE电竞】售后群",
        session_type="group",
        sender_name="客服",
        carrier_type="text",
        content_preview="28985883补通宵",
        msg_time="2026-12-20 19:00:00",
        status="shadow_ready",
    )
    # Distinct short coupon commands for same UID must NOT be treated as OCR duplicates
    assert store.has_recent_similar_message("【VIP】【深圳BE电竞】售后群", "28985883补夜机") is False
    assert store.has_recent_similar_message("【VIP】【深圳BE电竞】售后群", "28985883补早鸟") is False
    assert store.has_recent_similar_message("【VIP】【深圳BE电竞】售后群", "28985883补早机") is False
    # Identical text IS still deduped
    assert store.has_recent_similar_message("【VIP】【深圳BE电竞】售后群", "28985883补通宵") is True

    # Real OCR 1-char jitter on longer message IS still deduped
    store.record_message(
        msg_hash="h2",
        session_name="【VIP】【深圳BE电竞】售后群",
        session_type="group",
        sender_name="客服",
        carrier_type="text",
        content_preview="28991781补9元网费",
        msg_time="2026-12-20 19:01:00",
        status="shadow_ready",
    )
    assert store.has_recent_similar_message("【VIP】【深圳BE电竞】售后群", "28991781夜9元网费") is True
    store.close()
