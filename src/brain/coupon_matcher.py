"""Smart coupon matching, filtering, and disambiguation engine for Yinxing Web.

Implements the 4 production business rules:
1. Cancel/write-off (核销/取消券):
   - Fuzzy-match ONLY on `优惠券名称` + `面额` + `状态 == "待使用"` (NEVER dates/UIDs/remarks,
     eliminating the Yinxing full-row keyword bug where "20" matches "2026-12-20").
   - Caller checks BOTH sub-store (`查询门店优惠券`) AND main-chain (`查询主连锁优惠券`).
2. Issue/re-issue (发券/补券):
   - Progressive sub-store search queries: Arabic + Chinese numerals for hours
     (`2小时` / `两小时`, `3小时` / `三小时`, `5小时` / `五小时`), plus overnight/morning/drink
     synonyms (`通宵` / `夜机` / `包夜`, `早包` / `早鸟` / `早机` / `包早`, `饮品` / `饮料`).
   - Strictly EXCLUDES limited-claim coupons (`每人限领 N 张` / `每日限领 N 张`, only allowing `不限` or empty)
     and expired/disabled/out-of-period coupons.
   - When multiple valid unlimited coupons match, defaults to 「全区域」 (all-area) coupons first,
     then generic unrestricted coupons; refuses to guess a zone-restricted coupon (`大厅`/`包间`/`黑房` etc.)
     unless the user explicitly requested that zone.
   - When no suitable coupon exists, returns structured rejection details + ready-made all-area coupon
     creation suggestion (escalating safely to human because tmwanba coupon creation requires owner QR auth).
3. Pool ownership invariant:
   - Issue coupon: sub-store ONLY (`查询子门店优惠券`).
   - Cancel coupon: sub-store FIRST, then main-chain (`查询主连锁优惠券`).
"""

from __future__ import annotations

import re
from datetime import date
from difflib import SequenceMatcher
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.brain.composite import parse_cn_int

_INT_TO_CN_HOURS: dict[int, list[str]] = {
    1: ["一"],
    2: ["两", "二"],
    3: ["三"],
    4: ["四"],
    5: ["五"],
    6: ["六"],
    7: ["七"],
    8: ["八"],
    9: ["九"],
    10: ["十"],
    12: ["十二"],
    24: ["二十四"],
}

_CN_NUM_CLASS = r"十[一二三四五六七八九]|[一壹二两俩贰三叁四肆五伍六陆七柒八捌九玖十]"
_HOURS_RE = re.compile(
    rf"(?<!\d)(\d{{1,2}}(?:\.\d+)?|{_CN_NUM_CLASS})\s*(?:个)?(?:小时|钟头|钟|h|H)(?![A-Za-z])"
)
_PROMO_PAIR_RE = re.compile(r"(?:满|充)?(\d+(?:\.\d+)?)\s*(?:得|送|减|抵)\s*(\d+(?:\.\d+)?)")
_DATE_RE = re.compile(r"(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})日?")

SYNONYM_FAMILIES: dict[str, tuple[str, ...]] = {
    "overnight": ("通宵", "夜机", "包夜", "夜场", "通宵包", "夜包", "深夜", "熬夜", "夜班", "晚包"),
    "morning": ("早包", "早鸟", "早机", "包早", "早场", "早间", "晨包", "早晨", "早班", "早段", "早起", "上午"),
    "allday": ("包天", "全天", "日包"),
    "drink": (
        "饮品",
        "饮料",
        "自制饮品",
        "水吧",
        "水票",
        "奶茶",
        "咖啡",
        "果茶",
        "柠檬茶",
        "茶饮",
        "果汁",
        "可乐",
        "雪碧",
        "红牛",
        "矿泉水",
        "气泡水",
        "冰红茶",
        "功能饮料",
        "特调",
        "现调",
        "现磨",
    ),
}

# Canonical search expansions when querying Yinxing /goods?name=<kw>
# Includes short 1-char fallbacks ('早'/'夜'/'饮') so stores with non-standard names (e.g. '夜机券(自动)', '早场特惠') always show up!
FAMILY_SEARCH_TERMS: dict[str, list[str]] = {
    "overnight": ["夜机", "通宵", "包夜", "夜场", "夜"],
    "morning": ["早机", "早包", "早鸟", "包早", "早场", "上午", "早"],
    "allday": ["包天", "全天", "日包"],
    "drink": ["饮品", "饮料", "水吧", "水票", "奶茶", "咖啡", "饮"],
}

ALL_AREA_MARKERS: tuple[str, ...] = (
    "全区域",
    "不限区域",
    "不限区",
    "任意区域",
    "所有区域",
    "全区",
    "全场",
    "全店",
    "通用",
)

ZONE_MARKERS: tuple[str, ...] = (
    "大厅",
    "散座",
    "散台",
    "卡座",
    "包间",
    "包厢",
    "黑房",
    "开黑房",
    "商务",
    "竞技区",
    "对战区",
    "电竞区",
    "单人",
    "双人",
    "三人",
    "四人",
    "五连",
    "五黑",
    "六人",
    "蜂巢",
    "太空舱",
    "雅座",
    "情侣",
    "榻榻米",
    "畅享",
    "尊享",
    "豪华",
    "头等舱",
    "水吧",
    "台球",
    "棋牌",
    "女神区",
    "女神",
    "吸烟区",
    "无烟区",
    "专享",
    "专属",
    "限区",
    "vip",
    "svip",
)

