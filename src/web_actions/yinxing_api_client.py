"""Direct HTTP API executor for Yinxing Web Edition (http://8.156.41.136:8445).

Calls Yinxing's backend JSON endpoints directly using the cached session cookies
(`data/yinxing_session_cookies.json`, synced from `browser_profile/`), reducing
execution latency from ~5s (Playwright DOM) to ~0.3s while reusing the exact same:
  - Coupon matching & sub-store/main-chain rules (`src.brain.coupon_matcher`)
  - Strict backend verification (`evaluate_yinxing_api_payload`)
  - Dry-run brake mode (`dry_run_writes=True`)
  - Fail-fast circuit breaking on composite / two-phase operations

Safety contract:
  - `FallbackToBrowserError` is ONLY raised BEFORE any write POST is transmitted,
    so `PlaywrightExecutor` can safely fall back to Playwright browser automation.
  - Once a write POST has been sent, any timeout or backend error NEVER falls back
    or retries automatically (eliminating double-credit / double-deduct risk!).
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

from src.brain.composite import parse_cn_int
from src.brain.coupon_matcher import (
    ExistingCouponRow,
    IssueCouponCandidate,
    build_create_coupon_suggestion,
    build_issue_search_queries,
    match_existing_coupons_to_cancel,
    select_issue_coupon_candidate,
)
from src.brain.models import ActionResult
from src.config import Settings
from src.ops.catalog_sync import _load_cookies, _save_cookies, load_cached_master_stores
from src.web_actions.browser import launch_persistent_chromium
from src.web_actions.flow_runner import (
    _fmt_money_amount,
    _match_deduct_coupon_item,
    evaluate_yinxing_api_payload,
)

logger = logging.getLogger(__name__)

SUPPORTED_YINXING_API_ACTIONS: frozenset[str] = frozenset(
    {
        "yinxing_netfee_adjust",
        "yinxing_issue_coupon",
        "yinxing_cancel_coupon",
        "yinxing_update_level",
        "yinxing_points_adjust",
        "yinxing_member_info",
        "yinxing_clear_netfee",
        "yinxing_clear_treat",
        "yinxing_unbind_member",
        "yinxing_clear_deduct_coupons",
        "yinxing_select_clear_deduct_coupons",
    }
)


class FallbackToBrowserError(RuntimeError):
    """Raised ONLY before any write POST is sent to request a safe fallback to Playwright browser."""


def _extract_uids_str(raw: str) -> str:
    uids = [u for u in re.findall(r"(?<!\d)(\d{8})(?!\d)", str(raw or ""))]
    unique = list(dict.fromkeys(uids))
    return ",".join(unique) if unique else str(raw or "").strip()


def _parse_query_coupon_rows(resp_json: dict[str, Any], pool: str) -> list[ExistingCouponRow]:
    """Convert `POST /api/coupons/query` JSON into `ExistingCouponRow` objects matching DOM column logic."""
    headers = [str(h or "").strip() for h in (resp_json.get("headers") or [])]
    # Note: Yinxing's `item['cells']` drops column 0 ('选择'), so align against headers[1:]
    body_headers = headers[1:] if headers and headers[0] in ("选择", "") else headers

    def _find_col(patterns: tuple[str, ...], fallback_idx: int) -> int:
        for i, h in enumerate(body_headers):
            if any(p in h for p in patterns):
                return i
        return fallback_idx

    col_grant = _find_col(("领取/发放", "领取时间", "发放时间"), 0)
    col_expire = _find_col(("过期时间", "有效"), 1)
    col_name = _find_col(("优惠券名称", "券名称", "名称"), 3)
    col_face = _find_col(("面额", "金额"), 4)
    col_store = _find_col(("领取门店", "门店"), 7)
    col_status = _find_col(("状态",), 10)
    col_remark = _find_col(("备注",), 11)

    rows: list[ExistingCouponRow] = []
    for item in resp_json.get("items") or []:
        if not isinstance(item, dict):
            continue
        cells = [str(c or "").strip() for c in (item.get("cells") or [])]

        def _at(idx: int) -> str:
            return cells[idx] if 0 <= idx < len(cells) else ""

        cid = str(item.get("id") or "").strip()
        name = str(item.get("name") or _at(col_name)).strip()
        status = str(item.get("status") or _at(col_status)).strip()
        grant_time = str(item.get("grant_time") or _at(col_grant)).strip()
        if not cid and not name:
            continue
        rows.append(
            ExistingCouponRow(
                cid=cid,
                grant_time=grant_time,
                expire_time=_at(col_expire),
                name=name,
                face_value=_at(col_face),
                store_name=_at(col_store),
                status=status,
                remark=_at(col_remark),
                pool=pool,
            )
        )
    return rows


def _match_grade_option(grades: list[dict[str, Any]], target_level: str) -> dict[str, Any] | None:
    """Match target member grade by exact name first, then case-insensitive substring match."""
    needle = (target_level or "").strip().lower()
    if not needle:
        return None
    for g in grades:
        name = str(g.get("name") or "").strip()
        if name.lower() == needle:
            return g
    for g in grades:
        name = str(g.get("name") or "").strip().lower()
        if name and (needle in name or name in needle):
            return g
    # Strip trailing 会员/等级/卡 suffix for loose matching (e.g. '黄金会员' vs '黄金卡')
    core = re.sub(r"(?:会员|等级|卡)+$", "", needle).strip()
    if core and len(core) >= 2:
        for g in grades:
            name = str(g.get("name") or "").strip().lower()
            if core in name:
                return g
    return None


class YinxingDirectApiClient:
    """Direct HTTP client for all 11 Yinxing Web Edition workflows with strict safety guards."""

    def __init__(self, settings: Settings, *, http_client: httpx.Client | None = None) -> None:
        self.settings = settings
        self.base_url = (settings.web_actions.base_url or "http://8.156.41.136:8445").rstrip("/")
        self._injected_client = http_client

    def _timeout_seconds(self) -> float:
        return max(8.0, min(35.0, float(self.settings.web_actions.action_timeout_ms or 20000) / 1000.0))

    def refresh_cookies_from_profile(self) -> dict[str, str]:
        """Briefly open headless browser_profile to export fresh session cookies to disk."""
        root = self.settings.project_root
        profile_dir = root / self.settings.web_actions.user_data_dir
        if not profile_dir.exists():
            return {}
        try:
            from playwright.sync_api import sync_playwright  # type: ignore

            with sync_playwright() as p:
                ctx, _ = launch_persistent_chromium(p, profile_dir, headless=True)
                try:
                    raw_cookies = ctx.cookies([self.base_url])
                    cookie_dict = {
                        c["name"]: c["value"]
                        for c in raw_cookies
                        if isinstance(c, dict) and c.get("name") and c.get("value") is not None
                    }
                    if cookie_dict:
                        _save_cookies(root, cookie_dict)
                    return cookie_dict
                finally:
                    ctx.close()
        except Exception as exc:
            logger.debug("Could not refresh Yinxing cookies from browser_profile: %s", exc)
            return {}

    def _get_cookies(self, *, allow_profile_refresh: bool = True) -> dict[str, str]:
        if self._injected_client is not None:
            return {}
        cookies = _load_cookies(self.settings.project_root)
        if not cookies and allow_profile_refresh:
            cookies = self.refresh_cookies_from_profile()
        return cookies

    def _make_client(self, cookies: dict[str, str]) -> tuple[httpx.Client, bool]:
        if self._injected_client is not None:
            return self._injected_client, False
        client = httpx.Client(
            base_url=self.base_url,
            cookies=cookies,
            trust_env=False,
            timeout=self._timeout_seconds(),
        )
        return client, True

    def check_health(self, *, try_refresh: bool = False) -> dict[str, Any]:
        """Verify Yinxing API connectivity & login status via `GET /api/auth/me` (read-only)."""
        t0 = time.perf_counter()
        cookies = self._get_cookies(allow_profile_refresh=try_refresh)
        if not cookies and self._injected_client is None:
            return {
                "ok": False,
                "logged_in": False,
                "has_cookies": False,
                "base_url": self.base_url,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                "reason": "尚未缓存银杏会话 Cookie，请先点「打开浏览器登录银杏」或运行一次门店在线同步",
            }
        client, should_close = self._make_client(cookies)
        try:
            r = client.get("/api/auth/me", timeout=5.0)
            if r.status_code == 401 and try_refresh and self._injected_client is None:
                if should_close:
                    client.close()
                cookies = self.refresh_cookies_from_profile()
                if not cookies:
                    return {
                        "ok": False,
                        "logged_in": False,
                        "has_cookies": False,
                        "base_url": self.base_url,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                        "reason": "银杏登录态已过期 (HTTP 401)，请重新登录银杏网页版",
                    }
                client, should_close = self._make_client(cookies)
                r = client.get("/api/auth/me", timeout=5.0)

            elapsed_ms = round((time.perf_counter() - t0) * 1000)
            if r.status_code == 401:
                return {
                    "ok": False,
                    "logged_in": False,
                    "has_cookies": True,
                    "base_url": self.base_url,
                    "elapsed_ms": elapsed_ms,
                    "reason": "银杏会话 Cookie 已过期 (HTTP 401)，请点「打开浏览器登录银杏」重新登录",
                }
            if r.status_code != 200:
                return {
                    "ok": False,
                    "logged_in": False,
                    "has_cookies": True,
                    "base_url": self.base_url,
                    "elapsed_ms": elapsed_ms,
                    "reason": f"银杏接口异常 (HTTP {r.status_code})",
                }
            j = r.json() if r.content else {}
            user = j.get("user") if isinstance(j, dict) else {}
            uname = str((user or {}).get("username") or "").strip()
            dname = str((user or {}).get("display_name") or "").strip()
            return {
                "ok": True,
                "logged_in": True,
                "has_cookies": True,
                "username": uname,
                "display_name": dname,
                "base_url": self.base_url,
                "elapsed_ms": elapsed_ms,
                "message": f"银杏 API 直连正常（账号：{dname or uname or '已登录'}，延迟 {elapsed_ms}ms）",
            }
        except Exception as exc:
            return {
                "ok": False,
                "logged_in": False,
                "has_cookies": bool(cookies),
                "base_url": self.base_url,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                "reason": f"连接银杏接口失败：{exc}",
            }
        finally:
            if should_close:
                try:
                    client.close()
                except Exception:
                    pass

    def _resolve_store_ids(self, fields: dict[str, Any]) -> tuple[str, str, str]:
        """Resolve exact (server_id, mch_id, store_name) or raise FallbackToBrowserError before any write."""
        clues = fields.get("_store_clues") if isinstance(fields.get("_store_clues"), dict) else {}
        sid = str(fields.get("matched_server_id") or clues.get("explicit_server_id") or "").strip()
        mid = str(fields.get("matched_mch_id") or clues.get("explicit_mch_id") or "").strip()
        sname = str(fields.get("matched_store_name") or clues.get("branch_raw") or "").strip()

        # Check catalog_match.selected if present
        cat_m = clues.get("catalog_match") if isinstance(clues.get("catalog_match"), dict) else {}
        sel = cat_m.get("selected") if isinstance(cat_m.get("selected"), dict) else {}
        if sel:
            sid = sid or str(sel.get("server_id") or "").strip()
            mid = mid or str(sel.get("mch_id") or "").strip()
            sname = sname or str(sel.get("name") or "").strip()

        # If store_keyword itself is a pure numeric mch_id
        if not mid:
            skw = str(fields.get("store_keyword") or "").strip()
            if re.fullmatch(r"\d{4,7}", skw):
                mid = skw

        # Lookup missing server_id from store_catalog or cached 12k master stores by exact mch_id
        if mid and not sid:
            for ch in self.settings.store_catalog.chains:
                for st in ch.stores:
                    if st.mch_id.strip() == mid and st.server_id.strip():
                        sid = st.server_id.strip()
                        sname = sname or st.name
                        break
                if sid:
                    break
        if mid and not sid:
            master, _ = load_cached_master_stores(self.settings.project_root)
            hits = [st for st in master if st.mch_id.strip() == mid and st.server_id.strip()]
            if len(hits) == 1:
                sid = hits[0].server_id.strip()
                sname = sname or hits[0].name

        if not sid or not mid:
            raise FallbackToBrowserError(
                f"未能确定精确 (server_id={sid or '空'}, mch_id={mid or '空'})，自动降级由浏览器搜店消歧"
            )
        return sid, mid, sname or mid

    @staticmethod
    def _post_json(
        client: httpx.Client,
        path: str,
        body: dict[str, Any],
        *,
        is_write: bool,
    ) -> tuple[int, Any, float]:
        """Execute POST against Yinxing Web API.

        On pre-write read calls: HTTP 404/422 raises `FallbackToBrowserError` for clean browser fallback.
        On write calls: NEVER raises `FallbackToBrowserError` after the request is dispatched!
        """
        t0 = time.perf_counter()
        try:
            r = client.post(path, json=body)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if not is_write:
                raise FallbackToBrowserError(f"银杏只读接口 {path} 网络异常：{exc}") from exc
            raise exc

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        try:
            payload = r.json()
        except ValueError:
            payload = r.text[:240]

        if not is_write and r.status_code in (404, 405, 422):
            raise FallbackToBrowserError(f"银杏接口 {path} 返回 HTTP {r.status_code}，可能已变更，降级浏览器")
        return r.status_code, payload, elapsed_ms

    def _query_member_info(
        self,
        client: httpx.Client,
        sid: str,
        mid: str,
        uid: str,
        step_logs: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, ActionResult | None]:
        """Call read-only `POST /api/tools/member/info` and return (json_data, error_ActionResult)."""
        status, payload, ms = self._post_json(
            client,
            "/api/tools/member/info",
            {"server_id": sid, "mch_id": mid, "uid": uid},
            is_write=False,
        )
        ok, expired, msg = evaluate_yinxing_api_payload(status, payload, url="/api/tools/member/info")
        step_logs.append(
            {
                "type": "api_read",
                "endpoint": "/api/tools/member/info",
                "http_status": status,
                "elapsed_ms": ms,
                "status": "ok" if ok else "failed",
                "message": msg[:160],
            }
        )
        if expired:
            return None, ActionResult(
                success=False,
                action_name="yinxing_member_info",
                login_expired=True,
                error="银杏网页版登录态已过期 (HTTP 401)，请重新登录",
                data={"_engine": "api_direct", "_step_logs": step_logs},
            )
        if not ok or not isinstance(payload, dict):
            return None, ActionResult(
                success=False,
                action_name="yinxing_member_info",
                error=f"查询会员 {uid} 信息失败：{msg}",
                data={"_engine": "api_direct", "_step_logs": step_logs},
            )
        return payload, None

    def _dispatch_write(
        self,
        client: httpx.Client,
        *,
        action_name: str,
        path: str,
        body: dict[str, Any],
        variables: dict[str, Any],
        step_logs: list[dict[str, Any]],
    ) -> tuple[bool, bool, str, dict[str, Any]]:
        """Send an irreversible write POST and strictly verify its response (NEVER triggers browser retry on timeout!).

        Returns ``(ok, login_expired, message, verify_meta)``.
        """
        try:
            status, payload, ms = self._post_json(client, path, body, is_write=True)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            err_msg = (
                f"⚠️ 银杏写接口 {path} 已发出但等待回执超时/断连（{exc}）；"
                "为防重复补扣严禁自动重试，请人工核对银杏后台结果！"
            )
            verify_meta = {
                "ok": False,
                "verified": False,
                "source": "api_write_timeout",
                "api_url": path,
                "message": err_msg,
                "no_auto_retry": True,
            }
            step_logs.append({"type": "api_write", "endpoint": path, "status": "timeout_no_retry", "error": err_msg})
            return False, False, err_msg, verify_meta

        ok, expired, msg = evaluate_yinxing_api_payload(status, payload, url=path)
        verify_meta = {
            "ok": ok,
            "verified": True,
            "login_expired": expired,
            "source": "api_direct",
            "http_status": status,
            "api_url": path,
            "api_ok": ok,
            "elapsed_ms": ms,
            "message": msg,
        }
        step_logs.append(
            {
                "type": "api_write",
                "endpoint": path,
                "http_status": status,
                "elapsed_ms": ms,
                "status": "ok" if ok else "backend_failed",
                "verify": verify_meta,
            }
        )
        return ok, expired, msg, verify_meta

    def execute(
        self,
        action_name: str,
        fields: dict[str, Any],
        *,
        dry_run_writes: bool = True,
    ) -> ActionResult:
        """Execute one supported Yinxing action directly via HTTP API."""
        if action_name not in SUPPORTED_YINXING_API_ACTIONS:
            raise FallbackToBrowserError(f"动作 {action_name} 非内置银杏直连接口，转由浏览器操作流执行")

        sid, mid, sname = self._resolve_store_ids(fields)
        cookies = self._get_cookies(allow_profile_refresh=True)
        if not cookies and self._injected_client is None:
            raise FallbackToBrowserError("尚未缓存银杏会话 Cookie，降级浏览器执行")

        uid_raw = str(fields.get("uid") or "").strip()
        uid = _extract_uids_str(uid_raw)
        if not uid:
            return ActionResult(success=False, action_name=action_name, error="缺少必填字段：8位会员ID")

        t_start = time.perf_counter()
        variables: dict[str, Any] = {
            **fields,
            "uid": uid,
            "matched_server_id": sid,
            "matched_mch_id": mid,
            "matched_store_name": sname,
            "_engine": "api_direct",
        }
        step_logs: list[dict[str, Any]] = [
            {
                "type": "api_store_bind",
                "server_id": sid,
                "mch_id": mid,
                "store_name": sname,
                "status": "ok",
            }
        ]

        client, should_close = self._make_client(cookies)
        try:
            # --- 1) 补扣网费 ---
            if action_name == "yinxing_netfee_adjust":
                money = str(fields.get("money") or "").strip()
                remark = str(fields.get("remark") or "").strip() or "1"
                if not money:
                    return ActionResult(success=False, action_name=action_name, error="缺少必填字段：网费金额")
                req_body = {"server_id": sid, "mch_id": mid, "uid": uid, "money": money, "remark": remark}
                if dry_run_writes:
                    return self._dry_result(
                        action_name,
                        f"[API直连·提交前刹车] 门店【{sname}({mid})】会员 {uid} 准备补扣网费 {money} 元（备注:{remark}）",
                        variables,
                        step_logs,
                        endpoint="/api/tools/netfee/topup",
                        payload=req_body,
                    )
                ok, exp, msg, vmeta = self._dispatch_write(
                    client, action_name=action_name, path="/api/tools/netfee/topup", body=req_body, variables=variables, step_logs=step_logs
                )
                return self._final_result(
                    action_name,
                    ok=ok,
                    login_expired=exp,
                    op_result=msg,
                    summary=f"门店【{sname}({mid})】会员 {uid} 补扣网费 {money} 元，后台返回：{msg}",
                    variables=variables,
                    step_logs=step_logs,
                    verify=vmeta,
                    t_start=t_start,
                )

            # --- 2) 发券（严格仅查子门店） ---
            if action_name == "yinxing_issue_coupon":
                coupon_name = str(fields.get("coupon_name") or "").strip()
                qty_int = max(1, parse_cn_int(str(fields.get("quantity") or "1"), default=1))
                remark = str(fields.get("remark") or "").strip() or "1"
                queries = build_issue_search_queries(coupon_name)
                if not queries:
                    return ActionResult(success=False, action_name=action_name, error="缺少要发放的优惠券名称关键词")

                from src.brain.coupon_matcher import extract_zone_markers

                search_plan = [*queries, ""]
                immediate_tier = 4 if extract_zone_markers(coupon_name) else 3
                tried: list[str] = []
                all_rejected: list[dict[str, Any]] = []
                seen_rej: set[str] = set()
                best_pick: tuple[int, str, Any] | None = None

                for q in search_plan:
                    if q == "" and best_pick is not None:
                        break
                    tried.append(q or "<子门店全量>")
                    st_code, payload, ms = self._post_json(
                        client,
                        "/api/coupons/issue-list",
                        {"server_id": sid, "mch_id": mid, "scope": "sub", "keyword": q},
                        is_write=False,
                    )
                    if st_code == 401:
                        return ActionResult(
                            success=False,
                            action_name=action_name,
                            login_expired=True,
                            error="银杏网页版登录态已过期 (HTTP 401)，请重新登录",
                            data={**variables, "_step_logs": step_logs},
                        )
                    items = payload.get("items") if isinstance(payload, dict) else []
                    cands = [
                        IssueCouponCandidate(
                            row_index=i,
                            id=str(it.get("id") or ""),
                            type=str(it.get("type") or ""),
                            name=str(it.get("name") or ""),
                            limit=str(it.get("limit") or ""),
                            query_used=q,
                        )
                        for i, it in enumerate(items or [])
                        if isinstance(it, dict) and (it.get("id") or it.get("name"))
                    ]
                    res = select_issue_coupon_candidate(cands, coupon_name)
                    step_logs.append(
                        {
                            "type": "api_read",
                            "endpoint": "/api/coupons/issue-list",
                            "query": q or "<全量>",
                            "returned": len(cands),
                            "matched": res.status,
                            "elapsed_ms": ms,
                        }
                    )
                    for rej in res.rejected:
                        rid = str(rej.get("id") or rej.get("name") or "")
                        if rid not in seen_rej:
                            seen_rej.add(rid)
                            all_rejected.append({**rej, "query": q or "<全量>"})
                    if res.status == "matched" and res.selected is not None:
                        top_tier = int(res.eligible[0].get("area_tier", 2)) if res.eligible else 2
                        if top_tier >= immediate_tier:
                            best_pick = (top_tier, q, res)
                            break
                        if best_pick is None or top_tier > best_pick[0]:
                            best_pick = (top_tier, q, res)

                if best_pick is None or best_pick[2].selected is None:
                    suggestion = build_create_coupon_suggestion(coupon_name)
                    rej_preview = "；".join(f"「{r['name']}」({r['reason']})" for r in all_rejected[:5])
                    err = (
                        f"子门店渐进搜索 {tried} 未找到符合条件的可发券「{coupon_name}」"
                        f"（规则：仅子门店券、有效期内、不限领、多券默认全区域）。"
                        + (f"已过滤候选：{rej_preview}。" if rej_preview else "子门店返回 0 条候选。")
                        + f" {suggestion.get('hint', '')}"
                    ).strip()
                    return ActionResult(
                        success=False,
                        action_name=action_name,
                        error=err,
                        data={**variables, "_step_logs": step_logs, "_coupon_create_suggestion": suggestion},
                    )

                sel = best_pick[2].selected
                variables["matched_issue_coupon_name"] = sel.name
                variables["matched_issue_coupon_id"] = sel.id
                variables["quantity"] = str(qty_int)
                req_body = {
                    "server_id": sid,
                    "mch_id": mid,
                    "scope": "sub",
                    "uids": uid,
                    "remark": remark,
                    "items": [{"id": sel.id, "num": qty_int}],
                }
                if dry_run_writes:
                    return self._dry_result(
                        action_name,
                        f"[API直连·提交前刹车] 门店【{sname}({mid})】已命中子门店券「{sel.name}」(ID:{sel.id}) x{qty_int}，待确认向会员 {uid} 发放",
                        variables,
                        step_logs,
                        endpoint="/api/coupons/issue-send",
                        payload=req_body,
                    )
                ok, exp, msg, vmeta = self._dispatch_write(
                    client, action_name=action_name, path="/api/coupons/issue-send", body=req_body, variables=variables, step_logs=step_logs
                )
                return self._final_result(
                    action_name,
                    ok=ok,
                    login_expired=exp,
                    op_result=msg,
                    summary=f"门店【{sname}({mid})】向会员 {uid} 发放子门店优惠券「{sel.name}」x{qty_int}，结果：{msg}",
                    variables=variables,
                    step_logs=step_logs,
                    verify=vmeta,
                    t_start=t_start,
                )

            # --- 3) 核销/作废券（子门店 -> 主连锁双池） ---
            if action_name == "yinxing_cancel_coupon":
                coupon_kw = str(fields.get("coupon_keyword") or "").strip()
                target_qty = max(1, parse_cn_int(str(fields.get("quantity") or "1"), default=1))
                variables["quantity"] = str(target_qty)
                pool_summaries: list[str] = []
                matched_scope = ""
                matched_pool_label = ""
                selected_rows: list[ExistingCouponRow] = []

                for scope_key, pool_key, pool_label in (("store", "sub", "子门店"), ("chain", "main", "主连锁")):
                    st_code, payload, ms = self._post_json(
                        client,
                        "/api/coupons/query",
                        {"server_id": sid, "mch_id": mid, "uid": uid, "scope": scope_key, "time_range": "最近一月"},
                        is_write=False,
                    )
                    if st_code == 401:
                        return ActionResult(
                            success=False,
                            action_name=action_name,
                            login_expired=True,
                            error="银杏网页版登录态已过期 (HTTP 401)，请重新登录",
                            data={**variables, "_step_logs": step_logs},
                        )
                    if st_code >= 400 or not isinstance(payload, dict):
                        pool_summaries.append(f"{pool_label}查询失败(HTTP {st_code})")
                        continue
                    rows = _parse_query_coupon_rows(payload, pool_key)
                    m_res = match_existing_coupons_to_cancel(rows, coupon_kw, target_qty)
                    step_logs.append(
                        {
                            "type": "api_read",
                            "endpoint": "/api/coupons/query",
                            "pool": pool_label,
                            "total_rows": len(rows),
                            "matched_status": m_res.status,
                            "elapsed_ms": ms,
                        }
                    )
                    if m_res.status == "matched" and len(m_res.selected) >= target_qty:
                        matched_scope = scope_key
                        matched_pool_label = pool_label
                        selected_rows = m_res.selected[:target_qty]
                        break
                    if m_res.status == "ambiguous":
                        return ActionResult(
                            success=False,
                            action_name=action_name,
                            error=f"【{pool_label}】{m_res.reason}",
                            data={**variables, "_step_logs": step_logs},
                        )
                    pool_summaries.append(f"{pool_label}：{m_res.reason}")

                if not selected_rows:
                    return ActionResult(
                        success=False,
                        action_name=action_name,
                        error=f"子门店与主连锁均未找到足够可核销的待使用券「{coupon_kw}」(目标 {target_qty} 张)：{'；'.join(pool_summaries)}。已中止转人工！",
                        data={**variables, "_step_logs": step_logs},
                    )

                cids = [r.cid for r in selected_rows]
                cname = selected_rows[0].name or coupon_kw
                variables["matched_coupon_pool"] = matched_pool_label
                variables["matched_coupon_name"] = cname
                variables["matched_coupon_cids"] = ",".join(cids)
                req_body = {"server_id": sid, "mch_id": mid, "scope": matched_scope, "ids": cids}
                if dry_run_writes:
                    return self._dry_result(
                        action_name,
                        f"[API直连·提交前刹车] 门店【{sname}({mid})】已锁定【{matched_pool_label}】待使用券「{cname}」x{len(cids)} (ID:{','.join(cids)})，待确认作废",
                        variables,
                        step_logs,
                        endpoint="/api/coupons/cancel",
                        payload=req_body,
                    )
                ok, exp, msg, vmeta = self._dispatch_write(
                    client, action_name=action_name, path="/api/coupons/cancel", body=req_body, variables=variables, step_logs=step_logs
                )
                return self._final_result(
                    action_name,
                    ok=ok,
                    login_expired=exp,
                    op_result=msg,
                    summary=f"门店【{sname}({mid})】会员 {uid} 核销/作废【{matched_pool_label}】券「{cname}」x{len(cids)}，结果：{msg}",
                    variables=variables,
                    step_logs=step_logs,
                    verify=vmeta,
                    t_start=t_start,
                )

            # --- 4) 修改会员等级 ---
            if action_name == "yinxing_update_level":
                target_level = str(fields.get("target_level") or "").strip()
                if not target_level:
                    return ActionResult(success=False, action_name=action_name, error="缺少必填字段：目标会员等级")
                info, err_res = self._query_member_info(client, sid, mid, uid, step_logs)
                if err_res is not None or info is None:
                    return err_res or ActionResult(success=False, action_name=action_name, error="查询会员等级配置失败")
                grades = [g for g in (info.get("grades") or []) if isinstance(g, dict)]
                picked = _match_grade_option(grades, target_level)
                if picked is None:
                    avail = "、".join(str(g.get("name") or "") for g in grades[:10]) or "无"
                    return ActionResult(
                        success=False,
                        action_name=action_name,
                        error=f"门店【{sname}】等级列表中未找到「{target_level}」（当前可选：{avail}），已转人工",
                        data={**variables, "_step_logs": step_logs},
                    )
                g_name = str(picked.get("name") or target_level)
                g_pts = str(picked.get("grow_points") or "")
                variables["target_level"] = g_name
                req_body = {
                    "server_id": sid,
                    "mch_id": mid,
                    "uid": uid,
                    "extra": {"grow_points": g_pts, "grade_name": g_name},
                }
                if dry_run_writes:
                    cur_g = str((info.get("detail") or {}).get("grade_name") or "未知")
                    return self._dry_result(
                        action_name,
                        f"[API直连·提交前刹车] 门店【{sname}({mid})】会员 {uid} 当前等级「{cur_g}」→ 拟改为「{g_name}」(grow_points={g_pts})",
                        variables,
                        step_logs,
                        endpoint="/api/tools/member/update-level",
                        payload=req_body,
                    )
                ok, exp, msg, vmeta = self._dispatch_write(
                    client, action_name=action_name, path="/api/tools/member/update-level", body=req_body, variables=variables, step_logs=step_logs
                )
                return self._final_result(
                    action_name,
                    ok=ok,
                    login_expired=exp,
                    op_result=msg,
                    summary=f"门店【{sname}({mid})】会员 {uid} 修改等级为「{g_name}」，结果：{msg}",
                    variables=variables,
                    step_logs=step_logs,
                    verify=vmeta,
                    t_start=t_start,
                )

            # --- 5) 补扣/修改积分 ---
            if action_name == "yinxing_points_adjust":
                target_pts_raw = str(fields.get("target_points") or "").strip()
                delta_raw = str(fields.get("points_delta") or "").strip()
                if not target_pts_raw and not delta_raw:
                    return ActionResult(success=False, action_name=action_name, error="缺少积分调整参数（points_delta 或 target_points）")
                info, err_res = self._query_member_info(client, sid, mid, uid, step_logs)
                if err_res is not None or info is None:
                    return err_res or ActionResult(success=False, action_name=action_name, error="查询会员当前积分失败")
                detail = info.get("detail") or {}
                raw_cur = str(detail.get("curr_points") if detail.get("curr_points") is not None else detail.get("points", "")).strip()
                m_cur = re.search(r"\d+", raw_cur)
                if target_pts_raw:
                    if not re.fullmatch(r"\d{1,9}", target_pts_raw):
                        return ActionResult(success=False, action_name=action_name, error=f"目标积分值无效：{target_pts_raw}")
                    new_pts = int(target_pts_raw)
                    old_pts_str = m_cur.group(0) if m_cur else "未知"
                    desc = f"改为 {new_pts} 积分（原 {old_pts_str}）"
                else:
                    if not m_cur:
                        return ActionResult(success=False, action_name=action_name, error=f"未能读取到会员当前积分（raw='{raw_cur}'）")
                    cur_pts = int(m_cur.group(0))
                    m_d = re.search(r"[+-]?\d+", delta_raw)
                    if not m_d:
                        return ActionResult(success=False, action_name=action_name, error=f"积分增减量无效：{delta_raw}")
                    delta_val = int(m_d.group(0))
                    new_pts = cur_pts + delta_val
                    if new_pts < 0:
                        return ActionResult(
                            success=False,
                            action_name=action_name,
                            error=f"会员积分不足：当前积分 {cur_pts}，无法扣除 {abs(delta_val)} 积分，已中止！",
                            data={**variables, "old_points": str(cur_pts), "_step_logs": step_logs},
                        )
                    old_pts_str = str(cur_pts)
                    desc = (
                        f"扣除 {abs(delta_val)} 积分（{cur_pts} → {new_pts}）"
                        if delta_val < 0
                        else f"补发 {delta_val} 积分（{cur_pts} → {new_pts}）"
                    )
                variables["old_points"] = old_pts_str
                variables["new_points"] = str(new_pts)
                variables["points_change_desc"] = desc
                req_body = {"server_id": sid, "mch_id": mid, "uid": uid, "extra": {"points": str(new_pts)}}
                if dry_run_writes:
                    return self._dry_result(
                        action_name,
                        f"[API直连·提交前刹车] 门店【{sname}({mid})】会员 {uid} 积分拟{desc}",
                        variables,
                        step_logs,
                        endpoint="/api/tools/member/update-points",
                        payload=req_body,
                    )
                ok, exp, msg, vmeta = self._dispatch_write(
                    client, action_name=action_name, path="/api/tools/member/update-points", body=req_body, variables=variables, step_logs=step_logs
                )
                return self._final_result(
                    action_name,
                    ok=ok,
                    login_expired=exp,
                    op_result=msg,
                    summary=f"门店【{sname}({mid})】会员 {uid} 积分{desc}，结果：{msg}",
                    variables=variables,
                    step_logs=step_logs,
                    verify=vmeta,
                    t_start=t_start,
                )

            # --- 6) 会员信息查询（只读） ---
            if action_name == "yinxing_member_info":
                info, err_res = self._query_member_info(client, sid, mid, uid, step_logs)
                if err_res is not None or info is None:
                    return err_res or ActionResult(success=False, action_name=action_name, error="查询会员信息失败")
                d = info.get("detail") or {}
                info_line = (
                    f"UID:{info.get('uid', uid)} | 等级:{d.get('grade_name', '')} | "
                    f"本金:{d.get('curr_wallet', '')} | 赠送:{d.get('curr_barMoney', '')} | "
                    f"积分:{d.get('curr_points', d.get('points', ''))} | 抵扣券余额:{d.get('coupon_balance', '')}"
                )
                variables["op_result"] = info_line
                return ActionResult(
                    success=True,
                    action_name=action_name,
                    summary=f"门店【{sname}({mid})】会员 {uid} 信息：{info_line}",
                    data={**variables, "_step_logs": step_logs, "_verify": {"ok": True, "verified": True, "source": "api_direct"}},
                )

            # --- 7) 清空网费（先查本金/赠送 -> ①清除本金 -> ②扣除全部赠送） ---
            if action_name == "yinxing_clear_netfee":
                scope = str(fields.get("clear_scope") or "all").strip().lower()
                if scope not in ("all", "principal", "gift"):
                    scope = "all"
                p_override = str(fields.get("principal_amount") or "").strip()
                remark = str(fields.get("remark") or "").strip() or "1"
                info, err_res = self._query_member_info(client, sid, mid, uid, step_logs)
                if err_res is not None or info is None:
                    return err_res or ActionResult(success=False, action_name=action_name, error="读取会员本金与赠送余额失败")
                d = info.get("detail") or {}
                try:
                    cur_p = float(str(d.get("curr_wallet") or 0))
                    cur_g = float(str(d.get("curr_barMoney") or 0))
                except ValueError:
                    return ActionResult(success=False, action_name=action_name, error="会员本金/赠送余额格式异常，已转人工")

                clear_p = 0.0
                if scope in ("all", "principal"):
                    if p_override:
                        m_ov = re.search(r"\d+(?:\.\d+)?", p_override)
                        if not m_ov or float(m_ov.group(0)) <= 0:
                            return ActionResult(success=False, action_name=action_name, error=f"指定清除本金无效：{p_override}")
                        clear_p = float(m_ov.group(0))
                        if clear_p > cur_p + 0.001:
                            return ActionResult(
                                success=False,
                                action_name=action_name,
                                error=f"会员当前本金不足：当前 {_fmt_money_amount(cur_p)} 元 < 目标清除 {_fmt_money_amount(clear_p)} 元",
                            )
                    else:
                        clear_p = max(0.0, cur_p)
                clear_g = max(0.0, cur_g) if scope in ("all", "gift") else 0.0

                if clear_p <= 0.0001 and clear_g <= 0.0001:
                    msg_zero = "会员当前本金(0元)与赠送(0元)均已为 0，无需执行清空"
                    variables["clear_summary"] = msg_zero
                    return ActionResult(
                        success=True,
                        action_name=action_name,
                        summary=f"门店【{sname}({mid})】会员 {uid} {msg_zero}",
                        data={**variables, "_step_logs": step_logs, "_verify": {"ok": True, "verified": True, "source": "api_direct"}},
                    )

                p_str, g_str = _fmt_money_amount(clear_p), _fmt_money_amount(clear_g)
                plan_parts = []
                if clear_p > 0.0001:
                    plan_parts.append(f"清除本金 {p_str} 元")
                if clear_g > 0.0001:
                    plan_parts.append(f"扣除全部赠送 -{g_str} 元")
                plan_text = " + ".join(plan_parts)
                variables["clear_summary"] = plan_text
                if dry_run_writes:
                    return self._dry_result(
                        action_name,
                        f"[API直连·提交前刹车] 门店【{sname}({mid})】会员 {uid} 当前本金 {_fmt_money_amount(cur_p)} 元 / 赠送 {_fmt_money_amount(cur_g)} 元，拟执行【{plan_text}】",
                        variables,
                        step_logs,
                        endpoint="/api/tools/member/del-money + /api/tools/netfee/topup",
                        payload={"server_id": sid, "mch_id": mid, "uid": uid, "clear_principal": p_str, "clear_gift": g_str},
                    )

                done_parts: list[str] = []
                last_vmeta: dict[str, Any] = {}
                if clear_p > 0.0001:
                    ok1, exp1, msg1, v1 = self._dispatch_write(
                        client,
                        action_name=action_name,
                        path="/api/tools/member/del-money",
                        body={"server_id": sid, "mch_id": mid, "uid": uid, "money": p_str, "remark": remark},
                        variables=variables,
                        step_logs=step_logs,
                    )
                    last_vmeta = v1
                    if not ok1:
                        return self._final_result(
                            action_name,
                            ok=False,
                            login_expired=exp1,
                            op_result=f"清除本金失败（已中止扣赠送）：{msg1}",
                            summary="",
                            variables=variables,
                            step_logs=step_logs,
                            verify=v1,
                            t_start=t_start,
                        )
                    done_parts.append(f"清除本金 {p_str} 元（{msg1}）")
                if clear_g > 0.0001:
                    ok2, exp2, msg2, v2 = self._dispatch_write(
                        client,
                        action_name=action_name,
                        path="/api/tools/netfee/topup",
                        body={"server_id": sid, "mch_id": mid, "uid": uid, "money": f"-{g_str}", "remark": remark},
                        variables=variables,
                        step_logs=step_logs,
                    )
                    last_vmeta = v2
                    if not ok2:
                        note = f"（注意：{done_parts[0]}已执行）" if done_parts else ""
                        return self._final_result(
                            action_name,
                            ok=False,
                            login_expired=exp2,
                            op_result=f"扣除全部赠送失败{note}：{msg2}",
                            summary="",
                            variables=variables,
                            step_logs=step_logs,
                            verify=v2,
                            t_start=t_start,
                        )
                    done_parts.append(f"扣除全部赠送 -{g_str} 元（{msg2}）")
                joined = "；".join(done_parts)
                return self._final_result(
                    action_name,
                    ok=True,
                    login_expired=False,
                    op_result=joined,
                    summary=f"门店【{sname}({mid})】会员 {uid} 清空网费完成：{joined}",
                    variables=variables,
                    step_logs=step_logs,
                    verify=last_vmeta,
                    t_start=t_start,
                )

            # --- 8/9/10) 删请客关联 / 会员解绑 / 清零全部抵扣券 ---
            simple_map = {
                "yinxing_clear_treat": ("/api/tools/member/clear-treat", "删除未使用的请客关联"),
                "yinxing_unbind_member": ("/api/tools/member/unbind", "会员解绑"),
                "yinxing_clear_deduct_coupons": ("/api/tools/member/clear-coupons", "清零全部抵扣券"),
            }
            if action_name in simple_map:
                ep, label_cn = simple_map[action_name]
                req_body = {"server_id": sid, "mch_id": mid, "uid": uid}
                if dry_run_writes:
                    return self._dry_result(
                        action_name,
                        f"[API直连·提交前刹车] 门店【{sname}({mid})】会员 {uid} 准备执行【{label_cn}】",
                        variables,
                        step_logs,
                        endpoint=ep,
                        payload=req_body,
                    )
                ok, exp, msg, vmeta = self._dispatch_write(
                    client, action_name=action_name, path=ep, body=req_body, variables=variables, step_logs=step_logs
                )
                return self._final_result(
                    action_name,
                    ok=ok,
                    login_expired=exp,
                    op_result=msg,
                    summary=f"门店【{sname}({mid})】会员 {uid} {label_cn}，结果：{msg}",
                    variables=variables,
                    step_logs=step_logs,
                    verify=vmeta,
                    t_start=t_start,
                )

            # --- 11) 选择清除抵扣券 ---
            if action_name == "yinxing_select_clear_deduct_coupons":
                dkw = str(fields.get("deduct_keyword") or "").strip()
                st_code, payload, ms = self._post_json(
                    client,
                    "/api/tools/member/coupons-balance",
                    {"server_id": sid, "mch_id": mid, "uid": uid},
                    is_write=False,
                )
                if st_code == 401:
                    return ActionResult(
                        success=False,
                        action_name=action_name,
                        login_expired=True,
                        error="银杏网页版登录态已过期 (HTTP 401)，请重新登录",
                        data={**variables, "_step_logs": step_logs},
                    )
                items = payload.get("items") if isinstance(payload, dict) else []
                step_logs.append({"type": "api_read", "endpoint": "/api/tools/member/coupons-balance", "count": len(items or []), "elapsed_ms": ms})
                if not items:
                    return ActionResult(
                        success=False,
                        action_name=action_name,
                        error="该会员当前没有可清除的抵扣券",
                        data={**variables, "_step_logs": step_logs},
                    )
                matched = [it for it in items if isinstance(it, dict) and _match_deduct_coupon_item(it, dkw)] if dkw else list(items)
                if not matched:
                    avail_prev = "、".join(f"{it.get('name') or '抵扣券'}({it.get('money') or '?'}元)" for it in items[:6])
                    return ActionResult(
                        success=False,
                        action_name=action_name,
                        error=f"抵扣券列表中未找到匹配「{dkw}」的项（当前可用：{avail_prev}），已转人工！",
                        data={**variables, "_step_logs": step_logs},
                    )
                desc = "、".join(f"{it.get('name') or '抵扣券'}({it.get('money') or '?'}元)" for it in matched[:5])
                variables["matched_deduct_summary"] = desc
                req_body = {"server_id": sid, "mch_id": mid, "uid": uid, "items": matched}
                if dry_run_writes:
                    return self._dry_result(
                        action_name,
                        f"[API直连·提交前刹车] 门店【{sname}({mid})】会员 {uid} 已选中 {len(matched)}/{len(items)} 张抵扣券（{desc}），待确认清除",
                        variables,
                        step_logs,
                        endpoint="/api/tools/member/clear-coupons-selected",
                        payload=req_body,
                    )
                ok, exp, msg, vmeta = self._dispatch_write(
                    client,
                    action_name=action_name,
                    path="/api/tools/member/clear-coupons-selected",
                    body=req_body,
                    variables=variables,
                    step_logs=step_logs,
                )
                return self._final_result(
                    action_name,
                    ok=ok,
                    login_expired=exp,
                    op_result=msg,
                    summary=f"门店【{sname}({mid})】会员 {uid} 选择清除抵扣券（{desc}），结果：{msg}",
                    variables=variables,
                    step_logs=step_logs,
                    verify=vmeta,
                    t_start=t_start,
                )

            raise FallbackToBrowserError(f"未实现的直连动作：{action_name}")
        finally:
            if should_close:
                try:
                    client.close()
                except Exception:
                    pass

    @staticmethod
    def _dry_result(
        action_name: str,
        summary: str,
        variables: dict[str, Any],
        step_logs: list[dict[str, Any]],
        *,
        endpoint: str,
        payload: dict[str, Any],
    ) -> ActionResult:
        step_logs.append(
            {
                "type": "api_write_brake",
                "endpoint": endpoint,
                "payload": payload,
                "status": "stopped_before_submit_dry_run",
            }
        )
        return ActionResult(
            success=True,
            action_name=action_name,
            dry_run=True,
            summary=summary,
            data={
                **variables,
                "_engine": "api_direct",
                "_step_logs": step_logs,
                "_api_preview": {"endpoint": endpoint, "payload": payload},
            },
        )

    @staticmethod
    def _final_result(
        action_name: str,
        *,
        ok: bool,
        login_expired: bool,
        op_result: str,
        summary: str,
        variables: dict[str, Any],
        step_logs: list[dict[str, Any]],
        verify: dict[str, Any],
        t_start: float,
    ) -> ActionResult:
        elapsed_ms = round((time.perf_counter() - t_start) * 1000)
        variables["op_result"] = op_result
        data = {
            **variables,
            "_engine": "api_direct",
            "_elapsed_ms": elapsed_ms,
            "_step_logs": step_logs,
            "_verify": verify,
        }
        if not ok:
            return ActionResult(
                success=False,
                action_name=action_name,
                login_expired=login_expired,
                error=op_result,
                data=data,
            )
        return ActionResult(
            success=True,
            action_name=action_name,
            summary=summary,
            data=data,
        )
