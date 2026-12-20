"""End-to-end single-threaded autopilot pipeline."""

from __future__ import annotations

import logging
import time

from src.brain.memory import MemoryEngine, extract_store_memory_keywords, normalize_text_template
from src.brain.models import IncomingMessage, PipelineOutcome
from src.brain.providers import LLMRouter
from src.brain.router import BusinessBrain
from src.brain.store_catalog import StoreCatalogMatcher
from src.config import Settings
from src.listener.wecom_uia import WeComListener
from src.ops.runtime import AlertNotifier, RateLimiter, is_paused
from src.sender.wecom_sender import WeComSender
from src.storage.db import StateStore
from src.web_actions.browser import PlaywrightExecutor
from src.web_actions.flow_runner import register_yaml_flows
from src.web_actions.registry import ActionRegistry
from src.web_actions.sample_actions import register_default_actions

logger = logging.getLogger(__name__)


class AutopilotPipeline:
    def __init__(
        self,
        settings: Settings,
        *,
        store: StateStore | None = None,
        llm_router: LLMRouter | None = None,
        registry: ActionRegistry | None = None,
        action_executor: PlaywrightExecutor | None = None,
        listener: WeComListener | None = None,
        sender: WeComSender | None = None,
        alerter: AlertNotifier | None = None,
        memory_engine: MemoryEngine | None = None,
        record_memory_hits: bool = True,
    ) -> None:
        self.settings = settings
        root = settings.project_root
        self.pause_file = root / settings.app.pause_file

        self.store = store or StateStore(root / settings.app.db_path)
        self.memory_engine = memory_engine or MemoryEngine(self.store)
        self.alerter = alerter or AlertNotifier(
            webhook_url=settings.ops.alert_webhook_url,
            alert_log_path=root / settings.app.log_dir / "alerts.jsonl",
        )
        self.rate_limiter = RateLimiter(settings.ops, settings.sender)
        self.llm_router = llm_router or LLMRouter(settings.llm)

        if registry is not None:
            self.registry = registry
        else:
            reg = register_default_actions(ActionRegistry())
            self.registry = register_yaml_flows(reg, settings.action_flows)
        self.action_executor = action_executor or PlaywrightExecutor(settings, self.registry)
        self.brain = BusinessBrain(
            settings,
            self.llm_router,
            self.action_executor,
            memory_engine=self.memory_engine,
            record_memory_hits=record_memory_hits,
        )
        self.listener = listener or WeComListener(settings, self.store)
        self.sender = sender or WeComSender(settings, self.listener, self.rate_limiter, self.alerter)

    def handle_message(self, msg: IncomingMessage) -> PipelineOutcome:
        if not msg.msg_hash:
            msg = msg.model_copy(
                update={
                    "msg_hash": StateStore.compute_message_hash(
                        msg.session_name, msg.sender_name, msg.text, msg.msg_time
                    )
                }
            )

        if self.store.is_processed(msg.msg_hash):
            return PipelineOutcome(
                status="duplicate",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                reason="重复消息已跳过",
            )

        # Skip OCR 1-char jitter duplicates (e.g. '李方竹'/'李方行', '售后群'/'售后群外') within 5 minutes
        if not msg.msg_hash.startswith("sim_") and self.store.has_recent_similar_message(
            msg.session_name, msg.text, window_seconds=300
        ):
            return PipelineOutcome(
                status="duplicate",
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                reason="5分钟内相似重复消息（OCR抖动去重）已跳过",
            )

        self.store.record_message(
            msg_hash=msg.msg_hash,
            session_name=msg.session_name,
            session_type=msg.session_type.value,
            sender_name=msg.sender_name,
            carrier_type=msg.carrier_type.value,
            content_preview=msg.text,
            msg_time=msg.msg_time,
            status="received",
        )
        self.store.add_audit_log(
            msg.msg_hash,
            "received",
            {
                "session_name": msg.session_name,
                "session_type": msg.session_type.value,
                "carrier_type": msg.carrier_type.value,
                "sender_name": msg.sender_name,
            },
        )

        outcome = self.brain.process(msg)
        self.store.add_audit_log(
            msg.msg_hash,
            "brain_processed",
            {
                "status": outcome.status,
                "provider_used": outcome.provider_used,
                "decision": outcome.decision.model_dump() if outcome.decision else None,
                "action_result": outcome.action_result.model_dump() if outcome.action_result else None,
                "reason": outcome.reason,
            },
        )

        intent = outcome.decision.intent if outcome.decision else None
        confidence = outcome.decision.confidence if outcome.decision else None

        if outcome.status == "ignored":
            self.store.update_status(msg.msg_hash, "ignored", intent=intent, confidence=confidence)
            return outcome

        if outcome.status == "need_human":
            self.store.update_status(msg.msg_hash, "need_human", intent=intent, confidence=confidence)
            store_clues_dict = (
                outcome.decision.fields.get("_store_clues")
                if outcome.decision and isinstance(outcome.decision.fields, dict)
                else None
            )
            if not store_clues_dict:
                store_clues_dict = self.brain.store_resolver.resolve_clues(
                    session_name=msg.session_name,
                    sender_name=msg.sender_name,
                    text=msg.text,
                ).model_dump()

            # Build rich candidate store list for one-click human selection in Control Panel
            cand_stores: list[dict] = []
            cat_m = (store_clues_dict or {}).get("catalog_match") or {}
            if cat_m.get("candidates"):
                cand_stores = [
                    {
                        "server_id": str(c.get("server_id") or ""),
                        "mch_id": str(c.get("mch_id") or ""),
                        "name": str(c.get("name") or ""),
                        "city": str(c.get("city") or ""),
                        "is_online": c.get("is_online"),
                        "score": c.get("score"),
                    }
                    for c in cat_m["candidates"][:12]
                ]
            elif self.settings.store_catalog.chains:
                bound = StoreCatalogMatcher(self.settings.store_catalog).find_chain_for_group(msg.session_name)
                if bound is not None:
                    cand_stores = [
                        {
                            "server_id": st.server_id,
                            "mch_id": st.mch_id,
                            "name": st.name,
                            "city": st.city,
                            "is_online": st.is_online,
                        }
                        for st in bound.stores
                        if st.enabled
                    ][:15]

            suggested_kws = extract_store_memory_keywords(
                session_name=msg.session_name,
                sender_name=msg.sender_name,
                text=msg.text,
            )
            self.store.enqueue_human(
                msg_hash=msg.msg_hash,
                session_name=msg.session_name,
                reason=outcome.reason,
                context={
                    "sender_name": msg.sender_name,
                    "text": msg.text,
                    "decision": outcome.decision.model_dump() if outcome.decision else None,
                    "action_result": outcome.action_result.model_dump() if outcome.action_result else None,
                    "store_clues": store_clues_dict,
                    "candidate_stores": cand_stores,
                    "suggested_keywords": suggested_kws,
                    "suggested_template": normalize_text_template(msg.text),
                },
            )
            self.alerter.notify(
                "需人工介入",
                f"会话：`{msg.session_name}`（{msg.session_type.value}）\n原因：{outcome.reason}\n原文：{msg.text[:200]}",
                level="WARN",
            )
            return outcome

        if outcome.status == "ready_to_reply" and outcome.reply_text:
            send_res = self.sender.send_reply(msg.session_name, outcome.reply_text)
            final_status = "shadow_ready" if send_res.shadow else ("sent" if send_res.sent else "failed")
            self.store.update_status(
                msg.msg_hash,
                final_status,
                intent=intent,
                confidence=confidence,
                reply_text=outcome.reply_text,
            )
            self.store.add_audit_log(
                msg.msg_hash,
                "sender",
                {"sent": send_res.sent, "shadow": send_res.shadow, "reason": send_res.reason},
            )
            return outcome.model_copy(update={"status": final_status, "reason": send_res.reason})

        self.store.update_status(msg.msg_hash, "failed", intent=intent, confidence=confidence)
        return outcome.model_copy(update={"status": "failed"})

    def run_forever(self) -> None:
        logger.info(
            "Starting WeCom Autopilot (shadow_mode=%s, providers=%s)",
            self.settings.app.shadow_mode,
            self.llm_router.list_provider_status(),
        )
        try:
            while True:
                self.store.write_heartbeat(
                    "main_loop",
                    status="paused" if is_paused(self.pause_file) else "running",
                    meta={"shadow_mode": self.settings.app.shadow_mode},
                )
                if is_paused(self.pause_file):
                    time.sleep(self.settings.app.poll_interval_seconds)
                    continue

                try:
                    messages = self.listener.poll_once()
                    for msg in messages:
                        try:
                            outcome = self.handle_message(msg)
                            logger.info(
                                "Processed session=%s status=%s provider=%s reason=%s",
                                msg.session_name,
                                outcome.status,
                                outcome.provider_used,
                                outcome.reason,
                            )
                        except Exception as msg_exc:
                            logger.exception("Error handling message in session=%s: %s", msg.session_name, msg_exc)
                except Exception as poll_exc:
                    logger.warning("Transient error during poll_once (will retry next cycle): %s", poll_exc)
                time.sleep(self.settings.app.poll_interval_seconds)
        finally:
            self.action_executor.close()
            self.store.close()
