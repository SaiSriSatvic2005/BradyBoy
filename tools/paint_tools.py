from __future__ import annotations

from datetime import datetime
from io import BytesIO
import inspect
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont

from core.safety import redact_secrets
from tools.file_tools import FileToolkit


def _num(val: Any, default: float = 0.0) -> float:
    """Safely coerce optional/nullable numeric values (e.g. None from Pydantic tool schemas)."""
    if val is None or isinstance(val, bool):
        return default
    try:
        out = float(val)
        return default if (math.isnan(out) or math.isinf(out)) else out
    except (TypeError, ValueError):
        return default


def _opt_int(val: Any, default: int = 0) -> int:
    return int(round(_num(val, float(default))))


def _call_gui_click(gui_toolkit: Any, x: int, y: int) -> None:
    if hasattr(gui_toolkit, "click_at"):
        gui_toolkit.click_at(int(x), int(y))
        return
    if hasattr(gui_toolkit, "click"):
        gui_toolkit.click(int(x), int(y))
        return
    raise RuntimeError("GUI toolkit does not expose click_at or click.")


def _call_gui_drag(gui_toolkit: Any, x0: int, y0: int, x1: int, y1: int, duration: float = 0.14) -> None:
    drag_fn = getattr(gui_toolkit, "drag", None)
    if drag_fn is None:
        raise RuntimeError("GUI toolkit does not expose drag.")
    try:
        sig = inspect.signature(drag_fn)
        accepts_duration = "duration" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_duration = False
    if accepts_duration:
        drag_fn(int(x0), int(y0), int(x1), int(y1), duration=duration)
    else:
        drag_fn(int(x0), int(y0), int(x1), int(y1))


_ART_STYLE_PROMPTS: dict[str, str] = {
    "digital_illustration": (
        "polished professional digital illustration, crisp confident linework, balanced lighting, "
        "rich layered shading, clean composition, studio quality, no watermarks, no UI clutter"
    ),
    "comic_ink": (
        "professional comic book illustration, bold clean ink outlines, dynamic cel shading, "
        "iconic accurate proportions and details, crisp highlights, no speech bubbles, no watermarks"
    ),
    "pencil_sketch": (
        "masterful graphite pencil sketch on warm off-white drawing paper, accurate anatomy and proportions, "
        "refined cross-hatching shading, clean expressive contours, no messy smudges"
    ),
    "line_art": (
        "crisp black ink line art illustration on pure clean white background, high contrast vector-like "
        "clean closed contours ideal for coloring in MS Paint, accurate proportions, no shading noise"
    ),
    "watercolor": (
        "refined watercolor and ink illustration on textured cold-press paper, soft pigment washes, "
        "delicate crisp outlines, harmonious depth, gallery quality"
    ),
    "vector_flat": (
        "modern clean flat vector art illustration, smooth bezier shapes, tasteful gradients, "
        "sharp crisp silhouettes, minimal uncluttered background"
    ),
    "anime_cel": (
        "high-craft anime key-art illustration, crisp lineart, vibrant cel shading, clean specular rim highlights, "
        "accurate character likeness and proportions"
    ),
    "realistic": (
        "highly detailed painterly realistic digital artwork, accurate form and lighting, "
        "fine texture detail, balanced studio composition"
    ),
}

DEFAULT_IMAGE_MODELS: tuple[str, ...] = (
    "gemini-3.1-flash-image",
    "gemini-2.5-flash-image",
    "gemini-3.1-flash-lite-image",
    "gemini-3-pro-image",
)


def _detect_best_card_bbox_cv(img: Image.Image) -> tuple[int, int, int, int] | None:
    """
    Pure OpenCV fallback that detects individual thumbnail image cards inside a
    Google Images / Pinterest / web search grid while ignoring the top search bar band.
    Returns (left, top, right, bottom) or None if the image looks like a single clean subject.
    """
    import cv2

    rgb = np.asarray(img.convert("RGB"))
    h, w = rgb.shape[:2]
    if h < 180 or w < 220:
        return None

    # Ignore top search bar / filter chip chrome (typically top 26-30% of Google Images tab)
    y_start = int(h * 0.28)
    work = rgb[y_start:, :]
    gray = cv2.cvtColor(work, cv2.COLOR_RGB2GRAY)
    # Card borders & dark silhouettes stand out strongly from white/light page backgrounds
    edges = cv2.Canny(gray, 40, 130)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)

    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_area = (w * h) * 0.025
    max_area = (w * h) * 0.42
    candidates: list[tuple[float, tuple[int, int, int, int]]] = []
    for cnt in contours:
        x, y, cw, ch = cv2.boundingRect(cnt)
        area = float(cw * ch)
        if area < min_area or area > max_area:
            continue
        aspect = cw / max(1.0, float(ch))
        if aspect < 0.45 or aspect > 2.2:
            continue
        # Trim slightly inside rounded card borders and bottom text caption
        pad_x = max(4, int(cw * 0.04))
        pad_top = max(4, int(ch * 0.04))
        pad_bot = max(6, int(ch * 0.08))
        bx0 = max(0, x + pad_x)
        by0 = max(0, y_start + y + pad_top)
        bx1 = min(w, x + cw - pad_x)
        by1 = min(h, y_start + y + ch - pad_bot)
        if (bx1 - bx0) < 80 or (by1 - by0) < 80:
            continue
        # Favor well-proportioned cards near the left-center/middle of the results grid
        cx_norm = ((bx0 + bx1) * 0.5) / w
        center_bonus = 1.0 - abs(cx_norm - 0.36) * 0.45
        score = area * center_bonus
        candidates.append((score, (bx0, by0, bx1, by1)))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _extract_subject_bbox_with_vision(
    img: Image.Image,
    prompt: str,
    api_key: str,
) -> tuple[int, int, int, int] | None:
    """Ask free-tier Gemini Vision for the exact single-subject image tile bbox, skipping browser/search UI."""
    if not api_key:
        return None
    import json
    from google import genai
    from google.genai import types

    thumb = img.copy()
    thumb.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    buf = BytesIO()
    thumb.save(buf, format="PNG")
    target = (prompt or "the main requested artwork or illustration").strip()[:200]
    instruction = (
        f'Look at this screenshot. Find the SINGLE cleanest, best matching artwork/photo/illustration tile '
        f'for "{target}". STRICTLY EXCLUDE Google logo, search bar, filter tabs, URL bar, captions, titles, '
        f'buttons, watermarks, and neighboring thumbnails.\n'
        f'Return ONLY valid JSON: {{"is_browser_or_grid": true/false, "box_2d": [ymin, xmin, ymax, xmax]}} '
        f'with coordinates normalized 0 to 1000. If the screenshot already shows only one clean isolated subject '
        f'with no browser/search UI, return {{"is_browser_or_grid": false, "box_2d": [0, 0, 1000, 1000]}}.'
    )
    client = genai.Client(api_key=api_key, http_options={"timeout": 12000})
    for model_name in ("gemini-3.1-flash-lite", "gemini-2.5-flash-lite", "gemini-2.5-flash"):
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=[
                    instruction,
                    types.Part.from_bytes(data=buf.getvalue(), mime_type="image/png"),
                ],
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            raw = str(getattr(resp, "text", "") or "").strip()
            s_i, e_i = raw.find("{"), raw.rfind("}")
            if s_i == -1 or e_i <= s_i:
                continue
            data = json.loads(raw[s_i : e_i + 1])
            box = data.get("box_2d")
            if isinstance(box, list) and len(box) == 4:
                ymin, xmin, ymax, xmax = [max(0.0, min(1000.0, float(v))) for v in box]
                if (ymax - ymin) >= 90 and (xmax - xmin) >= 90:
                    w, h = img.size
                    pad_x = (xmax - xmin) * 0.025
                    pad_y = (ymax - ymin) * 0.025
                    l = int(round(((xmin + pad_x) / 1000.0) * w))
                    t = int(round(((ymin + pad_y) / 1000.0) * h))
                    r = int(round(((xmax - pad_x) / 1000.0) * w))
                    b = int(round(((ymax - pad_y) / 1000.0) * h))
                    if (r - l) >= 60 and (b - t) >= 60:
                        return (l, t, r, b)
            return None
        except Exception:
            continue
    return None


def _center_on_clean_canvas(
    img: Image.Image,
    width: int = 1280,
    height: int = 720,
    *,
    pad_frac: float = 0.07,
) -> Image.Image:
    """Upscale a single isolated reference subject cleanly and center it on a crisp canvas."""
    cw = max(256, min(2560, int(width)))
    ch = max(256, min(2560, int(height)))
    rgb = img.convert("RGB")
    # Match outer background color smoothly (white for line art, mean edge tone otherwise)
    arr = np.asarray(rgb)
    border_px = np.concatenate([arr[0, :], arr[-1, :], arr[:, 0], arr[:, -1]], axis=0)
    bg_med = tuple(int(v) for v in np.median(border_px, axis=0))
    if sum(bg_med) > 650:
        bg_med = (255, 255, 255)

    canvas = Image.new("RGB", (cw, ch), bg_med)
    max_w = max(64, int(cw * (1.0 - pad_frac * 2)))
    max_h = max(64, int(ch * (1.0 - pad_frac * 2)))
    scale = min(max_w / max(1, rgb.width), max_h / max(1, rgb.height))
    nw = max(32, int(round(rgb.width * scale)))
    nh = max(32, int(round(rgb.height * scale)))
    scaled = rgb.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas.paste(scaled, ((cw - nw) // 2, (ch - nh) // 2))
    return canvas


def _is_browser_or_screen_source(ref_source: str | None) -> bool:
    if not ref_source:
        return False
    low = ref_source.lower()
    if low == "screen":
        return True
    if low.startswith("window:"):
        return any(tok in low for tok in ("chrome", "brave", "edge", "msedge", "firefox", "google", "search", "images", "pinterest"))
    return False


def _isolate_single_reference_subject(
    img: Image.Image,
    prompt: str,
    ref_source: str | None,
    api_key: str,
) -> tuple[Image.Image, bool]:
    """Never let raw Google Search / Chrome tab UI pass through to MS Paint!"""
    if not _is_browser_or_screen_source(ref_source):
        return img, False

    box = _extract_subject_bbox_with_vision(img, prompt, api_key)
    if box is None:
        box = _detect_best_card_bbox_cv(img)
    if box is not None:
        l, t, r, b = box
        # Only crop when bbox actually isolates a subregion
        if (r - l) < img.width * 0.94 or (b - t) < img.height * 0.94:
            return img.crop((l, t, r, b)), True
    return img, False


def _stylize_image_cv(img: Image.Image, style: str = "cel_shaded", colors: int = 12) -> Image.Image:
    """Offline OpenCV 5.x artistic stylizer for accurate reference-based MS Paint artwork."""
    import cv2

    clean_style = (style or "cel_shaded").strip().lower()
    rgb = np.asarray(img.convert("RGB"))
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

    if clean_style in {"clean_line_art", "line_art", "ink_outline"}:
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        smooth = cv2.bilateralFilter(gray, 9, 75, 75)
        edges = cv2.adaptiveThreshold(
            smooth,
            255,
            cv2.ADAPTIVE_THRESH_MEAN_C,
            cv2.THRESH_BINARY,
            blockSize=11,
            C=6,
        )
        # Morphological denoise to remove specks while preserving crisp ink contours
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2, 2))
        clean = cv2.morphologyEx(edges, cv2.MORPH_OPEN, kernel)
        out_rgb = cv2.cvtColor(clean, cv2.COLOR_GRAY2RGB)
        return Image.fromarray(out_rgb, mode="RGB")

    if clean_style in {"pencil_sketch", "sketch"}:
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        inv = 255 - gray
        blur = cv2.GaussianBlur(inv, (21, 21), 0)
        denom = np.maximum(255 - blur, 1).astype(np.float32)
        dodge = np.clip((gray.astype(np.float32) * 255.0) / denom, 0, 255).astype(np.uint8)
        # Subtle contrast polish for crisp graphite feel
        dodge = cv2.convertScaleAbs(dodge, alpha=1.06, beta=-10)
        out_rgb = cv2.cvtColor(dodge, cv2.COLOR_GRAY2RGB)
        return Image.fromarray(out_rgb, mode="RGB")

    if clean_style in {"watercolor", "painterly"}:
        stylized = cv2.stylization(bgr, sigma_s=60, sigma_r=0.45)
        out_rgb = cv2.cvtColor(stylized, cv2.COLOR_BGR2RGB)
        return Image.fromarray(out_rgb, mode="RGB")

    # Default: crisp cel-shaded comic/illustration look (bilateral + k-means + ink edges)
    smooth = bgr.copy()
    for _ in range(2):
        smooth = cv2.bilateralFilter(smooth, d=9, sigmaColor=65, sigmaSpace=65)
    k = max(4, min(24, int(colors or 12)))
    h, w = smooth.shape[:2]
    # Run k-means on a downscaled copy for speed, then map full-res pixels to nearest centroid
    scale = min(1.0, 320.0 / max(h, w, 1))
    small = cv2.resize(smooth, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    samples = small.reshape((-1, 3)).astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 16, 1.0)
    _, _, centers = cv2.kmeans(samples, k, None, criteria, 3, cv2.KMEANS_PP_CENTERS)
    centers_u8 = np.uint8(np.clip(centers, 0, 255))
    flat = smooth.reshape((-1, 3)).astype(np.float32)
    # Chunked nearest-centroid lookup to keep RAM tiny on big images
    quant = np.empty_like(flat, dtype=np.uint8)
    chunk = 65536
    for i in range(0, len(flat), chunk):
        part = flat[i : i + chunk]
        dists = np.sum((part[:, None, :] - centers[None, :, :]) ** 2, axis=2)
        labels = np.argmin(dists, axis=1)
        quant[i : i + chunk] = centers_u8[labels]
    quant_img = quant.reshape((h, w, 3))

    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    gray_blur = cv2.medianBlur(gray, 5)
    edges = cv2.adaptiveThreshold(
        gray_blur,
        255,
        cv2.ADAPTIVE_THRESH_MEAN_C,
        cv2.THRESH_BINARY,
        blockSize=9,
        C=5,
    )
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2, 2))
    edges = cv2.erode(edges, kernel, iterations=1) if min(h, w) > 900 else edges
    result = cv2.bitwise_and(quant_img, quant_img, mask=edges)
    out_rgb = cv2.cvtColor(result, cv2.COLOR_BGR2RGB)
    return Image.fromarray(out_rgb, mode="RGB")