EXPIRED_OR_DISABLED_MARKERS: tuple[str, ...] = (
    "已过期",
    "已失效",
    "已停用",
    "停用",
    "已下架",
    "下架",
    "已结束",
    "已作废",
    "作废",
    "禁用",
    "失效",
    "过期",
)

LIMITED_CLAIM_RE = re.compile(
    r"(?:每人限领|每日限领|每天限领|每月限领|每人限|每日限|每天限|限领|限购|限用|新人限|首单限)\s*\d*"
)
UNLIMITED_ONLY_RE = re.compile(r"^(?:不限|无限制|无|0|不限制|每人不限|每日不限|-|—)*$")

PROMO_NOISE_MARKERS: tuple[str, ...] = (
    "首单",
    "新人",
    "新客",
    "充送",
    "充值",
    "团购",
    "抖音",
    "美团",
    "大众",
    "裂变",
    "拼团",
    "邀请",
)


class ExistingCouponRow(BaseModel):
    cid: str = ""
    name: str = ""
    face_value: str = ""
    expire_time: str = ""
    grant_time: str = ""
    status: str = ""
    store_name: str = ""
    remark: str = ""
    pool: Literal["sub", "main"] = "sub"


class CancelMatchResult(BaseModel):
    status: Literal["matched", "insufficient", "not_found", "ambiguous"]
    selected: list[ExistingCouponRow] = Field(default_factory=list)
    matched_count: int = 0
    target_quantity: int = 1
    reason: str = ""
    candidates: list[dict[str, Any]] = Field(default_factory=list)


class IssueCouponCandidate(BaseModel):
    row_index: int = 0
    id: str = ""
    type: str = ""
    name: str = ""
    limit: str = ""
    expire: str = ""
    query_used: str = ""


class IssueSelectResult(BaseModel):
    status: Literal["matched", "need_create_or_human", "ambiguous"]
    selected: IssueCouponCandidate | None = None
    reason: str = ""
    eligible: list[dict[str, Any]] = Field(default_factory=list)
    rejected: list[dict[str, Any]] = Field(default_factory=list)
    create_suggestion: dict[str, Any] = Field(default_factory=dict)


def _normalize_text(text: str) -> str:
    s = (text or "").strip().replace("卷", "券")
    s = re.sub(r"[\s「」\"“”'‘’【】\[\]()（）]+", "", s)
    return s.lower()


def _strip_coupon_suffix(text: str) -> str:
    s = (text or "").strip().replace("卷", "券")
    s = re.sub(r"^[「\"“【\[]+|[」\"”】\]]+$", "", s).strip()
    s = re.sub(r"^(?:的|之)", "", s).strip()
    s = re.sub(r"(?:优惠券|代金券|抵扣券|赠送券|时长券|体验券|的券|券)$", "", s).strip()
    return s


def extract_hours(text: str) -> float | None:
    """Extract duration in hours from Arabic or Chinese text (e.g. '两小时'->2.0, '3小时'->3.0, '5H'->5.0)."""
    if not text:
        return None
    if "半小时" in text:
        return 0.5
    m = _HOURS_RE.search(text)
    if not m:
        return None
    tok = m.group(1)
    try:
        return float(tok)
    except ValueError:
        val = parse_cn_int(tok, default=0)
        return float(val) if val > 0 else None


def detect_synonym_families(text: str) -> set[str]:
    low = (text or "").lower()
    out: set[str] = set()
    for fam, terms in SYNONYM_FAMILIES.items():
        if any(t in low for t in terms):
            out.add(fam)
    return out


def has_all_area_marker(text: str) -> bool:
    s = (text or "").lower()
    return any(m in s for m in ALL_AREA_MARKERS)


def extract_zone_markers(text: str) -> list[str]:
    """Return explicit zone restriction markers present in text (excluding '全区域'/'不限区域')."""
    s = (text or "").lower()
    for m in ALL_AREA_MARKERS:
        s = s.replace(m, " ")
    hits: list[str] = []
    for zm in ZONE_MARKERS:
        if zm in ("vip", "svip"):
            if re.search(rf"(?<![a-z]){zm}(?![a-z])", s):
                hits.append(zm)
        elif zm in s:
            hits.append(zm)
    return list(dict.fromkeys(hits))


def is_limited_claim(limit_text: str, coupon_name: str = "") -> tuple[bool, str]:
    """Return (True, reason) if coupon has a per-user/per-day claim limit (限领的不发)."""
    lt = (limit_text or "").strip()
    nm = (coupon_name or "").strip()

    if lt and not UNLIMITED_ONLY_RE.fullmatch(lt):
        if "不限" not in lt and LIMITED_CLAIM_RE.search(lt):
            return True, f"限领限制({lt})"
        # Catch phrases like "每人1张" / "每日2张" even without word "限"
        if "不限" not in lt and re.search(r"(?:每人|每日|每天|每月)\s*\d+\s*张", lt):
            return True, f"限领限制({lt})"

    if nm and "不限" not in nm and LIMITED_CLAIM_RE.search(nm):
        return True, f"券名含限领限制({nm})"

    return False, ""


