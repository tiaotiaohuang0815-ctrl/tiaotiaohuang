"""FastAPI backend for the WeCom Autopilot Visual Control Panel.

Launch with:
    python -m src.web_ui.server
or:
    python -m src.main --mode ui
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.brain.composite import extract_composite_actions
from src.brain.memory import HumanResolutionRequest, MemoryEngine, normalize_text_template
from src.brain.models import (
    BrainDecision,
    CarrierType,
    IncomingMessage,
    MessageCategory,
    SessionType,
)
from src.brain.providers import BaseLLMProvider, LLMError, LLMRequest, LLMResponse, LLMRouter, build_provider
from src.brain.store_catalog import (
    CatalogStore,
    StoreCatalogMatcher,
    StoreCatalogSettings,
    analyze_chain_servers,
    export_chain_csv,
    parse_stores_import,
)
from src.brain.store_resolver import StoreAliasesSettings, StoreCandidate, StoreResolver
from src.config import (
    ActionFlowConfig,
    GroupPolicyConfig,
    ProviderConfig,
    ReplyGlobalConfig,
    ReplyRuleConfig,
    WebActionsConfig,
    WhitelistConfig,
    load_raw_settings_yaml,
    load_settings,
    save_action_flows_yaml,
    save_replies_yaml,
    save_settings_yaml,
    save_store_aliases_yaml,
    save_store_catalog_yaml,
    save_uia_selectors_yaml,
    update_env_var,
)
from src.listener.message_types import detect_carrier_type
from src.ops.listener_manager import ListenerProcessManager
from src.ops.local_llm import LMStudioController
from src.ops.runtime import is_paused
from src.pipeline import AutopilotPipeline
from src.storage.db import StateStore
from src.web_actions.browser import PlaywrightExecutor
from src.web_actions.flow_runner import register_yaml_flows, simulate_flow_plan
from src.web_actions.registry import ActionRegistry
from src.web_actions.sample_actions import register_default_actions

ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


class ToggleBoolPayload(BaseModel):
    enabled: bool


class ListenerStartPayload(BaseModel):
    mode: Literal["shadow", "run"] = "shadow"


class ReplyLogicPayload(BaseModel):
    reply_global: ReplyGlobalConfig
    rules: list[ReplyRuleConfig]
    templates: dict[str, str]
    group_policy: GroupPolicyConfig
    min_confidence: float = Field(ge=0.0, le=1.0)
    mask_pii: bool = True
    sensitive_keywords: list[str] = Field(default_factory=list)


class ActionFlowsPayload(BaseModel):
    flows: list[ActionFlowConfig]
    web_actions: WebActionsConfig


class FlowPreviewPayload(BaseModel):
    flow: ActionFlowConfig
    sample_fields: dict[str, Any] = Field(default_factory=dict)
    run_browser: bool = False


class WhitelistRoiPayload(BaseModel):
    whitelist: WhitelistConfig
    uia_selectors: dict[str, Any]


class ProviderEditItem(BaseModel):
    name: str
    protocol: Literal["openai_compatible", "gemini", "anthropic", "local_reserved"]
    enabled: bool = True
    model: str
    base_url: str = ""
    supports_vision: bool = False
    temperature: float = 0.1
    api_key_env_var: str = ""
    new_api_key: str = ""


class ProvidersPayload(BaseModel):
    providers: list[ProviderEditItem]
    timeout_seconds: float = 30.0
    max_retries_per_provider: int = 2


class ProviderTestPayload(BaseModel):
    provider_name: str


class LocalLLMLoadPayload(BaseModel):
    model_key: str = ""
    context_length: int = 4096
    gpu: str = "max"
    ttl_seconds: int = 0
    enable_channel: bool = True
    move_to_top: bool = False


class LocalLLMStopPayload(BaseModel):
    disable_channel: bool = True


class SimulatePayload(BaseModel):
    session_name: str = "【VIP】【深圳BE电竞】售后群"
    session_type: Literal["direct", "group"] = "group"
    sender_name: str = "BE电竞（南岭汇佳店）客服 @微信"
    carrier_type: str = "auto"
    text: str = ""
    mode: Literal["auto", "offline_rule_test", "live_llm"] = "auto"
    save_to_db: bool = False


class StoreResolveTestPayload(BaseModel):
    session_name: str
    sender_name: str = ""
    text: str = ""
    candidates: list[StoreCandidate] = Field(default_factory=list)


class StoreCatalogImportPayload(BaseModel):
    raw_text: str
    filter_keyword: str = ""
    filter_server_id: str = ""


class StoreCatalogFetchYinxingPayload(BaseModel):
    filter_keyword: str = ""
    filter_server_id: str = ""
    probe_online: bool = True


class StoreCatalogCheckOnlinePayload(BaseModel):
    stores: list[CatalogStore] = Field(default_factory=list)


class StoreCatalogTestPayload(BaseModel):
    session_name: str
    sender_name: str = ""
    text: str = ""
    chain_id: str = ""


class MemoryCreatePayload(BaseModel):
    memory_type: Literal[
        "sender_store",
        "keyword_store",
        "intent_case",
        "reply_case",
        "ignore_sender",
        "ignore_case",
    ]
    scope_group: str = ""
    chain_id: str = ""
    sender_name: str = ""
    match_keywords: list[str] = Field(default_factory=list)
    sample_text: str = ""
    text_template: str = ""
    resolved_category: str = "actionable"
    resolved_intent: str = ""
    server_id: str = ""
    mch_id: str = ""
    store_name: str = ""
    reply_template: str = ""
    note: str = ""


class MemoryTestPayload(BaseModel):
    session_name: str
    sender_name: str = ""
    text: str = ""


class _OfflineHeuristicProvider(BaseLLMProvider):
    """Rule-based offline simulator so users can test rules & flows before adding an API key."""

    def __init__(
        self,
        rules: list[ReplyRuleConfig],
        flows: list[ActionFlowConfig],
        store_aliases: StoreAliasesSettings | None = None,
        store_catalog: StoreCatalogSettings | None = None,
        memory_engine: MemoryEngine | None = None,
    ) -> None:
        super().__init__(
            ProviderConfig(
                name="offline-simulator",
                protocol="openai_compatible",
                enabled=True,
                model="offline-rule-matcher",
                api_key="offline",
            )
        )
        self._rules = [r for r in rules if r.enabled]
        self._flows = {f.name: f for f in flows if f.enabled}
        self._resolver = StoreResolver(store_aliases, store_catalog, memory_engine=memory_engine)

    def complete(self, request: LLMRequest) -> LLMResponse:
        import json as _json

        raw_prompt = request.user_prompt
        msg_text = raw_prompt
        session_name = ""
        sender_name = ""
        # Parse structured JSON block embedded in user_prompt
        j_start = raw_prompt.find("{")
        if j_start != -1:
            try:
                meta = _json.loads(raw_prompt[j_start:])
                msg_text = str(meta.get("text") or "")
                session_name = str(meta.get("session_name") or "")
                sender_name = str(meta.get("sender_name") or "")
            except Exception:
                pass

        extracted: dict[str, Any] = {}
        # Extract ALL 8-digit member UIDs (supports batch e.g. '25688959，25688962各补17')
        uids = re.findall(r"(?<!\d)(\d{8})(?!\d)", msg_text)
        unique_uids = list(dict.fromkeys(uids))
        if unique_uids:
            extracted["uid"] = ",".join(unique_uids)
            extracted["query_key"] = extracted["uid"]

        # Multi-source store resolution (alias > text > sender nickname > group title)
        clues = self._resolver.resolve_clues(
            session_name=session_name,
            sender_name=sender_name,
            text=msg_text,
        )
        if clues.search_queries:
            extracted["store_keyword"] = clues.search_queries[0]

        phone_match = re.search(r"1[3-9]\d{9}|\[PHONE_\d+\]", msg_text)
        if phone_match:
            extracted["phone"] = phone_match.group(0)
            extracted.setdefault("query_key", phone_match.group(0))

        order_match = re.search(r"(?:单号|订单|order[_\s-]?no)[：:\s#]*([A-Za-z0-9_-]{3,24})", msg_text, re.IGNORECASE)
        if order_match:
            extracted["order_no"] = order_match.group(1)
            extracted.setdefault("query_key", order_match.group(1))

        # 0) Composite multi-action detector (handles 2-step & 3-step combos: 核销多张券+补网费, 网费+发券+改等级, 扣积分+补网费, 扣券再补券)
        comp_actions = extract_composite_actions(msg_text, branch_raw=clues.branch_raw)
        valid_comp = [a for a in comp_actions if a.intent in self._flows]
        if len(valid_comp) >= 2:
            for a in valid_comp:
                if extracted.get("store_keyword") and not a.fields.get("store_keyword"):
                    a.fields["store_keyword"] = extracted["store_keyword"]
                if extracted.get("uid") and not a.fields.get("uid"):
                    a.fields["uid"] = extracted["uid"]
            joined_intent = "+".join(a.intent for a in valid_comp)
            payload = BrainDecision(
                message_category=MessageCategory.ACTIONABLE,
                intent=joined_intent,
                confidence=0.93,
                fields=extracted,
                actions=valid_comp,
                missing_fields=[],
                need_human=False,
                reason=f"离线规则模拟识别为【综合工作流({len(valid_comp)}步)】：{' → '.join(a.intent for a in valid_comp)}",
            ).model_dump()
            return LLMResponse(
                provider_name="offline-simulator",
                protocol="offline",
                model="rule-matcher",
                raw_text=str(payload),
                parsed_json=payload,
            )
        if len(valid_comp) == 1 and valid_comp[0].intent == "yinxing_points_adjust":
            act0 = valid_comp[0]
            merged_f = {**extracted, **act0.fields}
            flow = self._flows["yinxing_points_adjust"]
            missing = [req.label or req.name for req in flow.required_fields if not merged_f.get(req.name)]
            if not merged_f.get("points_delta") and not merged_f.get("target_points"):
                missing.append("增减积分数或目标积分")
            payload = BrainDecision(
                message_category=MessageCategory.ACTIONABLE,
                intent="yinxing_points_adjust",
                confidence=0.91,
                fields=merged_f,
                actions=[act0.model_copy(update={"fields": merged_f})],
                missing_fields=missing,
                need_human=False,
                reason="离线规则模拟识别为【银杏·补扣/修改积分】",
            ).model_dump()
            return LLMResponse(
                provider_name="offline-simulator",
                protocol="offline",
                model="rule-matcher",
                raw_text=str(payload),
                parsed_json=payload,
            )

        # Detect Yinxing core 4 + 1 intents cleanly
        intent: str | None = None
        reason = ""

        if any(k in msg_text for k in ("作废", "核销", "取消券", "撤销券", "删券")) and any(c in msg_text for c in ("券", "卷")):
            intent = "yinxing_cancel_coupon"
            reason = "离线规则模拟识别为【银杏·作废优惠券】"
            cm = (
                re.search(
                    r"(?:把|将)(?:那张|这张|刚才的|错发的)?[「\"“]?([\u4e00-\u9fffA-Za-z0-9.+-]{2,24}[券卷])[」\"”]?\s*(?:作废|核销|取消|撤销|删)",
                    msg_text,
                )
                or re.search(
                    r"(?:作废|核销|取消|撤销|删除?)(?:掉|一下)?(?:那张|这张|一张|1张|两张|2张)?[「\"“]?([\u4e00-\u9fffA-Za-z0-9.+-]{2,24}[券卷])[」\"”]?",
                    msg_text,
                )
            )
            if cm:
                extracted["coupon_keyword"] = cm.group(1).replace("卷", "券")
        elif any(k in msg_text for k in ("发券", "补发", "发一张", "发两张", "发个", "发1张", "发2张", "发3张", "送一张", "送个")) and any(c in msg_text for c in ("券", "卷")):
            intent = "yinxing_issue_coupon"
            reason = "离线规则模拟识别为【银杏·发放优惠券】"
            qm = re.search(r"(\d+)\s*张", msg_text)
            extracted["quantity"] = qm.group(1) if qm else "1"
            cm = re.search(r"(?:发|补发|送)(?:一下)?(?:\d+张|一张|两张|个)?[「\"“]?([\u4e00-\u9fffA-Za-z0-9.+-]{2,24}[券卷])[」\"”]?", msg_text)
            if cm:
                extracted["coupon_name"] = cm.group(1).replace("卷", "券")
        elif any(k in msg_text for k in ("改等级", "修改等级", "改会员等级", "修改会员等级", "改一下", "改成", "调成", "升级到", "升到", "调到")) and any(
            k in msg_text for k in ("等级", "临时会员", "会员", "VIP", "vip", "黄金", "白银", "钻石", "黑金", "王者", "铂金")
        ):
            intent = "yinxing_update_level"
            reason = "离线规则模拟识别为【银杏·修改会员等级】"
            # Strip explicit store suffix (e.g. '螠蛇店') before extracting target level
            lvl_text = msg_text.replace(clues.branch_raw, "") if clues.branch_raw else msg_text
            lm = re.search(
                r"(?:改一下|改成|改为|调成|调为|修改为|升级到|升到|调到)[「\"“]?([\u4e00-\u9fffA-Za-z0-9]{1,8}?(?:会员|等级|卡|VIP)|[\u4e00-\u9fffA-Za-z0-9]{2,8})[」\"”]?",
                lvl_text,
                re.IGNORECASE,
            )
            if lm:
                extracted["target_level"] = lm.group(1).strip()
        elif any(k in msg_text for k in ("网费清空", "清空网费", "清零网费", "网费清零", "清除本金", "清空本金", "扣除全部赠送", "清空赠送")):
            intent = "yinxing_clear_netfee"
            if "本金" in msg_text and "赠送" not in msg_text and "网费" not in msg_text:
                extracted["clear_scope"] = "principal"
            elif "赠送" in msg_text and "本金" not in msg_text and "网费" not in msg_text:
                extracted["clear_scope"] = "gift"
            else:
                extracted["clear_scope"] = "all"
        elif any(k in msg_text for k in ("补网费", "扣网费", "补发网费", "扣除网费", "网费", "各补", "各扣", "停车费", "出红奖励", "奖励")) or re.search(
            r"(?:各?补发?|各?扣|减)(?:一下)?[\u4e00-\u9fff]{0,6}\s*\d+(?:\.\d+)?", msg_text
        ):
            intent = "yinxing_netfee_adjust"
            reason = f"离线规则模拟识别为【银杏·补扣网费】（门店来源: {clues.branch_source}）"
            deduct_m = re.search(r"(?:各?扣掉|各?扣除|减去|各?扣|减|-)\s*(\d+(?:\.\d+)?)", msg_text)
            add_m = (
                re.search(r"(?:各?补发|帮补|各?补|赠送?|送|充|奖励|\+)(?:一下)?[\u4e00-\u9fff]{0,6}\s*(\d+(?:\.\d+)?)", msg_text)
                or re.search(r"(?:维护内容[：:\s]*)?(\d+(?:\.\d+)?)\s*(?:元|块)?\s*网费", msg_text)
            )
            if deduct_m:
                extracted["money"] = f"-{deduct_m.group(1)}"
                tail = msg_text[deduct_m.end() :]
            elif add_m:
                extracted["money"] = add_m.group(1)
                tail = msg_text[add_m.end() :]
            else:
                tail = ""
            # Extract remark after amount (e.g. '停车费', '机器故障', '电脑重启') or reward prefix ('出红奖励')
            rm = re.search(r"(?:备注|原因)[：:\s]*([\u4e00-\u9fffA-Za-z0-9_-]{1,20})", msg_text)
            if rm:
                extracted["remark"] = rm.group(1)
            elif "出红奖励" in msg_text:
                extracted["remark"] = "出红奖励"
            elif "奖励" in msg_text:
                rw_m = re.search(r"([\u4e00-\u9fffA-Za-z0-9]{0,6}奖励)", msg_text)
                if rw_m:
                    extracted["remark"] = rw_m.group(1)
            else:
                cleaned_tail = re.sub(r"^(?:元|块(?:钱)?)?\s*(?:网费)?\s*", "", tail).strip()
                cleaned_tail = re.sub(r"@\S+", "", cleaned_tail).strip()
                if cleaned_tail and len(cleaned_tail) <= 20:
                    extracted["remark"] = cleaned_tail
        elif any(k in msg_text for k in ("查会员", "会员信息", "查一下等级", "查等级", "查余额", "查积分")):
            intent = "yinxing_member_info"
            reason = "离线规则模拟识别为【银杏·会员信息查询】"

        if intent and intent in self._flows:
            flow = self._flows[intent]
            missing = [req.label or req.name for req in flow.required_fields if not extracted.get(req.name)]
            payload = BrainDecision(
                message_category=MessageCategory.ACTIONABLE,
                intent=intent,
                confidence=0.91,
                fields=extracted,
                missing_fields=missing,
                need_human=False,
                reason=reason,
            ).model_dump()
        elif extracted.get("query_key") or extracted.get("order_no"):
            payload = BrainDecision(
                message_category=MessageCategory.ACTIONABLE,
                intent="echo_lookup",
                confidence=0.85,
                fields=extracted,
                need_human=False,
                reason="离线规则模拟提取到查询字段，路由到 echo_lookup",
            ).model_dump()
        else:
            payload = BrainDecision(
                message_category=MessageCategory.IGNORE,
                confidence=0.82,
                reason="离线规则模拟未检测到业务字段或规则关键词，判定为无需插话",
            ).model_dump()

        return LLMResponse(
            provider_name="offline-simulator",
            protocol="offline",
            model="rule-matcher",
            raw_text=str(payload),
            parsed_json=payload,
        )


def _derive_env_var_name(provider_name: str, protocol: str) -> str:
    defaults = {
        "gemini": "GEMINI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
    }
    if protocol in defaults and "gemini" in provider_name.lower() or protocol == "anthropic":
        return defaults.get(protocol, "CUSTOM_LLM_API_KEY")
    clean = re.sub(r"[^A-Za-z0-9]+", "_", provider_name).strip("_").upper()
    return f"{clean}_API_KEY" if clean else "CUSTOM_LLM_API_KEY"


def create_app(project_root: Path | None = None) -> FastAPI:
    root = (project_root or Path(__file__).resolve().parents[2]).resolve()
    static_dir = Path(__file__).resolve().parent / "static"

    app = FastAPI(title="WeCom Autopilot Visual Control Panel", version="0.2.0")
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    def get_settings():
        return load_settings(root)

    def get_store(settings) -> StateStore:
        return StateStore(root / settings.app.db_path)

    listener_manager = ListenerProcessManager(root)

    def get_local_llm_controller(settings) -> LMStudioController:
        local_p = next((p for p in settings.llm.providers if p.protocol == "local_reserved"), None)
        base_url = (local_p.base_url if local_p and local_p.base_url else "http://127.0.0.1:1234/v1").strip()
        return LMStudioController(base_url=base_url)

    def _sync_local_provider_yaml(
        *,
        enabled: bool | None = None,
        model: str | None = None,
        base_url: str | None = None,
        supports_vision: bool | None = None,
        move_to_top: bool = False,
    ) -> None:
        raw = load_raw_settings_yaml(root)
        provs = raw.setdefault("llm", {}).setdefault("providers", [])
        idx = next((i for i, p in enumerate(provs) if isinstance(p, dict) and p.get("protocol") == "local_reserved"), -1)
        if idx == -1:
            entry: dict[str, Any] = {
                "name": "local-lmstudio",
                "protocol": "local_reserved",
                "enabled": bool(enabled) if enabled is not None else False,
                "base_url": base_url or "http://127.0.0.1:1234/v1",
                "model": model or "qwen2.5-vl-7b-instruct",
                "api_key": "lm-studio",
                "supports_vision": True if supports_vision is None else supports_vision,
                "temperature": 0.1,
            }
            provs.append(entry)
            idx = len(provs) - 1
        else:
            if enabled is not None:
                provs[idx]["enabled"] = enabled
            if model:
                provs[idx]["model"] = model
            if base_url:
                provs[idx]["base_url"] = base_url
            if supports_vision is not None:
                provs[idx]["supports_vision"] = supports_vision
        if move_to_top and idx > 0:
            item = provs.pop(idx)
            provs.insert(0, item)
        save_settings_yaml(root, raw)

    @app.get("/", include_in_schema=False)
    def index():
        idx = static_dir / "index.html"
        if not idx.exists():
            raise HTTPException(status_code=404, detail="UI assets not found")
        return FileResponse(idx)

    @app.get("/api/overview")
    def api_overview():
        settings = get_settings()
        store = get_store(settings)
        try:
            stats = store.get_dashboard_stats()
        finally:
            store.close()
        router = LLMRouter(settings.llm)
        reg = register_yaml_flows(register_default_actions(ActionRegistry()), settings.action_flows)
        local_st = get_local_llm_controller(settings).get_status(include_downloaded=False)
        local_p = next((p for p in settings.llm.providers if p.protocol == "local_reserved"), None)
        listener_st = listener_manager.get_status(check_window=False, max_log_lines=12)
        return {
            "shadow_mode": settings.app.shadow_mode,
            "shadow_passive_scan": settings.app.shadow_passive_scan,
            "paused": is_paused(root / settings.app.pause_file),
            "wecom_version": settings.uia_selectors.get("detected_version", "unknown"),
            "wecom_strategy": settings.uia_selectors.get("strategy", "visual_roi"),
            "group_require_at_me": settings.group_policy.require_at_me,
            "dry_run_writes": settings.web_actions.dry_run_writes,
            "shadow_skip_web_browser": settings.web_actions.shadow_skip_web_browser,
            "whitelist_counts": {
                "group_exact": len(settings.whitelist.group.exact),
                "group_regex": len(settings.whitelist.group.regex),
                "direct_exact": len(settings.whitelist.direct.exact),
                "direct_regex": len(settings.whitelist.direct.regex),
            },
            "listener": listener_st,
            "stats": stats,
            "providers": router.list_provider_status(),
            "local_llm": {
                "installed": local_st["installed"],
                "server_running": local_st["server_running"],
                "loaded_count": local_st["loaded_count"],
                "loaded_models": local_st["loaded_models"],
                "channel_enabled": bool(local_p.enabled) if local_p else False,
                "configured_model": local_p.model if local_p else "",
            },
            "action_count": len(reg.list_specs()),
            "reply_rule_count": len(settings.reply_rules),
        }

    @app.post("/api/control/shadow")
    def api_toggle_shadow(payload: ToggleBoolPayload):
        raw = load_raw_settings_yaml(root)
        raw.setdefault("app", {})["shadow_mode"] = payload.enabled
        save_settings_yaml(root, raw)
        return {"ok": True, "shadow_mode": payload.enabled}

    @app.post("/api/control/pause")
    def api_toggle_pause(payload: ToggleBoolPayload):
        settings = get_settings()
        pause_path = root / settings.app.pause_file
        if payload.enabled:
            pause_path.write_text("paused via visual control panel\n", encoding="utf-8")
        elif pause_path.exists():
            pause_path.unlink()
        return {"ok": True, "paused": pause_path.exists()}

    @app.get("/api/reply-logic")
    def api_get_reply_logic():
        settings = get_settings()
        reg = register_yaml_flows(register_default_actions(ActionRegistry()), settings.action_flows)
        return {
            "reply_global": settings.reply_global.model_dump(),
            "rules": [r.model_dump() for r in settings.reply_rules],
            "templates": settings.replies,
            "group_policy": settings.group_policy.model_dump(),
            "min_confidence": settings.llm.min_confidence,
            "mask_pii": settings.llm.mask_pii,
            "sensitive_keywords": settings.llm.sensitive_keywords,
            "available_actions": reg.list_specs(),
        }

    @app.put("/api/reply-logic")
    def api_save_reply_logic(payload: ReplyLogicPayload):
        save_replies_yaml(
            root,
            reply_global=payload.reply_global,
            rules=payload.rules,
            templates=payload.templates,
        )
        raw = load_raw_settings_yaml(root)
        raw["group_policy"] = payload.group_policy.model_dump()
        raw.setdefault("llm", {})
        raw["llm"]["min_confidence"] = payload.min_confidence
        raw["llm"]["mask_pii"] = payload.mask_pii
        raw["llm"]["sensitive_keywords"] = payload.sensitive_keywords
        save_settings_yaml(root, raw)
        return {"ok": True}

    @app.get("/api/action-flows")
    def api_get_action_flows():
        settings = get_settings()
        builtins = register_default_actions(ActionRegistry()).list_specs()
        return {
            "flows": [f.model_dump() for f in settings.action_flows],
            "builtin_actions": builtins,
            "web_actions": settings.web_actions.model_dump(),
        }

    @app.put("/api/action-flows")
    def api_save_action_flows(payload: ActionFlowsPayload):
        save_action_flows_yaml(root, payload.flows)
        raw = load_raw_settings_yaml(root)
        raw["web_actions"] = payload.web_actions.model_dump()
        save_settings_yaml(root, raw)
        return {"ok": True, "flow_count": len(payload.flows)}

    @app.post("/api/action-flows/preview")
    def api_preview_action_flow(payload: FlowPreviewPayload):
        settings = get_settings()
        plan = simulate_flow_plan(
            payload.flow,
            payload.sample_fields,
            base_url=settings.web_actions.base_url,
        )
        if not payload.run_browser:
            return {"mode": "dry_plan", "plan": plan}

        reg = register_yaml_flows(ActionRegistry(), [payload.flow])
        executor = PlaywrightExecutor(settings, reg)
        try:
            result = executor.execute(payload.flow.name, payload.sample_fields, session_name="UI测试")
            return {"mode": "browser_run", "plan": plan, "result": result.model_dump()}
        finally:
            executor.close()

    @app.get("/api/whitelist-roi")
    def api_get_whitelist_roi():
        settings = get_settings()
        cal_dir = root / "logs" / "calibration"
        latest_preview = None
        if cal_dir.exists():
            imgs = sorted(cal_dir.glob("roi_preview_*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
            if imgs:
                latest_preview = imgs[0].name
        return {
            "whitelist": settings.whitelist.model_dump(),
            "uia_selectors": settings.uia_selectors,
            "latest_calibration_file": latest_preview,
        }

    @app.put("/api/whitelist-roi")
    def api_save_whitelist_roi(payload: WhitelistRoiPayload):
        raw = load_raw_settings_yaml(root)
        raw["whitelist"] = payload.whitelist.model_dump()
        save_settings_yaml(root, raw)
        save_uia_selectors_yaml(root, payload.uia_selectors)
        return {"ok": True}

    @app.get("/api/store-aliases")
    def api_get_store_aliases():
        settings = get_settings()
        return settings.store_aliases.model_dump()

    @app.put("/api/store-aliases")
    def api_save_store_aliases(payload: StoreAliasesSettings):
        save_store_aliases_yaml(root, payload)
        return {"ok": True, "alias_count": len(payload.aliases)}

    @app.post("/api/store-aliases/test")
    def api_test_store_resolve(payload: StoreResolveTestPayload):
        settings = get_settings()
        resolver = StoreResolver(settings.store_aliases, settings.store_catalog)
        ignored = resolver.is_ignored_sender(payload.sender_name)
        clues = resolver.resolve_clues(
            session_name=payload.session_name,
            sender_name=payload.sender_name,
            text=payload.text,
        )
        disambig = None
        if payload.candidates:
            q_used = clues.search_queries[0] if clues.search_queries else ""
            disambig = resolver.disambiguate(clues, payload.candidates, query_used=q_used).model_dump()
        return {
            "ignored_sender": ignored,
            "clues": clues.model_dump(),
            "disambiguation": disambig,
        }

    @app.get("/api/store-catalog")
    def api_get_store_catalog():
        settings = get_settings()
        return settings.store_catalog.model_dump()

    @app.put("/api/store-catalog")
    def api_save_store_catalog(payload: StoreCatalogSettings):
        save_store_catalog_yaml(root, payload)
        return {
            "ok": True,
            "chain_count": len(payload.chains),
            "store_count": sum(len(c.stores) for c in payload.chains),
        }

    @app.post("/api/store-catalog/import")
    def api_import_store_catalog(payload: StoreCatalogImportPayload):
        try:
            stores = parse_stores_import(
                payload.raw_text,
                filter_keyword=payload.filter_keyword,
                filter_server_id=payload.filter_server_id,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"导入解析失败：{exc}") from exc
        return {"ok": True, "count": len(stores), "stores": [s.model_dump() for s in stores]}

    @app.get("/api/store-catalog/export/{chain_id}")
    def api_export_chain_csv(chain_id: str):
        settings = get_settings()
        chain = next((c for c in settings.store_catalog.chains if c.id == chain_id), None)
        if chain is None:
            raise HTTPException(status_code=404, detail=f"未找到连锁: {chain_id}")
        csv_body = "\ufeff" + export_chain_csv(chain)
        return PlainTextResponse(
            content=csv_body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{chain_id}_stores.csv"'},
        )

    def _probe_stores_online_in_page(page: Any, base_url: str, stores: list[CatalogStore]) -> dict[str, bool]:
        """Batch-query Yinxing POST /api/account/stores/online (80 items per batch, matching api.js)."""
        online_map: dict[str, bool] = {}
        valid = [s for s in stores if s.server_id.strip() and s.mch_id.strip()]
        for i in range(0, len(valid), 80):
            batch = valid[i : i + 80]
            payload_items = [{"server_id": s.server_id.strip(), "mch_id": s.mch_id.strip()} for s in batch]
            r = page.request.post(
                f"{base_url}/api/account/stores/online",
                data={"items": payload_items},
                timeout=20000,
            )
            if r.status == 200:
                j = r.json()
                for k, v in (j.get("online") or {}).items():
                    online_map[str(k)] = bool(v)
        for s in stores:
            sid = re.sub(r"\D+", "", s.server_id or "")
            mid = (s.mch_id or "").strip()
            key = f"{sid}:{mid}"
            if key in online_map:
                s.is_online = online_map[key]
        return online_map

    @app.post("/api/store-catalog/fetch-yinxing")
    def api_fetch_yinxing_stores(payload: StoreCatalogFetchYinxingPayload):
        """Fetch store list from Yinxing Web /api/account/stores (and probe online status)."""
        settings = get_settings()
        base_url = (settings.web_actions.base_url or "http://8.156.41.136:8445").rstrip("/")
        profile_dir = root / settings.web_actions.user_data_dir
        profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            from playwright.sync_api import sync_playwright  # type: ignore

            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    headless=True,
                )
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    resp = page.request.get(f"{base_url}/api/account/stores?limit=50000", timeout=15000)
                    if resp.status == 401:
                        return {
                            "ok": False,
                            "reason": "银杏网页版未登录或登录已过期，请先用非无头模式登录一次银杏网页版以保存登录态到 browser_profile/",
                        }
                    if resp.status != 200:
                        return {"ok": False, "reason": f"银杏接口返回 HTTP {resp.status}"}
                    raw_text = resp.text()
                    stores = parse_stores_import(
                        raw_text,
                        filter_keyword=payload.filter_keyword,
                        filter_server_id=payload.filter_server_id,
                    )
                    if payload.probe_online and stores:
                        _probe_stores_online_in_page(page, base_url, stores)
                finally:
                    ctx.close()
        except Exception as exc:
            return {"ok": False, "reason": f"拉取失败（也可直接从银杏页面复制/导出 JSON 或 CSV 粘贴导入）：{exc}"}

        dominant_srv, server_stats = analyze_chain_servers(stores)
        return {
            "ok": True,
            "count": len(stores),
            "dominant_server_id": dominant_srv,
            "server_stats": [s.model_dump() for s in server_stats],
            "stores": [s.model_dump() for s in stores],
        }

    @app.post("/api/store-catalog/check-online")
    def api_check_chain_online(payload: StoreCatalogCheckOnlinePayload):
        """Probe live online status for stores in a chain via Yinxing /api/account/stores/online."""
        settings = get_settings()
        base_url = (settings.web_actions.base_url or "http://8.156.41.136:8445").rstrip("/")
        profile_dir = root / settings.web_actions.user_data_dir
        profile_dir.mkdir(parents=True, exist_ok=True)
        stores = [CatalogStore.model_validate(s.model_dump()) for s in payload.stores]
        if not stores:
            return {"ok": True, "dominant_server_id": "", "server_stats": [], "stores": []}
        try:
            from playwright.sync_api import sync_playwright  # type: ignore

            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    headless=True,
                )
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    _probe_stores_online_in_page(page, base_url, stores)
                finally:
                    ctx.close()
        except Exception as exc:
            return {"ok": False, "reason": f"在线检测失败（请确认已登录银杏网页版）：{exc}"}

        dominant_srv, server_stats = analyze_chain_servers(stores)
        return {
            "ok": True,
            "dominant_server_id": dominant_srv,
            "server_stats": [s.model_dump() for s in server_stats],
            "stores": [s.model_dump() for s in stores],
        }

    @app.post("/api/store-catalog/test")
    def api_test_store_catalog(payload: StoreCatalogTestPayload):
        settings = get_settings()
        matcher = StoreCatalogMatcher(settings.store_catalog)
        forced_chain = (
            next((c for c in settings.store_catalog.chains if c.id == payload.chain_id), None)
            if payload.chain_id
            else None
        )
        res = matcher.match(
            session_name=payload.session_name,
            sender_name=payload.sender_name,
            text=payload.text,
            chain=forced_chain,
        )
        return res.model_dump()

    @app.get("/api/providers")
    def api_get_providers():
        settings = get_settings()
        raw = load_raw_settings_yaml(root)
        raw_providers = raw.get("llm", {}).get("providers", [])
        raw_by_name = {p.get("name"): p for p in raw_providers if isinstance(p, dict)}

        items = []
        router = LLMRouter(settings.llm)
        status_by_name = {s["name"]: s for s in router.list_provider_status()}
        for p in settings.llm.providers:
            raw_key = str(raw_by_name.get(p.name, {}).get("api_key", ""))
            m = ENV_REF_RE.match(raw_key.strip())
            env_var = m.group(1) if m else _derive_env_var_name(p.name, p.protocol)
            st = status_by_name.get(p.name, {})
            items.append(
                {
                    "name": p.name,
                    "protocol": p.protocol,
                    "enabled": p.enabled,
                    "model": p.model,
                    "base_url": p.base_url,
                    "supports_vision": p.supports_vision,
                    "temperature": p.temperature,
                    "api_key_env_var": env_var,
                    "has_api_key": bool(p.api_key.strip()),
                    "ready": st.get("ready", False),
                    "status": st.get("status", "unknown"),
                }
            )
        return {
            "timeout_seconds": settings.llm.timeout_seconds,
            "max_retries_per_provider": settings.llm.max_retries_per_provider,
            "providers": items,
        }

    @app.put("/api/providers")
    def api_save_providers(payload: ProvidersPayload):
        raw = load_raw_settings_yaml(root)
        raw.setdefault("llm", {})
        raw["llm"]["timeout_seconds"] = payload.timeout_seconds
        raw["llm"]["max_retries_per_provider"] = payload.max_retries_per_provider

        serialized = []
        for item in payload.providers:
            env_var = item.api_key_env_var.strip() or _derive_env_var_name(item.name, item.protocol)
            if item.protocol == "local_reserved":
                key_ref = "ollama"
            else:
                if item.new_api_key.strip():
                    update_env_var(root, env_var, item.new_api_key.strip())
                key_ref = f"${{{env_var}}}"

            entry: dict[str, Any] = {
                "name": item.name.strip(),
                "protocol": item.protocol,
                "enabled": item.enabled,
                "model": item.model.strip(),
                "api_key": key_ref,
                "supports_vision": item.supports_vision,
                "temperature": item.temperature,
            }
            if item.base_url.strip():
                entry["base_url"] = item.base_url.strip()
            serialized.append(entry)

        raw["llm"]["providers"] = serialized
        save_settings_yaml(root, raw)
        return {"ok": True}

    @app.post("/api/providers/test")
    def api_test_provider(payload: ProviderTestPayload):
        settings = get_settings()
        target = next((p for p in settings.llm.providers if p.name == payload.provider_name), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"未找到通道: {payload.provider_name}")
        provider = build_provider(target, timeout_seconds=min(15.0, settings.llm.timeout_seconds))
        ready, reason = provider.is_ready()
        if not ready:
            return {"ok": False, "reason": f"通道未就绪: {reason}"}
        try:
            resp = provider.complete(
                LLMRequest(
                    system_prompt="Return valid JSON only.",
                    user_prompt='Return {"status":"ok"}',
                    expect_json=True,
                )
            )
            return {"ok": True, "provider": resp.provider_name, "model": resp.model, "reply": resp.parsed_json}
        except LLMError as exc:
            return {"ok": False, "reason": str(exc)}

    # ---------------- Local LM Studio (Plan B) Control Endpoints ----------------

    @app.get("/api/local-llm/status")
    def api_local_llm_status():
        settings = get_settings()
        ctrl = get_local_llm_controller(settings)
        st = ctrl.get_status(include_downloaded=True)
        local_p = next((p for p in settings.llm.providers if p.protocol == "local_reserved"), None)
        st["channel_enabled"] = bool(local_p.enabled) if local_p else False
        st["configured_model"] = local_p.model if local_p else ""
        st["supports_vision"] = bool(local_p.supports_vision) if local_p else True
        return st

    @app.post("/api/local-llm/load")
    def api_local_llm_load(payload: LocalLLMLoadPayload | None = Body(default=None)):
        settings = get_settings()
        req = payload or LocalLLMLoadPayload()
        ctrl = get_local_llm_controller(settings)
        res = ctrl.start_and_load(
            req.model_key,
            context_length=req.context_length,
            gpu=req.gpu,
            ttl_seconds=req.ttl_seconds,
        )
        if res.get("ok"):
            loaded = (res.get("status") or {}).get("loaded_models") or []
            active_id = (loaded[0].get("identifier") or loaded[0].get("model_key")) if loaded else req.model_key
            if req.enable_channel or active_id:
                _sync_local_provider_yaml(
                    enabled=True if req.enable_channel else None,
                    model=active_id or None,
                    base_url=ctrl.base_url,
                    supports_vision=True,
                    move_to_top=req.move_to_top,
                )
        return res

    @app.post("/api/local-llm/unload")
    def api_local_llm_unload(payload: LocalLLMStopPayload | None = Body(default=None)):
        settings = get_settings()
        req = payload or LocalLLMStopPayload(disable_channel=False)
        ctrl = get_local_llm_controller(settings)
        res = ctrl.unload_all()
        if res.get("ok") and req.disable_channel:
            _sync_local_provider_yaml(enabled=False)
        return res

    @app.post("/api/local-llm/stop")
    def api_local_llm_stop(payload: LocalLLMStopPayload | None = Body(default=None)):
        settings = get_settings()
        req = payload or LocalLLMStopPayload(disable_channel=True)
        ctrl = get_local_llm_controller(settings)
        res = ctrl.stop_server()
        if res.get("ok") and req.disable_channel:
            _sync_local_provider_yaml(enabled=False)
        return res

    @app.post("/api/local-llm/open-gui")
    def api_local_llm_open_gui():
        settings = get_settings()
        ctrl = get_local_llm_controller(settings)
        return ctrl.open_gui()

    @app.post("/api/local-llm/test-vision")
    async def api_local_llm_test_vision(
        image: UploadFile = File(...),
        prompt: str = Form(
            default="请从这张截图中提取8位数字会员ID(uid)、网吧/门店名(若有)以及截图主要信息，只返回JSON：{\"uid\": \"8位数字或null\", \"summary\": \"简短中文描述\"}"
        ),
    ):
        import time as _time

        settings = get_settings()
        local_p = next((p for p in settings.llm.providers if p.protocol == "local_reserved"), None)
        if local_p is None:
            return {"ok": False, "reason": "未找到本地模型通道配置"}
        img_bytes = await image.read()
        if not img_bytes:
            return {"ok": False, "reason": "上传的图片为空"}
        ctrl = get_local_llm_controller(settings)
        st = ctrl.get_status(include_downloaded=False)
        if not st["server_running"] or not st["loaded_models"]:
            return {"ok": False, "reason": "LM Studio 本地模型尚未加载到显存，请先点击「启动服务并加载到显卡」"}

        active_model = st["loaded_models"][0].get("identifier") or local_p.model
        test_cfg = local_p.model_copy(
            update={"enabled": True, "supports_vision": True, "model": active_model}
        )
        provider = build_provider(test_cfg, timeout_seconds=max(60.0, settings.llm.timeout_seconds))
        t0 = _time.perf_counter()
        try:
            resp = provider.complete(
                LLMRequest(
                    system_prompt=(
                        "你是精准的网吧客服识图助手，擅长从电脑屏幕照片和截图中读取8位数字会员编号。"
                        "严格规则：只能输出图片中真实看清的数字，严禁编造或使用 12345678、00000000 等示例数字；"
                        "若图片过于模糊看不清 8 位数字，uid 必须输出 null。只输出合法 JSON。"
                    ),
                    user_prompt=prompt,
                    expect_json=True,
                    image_bytes=img_bytes,
                    image_mime_type=image.content_type or "image/png",
                )
            )
            elapsed = round(_time.perf_counter() - t0, 2)
            parsed = resp.parsed_json
            if isinstance(parsed, dict) and str(parsed.get("uid") or "").strip() in ("12345678", "00000000", "88888888"):
                parsed["uid"] = None
                parsed["note"] = "原图该区域过糊，已拦截占位数字防误判，请点击原图放大后再识别"
            return {
                "ok": True,
                "model": resp.model,
                "elapsed_seconds": elapsed,
                "parsed": parsed,
                "raw_text": resp.raw_text,
            }
        except LLMError as exc:
            return {"ok": False, "reason": str(exc)}

    @app.post("/api/simulate")
    def api_simulate(payload: SimulatePayload):
        settings = get_settings()
        settings.app.shadow_mode = True  # Simulator NEVER sends real WeCom messages

        # Decide whether to use live LLM or offline rule simulator
        live_router = LLMRouter(settings.llm)
        has_live_provider = any(s["ready"] for s in live_router.list_provider_status())
        use_offline = payload.mode == "offline_rule_test" or (
            payload.mode == "auto" and not has_live_provider
        )

        # In offline preview mode, replace browser-requiring flows with dry-plan wrappers so tests are instant
        reg = register_default_actions(ActionRegistry())
        # Always read learned memories from the persistent DB (even when save_to_db=False),
        # so memories generated from resolving human queue items work immediately in sandbox tests!
        mem_store = get_store(settings)
        mem_engine = MemoryEngine(mem_store)

        if use_offline:
            for flow in settings.action_flows:
                if not flow.enabled:
                    continue

                def _make_dry_handler(fl: ActionFlowConfig):
                    def _dry(fields: dict[str, Any], _ctx: Any):
                        from src.brain.models import ActionResult

                        plan = simulate_flow_plan(
                            fl,
                            fields,
                            base_url=settings.web_actions.base_url,
                        )
                        return ActionResult(
                            success=True,
                            action_name=fl.name,
                            summary=plan["preview_summary"] or f"模拟执行 {fl.title or fl.name}",
                            data={**fields, "_dry_plan": plan},
                        )

                    return _dry

                reg.register(
                    name=flow.name,
                    description=flow.description or flow.title or flow.name,
                    required_fields=[f.name for f in flow.required_fields],
                    optional_fields=[f.name for f in flow.optional_fields],
                    risk_level=flow.risk_level,
                    requires_browser=False,
                )(_make_dry_handler(flow))
            router = LLMRouter(
                settings.llm,
                providers=[
                    _OfflineHeuristicProvider(
                        settings.reply_rules,
                        settings.action_flows,
                        settings.store_aliases,
                        settings.store_catalog,
                    )
                ],
            )
        else:
            register_yaml_flows(reg, settings.action_flows)
            router = live_router

        carrier = (
            detect_carrier_type(payload.text)
            if payload.carrier_type == "auto"
            else CarrierType(payload.carrier_type)
        )
        msg = IncomingMessage(
            session_name=payload.session_name,
            session_type=SessionType(payload.session_type),
            sender_name=payload.sender_name,
            carrier_type=carrier,
            text=payload.text,
            is_at_me="@" in payload.text,
            msg_hash=f"sim_{os.urandom(6).hex()}",
        )

        store = mem_store if payload.save_to_db else StateStore(":memory:")
        pipeline = AutopilotPipeline(
            settings,
            store=store,
            llm_router=router,
            registry=reg,
            memory_engine=mem_engine,
            record_memory_hits=True,
        )
        try:
            outcome = pipeline.handle_message(msg)
            return {
                "simulator_engine": "offline_rule_test" if use_offline else "live_llm",
                "detected_carrier": carrier.value,
                "outcome": outcome.model_dump(),
            }
        finally:
            pipeline.action_executor.close()
            store.close()
            if not payload.save_to_db:
                mem_store.close()

    @app.get("/api/logs")
    def api_logs(status: str | None = None, limit: int = 50):
        settings = get_settings()
        store = get_store(settings)
        try:
            return {
                "messages": store.list_recent_messages(limit=limit, status=status or None),
                "human_queue": store.list_pending_human(limit=limit),
                "memories": store.list_memories(limit=200),
                "available_intents": [
                    {"name": f.name, "title": f.title or f.name}
                    for f in settings.action_flows
                    if f.enabled
                ],
            }
        finally:
            store.close()

    @app.post("/api/human-queue/{item_id}/resolve")
    def api_resolve_human(
        item_id: int,
        payload: HumanResolutionRequest | None = Body(default=None),
    ):
        settings = get_settings()
        store = get_store(settings)
        try:
            item = store.get_human_item(item_id)
            if item is None:
                raise HTTPException(status_code=404, detail="记录不存在")

            req = payload or HumanResolutionRequest(resolution_mode="just_resolve")
            mem_engine = MemoryEngine(store)
            created_memories = mem_engine.learn_from_human_resolution(queue_item=item, req=req)

            resolution_record = {
                **req.model_dump(),
                "created_memory_ids": [m["id"] for m in created_memories],
            }
            ok = store.resolve_human_item(item_id, resolution=resolution_record)
            if not ok:
                raise HTTPException(status_code=404, detail="记录不存在")

            if item.get("msg_hash"):
                store.add_audit_log(
                    str(item["msg_hash"]),
                    "human_resolved",
                    {
                        "queue_id": item_id,
                        "resolution": resolution_record,
                        "created_memory_count": len(created_memories),
                    },
                )
            return {
                "ok": True,
                "created_memories": created_memories,
                "memory_count": len(created_memories),
            }
        finally:
            store.close()

    @app.get("/api/memories")
    def api_list_memories(memory_type: str | None = None, limit: int = 200):
        settings = get_settings()
        store = get_store(settings)
        try:
            items = store.list_memories(memory_type=memory_type or None, limit=limit)
            return {
                "memories": items,
                "total": len(items),
                "enabled": sum(1 for m in items if m["enabled"]),
                "total_hits": sum(int(m.get("hit_count") or 0) for m in items),
            }
        finally:
            store.close()

    @app.post("/api/memories")
    def api_create_memory(payload: MemoryCreatePayload):
        settings = get_settings()
        store = get_store(settings)
        try:
            tpl = payload.text_template.strip() or normalize_text_template(payload.sample_text)
            mem = store.upsert_memory(
                memory_type=payload.memory_type,
                scope_group=payload.scope_group.strip(),
                chain_id=payload.chain_id.strip(),
                sender_name=payload.sender_name.strip(),
                match_keywords=payload.match_keywords,
                text_template=tpl,
                sample_text=payload.sample_text.strip(),
                resolved_category=payload.resolved_category,
                resolved_intent=payload.resolved_intent.strip(),
                server_id=payload.server_id.strip(),
                mch_id=payload.mch_id.strip(),
                store_name=payload.store_name.strip(),
                reply_template=payload.reply_template.strip(),
                note=payload.note.strip(),
            )
            return {"ok": True, "memory": mem}
        finally:
            store.close()

    @app.post("/api/memories/{memory_id}/toggle")
    def api_toggle_memory(memory_id: int, payload: ToggleBoolPayload):
        settings = get_settings()
        store = get_store(settings)
        try:
            ok = store.set_memory_enabled(memory_id, payload.enabled)
            if not ok:
                raise HTTPException(status_code=404, detail="记忆不存在")
            return {"ok": True, "enabled": payload.enabled}
        finally:
            store.close()

    @app.delete("/api/memories/{memory_id}")
    def api_delete_memory(memory_id: int):
        settings = get_settings()
        store = get_store(settings)
        try:
            ok = store.delete_memory(memory_id)
            if not ok:
                raise HTTPException(status_code=404, detail="记忆不存在")
            return {"ok": True}
        finally:
            store.close()

    @app.post("/api/memories/test")
    def api_test_memories(payload: MemoryTestPayload):
        settings = get_settings()
        store = get_store(settings)
        try:
            mem_engine = MemoryEngine(store)
            bound_chain = StoreCatalogMatcher(settings.store_catalog).find_chain_for_group(payload.session_name)
            chain_id = bound_chain.id if bound_chain else ""
            ign = mem_engine.is_ignored_sender(payload.session_name, payload.sender_name)
            store_text_hit = mem_engine.recall_store_from_text(
                session_name=payload.session_name, text=payload.text, chain_id=chain_id
            )
            store_hit = mem_engine.recall_store(
                session_name=payload.session_name,
                sender_name=payload.sender_name,
                text=payload.text,
                chain_id=chain_id,
            )
            case_hit = mem_engine.recall_case(
                session_name=payload.session_name,
                sender_name=payload.sender_name,
                text=payload.text,
                chain_id=chain_id,
            )
            prompt_hints = mem_engine.retrieve_prompt_memories(
                session_name=payload.session_name,
                sender_name=payload.sender_name,
                text=payload.text,
            )
            return {
                "normalized_template": normalize_text_template(payload.text),
                "ignore_sender_hit": ign.model_dump() if ign else None,
                "store_text_hit": store_text_hit.model_dump() if store_text_hit else None,
                "store_hit": store_hit.model_dump() if store_hit else None,
                "case_hit": case_hit.model_dump() if case_hit else None,
                "prompt_hints": prompt_hints,
            }
        finally:
            store.close()

    @app.get("/api/listener/status")
    def api_listener_status(check_window: bool = True):
        return listener_manager.get_status(check_window=check_window, max_log_lines=30)

    @app.post("/api/listener/start")
    def api_listener_start(payload: ListenerStartPayload = Body(default_factory=ListenerStartPayload)):
        raw = load_raw_settings_yaml(root)
        raw.setdefault("app", {})["shadow_mode"] = payload.mode == "shadow"
        save_settings_yaml(root, raw)
        res = listener_manager.start(mode=payload.mode)
        return {**res, "status": listener_manager.get_status(check_window=False, max_log_lines=20)}

    @app.post("/api/listener/stop")
    def api_listener_stop():
        res = listener_manager.stop()
        return {**res, "status": listener_manager.get_status(check_window=False, max_log_lines=20)}

    @app.post("/api/roi/preview")
    def api_roi_preview():
        res = listener_manager.capture_roi_preview()
        if res.get("ok"):
            res["preview_url"] = f"/api/roi/preview-image?t={int(__import__('time').time() * 1000)}"
        return res

    @app.get("/api/roi/preview-image", include_in_schema=False)
    def api_roi_preview_image():
        path = root / "logs" / "calibration" / "latest_roi_preview.png"
        if not path.exists():
            raise HTTPException(status_code=404, detail="尚未生成实景框线预览图")
        return FileResponse(path, media_type="image/png")

    @app.post("/api/web-actions/open-login")
    def api_open_yinxing_login():
        settings = get_settings()
        return listener_manager.open_yinxing_login(
            base_url=settings.web_actions.base_url,
            user_data_dir=settings.web_actions.user_data_dir,
        )

    return app


def run_server(host: str = "127.0.0.1", port: int = 8765, project_root: Path | None = None) -> None:
    import uvicorn

    app = create_app(project_root=project_root)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    run_server()
