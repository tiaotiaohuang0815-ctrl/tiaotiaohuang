"""Business brain orchestrator: PII masking -> classification -> Web action -> reply rendering."""

from __future__ import annotations

import logging
import random
import re
import time
from typing import Any, Callable

from src.brain.classifier import MessageClassifier
from src.brain.composite import (
    merge_llm_with_deterministic_actions,
    sanitize_action_fields,
    strip_at_mentions,
    validate_composite_risk,
)
from src.brain.memory import MemoryEngine, extract_dynamic_fields_for_intent, sort_intents_deduction_first, split_intents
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
from src.ops.catalog_sync import auto_bind_group_from_cache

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
        colleague_handled_checker: Callable[[str, float], dict[str, Any] | None] | None = None,
        discovered_colleagues_getter: Callable[[], list[str]] | None = None,
    ) -> None:
        self.settings = settings
        self.llm_router = llm_router
        self.action_executor = action_executor
        self.memory_engine = memory_engine
        self.record_memory_hits = record_memory_hits
        self.colleague_handled_checker = colleague_handled_checker
        self.discovered_colleagues_getter = discovered_colleagues_getter
        self._quick_phrase_cursors: dict[str, int] = {}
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
            colleague_duty=settings.store_aliases.colleague_duty,
            discovered_colleagues_getter=discovered_colleagues_getter,
        )

    def _check_colleague_handled(self, msg: IncomingMessage, started_mono: float) -> dict[str, Any] | None:
        if self.colleague_handled_checker is None:
            return None
        if not self.settings.store_aliases.colleague_duty.enabled:
            return None
        if (msg.msg_hash or "").startswith("sim_"):
            return None
        try:
            return self.colleague_handled_checker(msg.session_name, started_mono)
        except Exception as exc:
            logger.debug("colleague_handled_checker error: %s", exc)
            return None

    def _hit_memory(self, memory_id: int) -> None:
        if self.memory_engine is not None and self.record_memory_hits and memory_id:
            self.memory_engine.record_hit(memory_id)

    def process(self, msg: IncomingMessage) -> PipelineOutcome:
        started_mono = time.monotonic()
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
            recalled_intents = sort_intents_deduction_first(split_intents(case_hit.resolved_intent))
            recalled_actions: list[PlannedAction] = []
            merged_fields: dict[str, Any] = dict(decision.fields)
            all_missing: list[str] = []

            for sub_intent in recalled_intents:
                sub_extracted = extract_dynamic_fields_for_intent(sub_intent, msg.text)
                sub_fields = {**decision.fields, **sub_extracted}
                merged_fields.update(sub_extracted)
                sub_missing: list[str] = []
                flow_cfg = next(
                    (f for f in self.settings.action_flows if f.enabled and f.name == sub_intent),
                    None,
                )
                if flow_cfg is not None:
                    for rf in flow_cfg.required_fields:
                        if not sub_fields.get(rf.name):
                            lbl = rf.label or rf.name
                            sub_missing.append(lbl)
                            if lbl not in all_missing:
                                all_missing.append(lbl)
                recalled_actions.append(
                    PlannedAction(
                        intent=sub_intent,
                        fields=sub_fields,
                        missing_fields=sub_missing,
                    )
                )

            merged_fields["_memory_hit"] = case_hit.model_dump()
            joined_intent = "+".join(recalled_intents)
            decision = BrainDecision(
                message_category=MessageCategory.ACTIONABLE,
                intent=joined_intent,
                confidence=max(0.88, case_hit.score),
                fields=merged_fields,
                actions=recalled_actions,
                missing_fields=all_missing,
                need_human=False,
                reason=f"命中人工相似案例记忆（{case_hit.matched_by}）→ 意图 {joined_intent}",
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
            # Zero-touch runtime auto-bind: if this whitelisted group has no bound chain yet,
            # auto-discover its stores from `data/yinxing_stores_cache.json` (<5ms) + fast cookie online probe (~0.3s)
            # and immediately re-resolve!
            if (
                clues.catalog_match is None
                and not clues.explicit_mch_id
                and self.settings.store_catalog.auto_bind_new_groups
                and not (msg.msg_hash or "").startswith("sim_")
            ):
                try:
                    new_chain = auto_bind_group_from_cache(self.settings, msg.session_name)
                    if new_chain is not None:
                        clues = self.store_resolver.resolve_clues(
                            session_name=msg.session_name,
                            sender_name=msg.sender_name,
                            text=msg.text,
                            llm_store_keyword=llm_kw_hint,
                        )
                except Exception as exc:
                    logger.debug("auto_bind_group_from_cache skipped: %s", exc)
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

        # Single & cross-action business risk check (e.g. 核销所有券 / 网费清空 / OCR 误判负金额 -> escalate!)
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

        # Guard against 7B misclassifying a bare 8-digit UID (e.g. '24811030', '17号ID28755304', '@谭伟@张珂28324174')
        # as yinxing_netfee_adjust or yinxing_member_info when NO action verb or screenshot is present!
        cleaned_msg_text = strip_at_mentions(msg.text)
        if (
            planned_actions
            and msg.image_bytes is None
            and cleaned_msg_text
            and re.fullmatch(r"(?:(?:\d{1,3}号机?|\d{1,3}座)\s*)?(?:id|ID|会员)?[\d,，、\s]+", cleaned_msg_text)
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

        # Guard against 7B fabricating yinxing_issue_coupon on a truncated sidebar preview
        # (e.g. '28486338麻烦补发无畏契约五..' -> coupon_name='无畏契约五' with NO voucher/duration/drink keyword)!
        if (
            len(planned_actions) == 1
            and planned_actions[0].intent == "yinxing_issue_coupon"
            and (msg.text or "").rstrip().endswith(("..", "…"))
            and not re.search(
                r"[券卷]|小时|通宵|包夜|夜机|早包|早鸟|早机|包早|包天|饮品|饮料|奶茶|咖啡|水吧|\d+\s*(?:得|送|代|满|抵)\s*\d+",
                cleaned_msg_text,
            )
        ):
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
            decision.reason = (
                f"左侧会话列表预览已截断消息尾部（疑似游戏奖励或未完整显示的请求：{msg.text[:32]}），"
                "已拦截防止误按截断片段搜券，转人工确认"
            )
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

        # Deterministic same-sender context fusion (recovers UID / recent-image / prior-request context
        # when a customer sends two messages 30-180s apart, e.g.:
        #   Msg 1: '24472574撤销普单8小时包时卷'  ->  Msg 2: '补一张豪华单人包8小时卷' (inherits uid=24472574!)
        #   Msg 1: '[图片]' + '补一张三包5小时的' ->  Msg 2: '哥帮忙补一下吧' (escalates for image/context instead of guessing netfee!))
        if planned_actions and msg.context_messages:
            ctx_uid, ctx_same_msgs, ctx_has_img = self._inspect_same_sender_context(msg)
            if ctx_uid:
                backfilled = False
                new_acts: list[PlannedAction] = []
                for act in planned_actions:
                    if act.intent.startswith("yinxing_") and not act.fields.get("uid"):
                        af = dict(act.fields)
                        af["uid"] = ctx_uid
                        af["_uid_from_context"] = True
                        new_acts.append(
                            act.model_copy(
                                update={
                                    "fields": af,
                                    "missing_fields": [
                                        mf for mf in act.missing_fields if "会员" not in mf and "uid" not in mf.lower()
                                    ],
                                }
                            )
                        )
                        backfilled = True
                    else:
                        new_acts.append(act)
                if backfilled:
                    planned_actions = new_acts
                    decision.actions = planned_actions
                    if not decision.fields.get("uid"):
                        decision.fields["uid"] = ctx_uid
                    decision.fields["_uid_from_context"] = True
                    decision.missing_fields = [
                        mf for mf in decision.missing_fields if "会员" not in mf and "uid" not in mf.lower()
                    ]
                    if f"上下文补全会员ID {ctx_uid}" not in (decision.reason or ""):
                        decision.reason = f"{decision.reason}（已结合同发件人上下文补全会员ID {ctx_uid}）".strip()

            # Guard for vague urging follow-ups ('哥帮忙补一下吧', '帮补一下') with NO UID/amount/coupon in current text
            # when the same sender recently sent an image or specific prior request -> escalate cleanly instead of guessing!
            cur_stripped = strip_at_mentions(msg.text or "")
            is_vague_followup = (
                not re.search(r"(?<!\d)\d{8}(?!\d)", cur_stripped)
                and not re.search(r"\d+(?:\.\d+)?\s*(?:元|块|网费|小时|张|积分)|通宵|夜机|早包|早鸟|早机|[券卷]", cur_stripped)
                and bool(re.search(r"(?:帮?忙?补一下|帮?忙?处理|帮?忙?弄一下|帮?忙?改一下|帮?忙?发一下|帮?忙?清一下|催一下)", cur_stripped))
            )
            if is_vague_followup and (ctx_has_img or ctx_same_msgs):
                prior_snippets = " / ".join(m[:28] for m in ctx_same_msgs[-2:])
                decision.message_category = MessageCategory.NEED_HUMAN
                decision.need_human = True
                decision.reason = (
                    f"检测到上下文催促跟进消息「{cur_stripped[:20]}」，结合同发件人前文"
                    f"（{prior_snippets or '含未展开图片'}），需核对前文/原图后处理，已转人工避免误追问"
                )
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
            "deduct_keyword": "抵扣券关键词",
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
            # Guard 1: customer sent a screenshot/long phone image whose thumbnail in WeCom chat pane is too tiny
            # for Vision to read the 8-digit UID clearly -> NEVER ask customer for UID they already sent!
            if "8位会员ID" in aggregated_missing and decision.fields.get("_has_unreadable_image"):
                decision.message_category = MessageCategory.NEED_HUMAN
                decision.need_human = True
                decision.reason = (
                    "客户已发送图片/手机长截图，但聊天窗口缩略图文字过小/模糊无法直接看清8位会员ID，"
                    "已拦截转人工点开原图确认（不会错误向客户追问会员ID）"
                )
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    provider_used=provider_used,
                    reason=decision.reason,
                )
            # Guard 2: if customer recently sent an image (e.g. member barcode photo) while passive shadow scan
            # only saw the 1-line sidebar text preview without clicking into the chat, do NOT naively reply
            # asking the customer for the 8-digit UID they already sent!
            has_unopened_sidebar_image = (
                msg.image_bytes is None
                and "8位会员ID" in aggregated_missing
                and (
                    "[图片]" in (msg.text or "")
                    or any(
                        "[sidebar_recent_image]" in str(cm.get("text") or "")
                        for cm in (msg.context_messages or [])
                    )
                )
            )
            if has_unopened_sidebar_image:
                decision.message_category = MessageCategory.NEED_HUMAN
                decision.need_human = True
                decision.reason = (
                    "检测到该发送人刚发送过图片（疑似含8位会员ID条码/截图），当前「无打扰被动影子扫屏」未点击进入会话窗口"
                    "故无法读取原图；点开该群窗口或切换正式自动点进模式后，将由本地视觉模型自动识图读取会员ID"
                )
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    provider_used=provider_used,
                    reason=decision.reason,
                )
            # Guard 3: if passive sidebar preview was cut off mid-command by narrow column width
            # (e.g. '@A玩吧旋转牛马28702185补'), escalate instead of naively asking customer for truncated fields!
            has_truncated_sidebar = any(
                "[sidebar_truncated_preview]" in str(cm.get("text") or "")
                for cm in (msg.context_messages or [])
            )
            if has_truncated_sidebar:
                decision.message_category = MessageCategory.NEED_HUMAN
                decision.need_human = True
                decision.reason = (
                    "左侧会话列表预览宽度有限已截断消息尾部（未显示完整金额或券名），"
                    "已拦截转人工避免误向客户追问（点进该群或正式模式点击进入后即可读取全文）"
                )
                return PipelineOutcome(
                    status="need_human",
                    msg_hash=msg.msg_hash,
                    session_name=msg.session_name,
                    decision=decision,
                    provider_used=provider_used,
                    reason=decision.reason,
                )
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

        # Final multi-staff duty check right BEFORE touching Yinxing Web (catches colleagues who replied '好了'
        # during the 8-14s local LLM inference window!)
        colleague_hit = self._check_colleague_handled(msg, started_mono)
        if colleague_hit is not None:
            c_company = colleague_hit.get("company") or self.settings.store_aliases.colleague_duty.company_name or "重庆玩吧"
            c_name = colleague_hit.get("colleague") or "同事"
            c_reply = colleague_hit.get("reply") or "好了"
            decision.message_category = MessageCategory.IGNORE
            decision.need_human = False
            decision.reason = f"值班协同自动中止：归属「{c_company}」同事「{c_name}」已回复「{c_reply}」，无需重复处理"
            return PipelineOutcome(
                status="ignored",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                decision=decision,
                provider_used=provider_used,
                reason=decision.reason,
            )

        # Execute registered Web action(s): single OR composite sequential pipeline
        if len(planned_actions) >= 2:
            return self._execute_composite_actions(
                msg=msg,
                decision=decision,
                planned_actions=planned_actions,
                available_actions=available_actions,
                provider_used=provider_used,
                started_mono=started_mono,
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
        started_mono: float | None = None,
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
        check_since = started_mono if started_mono is not None else time.monotonic()

        for idx, act in enumerate(planned_actions, start=1):
            if idx == 1:
                c_hit = self._check_colleague_handled(msg, check_since)
                if c_hit is not None:
                    c_company = c_hit.get("company") or self.settings.store_aliases.colleague_duty.company_name or "重庆玩吧"
                    c_name = c_hit.get("colleague") or "同事"
                    c_reply = c_hit.get("reply") or "好了"
                    decision.message_category = MessageCategory.IGNORE
                    decision.need_human = False
                    decision.reason = f"值班协同自动中止：归属「{c_company}」同事「{c_name}」已回复「{c_reply}」，无需重复处理"
                    return PipelineOutcome(
                        status="ignored",
                        msg_hash=msg.msg_hash,
                        session_name=msg.session_name,
                        decision=decision,
                        provider_used=provider_used,
                        reason=decision.reason,
                    )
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
        reply = (
            self._pick_quick_phrase("yinxing_composite", decision.fields, combined_result)
            or self._render_template("yinxing_composite", summary=combined_summary)
        )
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
            # Grounding guard: reject hallucinated tiebreaker picks when the store's distinctive branch name/aliases
            # have ZERO literal or phonetic support in sender_name/text (e.g. 'a电竞娱乐综合体七月' -> '致远网吧-智盈电竞'!).
            if not self._tiebreaker_pick_is_grounded(st, chain_brand=chain.brand, sender_name=msg.sender_name, text=msg.text):
                logger.info(
                    "Rejected ungrounded LLM store tiebreaker pick %s(%s) for sender=%r",
                    st.name,
                    st.mch_id,
                    msg.sender_name,
                )
                return None, f"大模型单选「{st.name}」与发件人/正文无字面或读音关联，已拒绝猜店并转人工"
            return st, f"大模型封闭式单选命中 {st.name}({st.mch_id}, conf={conf:.2f})：{reason}"
        return None, f"大模型返回不在清单内的 mch_id={picked_mid}"

    @staticmethod
    def _tiebreaker_pick_is_grounded(
        store: CatalogStore,
        *,
        chain_brand: str,
        sender_name: str,
        text: str,
    ) -> bool:
        """Verify an LLM tiebreaker store choice actually shares distinctive branch tokens with sender_name or text."""
        from difflib import SequenceMatcher
        from src.brain.store_resolver import extract_short_brand

        hay = re.sub(r"[\s@（）()【】\[\]\-—_·/]+", "", f"{sender_name or ''} {text or ''}").lower()
        if not hay:
            return False
        if store.mch_id and store.mch_id in hay:
            return True

        brand_tokens = {b.lower() for b in (chain_brand, extract_short_brand(chain_brand)) if b and len(b) >= 2}
        generic_noise = ("电竞馆", "电竞", "网咖", "网吧", "连锁", "酒店", "分店", "总店", "店", "馆", "吧")

        def _distinctive_stems(label: str) -> list[str]:
            s = re.sub(r"[\s（）()【】\[\]\-—_·/]+", "", (label or "")).lower()
            for bt in sorted(brand_tokens, key=len, reverse=True):
                s = s.replace(bt, "")
            for gn in generic_noise:
                s = s.replace(gn, "")
            out: list[str] = []
            if len(s) >= 2:
                out.append(s)
            for seg in re.findall(r"[\u4e00-\u9fff]{2,}|[a-z0-9]{2,}", s):
                if seg not in out:
                    out.append(seg)
            return out

        stems: list[str] = _distinctive_stems(store.name)
        for al in store.aliases or []:
            stems.extend(_distinctive_stems(al))
        if not stems:
            return False

        for stem in stems:
            if stem in hay:
                return True
            # Check 2-char bigram overlap (e.g. '华强广场' vs '华强店')
            if len(stem) >= 2:
                for i in range(len(stem) - 1):
                    bg = stem[i : i + 2]
                    if bg in hay:
                        return True
        # Also allow phonetic match (e.g. '吉羊店' vs '吉祥店') via pypinyin if available
        try:
            from pypinyin import lazy_pinyin  # type: ignore

            hay_cn = "".join(re.findall(r"[\u4e00-\u9fff]+", f"{sender_name or ''} {text or ''}"))
            if hay_cn:
                hay_py = "".join(lazy_pinyin(hay_cn))
                for stem in stems:
                    stem_cn = "".join(re.findall(r"[\u4e00-\u9fff]+", stem))
                    if len(stem_cn) >= 2:
                        s_py = "".join(lazy_pinyin(stem_cn))
                        if s_py and s_py in hay_py:
                            return True
                        # Sliding window phonetic ratio for 1-char homophone typos ('jiyang' vs 'jixiang' = 0.769)
                        wlen = len(stem_cn)
                        for j in range(max(0, len(hay_cn) - wlen + 1)):
                            win_cn = hay_cn[j : j + wlen]
                            win_py = "".join(lazy_pinyin(win_cn))
                            if win_py and SequenceMatcher(None, s_py, win_py).ratio() >= 0.72:
                                return True
                            # Also allow 1 shared char + high visual/phonetic proximity on 2-char branch stems ('吉羊' vs '吉祥')
                            if wlen == 2 and (win_cn[0] == stem_cn[0] or win_cn[1] == stem_cn[1]):
                                if SequenceMatcher(None, s_py, win_py).ratio() >= 0.60:
                                    return True
        except Exception:
            pass
        return False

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

    def _pick_quick_phrase(
        self,
        intent: str,
        fields: dict[str, Any],
        result: ActionResult,
    ) -> str | None:
        """Pick and render an operator-editable post-action quick phrase matching the executed intent."""
        if not self.settings.reply_global.use_quick_phrases:
            return None
        groups = [g for g in (self.settings.quick_phrases or []) if g.enabled and g.phrases]
        if not groups:
            return None

        cond = "any"
        if intent == "yinxing_netfee_adjust":
            m_val = str(fields.get("money") or result.data.get("money") or "").strip()
            cond = "negative" if m_val.startswith("-") else "positive"

        flow_cfg = next((f for f in self.settings.action_flows if f.enabled and f.name == intent), None)
        is_read_lookup = intent in ("yinxing_member_info", "echo_lookup") or (
            flow_cfg is not None and flow_cfg.risk_level == "read"
        )
        chosen_group = (
            next((g for g in groups if g.intent == intent and g.condition == cond), None)
            or next((g for g in groups if g.intent == intent and g.condition == "any"), None)
            or next((g for g in groups if g.intent == intent), None)
            or (None if is_read_lookup else next((g for g in groups if g.intent == "default"), None))
        )
        if chosen_group is None:
            return None

        clean_phrases = [p.strip() for p in chosen_group.phrases if p and p.strip()]
        if not clean_phrases:
            return None

        strategy = self.settings.reply_global.quick_phrase_strategy
        if strategy == "random":
            raw_phrase = random.choice(clean_phrases)
        elif strategy == "rotate":
            cur = self._quick_phrase_cursors.get(chosen_group.id, 0)
            raw_phrase = clean_phrases[cur % len(clean_phrases)]
            self._quick_phrase_cursors[chosen_group.id] = cur + 1
        else:
            raw_phrase = clean_phrases[0]

        merged: dict[str, Any] = {**(fields or {}), **(result.data or {})}
        money_s = str(merged.get("money") or "").strip()
        abs_money_s = money_s.lstrip("+-")
        store_name = str(
            merged.get("matched_store_name")
            or merged.get("store_name")
            or merged.get("store_keyword")
            or ""
        ).strip()
        fmt_vars: dict[str, Any] = {
            **merged,
            "summary": result.summary or "",
            "uid": str(merged.get("uid") or "").strip(),
            "money": money_s,
            "abs_money": abs_money_s,
            "coupon_name": str(merged.get("coupon_name") or "").strip(),
            "coupon_keyword": str(merged.get("coupon_keyword") or "").strip(),
            "target_level": str(merged.get("target_level") or "").strip(),
            "store_name": store_name,
            "store_keyword": str(merged.get("store_keyword") or store_name).strip(),
            "quantity": str(merged.get("quantity") or "1").strip(),
            "op_result": str(merged.get("op_result") or "").strip(),
        }

        class _SafeDict(dict):
            def __missing__(self, key: str) -> str:
                return ""

        try:
            rendered = raw_phrase.format_map(_SafeDict(fmt_vars)).strip()
            # Clean empty brackets if an optional placeholder was blank (e.g. '「」' or '（）')
            rendered = re.sub(r"[「（(]\s*[」）)]", "", rendered).strip()
            return rendered or raw_phrase
        except Exception:
            return raw_phrase

    def _render_action_reply(self, decision: BrainDecision, result: ActionResult) -> str:
        # 0) Prefer operator-editable quick reply phrases when enabled (e.g. '好了' / '{uid} 补好了（+{money}元）')
        quick = self._pick_quick_phrase(decision.intent or "", decision.fields, result)
        if quick:
            return quick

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

    def _inspect_same_sender_context(self, msg: IncomingMessage) -> tuple[str, list[str], bool]:
        """Inspect recent same-group context (newest -> oldest) for same-sender UID & image/request clues.

        Stops scanning further back once an internal duty colleague replied a completion phrase ('好了'),
        so we never inherit an old member ID from an already-closed ticket.
        Returns ``(inherited_uid, same_sender_prior_texts, has_recent_image)``.
        """
        from src.brain.colleague_duty import is_colleague_done_reply, is_company_colleague

        def _norm_s(sn: str) -> str:
            s = re.sub(r"\s*@(?:微信|企业微信|企微).*$", "", sn or "")
            return re.sub(r"[\s()（）【】\[\]\-—_·]+", "", s).lower()

        cur_s = _norm_s(msg.sender_name)
        cur_txt = (msg.text or "").strip()
        if not cur_s or cur_s == "群成员":
            return "", [], False

        duty_cfg = self.settings.store_aliases.colleague_duty
        ignore_pats = list(self.settings.store_aliases.ignore_sender_patterns or [])
        discovered = (
            self.discovered_colleagues_getter()
            if callable(self.discovered_colleagues_getter)
            else None
        )

        same_texts_rev: list[str] = []
        found_uids: list[str] = []
        has_img = False

        for cm in reversed(msg.context_messages or []):
            cm_sender = str(cm.get("sender") or "").strip()
            cm_text = str(cm.get("text") or "").strip()
            if not cm_text:
                continue
            if cm_sender == "__system_hint__":
                if "[sidebar_recent_image]" in cm_text:
                    has_img = True
                continue
            # Stop at colleague completion boundary so completed tickets don't bleed into new ones
            if (
                duty_cfg.enabled
                and is_company_colleague(
                    cm_sender,
                    duty_cfg,
                    discovered_names=discovered,
                    ignore_sender_patterns=ignore_pats,
                )
                and is_colleague_done_reply(cm_text, duty_cfg)
            ):
                break
            if _norm_s(cm_sender) != cur_s:
                continue
            if cm_text == cur_txt:
                continue
            if cm.get("carrier_type") == "image" or "[图片]" in cm_text:
                has_img = True
            clean_cm = strip_at_mentions(cm_text).strip()
            if clean_cm and clean_cm not in ("啊", "嗯", "哦", "好的", "谢谢"):
                same_texts_rev.append(clean_cm)
            for u in re.findall(r"(?<!\d)(\d{8})(?!\d)", cm_text):
                if u not in found_uids:
                    found_uids.append(u)

        same_texts_rev.reverse()
        # Inherit the most recent UID from the same sender (only when unambiguous — 1 distinct UID)
        inherited_uid = found_uids[0] if len(found_uids) == 1 else ""
        return inherited_uid, same_texts_rev, has_img