def _parse_dates_in_text(text: str) -> list[date]:
    out: list[date] = []
    for m in _DATE_RE.finditer(text or ""):
        try:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            out.append(date(y, mo, d))
        except ValueError:
            continue
    return out


def check_coupon_validity(
    *,
    name: str = "",
    coupon_type: str = "",
    limit_text: str = "",
    expire_text: str = "",
    status: str = "",
    today: date | None = None,
) -> tuple[bool, str]:
    """Verify coupon is active & within usable validity period (在使用期内的可发放券)."""
    ref_day = today or date.today()
    joined = f"{status} {coupon_type} {name} {limit_text} {expire_text}"
    for marker in EXPIRED_OR_DISABLED_MARKERS:
        if marker in joined:
            return False, f"状态/名称含不可用标记「{marker}」"

    # Check date ranges or expiry dates in expire_text / limit_text / name
    for field_label, txt in (("有效期", expire_text), ("限领/有效期", limit_text), ("券名", name)):
        if not txt:
            continue
        dates = _parse_dates_in_text(txt)
        if not dates:
            continue
        if len(dates) >= 2:
            start_d, end_d = min(dates[0], dates[1]), max(dates[0], dates[1])
            if ref_day < start_d:
                return False, f"未到生效期({field_label}: {start_d.isoformat()}~{end_d.isoformat()})"
            if ref_day > end_d:
                return False, f"已过期({field_label}: 截止 {end_d.isoformat()})"
        else:
            single_d = dates[0]
            # Treat standalone date in expire_text OR date with 截止/至/过期/有效 as end date
            if field_label == "有效期" or any(k in txt for k in ("截止", "至", "到期", "过期", "有效", "止")):
                if ref_day > single_d:
                    return False, f"已过期({field_label}: {single_d.isoformat()})"

    return True, ""


def _parse_face_number(text: str) -> float | None:
    if not text:
        return None
    s = str(text).strip()
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _parse_pure_yuan_keyword(keyword: str) -> float | None:
    """Return float value ONLY if keyword is a pure denomination like '20', '20元', '50券', '50元网费券'."""
    s = (keyword or "").strip().replace("卷", "券")
    s = re.sub(r"^[「\"“【\[]+|[」\"”】\]]+$", "", s).strip()
    if not s:
        return None
    if extract_hours(s) is not None or detect_synonym_families(s):
        return None
    if _PROMO_PAIR_RE.search(s):
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:元|块)?(?:的)?(?:网费|抵扣|代金|通用|满减|赠送)?券?", s)
    if m:
        return float(m.group(1))
    return None


def _has_standalone_number(text: str, value: float) -> bool:
    """True if `value` appears as a standalone number (e.g. '20' matches '20元'/'20.00', NEVER '2026'/'120'/'200')."""
    if value.is_integer():
        num_pat = rf"{int(value)}(?:\.0+)?"
    else:
        num_pat = re.escape(f"{value:g}")
    return bool(re.search(rf"(?<![\d.]){num_pat}(?![\d.])", text or ""))


# =============================================================================
# 1. Cancel / Write-off Existing Coupon Column Matcher (坑 1 & 坑 3)
# =============================================================================


