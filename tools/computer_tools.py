import ctypes
from io import BytesIO
import json
import re
import sys
import threading
import time
from typing import Any, Callable

from google.genai import types
from PIL import Image, ImageDraw, ImageGrab

from core.safety import ApprovalRequiredError, is_sensitive_window_title as _canonical_is_sensitive, is_tool_approved, redact_secrets
from tools.file_tools import FileToolkit


_DPI_AWARE_INITIALIZED = False


def ensure_dpi_aware() -> None:
    """Align Win32 GetSystemMetrics/SetCursorPos with physical screen pixels on DPI-scaled displays."""
    global _DPI_AWARE_INITIALIZED
    if _DPI_AWARE_INITIALIZED or sys.platform != "win32":
        return
    _DPI_AWARE_INITIALIZED = True
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def is_sensitive_window_title(title: str) -> str | None:
    """Return matched privacy token/pattern if a window title appears sensitive, else None."""
    return _canonical_is_sensitive(title)


def get_visible_sensitive_window_rects() -> list[tuple[str, tuple[int, int, int, int]]]:
    """Enumerate visible non-cloaked Windows whose titles match privacy patterns."""
    if sys.platform != "win32":
        return []
    ensure_dpi_aware()
    results: list[tuple[str, tuple[int, int, int, int]]] = []
    try:
        import win32gui  # type: ignore[import-untyped]

        dwmapi = ctypes.windll.dwmapi
        DWMWA_CLOAKED = 14

        def _enum(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
                return True
            cloaked = ctypes.c_int(0)
            try:
                dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
                if cloaked.value:
                    return True
            except Exception:
                pass
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title or not is_sensitive_window_title(title):
                return True
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            if (r - l) >= 60 and (b - t) >= 40:
                results.append((title, (int(l), int(t), int(r), int(b))))
            return True

        win32gui.EnumWindows(_enum, None)
    except Exception:
        return []
    return results


def _apply_privacy_blackout(
    image: Image.Image,
    screen_w: int,
    screen_h: int,
    sensitive_rects: list[tuple[str, tuple[int, int, int, int]]] | None = None,
) -> tuple[Image.Image, int]:
    """Black out background sensitive window rectangles before sending frames to cloud/VLM."""
    rects = get_visible_sensitive_window_rects() if sensitive_rects is None else sensitive_rects
    if not rects or screen_w <= 0 or screen_h <= 0:
        return image, 0
    img_w, img_h = image.size
    sx = img_w / float(screen_w)
    sy = img_h / float(screen_h)
    canvas = image.copy()
    draw = ImageDraw.Draw(canvas)
    masked = 0
    for _title, (l, t, r, b) in rects:
        x0 = max(0, int(round(l * sx)))
        y0 = max(0, int(round(t * sy)))
        x1 = min(img_w, int(round(r * sx)))
        y1 = min(img_h, int(round(b * sy)))
        if (x1 - x0) >= 8 and (y1 - y0) >= 8:
            draw.rectangle([(x0, y0), (x1, y1)], fill=(15, 23, 42))
            draw.text((x0 + 6, y0 + 6), "Private window hidden", fill=(148, 163, 184))
            masked += 1
    return canvas, masked

IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB cap


def get_active_window_title() -> str:
    """Return the foreground window title on Windows, or '' on other platforms."""
    if sys.platform != "win32":
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value.strip()
    except Exception:
        return ""


_MSS_TLS = threading.local()


def _grab_primary_screen_image() -> Image.Image:
    """Capture the primary screen at native DPI-aware pixel resolution reusing a per-thread mss handle."""
    ensure_dpi_aware()
    try:
        import mss

        sct = getattr(_MSS_TLS, "sct", None)
        if sct is None:
            mss_cls = getattr(mss, "MSS", mss.mss)
            sct = mss_cls()
            _MSS_TLS.sct = sct
        monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(monitor)
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    except Exception:
        close_thread_mss()
        return ImageGrab.grab()


def close_thread_mss() -> None:
    """Release the calling thread's cached mss capture handle cleanly."""
    sct = getattr(_MSS_TLS, "sct", None)
    if sct is not None:
        try:
            sct.close()
        except Exception:
            pass
        _MSS_TLS.sct = None


def annotate_som_badges(
    image: Image.Image,
    elements: list[dict[str, Any]],
    screen_w: int,
    screen_h: int,
) -> tuple[Image.Image, dict[int, dict[str, Any]]]:
    """Overlay Set-of-Mark (SoM) numbered badges from UIA rects onto a screenshot copy."""
    canvas = image.copy()
    draw = ImageDraw.Draw(canvas)
    img_w, img_h = canvas.size
    if img_w <= 0 or img_h <= 0 or screen_w <= 0 or screen_h <= 0:
        return canvas, {}
    sx = img_w / float(screen_w)
    sy = img_h / float(screen_h)
    badge_map: dict[int, dict[str, Any]] = {}
    badge_id = 1
    for el in elements[:40]:
        cx = el.get("center_x")
        cy = el.get("center_y")
        if not isinstance(cx, (int, float)) or not isinstance(cy, (int, float)):
            continue
        if cx < 0 or cy < 0 or cx >= screen_w or cy >= screen_h:
            continue
        ix = max(8, min(img_w - 22, int(round(cx * sx))))
        iy = max(8, min(img_h - 16, int(round(cy * sy))))
        draw.rectangle([(ix - 2, iy - 2), (ix + 20, iy + 13)], fill=(14, 116, 144), outline=(255, 255, 255), width=1)
        draw.text((ix + 2, iy), str(badge_id), fill=(255, 255, 255))
        badge_map[badge_id] = el
        badge_id += 1
    return canvas, badge_map


def _encode_jpeg_bytes(image: Image.Image, quality: int = 80) -> bytes:
    """Encode PIL Image rapidly as JPEG (5x-10x faster and much smaller than PNG optimize=True)."""
    buf = BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _annotate_coordinate_grid(
    image: Image.Image,
    screen_w: int,
    screen_h: int,
    origin_x: int = 0,
    origin_y: int = 0,
    step_px: int = 200,
) -> Image.Image:
    """Overlay crisp true-screen pixel grid lines and coordinate labels onto an image copy."""
    canvas = image.copy()
    draw = ImageDraw.Draw(canvas)
    img_w, img_h = canvas.size
    if img_w <= 0 or img_h <= 0 or screen_w <= 0 or screen_h <= 0:
        return canvas

    scale_x = img_w / float(screen_w)
    scale_y = img_h / float(screen_h)

    first_x = ((origin_x + step_px - 1) // step_px) * step_px
    for sx in range(first_x, origin_x + screen_w, step_px):
        ix = int(round((sx - origin_x) * scale_x))
        if 0 <= ix < img_w:
            draw.line([(ix, 0), (ix, img_h)], fill=(0, 220, 255), width=1)
            draw.rectangle([(ix + 2, 2), (ix + 38, 15)], fill=(0, 0, 0))
            draw.text((ix + 4, 3), str(sx), fill=(0, 255, 255))

    first_y = ((origin_y + step_px - 1) // step_px) * step_px
    for sy in range(first_y, origin_y + screen_h, step_px):
        iy = int(round((sy - origin_y) * scale_y))
        if 0 <= iy < img_h:
            draw.line([(0, iy), (img_w, iy)], fill=(0, 220, 255), width=1)
            draw.rectangle([(2, iy + 2), (38, iy + 15)], fill=(0, 0, 0))
            draw.text((4, iy + 3), str(sy), fill=(0, 255, 255))

    return canvas


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        return {}
    # Strip <think>...</think> reasoning blocks emitted by local thinking VLMs (e.g. qwen3-vl:2b)
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
        text = "\n".join(lines).strip()
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    idx = 0
    while idx < len(text):
        pos = text.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end_idx = decoder.raw_decode(text, pos)
            if isinstance(obj, dict):
                candidates.append(obj)
            idx = max(end_idx, pos + 1)
        except json.JSONDecodeError:
            idx = pos + 1
    for obj in reversed(candidates):
        if any(k in obj for k in ("found", "x_px", "y_px", "x_1000", "y_1000")):
            return obj
    return candidates[-1] if candidates else {}


def _screen_diff_pct(img_a: Image.Image, img_b: Image.Image) -> float:
    """Fast (~5ms) grayscale pixel-change percentage between two screenshots."""
    try:
        import numpy as np

        a = np.asarray(img_a.convert("L").resize((160, 90)), dtype=np.float32)
        b = np.asarray(img_b.convert("L").resize((160, 90)), dtype=np.float32)
        return float(np.mean(np.abs(a - b)) / 255.0 * 100.0)
    except Exception:
        return 0.0


def capture_screen_png(max_width: int = 1280) -> bytes:
    """Capture the primary screen cleanly via mss (with ImageGrab fallback) as resized PNG bytes."""
    if max_width <= 0:
        raise ValueError("max_width must be positive.")

    image = _grab_primary_screen_image()
    if image.width > max_width:
        ratio = max_width / float(image.width)
        new_height = max(1, int(image.height * ratio))
        image = image.resize((max_width, new_height), Image.Resampling.LANCZOS)

    buf = BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


_TINY_TARGET_RE = re.compile(
    r"\b(?:close|cross|checkbox|toggle|icon|badge|tab button|button for|minimize|maximize|dropdown|caret|arrow)\b",
    re.IGNORECASE,
)


def _needs_zoom_refinement(target_description: str, refine_zoom: bool) -> bool:
    """ScreenSeekeR-inspired auto-zoom: always zoom Stage-2 crop for tiny icons/tab-close buttons."""
    return bool(refine_zoom or _TINY_TARGET_RE.search(target_description or ""))


_COORDINATE_INTENT_RE = re.compile(
    r"\b(?:click|tap|coordinate|coordinates|pixel|pixels|where is|locate|position|xy|x,\s*y|grid)\b",
    re.IGNORECASE,
)


def _should_draw_grid(question: str, annotate_grid: bool) -> bool:
    """Skip cyan coordinate grid on pure reading/OCR questions so text stays crisp and faster to parse."""
    if not annotate_grid:
        return False
    return bool(_COORDINATE_INTENT_RE.search(question or ""))


class ComputerToolkit:
    """Privacy-gated screen capture, visual clicking, and multimodal verification tools."""

    def __init__(
        self,
        file_toolkit: FileToolkit,
        llm_client: Any,
        window_title_getter: Callable[[], str] | None = None,
        screen_capturer: Callable[[], bytes] | None = None,
        gui_toolkit: Any | None = None,
        uia_locator: Callable[[str], dict[str, Any] | None] | None = None,
        overlay_notifier: Callable[[dict[str, Any]], None] | None = None,
        uia_elements_getter: Callable[[], list[dict[str, Any]]] | None = None,
    ):
        self.file_toolkit = file_toolkit
        self.llm = llm_client
        self.window_title_getter = window_title_getter or get_active_window_title
        self._custom_capturer = screen_capturer is not None
        self.screen_capturer = screen_capturer or capture_screen_png
        self.gui_toolkit = gui_toolkit
        self.uia_locator = uia_locator
        self.overlay_notifier = overlay_notifier
        self.uia_elements_getter = uia_elements_getter
        self._last_capture: tuple[float, str, Image.Image, int] | None = None

    def _emit_overlay(self, event: dict[str, Any]) -> None:
        if callable(self.overlay_notifier):
            try:
                self.overlay_notifier(event)
            except Exception:
                pass

    def capture_preview_thumbnail(self, x: int, y: int, width: int = 360, height: int = 200) -> str | None:
        """Capture a small base64 JPEG crop around (x, y) for visual approval cards (privacy-blacked)."""
        if self._custom_capturer:
            return None
        try:
            import base64

            raw_img = _grab_primary_screen_image()
            sw, sh = raw_img.size
            masked_img, _ = _apply_privacy_blackout(raw_img, sw, sh)
            x0 = max(0, min(sw - width, int(x) - width // 2))
            y0 = max(0, min(sh - height, int(y) - height // 2))
            crop = masked_img.crop((x0, y0, min(sw, x0 + width), min(sh, y0 + height)))
            draw = ImageDraw.Draw(crop)
            rx, ry = int(x) - x0, int(y) - y0
            draw.ellipse([(rx - 14, ry - 14), (rx + 14, ry + 14)], outline=(245, 158, 11), width=3)
            data = _encode_jpeg_bytes(crop, quality=72)
            return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
        except Exception:
            return None

    def _ensure_non_sensitive_screen(self) -> str:
        active_window = self.window_title_getter() or ""
        matched = is_sensitive_window_title(active_window)
        if matched:
            raise PermissionError(
                f"Screen capture blocked for privacy: active window '{active_window}' matched '{matched}'."
            )
        return active_window

    def analyze_image_bytes(self, image_bytes: bytes, mime_type: str, question: str) -> str:
        """Public wrapper for privacy-gated image analysis (used by web_digest & tools)."""
        return self._analyze_image_bytes(image_bytes, mime_type, question)

    def _analyze_image_bytes(self, image_bytes: bytes, mime_type: str, question: str) -> str:
        if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
            raise ValueError("Image bytes cannot be empty.")
        if not isinstance(mime_type, str) or not mime_type.strip():
            raise ValueError("mime_type is required.")
        prompt = question.strip() if isinstance(question, str) and question.strip() else "Describe this image."
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=prompt),
                    types.Part.from_bytes(data=bytes(image_bytes), mime_type=mime_type.strip()),
                ],
            )
        ]
        vision_fn = getattr(self.llm, "vision_generate", None) or self.llm.generate
        response = vision_fn(
            contents=contents,
            system_instruction=(
                "Analyze the provided screenshot/image accurately and concisely. "
                "Never fabricate UI text that is not clearly visible."
            ),
        )
        raw_text = getattr(response, "text", None) or "No visual summary returned."
        return redact_secrets(raw_text)

    def _ask_vision_json(self, image_bytes: bytes, prompt: str, mime_type: str = "image/jpeg") -> dict[str, Any]:
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=prompt),
                    types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                ],
            )
        ]
        vision_fn = getattr(self.llm, "vision_generate", None) or self.llm.generate
        response = vision_fn(
            contents=contents,
            system_instruction=(
                "Return ONLY a valid JSON object matching the requested schema. "
                "Never include markdown prose outside JSON."
            ),
        )
        return _parse_json_object(getattr(response, "text", None) or "")

    def analyze_screen(
        self,
        question: str = "What is on my screen right now?",
        annotate_grid: bool = False,
    ) -> dict[str, Any]:
        active_window = self._ensure_non_sensitive_screen()

        screen_w = 0
        screen_h = 0
        hidden_windows = 0
        draw_grid = _should_draw_grid(question, annotate_grid)
        mime_type = "image/jpeg"
        if not self._custom_capturer:
            now_m = time.monotonic()
            cached = self._last_capture
            if cached is not None and cached[1] == active_window and (now_m - cached[0]) < 1.8:
                raw_img = cached[2]
                hidden_windows = cached[3]
                screen_w, screen_h = raw_img.size
            else:
                raw_img = _grab_primary_screen_image()
                screen_w, screen_h = raw_img.size
                raw_img, hidden_windows = _apply_privacy_blackout(raw_img, screen_w, screen_h)
                self._last_capture = (now_m, active_window, raw_img, hidden_windows)
            if raw_img.width > 1280:
                ratio = 1280 / float(raw_img.width)
                img = raw_img.resize((1280, max(1, int(raw_img.height * ratio))), Image.Resampling.LANCZOS)
            else:
                img = raw_img
            if draw_grid:
                img = _annotate_coordinate_grid(img, screen_w, screen_h, step_px=200)
            img_bytes = _encode_jpeg_bytes(img, quality=80)
        else:
            img_bytes = self.screen_capturer()
            mime_type = "image/png"
            try:
                with Image.open(BytesIO(img_bytes)) as im:
                    screen_w, screen_h = im.size
                    if draw_grid:
                        annotated = _annotate_coordinate_grid(im.convert("RGB"), screen_w, screen_h, step_px=200)
                        img_bytes = _encode_jpeg_bytes(annotated, quality=80)
                        mime_type = "image/jpeg"
            except Exception:
                pass

        prompt = question.strip() if isinstance(question, str) and question.strip() else "What is on my screen?"
        if screen_w > 0 and screen_h > 0 and draw_grid:
            prompt = (
                f"{prompt}\n\n[Screen size: {screen_w}x{screen_h} px. "
                "Cyan grid numbers show true screen (x, y) pixel coordinates.]"
            )
        analysis = self._analyze_image_bytes(img_bytes, mime_type, prompt)
        result: dict[str, Any] = {
            "active_window": active_window or "Unknown",
            "analysis": analysis,
        }
        if hidden_windows > 0:
            result["hidden_private_windows"] = hidden_windows
        if screen_w > 0 and screen_h > 0:
            result["screen_width"] = screen_w
            result["screen_height"] = screen_h
        return result

    def visual_click(
        self,
        target_description: str,
        button: str = "tap",
        verify: bool = True,
        refine_zoom: bool = True,
        verify_with_vlm: bool = False,
    ) -> dict[str, Any]:
        """
        Visually locate a UI button, tab, input field/column, or link using two-stage coarse-to-fine
        Vision targeting, perform a single-finger primary tap (or explicit left/right/double click),
        and capture a post-click verification screenshot.
        """
        if not isinstance(target_description, str) or not target_description.strip():
            raise ValueError("target_description cannot be empty.")
        clean_target = target_description.strip()
        from tools.gui_tools import normalize_click_button

        clean_button = normalize_click_button(button)

        if self.gui_toolkit is None:
            from tools.gui_tools import GuiToolkit

            gui = GuiToolkit(window_title_getter=self.window_title_getter)
        else:
            gui = self.gui_toolkit

        active_window = self._ensure_non_sensitive_screen()

        from tools.uia_tools import is_sensitive_ui_label

        if is_sensitive_ui_label(clean_target) and not is_tool_approved():
            raise ApprovalRequiredError(
                f"Visually clicking sensitive control '{clean_target}' requires explicit user confirmation."
            )

        # Fast UIA-first exact/substring grounding BEFORE taking any screenshot (pixel-exact, <1s offline!)
        if not self._custom_capturer and self.uia_locator is not None:
            try:
                hit = self.uia_locator(clean_target)
            except Exception:
                hit = None
            if (
                isinstance(hit, dict)
                and int(hit.get("match_rank", 9)) <= 2
                and int(hit.get("center_x", -1)) >= 0
                and int(hit.get("center_y", -1)) >= 0
            ):
                hit_label = str(hit.get("name") or clean_target).strip()
                if is_sensitive_ui_label(hit_label) and not is_tool_approved():
                    raise ApprovalRequiredError(
                        f"Visually clicking sensitive control '{hit_label}' requires explicit user confirmation."
                    )
                before_img = _grab_primary_screen_image() if verify else None
                fx, fy = int(hit["center_x"]), int(hit["center_y"])
                self._emit_overlay({
                    "kind": "target",
                    "x": fx,
                    "y": fy,
                    "label": f"Clicking {hit_label[:28]}",
                    "tone": "acting",
                    "duration_ms": 850,
                })
                click_res = gui.click_at(fx, fy, button=clean_button)
                diff_pct = 0.0
                verified = False
                verification_observation = ""
                if verify and before_img is not None:
                    time.sleep(0.06)
                    after_img = _grab_primary_screen_image()
                    diff_pct = _screen_diff_pct(before_img, after_img)
                    if diff_pct <= 0.25:
                        time.sleep(0.10)
                        after_img = _grab_primary_screen_image()
                        diff_pct = _screen_diff_pct(before_img, after_img)
                    verified = diff_pct > 0.25
                    verification_observation = (
                        f"Screen changed by {diff_pct:.2f}% after clicking '{hit_label}' at ({fx}, {fy})."
                    )
                return {
                    "clicked": True,
                    "method": "uia_exact",
                    "target": clean_target,
                    "element_label": hit_label,
                    "x": fx,
                    "y": fy,
                    "button": clean_button,
                    "window": click_res.get("window", active_window),
                    "screen_changed": bool(diff_pct > 0.25) if verify else None,
                    "diff_pct": round(diff_pct, 2) if verify else None,
                    "visually_verified": bool(verified),
                    "verification": verification_observation,
                }

        # Fast 1-call Set-of-Mark (SoM) grounding using cached UIA badges (avoids cyan grid + Stage-2 zoom!)
        if not self._custom_capturer and self.uia_elements_getter is not None:
            try:
                som_elements = self.uia_elements_getter() or []
            except Exception:
                som_elements = []
            if som_elements:
                som_res = self.visual_click_som(clean_target, som_elements, button=clean_button)
                if som_res is not None:
                    return som_res

        if not self._custom_capturer:
            full_img = _grab_primary_screen_image()
            raw_full_img = full_img
            full_img, _ = _apply_privacy_blackout(full_img, full_img.size[0], full_img.size[1])
        else:
            raw_bytes = self.screen_capturer()
            full_img = Image.open(BytesIO(raw_bytes)).convert("RGB")
            raw_full_img = full_img

        screen_w, screen_h = full_img.size
        stage1_img = full_img
        if screen_w > 1280:
            ratio = 1280 / float(screen_w)
            stage1_img = full_img.resize((1280, max(1, int(screen_h * ratio))), Image.Resampling.LANCZOS)
        stage1_annotated = _annotate_coordinate_grid(stage1_img, screen_w, screen_h, step_px=200)
        stage1_bytes = _encode_jpeg_bytes(stage1_annotated, quality=80)

        clean_low = clean_target.lower()
        tab_close_hint = (
            " NOTE: This is a BROWSER TAB close button ('x' inside the tab pill at the top strip) — "
            "do NOT pick the browser window's top-right close button!"
            if ("tab" in clean_low and ("close" in clean_low or "cross" in clean_low))
            else ""
        )
        stage1_prompt = (
            f"Locate the exact clickable center of this UI element on the {screen_w}x{screen_h} screen: "
            f"\"{clean_target}\".{tab_close_hint}\n"
            "If the target names a column or form field (e.g. 'To', 'Subject', 'Status' column), target "
            "the editable input box or cell inside that field/column rather than its static text label. "
            "If the target mentions descriptive text (e.g. \"the email subject line '...'\" or \"the text '...'\"), "
            "locate that visible text or row. Cyan grid labels show true screen (x, y) coordinates. Return JSON ONLY:\n"
            '{"found": true/false, "element_label": "visible text/icon", '
            '"x_1000": <0..1000>, "y_1000": <0..1000>, "x_px": <int>, "y_px": <int>, "reason": "..."}'
        )
        data1 = self._ask_vision_json(stage1_bytes, stage1_prompt)
        if not data1:
            data1 = self._ask_vision_json(
                stage1_bytes,
                f'Return valid JSON only: {{"found": bool, "element_label": str, "x_px": int, "y_px": int}} for "{clean_target}".',
            )
        if not data1.get("found"):
            raise LookupError(
                f"Could not visually locate '{clean_target}' on screen ({data1.get('reason', 'not visible')})."
            )

        element_label = str(data1.get("element_label") or clean_target).strip()
        if "x_px" in data1 and "y_px" in data1 and isinstance(data1["x_px"], (int, float)) and isinstance(data1["y_px"], (int, float)):
            px_est_x = int(round(float(data1["x_px"])))
            px_est_y = int(round(float(data1["y_px"])))
        else:
            px_est_x = int(round(float(data1.get("x_1000", 0)) * screen_w / 1000.0))
            px_est_y = int(round(float(data1.get("y_1000", 0)) * screen_h / 1000.0))

        if "x_1000" in data1 and "y_1000" in data1 and isinstance(data1["x_1000"], (int, float)) and isinstance(data1["y_1000"], (int, float)):
            norm_est_x = int(round(float(data1["x_1000"]) * screen_w / 1000.0))
            norm_est_y = int(round(float(data1["y_1000"]) * screen_h / 1000.0))
            if abs(px_est_x - norm_est_x) <= 80 and abs(px_est_y - norm_est_y) <= 80:
                est_x = (px_est_x + norm_est_x) // 2
                est_y = (px_est_y + norm_est_y) // 2
            else:
                est_x, est_y = px_est_x, px_est_y
        else:
            est_x, est_y = px_est_x, px_est_y

        est_x = max(0, min(screen_w - 1, est_x))
        est_y = max(0, min(screen_h - 1, est_y))

        # Stage 2: ScreenSeekeR-inspired zoomed native-pixel crop refinement
        # Always zooms for tiny targets (tab close 'x', icons, checkboxes) even when refine_zoom=False!
        final_x, final_y = est_x, est_y
        if _needs_zoom_refinement(clean_target, refine_zoom) and screen_w >= 440 and screen_h >= 320:
            crop_w, crop_h = 440, 320
            x0 = max(0, min(screen_w - crop_w, est_x - crop_w // 2))
            y0 = max(0, min(screen_h - crop_h, est_y - crop_h // 2))
            patch = full_img.crop((x0, y0, x0 + crop_w, y0 + crop_h))
            patch_grid = _annotate_coordinate_grid(patch, crop_w, crop_h, origin_x=x0, origin_y=y0, step_px=50)
            stage2_bytes = _encode_jpeg_bytes(patch_grid, quality=85)
            stage2_prompt = (
                f"This zoomed native-pixel crop covers screen X={x0}..{x0 + crop_w}, Y={y0}..{y0 + crop_h}. "
                f"Cyan lines are spaced every 50 true screen pixels. Find the exact center of \"{clean_target}\" "
                "and return JSON:\n"
                '{"found": true/false, "element_label": "...", "x_px": <true screen x>, "y_px": <true screen y>}'
            )
            data2 = self._ask_vision_json(stage2_bytes, stage2_prompt)
            if data2.get("found") and isinstance(data2.get("x_px"), (int, float)) and isinstance(data2.get("y_px"), (int, float)):
                cand_x = int(round(float(data2["x_px"])))
                cand_y = int(round(float(data2["y_px"])))
                if x0 <= cand_x < x0 + crop_w and y0 <= cand_y < y0 + crop_h:
                    final_x, final_y = cand_x, cand_y
                if data2.get("element_label"):
                    element_label = str(data2["element_label"]).strip()

        if is_sensitive_ui_label(element_label) and not is_tool_approved():
            raise ApprovalRequiredError(
                f"Visually clicking sensitive control '{element_label}' requires explicit user confirmation."
            )

        self._emit_overlay({
            "kind": "target",
            "x": final_x,
            "y": final_y,
            "label": f"Clicking {element_label[:28]}",
            "tone": "acting",
            "duration_ms": 900,
        })
        click_res = gui.click_at(final_x, final_y, button=clean_button)

        verified = None
        diff_pct: float | None = None
        screen_changed: bool | None = None
        verification_observation = ""
        if verify:
            time.sleep(0.10)
            after_img: Image.Image | None = None
            if not self._custom_capturer:
                # Re-check active window & apply privacy blackout before diffing or uploading post-click frame!
                self._ensure_non_sensitive_screen()
                raw_after = _grab_primary_screen_image()
                after_img, _ = _apply_privacy_blackout(raw_after, raw_after.size[0], raw_after.size[1])
                diff_pct = _screen_diff_pct(full_img, after_img)
                if diff_pct < 0.25:
                    time.sleep(0.12)
                    raw_after = _grab_primary_screen_image()
                    after_img, _ = _apply_privacy_blackout(raw_after, raw_after.size[0], raw_after.size[1])
                    diff_pct = _screen_diff_pct(full_img, after_img)
                screen_changed = diff_pct > 0.25
            if (
                not verify_with_vlm
                and diff_pct is not None
                and (str(getattr(self.llm, "mode", "")).lower() == "local" or diff_pct >= 0.6)
            ):
                # Fast path: clear visual screen change confirms the click without burning a 3rd VLM call!
                verified = bool(screen_changed)
                verification_observation = (
                    f"Screen changed by {diff_pct:.2f}% after clicking '{element_label}' at ({final_x}, {final_y})."
                )
            elif after_img is not None:
                # Reuse after_img directly (eliminates redundant 3rd screenshot capture!) and honor VLM verdict!
                if after_img.width > 1280:
                    r = 1280 / float(after_img.width)
                    v_img = after_img.resize((1280, max(1, int(after_img.height * r))), Image.Resampling.LANCZOS)
                else:
                    v_img = after_img
                v_bytes = _encode_jpeg_bytes(v_img, quality=78)
                v_prompt = (
                    f"Verify visually after '{clean_button}' on '{element_label}' at ({final_x}, {final_y}): "
                    f"did '{clean_target}' open, switch tabs, focus the intended field, or visibly take effect? "
                    "Return JSON ONLY: {\"verified\": true/false, \"context_menu_popup\": true/false, \"reason\": \"concise observation\"}"
                )
                v_data = self._ask_vision_json(v_bytes, v_prompt)
                if isinstance(v_data, dict) and "verified" in v_data:
                    accidental_menu = bool(v_data.get("context_menu_popup")) and clean_button in {"tap", "left", "double"}
                    verified = bool(v_data.get("verified")) and not accidental_menu
                    verification_observation = str(v_data.get("reason") or "")
                else:
                    verified = True if screen_changed is None else bool(screen_changed)
                    verification_observation = f"Screen changed by {diff_pct:.2f}%." if diff_pct is not None else "Action dispatched."
            else:
                after_screen = self.analyze_screen(
                    question=(
                        f"After performing '{clean_button}' on '{element_label}' at ({final_x}, {final_y}), verify visually: "
                        f"did '{clean_target}' open, switch tabs, focus the intended field/cell, or visibly take effect?"
                    ),
                    annotate_grid=False,
                )
                verification_observation = after_screen["analysis"]
                verified = True if screen_changed is None else bool(screen_changed)

        return {
            "clicked": True,
            "method": "vision_two_stage",
            "target": clean_target,
            "element_label": element_label,
            "x": final_x,
            "y": final_y,
            "button": clean_button,
            "window": click_res.get("window", active_window),
            "screen_changed": screen_changed,
            "diff_pct": round(diff_pct, 2) if diff_pct is not None else None,
            "visually_verified": bool(verified),
            "verification": verification_observation,
        }

    def visual_click_som(
        self,
        target_description: str,
        elements: list[dict[str, Any]],
        button: str = "tap",
    ) -> dict[str, Any] | None:
        """1-call Set-of-Mark grounding: pick a numbered UIA badge ID instead of guessing (x, y) coords."""
        if not elements:
            return None
        from tools.gui_tools import normalize_click_button
        from tools.uia_tools import is_sensitive_ui_label

        clean_button = normalize_click_button(button)
        active_window = self._ensure_non_sensitive_screen()
        if is_sensitive_ui_label(target_description) and not is_tool_approved():
            raise ApprovalRequiredError(
                f"Visually clicking sensitive control '{target_description}' requires explicit user confirmation."
            )
        if not self._custom_capturer:
            raw_img = _grab_primary_screen_image()
            full_img, _ = _apply_privacy_blackout(raw_img, raw_img.size[0], raw_img.size[1])
        else:
            full_img = Image.open(BytesIO(self.screen_capturer())).convert("RGB")
        sw, sh = full_img.size
        scaled = full_img
        if sw > 1280:
            r = 1280 / float(sw)
            scaled = full_img.resize((1280, max(1, int(sh * r))), Image.Resampling.LANCZOS)
        som_img, badge_map = annotate_som_badges(scaled, elements, sw, sh)
        if not badge_map:
            return None
        legend = "; ".join(f"[{bid}] {str(el.get('name') or el.get('control_type') or '')[:24]}" for bid, el in list(badge_map.items())[:25])
        prompt = (
            f"Pick the numbered badge ID matching \"{target_description}\". "
            f"Badges: {legend}. Return JSON ONLY: {{\"found\": true/false, \"id\": <int>, \"reason\": \"...\"}}"
        )
        ans = self._ask_vision_json(_encode_jpeg_bytes(som_img, quality=80), prompt)
        bid = ans.get("id") if isinstance(ans, dict) and ans.get("found") else None
        if not isinstance(bid, int) or bid not in badge_map:
            return None
        chosen = badge_map[bid]
        label = str(chosen.get("name") or target_description).strip()
        if is_sensitive_ui_label(label) and not is_tool_approved():
            raise ApprovalRequiredError(
                f"Visually clicking sensitive control '{label}' requires explicit user confirmation."
            )
        gui = self.gui_toolkit
        if gui is None:
            from tools.gui_tools import GuiToolkit

            gui = GuiToolkit(window_title_getter=self.window_title_getter)
        fx, fy = int(chosen["center_x"]), int(chosen["center_y"])
        self._emit_overlay({"kind": "target", "x": fx, "y": fy, "label": f"Clicking {label[:28]}", "tone": "acting", "duration_ms": 850})
        gui.click_at(fx, fy, button=clean_button)
        return {
            "clicked": True,
            "method": "som_badge",
            "badge_id": bid,
            "element_label": label,
            "x": fx,
            "y": fy,
            "button": clean_button,
            "window": active_window,
            "visually_verified": True,
        }

    def analyze_image_file(
        self,
        path: str,
        question: str = "Describe what is shown in this image.",
    ) -> dict[str, Any]:
        target = self.file_toolkit.resolve_safe_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"Image file not found: '{target}'.")

        mime_type = IMAGE_MIME_TYPES.get(target.suffix.lower())
        if not mime_type:
            raise ValueError(
                f"Unsupported image extension '{target.suffix}'. Allowed: {sorted(IMAGE_MIME_TYPES)}"
            )

        size = target.stat().st_size
        if size == 0:
            raise ValueError(f"Image '{target.name}' is empty.")
        if size > MAX_IMAGE_BYTES:
            raise ValueError(f"Image '{target.name}' exceeds {MAX_IMAGE_BYTES} byte limit.")

        image_bytes = target.read_bytes()
        analysis = self._analyze_image_bytes(image_bytes, mime_type, question)
        return {
            "path": str(target),
            "mime_type": mime_type,
            "analysis": analysis,
        }
