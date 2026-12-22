"""Dynamic step-based Web action flow compiler and runner (backed by config/action_flows.yaml)."""

from __future__ import annotations

import re
import time
from typing import Any

from src.brain.coupon_matcher import (
    ExistingCouponRow,
    IssueCouponCandidate,
    build_create_coupon_suggestion,
    build_issue_search_queries,
    match_existing_coupons_to_cancel,
    select_issue_coupon_candidate,
)
from src.brain.models import ActionResult
from src.brain.store_resolver import StoreCandidate, StoreClues, StoreResolver
from src.config import ActionFlowConfig
from src.web_actions.browser import ActionExecutionContext
from src.web_actions.registry import ActionRegistry

MUSTACHE_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")


def render_mustache(template: str, variables: dict[str, Any]) -> str:
    if not template:
        return ""

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        val = variables.get(key)
        return "" if val is None else str(val)

    return MUSTACHE_RE.sub(_sub, template)


def _resolve_value(template: str, variables: dict[str, Any], default_value: str = "") -> str:
    rendered = render_mustache(template, variables).strip()
    if not rendered and default_value:
        return render_mustache(default_value, variables).strip()
    return rendered


def simulate_flow_plan(
    flow: ActionFlowConfig,
    fields: dict[str, Any],
    *,
    base_url: str = "http://8.156.41.136:8445",
) -> dict[str, Any]:
    """Preview resolved step inputs and summary template without launching a browser."""
    variables: dict[str, Any] = {"base_url": base_url.rstrip("/"), **fields}
    planned_steps: list[dict[str, Any]] = []
    for idx, step in enumerate(flow.steps, start=1):
        entry: dict[str, Any] = {
            "index": idx,
            "type": step.type,
            "label": step.label or step.type,
        }
        if step.type == "goto":
            entry["resolved_url"] = render_mustache(step.url, variables)
        elif step.type == "fill":
            entry["selector"] = step.selector
            entry["resolved_value"] = _resolve_value(step.value, variables, step.default_value)
        elif step.type == "click":
            entry["selector"] = step.selector
            entry["is_final_submit"] = step.is_final_submit
            if step.accept_dialog:
                entry["accept_dialog"] = True
        elif step.type == "dblclick":
            entry["selector"] = step.selector
        elif step.type == "select_option":
            entry["selector"] = step.selector
            entry["resolved_option"] = _resolve_value(step.value, variables, step.default_value)
        elif step.type == "select_yinxing_store":
            raw_clues = fields.get("_store_clues")
            if isinstance(raw_clues, dict) and raw_clues.get("search_queries"):
                entry["search_queries"] = raw_clues["search_queries"]
                entry["brand"] = raw_clues.get("brand", "")
                entry["city"] = raw_clues.get("city", "")
                entry["branch_source"] = raw_clues.get("branch_source", "")
            else:
                q = _resolve_value(step.value or "{{store_keyword}}", variables, step.default_value)
                entry["search_queries"] = [q] if q else []
            variables.setdefault("matched_store_name", variables.get("store_keyword", "<目标门店>"))
            variables.setdefault("matched_mch_id", "<商户ID>")
        elif step.type == "select_yinxing_cancel_coupons":
            kw_str = _resolve_value(step.value or "{{coupon_keyword}}", variables, step.default_value)
            qty_str = _resolve_value("{{quantity}}", variables, "1")
            entry["coupon_keyword"] = kw_str
            entry["target_quantity"] = qty_str
            entry["pools"] = ["子门店(查询门店优惠券)", "主连锁(查询主连锁优惠券)"]
            entry["match_columns"] = "仅按「优惠券名称 + 面额 + 状态=待使用」模糊匹配（避免2026日期误命中）"
            variables.setdefault("quantity", qty_str)
            variables.setdefault("matched_coupon_name", kw_str or "<待使用券>")
            variables.setdefault("matched_coupon_pool", "子门店/主连锁")
        elif step.type == "select_yinxing_issue_coupon":
            cname_str = _resolve_value(step.value or "{{coupon_name}}", variables, step.default_value)
            entry["coupon_name"] = cname_str
            entry["search_queries"] = build_issue_search_queries(cname_str)
            entry["pool"] = "仅限子门店(查询子门店优惠券)"
            entry["rules"] = "排除限领/过期券；多券默认选全区域；无合适券转人工并附新建全区域券草案"
            variables.setdefault("matched_issue_coupon_name", cname_str or "<子门店全区域可发券>")
            variables.setdefault("quantity", str(variables.get("quantity") or "1"))
        elif step.type == "clear_yinxing_netfee_balances":
            scope = _resolve_value(step.value or "{{clear_scope}}", variables, step.default_value or "all") or "all"
            p_amt = str(variables.get("principal_amount") or "").strip()
            entry["clear_scope"] = scope
            if p_amt:
                entry["principal_amount"] = p_amt
            if scope == "principal":
                plan_desc = f"仅清除本金{f' {p_amt} 元' if p_amt else '（全部本金）'}"
            elif scope == "gift":
                plan_desc = "仅扣除全部赠送网费（补网费填入负赠送余额）"
            else:
                plan_desc = "清除全部本金（清除本金+确认弹窗）+ 扣除全部赠送网费（补网费填入负赠送余额）"
            entry["plan"] = plan_desc
            variables.setdefault("clear_summary", plan_desc)
        elif step.type == "select_yinxing_deduct_coupons":
            dkw = _resolve_value(step.value or "{{deduct_keyword}}", variables, step.default_value)
            entry["deduct_keyword"] = dkw
            entry["rules"] = (
                f"点击「选择清除」打开抵扣券明细弹窗，按关键词「{dkw}」筛选勾选对应抵扣券"
                if dkw
                else "点击「选择清除」打开抵扣券明细弹窗，默认全选全部抵扣券并在确认清除前刹车待核对"
            )
            variables.setdefault(
                "matched_deduct_summary",
                f"匹配「{dkw}」的抵扣券" if dkw else "弹窗内已选抵扣券",
            )
        elif step.type == "check_coupon_checkboxes":
            qty_str = _resolve_value(step.value or "{{quantity}}", variables, step.default_value or "1")
            entry["selector"] = step.selector
            entry["target_quantity"] = qty_str
            variables.setdefault("quantity", qty_str)
        elif step.type == "compute_points_input":
            entry["selector"] = step.selector
            entry["points_delta"] = str(variables.get("points_delta") or "")
            entry["target_points"] = str(variables.get("target_points") or "")
            if variables.get("target_points"):
                variables.setdefault("points_change_desc", f"改为 {variables['target_points']} 积分")
            elif variables.get("points_delta"):
                d_s = str(variables["points_delta"]).strip()
                variables.setdefault(
                    "points_change_desc",
                    f"扣除 {d_s[1:]} 积分" if d_s.startswith("-") else f"补发 {d_s.lstrip('+')} 积分",
                )
            else:
                variables.setdefault("points_change_desc", "调整积分")
        elif step.type == "press":
            entry["selector"] = step.selector
            entry["key"] = step.key
        elif step.type == "wait_selector":
            entry["selector"] = step.selector
            entry["timeout_ms"] = step.timeout_ms
        elif step.type == "wait_ms":
            entry["ms"] = step.ms
        elif step.type == "extract_text":
            entry["selector"] = step.selector
            entry["save_as"] = step.save_as
            if step.save_as:
                variables.setdefault(step.save_as, f"<模拟抓取:{step.save_as}>")
        elif step.type == "screenshot":
            entry["label"] = step.label or f"{flow.name}_step_{idx}"
        planned_steps.append(entry)

    preview_summary = render_mustache(flow.summary_template, variables)
    return {
        "flow_name": flow.name,
        "risk_level": flow.risk_level,
        "steps": planned_steps,
        "preview_summary": preview_summary,
    }


def _select_option_smart(page: Any, selector: str, target_text: str) -> str:
    """Select dropdown option by exact label/value first, then fuzzy label contains match."""
    loc = page.locator(selector).first
    try:
        loc.select_option(label=target_text)
        return target_text
    except Exception:
        pass

    try:
        loc.select_option(value=target_text)
        return target_text
    except Exception:
        pass

    # Fuzzy match against available <option> texts (e.g. "黄金" -> "黄金会员")
    if hasattr(loc, "evaluate"):
        matched_label = loc.evaluate(
            """(sel, needle) => {
                const n = String(needle || '').trim().toLowerCase();
                for (const opt of sel.options) {
                    const t = (opt.textContent || '').trim();
                    if (t && (t.toLowerCase().includes(n) || n.includes(t.toLowerCase()))) {
                        sel.value = opt.value;
                        sel.dispatchEvent(new Event('change', { bubbles: true }));
                        return t;
                    }
                }
                return null;
            }""",
            target_text,
        )
        if matched_label:
            return str(matched_label)

    raise RuntimeError(f"下拉框 [{selector}] 中未找到匹配选项: {target_text}")