def _score_existing_coupon(row: ExistingCouponRow, coupon_keyword: str) -> tuple[int, str]:
    """Score a single customer coupon row ONLY by `name` + `face_value` (never dates/UIDs)."""
    kw_raw = (coupon_keyword or "").strip().replace("卷", "券")
    kw_raw = re.sub(r"^[「\"“【\[]+|[」\"”】\]]+$", "", kw_raw).strip()
    name_raw = (row.name or "").strip().replace("卷", "券")
    if not kw_raw or not name_raw:
        return 0, "空券名或空关键词"

    kw_norm = _normalize_text(kw_raw)
    kw_core = _normalize_text(_strip_coupon_suffix(kw_raw))
    name_norm = _normalize_text(name_raw)
    name_core = _normalize_text(_strip_coupon_suffix(name_raw))

    # A) Exact normalized match on coupon name
    if kw_norm == name_norm or (kw_core and kw_core == name_core):
        return 100, "券名精确匹配"

    # B) Promo pair pattern (e.g. '100得20券', '满100送20', '充50送10')
    kw_promo = _PROMO_PAIR_RE.search(kw_raw)
    if kw_promo:
        p1, p2 = float(kw_promo.group(1)), float(kw_promo.group(2))
        row_promo = _PROMO_PAIR_RE.search(name_raw)
        if row_promo and abs(float(row_promo.group(1)) - p1) < 1e-6 and abs(float(row_promo.group(2)) - p2) < 1e-6:
            return 98, f"活动券数字对精确匹配({p1:g}→{p2:g})"
        if kw_core and kw_core in name_norm:
            return 94, "活动券名包含匹配"
        return 0, "活动券数字对不匹配"

    # C) Pure yuan denomination keyword (e.g. '20', '50', '20元', '50元网费券')
    target_yuan = _parse_pure_yuan_keyword(kw_raw)
    if target_yuan is not None:
        # Never confuse '20' (yuan) with a duration coupon like '20小时券'!
        row_hrs = extract_hours(name_raw)
        if row_hrs is not None and abs(row_hrs - target_yuan) < 1e-6 and "元" not in name_raw and "网费" not in name_raw:
            return 0, "时长券不匹配纯金额关键词"

        row_face = _parse_face_number(row.face_value)
        face_exact = row_face is not None and abs(row_face - target_yuan) < 1e-6
        name_has_num = _has_standalone_number(name_raw, target_yuan)
        row_is_promo = bool(_PROMO_PAIR_RE.search(name_raw))
        # Check if user specified '网费'/'抵扣'/'赠送' in keyword
        kw_has_netfee = any(w in kw_raw for w in ("网费", "抵扣", "代金", "赠送"))

        if face_exact and name_has_num:
            if row_is_promo:
                return 86, f"面额精确={target_yuan:g}元(活动满送型)"
            score = 98 if (not kw_has_netfee or any(w in name_raw for w in ("网费", "抵扣", "代金", "赠送"))) else 92
            return score, f"面额与券名双精确匹配({target_yuan:g}元)"
        if face_exact:
            # Face value matches exact yuan, even if coupon name doesn't repeat the number
            return (84 if row_is_promo else 94), f"面额列精确匹配({target_yuan:g}元)"
        if name_has_num:
            # Only accept name-only match if row_face is empty/0 OR agrees with target_yuan
            if row_face is None or row_face == 0:
                return (82 if row_is_promo else 90), f"券名独立面额匹配({target_yuan:g})"
            # Promo coupon like '满100得20' where face_value col might hold 20 or 100
            if row_is_promo:
                rp = _PROMO_PAIR_RE.search(name_raw)
                if rp and abs(float(rp.group(2)) - target_yuan) < 1e-6:
                    return 82, f"券名满送面额匹配({target_yuan:g})"
            return 0, f"面额列冲突(表={row_face:g} ≠ 目标={target_yuan:g})"
        return 0, "面额与券名均未命中"

    # D) Duration keyword (e.g. '4小时券', '三小时', '2小时', '包间5小时')
    req_hrs = extract_hours(kw_raw)
    if req_hrs is not None:
        row_hrs = extract_hours(name_raw)
        if row_hrs is None or abs(row_hrs - req_hrs) > 1e-6:
            return 0, f"时长不匹配(要求{req_hrs:g}小时)"
        score = 94
        req_zones = extract_zone_markers(kw_raw)
        if req_zones:
            if all(z in name_raw.lower() for z in req_zones):
                score = 99
            else:
                score = 78
        return score, f"时长精确匹配({req_hrs:g}小时)"

    # E) Synonym families (通宵/夜机/包夜, 早包/早鸟/早机, 饮品/饮料, 包天/全天) + optional yuan number (e.g. '10元饮品券')
    kw_fams = detect_synonym_families(kw_raw)
    row_fams = detect_synonym_families(name_raw)
    kw_nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", kw_raw)]

    if kw_nums:
        # If user specified a number like '10元饮品券', verify number matches name or face_value
        row_face = _parse_face_number(row.face_value)
        num_ok = all(
            _has_standalone_number(name_raw, n) or (row_face is not None and abs(row_face - n) < 1e-6)
            for n in kw_nums
        )
        if not num_ok:
            return 0, f"券名数字要求不符({kw_nums})"

    if kw_core and kw_core in name_norm:
        return 94, f"券名包含匹配({kw_core})"

    if kw_fams and (kw_fams & row_fams):
        # Exact keyword term in name outscores pure synonym match
        score = 92 if any(t in name_raw.lower() for t in kw_raw.lower().split() if t) else 88
        req_zones = extract_zone_markers(kw_raw)
        if req_zones and all(z in name_raw.lower() for z in req_zones):
            score = min(98, score + 6)
        return score, f"同义券类匹配({','.join(sorted(kw_fams & row_fams))})"

    # F) General fuzzy similarity on coupon name ONLY
    if kw_core and name_core:
        ratio = SequenceMatcher(None, kw_core, name_core).ratio()
        # Character overlap bonus for Chinese shorthand like '畅享单人包天' vs '畅享单人包全天券'
        kw_chars = set(kw_core)
        overlap = len(kw_chars & set(name_core)) / max(1, len(kw_chars))
        blended = 0.55 * ratio + 0.45 * overlap
        if blended >= 0.68:
            return int(round(blended * 88)), f"券名模糊匹配(相似度={blended:.2f})"

    return 0, "未命中"


def _expire_sort_key(row: ExistingCouponRow) -> tuple[int, str, str]:
    """Prefer earliest expiring coupon first when cancelling identical coupons."""
    exp = (row.expire_time or "").strip()
    return (0 if exp else 1, exp or "9999-99-99", row.grant_time or "")