def _extract_image_contours_normalized(
    img: Image.Image,
    *,
    max_strokes: int = 85,
    min_points: int = 4,
    epsilon_ratio: float = 0.004,
) -> list[list[list[float]]]:
    """Extract clean ordered normalized (0..1) polyline contours from an image for accurate live MS Paint sketching."""
    import cv2

    rgb = np.asarray(img.convert("RGB"))
    h, w = rgb.shape[:2]
    target_w = min(800, max(240, w))
    scale = target_w / max(1, w)
    target_h = max(160, int(round(h * scale)))
    resized = cv2.resize(rgb, (target_w, target_h), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(resized, cv2.COLOR_RGB2GRAY)
    smooth = cv2.bilateralFilter(gray, 7, 50, 50)
    median = float(np.median(smooth))
    low = int(max(18, 0.55 * median))
    high = int(min(220, max(low + 30, 1.35 * median)))
    edges = cv2.Canny(smooth, low, high)

    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    scored: list[tuple[float, list[list[float]]]] = []
    for cnt in contours:
        arc_len = float(cv2.arcLength(cnt, False))
        if arc_len < 22.0:
            continue
        eps = max(1.0, float(epsilon_ratio) * arc_len)
        approx = cv2.approxPolyDP(cnt, eps, False)
        pts = [
            [
                round(max(0.03, min(0.97, 0.05 + 0.90 * (float(p[0][0]) / target_w))), 4),
                round(max(0.03, min(0.97, 0.05 + 0.90 * (float(p[0][1]) / target_h))), 4),
            ]
            for p in approx
        ]
        if len(pts) < max(2, min_points):
            continue
        scored.append((arc_len, pts))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [pts for _, pts in scored[: max(1, min(180, int(max_strokes)))]]


def _fit_aspect_ratio(width: int, height: int) -> str:
    ratio = max(0.3, min(3.5, width / max(1, height)))
    choices = {
        "1:1": 1.0,
        "4:3": 4.0 / 3.0,
        "3:4": 3.0 / 4.0,
        "16:9": 16.0 / 9.0,
        "9:16": 9.0 / 16.0,
        "3:2": 3.0 / 2.0,
        "2:3": 2.0 / 3.0,
    }
    return min(choices.items(), key=lambda kv: abs(kv[1] - ratio))[0]


def _slugify(text: str, fallback: str = "artwork") -> str:
    clean = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return (clean[:40] or fallback)


def _parse_rgba(color: Any, default: tuple[int, int, int, int] = (42, 52, 65, 255)) -> tuple[int, int, int, int]:
    if color is None:
        return default
    if isinstance(color, (list, tuple)):
        vals = [max(0, min(255, int(v))) for v in color[:4]]
        if len(vals) == 3:
            return (vals[0], vals[1], vals[2], 255)
        if len(vals) == 4:
            return (vals[0], vals[1], vals[2], vals[3])
    s = str(color).strip()
    if not s or s.lower() in {"none", "transparent"}:
        return (0, 0, 0, 0)
    try:
        rgba = ImageColor.getcolor(s, "RGBA")
        return (int(rgba[0]), int(rgba[1]), int(rgba[2]), int(rgba[3]))
    except ValueError:
        return default


def _lerp_color(
    c1: tuple[int, int, int, int],
    c2: tuple[int, int, int, int],
    t: float,
) -> tuple[int, int, int, int]:
    t = max(0.0, min(1.0, float(t)))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
        int(round(c1[3] + (c2[3] - c1[3]) * t)),
    )


def _make_linear_gradient(
    width: int,
    height: int,
    colors: list[tuple[int, int, int, int]],
    angle_deg: float = 90.0,
) -> Image.Image:
    """Create a smooth multi-stop linear gradient RGBA image using numpy."""
    if not colors:
        return Image.new("RGBA", (width, height), (242, 244, 247, 255))
    if len(colors) == 1:
        return Image.new("RGBA", (width, height), colors[0])

    rad = math.radians(angle_deg)
    dx, dy = math.cos(rad), math.sin(rad)
    xs = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    proj = xs * dx + ys * dy
    pmin, pmax = float(proj.min()), float(proj.max())
    t = (proj - pmin) / max(1e-6, pmax - pmin)

    stops = np.linspace(0.0, 1.0, len(colors), dtype=np.float32)
    arr = np.zeros((height, width, 4), dtype=np.float32)
    rgba_stops = np.array(colors, dtype=np.float32)
    for ch in range(4):
        arr[:, :, ch] = np.interp(t, stops, rgba_stops[:, ch])
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGBA")


def _make_radial_disc(
    size: int,
    color: tuple[int, int, int, int],
    softness: float = 1.8,
) -> Image.Image:
    """Create a soft translucent radial glow or shadow disc."""
    s = max(4, int(size))
    yy, xx = np.ogrid[:s, :s]
    center = (s - 1) / 2.0
    dist = np.sqrt((xx - center) ** 2 + (yy - center) ** 2) / max(1.0, center)
    alpha = np.clip(1.0 - dist, 0.0, 1.0) ** max(0.3, float(softness))
    arr = np.zeros((s, s, 4), dtype=np.uint8)
    arr[:, :, 0] = color[0]
    arr[:, :, 1] = color[1]
    arr[:, :, 2] = color[2]
    arr[:, :, 3] = np.clip(alpha * color[3], 0, 255).astype(np.uint8)
    return Image.fromarray(arr, mode="RGBA")


def _bezier_points(points: list[tuple[float, float]], steps: int = 36) -> list[tuple[float, float]]:
    """Sample quadratic (3 pts) or cubic (4 pts) Bezier curve smoothly."""
    if len(points) == 3:
        p0, p1, p2 = points
        out = []
        for i in range(steps + 1):
            t = i / steps
            u = 1.0 - t
            out.append((
                u * u * p0[0] + 2 * u * t * p1[0] + t * t * p2[0],
                u * u * p0[1] + 2 * u * t * p1[1] + t * t * p2[1],
            ))
        return out
    if len(points) >= 4:
        p0, p1, p2, p3 = points[:4]
        out = []
        for i in range(steps + 1):
            t = i / steps
            u = 1.0 - t
            out.append((
                (u**3) * p0[0] + 3 * (u**2) * t * p1[0] + 3 * u * (t**2) * p2[0] + (t**3) * p3[0],
                (u**3) * p0[1] + 3 * (u**2) * t * p1[1] + 3 * u * (t**2) * p2[1] + (t**3) * p3[1],
            ))
        return out
    return points


def _load_font(size: int) -> ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\Candara.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, max(10, int(size)))
            except Exception:
                pass
    return ImageFont.load_default()


def _star_points(cx: float, cy: float, outer_r: float, inner_r: float, spikes: int = 5, rot_deg: float = -90.0) -> list[tuple[float, float]]:
    pts = []
    for i in range(spikes * 2):
        r = outer_r if i % 2 == 0 else inner_r
        ang = math.radians(rot_deg + (180.0 / spikes) * i)
        pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
    return pts


def _scale_xy(pt: Any, w: int, h: int) -> tuple[float, float]:
    """Accept normalized 0..1 coordinates (preferred) OR raw pixel values (>1.5)."""
    x, y = float(pt[0]), float(pt[1])
    if abs(x) <= 1.5 and abs(y) <= 1.5:
        return (x * w, y * h)
    # If canvas was supersampled from logical base, callers should pass normalized 0..1.
    return (x, y)


