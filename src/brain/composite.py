"""Composite (multi-action) Yinxing workflow planner, field sanitizer, and risk checker.

Tuned directly against 155+ live production messages across Shenzhen/Foshan/Dongguan/Xinjiang chains:
  - 核销多张券 + 补网费 (完整与简写):
      "26001386核销四张50卷补200@许太仁 "
      "25622359核销一张20补20"
      "25991730一张50补50"
      "26022593扣3张补150"
      "26008223核销一张100得20卷补20网费"
  - 一句话三连 (网费 + 发券 + 改等级):
      "28535195补20网费，发一张10元饮品券，再改成黄金会员"
  - 扣积分 / 清零积分 + 补网费:
      "25702156扣3000积分补200"
      "26005658扣掉全部积分补200"
  - 扣券再补券:
      "28059892核销一张4小时券再补发一张6小时券"
  - 多行不同会员不同金额:
      "28977147补88网费\\n28991781补9元网费"
  - 多会员串联核销/发券 (自动展开为逐会员顺序动作):
      "260356622603566526035664各核销一张饮料券"
  - 防误判与风控拦截:
      "25408561补10（活动）" -> 补网费（非发券！）
      "27971777帮忙补6小时" -> 发6小时券（非补6元网费！）
      "26035691核销所有券补250" -> 拦截转人工（需人工核对所有券明细）
      "28991781夜9元网费" -> 拦截转人工（无明确补/扣动词，防 OCR 误判负数）
"""

from __future__ import annotations

import re
from typing import Any

from src.brain.models import PlannedAction

_CN_DIGIT = {
    "零": 0,
    "一": 1,
    "壹": 1,
    "二": 2,
    "两": 2,
    "俩": 2,
    "贰": 2,
    "三": 3,
    "叁": 3,
    "四": 4,
    "肆": 4,
    "五": 5,
    "伍": 5,
    "六": 6,
    "陆": 6,
    "七": 7,
    "柒": 7,
    "八": 8,
    "捌": 8,
    "九": 9,
    "玖": 9,
}

# WeCom @mentions use trailing space or U+2005; OCR frequently drops that space so
# '@张珂补20网费' or '@A玩吧旋转牛马27479724补10网费' gets glued directly onto the command!
KNOWN_AT_MENTION_RE = re.compile(
    r"@\d{8,24}@openim\.?[\s\u2005\u00a0]*"
    r"|@(?:A玩吧旋转牛马|TM\s*玩吧[-—_\s]?[\u4e00-\u9fff]{2,4}|许太仁|张珂|谭伟|遭伟|李建文|李博文|李浩翔|黄龙|张坤|向航|好运Lai)[\s\u2005\u00a0]*",
    re.IGNORECASE,
)
AT_MENTION_RE = re.compile(
    r"@(?:(?!\d{8})(?!(?:各?补发?|各?扣除?|核销|作废|撤销|修改|改成|改为|改一下|发两?|送一?|查一下|查会员|帮忙))[\u4e00-\u9fffA-Za-z0-9_·\-（）()]){1,20}[\s\u2005\u00a0]*"
)
UID_8_RE = re.compile(r"(?<!\d)(\d{8})(?!\d)")
GLUED_UIDS_RE = re.compile(r"(?<!\d)(\d{8,40})(?!\d)")

_QTY_TOKEN = r"(\d{1,2}|十[一二三四五六七八九]|[一壹二两俩贰三叁四肆五伍六陆七柒八捌九玖十])"
_CN_MONEY_TOKEN = r"(?:[一二两三四五六七八九]百(?:[一二三四五六七八九]十?[一二三四五六七八九]?|零[一二三四五六七八九])?|[二三四五六七八九]十[一二三四五六七八九]?|十[一二三四五六七八九]?)"
_POINTS_NUM_TOKEN = r"(\d+(?:\.\d+)?)\s*([kKwW千万元]?)"

COUPON_HINT_RE = re.compile(
    r"(?:券|卷|小时|包夜|包早|包天|通宵|夜机|夜场|早包|早鸟|早机|早场|饮品|饮料|咖啡|奶茶|水票)",
    re.IGNORECASE,
)
DEDUCT_HINT_RE = re.compile(r"(?:扣|减|退|多补|错充|错补|多充|多发|误充|撤销|-\s*\d)")
ALL_COUPONS_RE = re.compile(r"(?:核销|作废|扣|取消|清掉?)(?:掉|一下)?(?:所有|全部)(?:的)?(?:优惠)?[券卷]|(?:所有|全部)(?:的)?(?:优惠)?[券卷](?:核销|作废|清)")
ALL_NETFEE_CLEAR_RE = re.compile(
    r"网费(?:清空|清零|归零)|(?:清空|清零|归零|扣掉全部|扣完)(?:掉)?(?:所有|全部|卡里|里面)?(?:的)?网费"
)
_PROMO_PAIR_RE = re.compile(r"\d+\s*\.?\s*(?:得|送|满|抵|代)\s*\d+")
_INVALID_COUPON_NAMES = {
    "1", "2", "3", "一张", "两张", "一个", "两个", "这个", "那个",
    "同上", "一样", "券", "卷", "优惠券", "无", "none", "null",
    "个券", "张券", "这券", "那券", "这个券", "那个券", "这张券", "那张券",
}
_QUOTE_CANCEL_REPLY_RE = re.compile(
    r"^(?:把|将)?\s*(?:刚才|刚刚)?(?:这个|那个|这张|那张|这|那)?\s*(?:个|张)?(?:优惠)?[券卷]?\s*(?:作废|核销|废除|取消|撤销|删掉?|清除?|清掉?)(?:掉|一下)?$"
    r"|^(?:作废|核销|取消|撤销|清除?|清掉?)(?:掉|一下)?(?:这个|那个|这张|那张|这|那)?(?:个|张)?(?:优惠)?[券卷]?$"
)
_TRANSFER_RE = re.compile(r"(?:转到|转至|转过去|转给|移到|划转到)(?!人工|客服|技术|售后)")
_VOUCHER_CONVERT_RE = re.compile(r"抵扣[券卷]?.{0,4}改(?:成|为)?通用|改(?:成|为)?通用[券卷]?")
_MAX_SAFE_SINGLE_NETFEE = 2000.0
_GAME_REWARD_RE = re.compile(
    r"(百万撤离|千万撤离|撤离奖励|出大红|出红|大红|五杀|超神|吃鸡|十杀|游戏奖励|段位奖励)"
)
_GAME_REWARD_REQUEST_CUE_RE = re.compile(
    r"(?:补发?|送|发|没到账|未到账|不到账|没收到|没给补|麻烦|帮我?|帮忙|安排|给一下|\d{8})"
)
_BARE_UID_LINE_RE = re.compile(r"^(?:id|ID|会员)?[\d,，、\s]+$")
SINGLE_UID_ACTIONS = {
    "yinxing_cancel_coupon",
    "yinxing_issue_coupon",
    "yinxing_update_level",
    "yinxing_points_adjust",
    "yinxing_clear_netfee",
    "yinxing_clear_treat",
    "yinxing_unbind_member",
    "yinxing_clear_deduct_coupons",
    "yinxing_select_clear_deduct_coupons",
}
_NEW_TOOL_INTENTS = {
    "yinxing_clear_treat",
    "yinxing_unbind_member",
    "yinxing_clear_deduct_coupons",
    "yinxing_select_clear_deduct_coupons",
}


def strip_at_mentions(text: str) -> str:
    """Remove @colleague mentions (even when OCR drops U+2005 space like '@张珂补20网费')."""
    if not text:
        return ""
    cleaned = KNOWN_AT_MENTION_RE.sub(" ", text)
    cleaned = AT_MENTION_RE.sub(" ", cleaned)
    return re.sub(r"[ \t\u2005\u00a0]+", " ", cleaned).strip()


def parse_points_number(num_str: str, unit: str = "") -> int:
    """Parse points with optional k/K/千/w/W/万 suffix, e.g. ('3', 'k') -> 3000, ('1.5', '万') -> 15000."""
    val = float(num_str)
    u = (unit or "").strip().lower()
    if u in ("k", "千"):
        val *= 1000
    elif u in ("w", "万"):
        val *= 10000
    return int(round(val))