def _read_yinxing_store_candidates(page: Any) -> list[StoreCandidate]:
    """Read visible store rows (including online green dot status) from Yinxing #ncj-store-table."""
    if not hasattr(page, "evaluate"):
        return []
    rows = page.evaluate(
        """() => {
            const trs = document.querySelectorAll('#ncj-store-table tbody tr[data-idx]');
            return Array.from(trs).map(tr => {
                const tds = tr.querySelectorAll('td');
                const dot = tr.querySelector('span.st-dot');
                return {
                    row_index: Number(tr.dataset.idx || 0),
                    is_online: !!(dot && dot.classList.contains('on')),
                    server_id: (tds[1]?.textContent || '').trim(),
                    mch_id: (tds[2]?.textContent || '').trim(),
                    name: (tds[3]?.textContent || '').trim(),
                    city: (tds[4]?.textContent || '').trim(),
                };
            });
        }"""
    )
    if not isinstance(rows, list):
        return []
    return [StoreCandidate.model_validate(r) for r in rows]


def _execute_select_yinxing_store(
    page: Any,
    ctx: ActionExecutionContext,
    variables: dict[str, Any],
    fallback_query: str,
) -> tuple[StoreCandidate | None, str, dict[str, Any]]:
    """Run progressive search cascade in Yinxing store filter and safely disambiguate candidates."""
    resolver = StoreResolver(ctx.settings.store_aliases, ctx.settings.store_catalog)
    raw_clues = variables.get("_store_clues")
    if isinstance(raw_clues, dict):
        clues = StoreClues.model_validate(raw_clues)
    else:
        clues = resolver.resolve_clues(
            session_name=ctx.session_name,
            sender_name="",
            text="",
            llm_store_keyword=fallback_query,
        )

    queries = list(clues.search_queries)
    if fallback_query and fallback_query not in queries:
        queries.append(fallback_query)
    if not queries:
        return None, "未能提取到任何门店搜索关键词（群名、群昵称和正文均无门店线索）", {}

    # Wait for Yinxing's async GET /api/account/stores (12k+ stores) to finish populating #ncj-store-table
    # BEFORE filling input[data-top="mch_id"], otherwise loadStores() finishes mid-search and overwrites the filter!
    if hasattr(page, "locator"):
        try:
            page.locator("#ncj-store-table tbody tr[data-idx]").first.wait_for(
                state="attached",
                timeout=10000,
            )
        except Exception:
            pass

    # Clear stale server_id so previous selections do not pollute filtering
    try:
        page.locator('input[data-top="server_id"]').first.fill("")
    except Exception:
        pass

    last_reason = ""
    last_candidates: list[dict[str, Any]] = []
    tried_queries: list[str] = []

    for q in queries:
        tried_queries.append(q)
        page.locator('input[data-top="mch_id"]').first.fill(q)
        # Wait for Yinxing's instant filter + online-status probe (220ms debounce)
        time.sleep(0.55)
        candidates = _read_yinxing_store_candidates(page)
        # Defense against late loadStores() render overwriting our filter mid-sleep:
        # if searching an exact numeric mch_id returned >20 unfiltered rows (or 0 rows on first try), re-apply once!
        if re.fullmatch(r"\d{4,7}", q.strip()) and (
            len(candidates) > 20
            or (len(candidates) == 0 and len(tried_queries) == 1)
            or (
                clues.explicit_mch_id
                and q.strip() == clues.explicit_mch_id
                and not any(c.mch_id.strip() == clues.explicit_mch_id for c in candidates)
            )
        ):
            time.sleep(0.6)
            page.locator('input[data-top="mch_id"]').first.fill("")
            page.locator('input[data-top="mch_id"]').first.fill(q)
            time.sleep(0.55)
            candidates = _read_yinxing_store_candidates(page)
        if not candidates:
            last_reason = f"搜索「{q}」无命中门店"
            continue

        result = resolver.disambiguate(clues, candidates, query_used=q)
        last_reason = result.reason
        last_candidates = result.candidates

        if result.status == "matched" and result.selected is not None:
            sel = result.selected
            page.locator(f'#ncj-store-table tbody tr[data-idx="{sel.row_index}"]').first.click()
            time.sleep(0.15)
            return sel, result.reason, {
                "query_used": q,
                "tried_queries": tried_queries,
                "selected": sel.model_dump(),
                "candidates": result.candidates,
            }

        if result.status == "ambiguous":
            return None, result.reason, {
                "status": "ambiguous",
                "query_used": q,
                "tried_queries": tried_queries,
                "candidates": result.candidates,
            }

    return None, f"渐进搜索 {tried_queries} 均未能唯一确定门店：{last_reason}", {
        "status": "not_found",
        "tried_queries": tried_queries,
        "candidates": last_candidates,
    }


def _wait_yinxing_button_idle(page: Any, btn_text: str, timeout_ms: int = 12000) -> None:
    """Wait for Yinxing's withBusy(btn, ...) async query to complete on real Playwright pages."""
    if not hasattr(page, "wait_for_function"):
        return
    time.sleep(0.25)
    try:
        page.wait_for_function(
            """(txt) => {
                const btns = Array.from(document.querySelectorAll('.classic-main button.btn'));
                const target = btns.find(b => (b.textContent || '').includes(txt));
                if (!target) return true;
                return !target.disabled && !target.classList.contains('busy');
            }""",
            arg=btn_text,
            timeout=timeout_ms,
        )
    except Exception:
        pass
    time.sleep(0.2)


def _read_yinxing_cancel_coupon_rows(page: Any, pool: str) -> list[ExistingCouponRow]:
    """Read customer existing coupon rows from Yinxing `?page=优惠券` using real header columns."""
    if not hasattr(page, "evaluate"):
        return []
    raw_rows = page.evaluate(
        """() => {
            const table = document.querySelector('.classic-main .tbl');
            if (!table) return [];
            const ths = Array.from(table.querySelectorAll('thead th')).map(th => (th.textContent || '').trim());
            const findCol = (patterns, fallbackIdx) => {
                for (let i = 0; i < ths.length; i++) {
                    if (patterns.some(p => ths[i].includes(p))) return i;
                }
                return fallbackIdx;
            };
            const colGrant = findCol(['领取/发放', '领取时间', '发放时间'], 1);
            const colExpire = findCol(['过期时间', '有效'], 2);
            const colName = findCol(['优惠券名称', '券名称', '名称'], 4);
            const colFace = findCol(['面额', '金额'], 5);
            const colStore = findCol(['领取门店', '门店'], 8);
            const colStatus = findCol(['状态'], 11);
            const colRemark = findCol(['备注'], 12);

            const trs = table.querySelectorAll('tbody tr[data-cid]');
            return Array.from(trs).map(tr => {
                const tds = Array.from(tr.querySelectorAll('td'));
                const getTxt = (idx) => (idx >= 0 && idx < tds.length ? (tds[idx].textContent || '').trim() : '');
                const chk = tr.querySelector('.cp-chk');
                return {
                    cid: (tr.dataset.cid || (chk ? chk.value : '') || '').trim(),
                    grant_time: getTxt(colGrant),
                    expire_time: getTxt(colExpire),
                    name: getTxt(colName),
                    face_value: getTxt(colFace),
                    store_name: getTxt(colStore),
                    status: getTxt(colStatus),
                    remark: getTxt(colRemark),
                };
            }).filter(r => r.cid || r.name);
        }"""
    )
    if not isinstance(raw_rows, list):
        return []
    out: list[ExistingCouponRow] = []
    for item in raw_rows:
        if isinstance(item, dict):
            out.append(ExistingCouponRow.model_validate({**item, "pool": pool}))
    return out


def _execute_select_yinxing_cancel_coupons(
    page: Any,
    coupon_keyword: str,
    target_qty: int,
    timeout_ms: int = 15000,
) -> tuple[bool, str, dict[str, Any]]:
    """Query sub-store first, then auto-fallback to main-chain; column-match ONLY on name+face+待使用."""
    # Clear Yinxing's full-row keyword filter box so dates like 2026-12-20 never interfere
    try:
        page.locator('label.ifield:has-text("关键词") input').first.fill("")
    except Exception:
        pass

    pool_attempts: list[tuple[str, str, str]] = [
        ("sub", "子门店", "查询门店优惠券"),
        ("main", "主连锁", "查询主连锁优惠券"),
    ]
    pool_summaries: list[str] = []
    pool_details: dict[str, Any] = {}

    for pool_key, pool_label, btn_text in pool_attempts:
        page.locator(f'.classic-main button.btn:has-text("{btn_text}")').first.click()
        _wait_yinxing_button_idle(page, btn_text, timeout_ms=timeout_ms)
        rows = _read_yinxing_cancel_coupon_rows(page, pool_key)
        res = match_existing_coupons_to_cancel(rows, coupon_keyword, target_qty)
        pool_details[pool_key] = {
            "pool_label": pool_label,
            "total_rows": len(rows),
            "status": res.status,
            "matched_count": res.matched_count,
            "reason": res.reason,
            "candidates": res.candidates,
        }

        if res.status == "matched" and len(res.selected) >= target_qty:
            selected_cids: list[str] = []
            for row in res.selected[:target_qty]:
                cid = row.cid.strip()
                page.locator(f'.classic-main tbody tr[data-cid="{cid}"] .cp-chk').first.click()
                selected_cids.append(cid)
            return True, f"【{pool_label}】{res.reason}", {
                "pool": pool_key,
                "pool_label": pool_label,
                "matched_coupon_name": res.selected[0].name,
                "selected_cids": selected_cids,
                "checked_count": len(selected_cids),
                "pools": pool_details,
            }

        if res.status == "ambiguous":
            return False, f"【{pool_label}】{res.reason}", {
                "status": "ambiguous",
                "pool": pool_key,
                "pools": pool_details,
            }

        pool_summaries.append(f"{pool_label}：{res.reason}")

    combined_err = (
        f"子门店与主连锁均未找到足够可核销的待使用券「{coupon_keyword}」(目标 {target_qty} 张)："
        + "；".join(pool_summaries)
        + "。已中止后续操作并转人工！"
    )
    return False, combined_err, {
        "status": "insufficient_or_not_found",
        "pools": pool_details,
    }


