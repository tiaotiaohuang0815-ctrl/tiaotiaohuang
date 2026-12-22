"""Tests for direct Yinxing HTTP API mode, safe pre-write browser fallback, post-write no-retry guard, and UI mode toggle."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from src.brain.models import ActionResult
from src.config import load_settings
from src.web_actions.browser import PlaywrightExecutor
from src.web_actions.registry import ActionRegistry
from src.web_actions.yinxing_api_client import FallbackToBrowserError, YinxingDirectApiClient
from src.web_ui.server import create_app


def _mock_client(handler) -> httpx.Client:
    transport = httpx.MockTransport(handler)
    return httpx.Client(base_url="http://8.156.41.136:8445", transport=transport)


def test_api_netfee_dry_run_and_real_submit_verification(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    calls: list[tuple[str, dict[str, Any]]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else {}
        calls.append((req.url.path, body))
        if body.get("uid") == "28868482":
            return httpx.Response(200, json={"ok": True, "results": [{"uid": "28868482", "ok": True, "msg": "赠送成功!"}]})
        return httpx.Response(200, json={"ok": True, "results": [{"uid": "99999999", "ok": False, "msg": "会员不存在"}]})

    api = YinxingDirectApiClient(settings, http_client=_mock_client(_handler))
    fields = {"matched_server_id": "36294", "matched_mch_id": "73901", "matched_store_name": "轻酷南头古城店", "uid": "28868482", "money": "20"}

    # 1) Brake mode sends ZERO write requests
    r_dry = api.execute("yinxing_netfee_adjust", fields, dry_run_writes=True)
    assert r_dry.success is True and r_dry.dry_run is True and len(calls) == 0
    assert r_dry.data.get("_engine") == "api_direct"

    # 2) Live mode submits & verifies ok
    r_ok = api.execute("yinxing_netfee_adjust", fields, dry_run_writes=False)
    assert r_ok.success is True and r_ok.dry_run is False
    assert calls[-1][0] == "/api/tools/netfee/topup" and calls[-1][1]["money"] == "20"

    # 3) Backend per-UID failure inside top-level ok=True -> MUST fail!
    r_fail = api.execute("yinxing_netfee_adjust", {**fields, "uid": "99999999"}, dry_run_writes=False)
    assert r_fail.success is False and "会员不存在" in (r_fail.error or "")


def test_api_issue_and_cancel_coupon_respects_rules_and_brake(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    sent_writes: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else {}
        if req.url.path == "/api/coupons/issue-list":
            assert body["scope"] == "sub"  # Strictly sub-store only!
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "items": [
                        {"id": "101", "type": "时长券", "name": "5小时卡座券", "limit": "每人限领 1 张"},
                        {"id": "102", "type": "时长券", "name": "全区域5小时时长券", "limit": "不限"},
                    ],
                },
            )
        if req.url.path == "/api/coupons/issue-send":
            sent_writes.append("issue-send")
            assert body["items"] == [{"id": "102", "num": 2}]
            return httpx.Response(200, json={"ok": True, "message": "发放成功"})
        if req.url.path == "/api/coupons/query":
            if body["scope"] == "store":
                return httpx.Response(200, json={"ok": True, "headers": ["选择", "领取时间", "过期时间", "使用时间", "优惠券名称", "面额", "领取人", "UID", "门店", "渠道", "发放人", "状态"], "items": []})
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "headers": ["选择", "领取时间", "过期时间", "使用时间", "优惠券名称", "面额", "领取人", "UID", "门店", "渠道", "发放人", "状态"],
                    "items": [
                        {"id": "c901", "name": "50元网费券", "status": "待使用", "cells": ["2026-12-21", "2026-12-31", "", "50元网费券", "50", "张三", "28868482", "总店", "系统", "admin", "待使用"]},
                    ],
                },
            )
        if req.url.path == "/api/coupons/cancel":
            sent_writes.append("cancel")
            assert body["scope"] == "chain" and body["ids"] == ["c901"]
            return httpx.Response(200, json={"ok": True, "message": "作废成功"})
        return httpx.Response(404)

    api = YinxingDirectApiClient(settings, http_client=_mock_client(_handler))
    base = {"matched_server_id": "36294", "matched_mch_id": "73901", "matched_store_name": "轻酷南头店", "uid": "28868482"}

    # Issue coupon brake mode selects #102 (全区域, excludes limited #101) and does NOT call issue-send
    r_iss_dry = api.execute("yinxing_issue_coupon", {**base, "coupon_name": "5小时券", "quantity": "2"}, dry_run_writes=True)
    assert r_iss_dry.success is True and r_iss_dry.dry_run is True and r_iss_dry.data["matched_issue_coupon_id"] == "102"
    assert sent_writes == []

    # Issue coupon live mode calls issue-send
    r_iss_ok = api.execute("yinxing_issue_coupon", {**base, "coupon_name": "5小时券", "quantity": "2"}, dry_run_writes=False)
    assert r_iss_ok.success is True and "issue-send" in sent_writes

    # Cancel coupon falls back from empty store -> main chain and cancels c901
    r_can_ok = api.execute("yinxing_cancel_coupon", {**base, "coupon_keyword": "50", "quantity": "1"}, dry_run_writes=False)
    assert r_can_ok.success is True and "cancel" in sent_writes and r_can_ok.data["matched_coupon_pool"] == "主连锁"


def test_api_clear_netfee_aborts_gift_if_principal_fails_and_never_retries_timeout(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    called_paths: list[str] = []

    def _handler_fail_p1(req: httpx.Request) -> httpx.Response:
        called_paths.append(req.url.path)
        if req.url.path == "/api/tools/member/info":
            return httpx.Response(200, json={"ok": True, "uid": "28868482", "detail": {"curr_wallet": "30", "curr_barMoney": "15"}, "grades": []})
        if req.url.path == "/api/tools/member/del-money":
            return httpx.Response(200, json={"ok": True, "results": [{"uid": "28868482", "ok": False, "msg": "本金锁定"}]})
        return httpx.Response(200, json={"ok": True})

    api1 = YinxingDirectApiClient(settings, http_client=_mock_client(_handler_fail_p1))
    base = {"matched_server_id": "36294", "matched_mch_id": "73901", "matched_store_name": "轻酷南头店", "uid": "28868482"}
    r_clr = api1.execute("yinxing_clear_netfee", base, dry_run_writes=False)
    assert r_clr.success is False and "本金锁定" in (r_clr.error or "")
    assert "/api/tools/netfee/topup" not in called_paths  # Phase 2 MUST NOT run!

    # Write timeout MUST return ActionResult(success=False) and NEVER raise FallbackToBrowserError!
    def _handler_timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    api2 = YinxingDirectApiClient(settings, http_client=_mock_client(_handler_timeout))
    r_to = api2.execute("yinxing_netfee_adjust", {**base, "money": "20"}, dry_run_writes=False)
    assert r_to.success is False and "严禁自动重试" in (r_to.error or "")


def test_executor_api_first_falls_back_to_browser_only_on_prewrite_error(tmp_path: Path) -> None:
    settings = load_settings()
    settings.project_root = tmp_path
    settings.web_actions.execution_engine = "api_first"
    settings.web_actions.dry_run_writes = True

    browser_called = 0
    reg = ActionRegistry()

    @reg.register(
        name="yinxing_netfee_adjust",
        description="test",
        required_fields=["store_keyword", "uid", "money"],
        risk_level="write",
        requires_browser=False,
    )
    def _fake_browser_handler(fields, _ctx):
        nonlocal browser_called
        browser_called += 1
        return ActionResult(success=True, action_name="yinxing_netfee_adjust", dry_run=True, summary="browser fallback ok", data={})

    ex = PlaywrightExecutor(settings, reg)
    # Missing matched_server_id / matched_mch_id -> triggers pre-write FallbackToBrowserError -> browser handler runs!
    res = ex.execute("yinxing_netfee_adjust", {"store_keyword": "未知分店", "uid": "28868482", "money": "20"})
    assert browser_called == 1
    assert res.success is True and res.data.get("_engine") == "browser_fallback"


def test_runtime_flags_api_switches_execution_engine(tmp_path: Path) -> None:
    src_root = Path(__file__).resolve().parents[1]
    shutil.copytree(src_root / "config", tmp_path / "config")
    client = TestClient(create_app(tmp_path))

    r1 = client.post("/api/control/runtime-flags", json={"execution_engine": "api_first"})
    assert r1.status_code == 200 and r1.json()["execution_engine"] == "api_first"

    r2 = client.post("/api/control/runtime-flags", json={"execution_engine": "browser_only"})
    assert r2.status_code == 200 and r2.json()["execution_engine"] == "browser_only"