def render_scene_image(
    shapes: list[dict[str, Any]],
    *,
    width: int = 1280,
    height: int = 720,
    background: str = "#F2F4F7",
    supersample: int = 2,
) -> Image.Image:
    """
    Render a rich, layered, anti-aliased RGBA illustration from a structured scene spec.
    All shape coordinates may be normalized (0.0..1.0) so compositions scale cleanly to any canvas size.
    """
    cw = max(256, min(2560, int(width)))
    ch = max(256, min(2560, int(height)))
    ss = max(1, min(2, int(supersample)))
    w, h = cw * ss, ch * ss
    canvas = Image.new("RGBA", (w, h), _parse_rgba(background, (242, 244, 247, 255)))

    for spec in shapes or []:
        if not isinstance(spec, dict):
            continue
        kind = str(spec.get("type") or "").strip().lower()
        fill = _parse_rgba(spec.get("fill"), (0, 0, 0, 0)) if spec.get("fill") is not None else (0, 0, 0, 0)
        outline = _parse_rgba(spec.get("outline"), (0, 0, 0, 0)) if spec.get("outline") else (0, 0, 0, 0)
        ow = max(0, int(round(_num(spec.get("outline_width"), 0.0) * ss)))
        alpha = spec.get("opacity")
        if alpha is not None:
            a_scale = max(0.0, min(1.0, _num(alpha, 1.0)))
            fill = (fill[0], fill[1], fill[2], int(round(fill[3] * a_scale)))
            outline = (outline[0], outline[1], outline[2], int(round(outline[3] * a_scale)))

        if kind == "linear_gradient":
            raw_stops = spec.get("colors") or spec.get("gradient") or [background]
            stops = [_parse_rgba(c) for c in raw_stops if isinstance(c, (str, list, tuple))] or [_parse_rgba(background)]
            angle = _num(spec.get("angle"), 90.0)
            grad = _make_linear_gradient(w, h, stops, angle_deg=angle)
            bbox = spec.get("bounds")
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                x0, y0 = _scale_xy((_num(bbox[0], 0.0), _num(bbox[1], 0.0)), w, h)
                x1, y1 = _scale_xy((_num(bbox[2], 1.0), _num(bbox[3], 1.0)), w, h)
                mask = Image.new("L", (w, h), 0)
                ImageDraw.Draw(mask).rectangle([min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)], fill=255)
                canvas = Image.composite(grad, canvas, mask)
            else:
                canvas = Image.alpha_composite(canvas, grad)
            continue

        if kind == "radial_shade":
            cx, cy = _scale_xy((_num(spec.get("cx"), _num(spec.get("x"), 0.5)), _num(spec.get("cy"), _num(spec.get("y"), 0.5))), w, h)
            rx_val = _num(spec.get("rx"), _num(spec.get("r"), 0.2))
            ry_val = _num(spec.get("ry"), _num(spec.get("r"), 0.2))
            rx = max(2.0, rx_val * (w if rx_val <= 1.5 else ss))
            ry = max(2.0, ry_val * (h if ry_val <= 1.5 else ss))
            col = _parse_rgba(spec.get("color") or spec.get("fill") or "#FFFFFF55", (255, 255, 255, 90))
            softness = _num(spec.get("softness"), 1.8)
            disc = _make_radial_disc(max(8, int(max(rx, ry) * 2)), col, softness=softness)
            disc = disc.resize((max(4, int(rx * 2)), max(4, int(ry * 2))), Image.Resampling.BILINEAR)
            layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            layer.alpha_composite(disc, (int(round(cx - rx)), int(round(cy - ry))))
            canvas = Image.alpha_composite(canvas, layer)
            continue

        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer, "RGBA")

        if kind in {"rect", "rectangle", "rounded_rect"}:
            x0, y0 = _scale_xy((_num(spec.get("x0"), 0.0), _num(spec.get("y0"), 0.0)), w, h)
            x1, y1 = _scale_xy((_num(spec.get("x1"), 1.0), _num(spec.get("y1"), 1.0)), w, h)
            box = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
            radius = _num(spec.get("radius"), 0.0)
            r_px = max(0, int(round(radius * min(w, h) if radius <= 1.5 else radius * ss)))
            grad_colors = spec.get("gradient")
            if isinstance(grad_colors, list) and len(grad_colors) >= 2:
                bw, bh = max(2, int(box[2] - box[0])), max(2, int(box[3] - box[1]))
                grad = _make_linear_gradient(bw, bh, [_parse_rgba(c) for c in grad_colors], _num(spec.get("angle"), 90.0))
                mask = Image.new("L", (bw, bh), 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, bw, bh], radius=r_px, fill=255)
                layer.paste(grad, (int(box[0]), int(box[1])), mask)
                if outline[3] > 0 and ow > 0:
                    draw.rounded_rectangle(box, radius=r_px, outline=outline, width=ow)
            else:
                if kind == "rounded_rect" or r_px > 0:
                    draw.rounded_rectangle(box, radius=r_px, fill=fill, outline=outline if ow > 0 else None, width=ow)
                else:
                    draw.rectangle(box, fill=fill, outline=outline if ow > 0 else None, width=ow)

        elif kind in {"ellipse", "circle", "oval"}:
            if spec.get("cx") is not None and spec.get("cy") is not None:
                cx, cy = _scale_xy((_num(spec.get("cx"), 0.5), _num(spec.get("cy"), 0.5)), w, h)
                rx_raw = _num(spec.get("rx"), _num(spec.get("r"), 0.1))
                ry_raw = _num(spec.get("ry"), _num(spec.get("r"), 0.1))
                rx = max(1.0, rx_raw * (w if rx_raw <= 1.5 else ss))
                ry = max(1.0, ry_raw * (h if ry_raw <= 1.5 else ss))
                box = [cx - rx, cy - ry, cx + rx, cy + ry]
            else:
                x0, y0 = _scale_xy((_num(spec.get("x0"), 0.2), _num(spec.get("y0"), 0.2)), w, h)
                x1, y1 = _scale_xy((_num(spec.get("x1"), 0.8), _num(spec.get("y1"), 0.8)), w, h)
                box = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
            grad_colors = spec.get("gradient")
            if isinstance(grad_colors, list) and len(grad_colors) >= 2:
                bw, bh = max(2, int(box[2] - box[0])), max(2, int(box[3] - box[1]))
                grad = _make_linear_gradient(bw, bh, [_parse_rgba(c) for c in grad_colors], _num(spec.get("angle"), 125.0))
                mask = Image.new("L", (bw, bh), 0)
                ImageDraw.Draw(mask).ellipse([0, 0, bw, bh], fill=255)
                layer.paste(grad, (int(box[0]), int(box[1])), mask)
                if outline[3] > 0 and ow > 0:
                    draw.ellipse(box, outline=outline, width=ow)
            else:
                draw.ellipse(box, fill=fill, outline=outline if ow > 0 else None, width=ow)

        elif kind == "polygon":
            raw_pts = spec.get("points") or []
            pts = [_scale_xy(p, w, h) for p in raw_pts if isinstance(p, (list, tuple)) and len(p) >= 2]
            if len(pts) >= 3:
                grad_colors = spec.get("gradient")
                if isinstance(grad_colors, list) and len(grad_colors) >= 2:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    minx, miny, maxx, maxy = min(xs), min(ys), max(xs), max(ys)
                    bw, bh = max(2, int(maxx - minx)), max(2, int(maxy - miny))
                    grad = _make_linear_gradient(bw, bh, [_parse_rgba(c) for c in grad_colors], _num(spec.get("angle"), 90.0))
                    local_pts = [(x - minx, y - miny) for x, y in pts]
                    mask = Image.new("L", (bw, bh), 0)
                    ImageDraw.Draw(mask).polygon(local_pts, fill=255)
                    layer.paste(grad, (int(minx), int(miny)), mask)
                    if outline[3] > 0 and ow > 0:
                        draw.polygon(pts, outline=outline, width=ow)
                else:
                    draw.polygon(pts, fill=fill, outline=outline if ow > 0 else None, width=ow)

        elif kind in {"line", "polyline"}:
            raw_pts = spec.get("points")
            if not raw_pts:
                raw_pts = [(_num(spec.get("x0"), 0.0), _num(spec.get("y0"), 0.0)), (_num(spec.get("x1"), 1.0), _num(spec.get("y1"), 1.0))]
            pts = [_scale_xy(p, w, h) for p in raw_pts if isinstance(p, (list, tuple)) and len(p) >= 2]
            lw = max(1, int(round(_num(spec.get("width"), _num(spec.get("outline_width"), 3.0)) * ss)))
            col = outline if outline[3] > 0 else fill
            if len(pts) >= 2 and col[3] > 0:
                draw.line(pts, fill=col, width=lw, joint="curve")

        elif kind == "bezier":
            raw_pts = spec.get("points") or []
            pts = [_scale_xy(p, w, h) for p in raw_pts if isinstance(p, (list, tuple)) and len(p) >= 2]
            curve = _bezier_points(pts, steps=max(8, _opt_int(spec.get("steps"), 40)))
            lw = max(1, int(round(_num(spec.get("width"), _num(spec.get("outline_width"), 3.0)) * ss)))
            col = outline if outline[3] > 0 else fill
            if spec.get("closed") and len(curve) >= 3:
                draw.polygon(curve, fill=fill, outline=outline if ow > 0 else None, width=ow)
            elif len(curve) >= 2 and col[3] > 0:
                draw.line(curve, fill=col, width=lw, joint="curve")

        elif kind in {"arc", "chord", "pieslice"}:
            x0, y0 = _scale_xy((_num(spec.get("x0"), 0.2), _num(spec.get("y0"), 0.2)), w, h)
            x1, y1 = _scale_xy((_num(spec.get("x1"), 0.8), _num(spec.get("y1"), 0.8)), w, h)
            start = _num(spec.get("start"), 0.0)
            end = _num(spec.get("end"), 180.0)
            box = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
            if kind == "arc":
                lw = max(1, int(round(_num(spec.get("width"), _num(spec.get("outline_width"), 3.0)) * ss)))
                draw.arc(box, start=start, end=end, fill=outline if outline[3] > 0 else fill, width=lw)
            elif kind == "chord":
                draw.chord(box, start=start, end=end, fill=fill, outline=outline if ow > 0 else None, width=ow)
            else:
                draw.pieslice(box, start=start, end=end, fill=fill, outline=outline if ow > 0 else None, width=ow)

        elif kind == "star":
            cx, cy = _scale_xy((_num(spec.get("cx"), 0.5), _num(spec.get("cy"), 0.5)), w, h)
            or_raw = _num(spec.get("outer_r"), 0.08)
            ir_raw = _num(spec.get("inner_r"), or_raw * 0.45)
            outer_r = max(2.0, or_raw * (min(w, h) if or_raw <= 1.5 else ss))
            inner_r = max(1.0, ir_raw * (min(w, h) if ir_raw <= 1.5 else ss))
            pts = _star_points(cx, cy, outer_r, inner_r, spikes=max(3, _opt_int(spec.get("spikes"), 5)))
            draw.polygon(pts, fill=fill, outline=outline if ow > 0 else None, width=ow)

        elif kind == "cloud":
            cx, cy = _scale_xy((_num(spec.get("cx"), 0.5), _num(spec.get("cy"), 0.25)), w, h)
            s_raw = _num(spec.get("scale"), 0.07)
            sr = max(4.0, s_raw * (min(w, h) if s_raw <= 1.5 else ss))
            puffs = [(-0.9, 0.15, 0.65), (-0.35, -0.22, 0.8), (0.35, -0.15, 0.72), (0.85, 0.18, 0.58), (0.0, 0.22, 0.7)]
            for ox, oy, mult in puffs:
                px, py, r = cx + ox * sr, cy + oy * sr, sr * mult
                draw.ellipse([px - r, py - r, px + r, py + r], fill=fill)

        elif kind == "heart":
            cx, cy = _scale_xy((_num(spec.get("cx"), 0.5), _num(spec.get("cy"), 0.5)), w, h)
            s_raw = _num(spec.get("scale"), 0.22)
            sr = max(2.0, s_raw * (min(w, h) if s_raw <= 1.5 else ss) / 16.0)
            pts = []
            for i in range(90):
                t = (2 * math.pi * i) / 90.0
                hx = 16 * (math.sin(t) ** 3)
                hy = -(13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t))
                pts.append((cx + hx * sr, cy + hy * sr))
            draw.polygon(pts, fill=fill, outline=outline if ow > 0 else None, width=ow)

        elif kind == "text":
            tx, ty = _scale_xy((_num(spec.get("x"), 0.5), _num(spec.get("y"), 0.1)), w, h)
            txt = str(spec.get("text") or "")
            fsize = max(10, int(round(_num(spec.get("size"), 28.0) * ss)))
            font = _load_font(fsize)
            tcol = _parse_rgba(spec.get("color") or spec.get("fill") or "#1E293B", (30, 41, 59, 255))
            anchor = str(spec.get("anchor") or "mm")
            if txt:
                draw.text((tx, ty), txt, font=font, fill=tcol, anchor=anchor)

        canvas = Image.alpha_composite(canvas, layer)

    if ss > 1:
        return canvas.resize((cw, ch), Image.Resampling.LANCZOS)
    return canvas