def match_existing_coupons_to_cancel(
    rows: list[ExistingCouponRow],
    coupon_keyword: str,
    quantity: int = 1,
) -> CancelMatchResult:
    """Select exact N unused (`待使用`) customer coupons matching ONLY `name` + `face_value`."""
    target_qty = max(1, int(quantity or 1))
    unused_rows = [r for r in rows if (r.cid or "").strip() and (r.status or "").strip() == "待使用"]
    if not unused_rows:
        return CancelMatchResult(
            status="not_found",
            target_quantity=target_qty,
            reason=f"该券池中无「待使用」且可作废的优惠券（共 {len(rows)} 条记录）",
        )

    scored: list[tuple[int, str, ExistingCouponRow]] = []
    for r in unused_rows:
        sc, why = _score_existing_coupon(r, coupon_keyword)
        if sc >= 65:
            scored.append((sc, why, r))

    if not scored:
        avail_names = list(dict.fromkeys(r.name for r in unused_rows if r.name))[:6]
        return CancelMatchResult(
            status="not_found",
            target_quantity=target_qty,
            reason=f"待使用券中未匹配到「{coupon_keyword}」（已有待使用券：{', '.join(avail_names) or '无'}）",
            candidates=[
                {"cid": r.cid, "name": r.name, "face_value": r.face_value, "pool": r.pool, "score": 0}
                for r in unused_rows[:10]
            ],
        )

    scored.sort(key=lambda x: (-x[0], _expire_sort_key(x[2])))
    top_score = scored[0][0]
    competitive = [item for item in scored if item[0] >= top_score - 8]

    # Group competitive matches by normalized coupon name
    by_name: dict[str, list[tuple[int, str, ExistingCouponRow]]] = {}
    for item in competitive:
        key = _normalize_text(item[2].name) or item[2].cid
        by_name.setdefault(key, []).append(item)

    if len(by_name) >= 2:
        ranked_groups = sorted(
            by_name.values(),
            key=lambda grp: (-grp[0][0], -len(grp)),
        )
        best_grp_score = ranked_groups[0][0][0]
        second_grp_score = ranked_groups[1][0][0]
        if best_grp_score - second_grp_score < 8:
            # Ambiguous between >= 2 distinct coupon types with nearly equal match score!
            distinct_desc = [
                f"「{grp[0][2].name}」(面额={grp[0][2].face_value or '—'}，共{len(grp)}张，分={grp[0][0]})"
                for grp in ranked_groups[:4]
            ]
            return CancelMatchResult(
                status="ambiguous",
                matched_count=len(competitive),
                target_quantity=target_qty,
                reason=f"关键词「{coupon_keyword}」同时命中多种不同待使用券：{' / '.join(distinct_desc)}，为防核销错券已转人工确认！",
                candidates=[
                    {
                        "cid": r.cid,
                        "name": r.name,
                        "face_value": r.face_value,
                        "expire_time": r.expire_time,
                        "pool": r.pool,
                        "score": sc,
                        "why": why,
                    }
                    for sc, why, r in competitive[:10]
                ],
            )
        winning_items = ranked_groups[0]
    else:
        winning_items = next(iter(by_name.values()))

    winning_items.sort(key=lambda x: _expire_sort_key(x[2]))
    winning_rows = [x[2] for x in winning_items]
    cand_dump = [
        {
            "cid": r.cid,
            "name": r.name,
            "face_value": r.face_value,
            "expire_time": r.expire_time,
            "pool": r.pool,
            "score": sc,
            "why": why,
        }
        for sc, why, r in scored[:10]
    ]

    if len(winning_rows) < target_qty:
        return CancelMatchResult(
            status="insufficient",
            selected=winning_rows,
            matched_count=len(winning_rows),
            target_quantity=target_qty,
            reason=(
                f"仅命中 {len(winning_rows)} 张待使用券「{winning_rows[0].name}」，"
                f"不足目标核销数量 {target_qty} 张"
            ),
            candidates=cand_dump,
        )

    picked = winning_rows[:target_qty]
    return CancelMatchResult(
        status="matched",
        selected=picked,
        matched_count=len(winning_rows),
        target_quantity=target_qty,
        reason=f"精准命中「{picked[0].name}」（待使用 {len(winning_rows)} 张，勾选最早过期前 {target_qty} 张）",
        candidates=cand_dump,
    )


# =============================================================================
# 2. Issue Coupon Progressive Query Builder & Smart Candidate Selector (坑 2/3/4)
# =============================================================================


