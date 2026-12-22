"""Human-in-the-loop self-learning memory engine.

When an unresolvable or ambiguous message is escalated to `human_queue` and resolved by an operator,
this engine automatically distills reusable memories into SQLite (`learned_memories`):

  1) `sender_store`  — Same group + same person -> exact (server_id, mch_id, store_name).
                       Next time the same person speaks without naming another branch, auto-resolves!
  2) `keyword_store` — Same group/chain + specific store keyword/nickname token -> exact store.
                       Next time ANY colleague from the same branch speaks, auto-resolves!
  3) `intent_case`   — Generalized message template (UID/numbers masked) -> action intent (+ optional store).
                       Next time a similar message arrives (even with new UID & amount), auto-recognizes!
  4) `reply_case`    — Generalized FAQ/question template -> direct verified reply template.
  5) `ignore_sender` — Human-marked colleague/bot sender -> auto-ignored going forward.
  6) `ignore_case`   — Generalized non-actionable notice template -> auto-ignored going forward.

In addition, top-K relevant memories are injected as few-shot exemplars into live LLM classification prompts.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.brain.store_resolver import (
    extract_nickname_clues,
    extract_branch_from_text,
    parse_group_title,
)
from src.storage.db import StateStore

GENERIC_STORE_STOPWORDS = {
    "门店", "本店", "分店", "总店", "新店", "老店", "我们店", "这家店", "那个店", "网店",
    "电竞", "电竞馆", "网咖", "网吧", "客服", "小客服", "前台", "收银", "网管", "老板",
    "店长", "值班", "售后", "运营", "工作人员",
}

TEXT_STOPWORDS = {
    "你好", "您好", "麻烦", "帮忙", "帮我", "一下", "谢谢", "感谢", "请问", "这个", "那个",
    "客户", "会员", "我们", "你们", "他们", "就是", "然后", "没有", "已经", "可以", "需要",
}


class MemoryRecallHit(BaseModel):
    memory_id: int
    memory_type: str
    score: float
    matched_by: str
    scope_group: str = ""
    chain_id: str = ""
    sender_name: str = ""
    resolved_category: str = "actionable"
    resolved_intent: str = ""
    server_id: str = ""
    mch_id: str = ""
    store_name: str = ""
    reply_template: str = ""
    note: str = ""
    hit_count: int = 0


INTENT_EXEC_PRIORITY: dict[str, int] = {
    "yinxing_cancel_coupon": 10,
    "yinxing_clear_treat": 11,
    "yinxing_clear_deduct_coupons": 12,
    "yinxing_select_clear_deduct_coupons": 12,
    "yinxing_unbind_member": 14,
    "yinxing_clear_netfee": 15,
    "yinxing_points_adjust": 20,
    "yinxing_netfee_adjust": 30,
    "yinxing_issue_coupon": 40,
    "yinxing_update_level": 50,
    "yinxing_member_info": 60,
}


def split_intents(raw: str | list[str] | None) -> list[str]:
    """Split single or composite '+'-delimited intent string/list into deduplicated intent names."""
    items: list[str] = []
    if isinstance(raw, list):
        candidates = raw
    elif isinstance(raw, str):
        candidates = re.split(r"[+,，、\s]+", raw)
    else:
        candidates = []
    for x in candidates:
        s = str(x or "").strip()
        if s and s not in items:
            items.append(s)
    return items


def sort_intents_deduction_first(intents: list[str]) -> list[str]:
    """Order multi-intent selections deduction/cancel-first while preserving relative order on ties."""
    dedup = split_intents(intents)
    if len(dedup) <= 1:
        return dedup
    return sorted(dedup, key=lambda name: INTENT_EXEC_PRIORITY.get(name, 99))


class HumanResolutionRequest(BaseModel):
    resolution_mode: Literal[
        "bind_store",
        "bind_intent",
        "direct_reply",
        "ignore_sender",
        "ignore_case",
        "just_resolve",
    ] = "bind_store"
    scope: Literal["group", "global"] = "group"
    server_id: str = ""
    mch_id: str = ""
    store_name: str = ""
    intent: str = ""
    intents: list[str] = Field(default_factory=list)
    reply_template: str = ""
    custom_keywords: list[str] = Field(default_factory=list)
    remember_sender_store: bool = True
    remember_keyword_store: bool = True
    remember_similar_case: bool = True
    note: str = ""

    def resolved_intent_list(self) -> list[str]:
        raw = self.intents if self.intents else split_intents(self.intent)
        return sort_intents_deduction_first(raw)

    def canonical_intent(self) -> str:
        return "+".join(self.resolved_intent_list())


def normalize_sender(sender_name: str) -> str:
    """Normalize WeCom sender nickname by removing trailing @微信/@企业微信 tags and whitespace."""
    s = (sender_name or "").strip()
    s = re.sub(r"\s*@(?:微信|企业微信|企微).*$", "", s).strip()
    return s


def _compact(text: str) -> str:
    return re.sub(r"[\s（）()【】\[\]·•\-_/|｜,，.。:：;；!！?？~～\"'“”‘’]+", "", (text or "").strip().lower())


def normalize_text_template(text: str) -> str:
    """Generalize dynamic numbers/UIDs/phones/@mentions so similar requests share the same template.

    Example:
      '28881234 给安排个五杀彩金15元' -> '{UID} 给安排个五杀彩金{NUM}元'
      '29991111 给安排个五杀彩金20元' -> '{UID} 给安排个五杀彩金{NUM}元'
    """
    s = (text or "").strip()
    if not s:
        return ""
    s = re.sub(r"@[\u4e00-\u9fffA-Za-z0-9_\-.]+", "{AT}", s)
    s = re.sub(r"(?<!\d)1[3-9]\d{9}(?!\d)", "{PHONE}", s)
    s = re.sub(r"(?<!\d)\d{8}(?!\d)", "{UID}", s)
    s = re.sub(r"(?<!\d)\d+(?:\.\d+)?(?!\d)", "{NUM}", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def extract_text_keywords(text: str) -> list[str]:
    """Extract informative Chinese/ASCII tokens (>=2 chars) from a message for fuzzy case recall."""
    tpl = normalize_text_template(text)
    cleaned = re.sub(r"\{(?:AT|PHONE|UID|NUM)\}", " ", tpl)
    tokens: list[str] = []
    # Split on punctuation/whitespace first, then extract Chinese phrases and ASCII words
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z][A-Za-z0-9_-]{1,}", cleaned):
        if seg in TEXT_STOPWORDS:
            continue
        if len(seg) <= 6:
            tokens.append(seg)
        else:
            # Slice longer Chinese run into overlapping 2-3 char shingles for robust partial matching
            tokens.append(seg[:4])
            for i in range(0, len(seg) - 1, 2):
                piece = seg[i : i + 2]
                if len(piece) == 2 and piece not in TEXT_STOPWORDS:
                    tokens.append(piece)
    return list(dict.fromkeys(tokens))[:16]


def extract_store_memory_keywords(
    *,
    session_name: str,
    sender_name: str,
    text: str,
    store_name: str = "",
) -> list[str]:
    """Extract reusable store-identifying keywords from sender nickname / text for sibling-colleague recall."""
    city, brand = parse_group_title(session_name)
    kws: list[str] = []

    def _add(val: str) -> None:
        v = (val or "").strip(" （()）【[]】-_·:：")
        if len(v) < 2 or v in GENERIC_STORE_STOPWORDS:
            return
        if brand and v.lower() == brand.lower():
            return
        if v not in kws:
            kws.append(v)

    nick_branch, nick_brand, _ = extract_nickname_clues(sender_name, brand=brand, city=city)
    text_branch = extract_branch_from_text(text, brand=brand, city=city)

    if nick_brand and nick_branch and nick_brand.lower() != nick_branch.lower():
        _add(f"{nick_brand}（{nick_branch}）")
        _add(f"{nick_brand}{nick_branch}")
    if nick_branch:
        _add(nick_branch)
        if nick_branch.endswith("店") and len(nick_branch) >= 3:
            _add(nick_branch[:-1])
    if text_branch:
        _add(text_branch)
        if text_branch.endswith("店") and len(text_branch) >= 3:
            _add(text_branch[:-1])

    # Keep concise, high-precision list (avoid noisy personal nicknames)
    return kws[:6]


def extract_dynamic_fields_for_intent(intent: str, text: str) -> dict[str, Any]:
    """Extract fresh dynamic parameters (UID, money, coupon, level) from a NEW message for a recalled intent."""
    fields: dict[str, Any] = {}
    msg = (text or "").strip()
    if not msg:
        return fields

    uids = list(dict.fromkeys(re.findall(r"(?<!\d)(\d{8})(?!\d)", msg)))
    if uids:
        fields["uid"] = ",".join(uids)
        fields["query_key"] = fields["uid"]

    phone_m = re.search(r"(?<!\d)(1[3-9]\d{9})(?!\d)", msg)
    if phone_m:
        fields["phone"] = phone_m.group(1)
        fields.setdefault("query_key", phone_m.group(1))

    if intent == "yinxing_netfee_adjust":
        deduct_m = re.search(r"(?:各?扣掉|各?扣除|减去|各?扣|减|-)\s*(\d+(?:\.\d+)?)", msg)
        add_m = (
            re.search(
                r"(?:各?补发|帮补|各?补|赠送?|送|充|奖励|彩金|安排|\+)(?:一下)?[\u4e00-\u9fff]{0,6}\s*(\d+(?:\.\d+)?)",
                msg,
            )
            or re.search(r"(?:维护内容[：:\s]*)?(\d+(?:\.\d+)?)\s*(?:元|块)?\s*(?:网费|彩金|奖励)?", msg)
        )
        # Ensure we don't accidentally match an 8-digit UID as money
        if deduct_m and len(deduct_m.group(1).split(".")[0]) <= 5:
            fields["money"] = f"-{deduct_m.group(1)}"
        elif add_m and len(add_m.group(1).split(".")[0]) <= 5:
            fields["money"] = add_m.group(1)
        else:
            # Fallback: pick standalone small number (1~5 digits) that isn't part of an 8-digit UID or phone
            cleaned = re.sub(r"(?<!\d)\d{8,}(?!\d)", " ", msg)
            nums = re.findall(r"(?<!\d)(\d{1,5}(?:\.\d{1,2})?)(?!\d)", cleaned)
            if nums:
                is_deduct = any(k in msg for k in ("扣", "减", "退扣"))
                fields["money"] = f"-{nums[-1]}" if is_deduct else nums[-1]

        rm = re.search(r"(?:备注|原因)[：:\s]*([\u4e00-\u9fffA-Za-z0-9_-]{1,20})", msg)
        if rm:
            fields["remark"] = rm.group(1)
        else:
            rw = re.search(r"([\u4e00-\u9fffA-Za-z0-9]{2,8}(?:奖励|彩金|停车费|报销|故障|重启|补偿))", msg)
            if rw:
                fields["remark"] = rw.group(1)

    elif intent == "yinxing_cancel_coupon":
        cm = re.search(r"([\u4e00-\u9fffA-Za-z0-9.+-]{2,20}[券卷])", msg)
        if cm:
            fields["coupon_keyword"] = cm.group(1).replace("卷", "券")

    elif intent == "yinxing_issue_coupon":
        qm = re.search(r"(\d+)\s*张", msg)
        fields["quantity"] = qm.group(1) if qm else "1"
        cm = re.search(r"([\u4e00-\u9fffA-Za-z0-9.+-]{2,20}[券卷])", msg)
        if cm:
            fields["coupon_name"] = cm.group(1).replace("卷", "券")

    elif intent == "yinxing_update_level":
        lm = re.search(
            r"(?:改一下|改成|改为|调成|调为|修改为|升级到|升到|升下|调到)[「\"“]?([\u4e00-\u9fffA-Za-z0-9]{2,10}(?:会员|等级|卡|VIP)?)[」\"”]?",
            msg,
            re.IGNORECASE,
        )
        if lm:
            fields["target_level"] = lm.group(1).strip()

    elif intent == "yinxing_points_adjust":
        pm_deduct = re.search(r"(?:扣掉?|减掉?)\s*(\d{1,7})\s*(?:个)?积分", msg)
        pm_add = re.search(r"(?:退回|返还|退还|补回|恢复|补发?|加|送)\s*(\d{1,7})\s*(?:个)?积分", msg)
        pm_set = re.search(r"积分(?:改为|改成|设为|调成|调为)\s*(\d{1,7})", msg)
        if pm_deduct:
            fields["points_delta"] = f"-{pm_deduct.group(1)}"
        elif pm_add:
            fields["points_delta"] = f"+{pm_add.group(1)}"
        elif pm_set:
            fields["target_points"] = pm_set.group(1)

    elif intent == "yinxing_clear_netfee":
        if "本金" in msg and "赠送" not in msg:
            fields["clear_scope"] = "principal"
        elif "赠送" in msg and "本金" not in msg:
            fields["clear_scope"] = "gift"
        else:
            fields["clear_scope"] = "all"

    elif intent == "yinxing_select_clear_deduct_coupons":
        dm = re.search(r"(?:选择清除|清除|清掉|扣掉)(?:一下)?([^\s,，。；;]{1,14})抵扣[券卷]", msg)
        if dm:
            dk = dm.group(1).strip()
            if dk and dk not in ("全部", "所有"):
                fields["deduct_keyword"] = dk

    return fields


class MemoryEngine:
    """Reads and learns human-verified memories stored in SQLite (`learned_memories`)."""

    def __init__(self, store: StateStore) -> None:
        self.store = store

    def _scope_matches(
        self,
        mem: dict[str, Any],
        *,
        session_name: str,
        chain_id: str = "",
    ) -> bool:
        sg = (mem.get("scope_group") or "").strip()
        mc = (mem.get("chain_id") or "").strip()
        if not sg and not mc:
            return True  # Global memory
        if sg and (sg.lower() == session_name.strip().lower() or sg.lower() in session_name.strip().lower()):
            return True
        if mc and chain_id and mc == chain_id:
            return True
        return False

    def learn_from_human_resolution(
        self,
        *,
        queue_item: dict[str, Any],
        req: HumanResolutionRequest,
    ) -> list[dict[str, Any]]:
        """Distill one or more reusable memories from a human's queue resolution."""
        if req.resolution_mode == "just_resolve":
            return []

        session_name = str(queue_item.get("session_name") or "").strip()
        ctx = queue_item.get("context") or {}
        raw_sender = str(ctx.get("sender_name") or "").strip()
        norm_sender = normalize_sender(raw_sender)
        text = str(ctx.get("text") or "").strip()
        store_clues = ctx.get("store_clues") or {}
        chain_id = str((store_clues.get("catalog_match") or {}).get("chain_id") or "").strip()
        queue_id = int(queue_item["id"]) if queue_item.get("id") is not None else None

        scope_group = "" if req.scope == "global" else session_name
        created: list[dict[str, Any]] = []

        # 1) Ignore sender (human-marked colleague/bot)
        if req.resolution_mode == "ignore_sender":
            if norm_sender:
                created.append(
                    self.store.upsert_memory(
                        memory_type="ignore_sender",
                        scope_group=scope_group,
                        chain_id=chain_id,
                        sender_name=norm_sender,
                        sample_text=text,
                        resolved_category="ignore",
                        note=req.note or f"人工标记忽略发送人「{norm_sender}」",
                        source_queue_id=queue_id,
                    )
                )
            return created

        # 2) Ignore similar message pattern
        if req.resolution_mode == "ignore_case":
            tpl = normalize_text_template(text)
            kws = [k.strip() for k in req.custom_keywords if k.strip()] or extract_text_keywords(text)
            if tpl:
                created.append(
                    self.store.upsert_memory(
                        memory_type="ignore_case",
                        scope_group=scope_group,
                        chain_id=chain_id,
                        sender_name=norm_sender,
                        match_keywords=kws,
                        text_template=tpl,
                        sample_text=text,
                        resolved_category="ignore",
                        note=req.note or f"人工标记相似消息静默忽略（模板：{tpl[:40]}）",
                        source_queue_id=queue_id,
                    )
                )
            return created

        # 3) Store resolution memories (generated whenever human supplied an exact mch_id)
        canonical_intent = req.canonical_intent()
        has_store = bool(req.mch_id.strip())
        if has_store:
            store_scope_group = session_name  # Store bindings are always scoped to group/chain for safety
            if req.remember_sender_store and norm_sender:
                created.append(
                    self.store.upsert_memory(
                        memory_type="sender_store",
                        scope_group=store_scope_group,
                        chain_id=chain_id,
                        sender_name=norm_sender,
                        sample_text=text,
                        resolved_category="actionable",
                        resolved_intent=canonical_intent,
                        server_id=req.server_id.strip(),
                        mch_id=req.mch_id.strip(),
                        store_name=req.store_name.strip(),
                        note=req.note or f"同群同人记忆：{norm_sender} → {req.store_name.strip() or req.mch_id.strip()}",
                        source_queue_id=queue_id,
                    )
                )

            if req.remember_keyword_store:
                kws = [k.strip() for k in req.custom_keywords if k.strip()] or extract_store_memory_keywords(
                    session_name=session_name,
                    sender_name=raw_sender,
                    text=text,
                    store_name=req.store_name,
                )
                if kws:
                    created.append(
                        self.store.upsert_memory(
                            memory_type="keyword_store",
                            scope_group=store_scope_group,
                            chain_id=chain_id,
                            sender_name=norm_sender,
                            match_keywords=kws,
                            sample_text=text,
                            resolved_category="actionable",
                            resolved_intent=canonical_intent,
                            server_id=req.server_id.strip(),
                            mch_id=req.mch_id.strip(),
                            store_name=req.store_name.strip(),
                            note=req.note or f"同店关键词记忆：{'/'.join(kws[:3])} → {req.store_name.strip() or req.mch_id.strip()}",
                            source_queue_id=queue_id,
                        )
                    )

        # 4) Similar message intent memory (supports single OR multi-intent composite workflows like 'a+b')
        if canonical_intent and (
            req.resolution_mode == "bind_intent"
            or (req.resolution_mode == "bind_store" and req.remember_similar_case)
        ):
            tpl = normalize_text_template(text)
            kws = [k.strip() for k in req.custom_keywords if k.strip()] or extract_text_keywords(text)
            if tpl:
                created.append(
                    self.store.upsert_memory(
                        memory_type="intent_case",
                        scope_group=scope_group,
                        chain_id=chain_id,
                        sender_name=norm_sender,
                        match_keywords=kws,
                        text_template=tpl,
                        sample_text=text,
                        resolved_category="actionable",
                        resolved_intent=canonical_intent,
                        server_id=req.server_id.strip(),
                        mch_id=req.mch_id.strip(),
                        store_name=req.store_name.strip(),
                        note=req.note or f"相似消息意图记忆：{tpl[:36]} → {canonical_intent}",
                        source_queue_id=queue_id,
                    )
                )

        # 5) Direct FAQ / reply memory
        if req.resolution_mode == "direct_reply" and req.reply_template.strip():
            tpl = normalize_text_template(text)
            kws = [k.strip() for k in req.custom_keywords if k.strip()] or extract_text_keywords(text)
            if tpl:
                created.append(
                    self.store.upsert_memory(
                        memory_type="reply_case",
                        scope_group=scope_group,
                        chain_id=chain_id,
                        sender_name=norm_sender,
                        match_keywords=kws,
                        text_template=tpl,
                        sample_text=text,
                        resolved_category="actionable",
                        server_id=req.server_id.strip(),
                        mch_id=req.mch_id.strip(),
                        store_name=req.store_name.strip(),
                        reply_template=req.reply_template.strip(),
                        note=req.note or f"相似问题直接回复记忆：{tpl[:36]}",
                        source_queue_id=queue_id,
                    )
                )

        return created

    def is_ignored_sender(self, session_name: str, sender_name: str) -> MemoryRecallHit | None:
        norm_sender = normalize_sender(sender_name)
        if not norm_sender:
            return None
        for mem in self.store.list_memories(memory_type="ignore_sender", enabled_only=True):
            if not self._scope_matches(mem, session_name=session_name):
                continue
            if normalize_sender(mem.get("sender_name", "")).lower() == norm_sender.lower():
                return self._to_hit(mem, score=1.0, matched_by=f"人工记忆忽略发送人({norm_sender})")
        return None

    def recall_store_from_text(
        self,
        *,
        session_name: str,
        text: str,
        chain_id: str = "",
    ) -> MemoryRecallHit | None:
        """Check learned keyword_store memories specifically against explicit mentions in message body."""
        hay = _compact(text)
        if not hay:
            return None
        best: tuple[int, dict[str, Any], str] | None = None
        for mem in self.store.list_memories(memory_type="keyword_store", enabled_only=True):
            if not mem.get("mch_id"):
                continue
            if not self._scope_matches(mem, session_name=session_name, chain_id=chain_id):
                continue
            for kw in mem.get("match_keywords") or []:
                kw_c = _compact(kw)
                if len(kw_c) >= 2 and kw_c in hay:
                    if best is None or len(kw_c) > best[0]:
                        best = (len(kw_c), mem, kw)
        if best is None:
            return None
        _, mem, kw = best
        return self._to_hit(mem, score=0.99, matched_by=f"正文命中门店记忆关键词({kw})")

    def recall_store(
        self,
        *,
        session_name: str,
        sender_name: str,
        text: str = "",
        chain_id: str = "",
    ) -> MemoryRecallHit | None:
        """Recall exact store from learned `sender_store` (same person) or `keyword_store` (same branch colleagues)."""
        norm_sender = normalize_sender(sender_name)

        # 1) Same-group / same-chain + same-person exact memory
        if norm_sender:
            for mem in self.store.list_memories(memory_type="sender_store", enabled_only=True):
                if not mem.get("mch_id"):
                    continue
                if not self._scope_matches(mem, session_name=session_name, chain_id=chain_id):
                    continue
                if normalize_sender(mem.get("sender_name", "")).lower() == norm_sender.lower():
                    return self._to_hit(
                        mem,
                        score=1.0,
                        matched_by=f"同人门店记忆({norm_sender}→{mem.get('store_name') or mem.get('mch_id')})",
                    )

        # 2) Same-group / same-chain + learned branch keyword in nickname or text (helps colleagues at same store!)
        hay_nick = _compact(sender_name)
        hay_all = _compact(f"{sender_name} {text}")
        best: tuple[int, dict[str, Any], str] | None = None
        for mem in self.store.list_memories(memory_type="keyword_store", enabled_only=True):
            if not mem.get("mch_id"):
                continue
            if not self._scope_matches(mem, session_name=session_name, chain_id=chain_id):
                continue
            for kw in mem.get("match_keywords") or []:
                kw_c = _compact(kw)
                if len(kw_c) < 2:
                    continue
                if kw_c in hay_nick or kw_c in hay_all:
                    if best is None or len(kw_c) > best[0]:
                        best = (len(kw_c), mem, kw)
        if best is not None:
            _, mem, kw = best
            return self._to_hit(
                mem,
                score=0.96,
                matched_by=f"同店关键词记忆({kw}→{mem.get('store_name') or mem.get('mch_id')})",
            )
        return None

    def _score_case_memory(
        self,
        mem: dict[str, Any],
        *,
        session_name: str,
        sender_name: str,
        cur_tpl: str,
        cur_kws: set[str],
    ) -> float:
        mem_tpl = str(mem.get("text_template") or "").strip()
        if not mem_tpl or not cur_tpl:
            return 0.0
        if cur_tpl == mem_tpl:
            base = 0.98
        else:
            tpl_seq = SequenceMatcher(None, _compact(cur_tpl), _compact(mem_tpl)).ratio()
            mem_kws = set(mem.get("match_keywords") or [])
            if mem_kws and cur_kws:
                inter = len(cur_kws & mem_kws)
                kw_recall = inter / max(1, len(mem_kws))
                kw_jaccard = inter / max(1, len(cur_kws | mem_kws))
                kw_sim = 0.6 * kw_recall + 0.4 * kw_jaccard
            else:
                kw_sim = 0.0
            base = max(tpl_seq, 0.55 * tpl_seq + 0.45 * kw_sim)

        bonus = 0.0
        sg = (mem.get("scope_group") or "").strip()
        if sg and sg.lower() in session_name.strip().lower():
            bonus += 0.05
        ms = normalize_sender(mem.get("sender_name", ""))
        cs = normalize_sender(sender_name)
        if ms and cs and ms.lower() == cs.lower():
            bonus += 0.08
        return round(min(1.0, base + bonus), 4)

    def recall_case(
        self,
        *,
        session_name: str,
        sender_name: str,
        text: str,
        chain_id: str = "",
    ) -> MemoryRecallHit | None:
        """Recall a strongly matching `intent_case`, `reply_case`, or `ignore_case` memory."""
        cur_tpl = normalize_text_template(text)
        if not cur_tpl:
            return None
        cur_kws = set(extract_text_keywords(text))

        best_hit: MemoryRecallHit | None = None
        for mtype, threshold in (("reply_case", 0.80), ("intent_case", 0.76), ("ignore_case", 0.85)):
            for mem in self.store.list_memories(memory_type=mtype, enabled_only=True):
                if not self._scope_matches(mem, session_name=session_name, chain_id=chain_id):
                    continue
                sc = self._score_case_memory(
                    mem,
                    session_name=session_name,
                    sender_name=sender_name,
                    cur_tpl=cur_tpl,
                    cur_kws=cur_kws,
                )
                if sc >= threshold and (best_hit is None or sc > best_hit.score):
                    best_hit = self._to_hit(
                        mem,
                        score=sc,
                        matched_by=f"相似案例记忆({mtype}, 相似度={sc:.2f})",
                    )
        return best_hit

    def retrieve_prompt_memories(
        self,
        *,
        session_name: str,
        sender_name: str,
        text: str,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Retrieve top-K relevant human-verified memories as few-shot hints for live LLM classification."""
        cur_tpl = normalize_text_template(text)
        cur_kws = set(extract_text_keywords(text))
        norm_s = normalize_sender(sender_name).lower()
        scored: list[tuple[float, dict[str, Any]]] = []

        for mem in self.store.list_memories(enabled_only=True, limit=150):
            if not self._scope_matches(mem, session_name=session_name):
                continue
            mtype = mem.get("memory_type", "")
            sc = 0.0
            if mtype in ("sender_store", "ignore_sender"):
                if norm_s and normalize_sender(mem.get("sender_name", "")).lower() == norm_s:
                    sc = 0.95
            elif mtype == "keyword_store":
                hay = _compact(f"{sender_name} {text}")
                if any(_compact(kw) in hay for kw in (mem.get("match_keywords") or []) if len(_compact(kw)) >= 2):
                    sc = 0.90
            elif mtype in ("intent_case", "reply_case", "ignore_case"):
                sc = self._score_case_memory(
                    mem,
                    session_name=session_name,
                    sender_name=sender_name,
                    cur_tpl=cur_tpl,
                    cur_kws=cur_kws,
                )
            if sc >= 0.45:
                scored.append(
                    (
                        sc,
                        {
                            "memory_type": mtype,
                            "sender_name": mem.get("sender_name", ""),
                            "sample_text": mem.get("sample_text", ""),
                            "text_template": mem.get("text_template", ""),
                            "resolved_category": mem.get("resolved_category", ""),
                            "resolved_intent": mem.get("resolved_intent", ""),
                            "store": f"{mem.get('server_id','')}/{mem.get('mch_id','')} {mem.get('store_name','')}".strip(),
                            "reply_template": mem.get("reply_template", ""),
                            "note": mem.get("note", ""),
                            "similarity": sc,
                        },
                    )
                )
        scored.sort(key=lambda x: x[0], reverse=True)
        return [item for _, item in scored[:limit]]

    def record_hit(self, memory_id: int) -> None:
        self.store.record_memory_hit(memory_id)

    @staticmethod
    def _to_hit(mem: dict[str, Any], *, score: float, matched_by: str) -> MemoryRecallHit:
        return MemoryRecallHit(
            memory_id=int(mem["id"]),
            memory_type=str(mem.get("memory_type") or ""),
            score=score,
            matched_by=matched_by,
            scope_group=str(mem.get("scope_group") or ""),
            chain_id=str(mem.get("chain_id") or ""),
            sender_name=str(mem.get("sender_name") or ""),
            resolved_category=str(mem.get("resolved_category") or "actionable"),
            resolved_intent=str(mem.get("resolved_intent") or ""),
            server_id=str(mem.get("server_id") or ""),
            mch_id=str(mem.get("mch_id") or ""),
            store_name=str(mem.get("store_name") or ""),
            reply_template=str(mem.get("reply_template") or ""),
            note=str(mem.get("note") or ""),
            hit_count=int(mem.get("hit_count") or 0),
        )
