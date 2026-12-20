"""Business brain orchestrator: PII masking -> classification -> Web action -> reply rendering."""

from __future__ import annotations

import logging
import re
from typing import Any

from src.brain.classifier import MessageClassifier
from src.brain.composite import (
    merge_llm_with_deterministic_actions,
    sanitize_action_fields,
    strip_at_mentions,
    validate_composite_risk,
)
from src.brain.memory import MemoryEngine, extract_dynamic_fields_for_intent
from src.brain.models import (
    ActionResult,
    BrainDecision,
    IncomingMessage,
    MessageCategory,
    PipelineOutcome,
    PlannedAction,
)
from src.brain.pii import PIIMasker
from src.brain.providers import LLMError, LLMRequest, LLMRouter
from src.brain.store_catalog import CatalogStore, StoreCatalogMatcher
from src.brain.store_resolver import StoreClues, StoreResolver
from src.config import Settings

logger = logging.getLogger(__name__)

_INVALID_MISSING_TOKENS = {
    "无",
    "没有",
    "空",
    "none",
    "null",
    "n/a",
    "nil",
    "无缺失",
    "暂无",
    "无需补充",
    "不需要",
}
_MEMBER_LOOKUP_HINT_RE = re.compile(
    r"(?:查会员|会员信息|查一下|查下|查询|查余额|查等级|查积分|余额|多少积分|什么等级|看看会员|看下会员|看一下|看下|还有多少|剩多少|多少钱|有多少|卡里)"
)
_LEVEL_CHANGE_HINT_RE = re.compile(
    r"(?:会员|等级|临时卡|女宾卡|VIP|vip|白银|黄金|铂金|钻石|黑金|黑钻|星耀|至尊|王者|一星|二星|三星|升级)"
)
_NETFEE_HINT_RE = re.compile(
    r"(?:补|扣|送|充|网费|奖励|停车|打车|故障|重启|黑屏|好评|撤销|老带新|下机|多充|错充|活动|退网费)"
)
_QUESTION_HINT_RE = re.compile(r"(?:怎么弄|怎么办|怎么处理|怎么回事|为什么|咋弄|咋办|\?|？)")


