"""Visual fallback engine: mss screen capture, OpenCV red-dot detection, and RapidOCR."""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class OCRLine:
    text: str
    score: float
    box: list[list[float]]  # 4 corner points [[x,y], ...]

    @property
    def center_x(self) -> float:
        return sum(pt[0] for pt in self.box) / max(1, len(self.box))

    @property
    def center_y(self) -> float:
        return sum(pt[1] for pt in self.box) / max(1, len(self.box))

    @property
    def left_x(self) -> float:
        return min(pt[0] for pt in self.box)

    @property
    def right_x(self) -> float:
        return max(pt[0] for pt in self.box)

    @property
    def tilt_ratio(self) -> float:
        """Absolute vertical slope of top edge; diagonal WeCom background watermarks have slope > 0.12."""
        if len(self.box) < 2:
            return 0.0
        dx = abs(float(self.box[1][0]) - float(self.box[0][0]))
        dy = abs(float(self.box[1][1]) - float(self.box[0][1]))
        if dx < 12.0:
            return 0.0
        return dy / dx


@dataclass
class RedDotCandidate:
    x: int  # relative to captured ROI
    y: int
    area: float


class VisualInspector:
    """Wraps mss + OpenCV + RapidOCR with lazy loading so unit tests don't need CV deps."""

    def __init__(self, ocr_config: dict[str, Any] | None = None) -> None:
        self.ocr_config = ocr_config or {}
        self._ocr_engine: Any = None

    def _get_ocr(self) -> Any:
        if self._ocr_engine is None:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            self._ocr_engine = RapidOCR()
        return self._ocr_engine

    @staticmethod
    def capture_window(hwnd: int, width: int, height: int) -> tuple[Any, bytes] | None:
        """Capture a Windows HWND offscreen via PrintWindow (PW_RENDERFULLCONTENT=2).

        Works even when the WeCom window is covered by other windows (zero focus stealing).
        Returns None if PrintWindow is unavailable or produces a blank frame.
        """
        if not hwnd or width <= 0 or height <= 0:
            return None
        try:
            import ctypes
            import ctypes.wintypes as wt
            import numpy as np  # type: ignore
            from PIL import Image  # type: ignore

            # Use private WinDLL instances with explicit 64-bit argtypes/restype so HDC/HBITMAP
            # pointers are never truncated to 32-bit c_int inside multi-threaded servers (Uvicorn).
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

            user32.GetWindowDC.argtypes = [wt.HWND]
            user32.GetWindowDC.restype = wt.HDC
            user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
            user32.ReleaseDC.restype = ctypes.c_int
            user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
            user32.PrintWindow.restype = wt.BOOL

            gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
            gdi32.CreateCompatibleDC.restype = wt.HDC
            gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
            gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
            gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
            gdi32.SelectObject.restype = wt.HGDIOBJ
            gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
            gdi32.DeleteObject.restype = wt.BOOL
            gdi32.DeleteDC.argtypes = [wt.HDC]
            gdi32.DeleteDC.restype = wt.BOOL
            gdi32.GetDIBits.argtypes = [
                wt.HDC,
                wt.HBITMAP,
                wt.UINT,
                wt.UINT,
                ctypes.c_void_p,
                ctypes.c_void_p,
                wt.UINT,
            ]
            gdi32.GetDIBits.restype = ctypes.c_int

            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass

            hwnd_dc = user32.GetWindowDC(hwnd)
            if not hwnd_dc:
                logger.warning("GetWindowDC returned NULL for hwnd=%s (err=%s)", hwnd, ctypes.get_last_error())
                return None
            mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
            bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
            old_obj = gdi32.SelectObject(mem_dc, bmp)
            try:
                ok = user32.PrintWindow(hwnd, mem_dc, 2)
                if not ok:
                    ok = user32.PrintWindow(hwnd, mem_dc, 0)
                if not ok:
                    logger.warning("PrintWindow failed for hwnd=%s (err=%s)", hwnd, ctypes.get_last_error())
                    return None

                class BITMAPINFOHEADER(ctypes.Structure):
                    _fields_ = [
                        ("biSize", wt.DWORD),
                        ("biWidth", wt.LONG),
                        ("biHeight", wt.LONG),
                        ("biPlanes", wt.WORD),
                        ("biBitCount", wt.WORD),
                        ("biCompression", wt.DWORD),
                        ("biSizeImage", wt.DWORD),
                        ("biXPelsPerMeter", wt.LONG),
                        ("biYPelsPerMeter", wt.LONG),
                        ("biClrUsed", wt.DWORD),
                        ("biClrImportant", wt.DWORD),
                    ]

                bmi = BITMAPINFOHEADER()
                bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                bmi.biWidth = width
                bmi.biHeight = -height
                bmi.biPlanes = 1
                bmi.biBitCount = 32
                buf = ctypes.create_string_buffer(width * height * 4)
                rows_copied = gdi32.GetDIBits(mem_dc, bmp, 0, height, buf, ctypes.byref(bmi), 0)
                if rows_copied <= 0:
                    logger.warning("GetDIBits returned %s for hwnd=%s", rows_copied, hwnd)
                    return None
                img = Image.frombuffer("RGB", (width, height), buf, "raw", "BGRX", 0, 1)
                rgb = np.array(img)
                # Guard against blank/black GPU-only window captures
                if float(rgb.std()) < 1.5:
                    logger.warning("PrintWindow produced blank image (std=%.2f) for hwnd=%s", float(rgb.std()), hwnd)
                    return None
                png_buf = io.BytesIO()
                img.save(png_buf, format="PNG")
                bgr = rgb[:, :, ::-1].copy()
                return bgr, png_buf.getvalue()
            finally:
                if old_obj:
                    gdi32.SelectObject(mem_dc, old_obj)
                if bmp:
                    gdi32.DeleteObject(bmp)
                if mem_dc:
                    gdi32.DeleteDC(mem_dc)
                user32.ReleaseDC(hwnd, hwnd_dc)
        except Exception as exc:
            logger.warning("PrintWindow capture failed for hwnd=%s: %s", hwnd, exc)
            return None

    @staticmethod
    def crop_bgr(bgr_image: Any, norm: list[float]) -> tuple[Any, bytes]:
        """Crop a normalized [x1, y1, x2, y2] ROI from a BGR window array and return (crop_bgr, png_bytes)."""
        from PIL import Image  # type: ignore

        h, w = bgr_image.shape[:2]
        x1 = max(0, min(w - 1, int(w * norm[0])))
        y1 = max(0, min(h - 1, int(h * norm[1])))
        x2 = max(x1 + 1, min(w, int(w * norm[2])))
        y2 = max(y1 + 1, min(h, int(h * norm[3])))
        crop = bgr_image[y1:y2, x1:x2].copy()
        rgb = crop[:, :, ::-1]
        img = Image.fromarray(rgb)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return crop, buf.getvalue()

    @staticmethod
    def capture_region(left: int, top: int, right: int, bottom: int) -> tuple[Any, bytes]:
        """Capture screen region as BGR numpy array and PNG bytes."""
        import mss  # type: ignore
        import numpy as np  # type: ignore
        from PIL import Image  # type: ignore

        width = max(1, right - left)
        height = max(1, bottom - top)
        with mss.mss() as sct:
            shot = sct.grab({"left": left, "top": top, "width": width, "height": height})
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            rgb = np.array(img)
            bgr = rgb[:, :, ::-1].copy()
            return bgr, buf.getvalue()

    def detect_red_dots(self, bgr_image: Any) -> list[RedDotCandidate]:
        """Locate unread red badge contours in the session-list ROI."""
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        hsv = cv2.cvtColor(bgr_image, cv2.COLOR_BGR2HSV)
        ranges = self.ocr_config.get(
            "red_dot_hsv_ranges",
            [
                {"lower": [0, 120, 120], "upper": [10, 255, 255]},
                {"lower": [170, 120, 120], "upper": [180, 255, 255]},
            ],
        )
        mask = None
        for r in ranges:
            part = cv2.inRange(hsv, np.array(r["lower"], dtype=np.uint8), np.array(r["upper"], dtype=np.uint8))
            mask = part if mask is None else cv2.bitwise_or(mask, part)

        if mask is None:
            return []

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        min_area = float(self.ocr_config.get("min_red_dot_area_px", 16))
        max_area = float(self.ocr_config.get("max_red_dot_area_px", 800))

        dots: list[RedDotCandidate] = []
        for cnt in contours:
            area = float(cv2.contourArea(cnt))
            if not (min_area <= area <= max_area):
                continue
            x, y, w, h = cv2.boundingRect(cnt)
            aspect = w / max(1, h)
            if 0.5 <= aspect <= 2.2:
                dots.append(RedDotCandidate(x=x + w // 2, y=y + h // 2, area=area))

        dots.sort(key=lambda d: d.y)
        return dots

    def read_text_lines(self, bgr_image: Any, min_score: float = 0.55) -> list[OCRLine]:
        """Run RapidOCR on a BGR image and return sorted text lines.

        Automatically pads short header strips (height < 100px) so RapidOCR's detector
        never drops text when the WeCom window is resized shorter (e.g. 775px height).
        """
        import cv2  # type: ignore

        ocr = self._get_ocr()
        pad = 24 if getattr(bgr_image, "shape", (999,))[0] < 100 else 0
        img_in = (
            cv2.copyMakeBorder(bgr_image, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=(255, 255, 255))
            if pad > 0
            else bgr_image
        )
        result, _ = ocr(img_in)
        if not result:
            return []
        lines: list[OCRLine] = []
        for item in result:
            raw_box, text, score = item[0], str(item[1]).strip(), float(item[2])
            if text and score >= min_score:
                box = [[float(pt[0]) - pad, float(pt[1]) - pad] for pt in raw_box] if pad > 0 else raw_box
                lines.append(OCRLine(text=text, score=score, box=box))
        lines.sort(key=lambda ln: (ln.center_y, ln.left_x))
        return lines
