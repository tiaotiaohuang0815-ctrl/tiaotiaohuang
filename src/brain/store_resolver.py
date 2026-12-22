"""Multi-source store clue extraction and candidate-table disambiguation for Yinxing Web.

Extracts store identity from three sources (priority: alias > message text > sender group nickname + group title):
  1) Group title (session_name): e.g. "【VIP】【深圳BE电竞】售后群" -> city="深圳", brand="BE电竞"
  2) Sender group nickname: e.g. "BE电竞（南岭汇佳店）客服 @微信" -> branch_raw="南岭汇佳店", branch_core="南岭"
  3) Message body: e.g. "28555606 改一下临时会员螠蛇店" -> branch_raw="螠蛇店", branch_core="螠蛇"

Then builds a progressive search-query cascade (from strict to broad) for Yinxing's
space-tokenized store filter box, and scores/disambiguates multiple returned rows
using brand, city, branch similarity, and server-online green dot (.st-dot.on).
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.brain.colleague_duty import ColleagueDutyConfig, is_company_colleague

COMMON_PROVINCES = (
    "内蒙古", "黑龙江",
    "北京", "上海", "天津", "重庆", "河北", "山西", "辽宁", "吉林", "江苏", "浙江",
    "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南", "广东", "广西", "海南",
    "四川", "贵州", "云南", "西藏", "陕西", "甘肃", "青海", "宁夏", "新疆",
)

COMMON_CITIES = (
    "北京", "上海", "广州", "深圳", "成都", "重庆", "杭州", "武汉", "西安", "苏州",
    "南京", "天津", "郑州", "长沙", "东莞", "佛山", "宁波", "青岛", "沈阳", "合肥",
    "昆明", "无锡", "厦门", "济南", "福州", "哈尔滨", "长春", "大连", "石家庄", "太原",
    "南昌", "南宁", "贵阳", "海口", "兰州", "银川", "西宁", "呼和浩特", "乌鲁木齐", "拉萨",
    "绵阳", "珠海", "惠州", "中山", "江门", "湛江", "汕头", "揭阳", "泉州", "温州",
    "嘉兴", "金华", "台州", "绍兴", "常州", "南通", "徐州", "扬州", "盐城", "洛阳",
    "宜昌", "襄阳", "岳阳", "株洲", "衡阳", "赣州", "柳州", "桂林", "遵义", "德阳",
    "宜宾", "泸州", "南充", "乐山", "达州", "眉山", "内江", "自贡", "广安", "遂宁",
    "烟台", "潍坊", "临沂", "淄博", "济宁", "保定", "唐山", "廊坊", "沧州", "邯郸",
    # Additional prefecture / county-level cities seen across regional chains
    "济源", "淮滨", "乐平", "信阳", "景德镇", "南阳", "新乡", "焦作", "许昌", "商丘",
    "石河子", "喀什", "哈密", "阿克苏", "克拉玛依", "库车", "伊犁", "奎屯",
    "清远", "汕尾", "梅州", "肇庆", "韶关", "潮州", "阳江", "茂名", "云浮", "河源",
    "聊城", "德州", "滨州", "泰安", "枣庄", "威海", "日照", "菏泽", "东营",
    "漳州", "莆田", "宁德", "龙岩", "三明", "南平", "晋江",
    "芜湖", "蚌埠", "淮南", "马鞍山", "安庆", "阜阳", "宿州", "六安", "滁州",
    "湖州", "丽水", "衢州", "舟山", "义乌", "慈溪", "诸暨", "昆山", "常熟", "江阴", "溧阳",
    "荆州", "黄冈", "孝感", "十堰", "黄石", "咸宁", "恩施",
    "湘潭", "常德", "邵阳", "郴州", "永州", "怀化", "娄底", "益阳",
    "九江", "上饶", "宜春", "吉安", "抚州", "萍乡", "新余", "鹰潭",
    "玉林", "北海", "钦州", "贵港", "百色", "梧州", "曲靖", "玉溪", "大理", "丽江",
    "六盘水", "毕节", "安顺", "凯里", "都匀", "宝鸡", "咸阳", "渭南", "汉中", "榆林",
    "大同", "长治", "晋城", "临汾", "运城", "晋中", "包头", "鄂尔多斯", "赤峰", "鞍山",
)

ALL_REGIONS = tuple(dict.fromkeys(COMMON_CITIES + COMMON_PROVINCES))

GROUP_NOISE_TAGS = {
    "VIP", "SVIP", "重要客户", "核心客户", "重点客户", "内部", "外部", "售后", "售后群",
    "服务群", "运维群", "技术群", "群", "测试", "通知", "银杏", "银杏PLUS", "银杏PRO",
    "银杏VIP", "银杏版", "银杏云", "玩吧", "TM玩吧", "云端", "单店", "连锁",
    "超顽", "芸鹿",
}

GROUP_NOISE_TAG_RE = re.compile(
    r"^(?:S?VIP|重要客户|核心客户|重点客户|银杏(?:\s*(?:Plus|Pro|VIP|云|版))?|TM?玩吧|"
    r"银杏售后群?|售后群?|运维群?|服务群?|外部群?|内部群?|测试|超顽|芸鹿)$",
    re.IGNORECASE,
)

GROUP_TITLE_SUFFIX_RE = re.compile(
    r"(?:(?:银杏|TM)?(?:售后群|售后|服务群|外部群|客户群|运维群|交流群|VIP群|群))+\s*$",
    re.IGNORECASE,
)

ROLE_SUFFIX_RE = re.compile(
    r"(?:小客服|客服|店长|副店长|收银|前台|网管|经理|主管|老板|业主|运营|值班|早班|晚班|中班|通宵|"
    r"售后|技术|财务|人事|助理|专员|管理员|工作人员)[\dA-Za-z_-]*$"
)

BRAND_SUFFIXES = ("电竞馆", "电竞酒店", "电竞连锁", "连锁电竞", "电竞", "网咖", "网吧", "俱乐部", "黑房", "电玩", "联盟", "连锁")
SHORT_BRAND_SUFFIX_RE = re.compile(
    r"(?:电竞馆|电竞酒店|电竞连锁|连锁电竞|电竞|网咖|网吧|俱乐部|黑房|电玩|联盟|连锁)$",
    re.IGNORECASE,
)

# Deprecated / migrated / disabled store name markers observed in real Yinxing store tables
DEPRECATED_STORE_RE = re.compile(
    r"(?:禁止使用|禁用账号|已禁用|禁用|已停用|停用|已注销|注销|已迁移|【迁移】|\(迁移\)|（迁移）|测试门店|测试店)"
    r"|(?:(?:电竞|网咖|网吧|店)旧$)",
    re.IGNORECASE,
)

# Chain headquarters / master merchant markers (NOT an individual branch store)
CHAIN_HQ_STORE_RE = re.compile(r"(?:主连锁商户|主连锁|连锁总部|总部账号|连锁$)", re.IGNORECASE)

# Prefixes that often stick immediately before a branch name in Chinese messages (e.g. "临时会员螠蛇店")
TEXT_STORE_STOP_PREFIXES = (
    "临时会员", "普通会员", "白银会员", "黄金会员", "铂金会员", "钻石会员", "黑金会员", "至尊会员",
    "超级会员", "年卡会员", "月卡会员", "新会员", "老会员", "大会员", "会员等级", "会员",
    "改一下", "修改一下", "修改为", "改成", "改为", "调成", "调为", "升级到", "升到", "调到",
    "帮补", "补发", "扣除", "扣掉", "补网费", "扣网费", "网费", "优惠券", "抵扣券", "赠送券",
    "发一张", "发两张", "作废", "取消", "撤销", "麻烦", "帮忙", "请帮", "帮我", "给", "把", "将", "在",
)

# Mall / plaza / store suffixes to strip when computing core location stem (e.g. "南岭汇佳店" -> "南岭")
BRANCH_LONG_TAIL_NOISE_RE = re.compile(
    r"(?:旗舰店|概念店|形象店|体验店|总店|分店|直营店|加盟店|连锁店|电竞馆|电竞酒店|网咖|网吧|电竞)$"
)
BRANCH_TAIL_NOISE_RE = re.compile(
    r"(?:旗舰店|概念店|形象店|体验店|总店|分店|直营店|加盟店|连锁店|店|网咖|网吧|电竞馆|电竞)$"
)
ORDINAL_STORE_TAIL_RE = re.compile(r"[一二三四五六七八九十\d]店$")


def extract_short_brand(brand: str) -> str:
    """Strip generic venue/chain suffixes: '潮缇电竞' -> '潮缇', '酷猫联盟' -> '酷猫', 'BE电竞' -> 'BE'."""
    b = (brand or "").strip()
    if not b:
        return ""
    short = SHORT_BRAND_SUFFIX_RE.sub("", b).strip(" -_·")
    return short if len(short) >= 2 else ""


def is_deprecated_store_name(name: str) -> bool:
    """Return True if a store name carries disabled/migrated/legacy markers like '（禁止使用）' or '禁用账号'."""
    return bool(DEPRECATED_STORE_RE.search((name or "").strip()))


def is_chain_hq_store(name: str, *, server_id: str = "", mch_id: str = "", brand: str = "") -> bool:
    """Detect whether a store row represents a chain headquarters/parent record rather than a specific branch."""
    n = (name or "").strip()
    if not n:
        return False
    if CHAIN_HQ_STORE_RE.search(n):
        return True
    if server_id.strip() and mch_id.strip() and server_id.strip() == mch_id.strip():
        return True
    if brand:
        n_clean = re.sub(r"[\s（）()【】\[\]·•\-_]+", "", n).lower()
        b_clean = re.sub(r"[\s（）()【】\[\]·•\-_]+", "", brand).lower()
        sb_clean = extract_short_brand(brand).lower()
        # Also peel leading city/province so '<城市><品牌>' HQ stubs (e.g. '深圳酷玩电竞', '新疆巅峰电竞')
        # are properly recognized as chain HQ stubs rather than a specific branch store!
        n_peeled = n_clean
        for r in sorted(ALL_REGIONS, key=len, reverse=True):
            rl = r.lower()
            if n_peeled.startswith(rl) and len(n_peeled) > len(rl):
                n_peeled = n_peeled[len(rl) :]
                if n_peeled.startswith(("市", "省", "县", "区")) and len(n_peeled) > 2:
                    n_peeled = n_peeled[1:]
                break
        if n_clean == b_clean or n_peeled == b_clean or (sb_clean and (n_clean == sb_clean or n_peeled == sb_clean)):
            return True
    return False


def strip_branch_tail_noise(text: str) -> str:
    """Safely strip trailing store suffixes without mutilating short names like '缘分店' (-> '缘分') or '二店'."""
    s = (text or "").strip()
    if not s:
        return ""
    # Preserve ordinal store endings like '二店', '南京三店', '东门一店'
    if ORDINAL_STORE_TAIL_RE.search(s):
        return s
    # Only strip multi-char tail suffixes (e.g. '分店', '旗舰店', '网咖') if at least 2 chars remain!
    # This prevents '缘分店' from stripping '分店' into '缘'!
    m_long = BRANCH_LONG_TAIL_NOISE_RE.search(s)
    if m_long:
        stem = s[: m_long.start()].strip()
        if len(stem) >= 2:
            return stem
    # Otherwise strip single trailing '店' if at least 2 chars remain (e.g. '缘分店' -> '缘分', '星月店' -> '星月')
    if s.endswith("店") and len(s) >= 3:
        return s[:-1].strip()
    return s


class StoreAliasConfig(BaseModel):
    name: str = ""
    enabled: bool = True
    match_group: str = ""
    match_keywords: list[str] = Field(default_factory=list)
    server_id: str = ""
    mch_id: str = ""
    store_name: str = ""
    note: str = ""


class GroupOverrideConfig(BaseModel):
    group_pattern: str
    brand: str = ""
    city: str = ""


class DisambiguationConfig(BaseModel):
    prefer_single_online_store: bool = True
    escalate_on_ambiguity: bool = True


class StoreAliasesSettings(BaseModel):
    aliases: list[StoreAliasConfig] = Field(default_factory=list)
    group_overrides: list[GroupOverrideConfig] = Field(default_factory=list)
    ignore_sender_patterns: list[str] = Field(
        default_factory=lambda: [r"TM\s*玩吧[-—_\s]", r"^A玩吧", r"旋转牛马", r"^小助手$"]
    )
    colleague_duty: ColleagueDutyConfig = Field(default_factory=ColleagueDutyConfig)
    disambiguation: DisambiguationConfig = Field(default_factory=DisambiguationConfig)


class StoreClues(BaseModel):
    session_name: str = ""
    sender_name: str = ""
    brand: str = ""
    sub_brand: str = ""
    city: str = ""
    branch_raw: str = ""
    branch_clean: str = ""
    branch_core: str = ""
    branch_source: Literal["alias", "memory", "catalog", "text", "nickname", "llm", "group", "none"] = "none"
    matched_alias: StoreAliasConfig | None = None
    memory_hit: dict[str, Any] | None = None
    catalog_match: dict[str, Any] | None = None
    explicit_mch_id: str = ""
    explicit_server_id: str = ""
    search_queries: list[str] = Field(default_factory=list)


class StoreCandidate(BaseModel):
    row_index: int = 0
    server_id: str = ""
    mch_id: str = ""
    name: str = ""
    city: str = ""
    is_online: bool = False


class StoreDisambiguationResult(BaseModel):
    status: Literal["matched", "ambiguous", "not_found"]
    selected: StoreCandidate | None = None
    query_used: str = ""
    score: float = 0.0
    reason: str = ""
    candidates: list[dict[str, Any]] = Field(default_factory=list)


def is_ignored_sender(sender_name: str, patterns: list[str]) -> bool:
    name = (sender_name or "").strip()
    if not name:
        return False
    return any(re.search(pat, name, re.IGNORECASE) for pat in patterns if pat)


def parse_group_title(
    session_name: str,
    overrides: list[GroupOverrideConfig] | None = None,
) -> tuple[str, str]:
    """Extract (city, brand_or_store_name) from both chain and single-store group titles.

    Examples:
      - '【VIP】【深圳BE电竞】售后群'        -> ('深圳', 'BE电竞')
      - '【重要客户】【绵阳半糖电竞】售后群'   -> ('绵阳', '半糖电竞')
      - '【VIP】[银杏Plus]双子星电竞'        -> ('', '双子星电竞')
      - '【VIP】[银杏Plus]深圳双子星电竞售后群' -> ('深圳', '双子星电竞')
    """
    title = (session_name or "").strip()
    if not title:
        return "", ""

    for ov in overrides or []:
        if ov.group_pattern and re.search(ov.group_pattern, title):
            return ov.city.strip(), ov.brand.strip()

    city = ""
    brand = ""

    def _is_noise_tag(seg: str) -> bool:
        up = seg.strip().upper()
        return (not up) or (up in GROUP_NOISE_TAGS) or bool(GROUP_NOISE_TAG_RE.match(seg.strip()))

    # 1) Inspect non-noise bracketed segments: 【VIP】【深圳BE电竞】, 【东莞首漫电竞售后群】
    brackets = re.findall(r"[【\[（(]([^】\]）)]+)[】\]）)]", title)
    candidate_segments: list[str] = []
    for seg in brackets:
        cleaned_seg = GROUP_TITLE_SUFFIX_RE.sub("", seg.strip()).strip(" -_·/|")
        if cleaned_seg and not _is_noise_tag(cleaned_seg):
            candidate_segments.append(cleaned_seg)

    # 2) Also inspect text OUTSIDE brackets (critical for single-store titles like '【VIP】[银杏Plus]双子星电竞')
    outside = re.sub(r"[【\[（(][^】\]）)]+[】\]）)]", " ", title)
    outside = GROUP_TITLE_SUFFIX_RE.sub("", outside).strip(" -_·/|")
    # Strip leading channel/partner noise tokens before bracketed subject (e.g. '超顽', '芸鹿', '银杏PLUS')
    outside_parts = [p.strip(" -_·/|") for p in outside.split() if p.strip(" -_·/|")]
    for part in outside_parts:
        if part and not _is_noise_tag(part):
            # If a bracketed brand already exists, only use outside parts to pick up city/region (e.g. '佛山', '深圳')
            if candidate_segments and part in ALL_REGIONS:
                if not city:
                    city = part
            elif not candidate_segments:
                candidate_segments.append(part)

    # Match longer region names first (e.g. '黑龙江', '石河子', '乌鲁木齐')
    regions_sorted = sorted(ALL_REGIONS, key=len, reverse=True)
    for seg in candidate_segments:
        seg_work = seg
        for r in regions_sorted:
            if seg_work.startswith(r) and len(seg_work) > len(r):
                if not city:
                    city = r
                seg_work = seg_work[len(r) :].strip(" -_·")
                break
        if seg_work and not brand:
            brand = seg_work

    if not city:
        for r in regions_sorted:
            if r in title:
                city = r
                break

    return city, brand


def _clean_branch_stem(raw_branch: str, brand: str = "", city: str = "") -> tuple[str, str]:
    """Return (branch_clean, branch_core) from raw branch text like '南岭汇佳店' or '潮缇胜和店'."""
    s = (raw_branch or "").strip()
    s = re.sub(r"^[（(【\[\s\-_]+|[）)】\]\s\-_]+$", "", s)
    if brand and s.lower().startswith(brand.lower()) and len(s) > len(brand):
        s = s[len(brand) :].strip(" （()）【[]】-_")
    else:
        sb = extract_short_brand(brand)
        # Strip short brand prefix like '潮缇' from '潮缇胜和店' or '首漫' from '首漫长盛店'
        if sb and s.lower().startswith(sb.lower()) and len(s) > len(sb) + 1:
            s = s[len(sb) :].strip(" （()）【[]】-_")
    if city and s.startswith(city) and len(s) > len(city) + 1:
        s = s[len(city) :].strip(" （()）【[]】-_")
    else:
        for r in sorted(ALL_REGIONS, key=len, reverse=True):
            if s.startswith(r) and len(s) > len(r) + 1:
                s = s[len(r) :].strip(" （()）【[]】-_")
                break

    branch_clean = strip_branch_tail_noise(s) or s
    # Compute shorter core stem for compound branch+mall names (e.g. "南岭汇佳" -> "南岭")
    branch_core = branch_clean
    if re.fullmatch(r"[\u4e00-\u9fff]{4,6}", branch_clean):
        # First 2 Han characters are almost always the district/road/town core (e.g. 南岭汇佳 -> 南岭, 坂田百佳华 -> 坂田)
        branch_core = branch_clean[:2]
    return branch_clean, branch_core


def extract_nickname_clues(
    sender_name: str, brand: str = "", city: str = ""
) -> tuple[str, str, str]:
    """Extract (branch_raw, detected_brand, detected_city) from WeCom external group nicknames.

    Examples:
      - 'BE电竞（南岭汇佳店）客服 @微信'    -> ('南岭汇佳店', 'BE电竞', '')
      - 'BE电竞吉祥店小客服 @微信'        -> ('吉祥店', 'BE电竞', '')
      - '潮缇胜和店-成心怡'               -> ('胜和店', '潮缇电竞', '')
      - '酷玩电竞（富民店）-24H值班'      -> ('富民店', '酷玩电竞', '')
      - '小炸电竞 红鼎花园店'             -> ('红鼎花园店', '小炸电竞', '')
      - '深圳坪洲店_前台'                 -> ('坪洲店', '', '深圳')
      - '网翼网咖王珂19556416941'         -> ('网翼网咖', '网翼网咖', '')
      - '战地网咖.:'                      -> ('', '战地网咖', '')  [when brand == '战地网咖']
      - '活着太饿了 @微信'                -> ('', '', '')
    """
    nick = (sender_name or "").strip()
    if not nick:
        return "", "", ""

    # Strip @微信 / @企微 / @企业微信 / @任意外部企业名 (e.g. @轻酷电竞)
    nick = re.sub(r"\s*@[\u4e00-\u9fffA-Za-z0-9_·\-（）()]+$", "", nick).strip()
    detected_brand = ""
    detected_city = ""
    short_brand = extract_short_brand(brand)
    regions_sorted = sorted(ALL_REGIONS, key=len, reverse=True)

    def _peel_region(s: str) -> str:
        nonlocal detected_city
        if city and s.startswith(city) and len(s) > len(city) + 1:
            return s[len(city) :].strip()
        for r in regions_sorted:
            if s.startswith(r) and len(s) > len(r) + 1:
                detected_city = r
                return s[len(r) :].strip()
        return s

    # 1) Parenthesized store name: BE电竞（南岭汇佳店）客服 / 酷玩电竞（富民店）-24H值班
    m_paren = re.search(r"([（(【\[])([^（）()【\]】]{2,16}店)[）)】\]]", nick)
    if m_paren:
        prefix = nick[: m_paren.start()].strip(" -_·")
        if prefix and any(sfx in prefix for sfx in BRAND_SUFFIXES):
            detected_brand = prefix
        inner = _peel_region(m_paren.group(2).strip())
        return inner, detected_brand, detected_city

    # 2) Direct token containing '店' (e.g. 'BE电竞吉祥店小客服', '岭悦荟店 陈灵儿', '潮缇胜和店-成心怡', '轻酷棋牌+电竞京基百纳店')
    tokens = [t for t in re.split(r"[\s/|｜—\-_+]+", nick) if t.strip()]
    # Pre-scan earlier tokens for an explicit sub-brand like '小炸电竞' in '小炸电竞 红鼎花园店'
    for tok in tokens:
        t_clean = ROLE_SUFFIX_RE.sub("", tok).strip()
        if "店" not in t_clean and any(t_clean.endswith(sfx) for sfx in BRAND_SUFFIXES):
            m_b = re.search(
                r"([\u4e00-\u9fffA-Za-z0-9]{2,12}(?:电竞馆|电竞酒店|电竞|网咖|网吧|俱乐部))",
                t_clean,
            )
            if m_b:
                detected_brand = m_b.group(1)
                break

    for tok in tokens:
        tok = ROLE_SUFFIX_RE.sub("", tok).strip()
        if "店" not in tok:
            continue
        # Cut everything after the last '店'
        cut = tok[: tok.rfind("店") + 1]
        # Strip known brand prefix (full or short) if attached (e.g. BE电竞吉祥店 -> 吉祥店, 潮缇胜和店 -> 胜和店)
        if brand and cut.lower().startswith(brand.lower()) and len(cut) > len(brand) + 1:
            detected_brand = brand
            cut = cut[len(brand) :].strip()
        elif short_brand and cut.lower().startswith(short_brand.lower()) and len(cut) > len(short_brand) + 1:
            if not detected_brand:
                detected_brand = brand
            cut = cut[len(short_brand) :].strip()
        else:
            for sfx in BRAND_SUFFIXES:
                idx = cut.find(sfx)
                if idx != -1 and idx + len(sfx) < len(cut) - 1:
                    detected_brand = cut[: idx + len(sfx)]
                    cut = cut[idx + len(sfx) :].strip()
                    break
        cut = _peel_region(cut)
        if 2 <= len(cut) <= 14:
            return cut, detected_brand, detected_city

    # 3) Brand + location + role suffix WITHOUT explicit '店' (e.g. 'Be电竞福田中洲湾客服' -> '福田中洲湾')
    for tok in tokens:
        if "店" in tok:
            continue
        stripped = ROLE_SUFFIX_RE.sub("", tok).strip()
        if stripped != tok and stripped:
            for sfx in BRAND_SUFFIXES:
                idx = stripped.find(sfx)
                if idx != -1 and idx + len(sfx) < len(stripped) - 1:
                    sub_b = stripped[: idx + len(sfx)]
                    rem = stripped[idx + len(sfx) :].strip(" -_·")
                    if re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9]{2,8}", rem):
                        return rem, sub_b, detected_city

    # 4) Non-'店' venue name in nickname (e.g. '网翼网咖王珂19556416941' -> '网翼网咖', '战地网咖.:' -> '战地网咖')
    m_venue = re.search(
        r"([\u4e00-\u9fffA-Za-z0-9]{2,10}(?:电竞馆|电竞酒店|网咖|网吧|电竞))",
        nick,
    )
    if m_venue:
        venue = m_venue.group(1).strip()
        venue_peeled = _peel_region(venue)
        detected_brand = venue_peeled
        # If nickname's venue is a DIFFERENT store/brand than the group chain brand (e.g. '网翼网咖' inside '奇聚恒泰电竞'),
        # return it as branch_raw so it searches for that specific member venue!
        b_l = (brand or "").strip().lower()
        sb_l = short_brand.lower()
        v_l = venue_peeled.lower()
        same_as_group = bool(b_l and (v_l == b_l or b_l.endswith(v_l) or (sb_l and v_l == sb_l)))
        if not same_as_group and 3 <= len(venue_peeled) <= 14:
            return venue_peeled, detected_brand, detected_city
        return "", detected_brand, detected_city

    # 5) Short-brand + branch without '店' (e.g. '圳天西乡-左益京' where short_brand == '圳天' -> '西乡')
    if short_brand and tokens:
        first_tok = ROLE_SUFFIX_RE.sub("", tokens[0]).strip()
        if first_tok.lower().startswith(short_brand.lower()) and len(first_tok) > len(short_brand) + 1:
            rem = first_tok[len(short_brand) :].strip(" -_·")
            if re.fullmatch(r"[\u4e00-\u9fff]{2,5}", rem):
                return rem, brand, detected_city

    return "", detected_brand, detected_city


def extract_branch_from_nickname(sender_name: str, brand: str = "", city: str = "") -> tuple[str, str]:
    """Backward-compatible wrapper returning (branch_raw, detected_brand)."""
    branch_raw, detected_brand, _ = extract_nickname_clues(sender_name, brand=brand, city=city)
    return branch_raw, detected_brand


def extract_branch_from_text(text: str, brand: str = "", city: str = "") -> str:
    """Extract explicit store/branch name from message body, e.g. '28555606 改一下临时会员螠蛇店' -> '螠蛇店'."""
    if not text:
        return ""

    # 1) Explicit label: 门店：xxx / 网吧：xxx
    m_lbl = re.search(r"(?:门店|分店|网吧|商户)[：:\s]*([\u4e00-\u9fffA-Za-z0-9]{2,14})", text)
    if m_lbl:
        return m_lbl.group(1).strip()

    # 2) Inline '...店' anywhere in text, carefully stripping stuck prefixes like '临时会员'
    for m in re.finditer(r"([\u4e00-\u9fffA-Za-z0-9]{2,18}店)", text):
        seg = m.group(1)
        # Strip longest matching business prefix iteratively
        changed = True
        while changed:
            changed = False
            for pfx in sorted(TEXT_STORE_STOP_PREFIXES, key=len, reverse=True):
                idx = seg.find(pfx)
                if idx != -1 and idx + len(pfx) < len(seg) - 1:
                    seg = seg[idx + len(pfx) :]
                    changed = True
                    break
        if brand and seg.lower().startswith(brand.lower()) and len(seg) > len(brand) + 1:
            seg = seg[len(brand) :]
        if city and seg.startswith(city) and len(seg) > len(city) + 1:
            seg = seg[len(city) :]
        # Ignore generic words like "门店" / "本店" / "分店" / "我们店"
        if seg in ("门店", "本店", "分店", "总店", "新店", "老店", "我们店", "这家店", "那个店", "网店"):
            continue
        if 2 <= len(seg) <= 12:
            return seg

    return ""


def _build_search_queries(clues: StoreClues) -> list[str]:
    """Generate ordered Yinxing search queries from most specific to broadest."""
    queries: list[str] = []

    def add(q: str) -> None:
        q = re.sub(r"\s+", " ", (q or "").strip())
        if q and q not in queries:
            queries.append(q)

    # 1) Exact mch_id from alias or explicit input wins immediately
    if clues.explicit_mch_id:
        add(clues.explicit_mch_id)

    brand = clues.brand
    sub_brand = clues.sub_brand
    short_brand = extract_short_brand(brand)
    short_sub = extract_short_brand(sub_brand)
    city = clues.city
    b_raw = clues.branch_raw
    b_clean = clues.branch_clean
    b_core = clues.branch_core
    is_alliance = bool(brand and brand.endswith("联盟"))

    # Special case: nickname names a distinct member venue without '店' (e.g. '网翼网咖' inside '广州奇聚恒泰电竞')
    if sub_brand and b_raw and sub_brand.lower() == b_raw.lower() and sub_brand.lower() != brand.lower():
        if city:
            add(f"{city} {sub_brand}")
        add(sub_brand)
        if short_sub and short_sub != sub_brand:
            if city:
                add(f"{city} {short_sub}")
            add(short_sub)
        return queries

    # 2) Sub-brand first when group is an alliance (e.g. '轻网联盟' + '酷玩电竞 富民')
    if is_alliance and sub_brand and b_clean:
        add(f"{sub_brand} {b_clean}")
        if b_core and b_core != b_clean:
            add(f"{sub_brand} {b_core}")
        if short_sub and short_sub != sub_brand:
            add(f"{short_sub} {b_clean}")

    # 3) Brand + branch (eliminates cross-brand collisions like 轻酷电竞南岭店 vs BE电竞南岭店!)
    if brand and b_clean:
        add(f"{brand} {b_clean}")
    if brand and b_core and b_core != b_clean:
        add(f"{brand} {b_core}")
    # 3-char Han branch typo tolerance within the SAME brand (e.g. '金沙洲' -> '金沙' catches '绿道电竞【金沙州店】'!)
    if brand and re.fullmatch(r"[\u4e00-\u9fff]{3}", b_clean):
        add(f"{brand} {b_clean[:2]}")

    # 3b) Short brand + branch (catches '酷猫联盟' -> '酷猫 坪洲' matching '酷猫坪洲财富港店'!)
    if short_brand and short_brand != brand and b_clean:
        add(f"{short_brand} {b_clean}")
        if b_core and b_core != b_clean:
            add(f"{short_brand} {b_core}")
        if re.fullmatch(r"[\u4e00-\u9fff]{3}", b_clean):
            add(f"{short_brand} {b_clean[:2]}")

    # 3c) Non-alliance sub-brand + branch (e.g. '小炸电竞 红鼎花园')
    if not is_alliance and sub_brand and b_clean:
        add(f"{sub_brand} {b_clean}")
        if b_core and b_core != b_clean:
            add(f"{sub_brand} {b_core}")

    # 4) City + branch
    if city and b_clean:
        add(f"{city} {b_clean}")
    if city and b_core and b_core != b_clean:
        add(f"{city} {b_core}")

    # 5) Branch alone (clean then core)
    if b_clean:
        add(b_clean)
    if b_core and b_core != b_clean:
        add(b_core)

    # 6) Brand / city fallback if no branch found at all
    if not b_clean and brand:
        if city:
            add(f"{city} {brand}")
            # Also add bare brand in case store row has blank city in Yinxing
            add(brand)
        else:
            add(brand)
            # Dynamic unknown-county split: if >=6 Han chars ending in venue suffix (e.g. '宿松星辰电竞' -> '宿松 星辰电竞')
            if re.fullmatch(r"[\u4e00-\u9fff]{6,}", brand) and any(brand.endswith(sfx) for sfx in BRAND_SUFFIXES):
                add(f"{brand[:2]} {brand[2:]}")

    return queries


class StoreResolver:
    """Resolves store clues across aliases, chain store catalog, text, sender nickname, and group title."""

    def __init__(
        self,
        config: StoreAliasesSettings | None = None,
        catalog: Any | None = None,
        memory_engine: Any | None = None,
    ) -> None:
        self.config = config or StoreAliasesSettings()
        self.catalog = catalog
        self.memory_engine = memory_engine

    def is_ignored_sender(self, sender_name: str, discovered_colleagues: list[str] | None = None) -> bool:
        if is_ignored_sender(sender_name, self.config.ignore_sender_patterns):
            return True
        if self.config.colleague_duty.enabled and is_company_colleague(
            sender_name,
            self.config.colleague_duty,
            discovered_names=discovered_colleagues,
        ):
            return True
        return False

    def resolve_clues(
        self,
        *,
        session_name: str,
        sender_name: str,
        text: str,
        llm_store_keyword: str = "",
    ) -> StoreClues:
        city, brand = parse_group_title(session_name, self.config.group_overrides)

        # Check explicit numeric mch_id in llm_store_keyword (4~7 digits)
        explicit_mch_id = ""
        if llm_store_keyword and re.fullmatch(r"\d{4,7}", llm_store_keyword.strip()):
            explicit_mch_id = llm_store_keyword.strip()

        # Check alias table FIRST:
        # - If match_group is set and match_keywords is empty -> whole single-store group binding!
        # - If match_keywords is non-empty -> requires keyword match (and group match if match_group set).
        combined = f"{session_name} {sender_name} {text} {llm_store_keyword}"
        for alias in self.config.aliases:
            if not alias.enabled:
                continue
            has_group = bool(alias.match_group.strip())
            has_kws = bool([k for k in alias.match_keywords if k.strip()])
            if not has_group and not has_kws:
                continue
            if has_group and alias.match_group.strip().lower() not in session_name.lower():
                continue
            if has_kws and not any(
                kw.strip() and kw.strip().lower() in combined.lower() for kw in alias.match_keywords
            ):
                continue

            b_clean, b_core = _clean_branch_stem(alias.store_name or alias.name, brand, city)
            clues = StoreClues(
                session_name=session_name,
                sender_name=sender_name,
                brand=brand,
                city=city,
                branch_raw=alias.store_name or alias.name,
                branch_clean=b_clean,
                branch_core=b_core,
                branch_source="alias",
                matched_alias=alias,
                explicit_mch_id=alias.mch_id.strip(),
                explicit_server_id=alias.server_id.strip(),
            )
            clues.search_queries = _build_search_queries(clues)
            return clues

        # Priority 1.5 & 2: Learned Human Memories vs Explicit Text Store Mention vs Chain Catalog
        # Safety invariant: an EXPLICIT store named in message body text (e.g. '改一下临时会员螠蛇店')
        # ALWAYS takes priority over a sender's default `sender_store` memory!
        bound_chain_id = ""
        catalog_result_dict: dict[str, Any] | None = None
        cat_res: Any | None = None
        if self.catalog is not None and getattr(self.catalog, "chains", None):
            from src.brain.store_catalog import StoreCatalogMatcher

            matcher = StoreCatalogMatcher(self.catalog)
            bound_chain = matcher.find_chain_for_group(session_name)
            if bound_chain is not None:
                bound_chain_id = bound_chain.id
            cat_res = matcher.match(
                session_name=session_name,
                sender_name=sender_name,
                text=text,
                llm_store_keyword=llm_store_keyword,
            )
            if cat_res.status != "no_chain_bound":
                catalog_result_dict = cat_res.model_dump()

        branch_from_text = extract_branch_from_text(text, brand=brand, city=city)
        has_explicit_text_store = bool(
            branch_from_text or (cat_res is not None and cat_res.status == "matched" and cat_res.source in ("text", "explicit_id"))
        )

        # 1.5a) Keyword store memory matching explicit text mention
        if self.memory_engine is not None and not explicit_mch_id:
            text_mem = self.memory_engine.recall_store_from_text(
                session_name=session_name,
                text=text,
                chain_id=bound_chain_id,
            )
            if text_mem is not None and text_mem.mch_id:
                b_clean, b_core = _clean_branch_stem(text_mem.store_name, brand, city)
                clues = StoreClues(
                    session_name=session_name,
                    sender_name=sender_name,
                    brand=brand,
                    city=city,
                    branch_raw=text_mem.store_name or text_mem.mch_id,
                    branch_clean=b_clean,
                    branch_core=b_core,
                    branch_source="memory",
                    memory_hit=text_mem.model_dump(),
                    catalog_match=catalog_result_dict,
                    explicit_mch_id=text_mem.mch_id.strip(),
                    explicit_server_id=text_mem.server_id.strip(),
                )
                clues.search_queries = _build_search_queries(clues)
                return clues

        # 1.5b) Learned same-person (`sender_store`) or same-branch (`keyword_store`) memory
        #       Only fires when the message text did NOT explicitly override with another store!
        if self.memory_engine is not None and not explicit_mch_id and not has_explicit_text_store:
            mem_hit = self.memory_engine.recall_store(
                session_name=session_name,
                sender_name=sender_name,
                text=text,
                chain_id=bound_chain_id,
            )
            if mem_hit is not None and mem_hit.mch_id:
                b_clean, b_core = _clean_branch_stem(mem_hit.store_name, brand, city)
                clues = StoreClues(
                    session_name=session_name,
                    sender_name=sender_name,
                    brand=brand,
                    city=city,
                    branch_raw=mem_hit.store_name or mem_hit.mch_id,
                    branch_clean=b_clean,
                    branch_core=b_core,
                    branch_source="memory",
                    memory_hit=mem_hit.model_dump(),
                    catalog_match=catalog_result_dict,
                    explicit_mch_id=mem_hit.mch_id.strip(),
                    explicit_server_id=mem_hit.server_id.strip(),
                )
                clues.search_queries = _build_search_queries(clues)
                return clues

        # Priority 2: Chain-scoped exported store catalog fuzzy matching (exact mch_id resolution!)
        if cat_res is not None and cat_res.status == "matched" and cat_res.selected is not None:
            st = cat_res.selected
            b_clean, b_core = _clean_branch_stem(st.name, brand, city)
            clues = StoreClues(
                session_name=session_name,
                sender_name=sender_name,
                brand=brand,
                city=st.city or city,
                branch_raw=st.name,
                branch_clean=b_clean,
                branch_core=b_core,
                branch_source="catalog",
                catalog_match=catalog_result_dict,
                explicit_mch_id=st.mch_id.strip(),
                explicit_server_id=st.server_id.strip(),
            )
            clues.search_queries = _build_search_queries(clues)
            return clues

        # Extract branch from message text (highest priority over nickname when customer explicitly names a store)
        branch_from_nick, nick_brand, nick_city = extract_nickname_clues(sender_name, brand=brand, city=city)

        # Dynamic unknown-county split: if group brand ends with nick_brand (e.g. '宿松暴风电竞' ends with '暴风电竞')
        if nick_brand and brand and not city and brand.lower().endswith(nick_brand.lower()) and len(brand) > len(nick_brand):
            prefix_region = brand[: len(brand) - len(nick_brand)].strip(" -_·")
            if 2 <= len(prefix_region) <= 4:
                city = prefix_region
                brand = nick_brand

        # Nickname city overrides alliance headquarters city (e.g. '深圳坪洲店_前台' inside '汕头酷猫联盟')
        if nick_city and nick_city != city:
            city = nick_city

        sub_brand = ""
        if not brand and nick_brand:
            brand = nick_brand
        elif nick_brand and brand and nick_brand.lower() != brand.lower():
            # Preserve distinct member/sub-brand (e.g. '酷玩电竞' in '轻网联盟', '网翼网咖' in '奇聚恒泰电竞')
            sb_group = extract_short_brand(brand).lower()
            if nick_brand.lower() != sb_group:
                sub_brand = nick_brand

        branch_raw = ""
        branch_source: Literal["alias", "text", "nickname", "llm", "group", "none"] = "none"
        if branch_from_text:
            branch_raw = branch_from_text
            branch_source = "text"
        elif branch_from_nick:
            branch_raw = branch_from_nick
            branch_source = "nickname"
        elif llm_store_keyword and not explicit_mch_id:
            branch_raw = llm_store_keyword.strip()
            branch_source = "llm"
        elif brand:
            branch_source = "group"

        # If branch_raw is itself a distinct sub-brand venue (e.g. '网翼网咖'), keep full venue name in branch_clean
        if sub_brand and branch_raw.lower() == sub_brand.lower():
            branch_clean = branch_raw
            branch_core = extract_short_brand(branch_raw) or branch_raw
        else:
            branch_clean, branch_core = _clean_branch_stem(branch_raw, brand=sub_brand or brand, city=city)
        clues = StoreClues(
            session_name=session_name,
            sender_name=sender_name,
            brand=brand,
            sub_brand=sub_brand,
            city=city,
            branch_raw=branch_raw,
            branch_clean=branch_clean,
            branch_core=branch_core,
            branch_source=branch_source,
            catalog_match=catalog_result_dict,
            explicit_mch_id=explicit_mch_id,
        )
        clues.search_queries = _build_search_queries(clues)
        return clues

    def disambiguate(
        self,
        clues: StoreClues,
        candidates: list[StoreCandidate],
        *,
        query_used: str = "",
    ) -> StoreDisambiguationResult:
        """Pick the unique right store from Yinxing's search result rows, or escalate safely if ambiguous."""
        if not candidates:
            return StoreDisambiguationResult(
                status="not_found",
                query_used=query_used,
                reason=f"搜索「{query_used}」未返回任何门店",
                candidates=[],
            )

        # 1) Exact mch_id match (e.g. from alias, learned memory, or verified chain catalog)
        if clues.explicit_mch_id:
            for c in candidates:
                if c.mch_id.strip() == clues.explicit_mch_id and (
                    not clues.explicit_server_id or c.server_id.strip() == clues.explicit_server_id
                ):
                    return StoreDisambiguationResult(
                        status="matched",
                        selected=c,
                        query_used=query_used,
                        score=100.0,
                        reason=f"精准命中商户ID {c.mch_id}（{c.name}）",
                        candidates=[{**c.model_dump(), "score": 100.0, "notes": ["商户ID精准匹配"]}],
                    )
            # Hard safety: when explicitly querying by exact mch_id and that mch_id is NOT in candidates
            # (e.g. loadStores race or migrated merchant), NEVER fall through to fuzzy scoring on unrelated HQ rows!
            if query_used.strip() == clues.explicit_mch_id:
                return StoreDisambiguationResult(
                    status="not_found",
                    query_used=query_used,
                    reason=f"精确商户ID「{clues.explicit_mch_id}」未出现在当前筛选结果中（防误选其他门店/总店）",
                    candidates=[c.model_dump() for c in candidates[:5]],
                )

        # 2) Score all candidate rows by brand/sub-brand + branch + city + active-record hygiene + online status
        scored: list[tuple[float, list[str], StoreCandidate]] = []
        brand_l = clues.brand.lower()
        sub_brand_l = clues.sub_brand.lower()
        short_brand_l = extract_short_brand(clues.brand).lower()
        short_sub_l = extract_short_brand(clues.sub_brand).lower()
        city_l = clues.city.lower()
        clean_l = clues.branch_clean.lower()
        core_l = clues.branch_core.lower()
        # Only penalize empty server_id / deprecated markers when valid active rows also exist in candidates
        has_any_server_id = any(c.server_id.strip() for c in candidates)
        has_any_non_deprecated = any(not is_deprecated_store_name(c.name) for c in candidates)
        active_branch_count = sum(
            1
            for c in candidates
            if (not is_deprecated_store_name(c.name))
            and (c.server_id.strip() or not has_any_server_id)
            and (not is_chain_hq_store(c.name, server_id=c.server_id, mch_id=c.mch_id, brand=clues.brand))
        )

        for c in candidates:
            score = 0.0
            notes: list[str] = []
            name_l = c.name.lower()
            c_city_l = c.city.lower()

            # Check brand / sub_brand (pick whichever matches better — crucial for alliance groups!)
            brand_pts = 0.0
            brand_note = ""
            if brand_l or sub_brand_l:
                options: list[tuple[float, str]] = []
                for lbl, b_full, b_short in (
                    (clues.brand, brand_l, short_brand_l),
                    (clues.sub_brand, sub_brand_l, short_sub_l),
                ):
                    if not b_full:
                        continue
                    if name_l == b_full:
                        options.append((70.0, f"+70 店名完全匹配({lbl})"))
                    elif b_full in name_l:
                        options.append((50.0, f"+50 品牌/店名命中({lbl})"))
                    elif b_short and len(b_short) >= 2 and b_short in name_l:
                        options.append((35.0, f"+35 品牌简称命中({b_short})"))
                if options:
                    brand_pts, brand_note = max(options, key=lambda x: x[0])
                else:
                    brand_pts = -30.0
                    brand_note = f"-30 品牌不符(期望{clues.sub_brand or clues.brand})"
                score += brand_pts
                notes.append(brand_note)

            if clean_l and clean_l in name_l:
                score += 40.0
                notes.append(f"+40 完整分店命中({clues.branch_clean})")
            elif core_l and core_l in name_l:
                score += 28.0
                notes.append(f"+28 核心分店词命中({clues.branch_core})")
            elif re.fullmatch(r"[\u4e00-\u9fff]{3}", clean_l) and clean_l[:2] in name_l:
                score += 24.0
                notes.append(f"+24 分店前缀命中({clues.branch_clean[:2]})")

            if city_l:
                if city_l in c_city_l or city_l in name_l:
                    score += 15.0
                    notes.append(f"+15 城市命中({clues.city})")
                elif c_city_l:
                    score -= 15.0
                    notes.append(f"-15 城市不符({c.city})")

            if has_any_non_deprecated and is_deprecated_store_name(c.name):
                score -= 60.0
                notes.append("-60 停用/禁止/迁移旧记录")
            if has_any_server_id and not c.server_id.strip():
                score -= 50.0
                notes.append("-50 空服务器无效记录")

            if c.is_online:
                notes.append("服务端在线")
            else:
                notes.append("服务端离线")

            scored.append((score, notes, c))

        scored.sort(key=lambda item: (item[0], 1 if item[2].is_online else 0), reverse=True)
        debug_list = [
            {**cand.model_dump(), "score": sc, "notes": notes}
            for sc, notes, cand in scored
        ]

        # Reject candidates if even the best score is clearly mismatched (e.g. brand mismatch)
        top_score, top_notes, top_cand = scored[0]
        if (brand_l or sub_brand_l) and top_score < 20.0:
            return StoreDisambiguationResult(
                status="not_found",
                query_used=query_used,
                score=top_score,
                reason=f"候选门店与群品牌「{clues.sub_brand or clues.brand}」不匹配，最高分 {top_score:.0f}",
                candidates=debug_list,
            )

        # Safety guard: if NO branch clue was extracted (branch_source == 'group') and this is a multi-store chain
        # (>= 3 active branch stores returned), NEVER silently select the chain headquarters record!
        if (
            clues.branch_source == "group"
            and active_branch_count >= 3
            and is_chain_hq_store(
                top_cand.name,
                server_id=top_cand.server_id,
                mch_id=top_cand.mch_id,
                brand=clues.brand,
            )
        ):
            return StoreDisambiguationResult(
                status="ambiguous",
                query_used=query_used,
                score=top_score,
                reason=(
                    f"群「{clues.session_name}」为多门店连锁大群（共 {active_branch_count} 家分店），"
                    "当前正文与发送人昵称均未提供分店线索，禁止自动落到总连锁账号，请人工确认具体分店。"
                ),
                candidates=debug_list,
            )

        # Find all candidates tied at top_score
        tied = [item for item in scored if abs(item[0] - top_score) < 1e-6]
        if len(tied) == 1:
            return StoreDisambiguationResult(
                status="matched",
                selected=top_cand,
                query_used=query_used,
                score=top_score,
                reason=f"唯一高分命中：{top_cand.name}（商户ID {top_cand.mch_id}；{'，'.join(top_notes)}）",
                candidates=debug_list,
            )

        # Multiple tied candidates (e.g. two 'BE电竞南岭店' or cross-server migrated stores!)
        if self.config.disambiguation.prefer_single_online_store:
            # 1) Cross-server online quorum: count online stores per server_id in returned table
            srv_online_counts: dict[str, int] = {}
            for _sc, _nts, cand in scored:
                if cand.is_online:
                    srv_online_counts[cand.server_id] = srv_online_counts.get(cand.server_id, 0) + 1
            tied_srvs = {item[2].server_id for item in tied}
            if len(tied_srvs) > 1 and srv_online_counts:
                ranked_srvs = sorted(
                    ((srv_online_counts.get(s, 0), s) for s in tied_srvs),
                    reverse=True,
                )
                if ranked_srvs[0][0] > ranked_srvs[1][0]:
                    dom_srv = ranked_srvs[0][1]
                    on_dom = [item[2] for item in tied if item[2].server_id == dom_srv]
                    on_dom_online = [c for c in on_dom if c.is_online]
                    pool = on_dom_online if on_dom_online else on_dom
                    if len(pool) == 1:
                        winner = pool[0]
                        return StoreDisambiguationResult(
                            status="matched",
                            selected=winner,
                            query_used=query_used,
                            score=top_score,
                            reason=(
                                f"跨服务器在线门店数消歧命中主服 {dom_srv}（{ranked_srvs[0][0]}店在线）："
                                f"{winner.name}（商{winner.mch_id}）"
                            ),
                            candidates=debug_list,
                        )

            # 2) Single online store among tied candidates (same server or equal server quorum)
            online_tied = [item for item in tied if item[2].is_online]
            if len(online_tied) == 1:
                winner = online_tied[0][2]
                return StoreDisambiguationResult(
                    status="matched",
                    selected=winner,
                    query_used=query_used,
                    score=top_score,
                    reason=(
                        f"同名多店消歧命中唯一在线门店：{winner.name}（商户ID {winner.mch_id}，"
                        f"其余 {len(tied) - 1} 家同分门店离线）"
                    ),
                    candidates=debug_list,
                )

        if self.config.disambiguation.escalate_on_ambiguity:
            summary_tied = " / ".join(
                f"{c.name}(服{c.server_id}/商{c.mch_id}/{'在线' if c.is_online else '离线'})"
                for _, _, c in tied
            )
            return StoreDisambiguationResult(
                status="ambiguous",
                query_used=query_used,
                score=top_score,
                reason=(
                    f"存在 {len(tied)} 家同分门店无法唯一确定：{summary_tied}。"
                    "请人工确认或在控制台「门店识别与别名」为该群昵称/关键词绑定精确商户ID。"
                ),
                candidates=debug_list,
            )

        return StoreDisambiguationResult(
            status="matched",
            selected=top_cand,
            query_used=query_used,
            score=top_score,
            reason=f"多店同分回退首行：{top_cand.name}（商户ID {top_cand.mch_id}）",
            candidates=debug_list,
        )
