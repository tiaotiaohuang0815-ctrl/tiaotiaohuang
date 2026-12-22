"""Chain-scoped store catalog & fuzzy matching engine (lexical + pinyin + alias + LLM tiebreaker).

Supports:
- Binding each WeCom group (both multi-store chain groups AND separately created single-store groups)
  to its parent chain's exported store list (`server_id`, `mch_id`, `name`, `city`, `aliases`).
- Running the same unified 3-level identification pipeline on every message:
    Level 1: Explicit store name in message body (e.g. '28555606 改一下临时会员螠蛇店')
    Level 2: Branch clue in sender's group nickname (e.g. 'BE电竞（南岭汇佳店）客服 @微信')
    Level 3: Store name in group title (e.g. '【VIP】[银杏Plus]双子星电竞' -> '双子星电竞')
- Importing store lists from CSV / TSV (Excel copy-paste) / JSON (Yinxing `/api/account/stores` or `wblist.json`).
"""

from __future__ import annotations

import csv
import io
import json
import re
from difflib import SequenceMatcher
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.brain.store_resolver import (
    ALL_REGIONS,
    extract_branch_from_text,
    extract_nickname_clues,
    extract_short_brand,
    is_chain_hq_store,
    is_deprecated_store_name,
    parse_group_title,
    strip_branch_tail_noise,
)

try:
    from pypinyin import Style, lazy_pinyin  # type: ignore

    _HAS_PYPINYIN = True
except ImportError:
    _HAS_PYPINYIN = False


class CatalogStore(BaseModel):
    server_id: str = ""
    mch_id: str
    name: str
    city: str = ""
    aliases: list[str] = Field(default_factory=list)
    enabled: bool = True
    is_online: bool | None = None


class ServerOnlineSummary(BaseModel):
    server_id: str
    total_stores: int = 0
    enabled_stores: int = 0
    online_stores: int = 0
    offline_stores: int = 0
    unknown_stores: int = 0
    is_dominant: bool = False


class ChainCatalog(BaseModel):
    id: str
    name: str
    brand: str = ""
    city: str = ""
    group_patterns: list[str] = Field(default_factory=list)
    stores: list[CatalogStore] = Field(default_factory=list)


class StoreCatalogSettings(BaseModel):
    fuzzy_min_score: float = Field(default=0.62, ge=0.2, le=1.0)
    fuzzy_margin: float = Field(default=0.12, ge=0.0, le=0.5)
    use_llm_tiebreaker: bool = True
    prefer_active_server: bool = True
    auto_sync_enabled: bool = True
    auto_sync_interval_hours: float = Field(default=6.0, ge=0.5, le=168.0)
    auto_bind_new_groups: bool = True
    chains: list[ChainCatalog] = Field(default_factory=list)


class CatalogMatchCandidate(BaseModel):
    server_id: str = ""
    mch_id: str
    name: str
    city: str = ""
    is_online: bool | None = None
    server_online_count: int = 0
    score: float
    matched_via: str = ""
    notes: list[str] = Field(default_factory=list)


class CatalogMatchResult(BaseModel):
    status: Literal["matched", "ambiguous", "not_found", "no_chain_bound"]
    chain_id: str = ""
    chain_name: str = ""
    dominant_server_id: str = ""
    server_stats: list[ServerOnlineSummary] = Field(default_factory=list)
    source: Literal["text", "nickname", "group", "explicit_id", "llm_tiebreaker", "none"] = "none"
    query: str = ""
    selected: CatalogStore | None = None
    score: float = 0.0
    reason: str = ""
    candidates: list[CatalogMatchCandidate] = Field(default_factory=list)


def analyze_chain_servers(stores: list[CatalogStore]) -> tuple[str, list[ServerOnlineSummary]]:
    """Aggregate online/offline store counts per server_id to detect migrated active server."""
    by_srv: dict[str, ServerOnlineSummary] = {}
    for st in stores:
        sid = (st.server_id or "").strip() or "未填写"
        rec = by_srv.get(sid)
        if rec is None:
            rec = ServerOnlineSummary(server_id=sid)
            by_srv[sid] = rec
        rec.total_stores += 1
        if st.enabled:
            rec.enabled_stores += 1
            if st.is_online is True:
                rec.online_stores += 1
            elif st.is_online is False:
                rec.offline_stores += 1
            else:
                rec.unknown_stores += 1

    ranked = sorted(
        by_srv.values(),
        key=lambda r: (r.online_stores, r.enabled_stores, r.total_stores),
        reverse=True,
    )
    dominant = ""
    valid_ranked = [r for r in ranked if r.server_id != "未填写"]
    if valid_ranked and valid_ranked[0].online_stores > 0:
        if len(valid_ranked) == 1 or valid_ranked[0].online_stores > valid_ranked[1].online_stores:
            dominant = valid_ranked[0].server_id
            valid_ranked[0].is_dominant = True
    return dominant, ranked


