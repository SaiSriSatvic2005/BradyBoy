import ctypes
from io import BytesIO
import json
import re
import sys
import time
from typing import Any, Callable

from google.genai import types
from PIL import Image, ImageDraw, ImageGrab

from core.safety import ApprovalRequiredError, is_tool_approved, redact_secrets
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


PRIVACY_BLOCKED_WINDOW_TOKENS = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "incognito",
    "inprivate",
    "password",
    "bank",
    ".env",
)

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


def _grab_primary_screen_image() -> Image.Image:
    """Capture the primary screen at native DPI-aware pixel resolution."""
    ensure_dpi_aware()
    try:
        import mss

        mss_cls = getattr(mss, "MSS", mss.mss)
        with mss_cls() as sct:
            monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(monitor)
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    except Exception:
        return ImageGrab.grab()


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
    image.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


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
    ):
        self.file_toolkit = file_toolkit
        self.llm = llm_client
        self.window_title_getter = window_title_getter or get_active_window_title
        self._custom_capturer = screen_capturer is not None
        self.screen_capturer = screen_capturer or capture_screen_png
        self.gui_toolkit = gui_toolkit
        self.uia_locator = uia_locator

    def _ensure_non_sensitive_screen(self) -> str:
        active_window = self.window_title_getter() or ""
        lowered_title = active_window.lower()
        for token in PRIVACY_BLOCKED_WINDOW_TOKENS:
            if token in lowered_title:
                raise PermissionError(
                    f"Screen capture blocked for privacy: active window '{active_window}' matched '{token}'."
                )
        return active_window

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

    def _ask_vision_json(self, image_bytes: bytes, prompt: str) -> dict[str, Any]:
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=prompt),
                    types.Part.from_bytes(data=image_bytes, mime_type="image/png"),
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
        annotate_grid: bool = True,
    ) -> dict[str, Any]:
        active_window = self._ensure_non_sensitive_screen()

        screen_w = 0
        screen_h = 0
        if not self._custom_capturer:
            raw_img = _grab_primary_screen_image()
            screen_w, screen_h = raw_img.size
            if raw_img.width > 1280:
                ratio = 1280 / float(raw_img.width)
                img = raw_img.resize((1280, max(1, int(raw_img.height * ratio))), Image.Resampling.LANCZOS)
            else:
                img = raw_img
            if annotate_grid:
                img = _annotate_coordinate_grid(img, screen_w, screen_h, step_px=200)
            buf = BytesIO()
            img.save(buf, format="PNG", optimize=True)
            png_bytes = buf.getvalue()
        else:
            png_bytes = self.screen_capturer()
            try:
                with Image.open(BytesIO(png_bytes)) as im:
                    screen_w, screen_h = im.size
                    if annotate_grid:
                        annotated = _annotate_coordinate_grid(im.convert("RGB"), screen_w, screen_h, step_px=200)
                        out = BytesIO()
                        annotated.save(out, format="PNG", optimize=True)
                        png_bytes = out.getvalue()
            except Exception:
                pass

        prompt = question.strip() if isinstance(question, str) and question.strip() else "What is on my screen?"
        if screen_w > 0 and screen_h > 0 and annotate_grid:
            prompt = (
                f"{prompt}\n\n[Screen size: {screen_w}x{screen_h} px. "
                "Cyan grid numbers show true screen (x, y) pixel coordinates.]"
            )
        analysis = self._analyze_image_bytes(png_bytes, "image/png", prompt)
        result: dict[str, Any] = {
            "active_window": active_window or "Unknown",
            "analysis": analysis,
        }
        if screen_w > 0 and screen_h > 0:
            result["screen_width"] = screen_w
            result["screen_height"] = screen_h
        return result

    def visual_click(
        self,
        target_description: str,
        button: str = "tap",
        verify: bool = True,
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

        if not self._custom_capturer:
            full_img = _grab_primary_screen_image()
        else:
            raw_bytes = self.screen_capturer()
            full_img = Image.open(BytesIO(raw_bytes)).convert("RGB")

        # Fast UIA-first exact/substring grounding (pixel-exact, works 100% offline in <1s for browser/app text & buttons)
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
                fx, fy = int(hit["center_x"]), int(hit["center_y"])
                click_res = gui.click_at(fx, fy, button=clean_button)
                diff_pct = 0.0
                verified = False
                verification_observation = ""
                if verify:
                    time.sleep(0.35)
                    after_img = _grab_primary_screen_image()
                    diff_pct = _screen_diff_pct(full_img, after_img)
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

        screen_w, screen_h = full_img.size
        stage1_img = full_img
        if screen_w > 1280:
            ratio = 1280 / float(screen_w)
            stage1_img = full_img.resize((1280, max(1, int(screen_h * ratio))), Image.Resampling.LANCZOS)
        stage1_annotated = _annotate_coordinate_grid(stage1_img, screen_w, screen_h, step_px=200)
        buf1 = BytesIO()
        stage1_annotated.save(buf1, format="PNG", optimize=True)

        stage1_prompt = (
            f"Locate the exact clickable center of this UI element on the {screen_w}x{screen_h} screen: "
            f"\"{clean_target}\".\n"
            "If the target names a column or form field (e.g. 'To', 'Subject', 'Status' column), target "
            "the editable input box or cell inside that field/column rather than its static text label. "
            "If the target mentions descriptive text (e.g. \"the email subject line '...'\" or \"the text '...'\"), "
            "locate that visible text or row. Cyan grid labels show true screen (x, y) coordinates. Return JSON ONLY:\n"
            '{"found": true/false, "element_label": "visible text/icon", '
            '"x_1000": <0..1000>, "y_1000": <0..1000>, "x_px": <int>, "y_px": <int>, "reason": "..."}'
        )
        data1 = self._ask_vision_json(buf1.getvalue(), stage1_prompt)
        if not data1:
            # One short retry only when the model emitted malformed/empty JSON
            data1 = self._ask_vision_json(
                buf1.getvalue(),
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

        # Stage 2: Zoomed native-pixel crop refinement for exact tab/button center
        final_x, final_y = est_x, est_y
        if screen_w >= 440 and screen_h >= 320:
            crop_w, crop_h = 440, 320
            x0 = max(0, min(screen_w - crop_w, est_x - crop_w // 2))
            y0 = max(0, min(screen_h - crop_h, est_y - crop_h // 2))
            patch = full_img.crop((x0, y0, x0 + crop_w, y0 + crop_h))
            patch_grid = _annotate_coordinate_grid(patch, crop_w, crop_h, origin_x=x0, origin_y=y0, step_px=50)
            buf2 = BytesIO()
            patch_grid.save(buf2, format="PNG", optimize=True)
            stage2_prompt = (
                f"This zoomed native-pixel crop covers screen X={x0}..{x0 + crop_w}, Y={y0}..{y0 + crop_h}. "
                f"Cyan lines are spaced every 50 true screen pixels. Find the exact center of \"{clean_target}\" "
                "and return JSON:\n"
                '{"found": true/false, "element_label": "...", "x_px": <true screen x>, "y_px": <true screen y>}'
            )
            data2 = self._ask_vision_json(buf2.getvalue(), stage2_prompt)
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

        click_res = gui.click_at(final_x, final_y, button=clean_button)

        verified = None
        diff_pct: float | None = None
        screen_changed: bool | None = None
        verification_observation = ""
        if verify:
            time.sleep(0.35)
            if not self._custom_capturer:
                after_img = _grab_primary_screen_image()
                diff_pct = _screen_diff_pct(full_img, after_img)
                screen_changed = diff_pct > 0.25
            if str(getattr(self.llm, "mode", "")).lower() == "local" and diff_pct is not None:
                # Skip a second 65s CPU VLM call; use factual pixel-change check instead.
                verified = bool(screen_changed)
                verification_observation = (
                    f"Screen changed by {diff_pct:.2f}% after clicking '{element_label}' at ({final_x}, {final_y})."
                )
            else:
                context_guard = (
                    " Did a right-click context menu accidentally pop up instead of activating/focusing the target?"
                    if clean_button in {"tap", "left", "double"}
                    else " Did the expected context menu appear?"
                )
                after_screen = self.analyze_screen(
                    question=(
                        f"After performing '{clean_button}' on '{element_label}' at ({final_x}, {final_y}), verify visually: "
                        f"did '{clean_target}' open, switch tabs, focus the intended field/cell, or visibly take effect?"
                        f"{context_guard} Be factual and concise."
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
