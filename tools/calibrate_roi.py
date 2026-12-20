"""ROI calibration helper: captures WeCom offscreen via PrintWindow (no focus theft)
and draws configured visual_roi boxes + detected red dots so you can verify config/uia_selectors.yaml.

Usage:
    python tools/calibrate_roi.py
"""

from __future__ import annotations

import ctypes
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import load_settings
from src.listener.wecom_uia import WeComListener
from src.storage.db import StateStore


def render_calibration_image(
    project_root: Path = PROJECT_ROOT,
    out_path: Path | None = None,
) -> dict[str, object]:
    """Capture unobstructed WeCom window via PrintWindow, annotate 4 ROIs + red dots, and save PNG."""
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

    import cv2  # type: ignore

    settings = load_settings(project_root)
    store = StateStore(project_root / settings.app.db_path)
    listener = WeComListener(settings, store)
    try:
        found = listener.find_window(activate=False)
        if not found:
            return {"ok": False, "reason": "未找到企业微信窗口，请确认企业微信已打开且未最小化。"}

        _, rect = found
        bgr = listener.capture_window_bgr(rect, prefer_print_window=True)

        list_norm = listener.get_roi_norm(rect, "session_list")
        header_norm = listener.get_roi_norm(rect, "chat_header")
        msg_norm = listener.get_roi_norm(rect, "message_area")
        list_bgr, _ = listener.inspector.crop_bgr(bgr, list_norm)
        red_dots = listener.inspector.detect_red_dots(list_bgr)
        header_ocr = listener.read_chat_header(rect, window_bgr=bgr)

        annotated = bgr.copy()
        colors = {
            "session_list": ((0, 200, 0), list_norm),
            "chat_header": ((255, 140, 0), header_norm),
            "message_area": ((210, 0, 160), msg_norm),
        }
        for name, (color, norm) in colors.items():
            x1 = int(rect.width * norm[0])
            y1 = int(rect.height * norm[1])
            x2 = int(rect.width * norm[2])
            y2 = int(rect.height * norm[3])
            cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 2)
            cv2.putText(annotated, name, (x1 + 6, max(22, y1 + 22)), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)

        # Highlight detected unread red dots inside session_list
        sl_x = int(rect.width * list_norm[0])
        sl_y = int(rect.height * list_norm[1])
        for d in red_dots:
            cv2.circle(annotated, (sl_x + d.x, sl_y + d.y), 11, (0, 255, 255), 2)

        pt = listener.get_input_point_norm(rect)
        px, py = int(rect.width * pt[0]), int(rect.height * pt[1])
        cv2.circle(annotated, (px, py), 10, (0, 0, 255), 3)
        cv2.putText(annotated, "input_box_point", (px + 12, py), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2)

        out_dir = project_root / "logs" / "calibration"
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_path or (out_dir / f"roi_preview_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")
        cv2.imwrite(str(target), annotated)
        return {
            "ok": True,
            "path": str(target),
            "window_rect": {
                "left": rect.left,
                "top": rect.top,
                "width": rect.width,
                "height": rect.height,
            },
            "red_dot_count": len(red_dots),
            "header_ocr": header_ocr,
        }
    finally:
        store.close()


def main() -> int:
    res = render_calibration_image()
    if not res.get("ok"):
        print(res.get("reason", "校准失败"))
        return 1
    rect = res["window_rect"]
    print(f"窗口坐标: left={rect['left']}, top={rect['top']}, width={rect['width']}, height={rect['height']}")
    print(f"当前顶部群名 OCR: {res['header_ocr']} | 检测到未读红点: {res['red_dot_count']} 个")
    print(f"已生成 ROI 校准预览图: {res['path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