def _preset_shapes(subject: str) -> tuple[str, str, list[dict[str, Any]]]:
    """Return (title, background_hex, layered_shapes) for rich built-in illustration templates."""
    key = (subject or "").strip().lower()

    if any(k in key for k in ("sunset", "mountain", "landscape", "lake", "scenery", "nature", "cabin")):
        shapes: list[dict[str, Any]] = [
            {"type": "linear_gradient", "colors": ["#23324A", "#5C6487", "#C88C7E", "#E8B98D", "#F2DEC0"], "angle": 90},
            {"type": "radial_shade", "cx": 0.64, "cy": 0.44, "rx": 0.24, "ry": 0.34, "color": "#FFF0C2B0", "softness": 2.0},
            {"type": "ellipse", "cx": 0.64, "cy": 0.44, "rx": 0.068, "ry": 0.12, "gradient": ["#FFF8E2", "#F4C284"], "angle": 90},
            {"type": "cloud", "cx": 0.24, "cy": 0.22, "scale": 0.085, "fill": "#EED8C8", "opacity": 0.55},
            {"type": "cloud", "cx": 0.78, "cy": 0.18, "scale": 0.065, "fill": "#F3DFCC", "opacity": 0.48},
            # Atmospheric mountain layers
            {"type": "polygon", "points": [[0.0, 0.66], [0.14, 0.44], [0.30, 0.56], [0.46, 0.36], [0.62, 0.54], [0.80, 0.39], [1.0, 0.59], [1.0, 0.68], [0.0, 0.68]], "gradient": ["#6D728A", "#4F5970"], "angle": 90},
            {"type": "polygon", "points": [[0.0, 0.68], [0.18, 0.48], [0.38, 0.60], [0.55, 0.46], [0.76, 0.58], [0.92, 0.47], [1.0, 0.62], [1.0, 0.70], [0.0, 0.70]], "gradient": ["#3B4D61", "#2A3948"], "angle": 90},
            # Snow rim highlights
            {"type": "polygon", "points": [[0.46, 0.36], [0.51, 0.42], [0.47, 0.42], [0.43, 0.43]], "fill": "#F5DEC8", "opacity": 0.65},
            {"type": "polygon", "points": [[0.80, 0.39], [0.85, 0.45], [0.80, 0.44], [0.76, 0.45]], "fill": "#F5DEC8", "opacity": 0.6},
            # Calm lake + reflected sun
            {"type": "linear_gradient", "bounds": [0.0, 0.66, 1.0, 1.0], "colors": ["#B89486", "#5D697A", "#2C3A47", "#1D2730"], "angle": 90},
            {"type": "radial_shade", "cx": 0.64, "cy": 0.74, "rx": 0.14, "ry": 0.10, "color": "#FAD79D88", "softness": 2.0},
            {"type": "line", "points": [[0.56, 0.71], [0.72, 0.71]], "width": 2.5, "outline": "#F7DFB4", "opacity": 0.65},
            {"type": "line", "points": [[0.53, 0.75], [0.75, 0.75]], "width": 2.2, "outline": "#F4D19E", "opacity": 0.55},
            {"type": "line", "points": [[0.58, 0.79], [0.70, 0.79]], "width": 2.0, "outline": "#EFC58F", "opacity": 0.45},
            {"type": "line", "points": [[0.60, 0.84], [0.68, 0.84]], "width": 1.6, "outline": "#E7B780", "opacity": 0.35},
            # Left foreground peninsula + cabin
            {"type": "polygon", "points": [[0.0, 0.68], [0.36, 0.69], [0.46, 0.76], [0.30, 0.84], [0.0, 0.88]], "gradient": ["#2A3A35", "#182320"], "angle": 90},
            {"type": "rounded_rect", "x0": 0.19, "y0": 0.64, "x1": 0.28, "y1": 0.72, "radius": 0.004, "fill": "#46352C", "outline": "#231A15", "outline_width": 2},
            {"type": "polygon", "points": [[0.175, 0.645], [0.235, 0.59], [0.295, 0.645]], "fill": "#2E2522", "outline": "#1C1614", "outline_width": 2},
            {"type": "rect", "x0": 0.215, "y0": 0.665, "x1": 0.25, "y1": 0.698, "fill": "#F4C77B", "outline": "#2E211B", "outline_width": 1.5},
            {"type": "radial_shade", "cx": 0.233, "cy": 0.682, "rx": 0.05, "ry": 0.06, "color": "#F7CB7C55", "softness": 2.2},
            # Pine trees silhouette
            {"type": "polygon", "points": [[0.05, 0.72], [0.08, 0.53], [0.11, 0.72]], "fill": "#192622"},
            {"type": "polygon", "points": [[0.09, 0.73], [0.125, 0.49], [0.16, 0.73]], "fill": "#14201D"},
            {"type": "polygon", "points": [[0.30, 0.74], [0.33, 0.57], [0.36, 0.74]], "fill": "#1A2925"},
            # Birds
            {"type": "bezier", "points": [[0.38, 0.28], [0.40, 0.255], [0.42, 0.28]], "width": 2.2, "outline": "#283344"},
            {"type": "bezier", "points": [[0.42, 0.28], [0.44, 0.255], [0.46, 0.28]], "width": 2.2, "outline": "#283344"},
            {"type": "bezier", "points": [[0.49, 0.24], [0.505, 0.22], [0.52, 0.24]], "width": 1.8, "outline": "#283344"},
            {"type": "bezier", "points": [[0.52, 0.24], [0.535, 0.22], [0.55, 0.24]], "width": 1.8, "outline": "#283344"},
        ]
        return ("Sunset Mountain Lake", "#23324A", shapes)

    if any(k in key for k in ("house", "home", "cottage")):
        shapes = [
            {"type": "linear_gradient", "colors": ["#8CB5C7", "#C8DCE4", "#EEF0EC"], "angle": 90},
            {"type": "radial_shade", "cx": 0.80, "cy": 0.20, "rx": 0.14, "ry": 0.20, "color": "#FFF6D6AA", "softness": 2.0},
            {"type": "ellipse", "cx": 0.80, "cy": 0.20, "rx": 0.048, "ry": 0.085, "fill": "#F8E3A6"},
            {"type": "cloud", "cx": 0.22, "cy": 0.20, "scale": 0.07, "fill": "#FFFFFF", "opacity": 0.85},
            {"type": "cloud", "cx": 0.56, "cy": 0.16, "scale": 0.055, "fill": "#FFFFFF", "opacity": 0.78},
            # Rolling hills & lawn
            {"type": "ellipse", "cx": 0.22, "cy": 0.78, "rx": 0.42, "ry": 0.22, "gradient": ["#8BAA84", "#6B8E6D"], "angle": 90},
            {"type": "ellipse", "cx": 0.78, "cy": 0.80, "rx": 0.45, "ry": 0.24, "gradient": ["#7FA17B", "#5D7F61"], "angle": 90},
            {"type": "linear_gradient", "bounds": [0.0, 0.70, 1.0, 1.0], "colors": ["#759871", "#4F6F52"], "angle": 90},
            # Winding path
            {"type": "polygon", "points": [[0.45, 0.76], [0.55, 0.76], [0.64, 1.0], [0.36, 1.0]], "gradient": ["#D7CEBE", "#B9AE9A"], "angle": 90},
            # Ground shadow
            {"type": "radial_shade", "cx": 0.50, "cy": 0.78, "rx": 0.24, "ry": 0.04, "color": "#1E2A2080", "softness": 2.0},
            # House walls + side shade
            {"type": "rect", "x0": 0.34, "y0": 0.46, "x1": 0.66, "y1": 0.76, "gradient": ["#EFE8DB", "#DDD3C0"], "outline": "#3F3A34", "outline_width": 2.5},
            {"type": "rect", "x0": 0.58, "y0": 0.46, "x1": 0.66, "y1": 0.76, "fill": "#2D2926", "opacity": 0.08},
            # Chimney
            {"type": "rect", "x0": 0.56, "y0": 0.29, "x1": 0.61, "y1": 0.44, "fill": "#8F5F53", "outline": "#3A2722", "outline_width": 2},
            # Pitched roof
            {"type": "polygon", "points": [[0.30, 0.47], [0.50, 0.26], [0.70, 0.47]], "gradient": ["#6C584C", "#463830"], "outline": "#261E19", "outline_width": 2.5},
            # Door + knob
            {"type": "rounded_rect", "x0": 0.46, "y0": 0.58, "x1": 0.54, "y1": 0.76, "radius": 0.008, "gradient": ["#8D6B52", "#694D3A"], "outline": "#2D211A", "outline_width": 2},
            {"type": "ellipse", "cx": 0.525, "cy": 0.675, "rx": 0.005, "ry": 0.009, "fill": "#E8CE8E"},
            # Windows
            {"type": "rounded_rect", "x0": 0.37, "y0": 0.54, "x1": 0.435, "y1": 0.64, "radius": 0.006, "gradient": ["#D9EAF0", "#95BAC8"], "outline": "#3F3A34", "outline_width": 2},
            {"type": "line", "points": [[0.4025, 0.54], [0.4025, 0.64]], "width": 2, "outline": "#3F3A34"},
            {"type": "line", "points": [[0.37, 0.59], [0.435, 0.59]], "width": 2, "outline": "#3F3A34"},
            {"type": "rounded_rect", "x0": 0.565, "y0": 0.54, "x1": 0.63, "y1": 0.64, "radius": 0.006, "gradient": ["#D9EAF0", "#95BAC8"], "outline": "#3F3A34", "outline_width": 2},
            {"type": "line", "points": [[0.5975, 0.54], [0.5975, 0.64]], "width": 2, "outline": "#3F3A34"},
            {"type": "line", "points": [[0.565, 0.59], [0.63, 0.59]], "width": 2, "outline": "#3F3A34"},
            # Tree left
            {"type": "rect", "x0": 0.165, "y0": 0.56, "x1": 0.205, "y1": 0.77, "fill": "#5D483A", "outline": "#2D211A", "outline_width": 2},
            {"type": "ellipse", "cx": 0.185, "cy": 0.47, "rx": 0.085, "ry": 0.14, "gradient": ["#6C9168", "#416143"], "outline": "#293F2B", "outline_width": 2},
            {"type": "ellipse", "cx": 0.16, "cy": 0.43, "rx": 0.045, "ry": 0.075, "fill": "#93B786", "opacity": 0.55},
            # Bush right
            {"type": "ellipse", "cx": 0.76, "cy": 0.72, "rx": 0.06, "ry": 0.075, "gradient": ["#5E865F", "#3B5B40"], "outline": "#263B2A", "outline_width": 1.8},
        ]
        return ("Cozy Illustrated House", "#8CB5C7", shapes)

    if any(k in key for k in ("robot", "bot", "android", "mech", "brady")):
        shapes = [
            {"type": "linear_gradient", "colors": ["#141D25", "#1E2B36", "#131B22"], "angle": 120},
            {"type": "radial_shade", "cx": 0.50, "cy": 0.45, "rx": 0.36, "ry": 0.45, "color": "#7FA8A035", "softness": 2.0},
            {"type": "radial_shade", "cx": 0.50, "cy": 0.87, "rx": 0.20, "ry": 0.04, "color": "#050709BB", "softness": 2.0},
            # Antenna
            {"type": "line", "points": [[0.50, 0.16], [0.50, 0.22]], "width": 5, "outline": "#93A6B0"},
            {"type": "ellipse", "cx": 0.50, "cy": 0.14, "rx": 0.016, "ry": 0.028, "fill": "#86B8AE", "outline": "#D2E6E2", "outline_width": 2},
            # Legs
            {"type": "rounded_rect", "x0": 0.43, "y0": 0.68, "x1": 0.48, "y1": 0.84, "radius": 0.015, "gradient": ["#5A6B78", "#35414B"], "outline": "#1C242B", "outline_width": 2.5},
            {"type": "rounded_rect", "x0": 0.52, "y0": 0.68, "x1": 0.57, "y1": 0.84, "radius": 0.015, "gradient": ["#5A6B78", "#35414B"], "outline": "#1C242B", "outline_width": 2.5},
            {"type": "rounded_rect", "x0": 0.415, "y0": 0.82, "x1": 0.49, "y1": 0.87, "radius": 0.015, "fill": "#2F3B45", "outline": "#182026", "outline_width": 2},
            {"type": "rounded_rect", "x0": 0.51, "y0": 0.82, "x1": 0.585, "y1": 0.87, "radius": 0.015, "fill": "#2F3B45", "outline": "#182026", "outline_width": 2},
            # Arms
            {"type": "rounded_rect", "x0": 0.34, "y0": 0.44, "x1": 0.39, "y1": 0.66, "radius": 0.018, "gradient": ["#728490", "#46545F"], "outline": "#1C242B", "outline_width": 2.5},
            {"type": "rounded_rect", "x0": 0.61, "y0": 0.44, "x1": 0.66, "y1": 0.66, "radius": 0.018, "gradient": ["#728490", "#46545F"], "outline": "#1C242B", "outline_width": 2.5},
            # Torso
            {"type": "rounded_rect", "x0": 0.395, "y0": 0.42, "x1": 0.605, "y1": 0.70, "radius": 0.032, "gradient": ["#8FA1AD", "#51616D"], "outline": "#1D262E", "outline_width": 3},
            {"type": "rounded_rect", "x0": 0.435, "y0": 0.48, "x1": 0.565, "y1": 0.61, "radius": 0.018, "fill": "#243039", "outline": "#121A20", "outline_width": 2},
            {"type": "ellipse", "cx": 0.475, "cy": 0.545, "rx": 0.018, "ry": 0.032, "fill": "#7FA8A0"},
            {"type": "line", "points": [[0.51, 0.53], [0.545, 0.53]], "width": 3, "outline": "#C4B39B"},
            {"type": "line", "points": [[0.51, 0.56], [0.54, 0.56]], "width": 3, "outline": "#8BB5AD"},
            # Head
            {"type": "rounded_rect", "x0": 0.40, "y0": 0.21, "x1": 0.60, "y1": 0.40, "radius": 0.04, "gradient": ["#A8B8C2", "#697B87"], "outline": "#1D262E", "outline_width": 3},
            {"type": "rounded_rect", "x0": 0.425, "y0": 0.255, "x1": 0.575, "y1": 0.355, "radius": 0.025, "fill": "#19232A", "outline": "#0E1418", "outline_width": 2},
            # Glowing calm visor eyes
            {"type": "radial_shade", "cx": 0.468, "cy": 0.305, "rx": 0.04, "ry": 0.06, "color": "#8EE0D055", "softness": 2.0},
            {"type": "radial_shade", "cx": 0.532, "cy": 0.305, "rx": 0.04, "ry": 0.06, "color": "#8EE0D055", "softness": 2.0},
            {"type": "ellipse", "cx": 0.468, "cy": 0.305, "rx": 0.018, "ry": 0.032, "fill": "#9AE0D1"},
            {"type": "ellipse", "cx": 0.532, "cy": 0.305, "rx": 0.018, "ry": 0.032, "fill": "#9AE0D1"},
        ]
        return ("Studio Companion Robot", "#141D25", shapes)

    if any(k in key for k in ("flower", "rose", "sunflower", "botanical", "bloom")):
        shapes = [
            {"type": "linear_gradient", "colors": ["#EFF2EC", "#D8E0D5", "#C3CEC0"], "angle": 120},
            {"type": "radial_shade", "cx": 0.50, "cy": 0.40, "rx": 0.28, "ry": 0.38, "color": "#FFFFFF80", "softness": 1.8},
            # Curved stem
            {"type": "bezier", "points": [[0.50, 0.45], [0.46, 0.65], [0.51, 0.90]], "width": 10, "outline": "#426348"},
            # Leaves
            {"type": "polygon", "points": [[0.49, 0.72], [0.36, 0.64], [0.33, 0.70], [0.42, 0.77]], "gradient": ["#6E966C", "#456847"], "outline": "#29402C", "outline_width": 2},
            {"type": "polygon", "points": [[0.49, 0.64], [0.63, 0.56], [0.67, 0.62], [0.57, 0.69]], "gradient": ["#769E73", "#496D4B"], "outline": "#29402C", "outline_width": 2},
        ]
        # 10 layered petals with gradient shading
        for i in range(10):
            ang = math.radians(i * 36.0)
            px = 0.50 + math.cos(ang) * 0.088
            py = 0.39 + math.sin(ang) * 0.145
            shapes.append({
                "type": "ellipse",
                "cx": px,
                "cy": py,
                "rx": 0.048,
                "ry": 0.082,
                "gradient": ["#E9C4B8", "#C98578"],
                "outline": "#7E4B45",
                "outline_width": 1.8,
            })
        shapes.extend([
            {"type": "ellipse", "cx": 0.50, "cy": 0.39, "rx": 0.056, "ry": 0.098, "gradient": ["#F0CE78", "#BD8B3A"], "outline": "#6E4E1E", "outline_width": 2.2},
            {"type": "radial_shade", "cx": 0.485, "cy": 0.36, "rx": 0.03, "ry": 0.05, "color": "#FFF6D6AA", "softness": 2.0},
        ])
        return ("Botanical Shaded Flower", "#EFF2EC", shapes)

    if any(k in key for k in ("cat", "kitten", "kitty")):
        shapes = [
            {"type": "linear_gradient", "colors": ["#F1ECE4", "#DFD6C7"], "angle": 120},
            {"type": "radial_shade", "cx": 0.50, "cy": 0.80, "rx": 0.22, "ry": 0.05, "color": "#4F463D44", "softness": 2.0},
            # Curled tail
            {"type": "bezier", "points": [[0.58, 0.75], [0.76, 0.76], [0.75, 0.56], [0.69, 0.54]], "width": 18, "outline": "#4F5A64"},
            # Body
            {"type": "ellipse", "cx": 0.50, "cy": 0.66, "rx": 0.125, "ry": 0.175, "gradient": ["#6C7782", "#47515A"], "outline": "#232A30", "outline_width": 2.5},
            {"type": "ellipse", "cx": 0.50, "cy": 0.68, "rx": 0.072, "ry": 0.12, "fill": "#E8E1D8", "opacity": 0.85},
            # Ears
            {"type": "polygon", "points": [[0.40, 0.34], [0.41, 0.20], [0.47, 0.30]], "fill": "#5A656F", "outline": "#232A30", "outline_width": 2.5},
            {"type": "polygon", "points": [[0.42, 0.32], [0.42, 0.24], [0.455, 0.30]], "fill": "#D8A49B"},
            {"type": "polygon", "points": [[0.60, 0.34], [0.59, 0.20], [0.53, 0.30]], "fill": "#5A656F", "outline": "#232A30", "outline_width": 2.5},
            {"type": "polygon", "points": [[0.58, 0.32], [0.58, 0.24], [0.545, 0.30]], "fill": "#D8A49B"},
            # Head
            {"type": "ellipse", "cx": 0.50, "cy": 0.40, "rx": 0.11, "ry": 0.145, "gradient": ["#7A8590", "#515C66"], "outline": "#232A30", "outline_width": 2.5},
            # Eyes + highlights
            {"type": "ellipse", "cx": 0.455, "cy": 0.39, "rx": 0.018, "ry": 0.032, "fill": "#97B8A1", "outline": "#1C2227", "outline_width": 1.8},
            {"type": "ellipse", "cx": 0.455, "cy": 0.39, "rx": 0.008, "ry": 0.022, "fill": "#14181B"},
            {"type": "ellipse", "cx": 0.45, "cy": 0.38, "rx": 0.004, "ry": 0.007, "fill": "#FFFFFF"},
            {"type": "ellipse", "cx": 0.545, "cy": 0.39, "rx": 0.018, "ry": 0.032, "fill": "#97B8A1", "outline": "#1C2227", "outline_width": 1.8},
            {"type": "ellipse", "cx": 0.545, "cy": 0.39, "rx": 0.008, "ry": 0.022, "fill": "#14181B"},
            {"type": "ellipse", "cx": 0.54, "cy": 0.38, "rx": 0.004, "ry": 0.007, "fill": "#FFFFFF"},
            # Nose & mouth & whiskers
            {"type": "polygon", "points": [[0.492, 0.425], [0.508, 0.425], [0.50, 0.44]], "fill": "#C98D87"},
            {"type": "bezier", "points": [[0.50, 0.44], [0.49, 0.462], [0.478, 0.452]], "width": 2, "outline": "#232A30"},
            {"type": "bezier", "points": [[0.50, 0.44], [0.51, 0.462], [0.522, 0.452]], "width": 2, "outline": "#232A30"},
            {"type": "line", "points": [[0.43, 0.42], [0.35, 0.405]], "width": 1.6, "outline": "#2D353C"},
            {"type": "line", "points": [[0.43, 0.435], [0.345, 0.44]], "width": 1.6, "outline": "#2D353C"},
            {"type": "line", "points": [[0.57, 0.42], [0.65, 0.405]], "width": 1.6, "outline": "#2D353C"},
            {"type": "line", "points": [[0.57, 0.435], [0.655, 0.44]], "width": 1.6, "outline": "#2D353C"},
            # Collar + brass bell
            {"type": "rounded_rect", "x0": 0.42, "y0": 0.52, "x1": 0.58, "y1": 0.555, "radius": 0.014, "fill": "#965D56", "outline": "#422723", "outline_width": 1.8},
            {"type": "ellipse", "cx": 0.50, "cy": 0.562, "rx": 0.014, "ry": 0.025, "fill": "#DFC07A", "outline": "#5E4922", "outline_width": 1.5},
        ]
        return ("Illustrated Studio Cat", "#F1ECE4", shapes)

    if any(k in key for k in ("car", "sedan", "coupe", "vehicle")):
        shapes = [
            {"type": "linear_gradient", "colors": ["#2B3A4A", "#7A8D9A", "#DFCDB8"], "angle": 90},
            {"type": "linear_gradient", "bounds": [0.0, 0.68, 1.0, 1.0], "colors": ["#3A4046", "#23272B"], "angle": 90},
            {"type": "line", "points": [[0.04, 0.84], [0.22, 0.84]], "width": 5, "outline": "#D4C7AD", "opacity": 0.75},
            {"type": "line", "points": [[0.40, 0.84], [0.58, 0.84]], "width": 5, "outline": "#D4C7AD", "opacity": 0.75},
            {"type": "line", "points": [[0.76, 0.84], [0.94, 0.84]], "width": 5, "outline": "#D4C7AD", "opacity": 0.75},
            {"type": "radial_shade", "cx": 0.50, "cy": 0.74, "rx": 0.34, "ry": 0.045, "color": "#0A0D10AA", "softness": 2.0},
            # Body silhouette
            {"type": "polygon", "points": [[0.18, 0.66], [0.22, 0.52], [0.34, 0.49], [0.46, 0.36], [0.68, 0.36], [0.78, 0.50], [0.83, 0.54], [0.84, 0.66]], "gradient": ["#6C8E8A", "#3F5957", "#2A3E3D"], "outline": "#162121", "outline_width": 3},
            # Cabin windows
            {"type": "polygon", "points": [[0.38, 0.49], [0.47, 0.39], [0.66, 0.39], [0.74, 0.49]], "gradient": ["#B5CED4", "#4D6973"], "outline": "#1D2C31", "outline_width": 2},
            # Headlight & taillight
            {"type": "rounded_rect", "x0": 0.185, "y0": 0.565, "x1": 0.225, "y1": 0.605, "radius": 0.008, "fill": "#FAF0CE"},
            {"type": "radial_shade", "cx": 0.18, "cy": 0.585, "rx": 0.08, "ry": 0.06, "color": "#FAF0CE55", "softness": 2.0},
            {"type": "rounded_rect", "x0": 0.805, "y0": 0.555, "x1": 0.838, "y1": 0.595, "radius": 0.006, "fill": "#C96A63"},
            # Wheels
            {"type": "ellipse", "cx": 0.32, "cy": 0.67, "rx": 0.062, "ry": 0.11, "fill": "#1C2124", "outline": "#0B0D0F", "outline_width": 2},
            {"type": "ellipse", "cx": 0.32, "cy": 0.67, "rx": 0.036, "ry": 0.064, "gradient": ["#B9C2C7", "#6B767C"], "outline": "#293033", "outline_width": 2},
            {"type": "ellipse", "cx": 0.69, "cy": 0.67, "rx": 0.062, "ry": 0.11, "fill": "#1C2124", "outline": "#0B0D0F", "outline_width": 2},
            {"type": "ellipse", "cx": 0.69, "cy": 0.67, "rx": 0.036, "ry": 0.064, "gradient": ["#B9C2C7", "#6B767C"], "outline": "#293033", "outline_width": 2},
        ]
        return ("Sleek Illustrated Coupe", "#2B3A4A", shapes)

    if any(k in key for k in ("solar", "planet", "space", "galaxy")):
        shapes = [
            {"type": "linear_gradient", "colors": ["#0D131A", "#15202B", "#0C1117"], "angle": 125},
            {"type": "radial_shade", "cx": 0.16, "cy": 0.50, "rx": 0.28, "ry": 0.45, "color": "#EAB66866", "softness": 2.0},
            {"type": "ellipse", "cx": 0.14, "cy": 0.50, "rx": 0.11, "ry": 0.20, "gradient": ["#FFF0B8", "#E6A253"], "angle": 125},
            {"type": "arc", "x0": -0.25, "y0": 0.12, "x1": 0.38, "y1": 0.88, "start": -55, "end": 55, "width": 1.6, "outline": "#7FA8A055"},
            {"type": "arc", "x0": -0.35, "y0": 0.02, "x1": 0.56, "y1": 0.98, "start": -55, "end": 55, "width": 1.6, "outline": "#7FA8A045"},
            {"type": "arc", "x0": -0.45, "y0": -0.06, "x1": 0.78, "y1": 1.06, "start": -55, "end": 55, "width": 1.6, "outline": "#7FA8A035"},
            {"type": "ellipse", "cx": 0.36, "cy": 0.44, "rx": 0.024, "ry": 0.043, "gradient": ["#A9A197", "#5A5550"]},
            {"type": "ellipse", "cx": 0.49, "cy": 0.55, "rx": 0.036, "ry": 0.064, "gradient": ["#72A7B8", "#355E6E"]},
            {"type": "ellipse", "cx": 0.61, "cy": 0.41, "rx": 0.028, "ry": 0.050, "gradient": ["#C77F67", "#7A4535"]},
            {"type": "ellipse", "cx": 0.76, "cy": 0.54, "rx": 0.052, "ry": 0.092, "gradient": ["#D9C09C", "#8F785A"]},
            {"type": "arc", "x0": 0.67, "y0": 0.50, "x1": 0.85, "y1": 0.58, "start": -15, "end": 200, "width": 4, "outline": "#C9B48FD0"},
        ]
        for sx, sy, sr in ((0.42, 0.16, 0.004), (0.68, 0.14, 0.003), (0.86, 0.24, 0.004), (0.91, 0.78, 0.003), (0.56, 0.82, 0.003), (0.31, 0.76, 0.0025), (0.82, 0.38, 0.003)):
            shapes.append({"type": "star", "cx": sx, "cy": sy, "outer_r": sr * 2.2, "inner_r": sr * 0.8, "fill": "#E8EEF2CC"})
        return ("Solar System Illustration", "#0D131A", shapes)

    if any(k in key for k in ("tree", "forest", "oak")):
        shapes = [
            {"type": "linear_gradient", "colors": ["#B8CFD9", "#E5ECE8"], "angle": 90},
            {"type": "linear_gradient", "bounds": [0.0, 0.74, 1.0, 1.0], "colors": ["#7D9A76", "#4F6C4E"], "angle": 90},
            {"type": "radial_shade", "cx": 0.50, "cy": 0.82, "rx": 0.22, "ry": 0.045, "color": "#26362670", "softness": 2.0},
            {"type": "polygon", "points": [[0.46, 0.82], [0.475, 0.44], [0.525, 0.44], [0.545, 0.82]], "gradient": ["#6C5442", "#473528"], "outline": "#291E17", "outline_width": 2.5},
            {"type": "ellipse", "cx": 0.42, "cy": 0.42, "rx": 0.11, "ry": 0.17, "gradient": ["#678C63", "#3D5B3E"], "outline": "#273C29", "outline_width": 2},
            {"type": "ellipse", "cx": 0.58, "cy": 0.43, "rx": 0.105, "ry": 0.16, "gradient": ["#5D825A", "#38543A"], "outline": "#273C29", "outline_width": 2},
            {"type": "ellipse", "cx": 0.50, "cy": 0.30, "rx": 0.135, "ry": 0.19, "gradient": ["#7FA574", "#4A6D49"], "outline": "#273C29", "outline_width": 2},
            {"type": "ellipse", "cx": 0.46, "cy": 0.25, "rx": 0.06, "ry": 0.085, "fill": "#A8C99A", "opacity": 0.5},
        ]
        return ("Shaded Meadow Tree", "#B8CFD9", shapes)

    if any(k in key for k in ("heart", "love")):
        shapes = [
            {"type": "linear_gradient", "colors": ["#F5ECEB", "#E2CECB"], "angle": 125},
            {"type": "radial_shade", "cx": 0.50, "cy": 0.54, "rx": 0.22, "ry": 0.26, "color": "#B56A6655", "softness": 2.0},
            {"type": "heart", "cx": 0.50, "cy": 0.51, "scale": 0.52, "fill": "#BC6E68", "outline": "#6E3A36", "outline_width": 3},
            {"type": "ellipse", "cx": 0.43, "cy": 0.40, "rx": 0.032, "ry": 0.055, "fill": "#F3D3CE", "opacity": 0.55},
        ]
        return ("Soft Shaded Heart", "#F5ECEB", shapes)

    if any(k in key for k in ("person", "human", "man", "woman", "boy", "girl", "figure", "portrait", "character")):
        shapes = [
            {"type": "linear_gradient", "colors": ["#E9EDF0", "#CDD7DD"], "angle": 125},
            {"type": "radial_shade", "cx": 0.50, "cy": 0.42, "rx": 0.25, "ry": 0.35, "color": "#FFFFFF80", "softness": 1.8},
            {"type": "radial_shade", "cx": 0.50, "cy": 0.87, "rx": 0.14, "ry": 0.035, "color": "#39485250", "softness": 2.0},
            # Legs & shoes
            {"type": "rounded_rect", "x0": 0.45, "y0": 0.62, "x1": 0.492, "y1": 0.84, "radius": 0.014, "gradient": ["#40515E", "#29343D"], "outline": "#182026", "outline_width": 2},
            {"type": "rounded_rect", "x0": 0.508, "y0": 0.62, "x1": 0.55, "y1": 0.84, "radius": 0.014, "gradient": ["#40515E", "#29343D"], "outline": "#182026", "outline_width": 2},
            {"type": "rounded_rect", "x0": 0.44, "y0": 0.83, "x1": 0.498, "y1": 0.865, "radius": 0.012, "fill": "#222A30"},
            {"type": "rounded_rect", "x0": 0.502, "y0": 0.83, "x1": 0.56, "y1": 0.865, "radius": 0.012, "fill": "#222A30"},
            # Arms
            {"type": "rounded_rect", "x0": 0.395, "y0": 0.38, "x1": 0.432, "y1": 0.61, "radius": 0.016, "gradient": ["#769992", "#52706A"], "outline": "#2A3B38", "outline_width": 2},
            {"type": "rounded_rect", "x0": 0.568, "y0": 0.38, "x1": 0.605, "y1": 0.61, "radius": 0.016, "gradient": ["#769992", "#52706A"], "outline": "#2A3B38", "outline_width": 2},
            # Hands
            {"type": "ellipse", "cx": 0.413, "cy": 0.622, "rx": 0.015, "ry": 0.025, "fill": "#E2BCA0", "outline": "#7E5D47", "outline_width": 1.6},
            {"type": "ellipse", "cx": 0.587, "cy": 0.622, "rx": 0.015, "ry": 0.025, "fill": "#E2BCA0", "outline": "#7E5D47", "outline_width": 1.6},
            # Jacket / shirt torso
            {"type": "rounded_rect", "x0": 0.428, "y0": 0.365, "x1": 0.572, "y1": 0.64, "radius": 0.028, "gradient": ["#7EA49D", "#52726C"], "outline": "#283936", "outline_width": 2.4},
            # Neck
            {"type": "rect", "x0": 0.483, "y0": 0.32, "x1": 0.517, "y1": 0.38, "fill": "#D5AA8C"},
            # Hair & head
            {"type": "ellipse", "cx": 0.50, "cy": 0.245, "rx": 0.056, "ry": 0.095, "fill": "#3A312C"},
            {"type": "ellipse", "cx": 0.50, "cy": 0.26, "rx": 0.048, "ry": 0.082, "gradient": ["#EAC7AD", "#D2A78A"], "outline": "#6E4F3D", "outline_width": 2},
            {"type": "chord", "x0": 0.448, "y0": 0.175, "x1": 0.552, "y1": 0.28, "start": 185, "end": 355, "fill": "#3A312C"},
            # Face
            {"type": "ellipse", "cx": 0.483, "cy": 0.258, "rx": 0.006, "ry": 0.011, "fill": "#222A30"},
            {"type": "ellipse", "cx": 0.517, "cy": 0.258, "rx": 0.006, "ry": 0.011, "fill": "#222A30"},
            {"type": "bezier", "points": [[0.486, 0.295], [0.50, 0.312], [0.514, 0.295]], "width": 2.2, "outline": "#7E5345"},
        ]
        return ("Stylized Figure Illustration", "#E9EDF0", shapes)

    # Default clean abstract mountain/studio composition
    return _preset_shapes("sunset_landscape")


