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
        if not candidates:
            last_reason = f"搜索「{q}」无命中门店"
            continue

        result = resolver.disambiguate(clues, candidates, query_used=q)
        last_reason = result.reason
        last_candidates = result.candidates

        if result.status == "matched" and result.selected is not None:
            sel = result.selected
            page.locator(f'#ncj-store-table tbody tr[data-idx="{sel.row_index}"]').first.click()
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
    """Progressive sub-store-ONLY search (`查询子门店优惠券`), filter limited/expired, prefer 全区域."""
    queries = build_issue_search_queries(coupon_name)
    if not queries:
        return False, "缺少要发放的优惠券名称关键词", {"status": "empty_keyword"}

    tried_queries: list[str] = []
    all_rejected: list[dict[str, Any]] = []
    seen_rej_ids: set[str] = set()
    best_fallback: tuple[str, Any] | None = None  # (query, IssueSelectResult) when area_tier == 2
    last_query_run = ""

    for q in queries:
        tried_queries.append(q)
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
                all_rejected.append({**rej, "query": q})

        if res.status == "matched" and res.selected is not None:
            top_tier = res.eligible[0].get("area_tier", 2) if res.eligible else 2
            if top_tier >= 3:
                # Found explicit 全区域 or explicit requested-zone match -> pick immediately!
                sel = res.selected
                page.locator(f'tr[data-issue-cand="{sel.row_index}"]').first.dblclick()
                return True, res.reason, {
                    "query_used": q,
                    "tried_queries": tried_queries,
                    "selected": sel.model_dump(),
                    "eligible": res.eligible,
                    "rejected": all_rejected,
                }
            # Tier-2 generic match: remember as fallback while checking remaining queries for explicit 全区域
            if best_fallback is None:
                best_fallback = (q, res)

    if best_fallback is not None:
        fb_q, fb_res = best_fallback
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
            "query_used": fb_q,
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
        page.locator("#ncj-cfm-ok").first.click()
        _wait_yinxing_button_idle(page, "清除本金", timeout_ms=timeout_ms)
        meta["executed_parts"].append(f"清除本金 {p_str} 元")

    # Phase 2: 扣除全部赠送 (fill negative -gift into money and click 补网费)
    if clear_gift > 0.0001:
        page.locator('input[data-top="uid"]').first.fill(uid)
        page.locator('input[data-top="money"]').first.fill(f"-{g_str}")
        page.locator('label.ifield:has-text("网费备注") input').first.fill(remark)
        page.locator('.classic-main button.btn:has-text("补网费")').first.click()
        _wait_yinxing_button_idle(page, "补网费", timeout_ms=timeout_ms)
        meta["executed_parts"].append(f"扣除全部赠送 -{g_str} 元")

    return True, False, "、".join(meta["executed_parts"]), meta


def _make_flow_handler(flow: ActionFlowConfig):
    def handler(fields: dict[str, Any], ctx: ActionExecutionContext) -> ActionResult:
        base_url = (ctx.settings.web_actions.base_url or "http://8.156.41.136:8445").rstrip("/")
        variables: dict[str, Any] = {"base_url": base_url, **fields}
        step_logs: list[dict[str, Any]] = []
        last_screenshot: str | None = None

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
                ctx.page.locator(step.selector).first.wait_for(
                    state="visible",
                    timeout=step.timeout_ms or 10000,
                )
                step_logs.append({"index": idx, "type": "wait_selector", "label": label, "selector": step.selector, "status": "ok"})
            elif step.type == "wait_ms":
                time.sleep(max(0, step.ms) / 1000.0)
                step_logs.append({"index": idx, "type": "wait_ms", "label": label, "ms": step.ms, "status": "ok"})
            elif step.type == "extract_text":
                extracted = (ctx.page.locator(step.selector).first.inner_text() or "").strip()
                if step.save_as:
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

        return ActionResult(
            success=True,
            action_name=flow.name,
            summary=summary,
            data={**variables, "_step_logs": step_logs},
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
