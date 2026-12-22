"""Message-type classifier for both direct chats and external groups (no @me required)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

from src.brain.colleague_duty import ColleagueDutyConfig, is_company_colleague
from src.brain.composite import extract_composite_actions, strip_at_mentions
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
    r"|(?:刚?充值|充的|台球费|房费|押金|包间费|余额|本金).{0,16}(?:还能退|能退|退了|退一下|退掉|退回)"
    r"|把.{0,14}(?:余额|网费|本金|钱)退(?:了|掉|一下|回)"
    r"|(?:还能|能|可以|可不可以|怎么|咋)退(?:吗|嘛|么|\?|？|$)"
    r"|(?:这个|那个|这笔|那笔|刚才|刚刚|帮我?|麻烦)\s*退一下(?:\s|$|[，,。!！])"
    r"|退一下.{0,4}(?:再|并)?(?:废除|消除|作废|取消)",
    re.IGNORECASE,
)

# Investigative / trace lookup queries (e.g. '查一下这个卷核销到谁的账户了', '帮查下这笔充值到账没')
# MUST escalate directly to human in 0ms — NEVER misclassified as destructive cancel_coupon / netfee_adjust!
INQUIRY_ESCALATE_RE = re.compile(
    r"(?:"
    r"(?:查一下|查下|帮查|帮忙查|帮我查|查询一下|查询下|查询|看一下|看下|帮看|帮我看看).{0,20}"
    r"(?:核销到谁|核销给谁|核销到哪|核销没|核销了没|有没有核销|到谁|谁的账[户号]|谁的号|谁用了|被谁|给谁|用在哪|哪[里个笔张]|记录|明细|账单|流水|怎么扣|为[啥什么]扣|怎么没|为[啥什么]没|到账|原因|情况|一下这个[券卷])"
    r"|(?:核销到谁|核销给谁|被谁核销|谁核销的|充到谁|被谁用了|用到谁|谁领了|谁用的)"
    r"|(?:绑定错微信号?|绑错微信号?|微信绑错|绑错[账卡]号.{0,10}余额)"
    r")",
    re.IGNORECASE,
)

# System group-event notices (join / invite / rename) — always 0ms ignore!
SYSTEM_EVENT_RE = re.compile(
    r"(?:邀请.{0,24}(?:加入了?外部?群聊|入了外部群聊)|通过扫描二维码加入群聊|修改群名为|撤回了一条消息)"
)

# Un-automatable admin/troubleshooting requests WITHOUT 8-digit UID — 0ms escalate instead of burning 18s on local 7B!
ADMIN_TROUBLESHOOT_RE = re.compile(
    r"(?:"
    r"(?:同意一下|通过一下|批准一下|扫码授权|点一下同意|帮我同意)"
    r"|(?:没有提成|加一下提成|改一下提成|提成\d|改一下价格|商品配置|上架商品)"
    r"|(?:(?:券|卷|卡|系统|小程序).{0,6}(?:用不了|不能用|核销不了|扫不了|登不上|打不开))"
    r"|(?:(?:这个|这玩意|这[个张笔])(?:咋弄|怎么弄|咋办|怎么办|咋操作))"
    r")",
    re.IGNORECASE,
)

# Ambiguity / negation / question guards that MUST NOT use 0ms fast-path (always go to LLM or human)
_FAST_PATH_BLOCK_RE = re.compile(
    r"(?:退款|怎么|咋|为什么|为啥|请问|用不了|不能用|核销不了|提成|同意|绑错|不要|别补|别扣|别发|不用补|不用扣|"
    r"所有[券卷]|全部[券卷]|过期|两次|2次|\d+\s*次|小时网费|元/小时|？|\?|[吗呢]$)",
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
        colleague_duty: ColleagueDutyConfig | None = None,
        discovered_colleagues_getter: Any | None = None,
    ) -> None:
        self.llm_router = llm_router
        self.llm_config = llm_config
        self.group_policy = group_policy
        self.ignore_sender_patterns = ignore_sender_patterns or []
        self.colleague_duty = colleague_duty
        self.discovered_colleagues_getter = discovered_colleagues_getter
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

        # 0. Ignore internal colleagues (including 重庆玩吧 roster & live-discovered members) and existing group bots
        discovered_names = (
            self.discovered_colleagues_getter()
            if callable(self.discovered_colleagues_getter)
            else None
        )
        if is_ignored_sender(msg.sender_name, self.ignore_sender_patterns) or (
            self.colleague_duty is not None
            and self.colleague_duty.enabled
            and is_company_colleague(
                msg.sender_name,
                self.colleague_duty,
                discovered_names=discovered_names,
            )
        ):
            company_lbl = (self.colleague_duty.company_name if self.colleague_duty else "") or "内部"
            return BrainDecision(
                message_category=MessageCategory.IGNORE,
                confidence=1.0,
                reason=f"忽略同事/机器人发送人（{company_lbl}）: {msg.sender_name}",
            )
        # Also ignore any message mentioning the rival group robot '@A玩吧旋转牛马' / '@玩吧旋转牛马' (按机器人论处)
        # as well as robot broadcast lines ('工作人员[...] 刚刚给会员...').
        if text and (
            re.search(r"工作人员\[[^\]]{2,18}\]\s*刚刚给会员", text)
            or re.search(r"@?\s*A?\s*玩吧旋转牛马", text, re.IGNORECASE)
        ):
            return BrainDecision(
                message_category=MessageCategory.IGNORE,
                confidence=1.0,
                reason=f"忽略机器人/@玩吧旋转牛马相关消息: {text[:28]}",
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

        # 3. Empty text without image attachment & system group notices
        if not text and msg.image_bytes is None:
            return BrainDecision(
                message_category=MessageCategory.IGNORE,
                confidence=1.0,
                reason="空消息且无图片",
            )
        if text and SYSTEM_EVENT_RE.search(text):
            return BrainDecision(
                message_category=MessageCategory.IGNORE,
                confidence=1.0,
                reason=f"忽略企微系统入群/改名通知: {text[:28]}",
            )

        # 4. Sensitive keywords, refund phrasing, investigative queries, and un-automatable config/troubleshooting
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
        if text and INQUIRY_ESCALATE_RE.search(text):
            return BrainDecision(
                message_category=MessageCategory.NEED_HUMAN,
                confidence=1.0,
                need_human=True,
                reason="查询/核查排查类请求（如查询券核销去向、明细记录等），直接转人工核实",
            )
        if (
            text
            and not re.search(r"(?<!\d)\d{8}(?!\d)", text)
            and ADMIN_TROUBLESHOOT_RE.search(text)
        ):
            return BrainDecision(
                message_category=MessageCategory.NEED_HUMAN,
                confidence=1.0,
                need_human=True,
                reason=f"非自动工单类请求（审批/提成配置/故障排查），0ms 直转人工: {text[:36]}",
            )

        # 5. Pure emoji or trivial acknowledgment in external groups (saves LLM quota & prevents VLM reading stale chat history!)
        # Note: open-chat capture attaches a full chat-pane screenshot even to short text like '好了'/'谢谢',
        # so allow trivial-phrase ignore whenever the message itself is pure text (not an image/card carrier).
        norm_media_text = re.sub(r"[\[【]?图片[\]】]|[\[【]图片[\]】]?", "[图片]", text)
        is_text_without_img_marker = (
            msg.carrier_type != CarrierType.IMAGE
            and "[图片]" not in norm_media_text
            and bool(norm_media_text)
        )
        if msg.session_type == SessionType.GROUP and (msg.image_bytes is None or is_text_without_img_marker):
            if PURE_EMOJI_RE.match(norm_media_text):
                return BrainDecision(
                    message_category=MessageCategory.IGNORE,
                    confidence=0.99,
                    reason="外部群纯表情消息，静默忽略",
                )
            # Ignore pure OCR chat timestamp dividers (e.g. '12/2120:22:43', '2026/12/21 20:22') in 0ms
            if re.fullmatch(r"(?:\d{2,4}[/\-年])?\d{1,2}[/\-月]\d{1,2}日?\s*\d{1,2}:\d{2}(?::\d{2})?", norm_media_text.strip()):
                return BrainDecision(
                    message_category=MessageCategory.IGNORE,
                    confidence=0.99,
                    reason=f"忽略纯时间戳分隔行: {norm_media_text.strip()}",
                )
            extra_trivial = {
                "1", "2", "666", "改了", "好了", "已改", "已补", "已发", "已处理",
                "可以了", "行", "好的谢谢", "谢谢了", "谢了", "谢谢啦", "多谢", "好呢", "好呢谢谢",
                "好的呢", "好的麻烦了", "麻烦了", "辛苦", "辛苦了", "嗯好", "好滴", "打错了",
                "好的好的", "收到谢谢", "拍到就行",
                "对", "对的", "是的", "有啊", "有的", "有人吗", "能吗",
            }
            lines = [strip_at_mentions(ln).strip() for ln in norm_media_text.splitlines() if ln.strip()]
            if lines:
                all_trivial = True
                for ln in lines:
                    if not ln or ln == "[图片]" or PURE_EMOJI_RE.match(ln):
                        continue
                    # Strip inline WeCom emoji tags like '[抱拳]', '[玫瑰]', '[OK]' before trivial-phrase matching
                    ln_no_emoji = re.sub(r"\[[^\[\]]{1,8}\]", "", ln)
                    norm_ln = re.sub(r"[!！。.,，~～?？\s]+", "", ln_no_emoji)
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
                        reason=f"外部群简短寒暄/确认词或纯@提及: {norm_media_text[:24]}",
                    )
            # Also ignore pure sender-name echo previews (e.g. '乌市小炸电竞' or '[图片]\n乌市小炸电竞')
            sender_clean = re.sub(r"\s+", "", msg.sender_name or "").lower()
            non_img_lines = [
                re.sub(r"\s+", "", strip_at_mentions(ln)).lower()
                for ln in norm_media_text.splitlines()
                if ln.strip() and ln.strip() != "[图片]"
            ]
            if sender_clean and sender_clean != "群成员" and non_img_lines and all(ln == sender_clean for ln in non_img_lines):
                return BrainDecision(
                    message_category=MessageCategory.IGNORE,
                    confidence=0.99,
                    reason=f"外部群纯昵称回显预览，静默忽略: {msg.sender_name}",
                )
            # Short context-fragment replies with NO digits, NO action verbs, and NO business keywords
            # (e.g. '矿山路店', '秋和', '捷瑞' answering a colleague's follow-up) -> 0ms need_human (saves 18s GPU!)
            stripped_all = "".join(non_img_lines)
            if (
                msg.image_bytes is None
                and 1 <= len(stripped_all) <= 6
                and not re.search(r"\d", stripped_all)
                and not re.search(
                    r"[补扣核作废发改清解重查退送返换减加消撤升降赠充续券卷钱元块]|"
                    r"小时|通宵|夜机|早包|早机|早鸟|包夜|包时|网费|积分|等级|请客|奖励|会员|余额|本金|单号|订单|手机|故障|重启|断电|黑屏|停车|发票|开票",
                    stripped_all,
                )
            ):
                return BrainDecision(
                    message_category=MessageCategory.NEED_HUMAN,
                    confidence=0.95,
                    need_human=True,
                    reason=f"简短上下文回复片段（无会员ID及独立操作指令），0ms 转人工衔接: {norm_media_text[:24]}",
                )

        return None

    def _extract_info_from_image(self, msg: IncomingMessage) -> tuple[str, str, bool, str, str]:
        """Lightweight focused vision pre-pass (~180 text tokens + image) to combine chat images with text.

        Extracts 8-digit member UID, recharge/order amount, coupon/package name, and short OCR summary
        from barcodes, member cards, or screen photos sent alongside the text bubble.
        Returns ``(uid, image_text, has_image_bubble, money, coupon_or_item)``.
        """
        if not msg.image_bytes:
            return "", "", False, "", ""
        try:
            resp = self.llm_router.complete(
                LLMRequest(
                    system_prompt=(
                        "你是精准的网吧客服图文结合识图助手，擅长从企业微信聊天截图中的会员条形码、二维码下方数字、充值订单、卡券界面或电脑/手机截图中提取关键业务信息。"
                        "严格规则：1) 只能输出图片中真实清晰看清的 8 位会员编号、金额或券名，严禁编造 12345678、00000000、88888888 等占位数字；"
                        "2) 如果能看到该发件人发了图片/截图缩略图，但文字太小看不清 8 位数字，将 uid 设为 null，并将 has_image_bubble 设为 true。"
                        "只输出合法 JSON："
                        '{"uid": "8位数字或null", "money": "图中明确金额数字或null", "coupon_or_item": "图中券名/包时项或null", '
                        '"has_image_bubble": true或false, "image_text": "图片中与业务相关的简短文字"}'
                    ),
                    user_prompt=(
                        f"发件人：{msg.sender_name or '群成员'}\n"
                        f"伴随文字：{(msg.text or '')[:140]}\n"
                        "请仔细查看截图中该发件人气泡及紧邻上方的图片/条形码/充值或券包截图，结合伴随文字提取 8 位会员ID、金额、券名及关键信息。"
                    ),
                    expect_json=True,
                    image_bytes=msg.image_bytes,
                    image_mime_type=msg.image_mime_type,
                )
            )
            parsed = resp.parsed_json if isinstance(resp.parsed_json, dict) else {}
            raw_uid = str(parsed.get("uid") or "").strip()
            m_uid = re.search(r"(?<!\d)(\d{8})(?!\d)", raw_uid)
            uid = m_uid.group(1) if m_uid else ""
            if uid in ("12345678", "00000000", "88888888", "99999999", "11111111"):
                uid = ""
            raw_money = str(parsed.get("money") or "").strip()
            m_mon = re.search(r"-?\d+(?:\.\d+)?", raw_money)
            money = m_mon.group(0) if m_mon else ""
            coupon_or_item = str(parsed.get("coupon_or_item") or "").strip()[:48]
            if coupon_or_item.lower() in ("null", "none", "无"):
                coupon_or_item = ""
            has_img_bubble = bool(parsed.get("has_image_bubble"))
            img_txt = str(parsed.get("image_text") or "").strip()[:160]
            return uid, img_txt, has_img_bubble, money, coupon_or_item
        except Exception as exc:
            logger.warning("Vision pre-pass failed (continuing with text classification): %s", exc)
            return "", "", False, "", ""

    def _try_fast_deterministic_classify(
        self,
        msg: IncomingMessage,
        available_actions: list[dict[str, Any]],
        memory_hints: list[dict[str, Any]] | None = None,
    ) -> BrainDecision | None:
        """0ms deterministic fast-path for 100%-unambiguous structured commands with explicit 8-digit UIDs.

        Bypasses the 15-20s local 7B GPU call on standard orders (e.g. '26001386补20网费',
        '25864052核销两张50券补100', '26001386重置请客') while ALWAYS delegating images,
        ambiguous phrasing, or memory-overridden cases to the LLM.
        """
        if msg.image_bytes is not None:
            return None
        # Only activate when local_reserved LLM is the active primary (or any real LLM router),
        # and skip if human-taught intent/reply memory hints exist so learned overrides take full effect.
        if memory_hints and any(
            h.get("memory_type") in ("intent_case", "reply_case", "ignore_case") for h in memory_hints
        ):
            return None

        raw_text = (msg.text or "").strip()
        if not raw_text or raw_text.rstrip().endswith(("..", "…")):
            return None
        cleaned = strip_at_mentions(raw_text).strip()
        if not cleaned or _FAST_PATH_BLOCK_RE.search(cleaned):
            return None
        if not re.search(r"(?<!\d)\d{8}(?!\d)", cleaned):
            return None
        # Only run fast-path when Yinxing action specs are actually registered (avoids interfering with generic mock tests)
        spec_by_name = {
            str(a.get("name") or ""): a
            for a in available_actions
            if isinstance(a, dict) and str(a.get("name") or "").startswith("yinxing_")
        }
        if not spec_by_name:
            return None

        extracted = extract_composite_actions(raw_text)
        valid_acts = [a for a in extracted if a.intent in spec_by_name and a.intent != "yinxing_member_info"]
        if not valid_acts:
            return None

        # Verify every extracted action has an explicit 8-digit UID and ALL required non-store fields populated
        for act in valid_acts:
            uid_val = str(act.fields.get("uid") or "").strip()
            if not uid_val or not re.search(r"(?<!\d)\d{8}(?!\d)", uid_val):
                return None
            req_fields = spec_by_name[act.intent].get("required_fields") or []
            for rf in req_fields:
                rf_name = rf.get("name") if isinstance(rf, dict) else str(rf)
                if rf_name in ("store_keyword",):
                    continue
                if not str(act.fields.get(rf_name) or "").strip():
                    return None
            if act.intent == "yinxing_points_adjust" and not act.fields.get("points_delta") and not act.fields.get("target_points"):
                return None

        # Anti-partial-extraction guard: ensure no un-extracted secondary business domain is mentioned in text
        intents_set = {a.intent for a in valid_acts}
        if re.search(r"(?:等级|改成|改一下.{0,4}会员|升[到为级]|降[到为级])", cleaned) and "yinxing_update_level" not in intents_set:
            return None
        if "积分" in cleaned and "yinxing_points_adjust" not in intents_set:
            return None
        if "请客" in cleaned and "yinxing_clear_treat" not in intents_set:
            return None
        if "解绑" in cleaned and "yinxing_unbind_member" not in intents_set:
            return None
        if "抵扣" in cleaned and not (intents_set & {"yinxing_clear_deduct_coupons", "yinxing_select_clear_deduct_coupons"}):
            return None
        if (
            re.search(r"[券卷]", cleaned)
            and not (intents_set & {"yinxing_issue_coupon", "yinxing_cancel_coupon", "yinxing_clear_deduct_coupons", "yinxing_select_clear_deduct_coupons"})
            and not re.search(r"(?:用|使用).{0,6}[券卷].{0,6}扣.{0,4}网费", cleaned)
        ):
            return None

        joined_intent = "+".join(a.intent for a in valid_acts)
        merged_fields: dict[str, Any] = {}
        for a in valid_acts:
            for k, v in a.fields.items():
                if v and k not in merged_fields:
                    merged_fields[k] = v

        return BrainDecision(
            message_category=MessageCategory.ACTIONABLE,
            intent=joined_intent,
            confidence=0.95,
            fields=merged_fields,
            actions=valid_acts,
            missing_fields=[],
            need_human=False,
            reason=f"0ms 确定性快通道直达（跳过本地大模型排队）：{' → '.join(a.intent for a in valid_acts)}",
        )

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

        # 0ms Deterministic Fast-Path: bypass slow local 7B GPU when command is 100% unambiguous!
        fast_rule_dec = self._try_fast_deterministic_classify(msg, available_actions, memory_hints=memory_hints)
        if fast_rule_dec is not None:
            return fast_rule_dec, "fast_rule"

        # Two-stage vision pipeline: run a compact focused vision pre-pass whenever an image is attached
        # and either UID is missing OR the text is a short/context follow-up referring to the image!
        vision_uid = ""
        vision_text = ""
        vision_money = ""
        vision_item = ""
        vision_unreadable_img = False
        effective_msg = msg
        raw_t = msg.text or ""
        has_uid8_in_text = bool(re.search(r"(?<!\d)\d{8}(?!\d)", raw_t))
        needs_img_fusion = (
            not has_uid8_in_text
            or msg.carrier_type == CarrierType.IMAGE
            or bool(re.search(r"(?:如图|看图|截图|上面|这个|这张|帮补一下|帮忙补一下|补一下)", raw_t))
            or len(re.sub(r"\s+", "", strip_at_mentions(raw_t))) <= 14
        )
        if msg.image_bytes is not None and needs_img_fusion:
            vision_uid, vision_text, has_img_bubble, vision_money, vision_item = self._extract_info_from_image(msg)
            if not vision_uid and has_img_bubble:
                vision_unreadable_img = True
            additions: list[str] = []
            if vision_uid and vision_uid not in raw_t:
                additions.append(vision_uid)
            img_meta_parts: list[str] = []
            if vision_money:
                img_meta_parts.append(f"图中金额:{vision_money}")
            if vision_item:
                img_meta_parts.append(f"图中券/项:{vision_item}")
            if vision_text and vision_text not in raw_t:
                img_meta_parts.append(vision_text)
            if img_meta_parts:
                additions.append(f"[图片内容:{' | '.join(img_meta_parts)}]")
            if additions:
                effective_msg = msg.model_copy(
                    update={
                        "text": "\n".join(additions + ([raw_t] if raw_t else [])).strip(),
                        "image_bytes": None,
                    }
                )
            else:
                effective_msg = msg.model_copy(update={"image_bytes": None})

        system_prompt = self._build_system_prompt(
            available_actions,
            reply_rules or [],
            memory_hints or [],
        )
        user_prompt = self._build_user_prompt(effective_msg, customer_profile or {})

        resp = self.llm_router.complete(
            LLMRequest(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                expect_json=True,
                image_bytes=effective_msg.image_bytes,
                image_mime_type=effective_msg.image_mime_type,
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
        if vision_uid:
            decision.fields["_vision_uid"] = vision_uid
            if not decision.fields.get("uid"):
                decision.fields["uid"] = vision_uid
            for act in decision.actions:
                if not act.fields.get("uid"):
                    act.fields["uid"] = vision_uid
            decision.missing_fields = [
                mf for mf in decision.missing_fields if "会员" not in mf and "uid" not in mf.lower()
            ]
        elif vision_unreadable_img:
            decision.fields["_has_unreadable_image"] = True
        if vision_money:
            decision.fields["_vision_money"] = vision_money
        if vision_item:
            decision.fields["_vision_item"] = vision_item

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
            "1.5) 【强上下文 + 图文结合规则】：必须结合 `same_sender_recent_context`（同一发件人近 10 分钟前文消息）与 `recent_context` 以及 `[图片内容:...]` 综合判断当前消息！\n"
            "   - 例如：同一发件人前一条刚发了「24472574撤销普单8小时包时卷」，紧接着发「补一张豪华单人包8小时卷」→ 应自动沿用同一发件人的会员ID 24472574，输出 yinxing_issue_coupon(uid=\"24472574\", coupon_name=\"豪华单人包8小时券\")，切勿误报缺失会员ID！\n"
            "   - 例如：同一发件人前一条发了「[图片]」和「补一张三包5小时的」，紧接着催促「哥帮忙补一下吧」→ 结合前文意图是补「三包5小时券」（绝不要瞎猜成补扣网费！），若会员ID在未展开的图片里则转人工核图。\n"
            "   - 当客户图文同发（图片含会员码/金额/订单 + 文字说补网费/发券/改等级）时，把图片提取出的会员ID/金额/券名与当前文字合并输出完整动作！\n"
            "2) 门店信息（store_keyword）可能来自三处，优先级为：正文显式店名（如“改一下临时会员螠蛇店”） > 发送人昵称 sender_name（如“BE电竞（南岭汇佳店）客服 @微信”“岭悦荟店 陈灵儿”） > 群标题 session_name（连锁群含品牌/城市如“【VIP】【深圳BE电竞】售后群”；单店群无昵称备注时，群标题去掉【VIP】/[银杏Plus]等标签后的主体就是店名，如“【VIP】[银杏Plus]双子星电竞” -> “双子星电竞”）。\n"
            "3) 如果客户一次提供多个 8 位会员ID（如“25688959，25688962，25688961各补17电脑重启”），请将所有会员ID用英文逗号拼接到 fields.uid 中；uid 严格只允许填 8 位数字，绝对不要把 @同事名字（如 @许太仁）或中文姓名放进 uid！如果客户发了会员信息截图并说“出红奖励20”，请从图片中读取 8 位会员编号填入 fields.uid，并将 money 设为 \"20\"、remark 设为 \"出红奖励\"。\n"
            "4) 【综合多动作与实战纠偏铁律】（根据真实门店案例总结，务必严格遵守）：\n"
            "   - 一句话含 2 个或 3 个操作（如“26001386核销四张50卷补200”、“补20网费发一张10元饮品券再改黄金会员”、“扣3000积分补200”、“扣掉全部积分补200”、“核销一张4小时券再补发一张6小时券”）：全部写入 actions 数组，扣除/核销排前，补网费/发券/改等级排后；\n"
            "   - 简写「一张50补50」「核销一张20补20」「核销三张50的券补150」「扣3张补150」一律是【先核销券 yinxing_cancel_coupon + 再补网费 yinxing_netfee_adjust】两步复合操作，绝对不是发券！\n"
            "   - 「补10（活动）」「补13.8（黑屏）」「补5（好评）」及「<8位ID> 探探糖238」这类渠道名+金额无券字样的，一律是 yinxing_netfee_adjust（补网费），渠道/括号词填 remark；「百万撤离奖励/出红奖励/五杀奖励/吃鸡奖励/游戏奖励」未写明具体金额时默认补 10 元网费（money=\"10\"，绝不要把“百万”当成 100000 或 1000000 元！）；\n"
            "   - 「帮忙补6小时」「补2小时」「补三小时」「补通宵」「补夜机」「补早包」「补早鸟」「补早机」均属于发放时长/时段优惠券 yinxing_issue_coupon（如 coupon_name=\"6小时券\" / \"通宵券\" / \"早鸟券\"），绝对不能当成补网费！\n"
            "   - 换券类简写如「核销「20」补5小时」「核销20补五小时」「核销一张20补通宵」属于【先核销券 yinxing_cancel_coupon(coupon_keyword=\"20\", quantity=\"1\") + 再发券 yinxing_issue_coupon(coupon_name=\"5小时券\", quantity=\"1\")】两步复合操作，不要把 5小时 当成 5元网费！\n"
            "   - 「核销所有券补250」或原文疑似 OCR 错字分不清补还是扣（如“夜9元网费”）时，必须设为 message_category='need_human', need_human=true 转人工，绝不能瞎猜负数扣费！\n"
            "   - 「25494829撤销130」（无券/卷/张字样）表示撤销/扣除 130 元网费 yinxing_netfee_adjust(money=\"-130\")；只有带「券/卷/张」如「撤销卡里10元进群券」才是作废券 yinxing_cancel_coupon！\n"
            "   - 「网费清空 / 清空网费 / 清零网费 / 本金和赠送一起清空」使用 yinxing_clear_netfee（clear_scope=\"all\"，自动先查当前本金和赠送，再依次执行「清除本金」+「扣除全部赠送」；仅清本金填 clear_scope=\"principal\"，仅扣全部赠送填 clear_scope=\"gift\"），绝对不要用 yinxing_netfee_adjust 瞎猜 money=\"-1\"！\n"
            "   - 「删除未使用的请客关联/删请客关联」用 yinxing_clear_treat；「会员解绑/解除绑定」(非美团/抖音绑定)用 yinxing_unbind_member；「清零抵扣券/清空抵扣券」用 yinxing_clear_deduct_coupons；「选择清除抵扣券/清除XX抵扣券」用 yinxing_select_clear_deduct_coupons（可选填 deduct_keyword）。\n"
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

        def _norm_s(sn: str) -> str:
            s = re.sub(r"\s*@(?:微信|企业微信|企微).*$", "", sn or "")
            return re.sub(r"[\s()（）【】\[\]\-—_·]+", "", s).lower()

        cur_s = _norm_s(msg.sender_name)
        recent_all = (msg.context_messages or [])[-8:]
        same_sender_ctx = [
            cm
            for cm in recent_all
            if cur_s
            and cm.get("sender") != "__system_hint__"
            and _norm_s(str(cm.get("sender") or "")) == cur_s
            and (cm.get("text") or "").strip() != (msg.text or "").strip()
        ][-4:]

        payload: dict[str, Any] = {
            "session_name": msg.session_name,
            "session_type": msg.session_type.value,
            "sender_name": msg.sender_name,
            "carrier_type": msg.carrier_type.value,
            "is_at_me": msg.is_at_me,
            "msg_time": msg.msg_time,
            "text": clean_text,
            "has_image": msg.image_bytes is not None,
            "same_sender_recent_context": same_sender_ctx,
            "recent_context": recent_all,
            "customer_profile": profile,
        }
        if msg.image_bytes is not None:
            payload["vision_instruction"] = (
                "本次请求已附带企业微信聊天窗口截图！请结合图片与文字综合识别：如果正文缺少8位会员ID、金额或券名，"
                "请仔细查看截图中同一发件人气泡及紧邻上方的图片/条形码/订单截图，读取真实清晰内容填入对应字段"
                "（严禁编造12345678等占位符；确实看不清再留空）。"
            )
        return "请结合上下文与图片内容分析以下消息并输出 JSON：\n" + json.dumps(payload, ensure_ascii=False, indent=2)