def parse_cn_money(token: str) -> str:
    """Parse Chinese round money like '两百'->'200', '一百五'->'150', '五十'->'50', '三百二十'->'320'."""
    s = (token or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return s
    total = 0
    rem = s
    m_b = re.match(r"^([一壹二两俩贰三叁四肆五伍六陆七柒八捌九玖])百(.*)$", rem)
    if m_b:
        total += _CN_DIGIT[m_b.group(1)] * 100
        rem = m_b.group(2).strip()
        if not rem:
            return str(total)
        if rem.startswith("零"):
            rem = rem[1:]
            if rem in _CN_DIGIT:
                return str(total + _CN_DIGIT[rem])
        elif len(rem) == 1 and rem in _CN_DIGIT:
            # Shorthand '一百五' -> 150, '两百五' -> 250
            return str(total + _CN_DIGIT[rem] * 10)
    if rem:
        val = parse_cn_int(rem, default=0)
        if val > 0:
            total += val
    return str(total) if total > 0 else ""


def parse_cn_int(token: str | int | None, default: int = 1) -> int:
    """Parse Arabic or Chinese numeral (1..99) into int, e.g. '四' -> 4, '两' -> 2, '十二' -> 12."""
    if token is None:
        return default
    if isinstance(token, int):
        return token
    s = str(token).strip()
    if not s:
        return default
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if s.startswith("十") and len(s) == 2 and s[1] in _CN_DIGIT:
        return 10 + _CN_DIGIT[s[1]]
    if s.endswith("十") and len(s) == 2 and s[0] in _CN_DIGIT:
        return _CN_DIGIT[s[0]] * 10
    if len(s) == 3 and s[1] == "十" and s[0] in _CN_DIGIT and s[2] in _CN_DIGIT:
        return _CN_DIGIT[s[0]] * 10 + _CN_DIGIT[s[2]]
    if len(s) == 1 and s in _CN_DIGIT:
        return _CN_DIGIT[s]
    m = re.search(r"\d+", s)
    return int(m.group(0)) if m else default


_GLUED_UID_MONEY_RE = re.compile(
    r"(?<!\d)(2\d{7})(\d{1,3}(?:\.\d{1,2})?)(?=\s*(?:元|块(?:钱)?|网费))"
)


def split_glued_uid_amount(text: str) -> str:
    """Split an 8-digit member UID (2xxxxxxx) glued directly to a netfee amount + unit.

    Examples:
        '2614546214.8网费谢谢' -> '26145462 14.8网费谢谢'
        '2614546220元网费'     -> '26145462 20元网费'
    Leaves 16/24-digit glued UID batches (e.g. '2718212727192131各送10元') completely untouched.
    """
    return _GLUED_UID_MONEY_RE.sub(r"\1 \2", text or "")


def _find_all_8digit_uids(text: str) -> list[str]:
    """Extract 8-digit member UIDs including concatenated batches like '260356622603566526035664'."""
    out: list[str] = []
    for m in GLUED_UIDS_RE.finditer(split_glued_uid_amount(text or "")):
        tok = m.group(1)
        if len(tok) == 8:
            out.append(tok)
        elif len(tok) > 8 and len(tok) % 8 == 0:
            for i in range(0, len(tok), 8):
                out.append(tok[i : i + 8])
    return list(dict.fromkeys(out))


def extract_clean_uids(raw_uid: Any, fallback_text: str = "") -> str:
    """Strictly keep only valid 8-digit member IDs (handles glued batches & strips '@许太仁')."""
    candidates: list[str] = []
    if raw_uid is not None:
        if isinstance(raw_uid, (list, tuple)):
            raw_str = ",".join(str(x) for x in raw_uid)
        else:
            raw_str = str(raw_uid)
        candidates = _find_all_8digit_uids(raw_str)
    if not candidates and fallback_text:
        candidates = _find_all_8digit_uids(strip_at_mentions(fallback_text))
    return ",".join(list(dict.fromkeys(candidates)))


def normalize_coupon_text(raw: str) -> str:
    """Normalize '「20」' / '五十券' / '卡里10元进群券' / '50的卷' / '4小时卷' -> '20' / '50' / '10元进群券' / '4小时券'."""
    s = (raw or "").strip()
    s = re.sub(r"^[「\"“【\[]+|[」\"”】\]]+$", "", s).strip()
    s = s.replace("卷", "券")
    s = re.sub(r"^(?:会员卡里|账号里|账户里|卡里|里面的|里的|那张|这张|的|之)+", "", s).strip()
    m_num = re.fullmatch(rf"(\d+(?:\.\d+)?|{_CN_MONEY_TOKEN})\s*(?:元|块)?(?:的)?券?", s)
    if m_num:
        parsed = parse_cn_money(m_num.group(1))
        if parsed:
            return parsed
    s = re.sub(r"的券$", "券", s)
    return s.strip()


def _parse_coupon_yuan_face_value(keyword: str) -> float | None:
    """If coupon keyword clearly represents a yuan denomination (not hours/promo like '100得20券'), return float yuan."""
    s = (keyword or "").strip()
    if not s or any(u in s for u in ("小时", "分钟", "天", "包夜", "包早", "包天", "饮品", "饮料", "咖啡", "奶茶", "免费", "得", "送", "满")):
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:元|块)?(?:的)?(?:网费|抵扣|代金|通用|满减)?[券卷]?", s)
    if m:
        return float(m.group(1))
    return None


def _strip_span(text: str, start: int, end: int) -> str:
    return text[:start] + (" " * max(1, end - start)) + text[end:]


def _mask_all_uids(text: str) -> str:
    def _sub(m: re.Match[str]) -> str:
        tok = m.group(1)
        if len(tok) == 8 or (len(tok) > 8 and len(tok) % 8 == 0):
            return " " * len(tok)
        return tok

    return GLUED_UIDS_RE.sub(_sub, text)


def _extract_multiline_distinct_netfee(cleaned: str) -> list[PlannedAction] | None:
    """Detect multi-line messages where each line has its own UID and its own DIFFERENT netfee amount.

    Example:
        28977147补88网费
        28991781补9元网费
    -> [yinxing_netfee_adjust(uid=28977147, money=88), yinxing_netfee_adjust(uid=28991781, money=9)]
    """
    raw_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(raw_lines) < 2:
        return None
    per_line_pairs: list[tuple[str, str, str]] = []  # (uid, money, line)
    seen_pairs: set[tuple[str, str]] = set()
    for ln in raw_lines:
        if COUPON_HINT_RE.search(ln) or "积分" in ln:
            continue
        line_uids = _find_all_8digit_uids(ln)
        if len(line_uids) != 1:
            continue
        masked = _mask_all_uids(ln)
        m_ded = re.search(r"(?:扣掉|扣除|减去|扣)\s*(\d+(?:\.\d+)?)\s*(?:元|块(?:钱)?)?(?:网费)?(?!\s*(?:小时|分钟|天|张|个|份|积分))", masked)
        m_add = re.search(r"(?:补发|帮补|补|送|充)\s*(?:一下)?\s*(?:网费)?\s*(\d+(?:\.\d+)?)\s*(?:元|块(?:钱)?)?(?:网费)?(?!\s*(?:小时|分钟|天|张|个|份|积分))", masked)
        money = f"-{m_ded.group(1)}" if m_ded else (m_add.group(1) if m_add else "")
        if money:
            key = (line_uids[0], money)
            if key not in seen_pairs:
                seen_pairs.add(key)
                per_line_pairs.append((line_uids[0], money, ln))
    distinct_uids = {p[0] for p in per_line_pairs}
    distinct_moneys = {p[1] for p in per_line_pairs}
    if len(distinct_uids) >= 2 and len(distinct_moneys) >= 2:
        return [
            PlannedAction(
                intent="yinxing_netfee_adjust",
                fields={"uid": u, "money": m},
                note=ln,
            )
            for u, m, ln in per_line_pairs
        ]
    return None


def _extract_inline_distinct_netfee(cleaned: str) -> list[PlannedAction] | None:
    """Split single-line glued multi-UID distinct-amount netfee pairs like '27895784补3027895788补15'."""
    if not cleaned or COUPON_HINT_RE.search(cleaned) or "积分" in cleaned:
        return None
    # Match (8-digit UID starting 1-3)(verb)(1..4-digit money) even when glued straight onto next 8-digit UID
    pair_re = re.compile(
        r"([1-3]\d{7})\s*(补发?|帮补|扣掉|扣除|撤销|扣)\s*(?:网费)?(\d{1,4}(?:\.\d+)?)\s*(?:元|块)?(?:网费)?(?=(?:[1-3]\d{7}|[^\d]|$))"
    )
    matches = list(pair_re.finditer(cleaned))
    if len(matches) < 2:
        return None
    pairs: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for m in matches:
        uid = m.group(1)
        verb = m.group(2)
        amt = m.group(3)
        money = f"-{amt}" if any(v in verb for v in ("扣", "撤销")) else amt
        if (uid, money) not in seen:
            seen.add((uid, money))
            pairs.append((uid, money, m.group(0)))
    distinct_uids = {p[0] for p in pairs}
    distinct_moneys = {p[1] for p in pairs}
    if len(distinct_uids) >= 2 and len(distinct_moneys) >= 2:
        return [
            PlannedAction(intent="yinxing_netfee_adjust", fields={"uid": u, "money": mo}, note=note)
            for u, mo, note in pairs
        ]
    return None


def _has_multiline_distinct_uid_rows(cleaned: str) -> tuple[bool, list[tuple[str, list[str]]]]:
    """Return (True, non_empty_lines_with_uids) when >=2 lines each carry distinct 8-digit UIDs."""
    raw_lines = [ln.strip() for ln in (cleaned or "").splitlines() if ln.strip()]
    if len(raw_lines) < 2:
        return False, []
    pairs = [(ln, _find_all_8digit_uids(ln)) for ln in raw_lines]
    uid_lines = [(ln, uids) for ln, uids in pairs if uids]
    distinct_uid_sets = {tuple(u) for _, u in uid_lines}
    return (len(uid_lines) >= 2 and len(distinct_uid_sets) >= 2), pairs