def _normalize_store_text(text: str, *, brand: str = "", city: str = "") -> str:
    s = (text or "").strip().lower()
    # Strip leading category/tag brackets BEFORE brand stripping (e.g. '[商业区]星美电竞（龙华百佳华店）' -> '龙华百佳华')
    s = re.sub(
        r"^(?:[\[【](?:商业区|学校店|校园店|社区店|旗舰店|标准店|概念店|尊享店|黑金店|新店|老店|测试店?)[\]】]\s*)+",
        "",
        s,
    )
    s = re.sub(r"[\s（）()【】\[\]·•\-_/|｜,，.。]+", "", s)

    def _peel_region(val: str) -> str:
        if city:
            c = city.strip().lower()
            if c and val.startswith(c) and len(val) > len(c):
                val = val[len(c) :]
                if val.startswith(("市", "省", "县", "区")) and len(val) > 2:
                    val = val[1:]
                return val
        for r in sorted(ALL_REGIONS, key=len, reverse=True):
            rl = r.lower()
            if val.startswith(rl) and len(val) > len(rl) + 1:
                val = val[len(rl) :]
                if val.startswith(("市", "省", "县", "区")) and len(val) > 2:
                    val = val[1:]
                return val
        return val

    # 1) Peel leading city/province BEFORE brand (handles '广东绿道电竞【海丰店】', '乐平市战地网咖', '喀什市趣丸电竞乐活店')
    s = _peel_region(s)

    # 2) Peel brand (full or short), guarding against stripping short_brand down to a bare venue suffix like '网咖'
    if brand:
        b = re.sub(r"[\s（）()【】\[\]]+", "", brand.strip().lower())
        if b and s == b:
            pass
        elif b and s.startswith(b) and len(s) > len(b):
            s = s[len(b) :]
            # Also peel city if it appeared right after brand (e.g. '首漫电竞合肥万象公馆店')
            s = _peel_region(s)
        else:
            sb = extract_short_brand(brand).lower()
            if sb and len(sb) >= 2 and s.startswith(sb) and len(s) > len(sb) + 1:
                rem = s[len(sb) :]
                if rem not in ("电竞", "电竞馆", "电竞酒店", "网咖", "网吧", "联盟", "连锁", "俱乐部"):
                    s = rem
                    s = _peel_region(s)

    stripped = strip_branch_tail_noise(s).strip()
    return stripped or s


def _to_pinyin(text: str) -> str:
    if not text or not _HAS_PYPINYIN:
        return text.lower()
    return "".join(lazy_pinyin(text, style=Style.NORMAL)).lower()