def build_issue_search_queries(coupon_name: str) -> list[str]:
    """Generate progressive sub-store search keywords for Yinxing `/goods?name=<kw>&tag=-994`.

    Examples:
        '5小时券' -> ['5小时', '五小时']
        '三小时' -> ['3小时', '三小时']
        '2小时券' -> ['2小时', '两小时', '二小时']
        '夜机券' -> ['夜机', '通宵', '包夜']
        '早鸟券' -> ['早鸟', '早包', '早机', '包早']
        '10元饮品券' -> ['10元饮品', '饮品', '饮料']
        '包间5小时券' -> ['包间5小时', '5小时', '五小时']
    """
    raw = (coupon_name or "").strip().replace("卷", "券")
    raw = re.sub(r"^[「\"“【\[]+|[」\"”】\]]+$", "", raw).strip()
    if not raw:
        return []

    core = _strip_coupon_suffix(raw)
    queries: list[str] = []

    def _add(q: str) -> None:
        q = q.strip()
        if q and q not in queries:
            queries.append(q)

    # 1) Duration coupons: Arabic + Chinese numeral variants (2小时 / 两小时 / 三小时 / 5小时 / 五小时)
    hrs = extract_hours(raw)
    if hrs is not None:
        zones = extract_zone_markers(raw)
        hrs_int = int(hrs) if hrs.is_integer() else None
        if zones and hrs_int is not None:
            _add(f"{zones[0]}{hrs_int}小时")
        if hrs_int is not None:
            _add(f"{hrs_int}小时")
            for cn in _INT_TO_CN_HOURS.get(hrs_int, []):
                _add(f"{cn}小时")
        else:
            _add(f"{hrs:g}小时")
        if core and core not in queries:
            _add(core)
        _add("小时")
        return queries

    # 2) Overnight / Morning / Allday / Drink synonym families
    fams = detect_synonym_families(raw)
    if fams:
        if core:
            _add(core)
        for fam in ("overnight", "morning", "allday", "drink"):
            if fam in fams:
                for term in FAMILY_SEARCH_TERMS[fam]:
                    _add(term)
        return queries

    # 3) General coupon names (e.g. '10元网费赠送券', '20元抵扣券', '畅享单人包天券')
    if core:
        _add(core)
    if raw != core:
        _add(raw)
    # Fallback shorter stem if long name contains '元'
    m_yuan = re.search(r"(\d+(?:\.\d+)?)\s*元([\u4e00-\u9fff]{1,4})", core)
    if m_yuan:
        _add(f"{m_yuan.group(1)}元{m_yuan.group(2)}")
        _add(f"{m_yuan.group(1)}元")
    return queries


def build_create_coupon_suggestion(requested_name: str) -> dict[str, Any]:
    """Produce a ready-made 「优惠券添加」 parameter draft for creating an all-area unlimited coupon."""
    raw = (requested_name or "").strip().replace("卷", "券")
    core = _strip_coupon_suffix(raw) or raw
    hrs = extract_hours(raw)
    if hrs is not None:
        h_label = f"{int(hrs)}" if hrs.is_integer() else f"{hrs:g}"
        minutes = int(round(hrs * 60))
        return {
            "coupon_type": "时长券",
            "tmwanba_ctype": 3,
            "suggested_name": f"全区域{h_label}小时时长券",
            "usage_mode": "指定时长 (ext[quota]=9)",
            "duration_minutes": minutes,
            "time_window": "00:00:00 - 23:59:59",
            "areas": "全区域（勾选门店全部区域）",
            "limit_per_user": "0（不限）",
            "manual_issue_only": True,
            "enabled": True,
            "requires_owner_qr": True,
            "hint": (
                f"建议在门店后台「优惠券添加」新建【全区域{h_label}小时时长券】"
                f"（时长={minutes}分钟，时段=00:00:00-23:59:59，全选区域，每人限领=0不限，开启人工发放与启用；"
                f"注：新建优惠券需使用「业主」小程序扫码授权，故转人工创建后发放）。"
            ),
        }

    fams = detect_synonym_families(raw)
    if "overnight" in fams or "morning" in fams or "allday" in fams:
        label = core or ("通宵" if "overnight" in fams else ("早包" if "morning" in fams else "包天"))
        return {
            "coupon_type": "时长券",
            "tmwanba_ctype": 3,
            "suggested_name": f"全区域{label}券",
            "usage_mode": "指定时段 (ext[quota]=8，按门店通宵/早包时段配置)",
            "areas": "全区域（勾选门店全部区域）",
            "limit_per_user": "0（不限）",
            "manual_issue_only": True,
            "enabled": True,
            "requires_owner_qr": True,
            "hint": (
                f"建议在门店后台「优惠券添加」新建【全区域{label}券】"
                f"（按门店通宵/早包时段设置，全选区域，每人限领=0不限，开启人工发放与启用；新建需业主扫码授权）。"
            ),
        }

    yuan = _parse_pure_yuan_keyword(raw)
    if yuan is not None:
        y_label = f"{int(yuan)}" if yuan.is_integer() else f"{yuan:g}"
        return {
            "coupon_type": "网费赠送券",
            "tmwanba_ctype": 1,
            "suggested_name": f"全区域{y_label}元网费赠送券",
            "face_value": y_label,
            "areas": "全区域（不限区域）",
            "limit_per_user": "0（不限）",
            "manual_issue_only": True,
            "enabled": True,
            "requires_owner_qr": True,
            "hint": (
                f"建议在门店后台「优惠券添加」新建【全区域{y_label}元网费赠送券】"
                f"（面额={y_label}元，每人限领=0不限，开启人工发放与启用；新建需业主扫码授权）。"
            ),
        }

    return {
        "coupon_type": "通用/自定义优惠券",
        "suggested_name": f"全区域{core}券" if core else "全区域补发券",
        "areas": "全区域（不限区域）",
        "limit_per_user": "0（不限）",
        "manual_issue_only": True,
        "enabled": True,
        "requires_owner_qr": True,
        "hint": f"子门店暂无合适的无限制全区域「{raw}」，建议在「优惠券添加」新建全区域不限领券后发放（新建需业主扫码授权）。",
    }


