"""Structured trace normalizer for visual Shadow Feed & Sandbox Workflow views."""

from __future__ import annotations

import re
from typing import Any

INTENT_META: dict[str, dict[str, str]] = {
    "yinxing_netfee_adjust": {
        "title": "补扣网费",
        "icon": "💰",
        "tone": "credit",
        "page": "工具页 (?page=工具)",
    },
    "yinxing_issue_coupon": {
        "title": "发放子门店优惠券",
        "icon": "🎁",
        "tone": "coupon_issue",
        "page": "发券页 (?page=发券)",
    },
    "yinxing_cancel_coupon": {
        "title": "核销 / 作废优惠券",
        "icon": "🎟️",
        "tone": "coupon_cancel",
        "page": "优惠券页 (?page=优惠券)",
    },
    "yinxing_update_level": {
        "title": "修改会员等级",
        "icon": "👑",
        "tone": "level",
        "page": "工具页 (?page=工具)",
    },
    "yinxing_points_adjust": {
        "title": "会员积分增减",
        "icon": "⭐",
        "tone": "points",
        "page": "工具页 (?page=工具)",
    },
    "yinxing_clear_netfee": {
        "title": "清空网费（本金+赠送）",
        "icon": "🧹",
        "tone": "clear",
        "page": "工具页 (?page=工具)",
    },
    "yinxing_clear_treat": {
        "title": "删除未使用的请客关联",
        "icon": "🤝",
        "tone": "clear",
        "page": "工具页 (?page=工具)",
    },
    "yinxing_unbind_member": {
        "title": "会员解绑",
        "icon": "🔓",
        "tone": "clear",
        "page": "工具页 (?page=工具)",
    },
    "yinxing_clear_deduct_coupons": {
        "title": "清零抵扣券",
        "icon": "🗑️",
        "tone": "clear",
        "page": "工具页 (?page=工具)",
    },
    "yinxing_select_clear_deduct_coupons": {
        "title": "选择清除抵扣券",
        "icon": "☑️",
        "tone": "clear",
        "page": "工具页 (?page=工具)",
    },
    "yinxing_member_info": {
        "title": "查询会员信息",
        "icon": "🔍",
        "tone": "query",
        "page": "工具页 (?page=工具)",
    },
}

SOURCE_LABELS: dict[str, str] = {
    "nickname": "群昵称",
    "text": "消息正文",
    "group_title": "单店群标题",
    "group_branch": "群名含分店",
    "memory": "人工记忆",
    "alias": "精确别名",
    "catalog": "连锁门店清单",
    "llm": "大模型推断",
    "none": "无线索",
}

DEDUCT_INTENTS = {
    "yinxing_cancel_coupon",
    "yinxing_clear_netfee",
    "yinxing_clear_treat",
    "yinxing_unbind_member",
    "yinxing_clear_deduct_coupons",
    "yinxing_select_clear_deduct_coupons",
}


def _clean_summary(text: str) -> str:
    s = str(text or "").strip()
    s = re.sub(r"^\[影子推演·未操作银杏后台\]\s*", "", s)
    return s


def _screenshot_path_to_url(raw_path: Any) -> str:
    from pathlib import Path

    s = str(raw_path or "").strip()
    if not s:
        return ""
    name = Path(s).name
    if not name or not name.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
        return ""
    return f"/api/screenshots/{name}"