def _read_yinxing_issue_candidates(page: Any, query_used: str) -> list[IssueCouponCandidate]:
    """Read sub-store issue candidates from Yinxing `?page=发券` left table (`tr[data-issue-cand]`)."""
    if not hasattr(page, "evaluate"):
        return []
    raw_rows = page.evaluate(
        """() => {
            const trs = document.querySelectorAll('.classic-main tr[data-issue-cand]');
            return Array.from(trs).map(tr => {
                const tds = Array.from(tr.querySelectorAll('td'));
                return {
                    row_index: Number(tr.dataset.issueCand || 0),
                    id: (tds[0]?.textContent || '').trim(),
                    type: (tds[1]?.textContent || '').trim(),
                    name: (tds[2]?.textContent || '').trim(),
                    limit: (tds[3]?.textContent || '').trim(),
                };
            }).filter(r => r.id || r.name);
        }"""
    )
    if not isinstance(raw_rows, list):
        return []
    out: list[IssueCouponCandidate] = []
    for item in raw_rows:
        if isinstance(item, dict):
            out.append(IssueCouponCandidate.model_validate({**item, "query_used": query_used}))
    return out


def _execute_select_yinxing_issue_coupon(
    page: Any,
    coupon_name: str,
    timeout_ms: int = 12000,
) -> tuple[bool, str, dict[str, Any]]:
    """Progressive sub-store-ONLY search (`查询子门店优惠券`), filter limited/expired, prefer exact zone > 全区域 > generic.

    If keyword searches return 0 eligible matches, appends one final empty-keyword (`""`) query
    to scan the store's full sub-store coupon list locally so non-standard names are never missed.
    """
    from src.brain.coupon_matcher import extract_zone_markers

    queries = build_issue_search_queries(coupon_name)
    if not queries:
        return False, "缺少要发放的优惠券名称关键词", {"status": "empty_keyword"}
    # Append empty-string full-list fallback at the very end (only reached if all keyword queries fail)
    search_plan = [*queries, ""]
    immediate_tier = 4 if extract_zone_markers(coupon_name) else 3

    tried_queries: list[str] = []
    all_rejected: list[dict[str, Any]] = []
    seen_rej_ids: set[str] = set()
    best_fallback: tuple[int, str, Any] | None = None  # (area_tier, query, IssueSelectResult)
    last_query_run = "__unset__"

    for q in search_plan:
        # Only run the final empty-keyword full scan if NO match was found by keyword queries yet
        if q == "" and best_fallback is not None:
            break
        tried_queries.append(q if q else "<子门店全量>")
        last_query_run = q
        page.locator('label.ifield:has-text("优惠券名") input').first.fill(q)
        # Strictly SUB-STORE ONLY (坑 3: 发券只发子门店券，绝不查主门店！)
        page.locator('.classic-main button.btn:has-text("查询子门店优惠券")').first.click()
        _wait_yinxing_button_idle(page, "查询子门店优惠券", timeout_ms=timeout_ms)

        cands = _read_yinxing_issue_candidates(page, q)
        res = select_issue_coupon_candidate(cands, coupon_name)

        for rej in res.rejected:
            rid = str(rej.get("id") or rej.get("name") or "")
            if rid not in seen_rej_ids:
                seen_rej_ids.add(rid)
                all_rejected.append({**rej, "query": q or "<全量>"})

        if res.status == "matched" and res.selected is not None:
            top_tier = int(res.eligible[0].get("area_tier", 2)) if res.eligible else 2
            if top_tier >= immediate_tier:
                # Found ideal match (exact requested zone Tier 4, or explicit 全区域 Tier 3 when no zone requested)
                sel = res.selected
                page.locator(f'tr[data-issue-cand="{sel.row_index}"]').first.dblclick()
                return True, res.reason, {
                    "query_used": q or "<子门店全量>",
                    "tried_queries": tried_queries,
                    "selected": sel.model_dump(),
                    "eligible": res.eligible,
                    "rejected": all_rejected,
                }
            # Remember highest-tier fallback (e.g. Tier 3 全区域 beats Tier 2 generic) while checking remaining queries
            if best_fallback is None or top_tier > best_fallback[0]:
                best_fallback = (top_tier, q, res)

    if best_fallback is not None:
        _, fb_q, fb_res = best_fallback
        sel = fb_res.selected
        if last_query_run != fb_q:
            # Re-run the fallback query so tr[data-issue-cand] DOM matches sel.row_index!
            page.locator('label.ifield:has-text("优惠券名") input').first.fill(fb_q)
            page.locator('.classic-main button.btn:has-text("查询子门店优惠券")').first.click()
            _wait_yinxing_button_idle(page, "查询子门店优惠券", timeout_ms=timeout_ms)
            cands_refetch = _read_yinxing_issue_candidates(page, fb_q)
            refetched = select_issue_coupon_candidate(cands_refetch, coupon_name)
            if refetched.status == "matched" and refetched.selected is not None:
                sel = refetched.selected
        page.locator(f'tr[data-issue-cand="{sel.row_index}"]').first.dblclick()
        return True, fb_res.reason, {
            "query_used": fb_q or "<子门店全量>",
            "tried_queries": tried_queries,
            "selected": sel.model_dump(),
            "eligible": fb_res.eligible,
            "rejected": all_rejected,
        }

    suggestion = build_create_coupon_suggestion(coupon_name)
    rej_preview = "；".join(f"「{r['name']}」({r['reason']})" for r in all_rejected[:5])
    err = (
        f"子门店渐进搜索 {tried_queries} 未找到符合条件的可发券「{coupon_name}」"
        f"（规则：仅子门店券、有效期内、不限领、多券默认全区域）。"
        + (f"已过滤候选：{rej_preview}。" if rej_preview else "子门店返回 0 条候选。")
        + f" {suggestion.get('hint', '')}"
    )
    return False, err.strip(), {
        "status": "need_create_or_human",
        "tried_queries": tried_queries,
        "rejected": all_rejected,
        "create_suggestion": suggestion,
    }


def _fmt_money_amount(val: float) -> str:
    """Format yuan float cleanly without trailing zeros (e.g. 25.50 -> '25.5', 18.00 -> '18')."""
    rounded = round(float(val), 2)
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def parse_member_balances_from_logs(log_lines: list[str], uid: str = "") -> tuple[float | None, float | None]:
    """Parse (principal/本金, gift/赠送) balances from Yinxing `会员信息查询` SSE log lines.

    Expected Yinxing format (tools_router.py:348-349):
        '✅ UID:28535195 | ... | 本金:25.50 | 赠送:18.00 | 积分:300 | ...'
    """
    candidates = [ln for ln in log_lines if "本金" in ln and "赠送" in ln]
    if uid:
        uid_matched = [ln for ln in candidates if uid in ln]
        if uid_matched:
            candidates = uid_matched
    for ln in candidates:
        m_p = re.search(r"本金\s*[:：]\s*(-?\d+(?:\.\d+)?)", ln)
        m_g = re.search(r"赠送\s*[:：]\s*(-?\d+(?:\.\d+)?)", ln)
        if m_p and m_g:
            try:
                return float(m_p.group(1)), float(m_g.group(1))
            except ValueError:
                continue
    return None, None


_YINXING_WRITE_API_PATHS = (
    "/api/tools/netfee/topup",
    "/api/tools/netfee/auto",
    "/api/coupons/issue-send",
    "/api/coupons/cancel",
    "/api/tools/member/update-level",
    "/api/tools/member/update-points",
    "/api/tools/member/del-money",
    "/api/tools/member/clear-treat",
    "/api/tools/member/unbind",
    "/api/tools/member/clear-coupons",
    "/api/tools/member/clear-coupons-selected",
    "/api/tools/member/close-user",
    "/api/tools/member/egg-adjust",
)

_YINXING_LOG_ERR_TOKENS = (
    "❌",
    "失败",
    "异常",
    "余额不足",
    "积分不足",
    "会员不存在",
    "非法会员",
    "未找到",
    "登录已过期",
    "登录态",
    "跳回登录页",
    "请求失败",
    "错误",
    "无权限",
)
_YINXING_LOG_OK_TOKENS = ("✅", "成功", "清零完成", "选择清除完成", "没有可清零")


