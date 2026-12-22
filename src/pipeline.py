"""End-to-end single-threaded autopilot pipeline."""

from __future__ import annotations

import logging
import threading
import time

from src.brain.colleague_duty import is_colleague_done_reply, is_company_colleague
from src.brain.memory import MemoryEngine, extract_store_memory_keywords, normalize_text_template
from src.brain.models import IncomingMessage, PipelineOutcome
from src.brain.providers import LLMRouter
from src.brain.router import BusinessBrain
from src.brain.store_catalog import StoreCatalogMatcher
from src.config import Settings, load_settings
from src.listener.wecom_uia import WeComListener
from src.ops.catalog_sync import maybe_run_scheduled_sync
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
        self.listener = listener or WeComListener(settings, self.store)
        self.brain = BusinessBrain(
            settings,
            self.llm_router,
            self.action_executor,
            memory_engine=self.memory_engine,
            record_memory_hits=record_memory_hits,
            colleague_handled_checker=self.listener.check_colleague_handled_live,
            discovered_colleagues_getter=self.listener.get_discovered_colleagues,
        )
        self.sender = sender or WeComSender(settings, self.listener, self.rate_limiter, self.alerter)
        self._catalog_sync_lock = threading.Lock()
        self._last_catalog_sync_check_mono: float = 0.0
        self._settings_yaml_mtime: float = 0.0
        try:
            s_path = root / "config" / "settings.yaml"
            if s_path.exists():
                self._settings_yaml_mtime = s_path.stat().st_mtime
        except OSError:
            pass

    def _maybe_hot_reload_runtime_flags(self) -> None:
        """Hot-reload 1-click UI switches (brake/shadow/live-web/quote) without restarting the listener."""
        s_path = self.settings.project_root / "config" / "settings.yaml"
        try:
            mtime = s_path.stat().st_mtime
        except OSError:
            return
        if mtime <= self._settings_yaml_mtime:
            return
        self._settings_yaml_mtime = mtime
        try:
            fresh = load_settings(self.settings.project_root)
            self.settings.app.shadow_mode = fresh.app.shadow_mode
            self.settings.web_actions.dry_run_writes = fresh.web_actions.dry_run_writes
            self.settings.web_actions.shadow_skip_web_browser = fresh.web_actions.shadow_skip_web_browser
            self.settings.web_actions.execution_engine = fresh.web_actions.execution_engine
            self.settings.sender.quote_original_message = fresh.sender.quote_original_message
            logger.info(
                "[热更新] 运行开关已同步: shadow_mode=%s engine=%s dry_run_writes=%s shadow_skip_web_browser=%s quote=%s",
                self.settings.app.shadow_mode,
                self.settings.web_actions.execution_engine,
                self.settings.web_actions.dry_run_writes,
                self.settings.web_actions.shadow_skip_web_browser,
                self.settings.sender.quote_original_message,
            )
        except Exception as exc:
            logger.debug("Hot-reload runtime flags skipped: %s", exc)

    def _maybe_trigger_background_catalog_sync(self) -> None:
        """Non-blocking periodic check (every 5 min) that refreshes stores & live online status on schedule."""
        now = time.monotonic()
        if now - self._last_catalog_sync_check_mono < 300.0:
            return
        self._last_catalog_sync_check_mono = now
        if not self.settings.store_catalog.auto_sync_enabled:
            return
        if not self._catalog_sync_lock.acquire(blocking=False):
            return

        def _worker() -> None:
            try:
                res = maybe_run_scheduled_sync(self.settings.project_root)
                if res and res.get("ok"):
                    fresh = load_settings(self.settings.project_root)
                    # Hot-reload in-place so StoreResolver immediately sees newly added stores & online status
                    self.settings.store_catalog.chains[:] = fresh.store_catalog.chains
                    self.settings.store_catalog.auto_sync_enabled = fresh.store_catalog.auto_sync_enabled
                    self.settings.store_catalog.auto_sync_interval_hours = fresh.store_catalog.auto_sync_interval_hours
                    self.settings.store_catalog.auto_bind_new_groups = fresh.store_catalog.auto_bind_new_groups
            except Exception as exc:
                logger.debug("Background scheduled catalog sync error: %s", exc)
            finally:
                self._catalog_sync_lock.release()

        threading.Thread(target=_worker, name="catalog-auto-sync", daemon=True).start()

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

        # If an internal duty colleague (e.g. 重庆玩吧) replied '好了/已补/已发', record & auto-resolve recent pending queue items
        duty_cfg = self.settings.store_aliases.colleague_duty
        if (
            duty_cfg.enabled
            and not msg.msg_hash.startswith("sim_")
            and is_company_colleague(
                msg.sender_name,
                duty_cfg,
                discovered_names=self.listener.get_discovered_colleagues(),
                ignore_sender_patterns=self.settings.store_aliases.ignore_sender_patterns,
            )
            and is_colleague_done_reply(msg.text, duty_cfg)
        ):
            self.listener.debounce.record_colleague_done(msg.session_name, msg.sender_name, msg.text)
            if duty_cfg.auto_resolve_human_queue:
                resolved_n = self.store.auto_resolve_recent_human_queue_by_colleague(
                    session_name=msg.session_name,
                    colleague_name=msg.sender_name,
                    reply_text=msg.text,
                    company_name=duty_cfg.company_name,
                )
                if resolved_n:
                    logger.info(
                        "[值班协同·自动归档] 同事「%s」在「%s」回复「%s」，已自动归档 %d 条待人工/待确认队列",
                        msg.sender_name,
                        msg.session_name,
                        msg.text[:32],
                        resolved_n,
                    )

        # Hydrate persistent 10-minute session context from StateStore so follow-up messages
        # (e.g. '24472574撤销普单8小时包时卷' -> 1 min later '补一张豪华单人包8小时卷', or '[图片]' -> '哥帮忙补一下吧')
        # always see recent same-group / same-sender history even across debounce windows & restarts!
        if not msg.msg_hash.startswith("sim_"):
            recent_ctx = self.store.get_recent_session_context(
                msg.session_name,
                window_seconds=600,
                limit=8,
                exclude_msg_hash=msg.msg_hash,
            )
            if recent_ctx:
                import re as _re

                def _norm_sender(sn: str) -> str:
                    s = _re.sub(r"\s*@(?:微信|企业微信|企微).*$", "", sn or "")
                    return _re.sub(r"[\s()（）【】\[\]\-—_·]+", "", s).lower()

                cur_sender_key = _norm_sender(msg.sender_name)
                merged_ctx: list[dict[str, str]] = []
                seen_pairs: set[tuple[str, str]] = set()
                same_sender_had_img = False
                for item in recent_ctx:
                    pair = (_norm_sender(item.get("sender", "")), (item.get("text") or "").strip())
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    merged_ctx.append(item)
                    if (
                        cur_sender_key
                        and pair[0] == cur_sender_key
                        and (item.get("carrier_type") == "image" or "[图片]" in (item.get("text") or ""))
                    ):
                        same_sender_had_img = True
                for item in msg.context_messages or []:
                    pair = (_norm_sender(item.get("sender", "")), (item.get("text") or "").strip())
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    merged_ctx.append(item)
                if (
                    same_sender_had_img
                    and msg.image_bytes is None
                    and not _re.search(r"(?<!\d)\d{8}(?!\d)", msg.text or "")
                    and not any("[sidebar_recent_image]" in str(x.get("text") or "") for x in merged_ctx)
                ):
                    merged_ctx.append(
                        {
                            "sender": "__system_hint__",
                            "text": "[sidebar_recent_image] 同一发件人近10分钟内曾发送过图片（无打扰被动扫屏未点进会话，未获取图片画面）",
                        }
                    )
                msg = msg.model_copy(update={"context_messages": merged_ctx[-12:]})

        started_mono = time.monotonic()
        outcome = self.brain.process(msg)
        self.store.add_audit_log(
            msg.msg_hash,
            "brain_processed",
            {
                "status": outcome.status,
                "provider_used": outcome.provider_used,
                "decision": outcome.decision.model_dump() if outcome.decision else None,
                "action_result": outcome.action_result.model_dump() if outcome.action_result else None,
                "action_results": [r.model_dump() for r in outcome.action_results] if outcome.action_results else [],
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
            # Final pre-send duty check in active send mode so we NEVER double-reply if a colleague just said '好了'
            if (
                not self.settings.app.shadow_mode
                and not msg.msg_hash.startswith("sim_")
                and duty_cfg.enabled
            ):
                late_hit = self.listener.check_colleague_handled_live(msg.session_name, started_mono)
                if late_hit is not None:
                    c_reason = (
                        f"发送前值班协同拦截：归属「{late_hit.get('company') or duty_cfg.company_name}」"
                        f"同事「{late_hit.get('colleague')}」已回复「{late_hit.get('reply')}」，已取消重复发言"
                    )
                    self.store.update_status(msg.msg_hash, "ignored", intent=intent, confidence=confidence)
                    self.store.add_audit_log(msg.msg_hash, "sender", {"sent": False, "shadow": False, "reason": c_reason})
                    return outcome.model_copy(update={"status": "ignored", "reply_text": None, "reason": c_reason})

            send_res = self.sender.send_reply(
                msg.session_name,
                outcome.reply_text,
                quote_text=msg.text,
                quote_sender=msg.sender_name,
            )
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
                {
                    "sent": send_res.sent,
                    "shadow": send_res.shadow,
                    "quoted": send_res.quoted,
                    "reason": send_res.reason,
                },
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

                self._maybe_hot_reload_runtime_flags()
                self._maybe_trigger_background_catalog_sync()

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
