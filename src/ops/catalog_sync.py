"""Automatic Yinxing store catalog & live online-status synchronization engine.

Capabilities:
1. Fast HTTP sync using cached Yinxing session cookies (`data/yinxing_session_cookies.json`),
   falling back to headless Playwright (`browser_profile/`) only when cookies are missing/401.
   Avoids launching Chromium or contending with the live listener's browser profile on routine syncs!
2. Caches all ~12,329 Yinxing master stores in `data/yinxing_stores_cache.json`.
3. Automatically discovers & binds missing chains for any whitelisted or newly onboarded WeCom group.
4. Automatically enriches existing chains with newly opened / server-migrated branches while preserving
   all custom aliases and disabled flags.
5. Batch-probes live `is_online` status (`POST /api/account/stores/online`, 80/batch) for every store
   across all chains so server migrations and offline stubs stay up-to-date automatically.
6. Zero-touch runtime hook (`auto_bind_group_from_cache`) that auto-creates a missing chain in <5ms
   when a new whitelisted group sends its very first message!
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from src.brain.store_catalog import (
    CatalogStore,
    ChainCatalog,
    StoreCatalogMatcher,
    StoreCatalogSettings,
    analyze_chain_servers,
    parse_stores_import,
)
from src.brain.store_resolver import (
    ALL_REGIONS,
    extract_short_brand,
    is_deprecated_store_name,
    parse_group_title,
)
from src.config import (
    Settings,
    load_raw_settings_yaml,
    load_settings,
    save_settings_yaml,
    save_store_catalog_yaml,
)
from src.web_actions.browser import launch_persistent_chromium

logger = logging.getLogger(__name__)

CACHE_STORES_REL = Path("data") / "yinxing_stores_cache.json"
CACHE_COOKIES_REL = Path("data") / "yinxing_session_cookies.json"
SYNC_STATE_REL = Path("data") / "catalog_sync_state.json"

# Very generic 2-char brand stems that should NEVER match nationwide without city or server anchor
_AMBIGUOUS_SHORT_BRANDS = {
    "电竞", "网咖", "网吧", "极速", "星辰", "星河", "蓝海", "绿洲", "未来",
    "极光", "银河", "传奇", "时代", "王者", "荣耀", "巅峰", "联盟", "连锁",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _compact(text: str) -> str:
    return re.sub(r"[\s（）()【】\[\]·•\-_/|｜,，.。?？]+", "", (text or "").strip()).lower()


def _slug_chain_id(brand: str, city: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", f"{brand}_{city}".lower()).strip("_")
    digest = hashlib.sha1(f"{brand}|{city}".encode("utf-8")).hexdigest()[:8]
    if base and len(base) >= 3:
        return f"chain_auto_{base[:24]}_{digest[:4]}"
    return f"chain_auto_{digest}"


def load_sync_state(project_root: Path) -> dict[str, Any]:
    path = project_root / SYNC_STATE_REL
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_sync_state(project_root: Path, state: dict[str, Any]) -> None:
    path = project_root / SYNC_STATE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def load_cached_master_stores(project_root: Path) -> tuple[list[CatalogStore], dict[str, Any]]:
    """Read locally cached full Yinxing store list (`data/yinxing_stores_cache.json`)."""
    path = project_root / CACHE_STORES_REL
    if not path.exists():
        return [], {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw_stores = data.get("stores") if isinstance(data, dict) else data
        stores = [CatalogStore.model_validate(s) for s in (raw_stores or []) if isinstance(s, dict)]
        meta = {
            "fetched_at": data.get("fetched_at", "") if isinstance(data, dict) else "",
            "total": len(stores),
        }
        return stores, meta
    except Exception as exc:
        logger.debug("Failed loading cached master stores: %s", exc)
        return [], {}


def save_cached_master_stores(project_root: Path, stores: list[CatalogStore]) -> None:
    path = project_root / CACHE_STORES_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_at": _utc_now_iso(),
        "total": len(stores),
        "stores": [s.model_dump() for s in stores],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _load_cookies(project_root: Path) -> dict[str, str]:
    path = project_root / CACHE_COOKIES_REL
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if k and v is not None}
    except Exception:
        pass
    return {}


def _save_cookies(project_root: Path, cookies: dict[str, str]) -> None:
    if not cookies:
        return
    path = project_root / CACHE_COOKIES_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_server_batches(stores: list[CatalogStore], batch_size: int = 80) -> list[list[dict[str, str]]]:
    """Group unique (server_id, mch_id) pairs by server_id so 1 dead/retired server never stalls healthy servers."""
    by_srv: dict[str, list[dict[str, str]]] = {}
    seen: set[tuple[str, str]] = set()
    for s in stores:
        sid = (s.server_id or "").strip()
        mid = (s.mch_id or "").strip()
        if not sid or not mid or (sid, mid) in seen:
            continue
        seen.add((sid, mid))
        by_srv.setdefault(sid, []).append({"server_id": sid, "mch_id": mid})
    batches: list[list[dict[str, str]]] = []
    for items in by_srv.values():
        for i in range(0, len(items), batch_size):
            batches.append(items[i : i + batch_size])
    return batches


def _probe_online_via_httpx(
    client: httpx.Client,
    base_url: str,
    stores: list[CatalogStore],
) -> tuple[dict[str, bool], bool]:
    """Concurrent server-grouped batch probe of `POST /api/account/stores/online`.

    Uses small 20-store batches per server with isolated timeout/error handling so offline
    stores on the backend never push a batch past ReadTimeout and 1 dead server never
    stalls healthy servers! Returns (online_map, auth_ok).
    """
    batches = _build_server_batches(stores, batch_size=20)
    if not batches:
        return {}, True

    cookies = dict(client.cookies)
    online_map: dict[str, bool] = {}
    auth_failed = False

    def _probe_one(payload_items: list[dict[str, str]]) -> tuple[dict[str, bool], int]:
        try:
            with httpx.Client(trust_env=False, cookies=cookies, timeout=15.0) as c:
                resp = c.post(f"{base_url}/api/account/stores/online", json={"items": payload_items})
                if resp.status_code == 401:
                    return {}, 401
                if resp.status_code == 200:
                    j = resp.json()
                    return {str(k): bool(v) for k, v in (j.get("online") or {}).items()}, 200
                return {}, resp.status_code
        except Exception as exc:
            logger.debug("Isolated server online probe timeout/error (%s): %s", payload_items[0]["server_id"], exc)
            return {}, 0

    max_workers = min(12, len(batches))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_probe_one, b) for b in batches]
        for fut in as_completed(futs):
            res_map, status = fut.result()
            if status == 401:
                auth_failed = True
            elif res_map:
                online_map.update(res_map)

    if auth_failed and not online_map:
        return {}, False
    return online_map, True


def _apply_online_map(stores: list[CatalogStore], online_map: dict[str, bool]) -> int:
    updated = 0
    for s in stores:
        sid = re.sub(r"\D+", "", s.server_id or "")
        mid = (s.mch_id or "").strip()
        key = f"{sid}:{mid}"
        if key in online_map:
            new_val = bool(online_map[key])
            if s.is_online != new_val:
                updated += 1
            s.is_online = new_val
    return updated


def fetch_yinxing_master_and_online(
    settings: Settings,
    *,
    probe_stores: list[CatalogStore] | None = None,
    force_browser_refresh: bool = False,
) -> tuple[list[CatalogStore], dict[str, bool], str]:
    """Fetch all Yinxing stores + optional batch online map.

    Tries fast cached-cookie httpx first (zero Chromium launch, zero browser_profile lock!),
    falling back seamlessly to headless Playwright if cookies are absent or expired (401).
    Returns (master_stores, online_map, error_reason).
    """
    root = settings.project_root
    base_url = (settings.web_actions.base_url or "http://8.156.41.136:8445").rstrip("/")

    # 1) Fast httpx path with cached session cookies
    if not force_browser_refresh:
        cookies = _load_cookies(root)
        if cookies:
            try:
                with httpx.Client(trust_env=False, cookies=cookies, timeout=20.0) as client:
                    resp = client.get(f"{base_url}/api/account/stores?limit=50000")
                    if resp.status_code == 200:
                        master = parse_stores_import(resp.text)
                        online_map: dict[str, bool] = {}
                        if probe_stores:
                            online_map, auth_ok = _probe_online_via_httpx(client, base_url, probe_stores)
                            if not auth_ok:
                                master = []
                        if master:
                            save_cached_master_stores(root, master)
                            return master, online_map, ""
            except Exception as exc:
                logger.debug("Fast cookie sync failed, falling back to Playwright: %s", exc)

    # 2) Headless Playwright fallback using browser_profile/ + save fresh cookies for future fast syncs
    profile_dir = root / settings.web_actions.user_data_dir
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        from playwright.sync_api import sync_playwright  # type: ignore

        with sync_playwright() as p:
            ctx, _ = launch_persistent_chromium(p, profile_dir, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                resp = page.request.get(f"{base_url}/api/account/stores?limit=50000", timeout=20000)
                if resp.status == 401:
                    return (
                        [],
                        {},
                        "银杏网页版未登录或登录态已过期，请在「Web 操作流编排」点「打开浏览器登录银杏」扫码登录一次",
                    )
                if resp.status != 200:
                    return [], {}, f"银杏接口返回 HTTP {resp.status}"
                master = parse_stores_import(resp.text())
                save_cached_master_stores(root, master)

                # Persist session cookies so subsequent background/runtime syncs never need Chromium!
                try:
                    raw_cookies = ctx.cookies([base_url])
                    cookie_dict = {
                        c["name"]: c["value"]
                        for c in raw_cookies
                        if isinstance(c, dict) and c.get("name") and c.get("value") is not None
                    }
                    _save_cookies(root, cookie_dict)
                except Exception:
                    pass

                online_map: dict[str, bool] = {}
                if probe_stores:
                    for payload_items in _build_server_batches(probe_stores, batch_size=20):
                        try:
                            r = page.request.post(
                                f"{base_url}/api/account/stores/online",
                                data={"items": payload_items},
                                timeout=15000,
                            )
                            if r.status == 200:
                                j = r.json()
                                for k, v in (j.get("online") or {}).items():
                                    online_map[str(k)] = bool(v)
                        except Exception as batch_exc:
                            logger.debug("Playwright isolated online probe skipped: %s", batch_exc)
                return master, online_map, ""
            finally:
                ctx.close()
    except Exception as exc:
        return [], {}, f"拉取银杏门店失败（若当前正有实机刹车占用浏览器，稍后几秒重试即可）：{exc}"


def probe_stores_online_fast(settings: Settings, stores: list[CatalogStore]) -> dict[str, bool]:
    """Quick 0.3s online probe using cached cookies (best-effort; never launches Chromium)."""
    cookies = _load_cookies(settings.project_root)
    if not cookies or not stores:
        return {}
    base_url = (settings.web_actions.base_url or "http://8.156.41.136:8445").rstrip("/")
    try:
        with httpx.Client(trust_env=False, cookies=cookies, timeout=12.0) as client:
            online_map, auth_ok = _probe_online_via_httpx(client, base_url, stores)
            if auth_ok:
                _apply_online_map(stores, online_map)
                return online_map
    except Exception:
        pass
    return {}


def match_master_stores_for_brand(
    master_stores: list[CatalogStore],
    *,
    brand: str,
    city: str = "",
    known_server_ids: set[str] | None = None,
) -> list[CatalogStore]:
    """Safely filter the 12,329-store master table to stores genuinely belonging to (brand, city)."""
    b_clean = (brand or "").strip()
    if not b_clean or len(b_clean) < 2:
        return []
    b_comp = _compact(b_clean)
    b_norm = b_comp.replace("电子竞技", "电竞")
    short_b = _compact(extract_short_brand(b_clean))
    city_l = (city or "").strip().lower()
    known_srvs = {s.strip() for s in (known_server_ids or set()) if s and s.strip()}

    # Build match tokens (exact full brand first; short brand only if distinctive >= 2 chars & not generic)
    use_short = bool(short_b and len(short_b) >= 2 and short_b not in _AMBIGUOUS_SHORT_BRANDS)
    # Strip trailing '电竞公园' -> 'gpark' when English+Chinese brand (e.g. 'G-Park电竞公园')
    eng_prefix = ""
    m_eng = re.match(r"^([A-Za-z][A-Za-z0-9\-]{2,14})", b_clean)
    if m_eng:
        eng_prefix = _compact(m_eng.group(1))

    def _matches_brand(st: CatalogStore) -> bool:
        n_comp = _compact(st.name).replace("电子竞技", "电竞")
        if b_norm in n_comp or b_comp in n_comp:
            return True
        if eng_prefix and len(eng_prefix) >= 3 and eng_prefix in n_comp:
            # Verify venue keyword or same server so 'gpark' matches 'G-PARK电竞公园' cleanly
            if any(k in st.name for k in ("电竞", "网咖", "网吧", "公园", "俱乐部")) or (
                known_srvs and st.server_id in known_srvs
            ):
                return True
        if use_short and short_b in n_comp:
            # Require city or known server anchor for 2-char short stems so '绿洲' never mixes Qingdao & Yangjiang!
            if len(short_b) >= 3:
                return True
            if city_l and (city_l in (st.city or "").lower() or city_l in n_comp):
                return True
            if known_srvs and st.server_id in known_srvs:
                return True
        return False

    raw_hits = [st for st in master_stores if _matches_brand(st)]
    if not raw_hits:
        return []

    # Drop blank-server stubs if valid server-backed rows exist
    with_srv = [st for st in raw_hits if (st.server_id or "").strip()]
    if with_srv:
        raw_hits = with_srv

    # Disambiguate cross-province same-brand collisions (e.g. '青岛绿洲电竞' vs '阳江绿洲电竞', '西安极电竞' vs '青岛极电竞')
    if city_l:
        city_hits = [st for st in raw_hits if city_l in (st.city or "").lower() or city_l in (st.name or "").lower()]
        if city_hits:
            # Keep ALL stores on the server(s) that host the target city's stores!
            # (e.g. 西安 G-PARK server 59966 also has 宝鸡/渭南 branches belonging to the SAME chain!)
            city_srvs = {st.server_id.strip() for st in city_hits if st.server_id.strip()}
            if known_srvs:
                city_srvs |= known_srvs
            srv_scoped = [
                st for st in raw_hits
                if (st.server_id.strip() in city_srvs) or (city_l in (st.city or "").lower())
            ]
            # If server is a shared multi-brand SaaS server (e.g. 31816 / 36294 / 24819) where unrelated cities
            # share the same generic brand name, narrow strictly to city_hits when >1 distinct province exists
            provinces = {(st.city or "").split()[0] for st in srv_scoped if (st.city or "").strip()}
            if len(provinces) >= 2 and len(city_hits) < len(srv_scoped):
                raw_hits = city_hits
            else:
                raw_hits = srv_scoped

    # Deduplicate by (server_id, mch_id) preserving order
    dedup: dict[tuple[str, str], CatalogStore] = {}
    for st in raw_hits:
        key = (st.server_id.strip(), st.mch_id.strip())
        if key not in dedup:
            dedup[key] = st.model_copy(deep=True)
    return list(dedup.values())


def discover_chain_for_group(
    group_name: str,
    master_stores: list[CatalogStore],
    *,
    existing_chain_ids: set[str] | None = None,
) -> ChainCatalog | None:
    """Build a brand-new ChainCatalog for an uncataloged WeCom group from master_stores."""
    city, brand = parse_group_title(group_name)
    if not brand or brand.endswith("联盟"):
        return None
    matched = match_master_stores_for_brand(master_stores, brand=brand, city=city)
    if not matched:
        return None

    cid = _slug_chain_id(brand, city)
    used_ids = existing_chain_ids or set()
    suffix = 2
    while cid in used_ids:
        cid = f"{cid}_{suffix}"
        suffix += 1

    patterns = [brand]
    if city and f"{city}{brand}" not in patterns:
        patterns.insert(0, f"{city}{brand}")
    if "G-PARK" in brand.upper() and "G-Park" not in patterns:
        patterns.append("G-Park")

    display_city = city or ((matched[0].city or "").split()[1] if len((matched[0].city or "").split()) >= 2 else "")
    chain_name = f"{display_city}{brand}（自动实景表）" if display_city and not brand.startswith(display_city) else f"{brand}（自动实景表）"

    return ChainCatalog(
        id=cid,
        name=chain_name,
        brand=brand,
        city=city,
        group_patterns=list(dict.fromkeys(patterns)),
        stores=matched,
    )


def enrich_existing_chain(chain: ChainCatalog, master_stores: list[CatalogStore]) -> int:
    """Append newly opened or server-migrated stores to an existing chain without overwriting aliases/enabled."""
    if not chain.brand and not chain.stores:
        return 0
    existing_keys = {(s.server_id.strip(), s.mch_id.strip()) for s in chain.stores}
    known_srvs = {s.server_id.strip() for s in chain.stores if (s.server_id or "").strip()}
    is_alliance = bool(chain.brand and chain.brand.endswith("联盟"))

    candidates: list[CatalogStore] = []
    if is_alliance:
        # For alliance chains (e.g. 深圳轻网联盟), discover newly migrated/opened stores for sub-brands
        # already present in this alliance (e.g. 云小样电竞, 酷玩电竞, 时代电竞), never unrelated brands!
        sub_brands: set[str] = set()
        for st in chain.stores:
            m_sb = re.match(r"^([\u4e00-\u9fffA-Za-z0-9]{2,8}(?:电竞馆|电竞酒店|电竞|网咖|网吧))", st.name.strip())
            if m_sb:
                sb = m_sb.group(1)
                if _compact(sb) not in _AMBIGUOUS_SHORT_BRANDS:
                    sub_brands.add(sb)
        for sb in sorted(sub_brands):
            candidates.extend(
                match_master_stores_for_brand(
                    master_stores,
                    brand=sb,
                    city=chain.city,
                    known_server_ids=known_srvs,
                )
            )
    else:
        candidates = match_master_stores_for_brand(
            master_stores,
            brand=chain.brand,
            city=chain.city,
            known_server_ids=known_srvs,
        )

    added = 0
    for cand in candidates:
        if is_deprecated_store_name(cand.name):
            continue
        key = (cand.server_id.strip(), cand.mch_id.strip())
        if key not in existing_keys:
            chain.stores.append(cand.model_copy(deep=True))
            existing_keys.add(key)
            added += 1
        else:
            # Refresh blank city if master now has city info
            for cur in chain.stores:
                if (cur.server_id.strip(), cur.mch_id.strip()) == key and not cur.city and cand.city:
                    cur.city = cand.city
                    break
    return added


def sync_catalog_with_yinxing(
    project_root: Path,
    *,
    extra_groups: list[str] | None = None,
    add_extra_groups_to_whitelist: bool = False,
    refresh_existing_chains: bool = True,
    probe_online: bool = True,
    force_browser_refresh: bool = False,
) -> dict[str, Any]:
    """Run full automatic sync:
    1) Optionally add `extra_groups` into `whitelist.group.exact`.
    2) Fetch all ~12,329 stores from Yinxing (fast cookie httpx, Playwright fallback).
    3) Auto-create missing chains for any whitelisted or extra group not yet in `store_catalog.yaml`.
    4) Enrich existing chains with newly opened / migrated stores.
    5) Batch-probe live `is_online` status for EVERY store across all chains.
    6) Persist `config/store_catalog.yaml` and `data/catalog_sync_state.json`.
    """
    t0 = time.monotonic()
    settings = load_settings(project_root)

    # Step 1: Optional whitelist onboarding for pasted/scanned new groups
    added_whitelist: list[str] = []
    clean_extra = [g.strip() for g in (extra_groups or []) if g and g.strip()]
    if add_extra_groups_to_whitelist and clean_extra:
        raw = load_raw_settings_yaml(project_root)
        wl = raw.setdefault("whitelist", {}).setdefault("group", {})
        exact_list = list(wl.get("exact") or [])
        for g in clean_extra:
            if g not in exact_list:
                exact_list.append(g)
                added_whitelist.append(g)
        if added_whitelist:
            wl["exact"] = exact_list
            save_settings_yaml(project_root, raw)
            settings = load_settings(project_root)

    # Step 2: Fetch full master store table from Yinxing
    master_stores, _, err = fetch_yinxing_master_and_online(
        settings,
        probe_stores=None,
        force_browser_refresh=force_browser_refresh,
    )
    if err or not master_stores:
        return {"ok": False, "reason": err or "未能拉取到银杏门店清单", "added_whitelist": added_whitelist}

    catalog = settings.store_catalog
    matcher = StoreCatalogMatcher(catalog)
    existing_ids = {c.id for c in catalog.chains}

    # Step 3: Auto-create missing chains for all whitelisted + extra groups
    target_groups = list(dict.fromkeys(list(settings.whitelist.group.exact or []) + clean_extra))
    added_chains: list[dict[str, Any]] = []
    unmatched_groups: list[str] = []
    for g in target_groups:
        if matcher.find_chain_for_group(g) is not None:
            continue
        new_ch = discover_chain_for_group(g, master_stores, existing_chain_ids=existing_ids)
        if new_ch is not None:
            catalog.chains.append(new_ch)
            existing_ids.add(new_ch.id)
            matcher = StoreCatalogMatcher(catalog)
            added_chains.append({"id": new_ch.id, "name": new_ch.name, "group": g, "stores": len(new_ch.stores)})
        else:
            unmatched_groups.append(g)

    # Step 4: Enrich existing chains with newly opened / server-migrated branches
    added_stores_total = sum(c["stores"] for c in added_chains)
    enriched_chains: list[dict[str, Any]] = []
    if refresh_existing_chains:
        new_ids = {c["id"] for c in added_chains}
        for ch in catalog.chains:
            if ch.id in new_ids:
                continue
            n_add = enrich_existing_chain(ch, master_stores)
            if n_add > 0:
                added_stores_total += n_add
                enriched_chains.append({"id": ch.id, "name": ch.name, "added": n_add})

    # Step 5: Batch-probe live online status for ALL stores across ALL chains
    all_catalog_stores = [st for ch in catalog.chains for st in ch.stores]
    online_changed = 0
    if probe_online and all_catalog_stores:
        online_map = probe_stores_online_fast(settings, all_catalog_stores)
        if not online_map:
            _, online_map, _ = fetch_yinxing_master_and_online(
                settings,
                probe_stores=all_catalog_stores,
                force_browser_refresh=True,
            )
            if online_map:
                online_changed = _apply_online_map(all_catalog_stores, online_map)
        else:
            # Already applied inside probe_stores_online_fast
            online_changed = len(online_map)

    save_store_catalog_yaml(project_root, catalog)

    online_cnt = sum(1 for s in all_catalog_stores if s.is_online is True)
    offline_cnt = sum(1 for s in all_catalog_stores if s.is_online is False)
    elapsed_s = round(time.monotonic() - t0, 2)

    state = {
        "last_sync_at": _utc_now_iso(),
        "elapsed_seconds": elapsed_s,
        "master_store_count": len(master_stores),
        "chain_count": len(catalog.chains),
        "store_count": len(all_catalog_stores),
        "online_store_count": online_cnt,
        "offline_store_count": offline_cnt,
        "added_whitelist_count": len(added_whitelist),
        "added_chain_count": len(added_chains),
        "added_store_count": added_stores_total,
        "enriched_chains": enriched_chains,
        "added_chains": added_chains,
        "unmatched_groups": unmatched_groups[:20],
        "online_probed": online_changed,
    }
    save_sync_state(project_root, state)

    logger.info(
        "[自动门店同步] 完成（%.1fs）：银杏全量=%d店 | 清单=%d连锁/%d店（在线%d/离线%d）| 新增连锁=%d | 新增门店=%d | 新增白名单=%d",
        elapsed_s,
        len(master_stores),
        len(catalog.chains),
        len(all_catalog_stores),
        online_cnt,
        offline_cnt,
        len(added_chains),
        added_stores_total,
        len(added_whitelist),
    )
    return {"ok": True, **state}


def auto_bind_group_from_cache(
    settings: Settings,
    session_name: str,
) -> ChainCatalog | None:
    """Zero-touch runtime hook: if a whitelisted group has no bound chain yet,
    auto-create & save its ChainCatalog in <5ms from `data/yinxing_stores_cache.json`
    (with best-effort 0.3s cookie online probe, zero Chromium launch!).
    """
    if not settings.store_catalog.auto_bind_new_groups:
        return None
    matcher = StoreCatalogMatcher(settings.store_catalog)
    if matcher.find_chain_for_group(session_name) is not None:
        return None

    master_stores, _ = load_cached_master_stores(settings.project_root)
    if not master_stores:
        return None

    existing_ids = {c.id for c in settings.store_catalog.chains}
    new_ch = discover_chain_for_group(session_name, master_stores, existing_chain_ids=existing_ids)
    if new_ch is None:
        return None

    # Best-effort fast online probe via cached cookies (never blocks or launches browser)
    probe_stores_online_fast(settings, new_ch.stores)
    settings.store_catalog.chains.append(new_ch)
    try:
        save_store_catalog_yaml(settings.project_root, settings.store_catalog)
    except Exception as exc:
        logger.warning("Failed persisting auto-bound chain %s: %s", new_ch.id, exc)
    logger.info(
        "[自动建链] 首次遇到未绑定群「%s」→ 自动从银杏缓存建链「%s」(%d家门店)并保存！",
        session_name,
        new_ch.name,
        len(new_ch.stores),
    )
    return new_ch


def maybe_run_scheduled_sync(project_root: Path) -> dict[str, Any] | None:
    """Check if `auto_sync_interval_hours` has elapsed since last sync; if so, run a quiet sync."""
    settings = load_settings(project_root)
    if not settings.store_catalog.auto_sync_enabled:
        return None
    interval_sec = max(1800.0, float(settings.store_catalog.auto_sync_interval_hours) * 3600.0)
    st = load_sync_state(project_root)
    last_iso = str(st.get("last_sync_at") or "").strip()
    if last_iso:
        try:
            last_dt = datetime.fromisoformat(last_iso)
            elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
            if elapsed < interval_sec:
                return None
        except Exception:
            pass
    try:
        return sync_catalog_with_yinxing(
            project_root,
            refresh_existing_chains=True,
            probe_online=True,
            force_browser_refresh=False,
        )
    except Exception as exc:
        logger.warning("Scheduled catalog auto-sync skipped: %s", exc)
        return None