def _extract_quote_reply_cancel(cleaned: str) -> list[PlannedAction] | None:
    """Detect WeCom quote-reply cancel instructions like:
        万达店-小琳：
        25864279补一张4小时大厅包时卷（误点下机)
        把这个卷作废掉
    Never re-issue the quoted voucher; cancel the exact quoted voucher for that UID instead!
    """
    lines = [ln.strip() for ln in (cleaned or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    reply_ln = re.sub(r"[，,。!！?？\s]+$", "", lines[-1]).strip()
    if not _QUOTE_CANCEL_REPLY_RE.fullmatch(reply_ln):
        return None
    quoted_body = "\n".join(lines[:-1])
    q_uids = extract_clean_uids(None, quoted_body)
    q_acts = _extract_single_block_actions(quoted_body)
    q_coupon_act = next(
        (a for a in q_acts if a.intent in ("yinxing_issue_coupon", "yinxing_cancel_coupon")),
        None,
    )
    if q_coupon_act is None:
        return None
    kw = str(q_coupon_act.fields.get("coupon_name") or q_coupon_act.fields.get("coupon_keyword") or "").strip()
    qty = str(q_coupon_act.fields.get("quantity") or "1").strip()
    if not kw or kw.lower() in _INVALID_COUPON_NAMES:
        return None
    # Strip optional zone qualifier when cancelling (e.g. '4小时大厅包时券' -> '4小时券' matches '4小时上网券')
    m_hrs = re.search(r"(\d+(?:\.\d+)?|[一壹二两三四五六七八九十]+)\s*个?小时", kw)
    cancel_kw = f"{parse_cn_int(m_hrs.group(1), default=1)}小时券" if m_hrs else kw
    fields: dict[str, Any] = {"coupon_keyword": cancel_kw, "quantity": qty}
    if q_uids:
        fields["uid"] = q_uids
    return [PlannedAction(intent="yinxing_cancel_coupon", fields=fields, note=f"引用作废:{reply_ln}")]


def extract_composite_actions(text: str, *, branch_raw: str = "") -> list[PlannedAction]:
    """Deterministically detect 1..N Yinxing actions in a single sentence, preserving exact slots."""
    cleaned = split_glued_uid_amount(strip_at_mentions(text))
    if not cleaned:
        return []

    # Check WeCom quote-reply cancellation FIRST so quoted '补一张...券' is NEVER re-issued!
    quote_cancel = _extract_quote_reply_cancel(cleaned)
    if quote_cancel:
        return quote_cancel

    # Check multi-line & single-line glued different-UID / different-amount netfee batch FIRST
    multi_nf = _extract_multiline_distinct_netfee(cleaned) or _extract_inline_distinct_netfee(cleaned)
    if multi_nf:
        return order_actions_safely(multi_nf)

    # Check multi-line mixed-intent distinct-UID rows (e.g. '26035813扣一张饮品券\n26002580核销3张50卷补150')
    # Also supports bare-UID lines preceding a shared command (e.g. '25970452\n24810057各核销一张饮料券'):
    # collect pure bare-UID lines and apply the shared command to ALL of them cleanly!
    has_multi_uid_lines, line_pairs = _has_multiline_distinct_uid_rows(cleaned)
    if has_multi_uid_lines:
        per_line_actions: list[PlannedAction] = []
        pending_bare_uids: list[str] = []
        last_line_actions: list[PlannedAction] = []
        for ln, ln_uids in line_pairs:
            ln_acts = _extract_single_block_actions(ln, branch_raw=branch_raw)
            if ln_acts:
                if pending_bare_uids:
                    # Apply this shared command to every preceding bare-UID line first!
                    for bu in pending_bare_uids:
                        for tmpl in ln_acts:
                            per_line_actions.append(tmpl.model_copy(update={"fields": {**tmpl.fields, "uid": bu}}))
                    pending_bare_uids.clear()
                per_line_actions.extend(ln_acts)
                last_line_actions = ln_acts
            elif ln_uids and _BARE_UID_LINE_RE.fullmatch(ln.strip()):
                if last_line_actions and not any(
                    _extract_single_block_actions(nxt_ln, branch_raw=branch_raw)
                    for nxt_ln, _ in line_pairs[line_pairs.index((ln, ln_uids)) + 1 :]
                ):
                    # Trailing bare-UID lines inherit the preceding shared command
                    for bu in ln_uids:
                        for tmpl in last_line_actions:
                            per_line_actions.append(tmpl.model_copy(update={"fields": {**tmpl.fields, "uid": bu}}))
                else:
                    pending_bare_uids.extend(ln_uids)
        if per_line_actions:
            return order_actions_safely(per_line_actions)

    return _extract_single_block_actions(cleaned, branch_raw=branch_raw)


def _extract_single_block_actions(cleaned: str, *, branch_raw: str = "") -> list[PlannedAction]:
    """Parse 1..N Yinxing actions within a single coherent block/line."""
    uids = extract_clean_uids(None, cleaned)
    # Remove explicit parenthesized store tags like '（万象店）' before clause parsing
    work = re.sub(r"[（(【\[][^）)】\]]{1,12}店[）)】\]]", " ", cleaned)
    if branch_raw and branch_raw in work:
        work = work.replace(branch_raw, " ")
    # Mask 8-digit (and glued 16/24-digit) UIDs so they never collide with money/points numbers
    work = _mask_all_uids(work)

    found: list[tuple[int, PlannedAction]] = []

    # 0a) Shorthand coupon-cancel + netfee (supports Arabic & Chinese numerals + '各'):
    #     e.g. '核销一张20补20', '一张50补50', '核销四张50卷补200', '各扣两张五十券补一百'
    #     Negative lookahead blocks '核销一张20补5小时' from being misparsed as 5 yuan netfee!
    shorthand_exchange_re = re.compile(
        r"(?:各)?(?:核销|作废|扣除?|取消)?(?:一下|掉)?"
        rf"{_QTY_TOKEN}\s*[张个份]\s*"
        rf"(\d+(?:\.\d+)?|{_CN_MONEY_TOKEN})\s*(?:元|块)?(?:的)?(?:优惠)?(?:[券卷])?"
        rf"\s*(?:再|并)?补发?\s*(?:网费)?\s*(\d+(?:\.\d+)?|{_CN_MONEY_TOKEN})\s*(?:元|块)?(?:网费)?(?!\s*(?:小时|分钟|天|张|个|份|积分))"
    )
    for m in list(shorthand_exchange_re.finditer(work)):
        qty = parse_cn_int(m.group(1), default=1)
        face = parse_cn_money(m.group(2))
        topup = parse_cn_money(m.group(3))
        if not face or not topup:
            continue
        f_cancel: dict[str, Any] = {"coupon_keyword": face, "quantity": str(qty)}
        f_topup: dict[str, Any] = {"money": topup}
        if uids:
            f_cancel["uid"] = uids
            f_topup["uid"] = uids
        found.append((m.start(), PlannedAction(intent="yinxing_cancel_coupon", fields=f_cancel, note=m.group(0).strip())))
        found.append((m.start() + 1, PlannedAction(intent="yinxing_netfee_adjust", fields=f_topup, note=m.group(0).strip())))
        work = _strip_span(work, m.start(), m.end())

    # 0b) Shorthand WITHOUT explicit face value: '扣3张补150' / '核销2张补100'
    #     Only infer face value when topup / qty is a clean round denomination (e.g. 150/3 = 50, 100/2 = 50)
    shorthand_infer_re = re.compile(
        r"(?:核销|作废|扣除?)(?:一下|掉)?"
        rf"{_QTY_TOKEN}\s*张\s*"
        r"(?:再|并)?补发?\s*(?:网费)?\s*(\d+(?:\.\d+)?)\s*(?:元|块)?(?:网费)?(?!\s*(?:小时|分钟|天|张|个|份|积分))"
    )
    for m in list(shorthand_infer_re.finditer(work)):
        qty = parse_cn_int(m.group(1), default=1)
        topup = float(m.group(2))
        per = topup / max(1, qty)
        if qty >= 1 and per.is_integer() and int(per) in (5, 10, 15, 20, 25, 30, 50, 100, 200):
            f_cancel = {"coupon_keyword": str(int(per)), "quantity": str(qty)}
            f_topup = {"money": m.group(2)}
            if uids:
                f_cancel["uid"] = uids
                f_topup["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_cancel_coupon", fields=f_cancel, note=m.group(0).strip())))
            found.append((m.start() + 1, PlannedAction(intent="yinxing_netfee_adjust", fields=f_topup, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 0c) Dedicated Yinxing `?page=工具` member actions (matched BEFORE generic cancel_coupon so 抵扣券/请客/解绑 never misroute!)
    #     - 删除未使用的请客关联 -> yinxing_clear_treat
    #     - 会员解绑 (excluding 美团绑定/抖音绑定) -> yinxing_unbind_member
    #     - 清零抵扣券 (all) -> yinxing_clear_deduct_coupons
    #     - 选择清除抵扣券 (modal select / specific deduct_keyword) -> yinxing_select_clear_deduct_coupons
    clear_treat_re = re.compile(
        r"(?:删除|删掉?|清除|清掉?|取消|解除|重置)(?:一下)?(?:未使用的?)?请客(?:关联)?"
        r"|(?:未使用的?)?请客(?:关联)?(?:删除|删掉?|清除|清掉?|取消|重置)(?:一下)?"
    )
    for m in list(clear_treat_re.finditer(work)):
        fields = {}
        if uids:
            fields["uid"] = uids
        found.append((m.start(), PlannedAction(intent="yinxing_clear_treat", fields=fields, note=m.group(0).strip())))
        work = _strip_span(work, m.start(), m.end())

    if not re.search(r"(?:美团|抖音)\s*绑定", work):
        unbind_re = re.compile(
            r"(?:会员|微信|账号|账户)?(?:帮我?|麻烦|请)?(?:解绑|解除绑定)(?:一下|会员|微信|账号|账户)?"
        )
        for m in list(unbind_re.finditer(work)):
            fields = {}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_unbind_member", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    clear_all_deduct_re = re.compile(
        r"(?:把|将)?(?:全部|所有|卡里|里面)?(?:的)?抵扣[券卷](?:全部|全都|都)?(?:清零|清空|归零)(?:一下|掉)?"
        r"|(?:清零|清空|归零)(?:一下|掉)?(?:全部|所有|卡里|里面)?(?:的)?抵扣[券卷]"
        r"|(?:清除|清掉)(?:一下)?(?:全部|所有)(?:的)?抵扣[券卷]"
    )
    for m in list(clear_all_deduct_re.finditer(work)):
        fields = {}
        if uids:
            fields["uid"] = uids
        found.append((m.start(), PlannedAction(intent="yinxing_clear_deduct_coupons", fields=fields, note=m.group(0).strip())))
        work = _strip_span(work, m.start(), m.end())

    select_clear_deduct_re = re.compile(
        r"(?:选择清除|选择清掉|选清)(?:一下)?(?:那张|这张)?\s*[「\"“]?([^\s,，。；;」\"”]{0,16}抵扣[券卷]|[^\s,，。；;」\"”]{1,12})?[」\"”]?"
        r"|(?:把|将)?\s*[「\"“]?([^\s,，。；;的」\"”]{1,14})抵扣[券卷][」\"”]?\s*(?:选择清除|清除|清掉)(?:一下)?"
        r"|(?:清除|清掉|扣掉)(?:一下)?(?:那张|这张)?(?:(?:[一壹二两三四五六七八九十\d]+)[张个份])?\s*[「\"“]?([^\s,，。；;」\"”]{1,14})抵扣[券卷][」\"”]?"
    )
    for m in list(select_clear_deduct_re.finditer(work)):
        raw_kw = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        raw_kw = re.sub(r"^(?:的|之|里面|卡里|会员)+", "", raw_kw).strip()
        raw_kw = re.sub(r"(?:抵扣[券卷]|[券卷])$", "", raw_kw).strip()
        if raw_kw in ("全部", "所有", "全部的", "所有的", "一下", "掉"):
            # Explicit '全部/所有' maps to clear-all rather than partial select
            fields = {}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_clear_deduct_coupons", fields=fields, note=m.group(0).strip())))
        else:
            fields = {}
            if uids:
                fields["uid"] = uids
            if raw_kw and raw_kw not in ("抵扣", "券", "卷"):
                fields["deduct_keyword"] = normalize_coupon_text(raw_kw)
            found.append(
                (m.start(), PlannedAction(intent="yinxing_select_clear_deduct_coupons", fields=fields, note=m.group(0).strip()))
            )
        work = _strip_span(work, m.start(), m.end())

    # 1a) Ba-construction cancel coupons: 把那张10元网费赠送券作废一下 / 将两张50券核销 / 把id26503626早场卷清一下
    cancel_ba_re = re.compile(
        r"(?:把|将)\s*(?:id|ID|会员)?\s*(?:那|这|刚才的|错发的)?"
        rf"(?:{_QTY_TOKEN}\s*[张个份]|[张个份])?"
        r"\s*[「\"“]?"
        r"([^\s,，。；;券卷]{1,16}[券卷])"
        r"[」\"”]?\s*(?:核销|作废|废除|扣除?|取消|撤销|删掉?|消掉?|清除?|清掉?)(?:一下|掉)?"
    )
    for m in list(cancel_ba_re.finditer(work)):
        qty_tok = m.group(1)
        kw_raw = m.group(2)
        qty = parse_cn_int(qty_tok, default=1) if qty_tok else 1
        kw = normalize_coupon_text(kw_raw)
        if kw and kw.lower() not in _INVALID_COUPON_NAMES:
            fields: dict[str, Any] = {"coupon_keyword": kw, "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_cancel_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 1b) Verb-first cancel / write-off coupons: 核销一张100得20卷 / 扣一张饮料卷 / 扣张50的卷 / 扣掉果盘的卷 / 作废一张4小时券
    cancel_re = re.compile(
        r"(?:各)?(?:核销|作废|废除|扣除?|取消|撤销|删掉?|消掉?)(?:一下|掉)?"
        r"(?:刚才|刚刚)?(?:那个|这个|那|这)?"
        rf"(?:(?:{_QTY_TOKEN}\s*)?[张个份])?"
        r"\s*[「\"“]?"
        r"([^\s,，。；;券卷]{1,16}[券卷])"
        r"[」\"”]?"
    )
    for m in list(cancel_re.finditer(work)):
        qty_tok = m.group(1)
        kw_raw = m.group(2)
        qty = parse_cn_int(qty_tok, default=1) if qty_tok else 1
        kw = normalize_coupon_text(kw_raw)
        if kw:
            fields = {"coupon_keyword": kw, "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_cancel_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 1c) Quoted or bare-keyword cancel coupon WITHOUT literal '券/卷':
    #     e.g. '核销「20」 补5小时', '核销20补五小时', '核销一张20补5小时', '核销通宵', '扣一张20补5小时'
    cancel_quoted_re = re.compile(
        r"(?:各)?(?:核销|作废|废除|扣除?|取消|撤销|删掉?|消掉?)(?:一下|掉)?"
        r"(?:那|这)?"
        rf"(?:{_QTY_TOKEN}\s*[张个份])?"
        r"\s*[「\"“【\[]"
        r"([^\s,，。；;」\"”】\]]{1,18})"
        r"[」\"”】\]]"
    )
    for m in list(cancel_quoted_re.finditer(work)):
        qty_tok = m.group(1)
        kw_raw = m.group(2)
        if any(w in kw_raw for w in ("所有", "全部", "积分")):
            continue
        qty = parse_cn_int(qty_tok, default=1) if qty_tok else 1
        kw = normalize_coupon_text(kw_raw)
        if kw:
            fields = {"coupon_keyword": kw, "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_cancel_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    _ZONE_PREFIX = r"(?:全区域|全场|大厅|包间|包厢|黑房|VIP|vip|单人|双人|五连|畅享)?"
    _BARE_COUPON_SPEC = (
        rf"({_ZONE_PREFIX}(?:{_QTY_TOKEN}\s*(?:个)?\s*小时|通宵|夜机|包夜|早包|早鸟|早机|包早|包天|饮品|饮料))"
        r"|(\d+(?:\.\d+)?)\s*(?:元|块)?(?!\s*(?:(?:个)?小时|分钟|天|网费|积分|张|个|份))"
    )
    # Bare cancel ONLY for 核销/作废/废除/取消 (NOT bare '撤销130' which means reverse/deduct 130 yuan netfee!)
    cancel_bare_re = re.compile(
        r"(?:各)?(?:核销|作废|废除|取消)(?:一下|掉)?"
        r"(?:那|这)?"
        rf"(?:{_QTY_TOKEN}\s*[张个份])?\s*"
        rf"(?:{_BARE_COUPON_SPEC})"
    )
    for m in list(cancel_bare_re.finditer(work)):
        qty_tok = m.group(1)
        kw_raw = m.group(2) or m.group(4) or ""
        if not kw_raw or any(w in kw_raw for w in ("所有", "全部")):
            continue
        qty = parse_cn_int(qty_tok, default=1) if qty_tok else 1
        kw = normalize_coupon_text(kw_raw)
        if kw:
            fields = {"coupon_keyword": kw, "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_cancel_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    cancel_deduct_qty_re = re.compile(
        r"(?:各)?扣除?(?:一下|掉)?"
        rf"{_QTY_TOKEN}\s*[张个份]\s*"
        rf"(?:{_BARE_COUPON_SPEC})"
    )
    for m in list(cancel_deduct_qty_re.finditer(work)):
        qty_tok = m.group(1)
        kw_raw = m.group(2) or m.group(4) or ""
        if not kw_raw:
            continue
        qty = parse_cn_int(qty_tok, default=1)
        kw = normalize_coupon_text(kw_raw)
        if kw:
            fields = {"coupon_keyword": kw, "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_cancel_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 1d) Suffix-only coupon clear without leading '把/将' (e.g. '这个会员码的包夜卷清除一下', '早场卷清一下')
    cancel_suffix_re = re.compile(
        r"(?:那|这|会员码的?|卡里的?|账号里的?|账户里的?|他的?|她的?)?"
        rf"(?:(?:{_QTY_TOKEN}\s*)?[张个份])?"
        r"\s*[「\"“]?"
        r"([^\s,，。；;的券卷]{1,14}[券卷])"
        r"[」\"”]?\s*(?:清除?|清掉?|核销|作废|废除|取消|撤销|删掉?|消掉?)(?:一下|掉)?"
    )
    for m in list(cancel_suffix_re.finditer(work)):
        qty_tok = m.group(1)
        kw_raw = m.group(2)
        if any(w in kw_raw for w in ("所有", "全部", "过期")):
            continue
        qty = parse_cn_int(qty_tok, default=1) if qty_tok else 1
        kw = normalize_coupon_text(kw_raw)
        if kw and kw != "券":
            fields = {"coupon_keyword": kw, "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_cancel_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 2a) Issue / re-issue explicit coupons: 补一张畅享单人包的包天卷 / 再给补一张7折餐食券 / 发两张4小时的券
    #     Supports compound verbs ('再给补', '帮发') and rejects netfee-complaint prose like '补29.8上机使用优惠卷扣网费了'!
    issue_re = re.compile(
        r"(?:再|并|顺便|同时)?(?:帮我?|麻烦|请)?(?:再)?(?:给)?(?:补发|发放|发|补|赠送|送|给)(?:一下|放)?"
        rf"(?:(?:{_QTY_TOKEN}\s*)?[张个份])?"
        r"\s*[「\"“]?"
        r"([^\s,，。；;券卷]{1,18}[券卷])"
        r"[」\"”]?"
    )
    _VALID_NUM_COUPON_START_RE = re.compile(
        r"^\d+(?:\.\d+)?\s*(?:元|块|折|小时|分钟|天|得|送|满|抵|代|到|[-—~～]\d|的?[券卷])"
    )
    for m in list(issue_re.finditer(work)):
        qty_tok = m.group(1)
        cname_raw = m.group(2)
        qty = parse_cn_int(qty_tok, default=1) if qty_tok else 1
        cname = cname_raw.replace("卷", "券").strip()
        cname = re.sub(r"^(?:的|之)", "", cname).strip()
        # Strip accidental stacked verb+measure prefix (e.g. '再给' + '补一张7折餐食券' -> '7折餐食券')
        cname = re.sub(rf"^(?:补发?|发放?|送)?(?:{_QTY_TOKEN}\s*)?[张个份]", "", cname).strip()
        cname = re.sub(r"的券$", "券", cname)
        # Guard against netfee-reason prose starting with decimal/amount (e.g. '29.8上机使用优惠券' from '补29.8上机使用优惠卷扣网费了')!
        if re.match(r"^\d", cname) and not _VALID_NUM_COUPON_START_RE.match(cname):
            continue
        if any(w in cname for w in ("使用优惠券", "忘记", "扣网费", "没用")):
            continue
        if cname and cname != "券":
            fields = {"coupon_name": cname, "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_issue_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 2b) Duration voucher without '券' word (supports OCR '各'->'名' & bare '补个6小时'):
    #     Negative lookahead `(?!\s*(?:的)?网费)` ensures '补两个小时网费59.6' stays netfee, NOT a 2-hour coupon!
    dur_coupon_re = re.compile(
        r"(?:(?:再|并|顺便|同时|和|加|带)?[各名]?(?:给)?(?:补发|发放|发|补|送)(?:一下)?"
        rf"(?:(?:{_QTY_TOKEN}\s*)?[张个份])?|(?:和|加|再|并|带)\s*{_QTY_TOKEN}\s*[张个份])\s*"
        rf"({_ZONE_PREFIX}){_QTY_TOKEN}\s*(?:个)?\s*小时(?:包时|时长)?(?!\s*(?:的)?网费)"
    )
    for m in list(dur_coupon_re.finditer(work)):
        qty_tok = m.group(1) or m.group(2)
        qty = parse_cn_int(qty_tok, default=1) if qty_tok else 1
        zone_prefix = (m.group(3) or "").strip()
        hrs = parse_cn_int(m.group(4), default=0)
        if hrs > 0:
            fields = {"coupon_name": f"{zone_prefix}{hrs}小时券", "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_issue_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 2c) Overnight / morning / package / drink voucher without literal '券' word (verb-led OR conjunction-led, supports '补个包夜'):
    #     e.g. '补通宵', '补个包夜', '补夜机', '补早包', '补早鸟', '补早机', '发两张包夜', '和6个夜机', '送一张饮品'
    pkg_coupon_re = re.compile(
        r"(?:(?:再|并|顺便|同时|和|加|带)?[各名]?(?:补发|发放|发|补|赠送|送|给)(?:一下)?"
        rf"(?:(?:{_QTY_TOKEN}\s*)?[张个份杯])?|(?:和|加|再|并|带)\s*{_QTY_TOKEN}\s*[张个份杯])\s*"
        rf"({_ZONE_PREFIX}(?:通宵|夜机|包夜|早包|早鸟|早机|包早|包天|饮品|饮料))(?!\s*(?:网费|积分|元|块))"
    )
    for m in list(pkg_coupon_re.finditer(work)):
        qty_tok = m.group(1) or m.group(2)
        qty = parse_cn_int(qty_tok, default=1) if qty_tok else 1
        pkg_name = (m.group(3) or "").strip()
        if pkg_name:
            cname = pkg_name if pkg_name.endswith("券") else f"{pkg_name}券"
            fields = {"coupon_name": cname, "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_issue_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 2d) Bare promo-pair voucher without literal '券/卷' (e.g. '补99代600', '发一张100得20', '补58得118')
    promo_issue_re = re.compile(
        r"(?:再|并|顺便|同时)?[各名]?(?:补发|发放|发|补|赠送|送|给)(?:一下)?"
        rf"(?:{_QTY_TOKEN}\s*[张个份])?\s*"
        r"(\d{1,4}\s*(?:得|送|满|抵|代)\s*\d{1,4})(?!\s*网费)"
    )
    for m in list(promo_issue_re.finditer(work)):
        qty = parse_cn_int(m.group(1), default=1) if m.group(1) else 1
        pname = re.sub(r"\s+", "", m.group(2))
        if pname:
            fields = {"coupon_name": f"{pname}券", "quantity": str(qty)}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_issue_coupon", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 3) Points adjust (zero all / set / deduct / add / refund): 扣掉全部积分 / 扣3000积分 / 退回1500积分 / 补200积分 / 积分改成500
    pts_zero_re = re.compile(r"(?:扣除?|扣掉|清零|清空|消掉?)(?:掉)?(?:所有|全部)(?:的)?积分|积分(?:清零|清空)")
    pts_set_re = re.compile(r"(?:积分(?:改一下|改成|改为|修改为|调成|调为|设为)|(?:修改|改)积分(?:为|成)?)\s*(\d{1,9})")
    pts_deduct_re = re.compile(rf"(?:扣除?|减掉?|消掉?|扣掉)\s*{_POINTS_NUM_TOKEN}\s*(?:点|个)?积分")
    pts_add_re = re.compile(rf"(?:补发?|加|送|赠送?|充|增加|退回|返还|退还|补回|恢复)\s*{_POINTS_NUM_TOKEN}\s*(?:点|个)?积分")
    for m in list(pts_zero_re.finditer(work)):
        fields = {"target_points": "0"}
        if uids:
            fields["uid"] = uids
        found.append((m.start(), PlannedAction(intent="yinxing_points_adjust", fields=fields, note=m.group(0).strip())))
        work = _strip_span(work, m.start(), m.end())
    for m in list(pts_set_re.finditer(work)):
        fields = {"target_points": m.group(1)}
        if uids:
            fields["uid"] = uids
        found.append((m.start(), PlannedAction(intent="yinxing_points_adjust", fields=fields, note=m.group(0).strip())))
        work = _strip_span(work, m.start(), m.end())
    for m in list(pts_deduct_re.finditer(work)):
        pts_val = parse_points_number(m.group(1), m.group(2))
        fields = {"points_delta": f"-{pts_val}"}
        if uids:
            fields["uid"] = uids
        found.append((m.start(), PlannedAction(intent="yinxing_points_adjust", fields=fields, note=m.group(0).strip())))
        work = _strip_span(work, m.start(), m.end())
    for m in list(pts_add_re.finditer(work)):
        pts_val = parse_points_number(m.group(1), m.group(2))
        fields = {"points_delta": f"+{pts_val}"}
        if uids:
            fields["uid"] = uids
        found.append((m.start(), PlannedAction(intent="yinxing_points_adjust", fields=fields, note=m.group(0).strip())))
        work = _strip_span(work, m.start(), m.end())

    # 4) Update member level: 改一下临时会员 / 改成临时卡 / 改星河会员 / 改成黄金会员 / 改成女宾卡 / 修改等级为钻石
    lvl_re = re.compile(
        r"(?:再|并|顺便|同时)?(?:改一下|修改一下|修改等级为?|改等级为?|改会员等级为?|改成|改为|调成|调为|修改为|升级到|升到|调到|改)\s*"
        r"[「\"“]?(临时会员|临时卡|普通会员|青铜会员|白银会员|黄金会员|铂金会员|白金会员|钻石会员|黑金会员|黑钻会员|星耀会员|至尊会员|王者会员|超级会员|女宾卡|"
        r"[一二三四五六七八九十\d]星会员|"
        r"(?:临时|普通|青铜|白银|黄金|铂金|白金|钻石|黑金|黑钻|星耀|至尊|王者|VIP|vip|V\d|女宾)[\u4e00-\u9fffA-Za-z0-9]{0,6}(?:会员|等级|卡)?|"
        r"(?!一下|个|这个|那个|我的|他的|她的|客户|顾客)[\u4e00-\u9fff]{2,4}会员)[」\"”]?",
        re.IGNORECASE,
    )
    for m in list(lvl_re.finditer(work)):
        target_lvl = m.group(1).strip()
        if target_lvl and not target_lvl.isdigit():
            fields = {"target_level": target_lvl}
            if uids:
                fields["uid"] = uids
            found.append((m.start(), PlannedAction(intent="yinxing_update_level", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 4b) Clear netfee balances (清除本金 + 扣除全部赠送):
    #     - '网费清空' / '清空网费' / '清零网费' / '清空本金和赠送' -> yinxing_clear_netfee(clear_scope='all')
    #     - '清除本金' / '清除20本金' -> yinxing_clear_netfee(clear_scope='principal'[, principal_amount='20'])
    #     - '扣除全部赠送' / '清空赠送' -> yinxing_clear_netfee(clear_scope='gift')
    clear_all_re = re.compile(
        r"(?:网费(?:全部|全都|都|一起)?(?:清空|清零|归零)"
        r"|(?:清空|清零|归零|扣完)(?:掉)?(?:所有|全部|这里|卡里|里面)?(?:的)?(?:网费|余额)"
        r"|(?:本金|本机)(?:和|与|及|跟)?赠送(?:一起|全部|都)?(?:清空|清零|清除|扣除)"
        r"|(?:清空|清零|清除)(?:本金|本机)(?:和|与|及|跟)?(?:扣除全部)?赠送)"
    )
    clear_principal_amt_re = re.compile(
        r"(?:清除|扣除?|清掉?)(?:一下)?\s*(\d+(?:\.\d+)?)\s*(?:元|块)?(?:的)?本金"
        r"|(?:清除|扣除?)本金\s*(\d+(?:\.\d+)?)\s*(?:元|块)?"
    )
    clear_principal_all_re = re.compile(
        r"(?:清除|清空|清零)(?:掉)?(?:所有|全部)?(?:的)?本金|本金(?:全部|都)?(?:清除|清空|清零)"
    )
    clear_gift_all_re = re.compile(
        r"(?:扣除?|扣掉|清空|清零|清除)(?:掉)?(?:所有|全部)(?:的)?赠送(?:网费)?|赠送(?:网费)?(?:全部|都)?(?:清空|清零|扣除)"
    )
    matched_clear_all = False
    for m in list(clear_all_re.finditer(work)):
        matched_clear_all = True
        fields = {"clear_scope": "all"}
        if uids:
            fields["uid"] = uids
        found.append((m.start(), PlannedAction(intent="yinxing_clear_netfee", fields=fields, note=m.group(0).strip())))
        work = _strip_span(work, m.start(), m.end())

    if not matched_clear_all:
        has_p_all = list(clear_principal_all_re.finditer(work))
        has_g_all = list(clear_gift_all_re.finditer(work))
        if has_p_all and has_g_all:
            start_pos = min(has_p_all[0].start(), has_g_all[0].start())
            fields = {"clear_scope": "all"}
            if uids:
                fields["uid"] = uids
            found.append((start_pos, PlannedAction(intent="yinxing_clear_netfee", fields=fields, note="清除本金+扣除全部赠送")))
            for m in has_p_all + has_g_all:
                work = _strip_span(work, m.start(), m.end())
        else:
            for m in list(clear_principal_amt_re.finditer(work)):
                amt = m.group(1) or m.group(2)
                if amt:
                    fields = {"clear_scope": "principal", "principal_amount": amt}
                    if uids:
                        fields["uid"] = uids
                    found.append((m.start(), PlannedAction(intent="yinxing_clear_netfee", fields=fields, note=m.group(0).strip())))
                    work = _strip_span(work, m.start(), m.end())
            for m in list(clear_principal_all_re.finditer(work)):
                fields = {"clear_scope": "principal"}
                if uids:
                    fields["uid"] = uids
                found.append((m.start(), PlannedAction(intent="yinxing_clear_netfee", fields=fields, note=m.group(0).strip())))
                work = _strip_span(work, m.start(), m.end())
            for m in list(clear_gift_all_re.finditer(work)):
                fields = {"clear_scope": "gift"}
                if uids:
                    fields["uid"] = uids
                found.append((m.start(), PlannedAction(intent="yinxing_clear_netfee", fields=fields, note=m.group(0).strip())))
                work = _strip_span(work, m.start(), m.end())

    # 5) Netfee adjust (add or deduct): supports '撤销130' (reverse netfee without 券/张) & Chinese money ('补两百')!
    netfee_deduct_re = re.compile(
        rf"(?:各?扣掉|各?扣除|减去|撤销|各?扣)\s*(\d+(?:\.\d+)?|{_CN_MONEY_TOKEN})\s*(?:元|块(?:钱)?)?(?:网费)?(?!\s*(?:小时|分钟|天|张|个|份|积分|点积分|[\u4e00-\u9fff0-9]{{0,6}}[券卷]))"
    )
    netfee_add_re = re.compile(
        rf"(?:(?:再|并|顺便|同时)?(?:各?补发|帮补|各?补|赠送?|送|充|返还?|反|出红奖励|五杀奖励|奖励)\s*(?:一下)?\s*(?:网费)?\s*(\d+(?:\.\d+)?|{_CN_MONEY_TOKEN})\s*(?:元|块(?:钱)?)?(?:的)?(?:网费)?(?!\s*(?:小时|分钟|天|张|个|份|积分|点积分)))"
        rf"|(?:发\s*(\d+(?:\.\d+)?|{_CN_MONEY_TOKEN})\s*(?:元|块(?:钱)?)?\s*网费(?!\s*[\u4e00-\u9fff0-9]{{0,6}}[券卷]))"
        r"|(?:(?<![\d.])(\d{1,4}(?:\.\d+)?)\s*(?:元|块(?:钱)?)?\s*网费(?!\s*[\u4e00-\u9fff0-9]{0,6}[券卷]))"
        r"|(?:网费\s*(\d{1,4}(?:\.\d+)?)\s*(?:元|块)?(?!\s*(?:小时|分钟|天|张|个|份|积分|[\u4e00-\u9fff0-9]{0,6}[券卷])))"
    )
    for m in list(netfee_deduct_re.finditer(work)):
        amt = parse_cn_money(m.group(1))
        if not amt:
            continue
        fields = {"money": f"-{amt}"}
        if uids:
            fields["uid"] = uids
        found.append((m.start(), PlannedAction(intent="yinxing_netfee_adjust", fields=fields, note=m.group(0).strip())))
        work = _strip_span(work, m.start(), m.end())
    for m in list(netfee_add_re.finditer(work)):
        amt = parse_cn_money(m.group(1) or m.group(2) or m.group(3) or m.group(4) or "")
        if amt:
            fields = {"money": amt}
            if uids:
                fields["uid"] = uids
            # Capture parenthesized remark like '（活动）' / '（黑屏）' / '（好评）' or known keywords
            m_paren_rem = re.search(r"[（(]([\u4e00-\u9fffA-Za-z0-9]{1,16})[）)]?", cleaned[m.end() :] if m.end() < len(cleaned) else "")
            if m_paren_rem and "店" not in m_paren_rem.group(1):
                fields["remark"] = m_paren_rem.group(1)
            elif "出红奖励" in cleaned:
                fields["remark"] = "出红奖励"
            elif "老带新" in cleaned:
                fields["remark"] = "老带新"
            elif "停车费" in cleaned:
                fields["remark"] = "停车费"
            elif "打车费" in cleaned or "打车" in cleaned:
                fields["remark"] = "打车费"
            elif "机器故障" in cleaned:
                fields["remark"] = "机器故障"
            elif "电脑重启" in cleaned:
                fields["remark"] = "电脑重启"
            elif "电脑问题" in cleaned:
                fields["remark"] = "电脑问题"
            elif "每日活动" in cleaned:
                fields["remark"] = "每日活动"
            elif "奖励" in cleaned:
                rm = re.search(r"([\u4e00-\u9fffA-Za-z0-9]{0,6}奖励)", cleaned)
                if rm:
                    fields["remark"] = rm.group(1)
            found.append((m.start(), PlannedAction(intent="yinxing_netfee_adjust", fields=fields, note=m.group(0).strip())))
            work = _strip_span(work, m.start(), m.end())

    # 5b) Implicit channel/remark + amount shorthand right after UID (e.g. '26226165 探探糖238@许太仁', '26226165 美团68')
    if uids and not found and not COUPON_HINT_RE.search(work) and "积分" not in work:
        bare_label_netfee_re = re.compile(
            r"(?:^|\s)([\u4e00-\u9fff]{2,8})\s*(\d{1,4}(?:\.\d+)?)\s*(?:元|块)?(?!\s*(?:小时|分钟|天|张|个|份|积分|号机?|座|楼|室|次|星|折))"
        )
        _NON_NETFEE_LABELS = ("查询", "查一下", "帮查", "怎么", "为什么", "机器", "电脑", "机位", "座位", "房间", "包间", "改一下", "修改", "改成", "改为", "升级", "退单", "退款", "核销", "作废", "请客", "解绑")
        for m in list(bare_label_netfee_re.finditer(work)):
            lbl = m.group(1).strip()
            amt_s = m.group(2).strip()
            if any(bad in lbl for bad in _NON_NETFEE_LABELS) or lbl.endswith("店"):
                continue
            try:
                val_f = float(amt_s)
            except ValueError:
                continue
            if 0 < val_f <= _MAX_SAFE_SINGLE_NETFEE:
                fields = {"uid": uids, "money": amt_s, "remark": lbl}
                found.append((m.start(), PlannedAction(intent="yinxing_netfee_adjust", fields=fields, note=m.group(0).strip())))
                work = _strip_span(work, m.start(), m.end())
                break

    # 5c) Game-achievement reward without explicit yuan amount -> default 10 yuan netfee!
    #     e.g. '百万撤离奖励没到账，麻烦补一下。' -> money='10', remark='百万撤离奖励' (NEVER 100000/1000000!)
    if not any(a.intent == "yinxing_netfee_adjust" for _, a in found):
        m_gr = _GAME_REWARD_RE.search(work)
        if m_gr and _GAME_REWARD_REQUEST_CUE_RE.search(cleaned):
            gr_name = m_gr.group(1)
            rem = gr_name if gr_name.endswith("奖励") else f"{gr_name}奖励"
            fields = {"money": "10", "remark": rem}
            if uids:
                fields["uid"] = uids
            found.append((m_gr.start(), PlannedAction(intent="yinxing_netfee_adjust", fields=fields, note=f"游戏奖励默认补10({rem})")))
            work = _strip_span(work, m_gr.start(), m_gr.end())

    # 6) Member info query (read-only)
    if not found and any(k in cleaned for k in ("查会员", "会员信息", "查一下等级", "查等级", "查余额", "查积分")):
        fields = {}
        if uids:
            fields["uid"] = uids
        found.append((0, PlannedAction(intent="yinxing_member_info", fields=fields, note="查询会员信息")))

    found.sort(key=lambda item: item[0])
    actions = [act for _, act in found]
    return order_actions_safely(actions)


def _action_execution_priority(action: PlannedAction) -> int:
    """Enforce deduction/cancellation BEFORE top-up/grant/upgrade so failures abort safely."""
    intent = action.intent
    if intent == "yinxing_cancel_coupon":
        return 10
    if intent == "yinxing_clear_treat":
        return 11
    if intent in ("yinxing_clear_deduct_coupons", "yinxing_select_clear_deduct_coupons"):
        return 12
    if intent == "yinxing_unbind_member":
        return 14
    if intent == "yinxing_points_adjust":
        delta = str(action.fields.get("points_delta") or "").strip()
        target = str(action.fields.get("target_points") or "").strip()
        if delta.startswith("-") or target == "0":
            return 15
        return 45
    if intent == "yinxing_clear_netfee":
        return 18
    if intent == "yinxing_netfee_adjust":
        money = str(action.fields.get("money") or "").strip()
        if money.startswith("-"):
            return 20
        return 30
    if intent == "yinxing_issue_coupon":
        return 40
    if intent == "yinxing_update_level":
        return 50
    if intent == "yinxing_member_info":
        return 5
    return 60


def order_actions_safely(actions: list[PlannedAction]) -> list[PlannedAction]:
    """Stable-sort composite actions so deductions/cancellations ALWAYS run before grants/top-ups."""
    if len(actions) <= 1:
        return list(actions)
    return sorted(actions, key=_action_execution_priority)


def deduplicate_actions(actions: list[PlannedAction]) -> list[PlannedAction]:
    """Drop exact duplicate planned actions inside one message (2nd defense against OCR-jitter double top-up)."""
    out: list[PlannedAction] = []
    seen: set[tuple[str, ...]] = set()
    for a in actions:
        f = a.fields
        sig = (
            a.intent,
            str(f.get("uid") or "").strip(),
            str(f.get("money") or "").strip(),
            str(f.get("coupon_keyword") or "").strip(),
            str(f.get("coupon_name") or "").strip(),
            str(f.get("quantity") or "").strip(),
            str(f.get("target_level") or "").strip(),
            str(f.get("points_delta") or "").strip(),
            str(f.get("target_points") or "").strip(),
            str(f.get("clear_scope") or "").strip(),
            str(f.get("principal_amount") or "").strip(),
            str(f.get("deduct_keyword") or "").strip(),
        )
        if sig not in seen:
            seen.add(sig)
            out.append(a)
    return out


def expand_multi_uid_actions(actions: list[PlannedAction]) -> list[PlannedAction]:
    """Expand single-UID Yinxing actions (cancel/issue coupon, level, points) when multiple 8-digit UIDs are given.

    Yinxing Web's netfee endpoint natively supports comma-separated multi-UID batch top-ups (same amount),
    but its coupon / level / points pages accept ONE uid per operation.
    """
    expanded: list[PlannedAction] = []
    for act in actions:
        if act.intent in SINGLE_UID_ACTIONS:
            uids = _find_all_8digit_uids(str(act.fields.get("uid") or ""))
            if len(uids) >= 2:
                for u in uids:
                    nf = {**act.fields, "uid": u}
                    expanded.append(act.model_copy(update={"fields": nf}))
                continue
        expanded.append(act)
    return expanded


def sanitize_action_fields(action: PlannedAction, raw_text: str) -> PlannedAction:
    """Clean UIDs, normalize numerals & coupon wording, and strip @mentions from remark fields."""
    fields = dict(action.fields)
    if action.intent.startswith("yinxing_"):
        clean_uid = extract_clean_uids(fields.get("uid"), fallback_text=raw_text)
        # Hard anti-hallucination guard: if raw_text explicitly contains 8-digit UID(s) (e.g. '26036161扣两张50的卷补100'),
        # NEVER allow 7B to leak an unrelated previous customer's UID (e.g. '26012825') from recent_context!
        # Check literal substring membership so glued pairs like '27895784补3027895788补15' keep BOTH real UIDs.
        cleaned_raw = strip_at_mentions(raw_text) if raw_text else ""
        if cleaned_raw and clean_uid and re.search(r"\d{8}", cleaned_raw):
            kept = [u for u in clean_uid.split(",") if u in cleaned_raw]
            if kept:
                clean_uid = ",".join(kept)
            else:
                text_uids = _find_all_8digit_uids(cleaned_raw)
                if text_uids:
                    clean_uid = ",".join(text_uids)
        if clean_uid:
            fields["uid"] = clean_uid
        elif "uid" in fields:
            fields.pop("uid", None)

    if action.intent == "yinxing_cancel_coupon":
        if fields.get("coupon_keyword"):
            ckw = normalize_coupon_text(str(fields["coupon_keyword"]))
            if not ckw or ckw.lower() in _INVALID_COUPON_NAMES:
                fields.pop("coupon_keyword", None)
            else:
                fields["coupon_keyword"] = ckw
        qty = parse_cn_int(fields.get("quantity"), default=1)
        fields["quantity"] = str(max(1, qty))

    elif action.intent == "yinxing_issue_coupon":
        if fields.get("coupon_name"):
            cname = str(fields["coupon_name"]).replace("卷", "券").strip()
            cname = re.sub(r"^(?:的|之)", "", cname).strip()
            # Reject bogus placeholder coupon names like '1', '一张', '1张券', '这个', '同上' (e.g. '28228357这个也发一张')
            is_bogus_tiny_num = (
                cname.isdigit()
                and int(cname) <= 3
                and f"{cname}元" not in raw_text
                and f"{cname}块" not in raw_text
            )
            is_bogus_qty_voucher = bool(
                re.fullmatch(r"(?:\d+|[一壹二两三四五六七八九十])[张个份](?:的)?(?:优惠)?[券卷]?", cname)
            )
            if not cname or cname.lower() in _INVALID_COUPON_NAMES or is_bogus_tiny_num or is_bogus_qty_voucher:
                fields.pop("coupon_name", None)
            else:
                fields["coupon_name"] = cname
        qty = parse_cn_int(fields.get("quantity"), default=1)
        fields["quantity"] = str(max(1, qty))

    elif action.intent == "yinxing_netfee_adjust":
        cleaned_raw = strip_at_mentions(raw_text)
        # If customer asked for '补一个小时网费 / 加1小时网费' without giving a yuan amount,
        # strip any guessed money (e.g. '1' from '1小时') so the bot naturally asks how many yuan to add!
        # Keep money when an explicit yuan amount IS present (e.g. '补两个小时网费59.6' or '补1小时网费10元').
        if (
            cleaned_raw
            and re.search(r"[一壹二两三四五六七八九十\d]+\s*个?小时\s*(?:的)?网费", cleaned_raw)
            and not re.search(r"\d+(?:\.\d+)?\s*(?:元|块)|网费\s*\d+(?:\.\d+)?", cleaned_raw)
        ):
            fields.pop("money", None)
        if fields.get("money") is not None:
            raw_m = str(fields["money"]).strip()
            # Reject comma-separated multi-amounts like '88,-9' so risk guard / multi-line splitter handles it
            if "," not in raw_m and "，" not in raw_m:
                m_num = re.search(r"-?\d+(?:\.\d+)?", raw_m)
                if m_num:
                    fields["money"] = m_num.group(0)
                else:
                    val = parse_cn_int(raw_m, default=0)
                    if val:
                        fields["money"] = str(val)
                    else:
                        fields.pop("money", None)
        # Anti-'百万撤离' hallucination: if message mentions 百万撤离/千万撤离 and LLM guessed >=10000 yuan, default to 10 yuan!
        if cleaned_raw and re.search(r"(?:百万|千万)撤离", cleaned_raw):
            try:
                cur_m = float(str(fields.get("money") or "0"))
            except ValueError:
                cur_m = 0.0
            if cur_m <= 0 or cur_m >= 10000:
                fields["money"] = "10"
                fields.setdefault("remark", "百万撤离奖励")
        if fields.get("remark"):
            rem = strip_at_mentions(str(fields["remark"])).strip()
            if rem:
                fields["remark"] = rem
            else:
                fields.pop("remark", None)

    elif action.intent == "yinxing_points_adjust":
        if fields.get("points_delta") is not None:
            raw_d = str(fields["points_delta"]).strip()
            m_d = re.search(r"[+-]?\d+", raw_d)
            if m_d:
                fields["points_delta"] = m_d.group(0)
        if fields.get("target_points") is not None:
            raw_t = str(fields["target_points"]).strip()
            m_t = re.search(r"\d+", raw_t)
            if m_t:
                fields["target_points"] = m_t.group(0)

    elif action.intent == "yinxing_select_clear_deduct_coupons":
        if fields.get("deduct_keyword"):
            dk = normalize_coupon_text(str(fields["deduct_keyword"]))
            dk = re.sub(r"抵扣[券卷]$", "", dk).strip()
            if dk and dk not in ("全部", "所有", "抵扣", "券", "卷"):
                fields["deduct_keyword"] = dk
            else:
                fields.pop("deduct_keyword", None)

    return action.model_copy(update={"fields": fields})


def validate_composite_risk(actions: list[PlannedAction], raw_text: str = "") -> str | None:
    """Run single & cross-action business risk checks before executing any plan.

    Returns an escalation reason string if risky/ambiguous, or None if safe to proceed.
    """
    cleaned = strip_at_mentions(raw_text)

    # 1) Wildcard '核销所有券 / 清空所有券 / 全部券' MUST escalate unless text explicitly says '抵扣券'!
    #    ('清零抵扣券' only zeroes deduct coupons and must NEVER silently substitute for clearing all regular coupons!)
    if cleaned and ALL_COUPONS_RE.search(cleaned) and not (
        "抵扣" in cleaned and any(a.intent == "yinxing_clear_deduct_coupons" for a in actions)
    ):
        return "涉及「核销/清空所有优惠券」（非特指抵扣券），无法自动校验明细与总额，已拦截转人工核实！"
    if cleaned and "抵扣" not in cleaned and any(
        a.intent in ("yinxing_clear_deduct_coupons", "yinxing_select_clear_deduct_coupons") for a in actions
    ):
        return "消息未明确提及「抵扣券」，防止误用清零抵扣券工具处理普通优惠券，已拦截转人工核实！"
    if cleaned and ALL_NETFEE_CLEAR_RE.search(cleaned) and not any(
        a.intent == "yinxing_clear_netfee" for a in actions
    ):
        return "涉及「网费清空/清零」，需改走清空网费流程（清除本金+扣除全部赠送），已拦截防止误扣固定金额！"
    for a in actions:
        if a.intent == "yinxing_cancel_coupon" and any(
            w in str(a.fields.get("coupon_keyword") or "") for w in ("所有", "全部")
        ):
            return "涉及「核销所有/全部优惠券」，无法自动校验明细与总额，已拦截转人工核实！"

    # 1b) Voucher-type conversion ('抵扣卷改通用') & cross-store/cross-UID transfer ('沙井转到华强', '26327639转到26190602')
    if cleaned and _VOUCHER_CONVERT_RE.search(cleaned):
        return "涉及「抵扣券改通用」，需人工核实原券面额并手工更换，已拦截转人工！"
    if cleaned and _TRANSFER_RE.search(cleaned):
        return "涉及跨门店/跨账号转移，需人工核实双方门店与账号信息，已拦截转人工！"

    # 1c) Multi-line orphaned/truncated UID row (e.g. '永劫无间比赛参与奖25484711 25484711..\n冠军25523405补100')
    has_multi_uid_lines, line_pairs = _has_multiline_distinct_uid_rows(cleaned)
    if has_multi_uid_lines and actions:
        action_uids: set[str] = set()
        for a in actions:
            action_uids.update(_find_all_8digit_uids(str(a.fields.get("uid") or "")))
        for ln, ln_uids in line_pairs:
            if not ln_uids:
                continue
            ln_acts = _extract_single_block_actions(ln)
            if (
                not ln_acts
                and not _BARE_UID_LINE_RE.fullmatch(ln.strip())
                and (ln.rstrip().endswith(("..", "…")) or not (set(ln_uids) & action_uids))
            ):
                return (
                    f"多行消息中存在未识别或被截断的会员奖励行（{ln[:32]}），"
                    "为防止漏发或错发金额，已拦截转人工核实！"
                )

    # 2) Guard against OCR-garbled negative netfee, huge UID-glued amounts (>2000), promo-pair netfee misread, & garbled cancel keywords!
    for a in actions:
        if a.intent == "yinxing_netfee_adjust":
            m_str = str(a.fields.get("money") or "").strip()
            if "," in m_str or "，" in m_str:
                return f"检测到多人不同金额未拆分（money={m_str}），已拦截转人工核对！"
            if m_str.startswith("-") and cleaned and not DEDUCT_HINT_RE.search(cleaned):
                return f"疑似 OCR 错字导致负金额误判（money={m_str}，原文无明确扣除动词），已拦截转人工核实！"
            if (
                cleaned
                and _PROMO_PAIR_RE.search(cleaned)
                and not any(x.intent == "yinxing_cancel_coupon" for x in actions)
                and "网费" not in cleaned
            ):
                return f"原文包含套餐/代金券格式（{_PROMO_PAIR_RE.search(cleaned).group(0)}）而非纯网费金额，已拦截防止误补网费！"
            if (
                cleaned
                and re.search(r"(?:停车费?|打车费?|车费|网费|补\d+(?:\.\d+)?)[^\n]{0,8}[2-9二两三四五]\s*次", cleaned)
            ):
                return "原文包含「多次」（如补30停车费2次），无法确定金额是单次还是合计，已拦截转人工核实！"
            try:
                if m_str and abs(float(m_str)) > _MAX_SAFE_SINGLE_NETFEE:
                    return f"网费金额异常偏大（money={m_str}，疑似会员ID与金额粘连），已拦截转人工核实！"
            except ValueError:
                pass
        elif a.intent == "yinxing_cancel_coupon":
            kw = str(a.fields.get("coupon_keyword") or "").strip()
            if kw and (re.fullmatch(r"\d{4,}", kw) or re.search(r"\d+\s*元\s*\d+", kw)):
                return f"疑似 OCR 漏字导致核销券关键词异常（coupon_keyword={kw}），已拦截转人工核实！"

    # 3) Composite cancel+netfee (e.g. '核销一张100补20' = 满100送20 coupon) executes exactly as requested by customer!
    #    Excessive top-up amounts (>2000) are already blocked by guard #2 above.
    return None


def merge_llm_with_deterministic_actions(
    llm_actions: list[PlannedAction],
    raw_text: str,
    *,
    branch_raw: str = "",
) -> list[PlannedAction]:
    """Combine LLM output with deterministic multi-clause guard tuned from 155+ live production cases."""
    cleaned_text = strip_at_mentions(raw_text)
    cleaned_llm = [sanitize_action_fields(a, raw_text) for a in llm_actions if a.intent]
    det_actions = [
        sanitize_action_fields(a, raw_text)
        for a in extract_composite_actions(raw_text, branch_raw=branch_raw)
    ]

    if not cleaned_llm:
        return deduplicate_actions(expand_multi_uid_actions(det_actions))

    llm_intents = [a.intent for a in cleaned_llm]

    # Correction G: '28034308改一下会员' (without specifying target level) misclassified as yinxing_member_info -> yinxing_update_level!
    if (
        llm_intents == ["yinxing_member_info"]
        and re.search(r"(?:改一下|修改一下|改个?|修改)(?:会员|等级)", cleaned_text)
        and not any(k in cleaned_text for k in ("查", "余额", "多少", "查询"))
    ):
        uid_val = extract_clean_uids(cleaned_llm[0].fields.get("uid"), fallback_text=cleaned_text)
        nf: dict[str, Any] = {}
        if uid_val:
            nf["uid"] = uid_val
        return [PlannedAction(intent="yinxing_update_level", fields=nf, note="修改会员等级（待补充目标等级）")]

    if not det_actions:
        # Still backfill multiple single-line UIDs if 7B dropped a 2nd UID (e.g. '26087832.26142612帮忙补个包夜')!
        has_multi_lines, _ = _has_multiline_distinct_uid_rows(cleaned_text)
        all_text_uids = _find_all_8digit_uids(cleaned_text)
        if not has_multi_lines and len(all_text_uids) >= 2 and len(cleaned_llm) == 1:
            u_str = ",".join(all_text_uids)
            if len(u_str) > len(str(cleaned_llm[0].fields.get("uid") or "")):
                cleaned_llm[0] = cleaned_llm[0].model_copy(update={"fields": {**cleaned_llm[0].fields, "uid": u_str}})
        return deduplicate_actions(expand_multi_uid_actions(order_actions_safely(cleaned_llm)))

    det_intents = [a.intent for a in det_actions]

    # Correction O: WeCom quote-reply cancel ('万达店-小琳：\n25864279补一张4小时大厅包时卷\n把这个卷作废掉')
    # Strictly execute ONLY the single cancellation of the quoted voucher; NEVER let 7B re-issue it!
    if len(det_actions) == 1 and str(det_actions[0].note or "").startswith("引用作废:"):
        return deduplicate_actions(expand_multi_uid_actions(det_actions))

    # Correction A: Multi-line or glued single-line distinct UID + distinct money
    # (e.g. '28977147补88网费\n28991781补9元网费' or '27895784补3027895788补15')
    # Deterministic splitter ALWAYS wins over LLM netfee actions (which may merge amounts or flip a sign)!
    if len(det_actions) >= 2 and all(i == "yinxing_netfee_adjust" for i in det_intents):
        if cleaned_llm and all(i == "yinxing_netfee_adjust" for i in llm_intents):
            return deduplicate_actions(order_actions_safely(det_actions))

    # Correction J: Multi-line mixed-intent distinct-UID rows (e.g. '26035813扣一张饮品券\n26002580核销3张50卷补150')
    # Deterministic per-line parser strictly isolates each line's UID so 7B can NEVER cross-bleed UIDs!
    has_multi_uid_lines, _ = _has_multiline_distinct_uid_rows(cleaned_text)
    if has_multi_uid_lines and det_actions:
        det_uid_sets = {str(a.fields.get("uid") or "") for a in det_actions if a.fields.get("uid")}
        if len(det_uid_sets) >= 1:
            return deduplicate_actions(expand_multi_uid_actions(order_actions_safely(det_actions)))

    # Correction K: Multi-coupon split rescue (e.g. '2569403125693867名补2个6小时包时和6个夜机')
    # When deterministic parser cleanly split >=2 distinct issue coupons while 7B merged them into one ('6小时包时和夜机')!
    det_issues = [a for a in det_actions if a.intent == "yinxing_issue_coupon"]
    llm_issues = [a for a in cleaned_llm if a.intent == "yinxing_issue_coupon"]
    if (
        len(det_issues) >= 2
        and len({str(a.fields.get("coupon_name") or "") for a in det_issues}) >= 2
        and len(llm_issues) < len(det_issues)
        and set(det_intents) <= {"yinxing_issue_coupon"}
    ):
        return deduplicate_actions(expand_multi_uid_actions(order_actions_safely(det_actions)))

    # Correction B: Shorthand coupon-cancel + netfee ('一张50补50', '核销三张50的券补150', '核销一张20补20', '扣3张补150')
    # Small 7B models frequently misclassify these as ONLY 'yinxing_issue_coupon' -> replace with verified 2-step plan!
    if (
        "yinxing_cancel_coupon" in det_intents
        and "yinxing_netfee_adjust" in det_intents
        and "yinxing_issue_coupon" not in det_intents
        and llm_intents == ["yinxing_issue_coupon"]
    ):
        return deduplicate_actions(expand_multi_uid_actions(order_actions_safely(det_actions)))

    # Correction L: Drop hallucinated yinxing_issue_coupon when message ONLY cancels coupon + tops up netfee
    # (e.g. '28932555补62网费取消2张58得118的券' where 7B hallucinated an extra issue_coupon)!
    if (
        "yinxing_cancel_coupon" in det_intents
        and "yinxing_netfee_adjust" in det_intents
        and "yinxing_issue_coupon" not in det_intents
        and "yinxing_issue_coupon" in llm_intents
    ):
        cleaned_llm = [a for a in cleaned_llm if a.intent != "yinxing_issue_coupon"]
        llm_intents = [a.intent for a in cleaned_llm]

    # Correction C: '25408561补10（活动）', '26009791补29.8上机使用优惠卷扣网费了', '补两个小时网费59.6'
    # misclassified as yinxing_issue_coupon when deterministic parser ONLY sees a netfee top-up!
    if (
        llm_intents == ["yinxing_issue_coupon"]
        and det_intents == ["yinxing_netfee_adjust"]
        and (
            not COUPON_HINT_RE.search(cleaned_text)
            or bool(re.search(r"扣网费|网费\s*\d+(?:\.\d+)?", cleaned_text))
        )
    ):
        return deduplicate_actions(expand_multi_uid_actions(det_actions))

    # Correction D: '27971777帮忙补6小时' / '补通宵' / '补早鸟' / '补夜机' / '补99代600' misclassified as netfee -> issue coupon!
    if (
        llm_intents == ["yinxing_netfee_adjust"]
        and det_intents == ["yinxing_issue_coupon"]
        and (
            any(k in cleaned_text for k in ("小时", "通宵", "夜机", "包夜", "早包", "早鸟", "早机", "包早", "包天"))
            or bool(_PROMO_PAIR_RE.search(cleaned_text))
        )
        and "网费" not in cleaned_text
    ):
        return deduplicate_actions(expand_multi_uid_actions(det_actions))

    # Correction I: '网费清空 / 清空网费 / 清除本金 / 扣除全部赠送' misclassified as yinxing_netfee_adjust (e.g. money=-1)
    # -> upgrade directly to dedicated yinxing_clear_netfee workflow!
    if det_intents == ["yinxing_clear_netfee"] and llm_intents == ["yinxing_netfee_adjust"]:
        return deduplicate_actions(expand_multi_uid_actions(det_actions))

    # Correction N: Dedicated Yinxing tool workflows (删除请客关联 / 解绑 / 清零抵扣券 / 选择清除抵扣券)
    # When deterministic parser matched one of these 4 exact tool intents and LLM misclassified it as
    # yinxing_clear_netfee / yinxing_cancel_coupon / yinxing_member_info, strictly prefer deterministic actions!
    if any(i in _NEW_TOOL_INTENTS for i in det_intents) and not any(i in _NEW_TOOL_INTENTS for i in llm_intents):
        if set(llm_intents) <= {"yinxing_clear_netfee", "yinxing_cancel_coupon", "yinxing_member_info", "yinxing_update_level", "yinxing_netfee_adjust"}:
            return deduplicate_actions(expand_multi_uid_actions(order_actions_safely(det_actions)))

    # Correction M: '把id26503626早场卷清一下' misclassified by 7B as yinxing_clear_netfee -> yinxing_cancel_coupon!
    if (
        llm_intents == ["yinxing_clear_netfee"]
        and det_intents == ["yinxing_cancel_coupon"]
        and re.search(r"[券卷]", cleaned_text)
        and not re.search(r"(?:网费|本金|本机|赠送|余额)", cleaned_text)
    ):
        return deduplicate_actions(expand_multi_uid_actions(det_actions))

    # Correction H: '25494829撤销130' (no 券/卷/张/「」) misclassified as yinxing_cancel_coupon -> deduct netfee (-130)!
    if (
        llm_intents == ["yinxing_cancel_coupon"]
        and det_intents == ["yinxing_netfee_adjust"]
        and "撤销" in cleaned_text
        and not COUPON_HINT_RE.search(cleaned_text)
        and "张" not in cleaned_text
    ):
        return expand_multi_uid_actions(det_actions)

    # Correction F: Coupon-swap combo ('核销「20」补5小时', '核销20补通宵', '核销「20」补早包'):
    # 7B models often mistake '补5小时' for netfee OR swap/copy the cancel & issue coupon names!
    is_det_coupon_swap = (
        "yinxing_cancel_coupon" in det_intents and "yinxing_issue_coupon" in det_intents
    )
    if (
        det_intents == ["yinxing_cancel_coupon", "yinxing_issue_coupon"]
        and "yinxing_netfee_adjust" in llm_intents
        and "网费" not in cleaned_text
    ):
        return expand_multi_uid_actions(order_actions_safely(det_actions))

    # Correction E: Small 7B models sometimes hallucinate yinxing_points_adjust when the word '积分' NEVER appeared
    # (e.g. '26022593扣3张补150' -> hallucinated points_delta=-300). Strictly filter hallucinated points actions!
    if "积分" not in cleaned_text:
        cleaned_llm = [a for a in cleaned_llm if a.intent != "yinxing_points_adjust"]
        llm_intents = [a.intent for a in cleaned_llm]

    # Standard merge: enrich LLM actions with deterministic slots & recover any dropped 2nd/3rd actions
    det_by_intent: dict[str, PlannedAction] = {}
    for da in det_actions:
        det_by_intent.setdefault(da.intent, da)

    llm_intent_set = set(llm_intents)
    enriched: list[PlannedAction] = []
    for la in cleaned_llm:
        da = det_by_intent.get(la.intent)
        if da is not None:
            nf = dict(la.fields)
            for k, v in da.fields.items():
                if not nf.get(k) and v:
                    nf[k] = v
            # In coupon-swap combos ('核销「20」补早包' / '核销「20」补5小时'), strictly trust
            # deterministic cancel coupon_keyword & issue coupon_name so 7B never swaps or copies them!
            if is_det_coupon_swap:
                if la.intent == "yinxing_cancel_coupon" and da.fields.get("coupon_keyword"):
                    nf["coupon_keyword"] = da.fields["coupon_keyword"]
                if la.intent == "yinxing_issue_coupon" and da.fields.get("coupon_name"):
                    nf["coupon_name"] = da.fields["coupon_name"]
            # If deterministic parser saw explicit '扣掉全部积分 / 积分清零' (target_points='0'),
            # OR explicit points_delta (e.g. '扣3k积分' -> points_delta='-3000'), strictly enforce it
            # so 7B never copies '200' from '补两百' into target_points!
            if la.intent == "yinxing_points_adjust":
                if da.fields.get("target_points") == "0":
                    nf["target_points"] = "0"
                    nf.pop("points_delta", None)
                elif da.fields.get("points_delta"):
                    nf["points_delta"] = da.fields["points_delta"]
                    nf.pop("target_points", None)
            # If deterministic parser parsed positive netfee alongside a coupon/points deduction
            # (e.g. '28990587补10撤销卡里10元进群券'), prevent 7B from leaking '-' from '撤销券' onto netfee!
            if (
                la.intent == "yinxing_netfee_adjust"
                and da.fields.get("money")
                and not str(da.fields["money"]).startswith("-")
                and str(nf.get("money") or "").startswith("-")
            ):
                nf["money"] = da.fields["money"]
            # Preserve full promo-pair coupon_keyword (e.g. '58得118券', '100得20券') so 7B never truncates it to '58'!
            if (
                la.intent == "yinxing_cancel_coupon"
                and da.fields.get("coupon_keyword")
                and _PROMO_PAIR_RE.search(str(da.fields["coupon_keyword"]))
            ):
                nf["coupon_keyword"] = da.fields["coupon_keyword"]
            # Ensure glued multi-UIDs (e.g. 260356622603566526035664) are fully preserved
            if da.fields.get("uid") and len(str(da.fields["uid"])) > len(str(nf.get("uid") or "")):
                nf["uid"] = da.fields["uid"]
            # Trust explicit Chinese numeral quantity (>1) if LLM defaulted to 1
            if la.intent in ("yinxing_cancel_coupon", "yinxing_issue_coupon"):
                det_q = parse_cn_int(da.fields.get("quantity"), default=1)
                llm_q = parse_cn_int(nf.get("quantity"), default=1)
                if det_q > 1 and llm_q == 1:
                    nf["quantity"] = str(det_q)
            la = la.model_copy(update={"fields": nf})
        enriched.append(la)

    if len(det_actions) >= 2:
        for da in det_actions:
            if da.intent not in llm_intent_set:
                enriched.append(da)
                llm_intent_set.add(da.intent)
    elif len(det_actions) == 1 and det_actions[0].intent == "yinxing_cancel_coupon" and "yinxing_cancel_coupon" not in llm_intent_set:
        # Never drop an explicit coupon cancellation when LLM only returned a points/netfee action!
        enriched.append(det_actions[0])
        llm_intent_set.add("yinxing_cancel_coupon")
    elif (
        len(det_actions) == 1
        and det_actions[0].intent == "yinxing_netfee_adjust"
        and "yinxing_netfee_adjust" not in llm_intent_set
        and any(i in ("yinxing_clear_deduct_coupons", "yinxing_select_clear_deduct_coupons", "yinxing_cancel_coupon") for i in llm_intent_set)
        and "网费" in cleaned_text
    ):
        # Never drop an explicit netfee top-up ('赠送150网费') paired with a coupon/deduct clear!
        enriched.append(det_actions[0])
        llm_intent_set.add("yinxing_netfee_adjust")

    return deduplicate_actions(expand_multi_uid_actions(order_actions_safely(enriched)))