def _read_yinxing_log_entries(page: Any) -> list[dict[str, Any]]:
    """Read `.log-body .log-line` entries (newest first) with CSS error/warn class metadata."""
    if hasattr(page, "evaluate"):
        try:
            res = page.evaluate(
                """() => {
                    const els = document.querySelectorAll('.log-body .log-line');
                    return Array.from(els).slice(0, 20).map(e => ({
                        text: (e.textContent || '').trim(),
                        is_err: e.classList.contains('err'),
                        is_warn: e.classList.contains('warn'),
                    })).filter(x => x.text);
                }"""
            )
            if isinstance(res, list):
                return [item for item in res if isinstance(item, dict) and item.get("text")]
        except Exception:
            pass
    return []


def _read_yinxing_error_toasts(page: Any) -> list[str]:
    """Read visible Yinxing red error toast notifications (`.ncj-toast.err`)."""
    if hasattr(page, "evaluate"):
        try:
            res = page.evaluate(
                """() => {
                    const els = document.querySelectorAll('.ncj-toast.err, .toast.err');
                    return Array.from(els).map(e => (e.textContent || '').replace(/看日志$/g, '').trim()).filter(Boolean);
                }"""
            )
            if isinstance(res, list):
                return [str(x) for x in res if str(x).strip()]
        except Exception:
            pass
    return []


def evaluate_yinxing_api_payload(
    status_code: int,
    payload: Any,
    *,
    url: str = "",
) -> tuple[bool, bool, str]:
    """Strictly verify a Yinxing backend HTTP response.

    Returns ``(ok, login_expired, message)``.
    Crucially checks per-UID ``results[*].ok`` AND ``fail_count == 0`` because Yinxing routers
    often return top-level ``{"ok": true, "results": [{"uid": "...", "ok": false, "msg": "..."}]}``.
    """
    if status_code == 401:
        return False, True, "银杏网页版登录态已失效 (HTTP 401)"
    if status_code >= 400:
        detail = ""
        if isinstance(payload, dict):
            detail = str(payload.get("detail") or payload.get("message") or payload.get("msg") or "").strip()
        elif isinstance(payload, str):
            detail = payload.strip()[:160]
        return False, False, f"银杏接口返回异常 (HTTP {status_code})：{detail or url}"

    if not isinstance(payload, dict):
        return False, False, f"银杏接口返回非 JSON 响应：{str(payload)[:120]}"

    # 1) Check batch per-UID results list (netfee/topup, update-level, del-money, unbind, clear-treat, etc.)
    results = payload.get("results")
    if isinstance(results, list) and results:
        failed_parts: list[str] = []
        ok_parts: list[str] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            uid_s = str(item.get("uid") or "").strip()
            msg_s = str(item.get("msg") or item.get("message") or item.get("error") or item.get("text") or "").strip()
            prefix = f"会员[{uid_s}]" if uid_s else "项"
            if item.get("ok") is False:
                failed_parts.append(f"{prefix}：{msg_s or '执行失败'}")
            else:
                ok_parts.append(f"{prefix}{('：' + msg_s) if msg_s else '成功'}")
        if failed_parts:
            prefix_ok = f"（另有 {len(ok_parts)} 项成功）" if ok_parts else ""
            return False, False, f"银杏后台执行失败：{'; '.join(failed_parts)}{prefix_ok}"
        return True, False, "；".join(ok_parts) or "操作成功"

    # 2) Check coupon clear counts (`clear-coupons`, `clear-coupons-selected`)
    if "fail_count" in payload and int(payload.get("fail_count") or 0) > 0:
        ok_c = int(payload.get("ok_count") or 0)
        fail_c = int(payload.get("fail_count") or 0)
        return False, False, f"银杏后台清除抵扣券部分失败：成功 {ok_c} 张，失败 {fail_c} 张"

    # 3) Check top-level ok flag (issue-send, cancel, update-points, etc.)
    raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
    msg = str(
        payload.get("message")
        or payload.get("msg")
        or payload.get("detail")
        or raw.get("message")
        or raw.get("msg")
        or ""
    ).strip()
    if payload.get("ok") is False:
        return False, False, f"银杏后台返回失败：{msg or '未知错误'}"
    if "ok_count" in payload and not msg:
        ok_c = int(payload.get("ok_count") or 0)
        tot_m = payload.get("total_money", 0)
        msg = f"清除完成：成功 {ok_c} 张，共 {tot_m} 元" if ok_c > 0 else "该会员当前没有可清零的抵扣券"
    return True, False, msg or "操作成功"


def evaluate_yinxing_log_and_toast(
    new_logs: list[dict[str, Any]],
    error_toasts: list[str],
    *,
    fallback_log_text: str = "",
) -> tuple[bool | None, str]:
    """Inspect newly emitted Yinxing SSE `.log-line` entries and `.ncj-toast.err` popups.

    Returns ``(True | False | None, message)``.
    """
    if error_toasts:
        return False, f"银杏页面报错弹窗：{error_toasts[0]}"

    for entry in new_logs:
        txt = str(entry.get("text") or "").strip()
        if not txt:
            continue
        if entry.get("is_err") or any(tok in txt for tok in _YINXING_LOG_ERR_TOKENS):
            return False, txt
    for entry in new_logs:
        txt = str(entry.get("text") or "").strip()
        if txt and any(tok in txt for tok in _YINXING_LOG_OK_TOKENS):
            return True, txt

    fb = (fallback_log_text or "").strip()
    if fb:
        if any(tok in fb for tok in _YINXING_LOG_ERR_TOKENS):
            return False, fb
        if any(tok in fb for tok in _YINXING_LOG_OK_TOKENS):
            return True, fb
    return None, fb


def _click_and_verify_yinxing_submit(
    page: Any,
    selector: str,
    *,
    accept_dialog: bool = False,
    busy_btn_text: str = "",
    timeout_ms: int = 15000,
) -> dict[str, Any]:
    """Click a Yinxing write-submit button and verify execution via 3 independent layers:
    1) Intercepted backend HTTP response (`/api/tools/*`, `/api/coupons/*`)
    2) Newly arrived SSE `.log-body .log-line` entry (checking `.err` class / ❌ / ✅)
    3) Frontend `.ncj-toast.err` error popup
    """
    is_real_playwright = hasattr(page, "on") and hasattr(page, "remove_listener") and hasattr(page, "evaluate")
    if not is_real_playwright:
        if accept_dialog and hasattr(page, "once"):
            page.once("dialog", lambda dialog: dialog.accept())
        page.locator(selector).first.click()
        return {"ok": True, "verified": False, "source": "mock_no_http", "message": "", "login_expired": False}

    before_entries = _read_yinxing_log_entries(page)
    before_top = before_entries[0]["text"] if before_entries else ""
    before_count = len(before_entries)
    captured_resps: list[dict[str, Any]] = []

    def _on_response(resp: Any) -> None:
        try:
            req = getattr(resp, "request", None)
            method = str(getattr(req, "method", "") or "").upper()
            url = str(getattr(resp, "url", "") or "")
            if method != "POST":
                return
            if not any(p in url for p in _YINXING_WRITE_API_PATHS):
                return
            status = int(getattr(resp, "status", 0) or 0)
            try:
                body = resp.json()
            except Exception:
                try:
                    body = resp.text()
                except Exception:
                    body = ""
            captured_resps.append({"status": status, "url": url, "payload": body})
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        if accept_dialog and hasattr(page, "once"):
            page.once("dialog", lambda dialog: dialog.accept())
        page.locator(selector).first.click()

        deadline = time.monotonic() + max(3.0, timeout_ms / 1000.0)
        resp_seen_at: float | None = None
        new_logs: list[dict[str, Any]] = []
        err_toasts: list[str] = []

        while time.monotonic() < deadline:
            time.sleep(0.15)
            err_toasts = _read_yinxing_error_toasts(page)
            cur_entries = _read_yinxing_log_entries(page)
            if cur_entries and (cur_entries[0]["text"] != before_top or len(cur_entries) > before_count):
                new_logs = []
                for ent in cur_entries:
                    if before_top and ent["text"] == before_top:
                        break
                    new_logs.append(ent)
            if captured_resps and resp_seen_at is None:
                resp_seen_at = time.monotonic()
            # Stop early once HTTP response arrived + brief grace for SSE log DOM render
            if resp_seen_at is not None and (new_logs or err_toasts or (time.monotonic() - resp_seen_at) >= 0.6):
                break
            # Client-side validation error toast without firing HTTP request
            if err_toasts and not captured_resps and (time.monotonic() + 1.0 < deadline):
                time.sleep(0.2)
                if not captured_resps:
                    break

        if busy_btn_text:
            _wait_yinxing_button_idle(page, busy_btn_text, timeout_ms=min(4000, timeout_ms))

        # Re-read DOM once more after busy clears
        err_toasts = _read_yinxing_error_toasts(page) or err_toasts
        cur_entries = _read_yinxing_log_entries(page)
        if cur_entries and (cur_entries[0]["text"] != before_top or len(cur_entries) > before_count):
            new_logs = []
            for ent in cur_entries:
                if before_top and ent["text"] == before_top:
                    break
                new_logs.append(ent)
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass

    # Layer 1: Direct HTTP API payload verdict
    api_ok: bool | None = None
    api_msg = ""
    login_expired = False
    api_meta: dict[str, Any] = {}
    if captured_resps:
        all_ok = True
        msgs: list[str] = []
        for r_info in captured_resps:
            r_ok, r_exp, r_msg = evaluate_yinxing_api_payload(
                int(r_info["status"]),
                r_info["payload"],
                url=str(r_info["url"]),
            )
            if r_exp:
                login_expired = True
            if not r_ok:
                all_ok = False
            if r_msg:
                msgs.append(r_msg)
        api_ok = all_ok
        api_msg = "；".join(msgs)
        last_r = captured_resps[-1]
        api_meta = {"http_status": last_r["status"], "api_url": last_r["url"], "api_ok": api_ok}

    # Layer 2 & 3: SSE log & red error toast verdict
    dom_ok, dom_msg = evaluate_yinxing_log_and_toast(new_logs, err_toasts)

    if login_expired:
        return {
            "ok": False,
            "verified": True,
            "login_expired": True,
            "source": "http_api",
            "message": api_msg or "银杏网页版登录态已失效 (HTTP 401)",
            "log_line": dom_msg,
            "toast": err_toasts[0] if err_toasts else "",
            **api_meta,
        }

    if api_ok is False:
        return {
            "ok": False,
            "verified": True,
            "login_expired": False,
            "source": "http_api",
            "message": api_msg or dom_msg or "银杏后台接口返回失败",
            "log_line": dom_msg,
            "toast": err_toasts[0] if err_toasts else "",
            **api_meta,
        }

    if err_toasts or dom_ok is False:
        return {
            "ok": False,
            "verified": True,
            "login_expired": False,
            "source": "toast" if err_toasts else "sse_log",
            "message": dom_msg or api_msg or "银杏页面提示操作失败",
            "log_line": new_logs[0]["text"] if new_logs else "",
            "toast": err_toasts[0] if err_toasts else "",
            **api_meta,
        }

    if api_ok is True:
        best_msg = (new_logs[0]["text"] if new_logs else "") or api_msg or "操作成功"
        return {
            "ok": True,
            "verified": True,
            "login_expired": False,
            "source": "http_api+sse_log" if new_logs else "http_api",
            "message": best_msg,
            "log_line": new_logs[0]["text"] if new_logs else "",
            "toast": "",
            **api_meta,
        }

    if dom_ok is True:
        return {
            "ok": True,
            "verified": True,
            "login_expired": False,
            "source": "sse_log",
            "message": dom_msg,
            "log_line": dom_msg,
            "toast": "",
        }

    # Neither HTTP API response nor new ✅ SSE log was received -> NEVER blindly claim success!
    return {
        "ok": False,
        "verified": False,
        "login_expired": False,
        "source": "no_ack",
        "message": "未收到银杏后台成功回执（接口无响应且无新增成功日志），为防误报已拦截转人工",
        "log_line": "",
        "toast": "",
    }


