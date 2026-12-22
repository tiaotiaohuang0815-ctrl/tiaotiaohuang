"""Tests for avatar-safe WeCom red-dot/ROI detection, 3-layer Yinxing submit verification, and sender header safety."""

from __future__ import annotations

import cv2
import numpy as np

from src.listener.ocr import OCRLine, RedDotCandidate, VisualInspector
from src.listener.wecom_uia import WeComListener
from src.sender.wecom_sender import headers_match_safely
from src.web_actions.flow_runner import (
    _click_and_verify_yinxing_submit,
    evaluate_yinxing_api_payload,
    evaluate_yinxing_log_and_toast,
)


def test_detect_red_dots_accepts_wecom_badges_and_rejects_avatar_interiors() -> None:
    # Simulate real WeCom session_list crop (width=460, height=520)
    canvas = np.full((520, 460, 3), 245, dtype=np.uint8)

    # 1) Genuine WeCom coral-red numbered badge at avatar top-right corner (x=53, y=24, BGR=(78,90,252))
    cv2.circle(canvas, (53, 24), 9, (78, 90, 252), -1)
    cv2.putText(canvas, "3", (49, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1)

    # 2) Genuine solid coral-red dot (x=53, y=90)
    cv2.circle(canvas, (53, 90), 6, (78, 90, 252), -1)

    # 3) False positive A: dull brick-red patch inside avatar center (x=32, y=180, BGR=(77,107,163))
    cv2.circle(canvas, (32, 180), 8, (77, 107, 163), -1)

    # 4) False positive B: bright red jagged triangle logo inside avatar (x=48, y=260)
    tri = np.array([[48, 250], [36, 268], [60, 268]], dtype=np.int32)
    cv2.fillPoly(canvas, [tri], (40, 40, 245))
    # Dark center inside avatar logo breaks badge interior purity
    cv2.circle(canvas, (48, 262), 4, (25, 25, 25), -1)

    # 5) False positive C: red emoji far right inside message text area (x=220, y=320)
    cv2.circle(canvas, (220, 320), 8, (78, 90, 252), -1)

    inspector = VisualInspector()
    dots = inspector.detect_red_dots(canvas)
    assert len(dots) == 2
    assert abs(dots[0].y - 24) <= 2
    assert abs(dots[1].y - 90) <= 2


def test_parse_session_list_rows_rejects_lower_avatar_dot_and_accepts_top_right_badge() -> None:
    lines = [
        OCRLine(text="【VIP】【西安酷娱电竞】售后群", score=0.98, box=[[72, 24], [300, 24], [300, 38], [72, 38]]),
        OCRLine(text="知柚电竞前台：好的", score=0.96, box=[[68, 44], [240, 44], [240, 56], [68, 56]]),
        OCRLine(text="【VIP】【新疆玖伍电竞】售后群", score=0.98, box=[[72, 100], [300, 100], [300, 114], [72, 114]]),
        OCRLine(text="许太仁：有问题可以直接发", score=0.96, box=[[68, 120], [240, 120], [240, 132], [68, 132]]),
    ]
    # Row 1 has a false dot down in the lower avatar (y=46, which is y1 + 15px -> MUST be rejected!)
    # Row 2 has a true badge at avatar top-right corner (y=98, which is y1 - 9px -> MUST be accepted!)
    dots = [
        RedDotCandidate(x=52, y=46, area=160.0),
        RedDotCandidate(x=53, y=98, area=175.0),
    ]
    rows = WeComListener.parse_session_list_rows(lines, area_width=460.0, red_dots=dots)
    assert len(rows) == 2
    assert rows[0].has_red_dot is False
    assert rows[1].has_red_dot is True


def test_evaluate_yinxing_api_payload_catches_all_failure_modes() -> None:
    # 1) Normal netfee topup success
    ok, exp, msg = evaluate_yinxing_api_payload(
        200,
        {"ok": True, "results": [{"uid": "28868482", "ok": True, "msg": "赠送成功!"}]},
    )
    assert ok is True and exp is False and "赠送成功" in msg

    # 2) Top-level ok=True BUT per-UID item failed (MUST FAIL!)
    ok, exp, msg = evaluate_yinxing_api_payload(
        200,
        {
            "ok": True,
            "results": [
                {"uid": "28868482", "ok": True, "msg": "赠送成功!"},
                {"uid": "28868483", "ok": False, "msg": "会员不存在"},
            ],
        },
    )
    assert ok is False and exp is False and "会员不存在" in msg

    # 3) Coupon clear partial fail_count > 0 (MUST FAIL!)
    ok, exp, msg = evaluate_yinxing_api_payload(
        200,
        {"ok": True, "ok_count": 2, "fail_count": 1, "total_money": 20},
    )
    assert ok is False and exp is False and "失败 1 张" in msg

    # 4) Issue coupon top-level ok=False (MUST FAIL!)
    ok, exp, msg = evaluate_yinxing_api_payload(
        200,
        {"ok": False, "message": "该会员已达限领上限"},
    )
    assert ok is False and exp is False and "限领" in msg

    # 5) HTTP 400 error
    ok, exp, msg = evaluate_yinxing_api_payload(400, {"detail": "门店服务端离线"})
    assert ok is False and exp is False and "门店服务端离线" in msg

    # 6) HTTP 401 login expired
    ok, exp, msg = evaluate_yinxing_api_payload(401, {"detail": "Unauthorized"})
    assert ok is False and exp is True and "401" in msg


def test_evaluate_yinxing_log_and_toast() -> None:
    ok, msg = evaluate_yinxing_log_and_toast([], ["会员余额不足"])
    assert ok is False and "余额不足" in msg

    ok, msg = evaluate_yinxing_log_and_toast([{"text": "补网费 ❌ 会员[28868482]：会员不存在", "is_err": True}], [])
    assert ok is False and "会员不存在" in msg

    ok, msg = evaluate_yinxing_log_and_toast([{"text": "补网费 ✅ 会员[28868482] [20元]：赠送成功!", "is_err": False}], [])
    assert ok is True and "赠送成功" in msg


def test_click_and_verify_yinxing_submit_end_to_end_mock_playwright() -> None:
    class _FakeResp:
        def __init__(self, url: str, status: int, data: dict) -> None:
            self.url = url
            self.status = status
            self._data = data
            self.request = type("_Req", (), {"method": "POST"})()

        def json(self) -> dict:
            return self._data

    class _FakePlaywrightPage:
        def __init__(self, resp_to_emit: _FakeResp | None, new_log: dict | None, toast: str = "") -> None:
            self._listeners: list = []
            self._resp = resp_to_emit
            self._new_log = new_log
            self._toast = toast
            self._clicked = False

        def on(self, event: str, fn) -> None:
            if event == "response":
                self._listeners.append(fn)

        def remove_listener(self, event: str, fn) -> None:
            if fn in self._listeners:
                self._listeners.remove(fn)

        def locator(self, _sel: str):
            page = self

            class _Loc:
                @property
                def first(self):
                    return self

                def click(self) -> None:
                    page._clicked = True
                    if page._resp is not None:
                        for fn in list(page._listeners):
                            fn(page._resp)

            return _Loc()

        def evaluate(self, js: str):
            if ".ncj-toast.err" in js:
                return [self._toast] if (self._clicked and self._toast) else []
            if ".log-body .log-line" in js:
                base = [{"text": "会员信息查询 ✅ 旧日志", "is_err": False, "is_warn": False}]
                if self._clicked and self._new_log:
                    return [self._new_log, *base]
                return base
            return []

    # Case 1: Verified success (HTTP 200 + SSE ✅ log)
    p_ok = _FakePlaywrightPage(
        _FakeResp("http://8.156.41.136:8445/api/tools/netfee/topup", 200, {"ok": True, "results": [{"uid": "28868482", "ok": True, "msg": "赠送成功!"}]}),
        {"text": "补网费 ✅ 会员[28868482] [20元]：赠送成功!", "is_err": False, "is_warn": False},
    )
    res_ok = _click_and_verify_yinxing_submit(p_ok, "button", timeout_ms=2000)
    assert res_ok["ok"] is True and res_ok["verified"] is True and res_ok["source"] == "http_api+sse_log"

    # Case 2: Backend returned failure inside results -> MUST fail!
    p_fail = _FakePlaywrightPage(
        _FakeResp("http://8.156.41.136:8445/api/tools/netfee/topup", 200, {"ok": True, "results": [{"uid": "28868482", "ok": False, "msg": "会员未在该门店注册"}]}),
        {"text": "补网费 ❌ 会员[28868482]：会员未在该门店注册", "is_err": True, "is_warn": False},
    )
    res_fail = _click_and_verify_yinxing_submit(p_fail, "button", timeout_ms=2000)
    assert res_fail["ok"] is False and "未在该门店注册" in res_fail["message"]

    # Case 3: Silent click with NO HTTP response and NO new log -> MUST fail (no_ack)!
    p_silent = _FakePlaywrightPage(None, None)
    res_silent = _click_and_verify_yinxing_submit(p_silent, "button", timeout_ms=500)
    assert res_silent["ok"] is False and res_silent["source"] == "no_ack"


def test_headers_match_safely_blocks_blank_ocr_and_allows_member_count() -> None:
    assert headers_match_safely("【VIP】【深圳圳天电竞】售后群", "") is False
    assert headers_match_safely("【VIP】【深圳圳天电竞】售后群", "   ") is False
    assert headers_match_safely("【VIP】【深圳圳天电竞】售后群", "【VIP】【深圳圳天电竞】售后群 (56)") is True
    assert headers_match_safely("【VIP】【深圳圳天电竞】售后群", "【VIP】【深圳星美电竞】售后群") is False
