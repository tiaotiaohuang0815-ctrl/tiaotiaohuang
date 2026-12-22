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

    def detect_red_dots(
        self,
        bgr_image: Any,
        *,
        avatar_strip_x: tuple[int, int] | None = None,
    ) -> list[RedDotCandidate]:
        """Locate genuine WeCom unread red badges on avatar top-right corners (rejecting avatar interiors).

        WeCom 5.x unread badges have a distinct coral-red fill (#FC5A4E / HSV≈[2,176,252]),
        smooth circular/pill outer silhouette (solidity >= 0.78), and sit exclusively at the
        top-right edge of the avatar column rather than inside avatar photos or message text.
        """
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        if bgr_image is None or getattr(bgr_image, "size", 0) == 0:
            return []

        h_img, w_img = int(bgr_image.shape[0]), int(bgr_image.shape[1])
        hsv = cv2.cvtColor(bgr_image, cv2.COLOR_BGR2HSV)
        ranges = self.ocr_config.get(
            "red_dot_hsv_ranges",
            [
                {"lower": [0, 145, 200], "upper": [8, 255, 255]},
                {"lower": [172, 145, 200], "upper": [180, 255, 255]},
            ],
        )
        mask = None
        for r in ranges:
            part = cv2.inRange(hsv, np.array(r["lower"], dtype=np.uint8), np.array(r["upper"], dtype=np.uint8))
            mask = part if mask is None else cv2.bitwise_or(mask, part)

        if mask is None:
            return []

        # Enforce WeCom coral-red RGB purity (R >= 210 and R - max(G,B) >= 95) to reject muddy brick/tan avatar pixels
        b_ch = bgr_image[:, :, 0].astype(np.int16)
        g_ch = bgr_image[:, :, 1].astype(np.int16)
        r_ch = bgr_image[:, :, 2].astype(np.int16)
        rgb_red = ((r_ch >= 210) & ((r_ch - np.maximum(g_ch, b_ch)) >= 95)).astype(np.uint8) * 255
        mask = cv2.bitwise_and(mask, rgb_red)

        # Restrict horizontal search band to the avatar top-right badge strip on real session_list crops
        if avatar_strip_x is not None:
            x_lo, x_hi = max(0, int(avatar_strip_x[0])), min(w_img, int(avatar_strip_x[1]))
        elif w_img >= 180:
            x_lo = int(self.ocr_config.get("red_dot_x_min_px", 38))
            x_hi = min(w_img, int(self.ocr_config.get("red_dot_x_max_px", 76)))
        else:
            x_lo, x_hi = 0, w_img

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        min_area = float(self.ocr_config.get("min_red_dot_area_px", 48))
        max_area = float(self.ocr_config.get("max_red_dot_area_px", 800))

        dots: list[RedDotCandidate] = []
        for cnt in contours:
            area = float(cv2.contourArea(cnt))
            if not (min_area <= area <= max_area):
                continue
            x, y, w, h = cv2.boundingRect(cnt)
            if w < 8 or h < 8 or w > 48 or h > 30:
                continue
            cx = x + w // 2
            cy = y + h // 2
            if not (x_lo <= cx <= x_hi):
                continue
            aspect = w / max(1, h)
            if not (0.72 <= aspect <= 2.35):
                continue
            # Smooth circular/pill silhouette check: rejects jagged avatar fragments & logos
            hull = cv2.convexHull(cnt)
            hull_area = float(cv2.contourArea(hull))
            if hull_area <= 0 or (area / hull_area) < 0.76:
                continue
            # Interior extent & purity check:
            # - Scale-invariant filled extent (cnt_pixels / bbox): circles≈0.67..0.78, pills≈0.80+, triangles≈0.50
            # - Pixels inside contour must be coral-red or white badge digits (rejects dark/multi-color avatar logos)
            roi_mask = np.zeros((h, w), dtype=np.uint8)
            cv2.drawContours(roi_mask, [cnt - [x, y]], -1, 255, thickness=-1)
            cnt_pixels = int(np.count_nonzero(roi_mask))
            if cnt_pixels <= 0 or (cnt_pixels / float(max(1, w * h))) < 0.62:
                continue
            sub_red = mask[y : y + h, x : x + w]
            sub_bgr = bgr_image[y : y + h, x : x + w]
            white_digit = (
                (sub_bgr[:, :, 0] >= 180) & (sub_bgr[:, :, 1] >= 180) & (sub_bgr[:, :, 2] >= 180)
            )
            good_px = int(np.count_nonzero(((sub_red > 0) | white_digit) & (roi_mask > 0)))
            if (good_px / cnt_pixels) < 0.78:
                continue
            dots.append(RedDotCandidate(x=cx, y=cy, area=area))

        dots.sort(key=lambda d: d.y)
        return dots

    def read_text_lines(
        self,
        bgr_image: Any,
        min_score: float = 0.55,
        *,
        crop_left_px: int = 0,
    ) -> list[OCRLine]:
        """Run RapidOCR on a BGR image and return sorted text lines.

        Automatically pads short header strips (height < 100px) so RapidOCR's detector
        never drops text when the WeCom window is resized shorter (e.g. 775px height).
        When ``crop_left_px > 0``, excludes the left avatar column from OCR while shifting
        returned bounding boxes back into the original image coordinate frame.
        """
        import cv2  # type: ignore

        ocr = self._get_ocr()
        x_off = 0
        work = bgr_image
        if crop_left_px > 0 and getattr(bgr_image, "shape", (0, 0))[1] > crop_left_px + 60:
            x_off = int(crop_left_px)
            work = bgr_image[:, x_off:]

        pad = 24 if getattr(work, "shape", (999,))[0] < 100 else 0
        img_in = (
            cv2.copyMakeBorder(work, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=(255, 255, 255))
            if pad > 0
            else work
        )
        result, _ = ocr(img_in)
        if not result:
            return []
        lines: list[OCRLine] = []
        for item in result:
            raw_box, text, score = item[0], str(item[1]).strip(), float(item[2])
            if text and score >= min_score:
                box = [[float(pt[0]) - pad + x_off, float(pt[1]) - pad] for pt in raw_box]
                lines.append(OCRLine(text=text, score=score, box=box))
        lines.sort(key=lambda ln: (ln.center_y, ln.left_x))
        return lines