def _read_yinxing_log_lines(page: Any) -> list[str]:
    """Read recent `.log-body .log-line` texts (newest first)."""
    if hasattr(page, "evaluate"):
        res = page.evaluate(
            """() => {
                const els = document.querySelectorAll('.log-body .log-line');
                return Array.from(els).map(e => (e.textContent || '').trim()).filter(Boolean);
            }"""
        )
        if isinstance(res, list) and res:
            return [str(x) for x in res]
    try:
        txt = (page.locator(".log-body .log-line").first.inner_text() or "").strip()
        return [txt] if txt else []
    except Exception:
        return []


def _execute_clear_yinxing_netfee_balances(
    page: Any,
    ctx: ActionExecutionContext,
    variables: dict[str, Any],
    *,
    clear_scope: str = "all",
    principal_amount_override: str = "",
    timeout_ms: int = 12000,
) -> tuple[bool, bool, str, dict[str, Any]]:
    """Read member 本金 & 赠送 from `会员信息查询` log, then clear principal (清除本金) + deduct all gift (补网费 -赠送).

    Returns (success, is_dry_run, message, meta).
    """
    scope = (clear_scope or "all").strip().lower()
    if scope not in ("all", "principal", "gift"):
        scope = "all"

    uid = str(variables.get("uid") or "").strip()
    remark = str(variables.get("remark") or "").strip() or "1"

    log_lines = _read_yinxing_log_lines(page)
    cur_principal, cur_gift = parse_member_balances_from_logs(log_lines, uid=uid)

    want_principal = scope in ("all", "principal")
    want_gift = scope in ("all", "gift")

    # Resolve exact amounts to clear
    clear_principal = 0.0
    if want_principal:
        if principal_amount_override.strip():
            m_ov = re.search(r"\d+(?:\.\d+)?", principal_amount_override.strip())
            if not m_ov or float(m_ov.group(0)) <= 0:
                return False, False, f"指定的清除本金金额无效：{principal_amount_override}", {"status": "invalid_amount"}
            clear_principal = float(m_ov.group(0))
            if cur_principal is not None and clear_principal > cur_principal + 0.001:
                return (
                    False,
                    False,
                    f"会员当前本金不足：当前本金 {_fmt_money_amount(cur_principal)} 元 < 目标清除 {_fmt_money_amount(clear_principal)} 元，已中止操作！",
                    {"status": "insufficient_principal", "current_principal": cur_principal},
                )
        else:
            if cur_principal is None:
                return (
                    False,
                    False,
                    f"未能从「会员信息查询」日志中读取到会员 {uid} 的本金/赠送余额，已中止清空网费并转人工核实！",
                    {"status": "balance_read_failed", "log_lines": log_lines[:5]},
                )
            clear_principal = max(0.0, cur_principal)

    clear_gift = 0.0
    if want_gift:
        if cur_gift is None:
            return (
                False,
                False,
                f"未能从「会员信息查询」日志中读取到会员 {uid} 的赠送余额，已中止扣除全部赠送并转人工核实！",
                {"status": "balance_read_failed", "log_lines": log_lines[:5]},
            )
        clear_gift = max(0.0, cur_gift)

    p_str = _fmt_money_amount(clear_principal)
    g_str = _fmt_money_amount(clear_gift)
    meta: dict[str, Any] = {
        "clear_scope": scope,
        "current_principal": cur_principal,
        "current_gift": cur_gift,
        "clear_principal": clear_principal,
        "clear_gift": clear_gift,
        "executed_parts": [],
    }

    if clear_principal <= 0.0001 and clear_gift <= 0.0001:
        msg = "会员当前本金(0元)与赠送(0元)均已为 0，无需执行清空"
        meta["clear_summary"] = msg
        return True, False, msg, meta

    plan_parts: list[str] = []
    if clear_principal > 0.0001:
        plan_parts.append(f"清除本金 {p_str} 元")
    if clear_gift > 0.0001:
        plan_parts.append(f"扣除全部赠送 -{g_str} 元")
    plan_text = " + ".join(plan_parts)
    meta["clear_summary"] = plan_text

    # Respect dry_run_writes BEFORE clicking either 清除本金 or 补网费!
    if ctx.dry_run_writes:
        return (
            True,
            True,
            f"已查清会员 {uid} 余额并准备执行【{plan_text}】，因开启写操作保护暂停提交",
            meta,
        )

    # Phase 1: 清除本金 (requires positive money + clicking Yinxing's #ncj-cfm-ok danger confirmation modal)
    if clear_principal > 0.0001:
        page.locator('input[data-top="uid"]').first.fill(uid)
        page.locator('input[data-top="money"]').first.fill(p_str)
        page.locator('label.ifield:has-text("网费备注") input').first.fill(remark)
        page.locator('.classic-main button.btn:has-text("清除本金")').first.click()
        page.locator("#ncj-cfm-ok").first.wait_for(state="visible", timeout=5000)
        v1 = _click_and_verify_yinxing_submit(
            page,
            "#ncj-cfm-ok",
            busy_btn_text="清除本金",
            timeout_ms=timeout_ms,
        )
        meta["phase1_verify"] = v1
        if not v1["ok"]:
            return (
                False,
                False,
                f"清空网费第 1 步「清除本金 {p_str} 元」失败，已中止扣除赠送：{v1['message']}",
                meta,
            )
        meta["executed_parts"].append(f"清除本金 {p_str} 元")

    # Phase 2: 扣除全部赠送 (fill negative -gift into money and click 补网费)
    if clear_gift > 0.0001:
        page.locator('input[data-top="uid"]').first.fill(uid)
        page.locator('input[data-top="money"]').first.fill(f"-{g_str}")
        page.locator('label.ifield:has-text("网费备注") input').first.fill(remark)
        v2 = _click_and_verify_yinxing_submit(
            page,
            '.classic-main button.btn:has-text("补网费")',
            busy_btn_text="补网费",
            timeout_ms=timeout_ms,
        )
        meta["phase2_verify"] = v2
        if not v2["ok"]:
            done_note = f"（注意：{meta['executed_parts'][0]}已执行）" if meta["executed_parts"] else ""
            return (
                False,
                False,
                f"清空网费第 2 步「扣除全部赠送 -{g_str} 元」失败{done_note}：{v2['message']}",
                meta,
            )
        meta["executed_parts"].append(f"扣除全部赠送 -{g_str} 元")

    return True, False, "、".join(meta["executed_parts"]), meta