def _char_jaccard(a: str, b: str) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def score_pair(query: str, target: str, *, brand: str = "", city: str = "") -> tuple[float, list[str]]:
    """Compute fuzzy match score in [0.0, 1.0] combining exact, bidirectional containment, sequence, and pinyin."""
    q_raw = re.sub(r"[\s（）()【】\[\]]+", "", (query or "").strip().lower())
    t_raw = re.sub(r"[\s（）()【】\[\]]+", "", (target or "").strip().lower())
    if not q_raw or not t_raw:
        return 0.0, []

    if q_raw == t_raw:
        return 1.0, ["名称完全一致"]

    q_norm = _normalize_store_text(query, brand=brand, city=city)
    t_norm = _normalize_store_text(target, brand=brand, city=city)
    if not q_norm or not t_norm:
        return 0.0, []

    if q_norm == t_norm:
        return 0.99, [f"核心店名完全一致({q_norm})"]

    notes: list[str] = []
    best = 0.0

    # Bidirectional containment (e.g. query='南岭汇佳' contains store='南岭', or store='岭悦荟' contains query='岭悦')
    if q_norm in t_norm:
        ratio = len(q_norm) / max(1, len(t_norm))
        sc = 0.84 + 0.13 * ratio
        if sc > best:
            best = sc
            notes = [f"店名包含关键词({q_norm}⊂{t_norm})"]
    elif t_norm in q_norm and len(t_norm) >= 2:
        ratio = len(t_norm) / max(1, len(q_norm))
        sc = 0.82 + 0.12 * ratio
        if sc > best:
            best = sc
            notes = [f"关键词包含核心店名({t_norm}⊂{q_norm})"]

    # District-prefix peeling (e.g. '宝安华强' -> '华强' starts '华强广场' in '星美电竞（华强广场店）').
    # Require `t_norm.startswith(q_peeled)` so '龙华百佳华' (peeled '百佳华') NEVER falsely boosts '坂田百佳华'!
    _DISTRICT_PREFIXES = (
        "宝安", "龙华", "龙岗", "南山", "福田", "罗湖", "光明", "坪山", "盐田", "大鹏",
        "番禺", "天河", "白云", "海珠", "越秀", "荔湾", "黄埔", "花都", "增城",
        "南海", "顺德", "禅城", "三水", "高明",
        "雁塔", "碑林", "莲湖", "新城", "未央", "长安", "高新", "兰山", "甘井子", "沙河口", "西岗",
    )
    for dp in _DISTRICT_PREFIXES:
        if q_norm.startswith(dp) and len(q_norm) - len(dp) >= 2:
            q_peeled = q_norm[len(dp) :]
            if t_norm.startswith(q_peeled):
                sc = 0.83 + 0.10 * (len(q_peeled) / max(1, len(t_norm)))
                if sc > best:
                    best = sc
                    notes = [f"去行政区前缀匹配({dp}+{q_peeled}⊂{t_norm})"]
            break

    # Lexical sequence + character overlap
    matcher = SequenceMatcher(None, q_norm, t_norm)
    seq = matcher.ratio()
    jac = _char_jaccard(q_norm, t_norm)
    lex = 0.65 * seq + 0.35 * jac
    if lex > best:
        best = lex
        notes = [f"字面相似度 {lex:.2f}"]

    # 1-character OCR misread boost on >=3-char proper store names sharing a >=2-char contiguous stem
    # (e.g. RapidOCR '工灯湖' vs '千灯湖': 2/3 contiguous Hanzi match '灯湖'!)
    lcs = matcher.find_longest_match(0, len(q_norm), 0, len(t_norm)).size
    if len(q_norm) >= 3 and len(t_norm) >= 3 and abs(len(q_norm) - len(t_norm)) <= 1 and lcs >= 2 and seq >= 0.65:
        ocr_sc = 0.55 + 0.35 * seq
        if ocr_sc > best:
            best = ocr_sc
            notes = [f"OCR形近容错命中(连续{lcs}字重合, seq={seq:.2f})"]

    # Pinyin similarity (catches Chinese homophone typos like 坡田/坂田, 岭月荟/岭悦荟, 一舍/螠蛇)
    if _HAS_PYPINYIN:
        pq = _to_pinyin(q_norm)
        pt = _to_pinyin(t_norm)
        if pq and pt:
            if pq == pt:
                py_sc = 0.94
                if py_sc > best:
                    best = py_sc
                    notes = [f"拼音完全一致({pq})"]
            else:
                py_seq = SequenceMatcher(None, pq, pt).ratio()
                # Slightly discount pure pinyin vs exact characters so exact characters always win ties
                py_sc = py_seq * 0.88
                if py_sc > best:
                    best = py_sc
                    notes = [f"拼音相似度 {py_seq:.2f}"]

    return round(min(1.0, best), 4), notes