class BusinessBrain:
    def __init__(
        self,
        settings: Settings,
        llm_router: LLMRouter,
        action_executor: Any,
        *,
        memory_engine: MemoryEngine | None = None,
        record_memory_hits: bool = True,
    ) -> None:
        self.settings = settings
        self.llm_router = llm_router
        self.action_executor = action_executor
        self.memory_engine = memory_engine
        self.record_memory_hits = record_memory_hits
        self.store_resolver = StoreResolver(
            settings.store_aliases,
            settings.store_catalog,
            memory_engine=memory_engine,
        )
        self.classifier = MessageClassifier(
            llm_router=llm_router,
            llm_config=settings.llm,
            group_policy=settings.group_policy,
            ignore_sender_patterns=settings.store_aliases.ignore_sender_patterns,
        )

    def _hit_memory(self, memory_id: int) -> None:
        if self.memory_engine is not None and self.record_memory_hits and memory_id:
            self.memory_engine.record_hit(memory_id)

    def process(self, msg: IncomingMessage) -> PipelineOutcome:
        # 0) Check learned human-marked ignore_sender memory immediately
        if self.memory_engine is not None:
            ign_sender = self.memory_engine.is_ignored_sender(msg.session_name, msg.sender_name)
            if ign_sender is not None:
                self._hit_memory(ign_sender.memory_id)
                dec = BrainDecision(
                    message_category=MessageCategory.IGNORE,
                    confidence=1.0,
                    fields={"_memory_hit": ign_sender.model_dump()},
                    reason=f"命中人工记忆：{ign_sender.matched_by}",
                )
                return PipelineOutcome(
                    status="ignored",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=dec,
                    provider_used="memory",
                    reason=dec.reason,
                )

            # Check high-similarity learned ignore_case / reply_case before LLM call
            case_hit = self.memory_engine.recall_case(
                session_name=msg.session_name,
                sender_name=msg.sender_name,
                text=msg.text,
            )
            if case_hit is not None and case_hit.memory_type == "ignore_case":
                self._hit_memory(case_hit.memory_id)
                dec = BrainDecision(
                    message_category=MessageCategory.IGNORE,
                    confidence=case_hit.score,
                    fields={"_memory_hit": case_hit.model_dump()},
                    reason=f"命中人工记忆静默忽略：{case_hit.note or case_hit.matched_by}",
                )
                return PipelineOutcome(
                    status="ignored",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=dec,
                    provider_used="memory",
                    reason=dec.reason,
                )
            if case_hit is not None and case_hit.memory_type == "reply_case" and case_hit.reply_template:
                self._hit_memory(case_hit.memory_id)
                dec = BrainDecision(
                    message_category=MessageCategory.ACTIONABLE,
                    confidence=case_hit.score,
                    fields={"_memory_hit": case_hit.model_dump()},
                    suggested_reply=case_hit.reply_template,
                    reason=f"命中人工记忆直接回复：{case_hit.note or case_hit.matched_by}",
                )
                return PipelineOutcome(
                    status="ready_to_reply",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=dec,
                    reply_text=case_hit.reply_template,
                    provider_used="memory",
                    reason=dec.reason,
                )
        else:
            case_hit = None

        masker = PIIMasker() if self.settings.llm.mask_pii else None
        masked_msg = self._mask_message(msg, masker) if masker else msg
        profile = self.settings.whitelist.profiles.get(msg.session_name, {})
        available_actions = self.action_executor.list_action_specs()
        enabled_rules = [
            {"name": r.name, "intent": r.intent, "trigger_hint": r.trigger_hint}
            for r in self.settings.reply_rules
            if r.enabled
        ]
        prompt_memories = (
            self.memory_engine.retrieve_prompt_memories(
                session_name=msg.session_name,
                sender_name=msg.sender_name,
                text=msg.text,
            )
            if self.memory_engine is not None
            else []
        )

        try:
            decision, provider_used = self.classifier.classify(
                masked_msg,
                available_actions=available_actions,
                customer_profile=profile,
                reply_rules=enabled_rules,
                memory_hints=prompt_memories,
            )
        except LLMError as exc:
            logger.error("All LLM providers failed for %s: %s", msg.session_name, exc)
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=BrainDecision(
                    message_category=MessageCategory.NEED_HUMAN,
                    need_human=True,
                    reason=f"大模型调用全部失败: {exc}",
                ),
                reason=f"大模型调用全部失败: {exc}",
            )

        # Unmask extracted fields (single & composite actions) so Web actions receive actual values
        if masker is not None:
            decision.fields = masker.unmask_obj(decision.fields)
            if decision.actions:
                decision.actions = [
                    act.model_copy(update={"fields": masker.unmask_obj(act.fields)})
                    for act in decision.actions
                ]
            if decision.suggested_reply:
                decision.suggested_reply = masker.unmask_text(decision.suggested_reply)

        # If a high-similarity `intent_case` memory matches while classifier returned ignore/need_human/low-conf,
        # generic fallback `echo_lookup`, OR a different intent when memory similarity is very strong (>= 0.88),
        # upgrade decision using the human-verified intent and fresh dynamic fields extracted from the NEW message!
        if (
            case_hit is not None
            and case_hit.memory_type == "intent_case"
            and case_hit.resolved_intent
            and provider_used != "prefilter"
            and (
                decision.message_category != MessageCategory.ACTIONABLE
                or not decision.intent
                or decision.intent == "echo_lookup"
                or decision.need_human
                or (case_hit.score >= 0.88 and decision.intent != case_hit.resolved_intent)
            )
        ):
            self._hit_memory(case_hit.memory_id)
            recalled_fields = extract_dynamic_fields_for_intent(case_hit.resolved_intent, msg.text)
            merged_fields = {**decision.fields, **recalled_fields}
            merged_fields["_memory_hit"] = case_hit.model_dump()
            # Recompute missing required fields based on target action flow
            missing_req: list[str] = []
            flow_cfg = next(
                (f for f in self.settings.action_flows if f.enabled and f.name == case_hit.resolved_intent),
                None,
            )
            if flow_cfg is not None:
                for rf in flow_cfg.required_fields:
                    if not merged_fields.get(rf.name):
                        missing_req.append(rf.label or rf.name)
            decision = BrainDecision(
                message_category=MessageCategory.ACTIONABLE,
                intent=case_hit.resolved_intent,
                confidence=max(0.88, case_hit.score),
                fields=merged_fields,
                missing_fields=missing_req,
                need_human=False,
                reason=f"命中人工相似案例记忆（{case_hit.matched_by}）→ 意图 {case_hit.resolved_intent}",
            )
            provider_used = "memory"

        if decision.message_category == MessageCategory.IGNORE:
            return PipelineOutcome(
                status="ignored",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        if decision.message_category == MessageCategory.NEED_HUMAN or decision.need_human:
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        # Build unified, sanitized, deduction-first ordered action plan (handles single OR 2/3-step composite workflows!)
        raw_llm_actions: list[PlannedAction] = []
        if decision.actions:
            raw_llm_actions = list(decision.actions)
        elif decision.intent:
            raw_llm_actions = [
                PlannedAction(
                    intent=decision.intent,
                    fields=dict(decision.fields),
                    missing_fields=list(decision.missing_fields),
                )
            ]

        has_yinxing = any(a.intent.startswith("yinxing_") for a in raw_llm_actions)
        if has_yinxing:
            # Resolve multi-source store clues once (alias > memory > chain catalog > text > nickname > group)
            llm_kw_hint = str(
                decision.fields.get("store_keyword")
                or next((a.fields.get("store_keyword") for a in raw_llm_actions if a.fields.get("store_keyword")), "")
                or ""
            )
            clues = self.store_resolver.resolve_clues(
                session_name=msg.session_name,
                sender_name=msg.sender_name,
                text=msg.text,
                llm_store_keyword=llm_kw_hint,
            )
            if clues.memory_hit is not None:
                self._hit_memory(int(clues.memory_hit.get("memory_id") or 0))
                decision.fields["_memory_hit"] = clues.memory_hit
            # If bound chain catalog returned ambiguous/not_found, try closed-list LLM tiebreaker before escalating!
            cat_m = clues.catalog_match or {}
            if cat_m.get("status") in ("ambiguous", "not_found") and not clues.explicit_mch_id:
                tie_store, tie_reason = self._try_llm_store_tiebreaker(msg, clues)
                if tie_store is not None:
                    clues = clues.model_copy(
                        update={
                            "branch_raw": tie_store.name,
                            "branch_source": "catalog",
                            "explicit_mch_id": tie_store.mch_id,
                            "explicit_server_id": tie_store.server_id,
                            "search_queries": [tie_store.mch_id],
                            "catalog_match": {
                                **cat_m,
                                "status": "matched",
                                "source": "llm_tiebreaker",
                                "selected": tie_store.model_dump(),
                                "reason": tie_reason,
                            },
                        }
                    )
                elif cat_m.get("status") == "ambiguous":
                    decision.fields["_store_clues"] = clues.model_dump()
                    return PipelineOutcome(
                        status="need_human",
                        msg_hash=msg.msg_hash,
                        session_name=msg.session_name,
                        decision=decision,
                        provider_used=provider_used,
                        reason=f"连锁门店清单匹配存在歧义，已拦截转人工：{cat_m.get('reason', '')}",
                    )

            # Merge LLM plan with deterministic multi-clause detector & sanitize UIDs / numerals / @mentions
            planned_actions = merge_llm_with_deterministic_actions(
                raw_llm_actions,
                msg.text,
                branch_raw=clues.branch_raw,
            )
            # Inject resolved store clues into both top-level decision.fields and every sub-action
            if clues.search_queries:
                decision.fields["store_keyword"] = clues.search_queries[0]
                decision.fields["_store_clues"] = clues.model_dump()
                if clues.explicit_mch_id:
                    decision.fields["matched_store_name"] = clues.branch_raw
                    decision.fields["matched_mch_id"] = clues.explicit_mch_id
                    decision.fields["matched_server_id"] = clues.explicit_server_id
                decision.missing_fields = [
                    mf for mf in decision.missing_fields if "门店" not in mf and "store" not in mf.lower()
                ]
            enriched_actions: list[PlannedAction] = []
            for act in planned_actions:
                af = dict(act.fields)
                if clues.search_queries:
                    af["store_keyword"] = clues.search_queries[0]
                    af["_store_clues"] = clues.model_dump()
                    if clues.explicit_mch_id:
                        af["matched_store_name"] = clues.branch_raw
                        af["matched_mch_id"] = clues.explicit_mch_id
                        af["matched_server_id"] = clues.explicit_server_id
                enriched_actions.append(act.model_copy(update={"fields": af}))
            planned_actions = enriched_actions
        else:
            planned_actions = [sanitize_action_fields(a, msg.text) for a in raw_llm_actions]

        # Sync sanitized fields & composite plan back onto decision
        if len(planned_actions) >= 2:
            decision.actions = planned_actions
            decision.intent = "+".join(a.intent for a in planned_actions)
            # Keep representative uid/store_keyword on top-level fields for audit readability
            for a in planned_actions:
                for k in ("uid", "store_keyword", "matched_store_name", "matched_mch_id", "matched_server_id"):
                    if a.fields.get(k) and not decision.fields.get(k):
                        decision.fields[k] = a.fields[k]
        elif len(planned_actions) == 1:
            decision.actions = planned_actions
            decision.intent = planned_actions[0].intent
            decision.fields = {**decision.fields, **planned_actions[0].fields}

        # Group-title hard policy guard: '(不补网费)' groups must NEVER auto-execute netfee adjustments!
        if "不补网费" in (msg.session_name or "") and any(
            a.intent == "yinxing_netfee_adjust" for a in planned_actions
        ):
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
            decision.reason = "该群标题明确标注「不补网费」，禁止自动补扣网费，已拦截转人工核实！"
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        # Single & cross-action business risk check (e.g. 核销所有券 / 网费清空 / 金额核对不一致 / OCR 误判负金额 -> escalate!)
        risk_err = validate_composite_risk(planned_actions, raw_text=msg.text)
        if risk_err:
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=risk_err,
            )

        # Guard against 7B misclassifying a bare 8-digit UID (e.g. '24811030', '@谭伟@张珂28324174')
        # as yinxing_netfee_adjust or yinxing_member_info when NO action verb or screenshot is present!
        cleaned_msg_text = strip_at_mentions(msg.text)
        if (
            planned_actions
            and msg.image_bytes is None
            and cleaned_msg_text
            and re.fullmatch(r"(?:id|ID|会员)?[\d,，、\s]+", cleaned_msg_text)
        ):
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
            decision.reason = "仅发送了会员ID未说明具体诉求（可能衔接上一条对话），已转人工确认"
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        # Guard against 7B misclassifying tech/product/config questions or bare UIDs (e.g. '@谭伟@张珂28324174')
        # as yinxing_member_info when NO member-lookup verb/keyword is present!
        if (
            len(planned_actions) == 1
            and planned_actions[0].intent == "yinxing_member_info"
            and not _MEMBER_LOOKUP_HINT_RE.search(cleaned_msg_text)
        ):
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
            decision.reason = (
                "仅发送了会员ID未说明具体诉求，已转人工确认"
                if planned_actions[0].fields.get("uid")
                else "疑似商品配置/支付规则等非会员查询类技术咨询，已转人工处理"
            )
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        # Guard against 7B misclassifying store-setting requests (e.g. '别的店我也只开了这个就可以，帮我设置一下')
        # as yinxing_update_level when neither UID, target_level, nor any level/member keyword is present!
        if (
            len(planned_actions) == 1
            and planned_actions[0].intent == "yinxing_update_level"
            and not planned_actions[0].fields.get("uid")
            and not planned_actions[0].fields.get("target_level")
            and not _LEVEL_CHANGE_HINT_RE.search(cleaned_msg_text)
        ):
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
            decision.reason = "疑似后台开关/门店设置类技术请求（未涉及会员等级），已转人工处理"
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        # Guard against 7B misclassifying '过期的券全部清除一下' as yinxing_clear_netfee!
        if (
            len(planned_actions) == 1
            and planned_actions[0].intent == "yinxing_clear_netfee"
            and re.search(r"[券卷]", cleaned_msg_text)
            and not re.search(r"(?:网费|本金|本机|赠送|余额)", cleaned_msg_text)
        ):
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
            decision.reason = "消息涉及清理/清除优惠券（非清空网费），已转人工处理"
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        # Guard against 7B misclassifying consultation questions like '已过期的怎么弄' as yinxing_cancel_coupon!
        if (
            len(planned_actions) == 1
            and planned_actions[0].intent == "yinxing_cancel_coupon"
            and not planned_actions[0].fields.get("uid")
            and not planned_actions[0].fields.get("coupon_keyword")
            and _QUESTION_HINT_RE.search(cleaned_msg_text)
        ):
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
            decision.reason = "疑似咨询类问题（未指定会员与券），已转人工解答"
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        # Guard against 7B hallucinating yinxing_netfee_adjust on unrelated/noise messages
        # (e.g. '5667358007现在就两个收不到', '[图片]\n@A玩吧旋转牛马', '丰盛电竞@银座吧台电话...[图片]')!
        if (
            len(planned_actions) == 1
            and planned_actions[0].intent == "yinxing_netfee_adjust"
            and not planned_actions[0].fields.get("uid")
            and not planned_actions[0].fields.get("money")
            and not _NETFEE_HINT_RE.search(cleaned_msg_text)
        ):
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
            decision.reason = "消息不含会员ID、金额及网费操作关键词，疑似非补扣网费咨询，已转人工处理"
            return PipelineOutcome(
                status="need_human",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        # Compute missing required fields across all planned actions (translated to Chinese labels)
        label_map = {
            "uid": "8位会员ID",
            "money": "网费金额",
            "store_keyword": "门店名称",
            "coupon_name": "优惠券名称",
            "coupon_keyword": "优惠券名称/面额",
            "target_level": "目标会员等级",
            "points_delta": "增减积分数",
            "target_points": "目标积分值",
            "quantity": "发放数量",
            "remark": "备注",
            "phone": "手机号",
            "order_no": "订单号",
        }
        flow_by_name = {f.name: f for f in self.settings.action_flows if f.enabled}
        aggregated_missing: list[str] = []
        if len(planned_actions) >= 2:
            for act in planned_actions:
                f_cfg = flow_by_name.get(act.intent)
                if f_cfg is not None:
                    for rf in f_cfg.required_fields:
                        if not act.fields.get(rf.name):
                            aggregated_missing.append(label_map.get(rf.name, rf.label or rf.name))
                if act.intent == "yinxing_points_adjust" and not act.fields.get("points_delta") and not act.fields.get("target_points"):
                    aggregated_missing.append("增减积分数或目标积分")
        elif len(planned_actions) == 1 and planned_actions[0].intent in flow_by_name:
            # Use the flow's real required_fields schema as source of truth so 7B can NEVER
            # leak bogus missing_fields like ["无"] or unrelated fields like "目标会员等级" on member_info!
            act0 = planned_actions[0]
            f_cfg = flow_by_name[act0.intent]
            for rf in f_cfg.required_fields:
                if not act0.fields.get(rf.name):
                    aggregated_missing.append(label_map.get(rf.name, rf.label or rf.name))
            if act0.intent == "yinxing_points_adjust" and not act0.fields.get("points_delta") and not act0.fields.get("target_points"):
                aggregated_missing.append("增减积分数或目标积分")
        else:
            for mf in decision.missing_fields:
                mf_clean = mf.strip()
                if mf_clean and mf_clean.lower() not in _INVALID_MISSING_TOKENS:
                    aggregated_missing.append(label_map.get(mf_clean, mf_clean))

        aggregated_missing = list(dict.fromkeys(aggregated_missing))
        if aggregated_missing:
            decision.missing_fields = aggregated_missing
            reply = self._render_template(
                "missing_fields",
                missing_fields_text="、".join(aggregated_missing),
            )
            return PipelineOutcome(
                status="ready_to_reply",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                reply_text=reply,
                provider_used=provider_used,
                reason="缺少必填字段，向客户追问补充",
            )

        # Execute registered Web action(s): single OR composite sequential pipeline
        if len(planned_actions) >= 2:
            return self._execute_composite_actions(
                msg=msg,
                decision=decision,
                planned_actions=planned_actions,
                available_actions=available_actions,
                provider_used=provider_used,
            )

        action_result: ActionResult | None = None
        if decision.intent:
            if not self.action_executor.has_action(decision.intent):
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    provider_used=provider_used,
                    reason=f"未注册的动作 intent={decision.intent}，转人工",
                )

            action_result = self._run_single_action(
                action_name=decision.intent,
                fields=decision.fields,
                session_name=msg.session_name,
                available_actions=available_actions,
            )
            if action_result.login_expired:
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    action_result=action_result,
                    action_results=[action_result],
                    provider_used=provider_used,
                    reason="Web 工具登录态已失效，请人工重新登录",
                )
            if not action_result.success:
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    action_result=action_result,
                    action_results=[action_result],
                    provider_used=provider_used,
                    reason=f"Web 动作执行失败: {action_result.error or action_result.summary}",
                )

            # In shadow_skip_web_browser simulation, emit shadow draft reply directly;
            # in real browser dry_run_writes mode, pause before final submit & escalate to human.
            if action_result.dry_run and not action_result.data.get("_shadow_simulated"):
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    action_result=action_result,
                    action_results=[action_result],
                    provider_used=provider_used,
                    reason=f"高风险写操作已执行到提交前一步（dry_run_writes=true），待人工确认: {action_result.summary}",
                )

            reply = self._render_action_reply(decision, action_result)
            return PipelineOutcome(
                status="ready_to_reply",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                action_result=action_result,
                action_results=[action_result],
                reply_text=reply,
                provider_used=provider_used,
                reason=(
                    "影子试跑推演完成（未触发银杏后台操作，仅记录拟回复）"
                    if action_result.data.get("_shadow_simulated")
                    else "Web 动作执行成功并生成回复"
                ),
            )

        # Actionable message that doesn't require Web action (direct answer)
        if decision.suggested_reply:
            return PipelineOutcome(
                status="ready_to_reply",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                reply_text=decision.suggested_reply,
                provider_used=provider_used,
                reason="直接业务回复",
            )

        return PipelineOutcome(
            status="need_human",
            msg_hash=msg.msg_hash,
            session_name=msg.session_name,
            decision=decision,
            provider_used=provider_used,
            reason="可处理消息但无对应动作和建议回复，转人工",
        )

    def _run_single_action(
        self,
        *,
        action_name: str,
        fields: dict[str, Any],
        session_name: str,
        available_actions: list[dict[str, Any]],
    ) -> ActionResult:
        """Execute one registered action, or purely simulate it when shadow_skip_web_browser is ON."""
        spec_meta = next((s for s in available_actions if s.get("name") == action_name), None)
        flow_cfg = next((f for f in self.settings.action_flows if f.enabled and f.name == action_name), None)
        needs_browser = bool(
            spec_meta["requires_browser"]
            if (spec_meta is not None and "requires_browser" in spec_meta)
            else (flow_cfg is not None and flow_cfg.requires_browser)
        )
        if (
            self.settings.app.shadow_mode
            and self.settings.web_actions.shadow_skip_web_browser
            and needs_browser
        ):
            from src.web_actions.flow_runner import simulate_flow_plan

            sim_fields = dict(fields)
            sim_fields.setdefault("op_result", "影子试跑推演（未实际操作银杏后台）")
            if flow_cfg is not None:
                plan = simulate_flow_plan(
                    flow_cfg,
                    sim_fields,
                    base_url=self.settings.web_actions.base_url,
                )
                sim_summary = f"[影子推演·未操作银杏后台] {plan['preview_summary']}"
            else:
                plan = None
                sim_summary = f"[影子推演·未操作银杏后台] 动作={action_name}"
            return ActionResult(
                success=True,
                action_name=action_name,
                dry_run=True,
                summary=sim_summary,
                data={**sim_fields, "_simulated_plan": plan, "_shadow_simulated": True},
            )

        return self.action_executor.execute(
            action_name,
            fields,
            session_name=session_name,
        )

    def _execute_composite_actions(
        self,
        *,
        msg: IncomingMessage,
        decision: BrainDecision,
        planned_actions: list[PlannedAction],
        available_actions: list[dict[str, Any]],
        provider_used: str | None,
    ) -> PipelineOutcome:
        """Execute a multi-step composite workflow strictly in order with fail-fast gating."""
        for act in planned_actions:
            if not self.action_executor.has_action(act.intent):
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    provider_used=provider_used,
                    reason=f"综合工作流包含未注册动作 intent={act.intent}，已拦截转人工",
                )

        total = len(planned_actions)
        step_results: list[ActionResult] = []
        all_shadow_sim = True

        for idx, act in enumerate(planned_actions, start=1):
            res = self._run_single_action(
                action_name=act.intent,
                fields=act.fields,
                session_name=msg.session_name,
                available_actions=available_actions,
            )
            step_results.append(res)
            if not res.data.get("_shadow_simulated"):
                all_shadow_sim = False

            if res.login_expired:
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    action_result=res,
                    action_results=step_results,
                    provider_used=provider_used,
                    reason=f"综合工作流第 {idx}/{total} 步检测到银杏登录失效，已中止后续步骤",
                )
            if not res.success:
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    action_result=res,
                    action_results=step_results,
                    provider_used=provider_used,
                    reason=f"综合工作流第 {idx}/{total} 步（{act.intent}）失败，已自动中止后续步骤防误操作：{res.error or res.summary}",
                )
            if res.dry_run and not res.data.get("_shadow_simulated"):
                remaining = " → ".join(a.intent for a in planned_actions[idx:])
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    action_result=res,
                    action_results=step_results,
                    provider_used=provider_used,
                    reason=(
                        f"综合工作流第 {idx}/{total} 步（{act.intent}）已停在最终提交前（dry_run_writes=true），"
                        f"后续步骤（{remaining or '无'}）已安全挂起待人工确认：{res.summary}"
                    ),
                )

        numbered_parts = [f"[{i}/{total}] {r.summary}" for i, r in enumerate(step_results, start=1)]
        combined_summary = "；".join(numbered_parts)
        combined_result = ActionResult(
            success=True,
            action_name="+".join(a.intent for a in planned_actions),
            dry_run=all_shadow_sim,
            summary=combined_summary,
            data={
                "sub_results": [r.model_dump() for r in step_results],
                "_simulated_plans": [r.data.get("_simulated_plan") for r in step_results if r.data.get("_simulated_plan")],
                "_shadow_simulated": all_shadow_sim,
            },
        )
        reply = self._render_template("yinxing_composite", summary=combined_summary)
        return PipelineOutcome(
            status="ready_to_reply",
            msg_hash=msg.msg_hash,
            session_name=msg.session_name,
            decision=decision,
            action_result=combined_result,
            action_results=step_results,
            reply_text=reply,
            provider_used=provider_used,
            reason=(
                f"综合工作流（{total} 步）影子试跑推演完成（未触发银杏后台操作，仅记录拟回复）"
                if all_shadow_sim
                else f"综合工作流（{total} 步）全部顺序执行成功并生成回复"
            ),
        )

    def _try_llm_store_tiebreaker(
        self,
        msg: IncomingMessage,
        clues: StoreClues,
    ) -> tuple[CatalogStore | None, str]:
        """Closed-list LLM store disambiguation within the bound chain's active stores."""
        if not self.settings.store_catalog.use_llm_tiebreaker:
            return None, ""
        cat_m = clues.catalog_match or {}
        chain_id = str(cat_m.get("chain_id") or "")
        if not chain_id:
            return None, ""

        chain = next((c for c in self.settings.store_catalog.chains if c.id == chain_id), None)
        if chain is None:
            return None, ""
        from src.brain.store_resolver import is_chain_hq_store, is_deprecated_store_name

        enabled_stores = [st for st in chain.stores if st.enabled]
        non_dep = [st for st in enabled_stores if not is_deprecated_store_name(st.name)]
        pool = non_dep if non_dep else enabled_stores
        # Never allow LLM tiebreaker to lazily default to a Chain HQ stub (e.g. '智盈电竞 57118')
        # when the chain has multiple real branch stores and the sender's branch isn't in the list!
        non_hq = [
            st
            for st in pool
            if not is_chain_hq_store(st.name, server_id=st.server_id, mch_id=st.mch_id, brand=chain.brand)
        ]
        active = non_hq if len(non_hq) >= 2 else pool
        if not active:
            return None, ""

        # Skip offline simulator provider so offline rule mode behaves deterministically
        ready = [p for p in self.llm_router.providers if p.is_ready()[0] and p.name != "offline-simulator"]
        if not ready:
            return None, ""

        import json as _json

        catalog_prompt = _json.dumps(
            [
                {
                    "mch_id": st.mch_id,
                    "server_id": st.server_id,
                    "name": st.name,
                    "city": st.city,
                    "aliases": st.aliases,
                }
                for st in active
            ],
            ensure_ascii=False,
            indent=2,
        )
        try:
            resp = self.llm_router.complete(
                LLMRequest(
                    system_prompt=(
                        "你是银杏门店匹配助手。请根据企微群名、发送人昵称和消息正文，"
                        "从下方【当前连锁门店清单】中严格选出唯一对应的门店 mch_id。\n"
                        "规则：1) 只能返回清单中存在的 mch_id；2) 必须有明确的分店名对应关系，"
                        "严禁仅因群名含连锁品牌就随便选一家店；3) 发送人昵称中的门店不在清单内或无法唯一确定时，mch_id 必须返回 null！\n"
                        f"当前连锁门店清单：\n{catalog_prompt}\n"
                        '只输出 JSON：{"mch_id": "商户ID或null", "confidence": 0.0~1.0, "reason": "简短理由"}'
                    ),
                    user_prompt=_json.dumps(
                        {
                            "session_name": msg.session_name,
                            "sender_name": msg.sender_name,
                            "text": msg.text,
                        },
                        ensure_ascii=False,
                    ),
                    expect_json=True,
                )
            )
        except LLMError as exc:
            logger.warning("LLM store tiebreaker failed: %s", exc)
            return None, str(exc)

        data = resp.parsed_json or {}
        picked_mid = str(data.get("mch_id") or "").strip()
        conf = float(data.get("confidence") or 0.0)
        reason = str(data.get("reason") or "")
        if not picked_mid or conf < self.settings.llm.min_confidence:
            return None, reason

        by_mid = {st.mch_id.strip(): st for st in active}
        if picked_mid in by_mid:
            st = by_mid[picked_mid]
            return st, f"大模型封闭式单选命中 {st.name}({st.mch_id}, conf={conf:.2f})：{reason}"
        return None, f"大模型返回不在清单内的 mch_id={picked_mid}"

    @staticmethod
    def _mask_message(msg: IncomingMessage, masker: PIIMasker) -> IncomingMessage:
        masked_ctx = [
            {**item, "text": masker.mask_text(item.get("text", ""))}
            for item in msg.context_messages
        ]
        return msg.model_copy(
            update={
                "text": masker.mask_text(msg.text),
                "context_messages": masked_ctx,
            }
        )

    def _render_template(self, key: str, **kwargs: Any) -> str:
        tpl = self.settings.replies.get(key) or self.settings.replies.get("default_reply") or "{summary}"
        try:
            return tpl.format(**kwargs)
        except KeyError:
            return str(kwargs.get("summary") or tpl)

    def _render_action_reply(self, decision: BrainDecision, result: ActionResult) -> str:
        # Check visual reply rules first (allows per-intent template or LLM guidance)
        matched_rule = next(
            (r for r in self.settings.reply_rules if r.enabled and r.intent == decision.intent),
            None,
        )
        if matched_rule is not None:
            if matched_rule.reply_mode == "template" and matched_rule.template:
                try:
                    return matched_rule.template.format(summary=result.summary, **result.data)
                except KeyError:
                    return matched_rule.template.replace("{summary}", result.summary)
            if matched_rule.reply_mode == "llm":
                tone = self.settings.reply_global.reply_tone_prompt
                guidance = matched_rule.llm_guidance or ""
                resp = self.llm_router.complete(
                    LLMRequest(
                        system_prompt=f"{tone}\n附加回复要求：{guidance}\n严禁编造任何未出现的数据。",
                        user_prompt=f"动作：{result.action_name}\n结果摘要：{result.summary}\n明细：{result.model_dump_json()}",
                        expect_json=False,
                    )
                )
                return resp.raw_text.strip()

        if decision.intent and decision.intent in self.settings.replies:
            return self._render_template(
                decision.intent,
                summary=result.summary,
                **result.data,
            )
        if result.summary:
            return self._render_template("default_reply", summary=result.summary)
        # Fallback to LLM phrasing strictly grounded in action_result.data
        tone = self.settings.reply_global.reply_tone_prompt
        resp = self.llm_router.complete(
            LLMRequest(
                system_prompt=f"{tone}\n根据工具返回的真实结果，用礼貌简短的中文回复客户，严禁编造任何未出现的数据。",
                user_prompt=f"动作：{result.action_name}\n结果：{result.model_dump_json()}",
                expect_json=False,
            )
        )
        return resp.raw_text.strip()