def _read_yinxing_deduct_coupon_items(page: Any) -> list[dict[str, Any]]:
    """Read deduction coupon rows from Yinxing's `选择清除` modal (`.chk-list .chk-item`)."""
    if not hasattr(page, "evaluate"):
        return []
    raw_items = page.evaluate(
        """() => {
            const items = document.querySelectorAll('.chk-list .chk-item');
            return Array.from(items).map((el, i) => {
                const inp = el.querySelector('input[type="checkbox"]');
                const bs = el.querySelectorAll('b');
                const txt = (el.textContent || '').trim();
                const mId = txt.match(/ID\\s*[:：]\\s*([A-Za-z0-9_-]+)/i);
                return {
                    cidx: inp ? String(inp.dataset.cidx ?? i) : String(i),
                    name: (bs[0]?.textContent || '').trim(),
                    money: (bs[1]?.textContent || '').trim(),
                    id: mId ? mId[1] : '',
                    text: txt,
                    checked: !!(inp && inp.checked),
                };
            });
        }"""
    )
    if not isinstance(raw_items, list):
        return []
    return [item for item in raw_items if isinstance(item, dict)]


def _match_deduct_coupon_item(item: dict[str, Any], keyword: str) -> bool:
    """Match a deduction coupon item by exact balance amount, ID, or coupon name substring."""
    kw = (keyword or "").strip().lower().replace("卷", "券")
    if not kw:
        return True
    core = re.sub(r"(?:的)?(?:抵扣券|抵扣|代金券|优惠券|券|元|块)+$", "", kw).strip() or kw
    name = str(item.get("name") or "").strip().lower()
    money = str(item.get("money") or "").strip().lower()
    cid = str(item.get("id") or "").strip().lower()
    full_txt = str(item.get("text") or "").strip().lower()

    if cid and (kw == cid or core == cid):
        return True
    if re.fullmatch(r"\d+(?:\.\d+)?", core):
        target_val = float(core)
        m_mon = re.search(r"\d+(?:\.\d+)?", money)
        if m_mon and abs(float(m_mon.group(0)) - target_val) < 0.01:
            return True
        if re.search(rf"(?<!\d){re.escape(core)}(?!\d)", name):
            return True
        return False
    return kw in name or core in name or core in full_txt


def _execute_select_yinxing_deduct_coupons(
    page: Any,
    deduct_keyword: str,
    timeout_ms: int = 12000,
) -> tuple[bool, str, dict[str, Any]]:
    """Open Yinxing `?page=工具` `选择清除` modal and optionally filter checkboxes by `deduct_keyword`."""
    page.locator('.classic-main button.btn:text-is("选择清除")').first.click()
    _wait_yinxing_button_idle(page, "选择清除", timeout_ms=timeout_ms)

    # Wait briefly for modal checkbox list to render (if member has 0 coupons, Yinxing shows toast & no modal)
    if hasattr(page, "locator"):
        try:
            page.locator("#ncj-do-clear-sel").first.wait_for(
                state="visible",
                timeout=min(4000, max(1500, int(timeout_ms))),
            )
        except Exception:
            pass

    items = _read_yinxing_deduct_coupon_items(page)
    if not items:
        toast_txt = ""
        try:
            toast_txt = (page.locator(".ncj-toast, .toast").first.inner_text() or "").strip()
        except Exception:
            pass
        msg = toast_txt or "该会员当前没有可清除的抵扣券（未弹出抵扣券选择列表）"
        return False, msg, {"status": "empty_deduct_coupons", "items": []}

    kw = (deduct_keyword or "").strip()
    if kw:
        matched = [it for it in items if _match_deduct_coupon_item(it, kw)]
        if not matched:
            avail_preview = "、".join(
                f"{it.get('name') or '抵扣券'}({it.get('money') or '?'}元)" for it in items[:6]
            )
            return (
                False,
                f"抵扣券弹窗中未找到匹配「{kw}」的项（当前可用：{avail_preview}），已中止转人工核对！",
                {"status": "no_match", "deduct_keyword": kw, "items": items},
            )
        matched_cidx = {str(it.get("cidx") or "") for it in matched}
        if hasattr(page, "evaluate"):
            page.evaluate(
                """(keepSet) => {
                    const keep = new Set(keepSet.map(String));
                    const inputs = document.querySelectorAll('.chk-list .chk-item input[type="checkbox"]');
                    inputs.forEach((inp, i) => {
                        const key = String(inp.dataset.cidx ?? i);
                        inp.checked = keep.has(key);
                        inp.dispatchEvent(new Event('change', { bubbles: true }));
                    });
                }""",
                list(matched_cidx),
            )
        summary_txt = "、".join(
            f"{it.get('name') or '抵扣券'}({it.get('money') or '?'}元)" for it in matched[:5]
        )
        return True, f"已精准勾选 {len(matched)}/{len(items)} 张抵扣券：{summary_txt}", {
            "deduct_keyword": kw,
            "matched": matched,
            "all_items": items,
            "checked_count": len(matched),
            "matched_deduct_summary": summary_txt,
        }

    # No specific keyword -> keep all deduction coupons checked so user sees full modal screenshot before confirming
    summary_txt = f"共 {len(items)} 张：" + "、".join(
        f"{it.get('name') or '抵扣券'}({it.get('money') or '?'}元)" for it in items[:5]
    )
    return True, f"已打开抵扣券选择弹窗（{summary_txt}）", {
        "deduct_keyword": "",
        "matched": items,
        "all_items": items,
        "checked_count": len(items),
        "matched_deduct_summary": summary_txt,
    }


