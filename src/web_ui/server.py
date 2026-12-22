"""FastAPI backend for the WeCom Autopilot Visual Control Panel.

Launch with:
    python -m src.web_ui.server
or:
    python -m src.main --mode ui
"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.brain.colleague_duty import ColleagueDutyConfig, load_discovered_colleagues
from src.brain.composite import (
    deduplicate_actions,
    expand_multi_uid_actions,
    extract_clean_uids,
    extract_composite_actions,
    merge_llm_with_deterministic_actions,
    order_actions_safely,
    sanitize_action_fields,
)
from src.brain.memory import (
    HumanResolutionRequest,
    MemoryEngine,
    extract_dynamic_fields_for_intent,
    normalize_text_template,
    sort_intents_deduction_first,
)
from src.brain.models import (
    ActionResult,
    BrainDecision,
    CarrierType,
    IncomingMessage,
    MessageCategory,
    PlannedAction,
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
    QuickPhraseGroupConfig,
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
from src.listener.wecom_uia import WeComListener
from src.ops.catalog_sync import (
    CACHE_COOKIES_REL,
    _apply_online_map,
    discover_chain_for_group,
    fetch_yinxing_master_and_online,
    load_cached_master_stores,
    load_sync_state,
    probe_stores_online_fast,
    sync_catalog_with_yinxing,
)
from src.ops.listener_manager import ListenerProcessManager
from src.ops.local_llm import LMStudioController
from src.ops.runtime import is_paused
from src.pipeline import AutopilotPipeline
from src.storage.db import StateStore
from src.web_actions.browser import PlaywrightExecutor, launch_persistent_chromium
from src.web_actions.flow_runner import register_yaml_flows, simulate_flow_plan
from src.web_actions.registry import ActionRegistry
from src.web_actions.sample_actions import register_default_actions
from src.web_ui.trace_builder import build_trace_view

ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


class ToggleBoolPayload(BaseModel):
    enabled: bool


class RuntimeFlagsPayload(BaseModel):
    dry_run_writes: bool | None = None
    shadow_mode: bool | None = None
    shadow_skip_web_browser: bool | None = None
    quote_original_message: bool | None = None
    execution_engine: Literal["api_first", "browser_only"] | None = None


class ListenerStartPayload(BaseModel):
    mode: Literal["shadow", "run"] = "shadow"


class ReplyLogicPayload(BaseModel):
    reply_global: ReplyGlobalConfig
    rules: list[ReplyRuleConfig]
    quick_phrases: list[QuickPhraseGroupConfig] | None = None
    colleague_duty: ColleagueDutyConfig | None = None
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
    context_length: int = 6144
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


class StoreCatalogAutoSyncPayload(BaseModel):
    extra_groups: list[str] = Field(default_factory=list)
    add_to_whitelist: bool = False
    refresh_existing_chains: bool = True
    probe_online: bool = True
    force_browser_refresh: bool = False


class ScanWecomGroupsPayload(BaseModel):
    scroll_pages: int = Field(default=6, ge=0, le=40)
    scroll_roi: list[float] | None = None
    notches_per_page: int = Field(default=10, ge=3, le=60)
    return_to_start: bool = True
    save_roi_as_default: bool = False


class ManualScanStartPayload(BaseModel):
    scroll_roi: list[float] | None = None
    save_roi_as_default: bool = False
    max_duration_seconds: int = Field(default=180, ge=15, le=600)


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


class HumanReprocessRequest(HumanResolutionRequest):
    """Human correction + immediate re-recognition & execution (preview / brake / real execute)."""

    corrected_text: str = ""
    execute_mode: Literal["preview", "brake", "execute"] = "brake"
    save_memory: bool = True
    use_llm_fallback: bool = True
    intent_manually_edited: bool = False


class ShadowBatchPayload(BaseModel):
    action: Literal["resolve", "ignore_case", "ignore_sender", "delete", "confirm_execute"]
    msg_hashes: list[str] = Field(default_factory=list)
    queue_ids: list[int] = Field(default_factory=list)


class ShadowClearPayload(BaseModel):
    scope: Literal["ignored", "llm_offline", "resolve_all_pending", "need_human", "shadow_ready", "all"]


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
        if len(valid_comp) == 1 and valid_comp[0].intent in (
            "yinxing_points_adjust",
            "yinxing_clear_treat",
            "yinxing_unbind_member",
            "yinxing_clear_deduct_coupons",
            "yinxing_select_clear_deduct_coupons",
        ):
            act0 = valid_comp[0]
            merged_f = {**extracted, **act0.fields}
            flow = self._flows[act0.intent]
            missing = [req.label or req.name for req in flow.required_fields if not merged_f.get(req.name)]
            if act0.intent == "yinxing_points_adjust" and not merged_f.get("points_delta") and not merged_f.get("target_points"):
                missing.append("增减积分数或目标积分")
            payload = BrainDecision(
                message_category=MessageCategory.ACTIONABLE,
                intent=act0.intent,
                confidence=0.91,
                fields=merged_f,
                actions=[act0.model_copy(update={"fields": merged_f})],
                missing_fields=missing,
                need_human=False,
                reason=f"离线规则模拟识别为【{flow.title or act0.intent}】",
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
            "execution_engine": settings.web_actions.execution_engine,
            "quote_original_message": settings.sender.quote_original_message,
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

    @app.post("/api/control/runtime-flags")
    def api_update_runtime_flags(payload: RuntimeFlagsPayload):
        """Instant 1-click toggle for brake mode (dry_run_writes), shadow_mode, live Yinxing browser, and quote-reply."""
        raw = load_raw_settings_yaml(root)
        if payload.shadow_mode is not None:
            raw.setdefault("app", {})["shadow_mode"] = payload.shadow_mode
        if payload.dry_run_writes is not None:
            raw.setdefault("web_actions", {})["dry_run_writes"] = payload.dry_run_writes
        if payload.shadow_skip_web_browser is not None:
            raw.setdefault("web_actions", {})["shadow_skip_web_browser"] = payload.shadow_skip_web_browser
        if payload.execution_engine is not None:
            raw.setdefault("web_actions", {})["execution_engine"] = payload.execution_engine
        if payload.quote_original_message is not None:
            raw.setdefault("sender", {})["quote_original_message"] = payload.quote_original_message
        save_settings_yaml(root, raw)
        fresh = get_settings()
        return {
            "ok": True,
            "shadow_mode": fresh.app.shadow_mode,
            "dry_run_writes": fresh.web_actions.dry_run_writes,
            "shadow_skip_web_browser": fresh.web_actions.shadow_skip_web_browser,
            "execution_engine": fresh.web_actions.execution_engine,
            "quote_original_message": fresh.sender.quote_original_message,
        }

    @app.post("/api/web-actions/test-api")
    def api_test_yinxing_direct_api():
        """Read-only connectivity & login test (`GET /api/auth/me`) for Yinxing direct API mode."""
        from src.web_actions.yinxing_api_client import YinxingDirectApiClient

        settings = get_settings()
        client = YinxingDirectApiClient(settings)
        return client.check_health(try_refresh=True)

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
        discovered = load_discovered_colleagues(root / "data" / "discovered_colleagues.json")
        return {
            "reply_global": settings.reply_global.model_dump(),
            "rules": [r.model_dump() for r in settings.reply_rules],
            "quick_phrases": [qp.model_dump() for qp in settings.quick_phrases],
            "colleague_duty": settings.store_aliases.colleague_duty.model_dump(),
            "discovered_colleagues": discovered,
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
            quick_phrases=payload.quick_phrases,
        )
        if payload.colleague_duty is not None:
            cur_settings = get_settings()
            cur_aliases = cur_settings.store_aliases.model_copy(
                update={"colleague_duty": payload.colleague_duty}
            )
            save_store_aliases_yaml(root, cur_aliases)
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
        """Fetch store list from Yinxing Web /api/account/stores (fast cookie httpx first, Playwright fallback)."""
        settings = get_settings()
        master, _, err = fetch_yinxing_master_and_online(
            settings,
            probe_stores=None,
            force_browser_refresh=False,
        )
        if err or not master:
            return {"ok": False, "reason": err or "未能拉取到银杏门店清单"}

        kw_tokens = [t for t in re.split(r"[\s,，]+", (payload.filter_keyword or "").strip()) if t]
        sid_filter = (payload.filter_server_id or "").strip()
        stores: list[CatalogStore] = []
        for s in master:
            if sid_filter and s.server_id.strip() != sid_filter:
                continue
            hay = f"{s.name} {s.city} {s.mch_id} {s.server_id}".lower()
            if kw_tokens and not all(t.lower() in hay for t in kw_tokens):
                continue
            stores.append(s.model_copy(deep=True))

        if payload.probe_online and stores:
            probed = probe_stores_online_fast(settings, stores)
            if not probed:
                _, online_map, _ = fetch_yinxing_master_and_online(
                    settings,
                    probe_stores=stores,
                    force_browser_refresh=True,
                )
                if online_map:
                    _apply_online_map(stores, online_map)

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
        """Probe live online status for stores in a chain (fast cookie httpx first, Playwright fallback)."""
        settings = get_settings()
        stores = [CatalogStore.model_validate(s.model_dump()) for s in payload.stores]
        if not stores:
            return {"ok": True, "dominant_server_id": "", "server_stats": [], "stores": []}

        probed = probe_stores_online_fast(settings, stores)
        if not probed:
            _, online_map, err = fetch_yinxing_master_and_online(
                settings,
                probe_stores=stores,
                force_browser_refresh=True,
            )
            if err and not online_map:
                return {"ok": False, "reason": err}
            if online_map:
                _apply_online_map(stores, online_map)

        dominant_srv, server_stats = analyze_chain_servers(stores)
        return {
            "ok": True,
            "dominant_server_id": dominant_srv,
            "server_stats": [s.model_dump() for s in server_stats],
            "stores": [s.model_dump() for s in stores],
        }

    @app.get("/api/store-catalog/sync-status")
    def api_store_catalog_sync_status():
        settings = get_settings()
        cat = settings.store_catalog
        all_stores = [st for ch in cat.chains for st in ch.stores]
        _, cache_meta = load_cached_master_stores(root)
        sync_state = load_sync_state(root)
        return {
            "auto_sync_enabled": cat.auto_sync_enabled,
            "auto_sync_interval_hours": cat.auto_sync_interval_hours,
            "auto_bind_new_groups": cat.auto_bind_new_groups,
            "has_cached_cookies": (root / CACHE_COOKIES_REL).exists(),
            "cache_total": cache_meta.get("total", 0),
            "cache_fetched_at": cache_meta.get("fetched_at", ""),
            "chain_count": len(cat.chains),
            "store_count": len(all_stores),
            "online_store_count": sum(1 for s in all_stores if s.is_online is True),
            "offline_store_count": sum(1 for s in all_stores if s.is_online is False),
            "unknown_store_count": sum(1 for s in all_stores if s.is_online is None),
            "last_sync": sync_state,
        }

    @app.post("/api/store-catalog/auto-sync")
    def api_store_catalog_auto_sync(payload: StoreCatalogAutoSyncPayload):
        """One-click full automatic store catalog sync + live online probe + optional new-group onboarding."""
        res = sync_catalog_with_yinxing(
            root,
            extra_groups=payload.extra_groups,
            add_extra_groups_to_whitelist=payload.add_to_whitelist,
            refresh_existing_chains=payload.refresh_existing_chains,
            probe_online=payload.probe_online,
            force_browser_refresh=payload.force_browser_refresh,
        )
        # Keep whitelist backup file in sync if new groups were onboarded into whitelist
        if res.get("ok") and res.get("added_whitelist_count", 0) > 0:
            backup_path = root / "data" / "whitelist_full_backup.yaml"
            if backup_path.exists():
                try:
                    import yaml as _yaml

                    raw = load_raw_settings_yaml(root)
                    backup_path.write_text(
                        _yaml.safe_dump({"whitelist": raw.get("whitelist", {})}, allow_unicode=True, sort_keys=False),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
        return res

    @app.post("/api/store-catalog/wecom-preview")
    def api_store_catalog_wecom_preview():
        """Capture clean offscreen WeCom window screenshot + default session_list ROI for visual range picker."""
        import cv2  # type: ignore

        settings = get_settings()
        store = get_store(settings)
        try:
            listener = WeComListener(settings, store)
            res = listener.capture_session_list_preview()
        except Exception as exc:
            return {"ok": False, "reason": f"截取企业微信画面失败：{exc}"}
        finally:
            store.close()

        if not res.get("ok"):
            return {"ok": False, "reason": res.get("reason") or "未读取到企业微信画面"}

        out_dir = root / "logs" / "calibration"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / "wecom_scan_preview.png"
        cv2.imwrite(str(out_path), res["window_bgr"])
        return {
            "ok": True,
            "image_url": f"/api/store-catalog/wecom-preview-image?t={int(__import__('time').time() * 1000)}",
            "width": res["width"],
            "height": res["height"],
            "default_roi": res["default_roi"],
        }

    @app.get("/api/store-catalog/wecom-preview-image", include_in_schema=False)
    def api_store_catalog_wecom_preview_image():
        path = root / "logs" / "calibration" / "wecom_scan_preview.png"
        if not path.exists():
            raise HTTPException(status_code=404, detail="尚未截取企业微信滑动预览图")
        return FileResponse(path, media_type="image/png")

    def _annotate_scanned_titles(settings, titles: list[str]) -> tuple[list[dict[str, Any]], int]:
        matcher = StoreCatalogMatcher(settings.store_catalog)
        master_stores, _ = load_cached_master_stores(root)
        items: list[dict[str, Any]] = []
        for title in titles:
            in_wl = settings.whitelist.match_session(title) is not None
            bound = matcher.find_chain_for_group(title)
            preview_chain_name = ""
            preview_store_count = 0
            if bound is None and master_stores:
                cand = discover_chain_for_group(title, master_stores)
                if cand is not None:
                    preview_chain_name = cand.name
                    preview_store_count = len(cand.stores)
            items.append(
                {
                    "session_name": title,
                    "in_whitelist": in_wl,
                    "has_catalog_chain": bound is not None,
                    "chain_id": bound.id if bound is not None else "",
                    "chain_name": bound.name if bound is not None else "",
                    "preview_chain_name": preview_chain_name,
                    "preview_store_count": preview_store_count,
                }
            )
        new_cnt = sum(1 for g in items if not g["in_whitelist"] or not g["has_catalog_chain"])
        return items, new_cnt

    # Manual-scroll live recorder state (lets the user scroll WeCom manually at their own pace!)
    manual_scan_lock = threading.Lock()
    manual_scan_state: dict[str, Any] = {
        "active": False,
        "started_mono": 0.0,
        "max_duration": 180.0,
        "frames_captured": 0,
        "roi_used": [],
        "titles": [],
        "seen_keys": set(),
        "recent_added": [],
        "last_error": "",
        "stop_event": None,
        "thread": None,
    }

    def _stop_manual_scan_thread() -> None:
        with manual_scan_lock:
            ev = manual_scan_state.get("stop_event")
            th = manual_scan_state.get("thread")
            manual_scan_state["active"] = False
        if ev is not None:
            ev.set()
        if th is not None and th.is_alive():
            th.join(timeout=2.5)

    @app.get("/api/store-catalog/synced-groups")
    def api_store_catalog_synced_groups():
        """List all synced/whitelisted WeCom groups and bound chains with store & online counts."""
        settings = get_settings()
        matcher = StoreCatalogMatcher(settings.store_catalog)
        exact_groups = list(settings.whitelist.group.exact or [])
        regex_patterns = list(settings.whitelist.group.regex or [])

        items: list[dict[str, Any]] = []
        covered_chain_ids: set[str] = set()

        for g in exact_groups:
            bound = matcher.find_chain_for_group(g)
            store_cnt = len(bound.stores) if bound else 0
            online_cnt = sum(1 for s in (bound.stores if bound else []) if s.is_online is True)
            offline_cnt = sum(1 for s in (bound.stores if bound else []) if s.is_online is False)
            if bound is not None:
                covered_chain_ids.add(bound.id)
            items.append(
                {
                    "session_name": g,
                    "source": "exact_whitelist",
                    "in_whitelist": True,
                    "has_catalog_chain": bound is not None,
                    "chain_id": bound.id if bound else "",
                    "chain_name": bound.name if bound else "",
                    "brand": bound.brand if bound else "",
                    "city": bound.city if bound else "",
                    "store_count": store_cnt,
                    "online_count": online_cnt,
                    "offline_count": offline_cnt,
                }
            )

        # Also show chains whose groups are covered via whitelist regex (or catalog-only) so user sees ALL 73 chains!
        for ch in settings.store_catalog.chains:
            if ch.id in covered_chain_ids:
                continue
            sample_title = " / ".join(ch.group_patterns[:2]) if ch.group_patterns else ch.name
            regex_hit = any(
                settings.whitelist.match_session(f"【VIP】【{pat}】售后群") is not None
                for pat in (ch.group_patterns or [ch.brand or ch.name])
                if pat
            )
            items.append(
                {
                    "session_name": sample_title,
                    "source": "regex_chain" if regex_hit else "catalog_only",
                    "in_whitelist": regex_hit,
                    "has_catalog_chain": True,
                    "chain_id": ch.id,
                    "chain_name": ch.name,
                    "brand": ch.brand,
                    "city": ch.city,
                    "store_count": len(ch.stores),
                    "online_count": sum(1 for s in ch.stores if s.is_online is True),
                    "offline_count": sum(1 for s in ch.stores if s.is_online is False),
                }
            )

        bound_exact = sum(1 for x in items if x["source"] == "exact_whitelist" and x["has_catalog_chain"])
        unbound_exact = sum(1 for x in items if x["source"] == "exact_whitelist" and not x["has_catalog_chain"])
        return {
            "ok": True,
            "exact_whitelist_count": len(exact_groups),
            "regex_whitelist_count": len(regex_patterns),
            "bound_exact_count": bound_exact,
            "unbound_exact_count": unbound_exact,
            "total_chains": len(settings.store_catalog.chains),
            "total_items": len(items),
            "items": items,
        }

    @app.post("/api/store-catalog/manual-scan/start")
    def api_manual_scan_start(payload: ManualScanStartPayload | None = Body(default=None)):
        """Start continuous offscreen PrintWindow recording while the user manually scrolls WeCom."""
        req = payload or ManualScanStartPayload()
        _stop_manual_scan_thread()

        settings = get_settings()
        # Capture frame 0 synchronously so we fail fast if WeCom is minimized/not found
        init_store = get_store(settings)
        try:
            init_listener = WeComListener(settings, init_store)
            first = init_listener.scan_single_frame_titles(
                scroll_roi=req.scroll_roi,
                include_open_header=False,
            )
        except Exception as exc:
            return {"ok": False, "reason": f"启动手动滑动录制失败：{exc}"}
        finally:
            init_store.close()

        if not first.get("ok"):
            return {"ok": False, "reason": first.get("reason") or "未读取到企业微信画面，请先从任务栏还原企微窗口（无需置顶）"}

        roi_used = list(first.get("roi_used") or [])
        if req.save_roi_as_default and len(roi_used) == 4:
            try:
                sel = dict(settings.uia_selectors or {})
                sel.setdefault("rois", {})["session_list"] = [round(float(v), 4) for v in roi_used]
                save_uia_selectors_yaml(root, sel)
            except Exception:
                pass

        stop_event = threading.Event()
        init_titles = list(first.get("titles") or [])
        init_keys = {WeComListener._scanned_title_key(t) for t in init_titles}

        with manual_scan_lock:
            manual_scan_state.update(
                {
                    "active": True,
                    "started_mono": time.monotonic(),
                    "max_duration": float(req.max_duration_seconds),
                    "frames_captured": 1,
                    "roi_used": roi_used,
                    "titles": list(init_titles),
                    "seen_keys": set(init_keys),
                    "recent_added": list(init_titles[-6:]),
                    "last_error": "",
                    "stop_event": stop_event,
                }
            )

        def _record_loop() -> None:
            loop_settings = get_settings()
            loop_store = get_store(loop_settings)
            try:
                listener = WeComListener(loop_settings, loop_store)
                while not stop_event.is_set():
                    with manual_scan_lock:
                        elapsed = time.monotonic() - float(manual_scan_state["started_mono"])
                        max_dur = float(manual_scan_state["max_duration"])
                    if elapsed >= max_dur:
                        break
                    try:
                        frame = listener.scan_single_frame_titles(
                            scroll_roi=roi_used or req.scroll_roi,
                            include_open_header=False,
                        )
                        if frame.get("ok"):
                            new_here: list[str] = []
                            with manual_scan_lock:
                                manual_scan_state["frames_captured"] = int(manual_scan_state["frames_captured"]) + 1
                                manual_scan_state["last_error"] = ""
                                for t in frame.get("titles") or []:
                                    k = WeComListener._scanned_title_key(t)
                                    if k and k not in manual_scan_state["seen_keys"]:
                                        manual_scan_state["seen_keys"].add(k)
                                        manual_scan_state["titles"].append(t)
                                        new_here.append(t)
                                if new_here:
                                    manual_scan_state["recent_added"] = (
                                        list(manual_scan_state["recent_added"]) + new_here
                                    )[-8:]
                        else:
                            with manual_scan_lock:
                                manual_scan_state["last_error"] = str(frame.get("reason") or "")
                    except Exception as loop_exc:
                        with manual_scan_lock:
                            manual_scan_state["last_error"] = str(loop_exc)
                    stop_event.wait(0.32)
            finally:
                loop_store.close()
                with manual_scan_lock:
                    manual_scan_state["active"] = False

        th = threading.Thread(target=_record_loop, name="wecom-manual-scroll-scan", daemon=True)
        with manual_scan_lock:
            manual_scan_state["thread"] = th
        th.start()

        items, new_cnt = _annotate_scanned_titles(settings, init_titles)
        return {
            "ok": True,
            "active": True,
            "frames_captured": 1,
            "count": len(items),
            "new_count": new_cnt,
            "roi_used": roi_used,
            "recent_added": list(init_titles[-6:]),
        }

    @app.get("/api/store-catalog/manual-scan/status")
    def api_manual_scan_status():
        settings = get_settings()
        with manual_scan_lock:
            active = bool(manual_scan_state["active"])
            elapsed = round(time.monotonic() - float(manual_scan_state["started_mono"]), 1) if manual_scan_state["started_mono"] else 0.0
            frames = int(manual_scan_state["frames_captured"])
            titles = list(manual_scan_state["titles"])
            recent = list(manual_scan_state["recent_added"])
            roi_used = list(manual_scan_state["roi_used"])
            last_error = str(manual_scan_state["last_error"] or "")
        items, new_cnt = _annotate_scanned_titles(settings, titles)
        return {
            "ok": True,
            "active": active,
            "elapsed_seconds": elapsed,
            "frames_captured": frames,
            "count": len(items),
            "new_count": new_cnt,
            "roi_used": roi_used,
            "recent_added": recent,
            "last_error": last_error,
        }

    @app.post("/api/store-catalog/manual-scan/stop")
    def api_manual_scan_stop():
        _stop_manual_scan_thread()
        settings = get_settings()
        with manual_scan_lock:
            frames = int(manual_scan_state["frames_captured"])
            titles = list(manual_scan_state["titles"])
            roi_used = list(manual_scan_state["roi_used"])
        items, new_cnt = _annotate_scanned_titles(settings, titles)
        return {
            "ok": True,
            "active": False,
            "count": len(items),
            "new_count": new_cnt,
            "pages_scanned": frames,
            "scroll_steps": max(0, frames - 1),
            "reached_bottom": False,
            "manual_mode": True,
            "roi_used": roi_used,
            "groups": items,
        }

    @app.post("/api/store-catalog/scan-wecom-groups")
    def api_scan_wecom_groups(payload: ScanWecomGroupsPayload | None = Body(default=None)):
        """Offscreen PrintWindow + background WM_MOUSEWHEEL scan of WeCom session list across chosen scroll range."""
        req = payload or ScanWecomGroupsPayload(scroll_pages=0)
        settings = get_settings()
        store = get_store(settings)
        try:
            listener = WeComListener(settings, store)
            scan_res = listener.scan_session_list_with_scroll(
                scroll_pages=req.scroll_pages,
                scroll_roi=req.scroll_roi,
                notches_per_page=req.notches_per_page,
                return_to_start=req.return_to_start,
            )
        except Exception as exc:
            return {"ok": False, "reason": f"扫描企微窗口失败（请确认企业微信已打开未最小化）：{exc}", "groups": []}
        finally:
            store.close()

        if not scan_res.get("ok"):
            return {
                "ok": False,
                "reason": scan_res.get("reason") or "未读取到企业微信可见会话列表（请确认企业微信窗口已打开且未最小化）",
                "groups": [],
            }

        roi_used = scan_res.get("roi_used") or []
        if req.save_roi_as_default and len(roi_used) == 4:
            try:
                sel = dict(settings.uia_selectors or {})
                sel.setdefault("rois", {})["session_list"] = [round(float(v), 4) for v in roi_used]
                save_uia_selectors_yaml(root, sel)
            except Exception:
                pass

        titles = list(scan_res.get("titles") or [])
        items, new_cnt = _annotate_scanned_titles(settings, titles)
        return {
            "ok": True,
            "count": len(items),
            "new_count": new_cnt,
            "pages_scanned": scan_res.get("pages_scanned", 1),
            "scroll_steps": scan_res.get("scroll_steps", 0),
            "reached_bottom": bool(scan_res.get("reached_bottom", False)),
            "roi_used": roi_used,
            "groups": items,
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
            out_dict = outcome.model_dump()
            sim_trace = build_trace_view(
                {
                    "rowid": None,
                    "msg_hash": msg.msg_hash,
                    "session_name": msg.session_name,
                    "session_type": msg.session_type.value,
                    "sender_name": msg.sender_name,
                    "carrier_type": carrier.value,
                    "content_preview": msg.text,
                    "created_at": "",
                    "updated_at": "",
                    "status": outcome.status,
                    "intent": outcome.decision.intent if outcome.decision else "",
                    "confidence": outcome.decision.confidence if outcome.decision else None,
                    "reply_text": outcome.reply_text or "",
                },
                brain_audit={
                    "status": outcome.status,
                    "provider_used": outcome.provider_used or ("offline_rule_test" if use_offline else "live_llm"),
                    "decision": out_dict.get("decision"),
                    "action_result": out_dict.get("action_result"),
                    "action_results": out_dict.get("action_results") or [],
                    "reason": outcome.reason,
                },
                sender_audit={
                    "shadow": outcome.status == "shadow_ready",
                    "sent": False,
                    "reason": "沙盒模拟（未发送）",
                },
            )
            return {
                "simulator_engine": "offline_rule_test" if use_offline else "live_llm",
                "detected_carrier": carrier.value,
                "outcome": out_dict,
                "trace": sim_trace,
            }
        finally:
            pipeline.action_executor.close()
            store.close()
            if not payload.save_to_db:
                mem_store.close()

    @app.get("/api/shadow-feed")
    def api_shadow_feed(
        status: str = "actionable",
        q: str = "",
        limit: int = 40,
        composite_only: bool = False,
        hide_llm_offline: bool = False,
        only_unresolved: bool = False,
        subfilter: str = "all",
        intent: str = "",
        since_minutes: int = 0,
    ):
        settings = get_settings()
        store = get_store(settings)
        try:
            sf = (subfilter or "all").strip().lower()
            effective_hide_offline = False if sf == "llm_offline" else hide_llm_offline
            need_wider = effective_hide_offline or only_unresolved or sf != "all"
            fetch_limit = min(500, max(limit * 4, 240)) if need_wider else max(1, min(limit, 250))
            pairs = store.list_messages_with_audits(
                limit=fetch_limit,
                status=status or "actionable",
                search=q or None,
                composite_only=composite_only,
                intent_filter=intent or None,
                since_minutes=since_minutes if since_minutes > 0 else None,
            )
            traces: list[dict[str, Any]] = []
            hidden_offline_count = 0
            for msg_row, audits in pairs:
                trace = build_trace_view(
                    msg_row,
                    brain_audit=audits.get("brain_processed"),
                    sender_audit=audits.get("sender"),
                    human_item=audits.get("_human_queue"),
                )
                if effective_hide_offline and trace.get("is_llm_offline_error"):
                    hidden_offline_count += 1
                    continue
                if only_unresolved and trace.get("outcome_kind") in ("need_human", "awaiting_confirm"):
                    hq_info = trace.get("human_queue") or {}
                    if hq_info.get("resolved"):
                        continue

                # Sub-category quick filter chips
                if sf != "all":
                    gate_code = str((trace.get("gate") or {}).get("code") or "")
                    reason_txt = str(trace.get("reason") or "")
                    okind = str(trace.get("outcome_kind") or "")
                    if sf == "dry_run_brake":
                        if okind != "awaiting_confirm":
                            continue
                    elif sf == "store_ambiguous":
                        if not (gate_code == "store_ambiguous" or "歧义" in reason_txt or "门店定位" in reason_txt or "未找到门店" in reason_txt):
                            continue
                    elif sf == "image_check":
                        if not (
                            trace.get("carrier_type") == "image"
                            or "图片" in reason_txt
                            or "原图" in reason_txt
                            or "缩略图" in reason_txt
                        ):
                            continue
                    elif sf == "risk_or_inquiry":
                        if not (
                            gate_code in ("risk_blocked", "refund_blocked", "inquiry_escalated", "no_netfee_group")
                            or any(k in reason_txt for k in ("退款", "查询", "风控", "高危", "敏感词", "非自动工单"))
                        ):
                            continue
                    elif sf == "fast_rule":
                        if str(trace.get("provider_used") or "") != "fast_rule":
                            continue
                    elif sf == "llm_offline":
                        if not trace.get("is_llm_offline_error"):
                            continue

                traces.append(trace)
                if len(traces) >= limit:
                    break

            counts = store.get_shadow_feed_counts()
            local_ctrl = get_local_llm_controller(settings)
            local_st = local_ctrl.get_status(include_downloaded=False, use_cache=True)
            return {
                "shadow_mode": settings.app.shadow_mode,
                "shadow_skip_web_browser": settings.web_actions.shadow_skip_web_browser,
                "dry_run_writes": settings.web_actions.dry_run_writes,
                "execution_engine": settings.web_actions.execution_engine,
                "quote_original_message": settings.sender.quote_original_message,
                "paused": is_paused(root / settings.app.pause_file),
                "listener": listener_manager.get_status(check_window=False, max_log_lines=10),
                "local_llm": local_st,
                "counts": counts,
                "hidden_offline_count": hidden_offline_count,
                "available_intents": [
                    {"name": f.name, "title": f.title or f.name}
                    for f in settings.action_flows
                    if f.enabled
                ],
                "traces": traces,
            }
        finally:
            store.close()

    @app.post("/api/shadow-feed/clear")
    def api_shadow_feed_clear(payload: ShadowClearPayload):
        """Safely archive pending human items or clear historical shadow-feed logs (never deletes learned_memories)."""
        settings = get_settings()
        store = get_store(settings)
        try:
            if payload.scope == "resolve_all_pending":
                n = store.resolve_all_pending_human()
                return {
                    "ok": True,
                    "scope": payload.scope,
                    "resolved_count": n,
                    "message": f"已一键归档 {n} 条待处理人工记录（历史日志与学习记忆均保留）",
                    "counts": store.get_shadow_feed_counts(),
                }
            res = store.clear_messages_by_scope(payload.scope)
            return {
                "ok": True,
                "scope": payload.scope,
                **res,
                "message": f"已清空 {res['deleted_messages']} 条消息记录、{res['deleted_human']} 条关联队列（长期记忆已保留）",
                "counts": store.get_shadow_feed_counts(),
            }
        finally:
            store.close()

    @app.post("/api/shadow-feed/batch")
    def api_shadow_feed_batch(payload: ShadowBatchPayload):
        """Batch operations on checked shadow-feed records: resolve / ignore_case / ignore_sender / delete / confirm_execute."""
        settings = get_settings()
        store = get_store(settings)
        try:
            clean_hashes = list(dict.fromkeys(h.strip() for h in payload.msg_hashes if h and h.strip()))
            clean_qids = list(dict.fromkeys(int(q) for q in payload.queue_ids if int(q) > 0))

            if payload.action == "delete":
                # Also resolve hashes for any provided queue_ids
                for qid in clean_qids:
                    it = store.get_human_item(qid)
                    if it and it.get("msg_hash") and it["msg_hash"] not in clean_hashes:
                        clean_hashes.append(str(it["msg_hash"]))
                res = store.delete_messages_by_hashes(clean_hashes)
                return {
                    "ok": True,
                    "action": "delete",
                    "affected": res["deleted_messages"],
                    **res,
                    "message": f"已批量删除 {res['deleted_messages']} 条记录",
                    "counts": store.get_shadow_feed_counts(),
                }

            # Resolve target human_queue items from queue_ids + msg_hashes
            target_items: dict[int, dict[str, Any]] = {}
            for qid in clean_qids:
                it = store.get_human_item(qid)
                if it is not None:
                    target_items[int(it["id"])] = it
            for mh in clean_hashes:
                it = store.get_human_item_by_msg_hash(mh)
                if it is not None:
                    target_items[int(it["id"])] = it

            if payload.action == "confirm_execute":
                results_detail: list[dict[str, Any]] = []
                succeeded = 0
                skipped = 0
                failed = 0
                for qid, it in target_items.items():
                    if it.get("resolved"):
                        skipped += 1
                        continue
                    ctx = dict(it.get("context") or {})
                    ar0 = ctx.get("action_result") if isinstance(ctx.get("action_result"), dict) else {}
                    ars = ctx.get("action_results") if isinstance(ctx.get("action_results"), list) else []
                    is_braked = bool(
                        ar0.get("dry_run") is True
                        or ar0.get("dry_run_stopped")
                        or any(isinstance(a, dict) and (a.get("dry_run") is True or a.get("dry_run_stopped")) for a in ars)
                        or "dry_run_writes=true" in str(it.get("reason") or "")
                    )
                    if not is_braked:
                        skipped += 1
                        continue
                    try:
                        # Reuse exact confirm-execute endpoint logic safely
                        exec_res = api_confirm_execute_human(qid)
                        if exec_res.get("ok"):
                            succeeded += 1
                        else:
                            failed += 1
                        results_detail.append({"queue_id": qid, **exec_res})
                    except Exception as exc:
                        failed += 1
                        results_detail.append({"queue_id": qid, "ok": False, "reason": str(exc)})
                return {
                    "ok": failed == 0,
                    "action": "confirm_execute",
                    "succeeded": succeeded,
                    "failed": failed,
                    "skipped": skipped,
                    "details": results_detail,
                    "message": f"批量提交完成：成功 {succeeded} 条，失败 {failed} 条，跳过非刹车/已处理 {skipped} 条",
                    "counts": store.get_shadow_feed_counts(),
                }

            # resolve / ignore_case / ignore_sender
            mem_engine = MemoryEngine(store)
            mode_map = {
                "resolve": "just_resolve",
                "ignore_case": "ignore_case",
                "ignore_sender": "ignore_sender",
            }
            res_mode = mode_map[payload.action]
            affected = 0
            memories_created = 0
            for qid, it in target_items.items():
                if it.get("resolved"):
                    continue
                req = HumanResolutionRequest(
                    resolution_mode=res_mode,  # type: ignore[arg-type]
                    scope="group",
                    note=f"影子实况批量操作：{res_mode}",
                )
                created = mem_engine.learn_from_human_resolution(queue_item=it, req=req) if res_mode != "just_resolve" else []
                memories_created += len(created)
                store.resolve_human_item(
                    qid,
                    resolution={
                        "resolution_mode": res_mode,
                        "batch": True,
                        "created_memory_ids": [m["id"] for m in created],
                    },
                )
                affected += 1

            # If user selected non-human-queue cards for ignore_sender, also create ignore_sender memory directly
            if payload.action == "ignore_sender" and affected == 0 and clean_hashes:
                seen_senders: set[tuple[str, str]] = set()
                for mh in clean_hashes:
                    m = store.get_message(mh)
                    if not m:
                        continue
                    sn = str(m.get("sender_name") or "").strip()
                    gn = str(m.get("session_name") or "").strip()
                    if sn and sn != "群成员" and (gn, sn) not in seen_senders:
                        seen_senders.add((gn, sn))
                        store.upsert_memory(
                            memory_type="ignore_sender",
                            scope_group=gn,
                            sender_name=sn,
                            resolved_category="ignore",
                            note="影子实况批量忽略发件人",
                        )
                        memories_created += 1
                        affected += 1

            return {
                "ok": True,
                "action": payload.action,
                "affected": affected,
                "memories_created": memories_created,
                "message": (
                    f"批量处理完成：处理 {affected} 条"
                    + (f"，新增 {memories_created} 条长期记忆" if memories_created else "")
                ),
                "counts": store.get_shadow_feed_counts(),
            }
        finally:
            store.close()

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

    @app.get("/api/screenshots/{filename}", include_in_schema=False)
    def api_get_screenshot(filename: str):
        safe_name = Path(filename).name
        if safe_name != filename or not safe_name.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            raise HTTPException(status_code=400, detail="非法截图文件名")
        settings = get_settings()
        shot_path = (root / settings.app.screenshot_dir / safe_name).resolve()
        shot_root = (root / settings.app.screenshot_dir).resolve()
        if shot_root not in shot_path.parents or not shot_path.exists():
            raise HTTPException(status_code=404, detail="截图文件不存在")
        return FileResponse(shot_path, media_type="image/png")

    @app.post("/api/human-queue/{item_id}/reprocess")
    def api_reprocess_human(item_id: int, payload: HumanReprocessRequest):
        """Re-recognize a human-queue item using the operator's corrected instruction/store/intent,
        optionally save long-term memory, and immediately preview / fill-and-brake / real-execute on Yinxing!
        """
        from src.brain.classifier import MessageClassifier
        from src.brain.router import BusinessBrain
        from src.brain.store_resolver import StoreClues, _build_search_queries, _clean_branch_stem, parse_group_title

        settings = get_settings()
        store = get_store(settings)
        try:
            item = store.get_human_item(item_id)
            if item is None:
                raise HTTPException(status_code=404, detail="队列记录不存在")
            if payload.execute_mode != "preview" and item.get("resolved"):
                return {"ok": False, "reason": "该记录已处理完成，为防重复执行已拦截"}

            ctx = dict(item.get("context") or {})
            session_name = str(item.get("session_name") or "")
            sender_name = str(ctx.get("sender_name") or "")
            orig_text = str(ctx.get("text") or "")
            effective_text = (payload.corrected_text or "").strip() or orig_text
            if not effective_text:
                return {"ok": False, "reason": "请输入正确的处理指令（例如：26001386 扣1288网费）"}

            mem_engine = MemoryEngine(store)
            resolver = StoreResolver(settings.store_aliases, settings.store_catalog, memory_engine=mem_engine)

            # 1) Resolve store: explicit operator mch_id wins; else re-resolve from effective_text / nickname / catalog
            city_g, brand_g = parse_group_title(session_name, settings.store_aliases.group_overrides)
            explicit_mch = (payload.mch_id or "").strip()
            explicit_srv = (payload.server_id or "").strip()
            explicit_sname = (payload.store_name or "").strip()
            if explicit_mch:
                b_clean, b_core = _clean_branch_stem(explicit_sname or explicit_mch, brand_g, city_g)
                clues = StoreClues(
                    session_name=session_name,
                    sender_name=sender_name,
                    brand=brand_g,
                    city=city_g,
                    branch_raw=explicit_sname or explicit_mch,
                    branch_clean=b_clean,
                    branch_core=b_core,
                    branch_source="alias",
                    explicit_mch_id=explicit_mch,
                    explicit_server_id=explicit_srv,
                    catalog_match={
                        "status": "matched",
                        "source": "human_override",
                        "selected": {
                            "server_id": explicit_srv,
                            "mch_id": explicit_mch,
                            "name": explicit_sname or explicit_mch,
                        },
                        "reason": f"人工指定门店：{explicit_sname or explicit_mch}（服{explicit_srv or '-'}/商{explicit_mch}）",
                    },
                )
                clues.search_queries = _build_search_queries(clues)
            else:
                clues = resolver.resolve_clues(
                    session_name=session_name,
                    sender_name=sender_name,
                    text=effective_text,
                )

            cat_m = clues.catalog_match or {}
            store_ambiguous = bool(
                not clues.explicit_mch_id
                and cat_m.get("status") in ("ambiguous", "not_found")
                and settings.store_aliases.disambiguation.escalate_on_ambiguity
            )

            # 2) Re-recognize actions from operator's corrected_text + optional explicitly picked intents
            flow_by_name = {f.name: f for f in settings.action_flows if f.enabled}
            det_actions = [
                a for a in extract_composite_actions(effective_text, branch_raw=clues.branch_raw) if a.intent in flow_by_name
            ]
            picked_intents = [i for i in payload.resolved_intent_list() if i in flow_by_name]
            # If the operator rewrote corrected_text (different from original message) WITHOUT manually clicking
            # intent chips, trust the fresh re-recognition of corrected_text instead of stale pre-selected wrong intents!
            text_was_rewritten = bool((payload.corrected_text or "").strip() and (payload.corrected_text or "").strip() != orig_text.strip())
            use_picked_intents = bool(picked_intents and (payload.intent_manually_edited or not text_was_rewritten))

            # Inherit original 8-digit UID if corrected_text didn't repeat it (e.g. operator just wrote '扣1288网费')
            orig_dec = ctx.get("decision") if isinstance(ctx.get("decision"), dict) else {}
            orig_uid = extract_clean_uids(
                (orig_dec.get("fields") or {}).get("uid") if isinstance(orig_dec.get("fields"), dict) else None,
                fallback_text=orig_text,
            )
            eff_uid = extract_clean_uids(None, fallback_text=effective_text) or orig_uid

            planned_actions: list[PlannedAction] = []
            used_engine = "deterministic"

            if use_picked_intents:
                det_pool = list(det_actions)
                for idx_i, intent_name in enumerate(sort_intents_deduction_first(picked_intents)):
                    matched_det = next((a for a in det_pool if a.intent == intent_name), None)
                    if matched_det is not None:
                        det_pool.remove(matched_det)
                        af = dict(matched_det.fields)
                    else:
                        af = extract_dynamic_fields_for_intent(intent_name, effective_text)
                    if eff_uid and not af.get("uid"):
                        af["uid"] = eff_uid
                    planned_actions.append(
                        sanitize_action_fields(
                            PlannedAction(intent=intent_name, fields=af, note=f"人工修正第{idx_i + 1}步"),
                            effective_text,
                        )
                    )
                used_engine = "human_intent+parser"
            elif det_actions:
                for da in det_actions:
                    af = dict(da.fields)
                    if eff_uid and not af.get("uid"):
                        af["uid"] = eff_uid
                    planned_actions.append(sanitize_action_fields(da.model_copy(update={"fields": af}), effective_text))
                used_engine = "deterministic"
            elif payload.use_llm_fallback:
                llm_router = LLMRouter(settings.llm)
                if any(p.is_ready()[0] for p in llm_router.providers):
                    try:
                        clf = MessageClassifier(
                            llm_router=llm_router,
                            llm_config=settings.llm,
                            group_policy=settings.group_policy,
                            ignore_sender_patterns=[],
                        )
                        reg_tmp = register_yaml_flows(register_default_actions(ActionRegistry()), settings.action_flows)
                        re_msg = IncomingMessage(
                            session_name=session_name,
                            session_type=SessionType.GROUP,
                            sender_name=sender_name,
                            carrier_type=CarrierType.TEXT,
                            text=effective_text,
                            msg_hash=f"reparse_{item_id}",
                        )
                        llm_dec, prov_name = clf.classify_with_llm(
                            re_msg,
                            available_actions=reg_tmp.list_specs(),
                            reply_rules=settings.reply_rules,
                            store_clues_hint=clues.model_dump(),
                        )
                        used_engine = prov_name or "llm"
                        raw_llm_acts = list(llm_dec.actions or [])
                        if not raw_llm_acts and llm_dec.intent:
                            raw_llm_acts = [PlannedAction(intent=llm_dec.intent, fields=dict(llm_dec.fields or {}))]
                        planned_actions = merge_llm_with_deterministic_actions(
                            raw_llm_acts,
                            effective_text,
                            branch_raw=clues.branch_raw,
                        )
                        planned_actions = [a for a in planned_actions if a.intent in flow_by_name]
                        for i_a, a in enumerate(planned_actions):
                            if eff_uid and not a.fields.get("uid"):
                                planned_actions[i_a] = a.model_copy(update={"fields": {**a.fields, "uid": eff_uid}})
                    except Exception as llm_exc:
                        used_engine = f"llm_err:{llm_exc}"

            planned_actions = deduplicate_actions(expand_multi_uid_actions(order_actions_safely(planned_actions)))

            # Attach resolved store clues onto every action
            enriched_actions: list[PlannedAction] = []
            for act in planned_actions:
                af = dict(act.fields)
                af["_store_clues"] = clues.model_dump()
                if clues.search_queries:
                    af["store_keyword"] = clues.search_queries[0]
                if clues.explicit_mch_id:
                    af["matched_store_name"] = clues.branch_raw
                    af["matched_mch_id"] = clues.explicit_mch_id
                    af["matched_server_id"] = clues.explicit_server_id
                enriched_actions.append(act.model_copy(update={"fields": af}))
            planned_actions = enriched_actions

            # 3) Validate required fields
            label_map = {
                "uid": "8位会员ID",
                "money": "网费金额",
                "store_keyword": "门店名称",
                "coupon_name": "优惠券名称",
                "coupon_keyword": "优惠券名称/面额",
                "deduct_keyword": "抵扣券关键词",
                "target_level": "目标会员等级",
                "points_delta": "增减积分数",
                "target_points": "目标积分值",
            }
            missing_fields: list[str] = []
            for act in planned_actions:
                f_cfg = flow_by_name.get(act.intent)
                if f_cfg is not None:
                    for rf in f_cfg.required_fields:
                        if not act.fields.get(rf.name):
                            missing_fields.append(label_map.get(rf.name, rf.label or rf.name))
                if act.intent == "yinxing_points_adjust" and not act.fields.get("points_delta") and not act.fields.get("target_points"):
                    missing_fields.append("增减积分数或目标积分")
            missing_fields = list(dict.fromkeys(missing_fields))

            store_preview = {
                "status": "matched" if clues.explicit_mch_id else (cat_m.get("status") or ("unverified" if clues.search_queries else "missing")),
                "store_name": clues.branch_raw or (clues.search_queries[0] if clues.search_queries else ""),
                "server_id": clues.explicit_server_id,
                "mch_id": clues.explicit_mch_id,
                "reason": cat_m.get("reason") or "",
            }

            # Compute preview quick reply phrase
            reg_preview = register_yaml_flows(register_default_actions(ActionRegistry()), settings.action_flows)
            tmp_brain = BusinessBrain(settings, LLMRouter(settings.llm), PlaywrightExecutor(settings, reg_preview))
            preview_reply = ""
            if planned_actions:
                eff_int = "yinxing_composite" if len(planned_actions) >= 2 else planned_actions[0].intent
                eff_f = dict(planned_actions[0].fields)
                preview_reply = (
                    tmp_brain._pick_quick_phrase(
                        eff_int,
                        eff_f,
                        ActionResult(success=True, action_name=eff_int, summary="处理完成", data=eff_f),
                    )
                    or ""
                )

            action_previews = [
                {
                    "intent": a.intent,
                    "title": (flow_by_name[a.intent].title if a.intent in flow_by_name else a.intent),
                    "fields": {k: v for k, v in a.fields.items() if not str(k).startswith("_")},
                }
                for a in planned_actions
            ]

            if payload.execute_mode == "preview":
                ok_ready = bool(planned_actions) and not missing_fields and not store_ambiguous
                hint_reason = ""
                if store_ambiguous:
                    hint_reason = "门店存在歧义，请先点选上方候选门店或填写商户ID (mch_id)"
                elif not planned_actions:
                    hint_reason = "暂未识别出银杏操作动作，请写明具体操作（如：26001386 扣1288网费 / 26001386 清空网费 / 26001386 补一张4小时券）或点选上方动作标签"
                elif missing_fields:
                    hint_reason = f"还缺少必填项：{'、'.join(missing_fields)}（请在指令中补全，如 26001386 扣1288网费）"
                return {
                    "ok": ok_ready,
                    "ready": ok_ready,
                    "engine": used_engine,
                    "effective_text": effective_text,
                    "store": store_preview,
                    "actions": action_previews,
                    "missing_fields": missing_fields,
                    "suggested_reply": preview_reply,
                    "reason": hint_reason,
                }

            # Gate before browser launch
            if store_ambiguous:
                return {
                    "ok": False,
                    "reason": "门店仍存在歧义，请先点选候选门店或填写精确商户ID (mch_id) 再执行",
                    "store": store_preview,
                    "actions": action_previews,
                }
            if not planned_actions:
                return {
                    "ok": False,
                    "reason": "未能从修正指令中识别出可执行的银杏动作，请写明具体操作（如：26001386 扣1288网费）或点选动作意图后重试",
                    "store": store_preview,
                    "actions": [],
                }
            if missing_fields:
                return {
                    "ok": False,
                    "missing_fields": missing_fields,
                    "reason": f"重新识别后仍缺少：{'、'.join(missing_fields)}，请在「正确处理方式」中补全（例如补上 8 位会员号或金额）后重试",
                    "store": store_preview,
                    "actions": action_previews,
                }

            # 4) Optionally persist long-term memory BEFORE/ALONGSIDE execution
            created_memories: list[dict[str, Any]] = []
            if payload.save_memory:
                eff_mode = payload.resolution_mode
                if eff_mode == "just_resolve":
                    eff_mode = "bind_store" if explicit_mch else "bind_intent"
                if eff_mode in ("bind_store", "bind_intent"):
                    mem_req = HumanResolutionRequest(
                        resolution_mode=eff_mode,
                        scope=payload.scope,
                        server_id=explicit_srv or clues.explicit_server_id,
                        mch_id=explicit_mch or clues.explicit_mch_id,
                        store_name=explicit_sname or clues.branch_raw,
                        intent="+".join(a.intent for a in planned_actions),
                        intents=[a.intent for a in planned_actions],
                        custom_keywords=payload.custom_keywords,
                        remember_sender_store=payload.remember_sender_store,
                        remember_keyword_store=payload.remember_keyword_store,
                        remember_similar_case=payload.remember_similar_case,
                        note=payload.note or f"人工修正指令：{effective_text[:60]}",
                    )
                    if mem_req.mch_id or mem_req.intents:
                        created_memories = mem_engine.learn_from_human_resolution(queue_item=item, req=mem_req)

            # 5) Execute on real Yinxing browser (either 'brake' with dry_run_writes=True, or 'execute' with dry_run_writes=False)
            exec_settings = settings.model_copy(deep=True)
            exec_settings.web_actions.shadow_skip_web_browser = False
            exec_settings.web_actions.dry_run_writes = payload.execute_mode == "brake"

            reg = register_yaml_flows(register_default_actions(ActionRegistry()), exec_settings.action_flows)
            executor = PlaywrightExecutor(exec_settings, reg)
            results: list[dict[str, Any]] = []
            last_shot = ""
            try:
                for idx, act in enumerate(planned_actions, start=1):
                    res = executor.execute(
                        act.intent,
                        dict(act.fields),
                        session_name=session_name,
                        max_retries=1,
                    )
                    results.append(res.model_dump())
                    if res.screenshot_path:
                        last_shot = res.screenshot_path
                    if res.login_expired:
                        return {
                            "ok": False,
                            "reason": f"第 {idx}/{len(planned_actions)} 步检测到银杏登录失效，请先重新登录银杏网页版",
                            "results": results,
                            "created_memories": created_memories,
                        }
                    if not res.success:
                        return {
                            "ok": False,
                            "reason": f"第 {idx}/{len(planned_actions)} 步（{act.intent}）执行失败，已中止：{res.error or res.summary}",
                            "results": results,
                            "created_memories": created_memories,
                        }
                    if payload.execute_mode == "brake" and res.dry_run:
                        # Pause on first dry-run step with live screenshot for operator verification
                        break
            finally:
                executor.close()

            combined_intent = "+".join(a.intent for a in planned_actions)
            rep_fields = dict(planned_actions[0].fields)
            new_decision = BrainDecision(
                message_category=MessageCategory.ACTIONABLE,
                intent=combined_intent,
                confidence=1.0,
                fields=rep_fields,
                actions=planned_actions,
                missing_fields=[],
                need_human=payload.execute_mode == "brake",
                reason=f"人工修正指令重新识别（{used_engine}）：{effective_text[:80]}",
            )
            summary_parts = [
                f"[{i}/{len(results)}] {r.get('summary') or r.get('action_name')}"
                if len(results) > 1
                else (r.get("summary") or r.get("action_name"))
                for i, r in enumerate(results, start=1)
            ]
            combined_summary = "；".join(str(x) for x in summary_parts)
            shot_url = f"/api/screenshots/{Path(last_shot).name}" if last_shot else ""

            if payload.execute_mode == "brake":
                first_res = results[0] if results else None
                brake_reason = f"人工修正后已实机填表刹车（dry_run_writes=true），请核对截图后确认提交: {combined_summary}"
                new_ctx = {
                    **ctx,
                    "corrected_text": effective_text,
                    "decision": new_decision.model_dump(),
                    "action_result": first_res,
                    "store_clues": clues.model_dump(),
                }
                store.update_human_item_context(item_id, reason=brake_reason, context=new_ctx)
                if item.get("msg_hash"):
                    store.add_audit_log(
                        str(item["msg_hash"]),
                        "brain_processed",
                        {
                            "status": "need_human",
                            "provider_used": f"human_reprocess({used_engine})",
                            "decision": new_decision.model_dump(),
                            "action_result": first_res,
                            "action_results": results,
                            "reason": brake_reason,
                        },
                    )
                    store.update_status(str(item["msg_hash"]), "need_human", intent=combined_intent, confidence=1.0)
                return {
                    "ok": True,
                    "mode": "brake",
                    "summary": combined_summary,
                    "screenshot_url": shot_url,
                    "actions": action_previews,
                    "suggested_reply": preview_reply,
                    "results": results,
                    "created_memories": created_memories,
                    "memory_count": len(created_memories),
                    "message": f"已按修正指令填表刹车并截图！核对无误后点「确认无误 · 立即真提交到银杏」即可（对应话术：「{preview_reply or '好了'}」）",
                }

            # Real execute completed!
            eff_res_obj = ActionResult(
                success=True,
                action_name="yinxing_composite" if len(planned_actions) >= 2 else planned_actions[0].intent,
                summary=combined_summary,
                data={**rep_fields, **(results[0].get("data") or {} if results else {})},
            )
            final_reply = (
                tmp_brain._pick_quick_phrase(
                    "yinxing_composite" if len(planned_actions) >= 2 else planned_actions[0].intent,
                    rep_fields,
                    eff_res_obj,
                )
                or preview_reply
                or "好了"
            )
            resolution_record = {
                "resolution_mode": "reprocess_execute",
                "corrected_text": effective_text,
                "intent": combined_intent,
                "intents": [a.intent for a in planned_actions],
                "server_id": clues.explicit_server_id,
                "mch_id": clues.explicit_mch_id,
                "store_name": clues.branch_raw,
                "executed_summary": combined_summary,
                "suggested_reply": final_reply,
                "result_screenshot": shot_url,
                "results": results,
                "created_memory_ids": [m["id"] for m in created_memories],
            }
            store.resolve_human_item(item_id, resolution=resolution_record)
            if item.get("msg_hash"):
                store.add_audit_log(
                    str(item["msg_hash"]),
                    "brain_processed",
                    {
                        "status": "shadow_ready",
                        "provider_used": f"human_reprocess({used_engine})",
                        "decision": new_decision.model_dump(),
                        "action_result": eff_res_obj.model_dump() if len(results) > 1 else (results[0] if results else None),
                        "action_results": results,
                        "reason": f"人工修正指令并已在银杏真实执行：{combined_summary}",
                    },
                )
                store.add_audit_log(
                    str(item["msg_hash"]),
                    "reprocess_execute",
                    {"queue_id": item_id, **resolution_record},
                )
                store.update_status(
                    str(item["msg_hash"]),
                    "shadow_ready",
                    intent=combined_intent,
                    confidence=1.0,
                    reply_text=final_reply,
                )
            return {
                "ok": True,
                "mode": "execute",
                "summary": combined_summary,
                "suggested_reply": final_reply,
                "screenshot_url": shot_url,
                "actions": action_previews,
                "results": results,
                "created_memories": created_memories,
                "memory_count": len(created_memories),
                "message": f"已建记忆并在银杏真实执行完成！建议回复：「{final_reply}」",
            }
        finally:
            store.close()

    @app.post("/api/human-queue/{item_id}/confirm-execute")
    def api_confirm_execute_human(item_id: int):
        """User manually confirmed a dry_run_writes pre-submit item -> execute it for REAL on Yinxing Web once!"""
        settings = get_settings()
        store = get_store(settings)
        try:
            item = store.get_human_item(item_id)
            if item is None:
                raise HTTPException(status_code=404, detail="队列记录不存在")
            if item.get("resolved"):
                return {"ok": False, "reason": "该记录已被处理，为防重复提交已拦截"}

            ctx = item.get("context") or {}
            dec = ctx.get("decision") or {}
            raw_actions = dec.get("actions") if isinstance(dec.get("actions"), list) and dec.get("actions") else []
            if not raw_actions and dec.get("intent"):
                raw_actions = [{"intent": dec["intent"], "fields": dec.get("fields") or {}}]
            if not raw_actions:
                return {"ok": False, "reason": "该记录未包含可执行的银杏操作步骤"}

            exec_settings = settings.model_copy(deep=True)
            exec_settings.web_actions.dry_run_writes = False
            exec_settings.web_actions.shadow_skip_web_browser = False

            reg = register_default_actions(ActionRegistry())
            register_yaml_flows(reg, exec_settings.action_flows)
            executor = PlaywrightExecutor(exec_settings, reg)

            results: list[dict[str, Any]] = []
            last_shot = ""
            try:
                for idx, act in enumerate(raw_actions, start=1):
                    intent_name = str(act.get("intent") or "").strip()
                    act_fields = dict(act.get("fields") or {})
                    if not act_fields.get("_store_clues") and ctx.get("store_clues"):
                        act_fields["_store_clues"] = ctx["store_clues"]
                    res = executor.execute(
                        intent_name,
                        act_fields,
                        session_name=str(item.get("session_name") or ""),
                        max_retries=1,
                    )
                    results.append(res.model_dump())
                    if res.screenshot_path:
                        last_shot = res.screenshot_path
                    if res.login_expired:
                        return {
                            "ok": False,
                            "reason": f"第 {idx}/{len(raw_actions)} 步检测到银杏登录失效，已中止后续步骤，请重新登录银杏网页版",
                            "results": results,
                        }
                    if not res.success:
                        return {
                            "ok": False,
                            "reason": f"第 {idx}/{len(raw_actions)} 步（{intent_name}）执行失败，已自动中止：{res.error or res.summary}",
                            "results": results,
                        }
            finally:
                executor.close()

            summary_parts = [
                f"[{i}/{len(results)}] {r.get('summary') or r.get('action_name')}"
                if len(results) > 1
                else (r.get("summary") or r.get("action_name"))
                for i, r in enumerate(results, start=1)
            ]
            combined_summary = "；".join(str(x) for x in summary_parts)
            shot_url = f"/api/screenshots/{Path(last_shot).name}" if last_shot else ""

            # Compute the matching operator-edited quick reply phrase for this executed action
            from src.brain.models import ActionResult as _ActionResult
            from src.brain.router import BusinessBrain as _BusinessBrain

            _tmp_brain = _BusinessBrain(settings, LLMRouter(settings.llm), executor)
            _first_act = raw_actions[0] if raw_actions else {}
            _eff_intent = "yinxing_composite" if len(raw_actions) >= 2 else str(_first_act.get("intent") or "")
            _eff_fields = dict(_first_act.get("fields") or {})
            _eff_res = _ActionResult(
                success=True,
                action_name=_eff_intent,
                summary=combined_summary,
                data={**_eff_fields, **(results[0].get("data") or {} if results else {})},
            )
            suggested_quick_reply = _tmp_brain._pick_quick_phrase(_eff_intent, _eff_fields, _eff_res) or ""

            resolution_record = {
                "resolution_mode": "confirmed_execute",
                "executed_summary": combined_summary,
                "suggested_reply": suggested_quick_reply,
                "result_screenshot": shot_url,
                "results": results,
            }
            store.resolve_human_item(item_id, resolution=resolution_record)
            if item.get("msg_hash"):
                store.add_audit_log(
                    str(item["msg_hash"]),
                    "confirmed_execute",
                    {"queue_id": item_id, **resolution_record},
                )
                store.update_status(
                    str(item["msg_hash"]),
                    "shadow_ready",
                    reply_text=suggested_quick_reply or f"【已人工确认并在银杏真实执行】{combined_summary}",
                )
            return {
                "ok": True,
                "summary": combined_summary,
                "suggested_reply": suggested_quick_reply,
                "screenshot_url": shot_url,
                "results": results,
                "message": (
                    f"已在银杏后台真实执行完成！对应话术：「{suggested_quick_reply}」"
                    if suggested_quick_reply
                    else f"已在银杏后台真实执行完成：{combined_summary}"
                ),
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
                "intent": req.canonical_intent(),
                "intents": req.resolved_intent_list(),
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