def _copy_image_to_clipboard_dib(img: Image.Image) -> bool:
    """Copy an RGB PIL Image onto the Windows clipboard as CF_DIB for Ctrl+V into MS Paint."""
    if sys.platform != "win32":
        return False
    import win32clipboard  # type: ignore[import-untyped]

    rgb = img.convert("RGB")
    buf = BytesIO()
    rgb.save(buf, "BMP")
    dib_bytes = buf.getvalue()[14:]  # Strip BITMAPFILEHEADER
    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib_bytes)
    finally:
        win32clipboard.CloseClipboard()
    return True


class PaintToolkit:
    """Professional MS Paint studio supporting Gemini reference-guided artwork, OpenCV cel/line-art tracing, layered scenes, and accurate live contour strokes."""

    def __init__(
        self,
        file_toolkit: FileToolkit,
        window_toolkit: Any | None = None,
        gui_toolkit: Any | None = None,
        process_launcher: Callable[[list[str]], Any] | None = None,
        api_key_getter: Callable[[], str] | None = None,
        interrupt_check: Callable[[], bool] | None = None,
    ):
        self.file_toolkit = file_toolkit
        self.window_toolkit = window_toolkit
        self.gui_toolkit = gui_toolkit
        self._launch = process_launcher or (lambda cmd: subprocess.Popen(cmd, shell=False))
        self._api_key_getter = api_key_getter
        self._interrupt_check = interrupt_check

    def set_interrupt_check(self, check_fn: Callable[[], bool] | None) -> None:
        self._interrupt_check = check_fn

    def _is_interrupted(self) -> bool:
        return bool(self._interrupt_check is not None and self._interrupt_check())

    def _interrupted_result(self, **extra: Any) -> dict[str, Any]:
        return {
            "interrupted": True,
            "drawn": False,
            "drawn_live": False,
            "opened_in_paint": False,
            "message": "Drawing stopped immediately by user.",
            **extra,
        }

    def _find_mspaint(self) -> str:
        found = shutil.which("mspaint.exe") or shutil.which("mspaint")
        if found:
            return found
        if sys.platform == "win32":
            cand = Path(r"C:\Windows\System32\mspaint.exe")
            if cand.is_file():
                return str(cand)
        return "mspaint.exe"

    def _default_output_path(self, title: str) -> Path:
        root = self.file_toolkit.allowed_roots[0]
        out_dir = root / "Pictures" / "BradyPaint"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return out_dir / f"{_slugify(title)}_{stamp}.png"

    def _resolve_output_path(self, title: str, output_path: str | None) -> Path:
        if output_path and output_path.strip():
            target = self.file_toolkit.resolve_safe_path(output_path.strip())
            if target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp"}:
                target = target.with_suffix(".png")
            target.parent.mkdir(parents=True, exist_ok=True)
            return target
        return self._default_output_path(title)

    def open_paint(self, file_path: str | None = None) -> dict[str, Any]:
        """Launch Windows MS Paint, optionally loading a permitted image file directly."""
        paint_exe = self._find_mspaint()
        cmd = [paint_exe]
        resolved: str | None = None
        if file_path and file_path.strip():
            safe = self.file_toolkit.resolve_safe_path(file_path.strip())
            if not safe.is_file():
                raise FileNotFoundError(f"Image file not found: '{safe}'.")
            cmd.append(str(safe))
            resolved = str(safe)
        self._launch(cmd)
        return {"launched": True, "executable": paint_exe, "file_path": resolved}

    def _resolve_api_key(self) -> str:
        if self._api_key_getter is not None:
            return str(self._api_key_getter() or "").strip()
        try:
            from config.settings import settings

            return str(settings.gemini_api_key or "").strip()
        except Exception:
            return ""

    def _capture_window_image(self, window_query: str | None = None) -> tuple[Image.Image, str]:
        """Capture an actual screenshot of a target window (e.g. Chrome, Brave, Paint) or the active monitor."""
        import mss

        crop_box: dict[str, int] | None = None
        source_label = "screen"
        if window_query and window_query.strip() and self.window_toolkit is not None:
            q = window_query.strip().lower()
            matched = None
            for win in self.window_toolkit.list_open_windows():
                if win.get("is_sensitive"):
                    continue
                title = str(win.get("title") or "").lower()
                proc = str(win.get("process_name") or "").lower()
                if q in title or q in proc:
                    matched = win
                    break
            if matched is not None:
                try:
                    focused_ok = bool(self.window_toolkit.backend.focus_handle(int(matched["handle"])))
                    if focused_ok:
                        time.sleep(0.28)
                except Exception:
                    focused_ok = False
                b = matched.get("bounds") or {}
                bx = int(b.get("left", 0))
                by = int(b.get("top", 0))
                bw = int(b.get("width", 0))
                bh = int(b.get("height", 0))
                if focused_ok and bx > -10000 and by > -10000 and bw >= 200 and bh >= 150:
                    w = max(200, bw)
                    h = max(150, bh)
                    left = max(0, bx)
                    top = max(0, by)
                    proc_l = str(matched.get("process_name") or "").lower()
                    title_l = str(matched.get("title") or "").lower()
                    # Trim OS chrome/toolbars for cleaner visual references
                    if any(k in proc_l or k in title_l for k in ("chrome", "brave", "msedge", "edge", "firefox")):
                        chrome_top = min(135, int(h * 0.17))
                        top += chrome_top
                        h = max(140, h - chrome_top - 12)
                    elif "mspaint" in proc_l or title_l.endswith("- paint"):
                        paint_top = min(175, int(h * 0.24))
                        top += paint_top
                        left += int(w * 0.04)
                        w = max(160, int(w * 0.92))
                        h = max(140, h - paint_top - max(38, int(h * 0.07)))
                    crop_box = {"left": left, "top": top, "width": w, "height": h}
                    source_label = f"window:{matched.get('title') or window_query}"

        from tools.computer_tools import _apply_privacy_blackout, get_active_window_title, is_sensitive_window_title

        fg_title = get_active_window_title()
        if is_sensitive_window_title(fg_title):
            raise PermissionError(f"Capture blocked for privacy: active window '{fg_title}' is sensitive.")
        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            if crop_box is None:
                shot = sct.grab(mon)
            else:
                try:
                    shot = sct.grab(crop_box)
                except Exception:
                    shot = sct.grab(mon)
            img = Image.frombytes("RGB", shot.size, shot.rgb)
            if crop_box is None:
                img, _ = _apply_privacy_blackout(img, img.size[0], img.size[1])
            return img, source_label

    def _load_reference_image(
        self,
        *,
        reference_path: str | None = None,
        reference_window: str | None = None,
        reference_url: str | None = None,
        use_current_screen: bool = False,
    ) -> tuple[Image.Image | None, str | None]:
        """Resolve an actual reference image from a local file, browser/app window, public URL, or screen."""
        if reference_path and reference_path.strip():
            safe = self.file_toolkit.resolve_safe_path(reference_path.strip())
            if not safe.is_file():
                raise FileNotFoundError(f"Reference image not found: '{safe}'.")
            with Image.open(safe) as im:
                return im.convert("RGB"), f"file:{safe.name}"

        if reference_url and reference_url.strip():
            import requests
            from tools.browser_tools import validate_public_url

            clean_url = validate_public_url(reference_url.strip())
            resp = requests.get(
                clean_url,
                timeout=12,
                headers={"User-Agent": "Mozilla/5.0 BradyAssistant/2.0"},
                allow_redirects=False,
                stream=True,
            )
            try:
                resp.raise_for_status()
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "image" not in ctype and not any(clean_url.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp")):
                    raise ValueError(f"URL did not return an image (Content-Type: {ctype}).")
                buf_parts: list[bytes] = []
                total = 0
                max_img_bytes = 8 * 1024 * 1024
                for chunk in resp.iter_content(chunk_size=32768):
                    if not chunk:
                        continue
                    rem = max_img_bytes - total
                    if rem <= 0:
                        break
                    buf_parts.append(chunk[:rem])
                    total += min(len(chunk), rem)
                data = b"".join(buf_parts)
                with Image.open(BytesIO(data)) as im:
                    return im.convert("RGB"), f"url:{clean_url[:80]}"
            finally:
                resp.close()

        if reference_window and reference_window.strip():
            return self._capture_window_image(reference_window.strip())

        if use_current_screen:
            return self._capture_window_image(None)

        return None, None

    def _save_image_and_open(
        self,
        img: Image.Image,
        title: str,
        output_path: str | None,
        open_in_paint: bool,
        delivery: str,
        width: int | None = None,
        height: int | None = None,
    ) -> tuple[Path, Image.Image, dict[str, Any]]:
        out = img.convert("RGBA") if img.mode == "RGBA" else img.convert("RGB")
        if width and height:
            tw, th = max(256, min(2560, int(width))), max(256, min(2560, int(height)))
            if out.size != (tw, th):
                out = out.copy()
                out.thumbnail((tw, th), Image.Resampling.LANCZOS)
        save_path = self._resolve_output_path(title or "artwork", output_path)
        if save_path.suffix.lower() in {".jpg", ".jpeg", ".bmp"}:
            out.convert("RGB").save(save_path)
        else:
            out.save(save_path, format="PNG")
        delivery_info = {"opened_in_paint": False, "delivery": "saved_only"}
        if open_in_paint:
            delivery_info = self._deliver_to_paint(out, save_path, delivery)
        return save_path, out, delivery_info

    def generate_artwork(
        self,
        prompt: str,
        style: str = "digital_illustration",
        title: str | None = None,
        reference_path: str | None = None,
        reference_window: str | None = None,
        reference_url: str | None = None,
        use_current_screen: bool = False,
        width: int = 1280,
        height: int = 720,
        output_path: str | None = None,
        open_in_paint: bool = True,
        delivery: str = "file",
    ) -> dict[str, Any]:
        """
        Generate accurate, professional studio-grade artwork using Gemini native image generation
        (optionally conditioned directly on a REAL reference screenshot from Chrome/Brave/Paint/file/URL),
        with automatic offline OpenCV stylization fallback if cloud generation fails.
        """
        clean_prompt = (prompt or "").strip()
        if not clean_prompt:
            raise ValueError("prompt cannot be empty.")
        if self._is_interrupted():
            return self._interrupted_result(title=clean_prompt[:48])

        ref_img, ref_source = self._load_reference_image(
            reference_path=reference_path,
            reference_window=reference_window,
            reference_url=reference_url,
            use_current_screen=use_current_screen,
        )
        if self._is_interrupted():
            return self._interrupted_result(title=clean_prompt[:48])
        style_key = (style or "digital_illustration").strip().lower()
        style_desc = _ART_STYLE_PROMPTS.get(style_key, _ART_STYLE_PROMPTS["digital_illustration"])
        aspect = _fit_aspect_ratio(width, height)
        art_title = (title or clean_prompt[:48]).strip()
        api_key = self._resolve_api_key()

        cropped_subject = False
        if ref_img is not None:
            ref_img, cropped_subject = _isolate_single_reference_subject(
                ref_img, clean_prompt, ref_source, api_key
            )
            if self._is_interrupted():
                return self._interrupted_result(title=art_title)

        ref_instruction = (
            "Use the attached image as your EXACT visual reference for likeness, silhouette, proportions, "
            "eye/mask geometry, colors, and fine signature details. Draw ONE clean finished centerpiece artwork "
            "centered on a neat uncluttered background (do NOT copy browser tabs, search bars, or UI chrome). "
            if ref_img is not None
            else ""
        )
        full_prompt = f"{ref_instruction}Subject: {clean_prompt}. Style: {style_desc}."

        last_err: str | None = None
        if api_key:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key, http_options={"timeout": 45000})
            contents: list[Any] = [full_prompt]
            if ref_img is not None:
                ref_copy = ref_img.copy()
                ref_copy.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
                buf = BytesIO()
                ref_copy.save(buf, format="PNG")
                contents.append(types.Part.from_bytes(data=buf.getvalue(), mime_type="image/png"))

            for model_name in DEFAULT_IMAGE_MODELS:
                if self._is_interrupted():
                    return self._interrupted_result(title=art_title)
                try:
                    resp = client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            response_modalities=["IMAGE", "TEXT"],
                            image_config=types.ImageConfig(aspect_ratio=aspect),
                        ),
                    )
                    if self._is_interrupted():
                        return self._interrupted_result(title=art_title)
                    candidates = getattr(resp, "candidates", None) or []
                    for cand in candidates:
                        parts = getattr(getattr(cand, "content", None), "parts", None) or []
                        for part in parts:
                            inline = getattr(part, "inline_data", None)
                            raw_data = getattr(inline, "data", None) if inline is not None else None
                            if raw_data:
                                gen_img = Image.open(BytesIO(raw_data)).convert("RGB")
                                save_path, saved_img, delivery_info = self._save_image_and_open(
                                    gen_img, art_title, output_path, open_in_paint, delivery, width=width, height=height
                                )
                                return {
                                    "drawn": True,
                                    "engine": model_name,
                                    "style": style_key,
                                    "title": art_title,
                                    "reference_used": ref_source,
                                    "file_path": str(save_path),
                                    "width": saved_img.width,
                                    "height": saved_img.height,
                                    **delivery_info,
                                }
                    last_err = f"{model_name} returned no image data."
                except Exception as exc:
                    last_err = redact_secrets(str(exc))[:240]
                    continue
        else:
            last_err = "GEMINI_API_KEY is not configured."

        # Automatic graceful fallback: if a real reference image exists, isolate & stylize cleanly offline via OpenCV!
        if self._is_interrupted():
            return self._interrupted_result(title=art_title)
        if ref_img is not None:
            cv_style = "clean_line_art" if style_key == "line_art" else (
                "pencil_sketch" if style_key == "pencil_sketch" else (
                    "watercolor" if style_key == "watercolor" else "cel_shaded"
                )
            )
            isolated = _center_on_clean_canvas(ref_img, width=width, height=height)
            styled = _stylize_image_cv(isolated, style=cv_style, colors=12)
            save_path, saved_img, delivery_info = self._save_image_and_open(
                styled, art_title, output_path, open_in_paint, delivery, width=width, height=height
            )
            return {
                "drawn": True,
                "engine": f"opencv_{cv_style}_fallback",
                "style": cv_style,
                "title": art_title,
                "reference_used": ref_source,
                "subject_isolated": cropped_subject,
                "cloud_note": last_err,
                "file_path": str(save_path),
                "width": saved_img.width,
                "height": saved_img.height,
                **delivery_info,
            }

        raise RuntimeError(
            f"Could not generate artwork via cloud image models ({last_err}). "
            "Provide a reference image/browser window or use paint_draw_preset / paint_trace_reference."
        )

    def trace_reference_to_art(
        self,
        style: str = "cel_shaded",
        title: str = "Reference Artwork",
        reference_path: str | None = None,
        reference_window: str | None = None,
        reference_url: str | None = None,
        use_current_screen: bool = True,
        colors: int = 12,
        width: int = 1280,
        height: int = 720,
        output_path: str | None = None,
        open_in_paint: bool = True,
        delivery: str = "file",
    ) -> dict[str, Any]:
        """Offline OpenCV pipeline converting a browser/screen/file reference into clean line-art, cel-shaded illustration, pencil sketch, or watercolor and opening in MS Paint."""
        ref_img, ref_source = self._load_reference_image(
            reference_path=reference_path,
            reference_window=reference_window,
            reference_url=reference_url,
            use_current_screen=use_current_screen if not (reference_path or reference_window or reference_url) else False,
        )
        if ref_img is None:
            raise ValueError("Provide reference_path, reference_window, reference_url, or use_current_screen=True.")
        if self._is_interrupted():
            return self._interrupted_result(title=title)
        api_key = self._resolve_api_key()
        ref_img, cropped_subject = _isolate_single_reference_subject(
            ref_img, title, ref_source, api_key
        )
        if self._is_interrupted():
            return self._interrupted_result(title=title)
        isolated = _center_on_clean_canvas(ref_img, width=width, height=height) if cropped_subject else ref_img
        styled = _stylize_image_cv(isolated, style=style, colors=colors)
        if self._is_interrupted():
            return self._interrupted_result(title=title)
        save_path, saved_img, delivery_info = self._save_image_and_open(
            styled, title or "Reference Artwork", output_path, open_in_paint, delivery, width=width, height=height
        )
        return {
            "drawn": True,
            "engine": f"opencv_{style}",
            "style": style,
            "title": title,
            "reference_used": ref_source,
            "subject_isolated": cropped_subject,
            "file_path": str(save_path),
            "width": saved_img.width,
            "height": saved_img.height,
            **delivery_info,
        }

    def live_sketch_image(
        self,
        reference_path: str | None = None,
        reference_window: str | None = None,
        reference_url: str | None = None,
        use_current_screen: bool = False,
        max_strokes: int = 75,
        launch_if_closed: bool = True,
    ) -> dict[str, Any]:
        """Extract accurate ordered vector contours from a reference/generated image and sketch them stroke-by-stroke on the real MS Paint canvas."""
        ref_img, ref_source = self._load_reference_image(
            reference_path=reference_path,
            reference_window=reference_window,
            reference_url=reference_url,
            use_current_screen=use_current_screen,
        )
        if ref_img is None:
            raise ValueError("Provide reference_path, reference_window, reference_url, or use_current_screen=True.")
        if self._is_interrupted():
            return self._interrupted_result(actions_executed=0, contour_count=0)
        contours = _extract_image_contours_normalized(ref_img, max_strokes=max_strokes)
        if not contours:
            raise RuntimeError("No clear contours detected in the reference image.")
        if self._is_interrupted():
            return self._interrupted_result(actions_executed=0, contour_count=0)
        actions = [{"type": "polyline", "points": pts} for pts in contours]
        res = self.live_draw(actions=actions, launch_if_closed=launch_if_closed, stroke_delay=0.008)
        res["reference_used"] = ref_source
        res["contour_count"] = len(contours)
        return res

    def _deliver_to_paint(self, img: Image.Image, save_path: Path, delivery: str) -> dict[str, Any]:
        mode = (delivery or "file").strip().lower()
        if mode == "clipboard_paste" and self.gui_toolkit is not None:
            copied = _copy_image_to_clipboard_dib(img)
            if copied:
                self.open_paint()
                time.sleep(1.2)
                if self.window_toolkit is not None:
                    try:
                        self.window_toolkit.focus_window("Paint")
                    except Exception:
                        pass
                self.gui_toolkit.press_hotkey(["ctrl", "v"]) if hasattr(self.gui_toolkit, "press_hotkey") else self.gui_toolkit.hotkey(["ctrl", "v"])
                return {"opened_in_paint": True, "delivery": "clipboard_paste"}
        self.open_paint(str(save_path))
        return {"opened_in_paint": True, "delivery": "file"}

    def draw_scene(
        self,
        title: str,
        shapes: list[dict[str, Any]],
        width: int = 1280,
        height: int = 720,
        background: str = "#F2F4F7",
        output_path: str | None = None,
        open_in_paint: bool = True,
        delivery: str = "file",
    ) -> dict[str, Any]:
        """Render a custom layered, anti-aliased illustration from structured shape/gradient specs and open in MS Paint."""
        if not shapes:
            raise ValueError("shapes list must contain at least one element.")
        if self._is_interrupted():
            return self._interrupted_result(title=title)
        img = render_scene_image(shapes, width=width, height=height, background=background, supersample=2)
        if self._is_interrupted():
            return self._interrupted_result(title=title)
        save_path = self._resolve_output_path(title or "artwork", output_path)
        if save_path.suffix.lower() in {".jpg", ".jpeg", ".bmp"}:
            img.convert("RGB").save(save_path)
        else:
            img.save(save_path, format="PNG")
        delivery_info = {"opened_in_paint": False, "delivery": "saved_only"}
        if open_in_paint:
            delivery_info = self._deliver_to_paint(img, save_path, delivery)
        return {
            "drawn": True,
            "title": title,
            "file_path": str(save_path),
            "width": img.width,
            "height": img.height,
            "shape_count": len(shapes),
            **delivery_info,
        }

    def draw_preset(
        self,
        subject: str,
        output_path: str | None = None,
        width: int = 1280,
        height: int = 720,
        open_in_paint: bool = True,
        delivery: str = "file",
    ) -> dict[str, Any]:
        """Render a built-in professionally shaded illustration preset (sunset_landscape, house, robot, flower, cat, car, tree, human_figure, solar_system, heart) and open in MS Paint."""
        title, bg, shapes = _preset_shapes(subject)
        res = self.draw_scene(
            title=title,
            shapes=shapes,
            width=width,
            height=height,
            background=bg,
            output_path=output_path,
            open_in_paint=open_in_paint,
            delivery=delivery,
        )
        res["preset"] = subject
        return res

    def live_draw(
        self,
        actions: list[dict[str, Any]],
        launch_if_closed: bool = True,
        stroke_delay: float = 0.015,
    ) -> dict[str, Any]:
        """
        Execute live mouse strokes directly on the Windows MS Paint canvas using normalized (0..1) coordinates.
        Actions:
          - {"type": "line", "x0": 0.2, "y0": 0.2, "x1": 0.8, "y1": 0.8}
          - {"type": "polyline", "points": [[0.2, 0.5], [0.5, 0.2], [0.8, 0.5]]}
          - {"type": "rect", "x0": 0.3, "y0": 0.3, "x1": 0.7, "y1": 0.7}
          - {"type": "circle"|"ellipse", "cx": 0.5, "cy": 0.5, "rx": 0.15, "ry": 0.2}
          - {"type": "dot", "x": 0.5, "y": 0.5}
          - {"type": "select_color", "name": "Red"|"Blue"|...}  (clicks Paint ribbon swatch via UIA if exposed)
          - {"type": "select_tool", "name": "Pencil"|"Fill"|"Brushes"|"Eraser"|"Oval"|"Rectangle"}
          - {"type": "fill_at", "x": 0.5, "y": 0.5}
        """
        if not actions:
            raise ValueError("actions list cannot be empty.")
        if self.gui_toolkit is None or self.window_toolkit is None:
            raise RuntimeError("Live MS Paint drawing requires Windows GUI & Window toolkits.")

        def _find_paint_win() -> dict[str, Any] | None:
            for win in self.window_toolkit.list_open_windows():
                title = str(win.get("title") or "").lower()
                proc = str(win.get("process_name") or "").lower()
                if "mspaint" in proc or title.endswith("- paint") or title == "paint":
                    return win
            return None

        paint_win = _find_paint_win()
        if paint_win is None and launch_if_closed:
            self.open_paint()
            for _ in range(12):
                time.sleep(0.3)
                paint_win = _find_paint_win()
                if paint_win is not None:
                    break
        if paint_win is None:
            raise RuntimeError("Could not find an open MS Paint window.")

        handle = int(paint_win["handle"])
        self.window_toolkit.backend.focus_handle(handle)
        time.sleep(0.25)
        bounds = paint_win.get("bounds") or {}
        win_l = int(bounds.get("left", 0))
        win_t = int(bounds.get("top", 0))
        win_w = max(400, int(bounds.get("width", 1000)))
        win_h = max(300, int(bounds.get("height", 700)))

        # Safe interior white canvas region (excludes Win11 titlebar, top tool ribbon, bottom status bar)
        c_left = win_l + int(win_w * 0.06)
        c_right = win_l + int(win_w * 0.94)
        c_top = win_t + max(165, int(win_h * 0.24))
        c_bottom = win_t + win_h - max(48, int(win_h * 0.08))

        def _to_screen(nx: float, ny: float) -> tuple[int, int]:
            tx = max(0.0, min(1.0, float(nx)))
            ty = max(0.0, min(1.0, float(ny)))
            return (
                int(round(c_left + tx * (c_right - c_left))),
                int(round(c_top + ty * (c_bottom - c_top))),
            )

        def _drag_step(x0: int, y0: int, x1: int, y1: int, duration: float = 0.14) -> bool:
            if self._is_interrupted():
                return False
            drag_fn = getattr(self.gui_toolkit, "drag", None)
            if drag_fn is not None and self._interrupt_check is not None:
                try:
                    sig = inspect.signature(drag_fn)
                    if "interrupt_check" in sig.parameters:
                        drag_fn(int(x0), int(y0), int(x1), int(y1), interrupt_check=self._interrupt_check)
                        return not self._is_interrupted()
                except (TypeError, ValueError):
                    pass
            _call_gui_drag(self.gui_toolkit, x0, y0, x1, y1, duration=duration)
            return not self._is_interrupted()

        executed = 0
        delay = max(0.0, min(0.1, float(stroke_delay)))
        for act in actions:
            if self._is_interrupted():
                return self._interrupted_result(
                    actions_executed=executed,
                    canvas_region={"left": c_left, "top": c_top, "right": c_right, "bottom": c_bottom},
                )
            if not isinstance(act, dict):
                continue
            atype = str(act.get("type") or "").strip().lower()
            if atype in {"select_color", "select_tool"}:
                label = str(act.get("name") or "").strip()
                if label:
                    try:
                        from pywinauto import Desktop  # type: ignore[import-untyped]

                        ctrl = Desktop(backend="uia").window(handle=handle).child_window(title_re=f"(?i).*{re.escape(label)}.*")
                        ctrl.click_input()
                        executed += 1
                    except Exception:
                        pass
            elif atype == "line":
                x0, y0 = _to_screen(_num(act.get("x0"), 0.2), _num(act.get("y0"), 0.2))
                x1, y1 = _to_screen(_num(act.get("x1"), 0.8), _num(act.get("y1"), 0.8))
                if not _drag_step(x0, y0, x1, y1, duration=0.22):
                    return self._interrupted_result(
                        actions_executed=executed,
                        canvas_region={"left": c_left, "top": c_top, "right": c_right, "bottom": c_bottom},
                    )
                executed += 1
            elif atype == "rect":
                x0, y0 = _to_screen(_num(act.get("x0"), 0.3), _num(act.get("y0"), 0.3))
                x1, y1 = _to_screen(_num(act.get("x1"), 0.7), _num(act.get("y1"), 0.7))
                pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
                for a, b in zip(pts, pts[1:]):
                    if not _drag_step(a[0], a[1], b[0], b[1], duration=0.14):
                        return self._interrupted_result(
                            actions_executed=executed,
                            canvas_region={"left": c_left, "top": c_top, "right": c_right, "bottom": c_bottom},
                        )
                executed += 1
            elif atype in {"polyline"}:
                raw_pts = act.get("points") or []
                pts = [_to_screen(_num(p[0], 0.5), _num(p[1], 0.5)) for p in raw_pts if isinstance(p, (list, tuple)) and len(p) >= 2]
                for a, b in zip(pts, pts[1:]):
                    if not _drag_step(a[0], a[1], b[0], b[1], duration=0.08):
                        return self._interrupted_result(
                            actions_executed=executed,
                            canvas_region={"left": c_left, "top": c_top, "right": c_right, "bottom": c_bottom},
                        )
                executed += 1
            elif atype in {"circle", "ellipse"}:
                cx, cy = _num(act.get("cx"), 0.5), _num(act.get("cy"), 0.5)
                rx = _num(act.get("rx"), _num(act.get("r"), 0.14))
                ry = _num(act.get("ry"), _num(act.get("r"), 0.20))
                segs = max(12, min(40, _opt_int(act.get("segments"), 20)))
                ring = [
                    _to_screen(
                        cx + math.cos(2 * math.pi * i / segs) * rx,
                        cy + math.sin(2 * math.pi * i / segs) * ry,
                    )
                    for i in range(segs + 1)
                ]
                for a, b in zip(ring, ring[1:]):
                    if not _drag_step(a[0], a[1], b[0], b[1], duration=0.05):
                        return self._interrupted_result(
                            actions_executed=executed,
                            canvas_region={"left": c_left, "top": c_top, "right": c_right, "bottom": c_bottom},
                        )
                executed += 1
            elif atype in {"dot", "fill_at"}:
                px, py = _to_screen(_num(act.get("x"), 0.5), _num(act.get("y"), 0.5))
                _call_gui_click(self.gui_toolkit, px, py)
                executed += 1
            if delay > 0 and not self._is_interrupted():
                time.sleep(delay)

        return {
            "drawn_live": True,
            "actions_executed": executed,
            "canvas_region": {"left": c_left, "top": c_top, "right": c_right, "bottom": c_bottom},
        }