def parse_stores_import(
    raw_text: str,
    *,
    filter_keyword: str = "",
    filter_server_id: str = "",
) -> list[CatalogStore]:
    """Parse exported store lists from JSON (Yinxing /api/account/stores or wblist.json) or CSV/TSV."""
    text = (raw_text or "").strip()
    if not text:
        return []

    rows: list[dict[str, Any]] = []
    if text.startswith("{") or text.startswith("["):
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("items") or data.get("stores") or data.get("data") or []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    rows.append(item)
    else:
        # Auto-detect delimiter (Tab from Excel paste, comma, or pipe)
        sample = text.splitlines()[0]
        delimiter = "\t" if "\t" in sample else ("|" if "|" in sample else ",")
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        raw_rows = [[cell.strip() for cell in r] for r in reader if any(c.strip() for c in r)]
        if not raw_rows:
            return []
        header_tokens = {"server_id", "服务器id", "服务器", "mch_id", "商户id", "门店id", "name", "网吧名称", "门店名称"}
        first_lower = {c.lower() for c in raw_rows[0]}
        has_header = bool(first_lower & header_tokens)
        if has_header:
            headers = raw_rows[0]
            for r in raw_rows[1:]:
                rows.append({headers[i]: (r[i] if i < len(r) else "") for i in range(len(headers))})
        else:
            # Positional fallback:
            #   2 cols: name, mch_id  (or mch_id, name if col0 is digits)
            #   3 cols: server_id, mch_id, name
            #   4+ cols: server_id, mch_id, name, city [, aliases]
            for r in raw_rows:
                if len(r) == 2:
                    if re.fullmatch(r"\d+", r[0]):
                        rows.append({"mch_id": r[0], "name": r[1]})
                    else:
                        rows.append({"name": r[0], "mch_id": r[1]})
                elif len(r) == 3:
                    rows.append({"server_id": r[0], "mch_id": r[1], "name": r[2]})
                elif len(r) >= 4:
                    rows.append(
                        {
                            "server_id": r[0],
                            "mch_id": r[1],
                            "name": r[2],
                            "city": r[3],
                            "aliases": r[4] if len(r) >= 5 else "",
                        }
                    )

    kw_tokens = [t.lower() for t in filter_keyword.strip().split() if t.strip()]
    sid_filter = filter_server_id.strip()

    dedup: dict[tuple[str, str], CatalogStore] = {}
    for r in rows:
        sid = str(
            r.get("server_id") or r.get("tm_ip") or r.get("服务器ID") or r.get("服务器id") or r.get("服务器") or ""
        ).strip()
        mid = str(
            r.get("mch_id") or r.get("id") or r.get("商户ID") or r.get("商户id") or r.get("门店ID") or r.get("门店id") or ""
        ).strip()
        name = str(
            r.get("name") or r.get("store_name") or r.get("网吧名称") or r.get("门店名称") or r.get("店名") or ""
        ).strip()
        city = str(r.get("city") or r.get("城市") or "").strip()
        raw_aliases = r.get("aliases") or r.get("俗称") or r.get("别名") or []
        if isinstance(raw_aliases, str):
            aliases = [a.strip() for a in re.split(r"[/|;；、,，]+", raw_aliases) if a.strip()]
        elif isinstance(raw_aliases, list):
            aliases = [str(a).strip() for a in raw_aliases if str(a).strip()]
        else:
            aliases = []

        if not mid or not name:
            continue
        if sid_filter and sid != sid_filter:
            continue
        if kw_tokens:
            hay = f"{sid} {mid} {name} {city} {' '.join(aliases)}".lower()
            if not all(tok in hay for tok in kw_tokens):
                continue

        enabled = bool(r.get("enabled", True))
        raw_online = r.get("is_online")
        is_online: bool | None = None
        if isinstance(raw_online, bool):
            is_online = raw_online
        elif isinstance(raw_online, str) and raw_online.strip() != "":
            is_online = raw_online.strip().lower() in ("1", "true", "yes", "on", "在线")
        dedup[(sid, mid)] = CatalogStore(
            server_id=sid,
            mch_id=mid,
            name=name,
            city=city,
            aliases=aliases,
            enabled=enabled,
            is_online=is_online,
        )

    return list(dedup.values())


def export_chain_csv(chain: ChainCatalog) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["server_id", "mch_id", "name", "city", "aliases", "enabled", "is_online"])
    for st in chain.stores:
        online_str = "" if st.is_online is None else ("1" if st.is_online else "0")
        writer.writerow([st.server_id, st.mch_id, st.name, st.city, "|".join(st.aliases), "1" if st.enabled else "0", online_str])
    return buf.getvalue()


