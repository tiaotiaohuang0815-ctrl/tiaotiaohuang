"""Verify OpenCV red-dot unread badge detection on a synthetic session-list image."""

from __future__ import annotations

import cv2
import numpy as np

from src.listener.ocr import VisualInspector


def test_opencv_red_dot_detector_finds_unread_badges() -> None:
    # Synthetic dark/light session list canvas (width=250, height=500)
    canvas = np.full((500, 250, 3), 245, dtype=np.uint8)
    # Draw two WeCom-like unread red badges (BGR red = (40, 40, 235))
    cv2.circle(canvas, (52, 90), 8, (40, 40, 235), -1)
    cv2.circle(canvas, (52, 240), 9, (35, 35, 240), -1)

    inspector = VisualInspector()
    dots = inspector.detect_red_dots(canvas)
    assert len(dots) == 2
    assert abs(dots[0].y - 90) <= 2
    assert abs(dots[1].y - 240) <= 2