def _normalize_real_step_logs(step_logs: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Convert real Playwright execution `_step_logs` into the same visual timeline row schema."""
    if not isinstance(step_logs, list):
        return []
    out: list[dict[str, Any]] = []
    for st in step_logs:
        if not isinstance(st, dict):
            continue
        stype = str(st.get("type") or "")
        label = str(st.get("label") or stype)
        status = str(st.get("status") or "ok")
        is_final = status == "stopped_before_submit_dry_run"
        meta_tags: list[str] = []
        detail = label

        if stype == "goto":
            kind_label = "打开银杏页面"
            detail = str(st.get("url") or label)
        elif stype == "select_yinxing_store":
            kind_label = "实机选中门店"
            sel = st.get("selected") if isinstance(st.get("selected"), dict) else {}
            if sel:
                detail = f"{sel.get('name') or ''} (服{sel.get('server_id') or '-'}/商{sel.get('mch_id') or '-'})"
            elif st.get("reason"):
                detail = str(st.get("reason"))
        elif stype == "fill":
            kind_label = "实机填表"
            detail = f"{label} → 「{st.get('value') or ''}」"
        elif stype == "select_option":
            kind_label = "实机下拉选择"
            detail = f"{label} → 「{st.get('selected') or ''}」"
        elif stype in ("select_yinxing_cancel_coupons", "select_yinxing_issue_coupon", "select_yinxing_deduct_coupons"):
            kind_label = "实机抵扣券弹窗勾选" if stype == "select_yinxing_deduct_coupons" else "实机智能选券"
            detail = str(st.get("reason") or label)
        elif stype == "click" and is_final:
            kind_label = "提交前已实机刹车（等你确认）"
            detail = label
            meta_tags.append("dry_run_writes=true · 已停在点击提交前并截图")
        elif stype == "click":
            kind_label = "实机点击按钮"
            detail = label
        else:
            kind_label = f"实机步骤 ({stype})"
            if st.get("value"):
                detail = f"{label} → {st['value']}"

        if status == "ok":
            meta_tags.append("✓ 实机已完成")
        elif not is_final:
            meta_tags.append(f"状态: {status}")

        out.append(
            {
                "index": int(st.get("index") or (len(out) + 1)),
                "type": stype,
                "kind_label": kind_label,
                "label": label,
                "detail": detail,
                "is_final_submit": is_final,
                "selector": str(st.get("selector") or ""),
                "meta_tags": meta_tags,
            }
        )
    return out


def _normalize_browser_steps(plan: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(plan, dict):
        return []
    raw_steps = plan.get("steps") or []
    out: list[dict[str, Any]] = []
    for st in raw_steps:
        if not isinstance(st, dict):
            continue
        stype = str(st.get("type") or "")
        label = str(st.get("label") or stype)
        is_final = bool(st.get("is_final_submit"))
        kind_label = stype
        detail = ""
        meta_tags: list[str] = []

        if stype == "goto":
            kind_label = "打开银杏页面"
            detail = str(st.get("resolved_url") or "")
        elif stype == "wait_selector":
            kind_label = "等待页面就绪"
            detail = f"等待元素加载 ({st.get('selector') or ''})"
        elif stype == "select_yinxing_store":
            kind_label = "智能匹配选中门店"
            qs = st.get("search_queries") or []
            if qs:
                first_q = str(qs[0])
                detail = (
                    f"优先精确查商户ID「{first_q}」"
                    if re.fullmatch(r"\d{4,7}", first_q)
                    else f"优先搜索「{first_q}」"
                )
                if len(qs) > 1:
                    meta_tags.append(f"备选词: {' / '.join(str(x) for x in qs[1:4])}")
            if st.get("brand"):
                meta_tags.append(f"品牌: {st['brand']}")
            if st.get("city"):
                meta_tags.append(f"城市: {st['city']}")
        elif stype == "fill":
            kind_label = "表单填值"
            val = str(st.get("resolved_value") or "")
            detail = f"{label} → 「{val}」"
        elif stype == "select_option":
            kind_label = "下拉框选择"
            val = str(st.get("resolved_option") or "")
            detail = f"{label} → 「{val}」"
        elif stype == "select_yinxing_cancel_coupons":
            kind_label = "双池智能选券核销"
            kw = str(st.get("coupon_keyword") or "")
            qty = str(st.get("target_quantity") or "1")
            detail = f"按「券名/面额 + 待使用」匹配「{kw}」× {qty} 张"
            meta_tags.append("查询顺序: 子门店 → 主连锁")
            meta_tags.append("免疫日期列干扰")
        elif stype == "select_yinxing_issue_coupon":
            kind_label = "子门店智能优选发券"
            cname = str(st.get("coupon_name") or "")
            qs = st.get("search_queries") or []
            detail = f"目标券「{cname}」" + (f"（搜索词: {' / '.join(str(x) for x in qs[:4])}）" if qs else "")
            meta_tags.append("仅限子门店券")
            meta_tags.append("全区域优先 · 排除限领/过期")
        elif stype == "clear_yinxing_netfee_balances":
            kind_label = "清空本金 + 扣除赠送"
            detail = str(st.get("plan") or "查询本金与赠送后依次清空")
            meta_tags.append(f"范围: {st.get('clear_scope') or 'all'}")
        elif stype == "select_yinxing_deduct_coupons":
            kind_label = "抵扣券弹窗筛选勾选"
            dkw = str(st.get("deduct_keyword") or "").strip()
            detail = f"按「{dkw}」筛选并勾选对应抵扣券" if dkw else "打开「选择清除」弹窗并默认全选全部抵扣券"
            meta_tags.append("工具页 · 选择清除弹窗")
        elif stype == "compute_points_input":
            kind_label = "读取原积分并计算目标值"
            delta = str(st.get("points_delta") or "").strip()
            target = str(st.get("target_points") or "").strip()
            if delta:
                detail = f"读取会员当前积分后按增量 {delta} 计算新总积分并填入"
                meta_tags.append(f"增量模式: {delta}")
            elif target:
                detail = f"直接设置目标总积分为 {target}"
                meta_tags.append(f"目标值: {target}")
            else:
                detail = label
        elif stype == "check_coupon_checkboxes":
            kind_label = "精准勾选券复选框"
            detail = f"校验可用张数并勾选前 {st.get('target_quantity') or '1'} 张"
        elif stype == "click":
            kind_label = "最终提交（影子拦截点）" if is_final else "点击按钮"
            detail = label
            if st.get("accept_dialog"):
                meta_tags.append("自动确认二次弹窗")
            if is_final:
                meta_tags.append("写保护：影子模式未真实点击")
        elif stype == "dblclick":
            kind_label = "双击条目"
            detail = label
        elif stype == "wait_ms":
            kind_label = "等待接口返回"
            detail = f"等待 {st.get('ms') or 0} ms"
        elif stype == "extract_text":
            kind_label = "读取页面执行结果"
            detail = f"{label} → 存入 {st.get('save_as') or 'op_result'}"
        elif stype == "screenshot":
            kind_label = "留存结果截图"
            detail = label
        else:
            detail = label

        out.append(
            {
                "index": int(st.get("index") or (len(out) + 1)),
                "type": stype,
                "kind_label": kind_label,
                "label": label,
                "detail": detail,
                "is_final_submit": is_final,
                "selector": str(st.get("selector") or ""),
                "meta_tags": meta_tags,
            }
        )
    return out


def _extract_action_params(intent: str, fields: dict[str, Any]) -> list[dict[str, str]]:
    if not isinstance(fields, dict):
        return []
    params: list[dict[str, str]] = []
    uid = str(fields.get("uid") or "").strip()
    if uid:
        uid_cnt = len([u for u in uid.split(",") if u.strip()])
        params.append(
            {
                "label": f"会员ID{f' ({uid_cnt}人)' if uid_cnt > 1 else ''}",
                "value": uid,
                "tone": "uid",
            }
        )

    if intent == "yinxing_netfee_adjust":
        money = str(fields.get("money") or "").strip()
        if money:
            is_deduct = money.startswith("-")
            params.append(
                {
                    "label": "扣除网费" if is_deduct else "补发网费",
                    "value": f"{money} 元" if is_deduct else f"+{money.lstrip('+')} 元",
                    "tone": "deduct" if is_deduct else "credit",
                }
            )
    elif intent == "yinxing_cancel_coupon":
        kw = str(fields.get("coupon_keyword") or fields.get("coupon_name") or "").strip()
        qty = str(fields.get("quantity") or "1").strip()
        if kw:
            params.append({"label": "作废目标券", "value": f"「{kw}」× {qty} 张", "tone": "deduct"})
        params.append({"label": "查券范围", "value": "子门店 → 主连锁", "tone": "neutral"})
    elif intent == "yinxing_issue_coupon":
        cname = str(fields.get("coupon_name") or "").strip()
        qty = str(fields.get("quantity") or "1").strip()
        if cname:
            params.append({"label": "发放子门店券", "value": f"「{cname}」× {qty} 张", "tone": "credit"})
        params.append({"label": "选券策略", "value": "仅子门店 · 全区域优先", "tone": "neutral"})
    elif intent == "yinxing_points_adjust":
        delta = str(fields.get("points_delta") or "").strip()
        target = str(fields.get("target_points") or "").strip()
        if delta:
            is_neg = delta.startswith("-")
            params.append(
                {
                    "label": "扣除积分" if is_neg else "退回/补发积分",
                    "value": f"{delta} 分" if is_neg else f"+{delta.lstrip('+')} 分",
                    "tone": "deduct" if is_neg else "credit",
                }
            )
        elif target:
            params.append({"label": "设为目标总积分", "value": f"{target} 分", "tone": "points"})
    elif intent == "yinxing_update_level":
        lvl = str(fields.get("target_level") or "").strip()
        if lvl:
            params.append({"label": "目标等级", "value": lvl, "tone": "level"})
    elif intent == "yinxing_clear_netfee":
        scope = str(fields.get("clear_scope") or "all").strip()
        scope_text = {
            "all": "本金 + 全部赠送",
            "principal": "仅清除本金",
            "gift": "仅扣除全部赠送",
        }.get(scope, scope)
        params.append({"label": "清空范围", "value": scope_text, "tone": "deduct"})
    elif intent == "yinxing_clear_treat":
        params.append({"label": "操作内容", "value": "删除未使用的请客关联", "tone": "deduct"})
    elif intent == "yinxing_unbind_member":
        params.append({"label": "操作内容", "value": "解绑会员", "tone": "deduct"})
    elif intent == "yinxing_clear_deduct_coupons":
        params.append({"label": "清零范围", "value": "全部抵扣券", "tone": "deduct"})
    elif intent == "yinxing_select_clear_deduct_coupons":
        dkw = str(fields.get("deduct_keyword") or "").strip()
        params.append(
            {
                "label": "清除抵扣券",
                "value": f"筛选「{dkw}」" if dkw else "弹窗全选待核对",
                "tone": "deduct",
            }
        )

    remark = str(fields.get("remark") or "").strip()
    if remark:
        params.append({"label": "备注", "value": remark, "tone": "neutral"})
    return params


def _extract_store_info(decision: dict[str, Any] | None) -> dict[str, Any]:
    fields = (decision or {}).get("fields") if isinstance(decision, dict) else None
    if not isinstance(fields, dict):
        return {"status": "none"}
    clues = fields.get("_store_clues")
    if not isinstance(clues, dict):
        kw = str(fields.get("store_keyword") or "").strip()
        if kw:
            return {
                "status": "keyword_only",
                "store_name": kw,
                "source_label": "提取门店词",
            }
        return {"status": "none"}

    cat = clues.get("catalog_match") if isinstance(clues.get("catalog_match"), dict) else {}
    alias = clues.get("matched_alias") if isinstance(clues.get("matched_alias"), dict) else None
    mem = clues.get("memory_hit") if isinstance(clues.get("memory_hit"), dict) else None

    if alias and alias.get("mch_id"):
        return {
            "status": "matched",
            "store_name": str(alias.get("store_name") or alias.get("name") or ""),
            "server_id": str(alias.get("server_id") or ""),
            "mch_id": str(alias.get("mch_id") or ""),
            "chain_name": str(cat.get("chain_name") or clues.get("brand") or ""),
            "dominant_server_id": str(cat.get("dominant_server_id") or ""),
            "source": "alias",
            "source_label": "精确别名映射",
            "query": str(clues.get("branch_clean") or ""),
            "score": 1.0,
            "reason": f"命中精确门店别名：{alias.get('name') or alias.get('store_name')}",
            "is_online": True,
            "candidates": [],
        }

    if mem and mem.get("mch_id"):
        return {
            "status": "matched",
            "store_name": str(mem.get("store_name") or ""),
            "server_id": str(mem.get("server_id") or ""),
            "mch_id": str(mem.get("mch_id") or ""),
            "chain_name": str(cat.get("chain_name") or clues.get("brand") or ""),
            "dominant_server_id": str(cat.get("dominant_server_id") or ""),
            "source": "memory",
            "source_label": "人工记忆自动复用",
            "query": str(mem.get("matched_by") or ""),
            "score": 1.0,
            "reason": f"命中长期记忆：{mem.get('matched_by') or mem.get('store_name')}",
            "is_online": True,
            "candidates": [],
        }

    sel = cat.get("selected") if isinstance(cat.get("selected"), dict) else None
    cat_status = str(cat.get("status") or "")
    src = str(cat.get("source") or clues.get("branch_source") or "none")
    top_cands = [
        {
            "name": str(c.get("name") or ""),
            "server_id": str(c.get("server_id") or ""),
            "mch_id": str(c.get("mch_id") or ""),
            "score": c.get("score"),
            "is_online": c.get("is_online"),
        }
        for c in (cat.get("candidates") or [])[:4]
        if isinstance(c, dict)
    ]

    if sel and sel.get("mch_id"):
        return {
            "status": "matched",
            "store_name": str(sel.get("name") or ""),
            "server_id": str(sel.get("server_id") or ""),
            "mch_id": str(sel.get("mch_id") or ""),
            "chain_name": str(cat.get("chain_name") or clues.get("brand") or ""),
            "dominant_server_id": str(cat.get("dominant_server_id") or ""),
            "source": src,
            "source_label": SOURCE_LABELS.get(src, src),
            "query": str(cat.get("query") or clues.get("branch_clean") or ""),
            "score": cat.get("score"),
            "reason": str(cat.get("reason") or ""),
            "is_online": sel.get("is_online"),
            "candidates": top_cands,
        }

    if cat_status in ("ambiguous", "not_found"):
        return {
            "status": cat_status,
            "store_name": "",
            "server_id": "",
            "mch_id": "",
            "chain_name": str(cat.get("chain_name") or clues.get("brand") or ""),
            "dominant_server_id": str(cat.get("dominant_server_id") or ""),
            "source": src,
            "source_label": SOURCE_LABELS.get(src, src),
            "query": str(cat.get("query") or clues.get("branch_clean") or ""),
            "score": cat.get("score"),
            "reason": str(cat.get("reason") or ""),
            "candidates": top_cands,
        }

    kw = str(fields.get("store_keyword") or clues.get("brand") or "").strip()
    if kw:
        return {
            "status": "unverified",
            "store_name": kw,
            "server_id": str(clues.get("explicit_server_id") or ""),
            "mch_id": str(clues.get("explicit_mch_id") or ""),
            "chain_name": str(clues.get("brand") or ""),
            "source": src,
            "source_label": SOURCE_LABELS.get(src, src),
            "query": str(clues.get("branch_clean") or ""),
            "reason": "该群暂未绑定连锁清单，将按提取门店词搜索",
            "candidates": [],
        }

    return {"status": "none"}


def _classify_gate(status: str, reason: str, provider_used: str) -> dict[str, str] | None:
    r = str(reason or "")
    if status == "need_human":
        if "WinError 10061" in r or "大模型调用全部失败" in r:
            return {"code": "llm_offline", "label": "本地模型离线", "tone": "warn"}
        if "不补网费" in r:
            return {"code": "no_netfee_group", "label": "不补网费群拦截", "tone": "danger"}
        if "退款" in r or "敏感词" in r:
            return {"code": "refund_or_sensitive", "label": "退款/敏感风控拦截", "tone": "danger"}
        if "门店" in r or "歧义" in r or "未匹配" in r or "连锁" in r:
            return {"code": "store_ambiguous", "label": "门店识别歧义", "tone": "warn"}
        if "裸" in r or "未说明具体操作" in r:
            return {"code": "bare_uid", "label": "裸ID缺少指令", "tone": "warn"}
        if "多次" in r or "核对" in r or "金额" in r or "跨店" in r or "通用" in r:
            return {"code": "risk_guard", "label": "高危资金/风控拦截", "tone": "danger"}
        if "图片" in r or "截图" in r:
            return {"code": "media_human", "label": "待人工核图", "tone": "warn"}
        return {"code": "need_human", "label": "已拦截转人工", "tone": "danger"}
    if status == "ignored":
        if "同事" in r or "机器人" in r:
            return {"code": "staff_ignore", "label": "同事/机器人消息", "tone": "muted"}
        if "寒暄" in r or "确认词" in r or "短语" in r:
            return {"code": "chitchat_ignore", "label": "简短寒暄/确认", "tone": "muted"}
        if "系统" in r or "撤回" in r:
            return {"code": "system_ignore", "label": "系统通知/撤回", "tone": "muted"}
        return {"code": "ignored", "label": "已静默忽略", "tone": "muted"}
    return None


def _build_workflow_steps(
    decision: dict[str, Any] | None,
    action_result: dict[str, Any] | None,
    action_results: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    dec = decision if isinstance(decision, dict) else {}
    ar = action_result if isinstance(action_result, dict) else {}
    ar_data = ar.get("data") if isinstance(ar.get("data"), dict) else {}

    planned = dec.get("actions") if isinstance(dec.get("actions"), list) else []
    sub_results = (
        ar_data.get("sub_results")
        if isinstance(ar_data.get("sub_results"), list) and ar_data.get("sub_results")
        else (action_results if isinstance(action_results, list) and action_results else [])
    )
    sim_plans = ar_data.get("_simulated_plans") if isinstance(ar_data.get("_simulated_plans"), list) else []

    steps: list[dict[str, Any]] = []

    # Case A: Composite workflow (2+ sub_results or 2+ planned actions)
    if len(sub_results) >= 2 or len(planned) >= 2:
        total = max(len(sub_results), len(planned))
        for i in range(total):
            sr = sub_results[i] if i < len(sub_results) and isinstance(sub_results[i], dict) else {}
            pa = planned[i] if i < len(planned) and isinstance(planned[i], dict) else {}
            intent = str(sr.get("action_name") or pa.get("intent") or "")
            meta = INTENT_META.get(intent, {"title": intent or f"动作 {i + 1}", "icon": "⚡", "tone": "other", "page": "银杏网页版"})

            sr_data = sr.get("data") if isinstance(sr.get("data"), dict) else {}
            pa_fields = pa.get("fields") if isinstance(pa.get("fields"), dict) else {}
            merged_fields = {**pa_fields, **{k: v for k, v in sr_data.items() if not str(k).startswith("_")}}

            plan = (
                sr_data.get("_simulated_plan")
                or sr_data.get("_dry_plan")
                or (sim_plans[i] if i < len(sim_plans) else None)
            )
            real_logs = sr_data.get("_step_logs") if isinstance(sr_data.get("_step_logs"), list) else None
            browser_steps = _normalize_real_step_logs(real_logs) if real_logs else _normalize_browser_steps(plan)
            tone = meta["tone"]
            if intent == "yinxing_netfee_adjust" and str(merged_fields.get("money") or "").strip().startswith("-"):
                tone = "deduct"
            elif intent == "yinxing_points_adjust" and str(merged_fields.get("points_delta") or "").strip().startswith("-"):
                tone = "deduct"

            is_deduct_phase = intent in DEDUCT_INTENTS or tone == "deduct"
            phase = "前置扣减 / 核销" if is_deduct_phase else "后续补发 / 变更"

            steps.append(
                {
                    "step_no": i + 1,
                    "total_steps": total,
                    "intent": intent,
                    "title": meta["title"],
                    "icon": meta["icon"],
                    "tone": tone,
                    "phase": phase,
                    "target_page": meta["page"],
                    "params": _extract_action_params(intent, merged_fields),
                    "summary": _clean_summary(sr.get("summary") or (plan.get("preview_summary") if isinstance(plan, dict) else "")),
                    "success": bool(sr.get("success", True)) if sr else None,
                    "dry_run": bool(sr.get("dry_run", True)),
                    "shadow_simulated": bool(sr_data.get("_shadow_simulated", ar_data.get("_shadow_simulated", False))),
                    "screenshot_url": _screenshot_path_to_url(sr.get("screenshot_path")),
                    "error": str(sr.get("error") or ""),
                    "browser_steps": browser_steps,
                }
            )
        return steps

    # Case B: Single action executed or planned
    intent = str(ar.get("action_name") or dec.get("intent") or "")
    if not intent and len(planned) == 1 and isinstance(planned[0], dict):
        intent = str(planned[0].get("intent") or "")
    if not intent:
        return []

    meta = INTENT_META.get(intent, {"title": intent, "icon": "⚡", "tone": "other", "page": "银杏网页版"})
    dec_fields = dec.get("fields") if isinstance(dec.get("fields"), dict) else {}
    pa_fields = planned[0].get("fields") if len(planned) == 1 and isinstance(planned[0], dict) and isinstance(planned[0].get("fields"), dict) else {}
    merged_fields = {**dec_fields, **pa_fields, **{k: v for k, v in ar_data.items() if not str(k).startswith("_")}}

    plan = ar_data.get("_simulated_plan") or ar_data.get("_dry_plan")
    real_logs = ar_data.get("_step_logs") if isinstance(ar_data.get("_step_logs"), list) else None
    browser_steps = _normalize_real_step_logs(real_logs) if real_logs else _normalize_browser_steps(plan)
    tone = meta["tone"]
    if intent == "yinxing_netfee_adjust" and str(merged_fields.get("money") or "").strip().startswith("-"):
        tone = "deduct"
    elif intent == "yinxing_points_adjust" and str(merged_fields.get("points_delta") or "").strip().startswith("-"):
        tone = "deduct"

    steps.append(
        {
            "step_no": 1,
            "total_steps": 1,
            "intent": intent,
            "title": meta["title"],
            "icon": meta["icon"],
            "tone": tone,
            "phase": "单步执行",
            "target_page": meta["page"],
            "params": _extract_action_params(intent, merged_fields),
            "summary": _clean_summary(ar.get("summary") or (plan.get("preview_summary") if isinstance(plan, dict) else "")),
            "success": bool(ar.get("success", True)) if ar else None,
            "dry_run": bool(ar.get("dry_run", True)),
            "shadow_simulated": bool(ar_data.get("_shadow_simulated", False)),
            "screenshot_url": _screenshot_path_to_url(ar.get("screenshot_path")),
            "error": str(ar.get("error") or ""),
            "browser_steps": browser_steps,
        }
    )
    return steps


def build_trace_view(
    msg_row: dict[str, Any],
    *,
    brain_audit: dict[str, Any] | None = None,
    sender_audit: dict[str, Any] | None = None,
    human_item: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize a processed_messages row + audit logs into a visual-ready trace object."""
    ba = brain_audit if isinstance(brain_audit, dict) else {}
    sa = sender_audit if isinstance(sender_audit, dict) else {}
    hq = human_item if isinstance(human_item, dict) else None

    decision = ba.get("decision") if isinstance(ba.get("decision"), dict) else {}
    action_result = ba.get("action_result") if isinstance(ba.get("action_result"), dict) else None
    action_results = ba.get("action_results") if isinstance(ba.get("action_results"), list) else None

    status = str(msg_row.get("status") or ba.get("status") or "")
    provider_used = str(ba.get("provider_used") or "")
    reason = str(ba.get("reason") or decision.get("reason") or "")
    missing_fields = [str(x) for x in (decision.get("missing_fields") or []) if str(x).strip()]

    workflow_steps = _build_workflow_steps(decision, action_result, action_results)
    store_info = _extract_store_info(decision)
    gate_info = _classify_gate(status, reason, provider_used)

    is_real_dry_run_pause = bool(
        status == "need_human"
        and isinstance(action_result, dict)
        and action_result.get("dry_run") is True
        and not (isinstance(action_result.get("data"), dict) and action_result["data"].get("_shadow_simulated"))
    )
    screenshot_url = _screenshot_path_to_url(
        action_result.get("screenshot_path") if isinstance(action_result, dict) else ""
    )
    if not screenshot_url and workflow_steps:
        screenshot_url = next((s.get("screenshot_url") or "" for s in workflow_steps if s.get("screenshot_url")), "")

    is_composite = len(workflow_steps) >= 2
    if status == "shadow_ready":
        if missing_fields and not action_result:
            outcome_kind = "missing_fields"
        elif workflow_steps and any(s.get("browser_steps") or s.get("summary") for s in workflow_steps):
            outcome_kind = "shadow_executed"
        else:
            outcome_kind = "direct_reply"
    elif status == "sent":
        outcome_kind = "sent"
    elif is_real_dry_run_pause:
        outcome_kind = "awaiting_confirm"
    elif status == "need_human":
        outcome_kind = "need_human"
    elif status == "ignored":
        outcome_kind = "ignored"
    elif status == "received":
        outcome_kind = "processing"
    else:
        outcome_kind = "failed"

    mem_hit = None
    if isinstance(decision.get("fields"), dict):
        mh = decision["fields"].get("_memory_hit")
        if isinstance(mh, dict):
            mem_hit = mh

    human_queue_info = None
    if hq and hq.get("id") is not None:
        hq_ctx = hq.get("context") if isinstance(hq.get("context"), dict) else {}
        human_queue_info = {
            "queue_id": int(hq["id"]),
            "resolved": bool(hq.get("resolved")),
            "resolved_at": str(hq.get("resolved_at") or ""),
            "resolution": hq.get("resolution") if isinstance(hq.get("resolution"), dict) else {},
            "candidate_stores": hq_ctx.get("candidate_stores") or [],
            "suggested_keywords": hq_ctx.get("suggested_keywords") or [],
            "suggested_template": str(hq_ctx.get("suggested_template") or ""),
        }

    return {
        "rowid": msg_row.get("rowid"),
        "msg_hash": str(msg_row.get("msg_hash") or ""),
        "session_name": str(msg_row.get("session_name") or ""),
        "session_type": str(msg_row.get("session_type") or "group"),
        "sender_name": str(msg_row.get("sender_name") or ""),
        "carrier_type": str(msg_row.get("carrier_type") or "text"),
        "content_preview": str(msg_row.get("content_preview") or ""),
        "created_at": str(msg_row.get("created_at") or ""),
        "updated_at": str(msg_row.get("updated_at") or ""),
        "status": status,
        "outcome_kind": outcome_kind,
        "intent": str(msg_row.get("intent") or decision.get("intent") or ""),
        "confidence": msg_row.get("confidence") if msg_row.get("confidence") is not None else decision.get("confidence"),
        "reply_text": str(msg_row.get("reply_text") or ""),
        "provider_used": provider_used,
        "reason": reason,
        "decision_reason": str(decision.get("reason") or ""),
        "is_composite": is_composite,
        "missing_fields": missing_fields,
        "memory_hit": mem_hit,
        "store": store_info,
        "workflow_steps": workflow_steps,
        "gate": gate_info,
        "human_queue": human_queue_info,
        "screenshot_url": screenshot_url,
        "awaiting_confirm": is_real_dry_run_pause,
        "sender": {
            "shadow": bool(sa.get("shadow", status == "shadow_ready")),
            "sent": bool(sa.get("sent", status == "sent")),
            "reason": str(sa.get("reason") or ""),
        },
        "is_llm_offline_error": bool(gate_info and gate_info.get("code") == "llm_offline"),
        "raw_audit": {
            "provider_used": provider_used,
            "reason": reason,
            "decision": decision,
            "action_result": action_result,
        },
    }