def _score_issue_candidate_relevance(cand: IssueCouponCandidate, requested_name: str) -> tuple[int, str]:
    """Score how well a sub-store issue candidate matches the requested coupon specification."""
    req_raw = (requested_name or "").strip().replace("卷", "券")
    req_raw = re.sub(r"^[「\"“【\[]+|[」\"”】\]]+$", "", req_raw).strip()
    cand_name = (cand.name or "").strip().replace("卷", "券")
    if not req_raw or not cand_name:
        return 0, "空名称"

    req_norm = _normalize_text(req_raw)
    req_core = _normalize_text(_strip_coupon_suffix(req_raw))
    cand_norm = _normalize_text(cand_name)
    cand_core = _normalize_text(_strip_coupon_suffix(cand_name))

    if req_norm == cand_norm or (req_core and req_core == cand_core):
        return 100, "名称精确匹配"

    # A) Duration coupon (e.g. '5小时', '三小时', '2小时券')
    req_hrs = extract_hours(req_raw)
    if req_hrs is not None:
        cand_hrs = extract_hours(cand_name)
        if cand_hrs is None or abs(cand_hrs - req_hrs) > 1e-6:
            return 0, f"时长不符(要求{req_hrs:g}小时)"
        score = 94
        if "时长" in (cand.type or "") or "时长" in cand_name:
            score += 3
        return score, f"时长精确匹配({req_hrs:g}小时)"

    # B) Synonym family (通宵/夜机/包夜, 早包/早鸟/早机/包早, 包天, 饮品/饮料)
    req_fams = detect_synonym_families(req_raw)
    cand_fams = detect_synonym_families(cand_name)
    req_nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", req_raw)]
    if req_nums:
        if not all(_has_standalone_number(cand_name, n) for n in req_nums):
            return 0, f"面额/数字要求不符({req_nums})"

    if req_fams:
        if not (req_fams & cand_fams):
            return 0, "券类不匹配"
        # Exact requested word present in candidate name gets slight preference over synonym
        exact_word = req_core and req_core in cand_norm
        return (96 if exact_word else 90), f"券类匹配({','.join(sorted(req_fams & cand_fams))})"

    # C) Pure yuan coupon
    req_yuan = _parse_pure_yuan_keyword(req_raw)
    if req_yuan is not None:
        if extract_hours(cand_name) is not None and "元" not in cand_name and "网费" not in cand_name:
            return 0, "时长券不匹配纯金额券"
        if _has_standalone_number(cand_name, req_yuan):
            if _PROMO_PAIR_RE.search(cand_name):
                return 72, f"满送活动券含数字({req_yuan:g})"
            return 94, f"面额精确匹配({req_yuan:g}元)"
        return 0, f"未匹配面额({req_yuan:g}元)"

    # D) Direct substring or fuzzy similarity
    if req_core and req_core in cand_norm:
        return 92, f"名称包含匹配({req_core})"
    if req_core and cand_core:
        ratio = SequenceMatcher(None, req_core, cand_core).ratio()
        overlap = len(set(req_core) & set(cand_core)) / max(1, len(set(req_core)))
        blended = 0.55 * ratio + 0.45 * overlap
        if blended >= 0.65:
            return int(round(blended * 88)), f"名称模糊匹配({blended:.2f})"

    return 0, "名称不匹配"


