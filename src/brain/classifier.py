"""Message-type classifier for both direct chats and external groups (no @me required)."""

from __future__ import annotations

import json
import re
from typing import Any

from src.brain.composite import strip_at_mentions
from src.brain.models import (
    BrainDecision,
    CarrierType,
    IncomingMessage,
    MessageCategory,
    PlannedAction,
    SessionType,
)
from src.brain.providers import LLMRequest, LLMRouter
from src.brain.store_resolver import is_ignored_sender
from src.config import GroupPolicyConfig, LLMConfig

PURE_EMOJI_RE = re.compile(r"^(\[[^\[\]]{1,8}\]|\s|[\U00010000-\U0010ffff\u2600-\u27bf])+$")
REFUND_REQUEST_RE = re.compile(
    r"退.{0,4}款"
    r"|退(?:一下|掉)?\s*\d+(?:\.\d+)?\s*(?:元|块)?(?:的)?(?:刚?充值|台球费|房费|押金|包间费|网费充值)"
    r"|(?:刚?充值|台球费|房费|押金|包间费).{0,6}退(?:一下|掉|回)"
    r"|退一下.{0,4}(?:再|并)?(?:废除|消除|作废|取消)",
    re.IGNORECASE,
)


class MessageClassifier:
    """Two-stage classifier:
    1) Fast deterministic carrier-type & trivial-chitchat pre-filter.
    2) LLM semantic message-type & intent classifier (external groups do NOT require @me).
    """

    def __init__(
        self,
        llm_router: LLMRouter,
        llm_config: LLMConfig,
        group_policy: GroupPolicyConfig,
        ignore_sender_patterns: list[str] | None = None,
    ) -> None:
        self.llm_router = llm_router
        self.llm_config = llm_config
        self.group_policy = group_policy
        self.ignore_sender_patterns = ignore_sender_patterns or []
        phrases = sorted(
            {p.strip() for p in group_policy.ignore_short_phrases if p.strip()},
            key=len,
            reverse=True,
        )
        self._ignore_phrase_re = (
            re.compile(r"^(?:" + "|".join(re.escape(p) for p in phrases) + r")+$", re.IGNORECASE)
            if phrases
            else None
        )

    def prefilter(self, msg: IncomingMessage) -> BrainDecision | None:
        """Return an immediate decision if the message does not need an LLM call."""
        carrier = msg.carrier_type.value
        text = (msg.text or "").strip()

        # 0. Ignore internal colleagues and existing group bots (e.g. TM玩吧-xxx, A玩吧旋转牛马, 许太仁)
        if is_ignored_sender(msg.sender_name, self.ignore_sender_patterns):
            return BrainDecision(
                message_category=MessageCategory.IGNORE,
                confidence=1.0,
                reason=f"忽略同事/机器人发送人: {msg.sender_name}",
            )
        # Also catch colon-dropped colleague/bot previews when OCR missed ':' in session_list
        if text and (
            re.search(r"工作人员\[[^\]]{2,18}\]\s*刚刚给会员", text)
            or "A玩吧旋转牛马" in text
            and not re.search(r"\d{8}\s*(?:补|扣|核销|作废|撤销|改|发)", text)
        ):
            return BrainDecision(
                message_category=MessageCategory.IGNORE,
                confidence=1.0,
                reason=f"忽略机器人播报消息: {text[:28]}",
            )
        if msg.sender_name == "群成员" and text and len(text) <= 24:
            if re.match(r"^(?:许太仁|TM\s*玩吧[-—_\s]|A玩吧|李建文|李博文|李浩翔)\s*(?:好了\d*|收到|已补|已发|已处理|作废了|补了|退了)?$", text):
                return BrainDecision(
                    message_category=MessageCategory.IGNORE,
                    confidence=1.0,
                    reason=f"忽略同事简短回复预览: {text}",
                )

        # 1. Carrier types configured to ignore (system notices, pure emoji, recalls)
        if carrier in self.group_policy.ignore_carrier_types:
            return BrainDecision(
                message_category=MessageCategory.IGNORE,
                confidence=1.0,
                reason=f"忽略载体类型: {carrier}",
            )

        # 2. Carrier types configured to escalate directly to human (e.g. voice)
        if carrier in self.group_policy.human_carrier_types:
            return BrainDecision(
                message_category=MessageCategory.NEED_HUMAN,
                confidence=1.0,
                need_human=True,
                reason=f"消息类型为 {carrier}，转人工处理",
            )

        # 3. Empty text without image attachment
        if not text and msg.image_bytes is None:
            return BrainDecision(
                message_category=MessageCategory.IGNORE,
                confidence=1.0,
                reason="空消息且无图片",
            )

        # 4. Sensitive keywords & refund phrasing always escalate immediately
        for kw in self.llm_config.sensitive_keywords:
            if kw and kw in text:
                return BrainDecision(
                    message_category=MessageCategory.NEED_HUMAN,
                    confidence=1.0,
                    need_human=True,
                    reason=f"命中敏感词: {kw}",
                )
        if text and REFUND_REQUEST_RE.search(text):
            return BrainDecision(
                message_category=MessageCategory.NEED_HUMAN,
                confidence=1.0,
                need_human=True,
                reason="涉及充值/订单退款，需走银杏「退单」或人工退款核实",
            )

        # 5. Pure emoji or trivial acknowledgment in external groups (saves LLM quota)
        if msg.session_type == SessionType.GROUP and msg.image_bytes is None:
            if PURE_EMOJI_RE.match(text):
                return BrainDecision(
                    message_category=MessageCategory.IGNORE,
                    confidence=0.99,
                    reason="外部群纯表情消息，静默忽略",
                )
            extra_trivial = {
                "1", "2", "666", "改了", "好了", "已改", "已补", "已发", "已处理",
                "可以了", "行", "好的谢谢", "谢谢了", "辛苦", "嗯好", "好滴", "打错了",
            }
            lines = [strip_at_mentions(ln).strip() for ln in text.splitlines() if ln.strip()]
            if lines:
                all_trivial = True
                for ln in lines:
                    if not ln or PURE_EMOJI_RE.match(ln):
                        continue
                    norm_ln = re.sub(r"[!！。.,，~～?？\s]+", "", ln)
                    if not norm_ln:
                        continue
                    is_cfg_ignore = (
                        len(norm_ln) <= 12
                        and self._ignore_phrase_re is not None
                        and bool(self._ignore_phrase_re.fullmatch(norm_ln))
                    )
                    if not (is_cfg_ignore or norm_ln.lower() in extra_trivial):
                        all_trivial = False
                        break
                if all_trivial:
                    return BrainDecision(
                        message_category=MessageCategory.IGNORE,
                        confidence=0.98,
                        reason=f"外部群简短寒暄/确认词: {text[:24]}",
                    )
            # Also ignore pure sender-name echo previews (e.g. '乌市小炸电竞' or '[图片]\n乌市小炸电竞')
            sender_clean = re.sub(r"\s+", "", msg.sender_name or "").lower()
            non_img_lines = [
                re.sub(r"\s+", "", strip_at_mentions(ln)).lower()
                for ln in text.splitlines()
                if ln.strip() and ln.strip() != "[图片]"
            ]
            if sender_clean and sender_clean != "群成员" and non_img_lines and all(ln == sender_clean for ln in non_img_lines):
                return BrainDecision(
                    message_category=MessageCategory.IGNORE,
                    confidence=0.99,
                    reason=f"外部群纯昵称回显预览，静默忽略: {msg.sender_name}",
                )

        return None

    def classify(
        self,
        msg: IncomingMessage,
        *,
        available_actions: list[dict[str, Any]],
        customer_profile: dict[str, Any] | None = None,
        reply_rules: list[dict[str, Any]] | None = None,
        memory_hints: list[dict[str, Any]] | None = None,
    ) -> tuple[BrainDecision, str | None]:
        """Classify message type & extract business intent/fields."""
        fast = self.prefilter(msg)
        if fast is not None:
            return fast, "prefilter"

        system_prompt = self._build_system_prompt(
            available_actions,
            reply_rules or [],
            memory_hints or [],
        )
        user_prompt = self._build_user_prompt(msg, customer_profile or {})

        resp = self.llm_router.complete(
            LLMRequest(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                expect_json=True,
                image_bytes=msg.image_bytes,
                image_mime_type=msg.image_mime_type,
            )
        )
        raw_parsed = dict(resp.parsed_json or {})
        if isinstance(raw_parsed.get("actions"), list):
            clean_acts = []
            for item in raw_parsed["actions"]:
                if isinstance(item, dict) and item.get("intent"):
                    clean_acts.append(
                        {
                            "intent": str(item["intent"]).strip(),
                            "fields": item.get("fields") if isinstance(item.get("fields"), dict) else {},
                            "missing_fields": item.get("missing_fields")
                            if isinstance(item.get("missing_fields"), list)
                            else [],
                            "note": str(item.get("note") or ""),
                        }
                    )
            raw_parsed["actions"] = clean_acts
        decision = BrainDecision.model_validate(raw_parsed)

        # Enforce safety guardrails
        if decision.need_human or decision.message_category == MessageCategory.NEED_HUMAN:
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
        elif (
            decision.message_category == MessageCategory.ACTIONABLE
            and decision.confidence < self.llm_config.min_confidence
        ):
            decision.message_category = MessageCategory.NEED_HUMAN
            decision.need_human = True
            decision.reason = (
                f"置信度过低 ({decision.confidence:.2f} < {self.llm_config.min_confidence:.2f}): "
                f"{decision.reason}"
            )

        return decision, resp.provider_name

    @staticmethod
    def _build_system_prompt(
        available_actions: list[dict[str, Any]],
        reply_rules: list[dict[str, Any]] | None = None,
        memory_hints: list[dict[str, Any]] | None = None,
    ) -> str:
        actions_json = json.dumps(available_actions, ensure_ascii=False, indent=2)
        rules_section = ""
        if reply_rules:
            rules_json = json.dumps(reply_rules, ensure_ascii=False, indent=2)
            rules_section = f"\n已配置的业务回复规则提示（结合以下触发场景辅助匹配 intent）：\n{rules_json}\n"
        memory_section = ""
        if memory_hints:
            mem_json = json.dumps(memory_hints, ensure_ascii=False, indent=2)
            memory_section = (
                "\n历史人工纠偏记忆参考（以下为人工曾确认过的同人或相似案例，可作为分类、意图与门店判断的强参考；"
                "但必须从本次新消息中重新提取动态的会员ID/金额/券名等参数，切勿照抄旧值）：\n"
                f"{mem_json}\n"
            )
        return (
            "你是一个企业微信客户业务路由大脑，负责对外部客户单聊与外部客户群消息进行“消息类型识别 + 意图与字段提取”。\n"
            "特别注意：\n"
            "1) 外部客户群不要求客户 @我，你需要根据消息内容本身判断它是不是需要我们处理的业务消息。\n"
            "2) 门店信息（store_keyword）可能来自三处，优先级为：正文显式店名（如“改一下临时会员螠蛇店”） > 发送人昵称 sender_name（如“BE电竞（南岭汇佳店）客服 @微信”“岭悦荟店 陈灵儿”） > 群标题 session_name（连锁群含品牌/城市如“【VIP】【深圳BE电竞】售后群”；单店群无昵称备注时，群标题去掉【VIP】/[银杏Plus]等标签后的主体就是店名，如“【VIP】[银杏Plus]双子星电竞” -> “双子星电竞”）。\n"
            "3) 如果客户一次提供多个 8 位会员ID（如“25688959，25688962，25688961各补17电脑重启”），请将所有会员ID用英文逗号拼接到 fields.uid 中；uid 严格只允许填 8 位数字，绝对不要把 @同事名字（如 @许太仁）或中文姓名放进 uid！如果客户发了会员信息截图并说“出红奖励20”，请从图片中读取 8 位会员编号填入 fields.uid，并将 money 设为 \"20\"、remark 设为 \"出红奖励\"。\n"
            "4) 【综合多动作与实战纠偏铁律】（根据真实门店案例总结，务必严格遵守）：\n"
            "   - 一句话含 2 个或 3 个操作（如“26001386核销四张50卷补200”、“补20网费发一张10元饮品券再改黄金会员”、“扣3000积分补200”、“扣掉全部积分补200”、“核销一张4小时券再补发一张6小时券”）：全部写入 actions 数组，扣除/核销排前，补网费/发券/改等级排后；\n"
            "   - 简写「一张50补50」「核销一张20补20」「核销三张50的券补150」「扣3张补150」一律是【先核销券 yinxing_cancel_coupon + 再补网费 yinxing_netfee_adjust】两步复合操作，绝对不是发券！\n"
            "   - 「补10（活动）」「补13.8（黑屏）」「补5（好评）」只要没有出现券/卷/小时/饮品等字样，一律是 yinxing_netfee_adjust（补网费），括号里是 remark 备注，绝对不是发券！\n"
            "   - 「帮忙补6小时」「补2小时」「补三小时」「补通宵」「补夜机」「补早包」「补早鸟」「补早机」均属于发放时长/时段优惠券 yinxing_issue_coupon（如 coupon_name=\"6小时券\" / \"通宵券\" / \"早鸟券\"），绝对不能当成补网费！\n"
            "   - 换券类简写如「核销「20」补5小时」「核销20补五小时」「核销一张20补通宵」属于【先核销券 yinxing_cancel_coupon(coupon_keyword=\"20\", quantity=\"1\") + 再发券 yinxing_issue_coupon(coupon_name=\"5小时券\", quantity=\"1\")】两步复合操作，不要把 5小时 当成 5元网费！\n"
            "   - 「核销所有券补250」或原文疑似 OCR 错字分不清补还是扣（如“夜9元网费”）时，必须设为 message_category='need_human', need_human=true 转人工，绝不能瞎猜负数扣费！\n"
            "   - 「25494829撤销130」（无券/卷/张字样）表示撤销/扣除 130 元网费 yinxing_netfee_adjust(money=\"-130\")；只有带「券/卷/张」如「撤销卡里10元进群券」才是作废券 yinxing_cancel_coupon！\n"
            "   - 「网费清空 / 清空网费 / 清零网费 / 本金和赠送一起清空」使用 yinxing_clear_netfee（clear_scope=\"all\"，自动先查当前本金和赠送，再依次执行「清除本金」+「扣除全部赠送」；仅清本金填 clear_scope=\"principal\"，仅扣全部赠送填 clear_scope=\"gift\"），绝对不要用 yinxing_netfee_adjust 瞎猜 money=\"-1\"！\n"
            "   - yinxing_member_info 仅在客户明确要求查询会员余额/等级/积分时使用！商品配置、本金买不了自制饮品、不能寄存、拍照打卡、开关没开、帮我设置一下后台开关、系统报错、怎么购买等后台设置/技术咨询绝对不要强行归为 yinxing_member_info 或 yinxing_update_level，应判为 need_human 或 ignore！\n"
            "   - 中文数字张数与金额转阿拉伯数字（“四张”->\"4”，“两张”->\"2”，“3k积分”->\"-3000”，“补两百”->\"200”），错别字“卷”等价于“券”；扣积分用 yinxing_points_adjust（扣固定数填 points_delta 负数如 \"-3000\"，扣掉全部积分填 target_points=\"0\"）；missing_fields 无缺失时严格填 []，绝不要填 [\"无\"]！\n"
            "5) 分类定义：\n"
            "- message_category = 'actionable'：客户在询问业务、查询信息、补扣网费、发券、作废/核销券、补扣积分、改等级或它们的组合请求。\n"
            "- message_category = 'ignore'：外部群里无关的闲聊、同事通知、机器人播报、礼貌寒暄（如“好的谢谢”“收到”）、表情包等不需要我们插话的消息。\n"
            "- message_category = 'need_human'：复杂异常、情绪激动、投诉退款、超出可执行动作范围、或你无法确定是否该由我们回复。\n\n"
            f"当前已注册的可执行 Web 动作列表（只能从这里选择 intent，禁止编造不存在的动作）：\n{actions_json}\n"
            f"{rules_section}{memory_section}\n"
            "请严格只输出一个 JSON 对象，字段如下：\n"
            "{\n"
            '  "message_category": "actionable" | "ignore" | "need_human",\n'
            '  "intent": "单动作填对应动作名；多动作填第一个动作名或 null",\n'
            '  "confidence": 0.0 到 1.0 的浮点数,\n'
            '  "fields": {"单动作时的字段名": "提取值"},\n'
            '  "actions": [{"intent": "动作名", "fields": {"字段名": "提取值"}}],\n'
            '  "missing_fields": ["如果缺少必需字段，列出缺失字段中文名"],\n'
            '  "need_human": true | false,\n'
            '  "reason": "简短中文判断理由",\n'
            '  "suggested_reply": "仅在无需调用动作但需要直接简短答复时给出，否则为 null"\n'
            "}\n"
        )

    @staticmethod
    def _build_user_prompt(msg: IncomingMessage, profile: dict[str, Any]) -> str:
        clean_text = strip_at_mentions(msg.text) or msg.text
        payload = {
            "session_name": msg.session_name,
            "session_type": msg.session_type.value,
            "sender_name": msg.sender_name,
            "carrier_type": msg.carrier_type.value,
            "is_at_me": msg.is_at_me,
            "msg_time": msg.msg_time,
            "text": clean_text,
            "has_image": msg.image_bytes is not None,
            "recent_context": msg.context_messages[-6:],
            "customer_profile": profile,
        }
        return "请分析以下消息并输出 JSON：\n" + json.dumps(payload, ensure_ascii=False, indent=2)