def _make_flow_handler(flow: ActionFlowConfig):
    def handler(fields: dict[str, Any], ctx: ActionExecutionContext) -> ActionResult:
        base_url = (ctx.settings.web_actions.base_url or "http://8.156.41.136:8445").rstrip("/")
        variables: dict[str, Any] = {"base_url": base_url, **fields}
        step_logs: list[dict[str, Any]] = []
        last_screenshot: str | None = None
        last_submit_verify: dict[str, Any] | None = None

        for idx, step in enumerate(flow.steps, start=1):
            label = step.label or f"step_{idx}_{step.type}"

            # Respect dry_run_writes before final submit click!
            if step.type == "click" and step.is_final_submit and ctx.dry_run_writes:
                shot = ctx.save_screenshot(f"dryrun_{flow.name}_step{idx}")
                step_logs.append(
                    {
                        "index": idx,
                        "type": step.type,
                        "label": label,
                        "status": "stopped_before_submit_dry_run",
                        "screenshot": shot,
                    }
                )
                return ActionResult(
                    success=True,
                    action_name=flow.name,
                    dry_run=True,
                    summary=f"已执行至提交前一步「{label}」，因开启写操作保护暂停提交",
                    data={**variables, "_step_logs": step_logs},
                    screenshot_path=shot,
                )

            if step.type == "goto":
                url = render_mustache(step.url, variables)
                ctx.page.goto(url, wait_until="domcontentloaded")
                step_logs.append({"index": idx, "type": "goto", "label": label, "url": url, "status": "ok"})
            elif step.type == "fill":
                val = _resolve_value(step.value, variables, step.default_value)
                ctx.page.locator(step.selector).first.fill(val)
                step_logs.append(
                    {"index": idx, "type": "fill", "label": label, "selector": step.selector, "value": val, "status": "ok"}
                )
            elif step.type == "click":
                if step.is_final_submit:
                    v_res = _click_and_verify_yinxing_submit(
                        ctx.page,
                        step.selector,
                        accept_dialog=step.accept_dialog,
                        timeout_ms=step.timeout_ms or 15000,
                    )
                    last_submit_verify = v_res
                    step_logs.append(
                        {
                            "index": idx,
                            "type": "click",
                            "label": label,
                            "selector": step.selector,
                            "accept_dialog": step.accept_dialog,
                            "is_final_submit": True,
                            "verify": v_res,
                            "status": "ok" if v_res["ok"] else "backend_failed",
                        }
                    )
                    if not v_res["ok"]:
                        shot = ctx.save_screenshot(f"submit_failed_{flow.name}_step{idx}")
                        return ActionResult(
                            success=False,
                            action_name=flow.name,
                            login_expired=bool(v_res.get("login_expired")),
                            error=str(v_res.get("message") or "银杏后台提交校验失败"),
                            data={**variables, "_step_logs": step_logs, "_verify": v_res},
                            screenshot_path=shot,
                        )
                    if v_res.get("message"):
                        variables["op_result"] = str(v_res["message"])
                else:
                    if step.accept_dialog and hasattr(ctx.page, "once"):
                        ctx.page.once("dialog", lambda dialog: dialog.accept())
                    ctx.page.locator(step.selector).first.click()
                    step_logs.append(
                        {
                            "index": idx,
                            "type": "click",
                            "label": label,
                            "selector": step.selector,
                            "accept_dialog": step.accept_dialog,
                            "status": "ok",
                        }
                    )
            elif step.type == "dblclick":
                ctx.page.locator(step.selector).first.dblclick()
                step_logs.append({"index": idx, "type": "dblclick", "label": label, "selector": step.selector, "status": "ok"})
            elif step.type == "select_option":
                target_opt = _resolve_value(step.value, variables, step.default_value)
                selected = _select_option_smart(ctx.page, step.selector, target_opt)
                step_logs.append(
                    {
                        "index": idx,
                        "type": "select_option",
                        "label": label,
                        "selector": step.selector,
                        "selected": selected,
                        "status": "ok",
                    }
                )
            elif step.type == "select_yinxing_store":
                fallback_q = _resolve_value(step.value or "{{store_keyword}}", variables, step.default_value)
                selected_store, store_reason, store_meta = _execute_select_yinxing_store(
                    ctx.page, ctx, variables, fallback_q
                )
                if selected_store is None:
                    shot = ctx.save_screenshot(f"store_ambiguous_{flow.name}")
                    step_logs.append(
                        {
                            "index": idx,
                            "type": "select_yinxing_store",
                            "label": label,
                            "status": store_meta.get("status", "failed"),
                            "reason": store_reason,
                            "meta": store_meta,
                        }
                    )
                    return ActionResult(
                        success=False,
                        action_name=flow.name,
                        error=store_reason,
                        data={**variables, "_step_logs": step_logs, "_store_disambiguation": store_meta},
                        screenshot_path=shot,
                    )
                variables["matched_store_name"] = selected_store.name
                variables["matched_mch_id"] = selected_store.mch_id
                variables["matched_server_id"] = selected_store.server_id
                step_logs.append(
                    {
                        "index": idx,
                        "type": "select_yinxing_store",
                        "label": label,
                        "status": "ok",
                        "reason": store_reason,
                        "selected": selected_store.model_dump(),
                    }
                )
            elif step.type == "select_yinxing_cancel_coupons":
                from src.brain.composite import parse_cn_int

                kw_val = _resolve_value(step.value or "{{coupon_keyword}}", variables, step.default_value)
                qty_raw = _resolve_value("{{quantity}}", variables, "1")
                target_qty = max(1, parse_cn_int(qty_raw, default=1))
                variables["quantity"] = str(target_qty)
                ok_sel, sel_msg, sel_meta = _execute_select_yinxing_cancel_coupons(
                    ctx.page,
                    kw_val,
                    target_qty,
                    timeout_ms=step.timeout_ms or 15000,
                )
                if not ok_sel:
                    shot = ctx.save_screenshot(f"cancel_coupon_failed_{flow.name}")
                    step_logs.append(
                        {
                            "index": idx,
                            "type": "select_yinxing_cancel_coupons",
                            "label": label,
                            "status": sel_meta.get("status", "failed"),
                            "reason": sel_msg,
                            "meta": sel_meta,
                        }
                    )
                    return ActionResult(
                        success=False,
                        action_name=flow.name,
                        error=sel_msg,
                        data={**variables, "_step_logs": step_logs, "_coupon_cancel_meta": sel_meta},
                        screenshot_path=shot,
                    )
                variables["matched_coupon_pool"] = sel_meta.get("pool_label", "子门店")
                variables["matched_coupon_name"] = sel_meta.get("matched_coupon_name", kw_val)
                variables["matched_coupon_cids"] = ",".join(sel_meta.get("selected_cids", []))
                step_logs.append(
                    {
                        "index": idx,
                        "type": "select_yinxing_cancel_coupons",
                        "label": label,
                        "status": "ok",
                        "reason": sel_msg,
                        "pool": variables["matched_coupon_pool"],
                        "checked_count": sel_meta.get("checked_count", target_qty),
                        "selected_cids": sel_meta.get("selected_cids", []),
                    }
                )
            elif step.type == "select_yinxing_issue_coupon":
                cname_val = _resolve_value(step.value or "{{coupon_name}}", variables, step.default_value)
                ok_iss, iss_msg, iss_meta = _execute_select_yinxing_issue_coupon(
                    ctx.page,
                    cname_val,
                    timeout_ms=step.timeout_ms or 12000,
                )
                if not ok_iss:
                    shot = ctx.save_screenshot(f"issue_coupon_failed_{flow.name}")
                    step_logs.append(
                        {
                            "index": idx,
                            "type": "select_yinxing_issue_coupon",
                            "label": label,
                            "status": iss_meta.get("status", "failed"),
                            "reason": iss_msg,
                            "meta": iss_meta,
                        }
                    )
                    return ActionResult(
                        success=False,
                        action_name=flow.name,
                        error=iss_msg,
                        data={
                            **variables,
                            "_step_logs": step_logs,
                            "_coupon_issue_meta": iss_meta,
                            "_coupon_create_suggestion": iss_meta.get("create_suggestion", {}),
                        },
                        screenshot_path=shot,
                    )
                sel_obj = iss_meta.get("selected") or {}
                variables["matched_issue_coupon_name"] = sel_obj.get("name") or cname_val
                variables["matched_issue_coupon_id"] = sel_obj.get("id") or ""
                variables["matched_issue_query"] = iss_meta.get("query_used") or ""
                step_logs.append(
                    {
                        "index": idx,
                        "type": "select_yinxing_issue_coupon",
                        "label": label,
                        "status": "ok",
                        "reason": iss_msg,
                        "selected": sel_obj,
                        "query_used": iss_meta.get("query_used", ""),
                    }
                )
            elif step.type == "clear_yinxing_netfee_balances":
                scope_val = _resolve_value(step.value or "{{clear_scope}}", variables, step.default_value or "all") or "all"
                p_override = str(variables.get("principal_amount") or "").strip()
                ok_clr, is_dry, clr_msg, clr_meta = _execute_clear_yinxing_netfee_balances(
                    ctx.page,
                    ctx,
                    variables,
                    clear_scope=scope_val,
                    principal_amount_override=p_override,
                    timeout_ms=step.timeout_ms or 12000,
                )
                if not ok_clr:
                    shot = ctx.save_screenshot(f"clear_netfee_failed_{flow.name}")
                    step_logs.append(
                        {
                            "index": idx,
                            "type": "clear_yinxing_netfee_balances",
                            "label": label,
                            "status": clr_meta.get("status", "failed"),
                            "reason": clr_msg,
                            "meta": clr_meta,
                        }
                    )
                    return ActionResult(
                        success=False,
                        action_name=flow.name,
                        error=clr_msg,
                        data={**variables, "_step_logs": step_logs, "_clear_netfee_meta": clr_meta},
                        screenshot_path=shot,
                    )
                variables["clear_summary"] = clr_meta.get("clear_summary", clr_msg)
                variables["cleared_principal"] = _fmt_money_amount(clr_meta.get("clear_principal", 0.0))
                variables["cleared_gift"] = _fmt_money_amount(clr_meta.get("clear_gift", 0.0))
                if is_dry:
                    shot = ctx.save_screenshot(f"dryrun_{flow.name}_step{idx}")
                    step_logs.append(
                        {
                            "index": idx,
                            "type": "clear_yinxing_netfee_balances",
                            "label": label,
                            "status": "stopped_before_submit_dry_run",
                            "plan": clr_msg,
                            "meta": clr_meta,
                            "screenshot": shot,
                        }
                    )
                    return ActionResult(
                        success=True,
                        action_name=flow.name,
                        dry_run=True,
                        summary=clr_msg,
                        data={**variables, "_step_logs": step_logs, "_clear_netfee_meta": clr_meta},
                        screenshot_path=shot,
                    )
                step_logs.append(
                    {
                        "index": idx,
                        "type": "clear_yinxing_netfee_balances",
                        "label": label,
                        "status": "ok",
                        "summary": clr_msg,
                        "meta": clr_meta,
                    }
                )
            elif step.type == "select_yinxing_deduct_coupons":
                dkw_val = _resolve_value(step.value or "{{deduct_keyword}}", variables, step.default_value)
                ok_dk, dk_msg, dk_meta = _execute_select_yinxing_deduct_coupons(
                    ctx.page,
                    dkw_val,
                    timeout_ms=step.timeout_ms or 12000,
                )
                if not ok_dk:
                    shot = ctx.save_screenshot(f"deduct_coupon_failed_{flow.name}")
                    step_logs.append(
                        {
                            "index": idx,
                            "type": "select_yinxing_deduct_coupons",
                            "label": label,
                            "status": dk_meta.get("status", "failed"),
                            "reason": dk_msg,
                            "meta": dk_meta,
                        }
                    )
                    return ActionResult(
                        success=False,
                        action_name=flow.name,
                        error=dk_msg,
                        data={**variables, "_step_logs": step_logs, "_deduct_coupon_meta": dk_meta},
                        screenshot_path=shot,
                    )
                variables["matched_deduct_summary"] = dk_meta.get("matched_deduct_summary", dk_msg)
                variables["checked_deduct_count"] = str(dk_meta.get("checked_count", 0))
                step_logs.append(
                    {
                        "index": idx,
                        "type": "select_yinxing_deduct_coupons",
                        "label": label,
                        "status": "ok",
                        "reason": dk_msg,
                        "checked_count": dk_meta.get("checked_count", 0),
                        "matched": dk_meta.get("matched", []),
                    }
                )
            elif step.type == "check_coupon_checkboxes":
                from src.brain.composite import parse_cn_int

                qty_raw = _resolve_value(step.value or "{{quantity}}", variables, step.default_value or "1")
                target_qty = max(1, parse_cn_int(qty_raw, default=1))
                variables["quantity"] = str(target_qty)
                loc = ctx.page.locator(step.selector)
                if hasattr(loc, "count"):
                    avail = int(loc.count())
                    if avail < target_qty:
                        shot = ctx.save_screenshot(f"coupon_shortage_{flow.name}")
                        err = (
                            f"待使用优惠券不足：筛选「{variables.get('coupon_keyword', '')}」"
                            f"仅找到 {avail} 张，不足目标核销数量 {target_qty} 张，已中止后续操作！"
                        )
                        step_logs.append(
                            {
                                "index": idx,
                                "type": "check_coupon_checkboxes",
                                "label": label,
                                "available": avail,
                                "target_quantity": target_qty,
                                "status": "insufficient_coupons",
                            }
                        )
                        return ActionResult(
                            success=False,
                            action_name=flow.name,
                            error=err,
                            data={**variables, "_step_logs": step_logs},
                            screenshot_path=shot,
                        )
                    if target_qty == 1 and not hasattr(loc, "nth"):
                        loc.first.click()
                    else:
                        for i in range(target_qty):
                            loc.nth(i).click()
                    checked_cnt = target_qty
                else:
                    if target_qty > 1:
                        return ActionResult(
                            success=False,
                            action_name=flow.name,
                            error=f"当前页面选择器不支持批量勾选 {target_qty} 张优惠券，已中止转人工",
                            data={**variables, "_step_logs": step_logs},
                        )
                    loc.first.click()
                    checked_cnt = 1
                step_logs.append(
                    {
                        "index": idx,
                        "type": "check_coupon_checkboxes",
                        "label": label,
                        "selector": step.selector,
                        "checked_count": checked_cnt,
                        "status": "ok",
                    }
                )
            elif step.type == "compute_points_input":
                loc = ctx.page.locator(step.selector).first
                raw_cur = ""
                if hasattr(loc, "input_value"):
                    raw_cur = str(loc.input_value() or "").strip()
                elif hasattr(loc, "evaluate"):
                    raw_cur = str(loc.evaluate("el => el.value || ''") or "").strip()
                target_pts_raw = str(variables.get("target_points") or "").strip()
                delta_raw = str(variables.get("points_delta") or "").strip()

                if target_pts_raw:
                    if not re.fullmatch(r"\d{1,9}", target_pts_raw):
                        return ActionResult(
                            success=False,
                            action_name=flow.name,
                            error=f"目标积分值无效：{target_pts_raw}（必须为非负整数）",
                            data={**variables, "_step_logs": step_logs},
                        )
                    new_pts = int(target_pts_raw)
                    old_pts_str = raw_cur or "未知"
                    desc = f"改为 {new_pts} 积分（原 {old_pts_str}）"
                elif delta_raw:
                    if not re.fullmatch(r"\d{1,9}", raw_cur):
                        shot = ctx.save_screenshot(f"points_read_failed_{flow.name}")
                        return ActionResult(
                            success=False,
                            action_name=flow.name,
                            error=f"未能读取到会员当前积分（输入框值='{raw_cur}'），请先确认「会员信息查询」成功",
                            data={**variables, "_step_logs": step_logs},
                            screenshot_path=shot,
                        )
                    cur_pts = int(raw_cur)
                    delta_val = int(re.search(r"[+-]?\d+", delta_raw).group(0))  # type: ignore[union-attr]
                    new_pts = cur_pts + delta_val
                    if new_pts < 0:
                        shot = ctx.save_screenshot(f"points_insufficient_{flow.name}")
                        return ActionResult(
                            success=False,
                            action_name=flow.name,
                            error=f"会员积分不足：当前积分 {cur_pts}，无法扣除 {abs(delta_val)} 积分，已中止后续操作！",
                            data={**variables, "old_points": str(cur_pts), "_step_logs": step_logs},
                            screenshot_path=shot,
                        )
                    old_pts_str = str(cur_pts)
                    desc = (
                        f"扣除 {abs(delta_val)} 积分（{cur_pts} → {new_pts}）"
                        if delta_val < 0
                        else f"补发 {delta_val} 积分（{cur_pts} → {new_pts}）"
                    )
                else:
                    return ActionResult(
                        success=False,
                        action_name=flow.name,
                        error="缺少积分调整参数（points_delta 或 target_points）",
                        data={**variables, "_step_logs": step_logs},
                    )

                loc.fill(str(new_pts))
                variables["old_points"] = old_pts_str
                variables["new_points"] = str(new_pts)
                variables["points_change_desc"] = desc
                step_logs.append(
                    {
                        "index": idx,
                        "type": "compute_points_input",
                        "label": label,
                        "old_points": old_pts_str,
                        "new_points": str(new_pts),
                        "desc": desc,
                        "status": "ok",
                    }
                )
            elif step.type == "press":
                if step.selector:
                    ctx.page.locator(step.selector).first.press(step.key or "Enter")
                else:
                    ctx.page.keyboard.press(step.key or "Enter")
                step_logs.append({"index": idx, "type": "press", "label": label, "key": step.key, "status": "ok"})
            elif step.type == "wait_selector":
                # HTML <option> elements inside a closed <select> are always "hidden" in Playwright,
                # so waiting for state="visible" on `select option[data-gp]` ALWAYS times out even after options load!
                wait_state = (
                    "attached"
                    if re.search(r"(?:^|\s|>)option(?:\[|$|:|\.)", step.selector or "", re.IGNORECASE)
                    else "visible"
                )
                ctx.page.locator(step.selector).first.wait_for(
                    state=wait_state,
                    timeout=step.timeout_ms or 10000,
                )
                step_logs.append({"index": idx, "type": "wait_selector", "label": label, "selector": step.selector, "state": wait_state, "status": "ok"})
            elif step.type == "wait_ms":
                # If final submit was already verified via live HTTP API + SSE log, skip redundant long blind wait
                eff_ms = min(step.ms, 300) if (last_submit_verify and last_submit_verify.get("verified")) else step.ms
                time.sleep(max(0, eff_ms) / 1000.0)
                step_logs.append({"index": idx, "type": "wait_ms", "label": label, "ms": eff_ms, "status": "ok"})
            elif step.type == "extract_text":
                extracted = (ctx.page.locator(step.selector).first.inner_text() or "").strip()
                if step.save_as:
                    # Keep richer API-verified op_result if DOM extract returned empty
                    if extracted or not variables.get(step.save_as):
                        variables[step.save_as] = extracted
                step_logs.append(
                    {
                        "index": idx,
                        "type": "extract_text",
                        "label": label,
                        "save_as": step.save_as,
                        "value": extracted[:240],
                        "status": "ok",
                    }
                )
                # Final safety check on extracted op_result (covers FakePage / non-HTTP log error lines too)
                if step.save_as == "op_result" and extracted:
                    log_ok, log_msg = evaluate_yinxing_log_and_toast([], [], fallback_log_text=extracted)
                    if log_ok is False:
                        shot = ctx.save_screenshot(f"log_error_{flow.name}_step{idx}")
                        return ActionResult(
                            success=False,
                            action_name=flow.name,
                            error=f"银杏后台日志返回失败：{log_msg}",
                            data={**variables, "_step_logs": step_logs, "_verify": last_submit_verify or {"ok": False, "source": "op_result_text", "message": log_msg}},
                            screenshot_path=shot,
                        )
            elif step.type == "screenshot":
                last_screenshot = ctx.save_screenshot(f"{flow.name}_{label}")
                step_logs.append(
                    {
                        "index": idx,
                        "type": "screenshot",
                        "label": label,
                        "screenshot": last_screenshot,
                        "status": "ok",
                    }
                )

            if ctx.is_login_expired():
                shot = ctx.save_screenshot(f"login_expired_{flow.name}")
                return ActionResult(
                    success=False,
                    action_name=flow.name,
                    login_expired=True,
                    error="操作流执行中检测到银杏网页版登录失效，请重新登录",
                    data={**variables, "_step_logs": step_logs},
                    screenshot_path=shot,
                )

        summary = render_mustache(flow.summary_template, variables).strip()
        if not summary:
            summary = f"动作 {flow.title or flow.name} 执行完成"

        extra_data: dict[str, Any] = {**variables, "_step_logs": step_logs}
        if last_submit_verify is not None:
            extra_data["_verify"] = last_submit_verify

        return ActionResult(
            success=True,
            action_name=flow.name,
            summary=summary,
            data=extra_data,
            screenshot_path=last_screenshot,
        )

    return handler


def register_yaml_flows(
    registry: ActionRegistry,
    flows: list[ActionFlowConfig],
) -> ActionRegistry:
    """Register all enabled visual action flows from config/action_flows.yaml."""
    for flow in flows:
        if not flow.enabled or not flow.name.strip():
            continue
        registry.register(
            name=flow.name.strip(),
            description=flow.description or flow.title or flow.name,
            required_fields=[f.name for f in flow.required_fields if f.name.strip()],
            optional_fields=[f.name for f in flow.optional_fields if f.name.strip()],
            risk_level=flow.risk_level,
            requires_browser=flow.requires_browser,
        )(_make_flow_handler(flow))
    return registry