def select_issue_coupon_candidate(
    candidates: list[IssueCouponCandidate],
    requested_name: str,
    *,
    today: date | None = None,
) -> IssueSelectResult:
    """Choose the best valid, unlimited, all-area sub-store coupon candidate (坑 2 & 坑 3 & 坑 4).

    Selection priority when user did NOT request a specific zone:
      1) Must NOT be limited-claim (限领的不发; only '不限' / empty allowed)
      2) Must be within valid usable period (not expired / disabled / not-yet-started)
      3) Must match requested coupon spec (exact hours / synonym / yuan)
      4) Area priority: Explicit 全区域/全场/通用 (Tier 3) > Generic unrestricted name (Tier 2)
         -> NEVER randomly pick a zone-restricted coupon (大厅/包间/黑房/双人/VIP etc.)!
      5) Clean non-promo operational coupon preferred over 团购/抖音/首单/新人 activity coupons.
    """
    req_zones = extract_zone_markers(requested_name)
    rejected: list[dict[str, Any]] = []
    eligible_scored: list[tuple[tuple[int, int, int, int, int], IssueCouponCandidate, str, int]] = []

    for cand in candidates:
        # 1) Exclude limited-claim coupons (限领的不发)
        limited, lim_reason = is_limited_claim(cand.limit, cand.name)
        if limited:
            rejected.append(
                {
                    "id": cand.id,
                    "name": cand.name,
                    "limit": cand.limit,
                    "reason": lim_reason,
                }
            )
            continue

        # 2) Exclude expired / disabled / outside-valid-period coupons
        valid, val_reason = check_coupon_validity(
            name=cand.name,
            coupon_type=cand.type,
            limit_text=cand.limit,
            expire_text=cand.expire,
            today=today,
        )
        if not valid:
            rejected.append(
                {
                    "id": cand.id,
                    "name": cand.name,
                    "limit": cand.limit,
                    "reason": val_reason,
                }
            )
            continue

        # 3) Relevance match
        rel_score, rel_why = _score_issue_candidate_relevance(cand, requested_name)
        if rel_score < 65:
            rejected.append(
                {
                    "id": cand.id,
                    "name": cand.name,
                    "limit": cand.limit,
                    "reason": f"规格不符({rel_why})",
                }
            )
            continue

        # 4) Area tier evaluation
        # When customer requests a specific zone (e.g. '4小时大厅包时券'):
        #   Tier 4 = exact requested zone match (best!)
        #   Tier 3 = explicit 全区域/全场/通用 fallback (works in any zone!)
        #   Tier 2 = generic unrestricted coupon with NO conflicting zone markers (e.g. '4小时上网券')
        #   Reject = coupon restricted to a DIFFERENT conflicting zone (e.g. '包间4小时' when user asked for '大厅')
        cand_all_area = has_all_area_marker(cand.name)
        cand_zones = extract_zone_markers(cand.name)

        if req_zones:
            matched_zones = sum(1 for z in req_zones if z in cand.name.lower())
            if matched_zones == len(req_zones):
                area_tier = 4
            elif matched_zones > 0:
                area_tier = 3
            elif cand_all_area:
                area_tier = 3  # Fallback #1: explicit 全区域 / 全场 / 通用 coupon
            elif not cand_zones:
                area_tier = 2  # Fallback #2: generic unrestricted coupon (e.g. '4小时上网券' has no zone limit)
            else:
                rejected.append(
                    {
                        "id": cand.id,
                        "name": cand.name,
                        "limit": cand.limit,
                        "reason": f"区域冲突(要求{','.join(req_zones)}，该券仅限{','.join(cand_zones)})",
                    }
                )
                continue
        else:
            if cand_all_area:
                area_tier = 3  # Explicit 全区域 / 全场 / 通用 / 不限区域
            elif not cand_zones:
                area_tier = 2  # Generic unrestricted name (e.g. '5小时时长券', '通宵券')
            else:
                # Zone-restricted only (e.g. '大厅5小时券', '包间5小时券') -> DO NOT randomly guess!
                rejected.append(
                    {
                        "id": cand.id,
                        "name": cand.name,
                        "limit": cand.limit,
                        "reason": f"仅限特定区域({','.join(cand_zones)})，非全区域券",
                    }
                )
                continue

        # 5) Cleanliness preference: avoid 团购/抖音/美团/新人/充送 promo coupons if clean coupon exists
        has_promo_noise = any(p in cand.name for p in PROMO_NOISE_MARKERS)
        clean_tier = 0 if has_promo_noise else 1
        # Shorter canonical name breaks ties cleanly (e.g. '全区域5小时时长券' over '全区域5小时双十一活动券')
        rank_key = (area_tier, clean_tier, rel_score, -len(cand.name), -cand.row_index)
        eligible_scored.append((rank_key, cand, rel_why, area_tier))

    if not eligible_scored:
        suggestion = build_create_coupon_suggestion(requested_name)
        rej_preview = "；".join(f"「{r['name']}」({r['reason']})" for r in rejected[:5])
        reason = (
            f"子门店未找到符合条件的可发券「{requested_name}」（要求：全区域/无区域限制、有效期内、不限领）。"
            + (f"已过滤候选：{rej_preview}。" if rej_preview else "子门店查询返回 0 条候选券。")
            + f" {suggestion.get('hint', '')}"
        )
        return IssueSelectResult(
            status="need_create_or_human",
            selected=None,
            reason=reason.strip(),
            eligible=[],
            rejected=rejected,
            create_suggestion=suggestion,
        )

    eligible_scored.sort(key=lambda x: x[0], reverse=True)
    best_rank, best_cand, best_why, best_area_tier = eligible_scored[0]
    if req_zones:
        area_label = (
            "指定区域精准匹配"
            if best_area_tier >= 4
            else ("无对应区券·自动降级全区域券" if best_area_tier == 3 else "无对应区券·自动降级通用全区券")
        )
    else:
        area_label = "全区域优先" if best_area_tier == 3 else "通用无区域限制"

    eligible_dump = [
        {
            "row_index": c.row_index,
            "id": c.id,
            "type": c.type,
            "name": c.name,
            "limit": c.limit or "不限",
            "area_tier": tier,
            "query_used": c.query_used,
            "why": why,
        }
        for _, c, why, tier in eligible_scored[:10]
    ]

    return IssueSelectResult(
        status="matched",
        selected=best_cand,
        reason=(
            f"已选中子门店可发券「{best_cand.name}」(ID={best_cand.id}，限领={best_cand.limit or '不限'}，"
            f"{area_label}，{best_why}；共 {len(eligible_scored)} 张合格 / {len(rejected)} 张已过滤)"
        ),
        eligible=eligible_dump,
        rejected=rejected,
    )