class StoreCatalogMatcher:
    """Finds the bound chain for a WeCom group and fuzzy-matches stores within that chain."""

    def __init__(self, settings: StoreCatalogSettings | None = None) -> None:
        self.settings = settings or StoreCatalogSettings()

    def find_chain_for_group(self, session_name: str) -> ChainCatalog | None:
        title = (session_name or "").strip()
        if not title:
            return None

        # 1) Explicit group_patterns match
        for ch in self.settings.chains:
            for pat in ch.group_patterns:
                pat = (pat or "").strip()
                if not pat:
                    continue
                if pat.lower() in title.lower():
                    return ch
                try:
                    if re.search(pat, title, re.IGNORECASE):
                        return ch
                except re.error:
                    pass

        # 2) Fallback: match chain.brand or any store name inside group title
        _, title_brand = parse_group_title(title)
        if title_brand:
            tb_l = title_brand.lower()
            for ch in self.settings.chains:
                if ch.brand and ch.brand.lower() == tb_l:
                    return ch
                if any(st.enabled and st.name.lower() == tb_l for st in ch.stores):
                    return ch
        return None

    def match(
        self,
        *,
        session_name: str,
        sender_name: str,
        text: str,
        llm_store_keyword: str = "",
        chain: ChainCatalog | None = None,
    ) -> CatalogMatchResult:
        target_chain = chain or self.find_chain_for_group(session_name)
        if target_chain is None:
            return CatalogMatchResult(
                status="no_chain_bound",
                reason=f"群「{session_name}」尚未绑定任何连锁门店清单",
            )

        active_stores = [st for st in target_chain.stores if st.enabled]
        if not active_stores:
            return CatalogMatchResult(
                status="not_found",
                chain_id=target_chain.id,
                chain_name=target_chain.name,
                reason=f"连锁「{target_chain.name}」下没有已启用的门店",
            )

        # 0) Explicit mch_id mentioned directly in llm_store_keyword or text
        for probe in (llm_store_keyword, text):
            for mid_hit in re.findall(r"(?<!\d)(\d{4,7})(?!\d)", probe or ""):
                exact = [st for st in active_stores if st.mch_id.strip() == mid_hit]
                if len(exact) == 1:
                    st = exact[0]
                    return CatalogMatchResult(
                        status="matched",
                        chain_id=target_chain.id,
                        chain_name=target_chain.name,
                        source="explicit_id",
                        query=mid_hit,
                        selected=st,
                        score=1.0,
                        reason=f"精准命中连锁「{target_chain.name}」商户ID {st.mch_id}（{st.name}）",
                        candidates=[
                            CatalogMatchCandidate(
                                server_id=st.server_id,
                                mch_id=st.mch_id,
                                name=st.name,
                                city=st.city,
                                score=1.0,
                                matched_via="mch_id",
                                notes=["商户ID精准匹配"],
                            )
                        ],
                    )

        # Unified 3-level clue extraction (NEVER skips recognition even for single-store groups!):
        #   Level 1: explicit store name / catalog store core or alias mentioned in message body
        #   Level 2: branch clue / catalog store core or alias in sender's group nickname
        #   Level 3: store/brand subject in group title (e.g. '双子星电竞')
        city_from_group, title_subject = parse_group_title(session_name)
        brand = target_chain.brand or ""
        city = target_chain.city or city_from_group
        brand_norm = re.sub(r"[\s（）()【】\[\]·•\-_/|｜,，.。]+", "", brand.lower())
        short_brand_norm = extract_short_brand(brand).lower()
        has_any_non_dep = any(not is_deprecated_store_name(st.name) for st in active_stores)
        non_hq_count = sum(
            1
            for st in active_stores
            if not is_chain_hq_store(st.name, server_id=st.server_id, mch_id=st.mch_id, brand=brand)
        )

        def _compact(v: str) -> str:
            return re.sub(r"[\s（）()【】\[\]·•\-_/|｜,，.。]+", "", (v or "").strip().lower())

        def _find_direct_catalog_mention(haystack: str) -> str:
            """Match any active store's alias or core name directly inside text/nickname (even without '店')."""
            hay = _compact(haystack)
            if not hay:
                return ""
            terms: list[str] = []
            for st in active_stores:
                if has_any_non_dep and is_deprecated_store_name(st.name):
                    continue
                is_hq = non_hq_count >= 2 and is_chain_hq_store(
                    st.name, server_id=st.server_id, mch_id=st.mch_id, brand=brand
                )
                for al in st.aliases:
                    al_c = _compact(al)
                    if len(al_c) >= 2 and al_c not in (brand_norm, short_brand_norm):
                        terms.append(al.strip())
                if is_hq:
                    continue
                core = _normalize_store_text(st.name, brand=brand, city=city)
                core_c = _compact(core)
                if len(core_c) >= 2 and core_c not in (brand_norm, short_brand_norm):
                    terms.append(core)
                name_c = _compact(st.name)
                if len(name_c) >= 2 and name_c not in (brand_norm, short_brand_norm):
                    terms.append(st.name.strip())
            # Prefer longest specific match first (e.g. '双子星电竞二店' before '双子星电竞', '南岭汇佳' before '南岭')
            for term in sorted(set(terms), key=lambda t: len(_compact(t)), reverse=True):
                tc = _compact(term)
                if tc and tc in hay:
                    return term
            return ""

        level_queries: list[tuple[Literal["text", "nickname", "group"], str]] = []
        direct_text_hit = _find_direct_catalog_mention(text)
        text_branch = extract_branch_from_text(text, brand=brand, city=city)
        if direct_text_hit:
            level_queries.append(("text", direct_text_hit))
        if text_branch and text_branch != direct_text_hit:
            level_queries.append(("text", text_branch))
        elif llm_store_keyword and not re.fullmatch(r"\d{4,7}", llm_store_keyword.strip()):
            if llm_store_keyword.strip() in (text or "") and llm_store_keyword.strip() != direct_text_hit:
                level_queries.append(("text", llm_store_keyword.strip()))

        direct_nick_hit = _find_direct_catalog_mention(sender_name)
        nick_branch, _nick_brand, nick_city = extract_nickname_clues(sender_name, brand=brand, city=city)
        effective_city = nick_city or city
        if direct_nick_hit:
            level_queries.append(("nickname", direct_nick_hit))
        if nick_branch and nick_branch != direct_nick_hit:
            level_queries.append(("nickname", nick_branch))
            # District/town core fallback for 4..6-char compound branch names (e.g. '河东音说店' -> '河东')
            # ONLY used after full nick_branch fails; safely returns 'ambiguous' if 2+ stores share the district!
            nb_stem = re.sub(r"店$", "", nick_branch).strip()
            if re.fullmatch(r"[\u4e00-\u9fff]{4,6}", nb_stem):
                nb_core = nb_stem[:2]
                if nb_core not in (brand_norm, short_brand_norm) and nb_core != nick_branch:
                    level_queries.append(("nickname", nb_core))
        elif sender_name and not direct_nick_hit:
            cleaned_nick = re.sub(r"\s*@(?:微信|企业微信|企微).*$", "", sender_name).strip()
            cleaned_nick = re.sub(r"(?:小客服|客服|店长|前台|网管|老板|经理)$", "", cleaned_nick).strip()
            # Split '<分店名>-<人名>' (e.g. '工灯湖-周水林' -> try '工灯湖' first so OCR typo matches '千灯湖店'!)
            nick_parts = [
                p.strip()
                for p in re.split(r"[\s\-—_/|｜·，,]+", cleaned_nick)
                if p.strip()
            ]
            if len(nick_parts) >= 2:
                for p in nick_parts:
                    if re.fullmatch(r"\d+", p):
                        continue
                    if p in ("小客服", "客服", "店长", "前台", "网管", "老板", "经理", "收银", "值班"):
                        continue
                    if 2 <= len(p) <= 10 and p != nick_branch:
                        level_queries.append(("nickname", p))
            if cleaned_nick and cleaned_nick != nick_branch and len(cleaned_nick) <= 16:
                level_queries.append(("nickname", cleaned_nick))

        # Level 3: Direct branch mention inside group title (e.g. '【VIP】【星美电竞】香港（旺角店）售后群' -> '旺角'),
        # excluding bare region names (e.g. '深圳', '广州') so multi-store city groups never falsely match a city stub!
        region_set = {r.lower() for r in ALL_REGIONS}
        direct_group_hit = _find_direct_catalog_mention(session_name)
        if direct_group_hit and _compact(direct_group_hit) not in region_set:
            level_queries.append(("group", direct_group_hit))
        if title_subject and title_subject != direct_group_hit:
            level_queries.append(("group", title_subject))

        # Evaluate levels in strict priority order: first level that finds a strong or ambiguous hit decides!
        has_explicit_branch_clue = bool(text_branch or nick_branch)
        best_overall: CatalogMatchResult | None = None
        for src, query in level_queries:
            # Hard safety: when message text or sender nickname explicitly named a branch (e.g. '河东音说店' / '虎猫店')
            # inside a multi-store chain (>= 2 non-HQ branches) and none of the text/nickname clues matched,
            # NEVER fall through to 'group' title matching (which could pick an unrelated flagship/club branch)!
            if src == "group" and has_explicit_branch_clue and non_hq_count >= 2:
                if best_overall is not None:
                    best_overall.status = "ambiguous"
                    best_overall.selected = None
                    best_overall.reason = (
                        f"发件人/正文包含分店线索「{text_branch or nick_branch}」，"
                        f"但未在连锁「{target_chain.name}」中找到高置信度唯一分店，已拦截转人工确认"
                    )
                    return best_overall
                break
            res = self._match_query_in_stores(
                target_chain=target_chain,
                stores=active_stores,
                query=query,
                source=src,
                brand=brand,
                city=effective_city if src == "nickname" else city,
            )
            if res.status == "matched":
                return res
            if res.status == "ambiguous":
                # Keep ambiguous result if it comes from explicit text/nickname (don't blindly override with group title)
                if src in ("text", "nickname"):
                    return res
                best_overall = res
            elif best_overall is None or (res.candidates and (not best_overall.candidates or res.score > best_overall.score)):
                best_overall = res

        if best_overall is not None:
            return best_overall

        return CatalogMatchResult(
            status="not_found",
            chain_id=target_chain.id,
            chain_name=target_chain.name,
            reason=f"未能从正文、昵称或群标题提取出可匹配连锁「{target_chain.name}」门店的关键词",
        )

    def _match_query_in_stores(
        self,
        *,
        target_chain: ChainCatalog,
        stores: list[CatalogStore],
        query: str,
        source: Literal["text", "nickname", "group"],
        brand: str,
        city: str,
    ) -> CatalogMatchResult:
        dominant_srv, server_stats = analyze_chain_servers(target_chain.stores)
        srv_online_map = {s.server_id: s.online_stores for s in server_stats}
        has_any_server_id = any((st.server_id or "").strip() for st in stores)
        has_any_non_dep = any(not is_deprecated_store_name(st.name) for st in stores)
        active_branch_count = sum(
            1
            for st in stores
            if (not is_deprecated_store_name(st.name))
            and ((st.server_id or "").strip() or not has_any_server_id)
            and (not is_chain_hq_store(st.name, server_id=st.server_id, mch_id=st.mch_id, brand=brand))
        )

        scored: list[tuple[float, int, int, str, list[str], CatalogStore]] = []
        for st in stores:
            s_name, notes_name = score_pair(query, st.name, brand=brand, city=city)
            best_s = s_name
            best_via = st.name
            best_notes = list(notes_name)

            for al in st.aliases:
                s_al, notes_al = score_pair(query, al, brand=brand, city=city)
                if s_al > best_s:
                    best_s = s_al
                    best_via = f"别名:{al}"
                    best_notes = [f"命中别名({al})"] + notes_al

            if has_any_non_dep and is_deprecated_store_name(st.name):
                best_s = max(0.0, round(best_s - 0.35, 4))
                best_notes.append("停用/禁止/迁移旧记录(-0.35)")
            if has_any_server_id and not (st.server_id or "").strip():
                best_s = max(0.0, round(best_s - 0.25, 4))
                best_notes.append("空服务器无效记录(-0.25)")

            sid = (st.server_id or "").strip() or "未填写"
            srv_on_cnt = srv_online_map.get(sid, 0)
            if st.is_online is True:
                best_notes.append("本门店在线")
            elif st.is_online is False:
                best_notes.append("本门店离线")
            if dominant_srv and sid == dominant_srv:
                best_notes.append(f"活跃主服({sid}:{srv_on_cnt}店在线)")
            elif srv_on_cnt > 0:
                best_notes.append(f"服{sid}:{srv_on_cnt}店在线")

            # Sort key: text score -> server online quorum (when prefer_active_server) -> single-store online
            online_rank = 2 if st.is_online is True else (1 if st.is_online is None else 0)
            scored.append((best_s, srv_on_cnt, online_rank, best_via, best_notes, st))

        scored.sort(
            key=lambda x: (
                x[0],
                x[1] if self.settings.prefer_active_server else 0,
                x[2],
            ),
            reverse=True,
        )
        cand_objs = [
            CatalogMatchCandidate(
                server_id=st.server_id,
                mch_id=st.mch_id,
                name=st.name,
                city=st.city,
                is_online=st.is_online,
                server_online_count=srv_on,
                score=sc,
                matched_via=via,
                notes=nts,
            )
            for sc, srv_on, _onr, via, nts, st in scored[:8]
        ]

        top_score, top_srv_on, _top_onr, _top_via, _top_notes, top_store = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else 0.0
        margin = top_score - second_score

        # Safety guard: if NO branch clue was found in text or nickname (source == 'group') inside a multi-store chain
        # (>= 3 active branch stores) AND the group title is only the chain brand (not a specific branch group title),
        # NEVER auto-select either a chain HQ stub OR an accidentally high-scoring branch like '[学校店]半糖电竞天骄店'!
        q_compact = re.sub(r"[\s（）()【】\[\]·•\-_]+", "", (query or "").strip().lower())
        q_peeled = q_compact
        for r in sorted(ALL_REGIONS, key=len, reverse=True):
            rl = r.lower()
            if q_peeled.startswith(rl) and len(q_peeled) > len(rl):
                q_peeled = q_peeled[len(rl) :]
                break
        b_compact = re.sub(r"[\s（）()【】\[\]·•\-_]+", "", (brand or "").strip().lower())
        sb_compact = extract_short_brand(brand).lower()
        q_norm_brand = q_peeled.replace("电子竞技", "电竞")
        q_short = extract_short_brand(q_norm_brand).lower()
        group_query_is_chain_brand = bool(
            b_compact
            and (
                q_compact in (b_compact, sb_compact)
                or q_peeled in (b_compact, sb_compact)
                or q_norm_brand in (b_compact, sb_compact)
                or (sb_compact and q_short == sb_compact)
            )
        )
        if source == "group" and active_branch_count >= 3 and (
            group_query_is_chain_brand
            or is_chain_hq_store(
                top_store.name,
                server_id=top_store.server_id,
                mch_id=top_store.mch_id,
                brand=brand,
            )
        ):
            return CatalogMatchResult(
                status="ambiguous",
                chain_id=target_chain.id,
                chain_name=target_chain.name,
                dominant_server_id=dominant_srv,
                server_stats=server_stats,
                source=source,
                query=query,
                score=top_score,
                reason=(
                    f"连锁「{target_chain.name}」为多门店大群（{active_branch_count}家分店），"
                    "当前正文与发送人昵称均无分店线索，无法确定具体门店，请人工确认"
                ),
                candidates=cand_objs,
            )

        is_unique_exact = top_score >= 0.99 and second_score < 0.99
        if is_unique_exact or (
            top_score >= self.settings.fuzzy_min_score
            and (len(scored) == 1 or margin >= self.settings.fuzzy_margin)
        ):
            return CatalogMatchResult(
                status="matched",
                chain_id=target_chain.id,
                chain_name=target_chain.name,
                dominant_server_id=dominant_srv,
                server_stats=server_stats,
                source=source,
                query=query,
                selected=top_store,
                score=top_score,
                reason=(
                    f"连锁「{target_chain.name}」内模糊匹配唯一命中：{top_store.name}"
                    f"（服{top_store.server_id}/商{top_store.mch_id}，来源={source}，词='{query}'，得分={top_score:.2f}）"
                ),
                candidates=cand_objs,
            )

        # Cross-server migration / online-status tiebreaker when top candidates have close text scores!
        # E.g. same store exists on old server 24819 (0~1 online) and new migrated server 36047 (many online).
        if top_score >= self.settings.fuzzy_min_score and self.settings.prefer_active_server:
            close_contenders = [item for item in scored if (top_score - item[0]) < self.settings.fuzzy_margin]

            # Rule A: Dominant active server (strictly most online stores under this chain)
            if dominant_srv:
                on_dom = [item for item in close_contenders if item[5].server_id.strip() == dominant_srv]
                # Prefer online store on dominant server if multiple exist on dominant server
                on_dom_online = [item for item in on_dom if item[5].is_online is True]
                picked_pool = on_dom_online if on_dom_online else on_dom
                if len(picked_pool) == 1:
                    winner = picked_pool[0][5]
                    other_srvs = sorted({item[5].server_id for item in close_contenders if item[5].server_id != dominant_srv})
                    other_desc = "、".join(f"{s}({srv_online_map.get(s, 0)}店在线)" for s in other_srvs)
                    return CatalogMatchResult(
                        status="matched",
                        chain_id=target_chain.id,
                        chain_name=target_chain.name,
                        dominant_server_id=dominant_srv,
                        server_stats=server_stats,
                        source=source,
                        query=query,
                        selected=winner,
                        score=picked_pool[0][0],
                        reason=(
                            f"跨服务器消歧命中活跃主服 {dominant_srv}（{srv_online_map.get(dominant_srv, 0)}店在线"
                            + (f"，淘汰旧服 {other_desc}" if other_desc else "")
                            + f"）：{winner.name}（商{winner.mch_id}）"
                        ),
                        candidates=cand_objs,
                    )

            # Rule B: Single online store among close contenders (e.g. same server or no dominant quorum yet)
            only_online = [item for item in close_contenders if item[5].is_online is True]
            if len(only_online) == 1 and any(item[5].is_online is False for item in close_contenders):
                winner = only_online[0][5]
                return CatalogMatchResult(
                    status="matched",
                    chain_id=target_chain.id,
                    chain_name=target_chain.name,
                    dominant_server_id=dominant_srv,
                    server_stats=server_stats,
                    source=source,
                    query=query,
                    selected=winner,
                    score=only_online[0][0],
                    reason=(
                        f"同分多店在线状态消歧命中唯一在线门店：{winner.name}"
                        f"（服{winner.server_id}/商{winner.mch_id}）"
                    ),
                    candidates=cand_objs,
                )

        if top_score >= self.settings.fuzzy_min_score:
            top_pair = " vs ".join(
                f"{c.name}(服{c.server_id}/商{c.mch_id}/{'在线' if c.is_online else ('离线' if c.is_online is False else '未知')}, {c.score:.2f})"
                for c in cand_objs[:3]
            )
            return CatalogMatchResult(
                status="ambiguous",
                chain_id=target_chain.id,
                chain_name=target_chain.name,
                dominant_server_id=dominant_srv,
                server_stats=server_stats,
                source=source,
                query=query,
                score=top_score,
                reason=(
                    f"连锁「{target_chain.name}」模糊匹配存在多店接近（词='{query}'，来源={source}）：{top_pair}"
                ),
                candidates=cand_objs,
            )

        return CatalogMatchResult(
            status="not_found",
            chain_id=target_chain.id,
            chain_name=target_chain.name,
            dominant_server_id=dominant_srv,
            server_stats=server_stats,
            source=source,
            query=query,
            score=top_score,
            reason=f"关键词「{query}」在连锁「{target_chain.name}」内最高分仅 {top_score:.2f}",
            candidates=cand_objs,
        )
