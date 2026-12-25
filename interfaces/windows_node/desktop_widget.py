from __future__ import annotations

import math
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageTk
import requests


_TRANSPARENT_KEY = "#010203"


def _resolve_logo_path() -> Path | None:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "packaging" / "Brady_logo.png")
        candidates.append(Path(meipass) / "packaging" / "Brady_tray.png")
    exe_dir = Path(sys.executable).resolve().parent
    candidates.extend([
        exe_dir / "_internal" / "packaging" / "Brady_logo.png",
        exe_dir / "packaging" / "Brady_logo.png",
        Path(__file__).resolve().parents[2] / "packaging" / "Brady_logo.png",
        Path(__file__).resolve().parents[2] / "packaging" / "Brady_tray.png",
    ])
    for path in candidates:
        if path.is_file():
            return path
    return None


def _load_ui_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\segoeuib.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\seguisb.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, max(9, int(size)))
            except Exception:
                pass
    return ImageFont.load_default()


def _log_widget_error(msg: str) -> None:
    try:
        from config.settings import PROJECT_ROOT

        log_dir = PROJECT_ROOT / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_dir / "desktop_host.log", "a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"[{stamp}] [WIDGET] {msg}\n")
    except Exception:
        pass


def _sample_is_light_at(x: int, y: int, orb_size: int = 60) -> bool:
    """Sample screen luminance OUTSIDE the floating orb for royal pearl/obsidian adaptation."""
    if sys.platform != "win32":
        return False
    try:
        from core.win32_types import get_win32_libs

        user32, _k32, gdi32 = get_win32_libs()
        hdc = user32.GetDC(None)
        if not hdc:
            return False
        try:
            total = 0.0
            hits = 0
            offset = max(48, int(orb_size * 0.68) + 18)
            for dx, dy in ((0, -offset), (0, offset), (-offset, 0), (offset, 0)):
                px = max(0, x + dx)
                py = max(0, y + dy)
                col = int(gdi32.GetPixel(hdc, px, py))
                if col != -1 and col != 0xFFFFFFFF:
                    r = col & 0xFF
                    g = (col >> 8) & 0xFF
                    b = (col >> 16) & 0xFF
                    total += (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0
                    hits += 1
            return (total / hits) > 0.56 if hits else False
        finally:
            user32.ReleaseDC(None, hdc)
    except Exception:
        return False


def _make_clean_sloth_logo(raw: Image.Image, *, for_light_bg: bool = False) -> Image.Image:
    """Strip the white rounded-square background card so the sloth floats cleanly inside glass orbs."""
    rgba = raw.convert("RGBA")
    arr = np.asarray(rgba, dtype=np.float32)
    lum = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
    alpha = np.clip((215.0 - lum) / 145.0, 0.0, 1.0) * (arr[:, :, 3] / 255.0)
    out = np.zeros_like(arr, dtype=np.uint8)
    if for_light_bg:
        out[:, :, 0], out[:, :, 1], out[:, :, 2] = 22, 26, 34
    else:
        out[:, :, 0], out[:, :, 1], out[:, :, 2] = 242, 245, 250
    out[:, :, 3] = np.clip(alpha * 255.0, 0, 255).astype(np.uint8)
    return Image.fromarray(out, mode="RGBA")


def _paint_glass_disc(
    base_img: Image.Image,
    cx: int,
    cy: int,
    r: int,
    top_rgb: tuple[int, int, int],
    bot_rgb: tuple[int, int, int],
    rim_rgb: tuple[int, int, int],
    *,
    rim_width: int = 3,
    is_light: bool = False,
) -> None:
    """Paint a silky glossy optical glass disc matching the sleek in-app Flutter orb style."""
    d = max(4, r * 2)
    yy, xx = np.mgrid[0:d, 0:d].astype(np.float32)
    nx = (xx - r + 0.5) / max(1.0, float(r))
    ny = (yy - r + 0.5) / max(1.0, float(r))
    dist = np.sqrt(nx * nx + ny * ny)
    inside = dist <= 1.0

    # Diagonal top-left -> bottom-right royal glass gradient (matches Flutter BradyFloatingWidget!)
    gt = np.clip((nx * 0.4 + ny * 0.6 + 1.0) * 0.5, 0.0, 1.0)
    arr = np.zeros((d, d, 4), dtype=np.float32)
    for ch in range(3):
        arr[:, :, ch] = top_rgb[ch] * (1.0 - gt) + bot_rgb[ch] * gt

    # Soft feathered specular glass sheen across upper curve (no harsh flat cap!)
    spec_dist = np.sqrt(((nx + 0.14) / 0.78) ** 2 + ((ny + 0.52) / 0.42) ** 2)
    spec = np.clip(1.0 - spec_dist, 0.0, 1.0) ** 2.2
    spec_strength = 0.62 if is_light else 0.28
    for ch in range(3):
        arr[:, :, ch] = arr[:, :, ch] * (1.0 - spec * spec_strength) + 255.0 * (spec * spec_strength)

    # Single crisp delicate rim border matching the in-app orb
    rim_norm = max(0.0, 1.0 - (rim_width / max(1.0, float(r))))
    on_rim = inside & (dist >= rim_norm)
    for ch in range(3):
        arr[:, :, ch] = np.where(on_rim, rim_rgb[ch], arr[:, :, ch])

    # Clean binary alpha inside Tk -transparentcolor window avoids dark fringe halos
    arr[:, :, 3] = np.where(inside, 255.0, 0.0)
    disc = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGBA")
    base_img.alpha_composite(disc, (cx - r, cy - r))


def _draw_orb_icon(
    draw: ImageDraw.ImageDraw,
    icon_id: str,
    cx: int,
    cy: int,
    r: int,
    color: tuple[int, int, int, int],
) -> None:
    """Clean bold vector glyphs matching Brady's high-contrast royal option orbs."""
    lw = max(2, r // 5)
    if icon_id == "mic":
        draw.rounded_rectangle(
            [cx - r // 3, cy - r * 2 // 3, cx + r // 3, cy + r // 6],
            radius=max(3, r // 3),
            outline=color,
            width=lw,
        )
        draw.arc([cx - r * 3 // 5, cy - r // 3, cx + r * 3 // 5, cy + r // 2], 0, 180, fill=color, width=lw)
        draw.line([cx, cy + r // 2, cx, cy + r * 4 // 5], fill=color, width=lw)
        draw.line([cx - r // 3, cy + r * 4 // 5, cx + r // 3, cy + r * 4 // 5], fill=color, width=lw)
    elif icon_id == "chat":
        draw.rounded_rectangle(
            [cx - r * 3 // 4, cy - r * 3 // 5, cx + r * 3 // 4, cy + r // 3],
            radius=max(4, r // 3),
            outline=color,
            width=lw,
        )
        draw.polygon(
            [(cx - r // 3, cy + r // 3), (cx - r // 2, cy + r * 3 // 4), (cx + r // 8, cy + r // 3)],
            fill=color,
        )
    elif icon_id == "cmd":
        draw.polygon(
            [
                (cx + r // 8, cy - r * 4 // 5),
                (cx - r // 2, cy + r // 10),
                (cx, cy + r // 10),
                (cx - r // 6, cy + r * 4 // 5),
                (cx + r // 2, cy - r // 8),
                (cx, cy - r // 8),
            ],
            fill=color,
        )
    elif icon_id == "voice":
        for ox, hh in ((-0.54, 0.34), (-0.18, 0.74), (0.18, 0.54), (0.54, 0.36)):
            bx = int(cx + ox * r)
            bh = int(hh * r)
            draw.line([bx, cy - bh, bx, cy + bh], fill=color, width=max(2, lw))
    elif icon_id == "docx":
        draw.rounded_rectangle(
            [cx - r * 3 // 5, cy - r * 3 // 4, cx + r * 3 // 5, cy + r * 3 // 4],
            radius=max(3, r // 5),
            outline=color,
            width=lw,
        )
        for dy in (-0.28, 0.04, 0.36):
            yy = int(cy + dy * r)
            draw.line([cx - r // 3, yy, cx + r // 3, yy], fill=color, width=max(2, lw))
    elif icon_id == "screen":
        draw.arc([cx - r * 4 // 5, cy - r // 2, cx + r * 4 // 5, cy + r // 2], 195, 345, fill=color, width=lw)
        draw.arc([cx - r * 4 // 5, cy - r // 2, cx + r * 4 // 5, cy + r // 2], 15, 165, fill=color, width=lw)
        pr = max(3, r // 4)
        draw.ellipse([cx - pr, cy - pr, cx + pr, cy + pr], fill=color)
    elif icon_id == "reminders":
        # Crisp bell glyph
        bw = max(4, r * 3 // 5)
        draw.pieslice([cx - bw, cy - r * 3 // 4, cx + bw, cy + r // 5], 180, 360, outline=color, width=lw)
        draw.line([cx - bw, cy - r // 6, cx - bw * 6 // 5, cy + r * 2 // 5], fill=color, width=lw)
        draw.line([cx + bw, cy - r // 6, cx + bw * 6 // 5, cy + r * 2 // 5], fill=color, width=lw)
        draw.line([cx - bw * 6 // 5, cy + r * 2 // 5, cx + bw * 6 // 5, cy + r * 2 // 5], fill=color, width=lw)
        cl = max(2, r // 5)
        draw.ellipse([cx - cl, cy + r * 2 // 5, cx + cl, cy + r * 4 // 5], fill=color)
    else:
        draw.rounded_rectangle(
            [cx - r * 3 // 5, cy - r * 3 // 5, cx + r * 3 // 5, cy + r * 3 // 5],
            radius=max(3, r // 4),
            outline=color,
            width=lw,
        )
        draw.line([cx - r // 5, cy + r // 5, cx + r // 3, cy - r // 3], fill=color, width=lw)
        draw.line([cx, cy - r // 3, cx + r // 3, cy - r // 3], fill=color, width=lw)
        draw.line([cx + r // 3, cy - r // 3, cx + r // 3, cy], fill=color, width=lw)


def _draw_count_badge(
    draw: ImageDraw.ImageDraw,
    bx: int,
    by: int,
    count: int,
    ss: int,
    *,
    is_light: bool = False,
    radius_px: int = 10,
) -> None:
    """Draw a high-contrast numeric notification pill (1, 2, ..., 9+) on an orb."""
    if count <= 0:
        return
    txt = "9+" if count > 9 else str(count)
    r = max(8, int(radius_px)) * ss
    font = _load_ui_font(max(9, int(radius_px * 1.15)) * ss, bold=True)
    bbox = draw.textbbox((0, 0), txt, font=font)
    tw = bbox[2] - bbox[0]
    w = max(r * 2, tw + 9 * ss)
    h = r * 2
    rim = (255, 255, 255, 255) if is_light else (16, 19, 25, 255)
    x0 = bx - w // 2
    y0 = by - h // 2
    draw.rounded_rectangle([x0 - 2 * ss, y0 - 2 * ss, x0 + w + 2 * ss, y0 + h + 2 * ss], radius=h // 2 + 2 * ss, fill=rim)
    draw.rounded_rectangle([x0, y0, x0 + w, y0 + h], radius=h // 2, fill=(239, 68, 68, 255))
    draw.text((bx, by), txt, font=font, fill=(255, 255, 255, 255), anchor="mm")


def render_floating_orb_frame(
    size: int = 108,
    *,
    angle_deg: float = 0.0,
    scale: float = 1.0,
    online: bool = True,
    live_active: bool = False,
    logo_img: Image.Image | None = None,
    is_light: bool = False,
    unread_reminders: int = 0,
) -> Image.Image:
    """
    Render one clean frame matching the sleek in-app Flutter royal-glass orb:
    single glossy gradient sphere, thin crisp luminous rim, background-free sloth,
    and tiny bottom-right jewel status dot (no chunky double rings!).
    """
    ss = 2
    s = max(24, int(size)) * ss
    img = Image.new("RGBA", (s, s), (1, 2, 3, 255))
    draw = ImageDraw.Draw(img, "RGBA")
    cx = cy = s // 2
    base_r = max(12 * ss, int(s * 0.41 * max(0.75, min(1.16, scale))))

    if live_active:
        top_rgb, bot_rgb, rim_rgb = ((226, 246, 237), (170, 218, 198), (112, 206, 170)) if is_light else ((36, 56, 50), (16, 26, 24), (154, 217, 189))
    elif online:
        top_rgb, bot_rgb, rim_rgb = ((255, 255, 255), (220, 226, 235), (140, 150, 168)) if is_light else ((46, 52, 64), (16, 19, 25), (214, 222, 234))
    else:
        top_rgb, bot_rgb, rim_rgb = ((246, 240, 232), (220, 210, 196), (176, 158, 134)) if is_light else ((46, 42, 36), (22, 20, 18), (201, 192, 180))

    _paint_glass_disc(
        img, cx, cy, base_r, top_rgb, bot_rgb, rim_rgb,
        rim_width=max(2, int(base_r * 0.055)),
        is_light=is_light,
    )

    logo_size = max(16, int(base_r * 1.24))
    if logo_img is not None:
        clean_mark = _make_clean_sloth_logo(logo_img, for_light_bg=is_light)
        mark = clean_mark.resize((logo_size, logo_size), Image.Resampling.LANCZOS)
        if abs(angle_deg) > 0.5:
            mark = mark.rotate(-angle_deg, resample=Image.Resampling.BICUBIC, expand=True)
        img.alpha_composite(mark, (cx - mark.width // 2, cy - mark.height // 2))
    else:
        ri = int(base_r * 0.42)
        draw.ellipse([cx - ri, cy - ri, cx + ri, cy + ri], outline=rim_rgb + (255,), width=max(2, int(base_r * 0.08)))

    # Small bottom-right jewel status dot matching Flutter orb
    dot_r = max(4, int(base_r * 0.19))
    dx = cx + int(base_r * 0.72)
    dy = cy + int(base_r * 0.72)
    dot_col = (146, 222, 190, 255) if (online or live_active) else (201, 192, 180, 255)
    ring_col = (248, 250, 253, 255) if is_light else (16, 19, 25, 255)
    draw.ellipse([dx - dot_r - 2, dy - dot_r - 2, dx + dot_r + 2, dy + dot_r + 2], fill=ring_col)
    draw.ellipse([dx - dot_r, dy - dot_r, dx + dot_r, dy + dot_r], fill=dot_col)

    # Top-right numeric reminder notification badge (1, 2, ..., 9+)
    if unread_reminders > 0:
        badge_x = cx + int(base_r * 0.68)
        badge_y = cy - int(base_r * 0.68)
        badge_r_px = max(9, min(14, int(size * 0.15)))
        _draw_count_badge(draw, badge_x, badge_y, int(unread_reminders), ss, is_light=is_light, radius_px=badge_r_px)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _render_expanded_ring_frame(
    canvas_size: int,
    options: list[dict[str, Any]],
    *,
    progress: float,
    hovered_idx: int | None,
    angle_deg: float,
    online: bool,
    live_active: bool,
    logo_img: Image.Image | None,
    is_light: bool,
    orb_size: int = 60,
    layout: str = "arc",
    base_angle_rad: float = math.pi,
    unread_reminders: int = 0,
) -> tuple[Image.Image, list[tuple[str, int, int, int]]]:
    """
    Render the sleek expanded canvas matching the in-app Flutter radial orb layout:
    NO cluttered solid orbit line, floating glossy mini-orbs arcing cleanly inward!
    """
    ss = 2
    s = canvas_size * ss
    img = Image.new("RGBA", (s, s), (1, 2, 3, 255))
    draw = ImageDraw.Draw(img, "RGBA")
    cx = cy = s // 2

    sub_px = max(32, min(48, int(round(orb_size * 0.68))))
    n_opts = max(1, len(options))
    # Give 7-8 orbs extra angular radius so label badges never collide with neighbor orbs
    radius_mult = 1.92 if n_opts >= 7 else (1.72 if n_opts >= 5 else 1.56)
    orbit_px = max(86 if n_opts >= 7 else 74, min(136, int(round(orb_size * radius_mult))))
    orbit_r = int(orbit_px * ss * progress)
    sub_r = int((sub_px * 0.5) * ss)
    hit_zones: list[tuple[str, int, int, int]] = []

    if progress > 0.06 and options:
        n = len(options)
        use_arc = (layout or "arc").lower() != "ring"
        arc_span = math.pi * (1.36 if n >= 7 else 1.24) if use_arc else (2.0 * math.pi)
        short_labels = {
            "mic": "Mic",
            "chat": "Chat",
            "cmd": "Cmd",
            "reminders": "Remind",
            "voice": "Voice",
            "docx": "Word",
            "screen": "Screen",
            "open": "Open",
        }
        badge_font = _load_ui_font(9 * ss, bold=True)
        for idx, opt in enumerate(options):
            if use_arc:
                frac = 0.5 if n == 1 else idx / (n - 1)
                ang = base_angle_rad - arc_span * 0.5 + frac * arc_span
            else:
                ang = math.radians(-90.0 + (360.0 / max(1, n)) * idx)

            ox = int(round(cx + math.cos(ang) * orbit_r))
            oy = int(round(cy + math.sin(ang) * orbit_r))
            is_hover = hovered_idx == idx
            is_act = bool(opt.get("active"))
            rr = max(8 * ss, int(sub_r * (1.16 if is_hover else 1.04) * (0.48 + 0.52 * min(1.0, progress))))

            # High-contrast royal sapphire-slate / sage-rim theme (unmistakably visible on any wallpaper!)
            if is_act:
                t_rgb, b_rgb, r_rgb, fg = (197, 227, 215), (146, 206, 184), (235, 255, 246), (14, 26, 22, 255)
            elif is_hover:
                t_rgb, b_rgb, r_rgb, fg = (62, 92, 114), (36, 56, 72), (154, 217, 189), (247, 250, 253, 255)
            elif is_light:
                t_rgb, b_rgb, r_rgb, fg = (34, 48, 62), (18, 26, 36), (154, 217, 189), (245, 248, 252, 255)
            else:
                t_rgb, b_rgb, r_rgb, fg = (48, 68, 86), (26, 36, 48), (154, 217, 189), (246, 249, 253, 255)

            _paint_glass_disc(
                img, ox, oy, rr, t_rgb, b_rgb, r_rgb,
                rim_width=max(3, int(rr * 0.11)),
                is_light=is_act,
            )
            _draw_orb_icon(draw, str(opt["id"]), ox, oy, max(11, int(rr * 0.58)), fg)
            if opt.get("badge"):
                _draw_count_badge(draw, ox + int(rr * 0.68), oy - int(rr * 0.68), int(opt["badge"]), ss, is_light=is_act, radius_px=8)
            if progress > 0.65:
                short_txt = short_labels.get(str(opt["id"]), str(opt.get("label", ""))[:6])
                if short_txt:
                    tb = draw.textbbox((0, 0), short_txt, font=badge_font)
                    bw = (tb[2] - tb[0]) + 10 * ss
                    bh = (tb[3] - tb[1]) + 5 * ss
                    bx = max(4 * ss, min(s - bw - 4 * ss, ox - bw // 2))
                    by = max(4 * ss, min(s - bh - 4 * ss, oy + rr - 2 * ss))
                    lbl_bg = (197, 227, 215, 255) if is_act else (20, 30, 40, 255)
                    lbl_fg = (14, 26, 22, 255) if is_act else (244, 248, 252, 255)
                    lbl_rim = (154, 217, 189, 255)
                    draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=bh // 2, fill=lbl_bg, outline=lbl_rim, width=max(1, ss))
                    draw.text((bx + bw // 2, by + bh // 2), short_txt, font=badge_font, fill=lbl_fg, anchor="mm")
            hit_zones.append((str(opt["id"]), ox // ss, oy // ss, rr // ss + 8))

    # Main center orb matched precisely to user's configured orb_size
    main_draw_sz = max(44, min(124, int(orb_size * 1.18)))
    center_img = render_floating_orb_frame(
        main_draw_sz,
        angle_deg=angle_deg,
        scale=1.0 + 0.08 * math.sin(min(1.0, progress) * math.pi),
        online=online,
        live_active=live_active,
        logo_img=logo_img,
        is_light=is_light,
        unread_reminders=unread_reminders,
    )
    center_ss = center_img.resize((main_draw_sz * ss, main_draw_sz * ss), Image.Resampling.LANCZOS)
    c_arr = center_ss.load()
    base_arr = img.load()
    off_x = cx - center_ss.width // 2
    off_y = cy - center_ss.height // 2
    for py in range(center_ss.height):
        for px in range(center_ss.width):
            rv, gv, bv, av = c_arr[px, py]
            if (rv, gv, bv) != (1, 2, 3) and av > 0:
                base_arr[off_x + px, off_y + py] = (rv, gv, bv, av)

    # Single crisp floating tooltip pill placed clear of ALL option orbs & label badges
    if hovered_idx is not None and 0 <= hovered_idx < len(options) and progress > 0.7:
        label = str(options[hovered_idx]["label"])
        font = _load_ui_font(11 * ss, bold=True)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        px_w = tw + 20 * ss
        px_h = th + 10 * ss
        tx = max(6 * ss, min(s - px_w - 6 * ss, cx - px_w // 2))
        ty = s - px_h - 4 * ss
        # If any orb sits near bottom center, park the tooltip at the top edge instead so it NEVER overlaps!
        bottom_crowded = any(
            abs(hy * ss - (ty + px_h // 2)) < (hr * ss + px_h) and abs(hx * ss - cx) < (px_w // 2 + hr * ss)
            for _oid, hx, hy, hr in hit_zones
        )
        if bottom_crowded:
            ty = 4 * ss
        pill_bg = (248, 250, 253, 255) if not is_light else (20, 24, 32, 255)
        pill_fg = (18, 22, 28, 255) if not is_light else (246, 248, 252, 255)
        pill_rim = (196, 204, 218, 255) if not is_light else (54, 62, 76, 255)
        draw.rounded_rectangle([tx, ty, tx + px_w, ty + px_h], radius=px_h // 2, fill=pill_bg, outline=pill_rim, width=max(2, ss))
        draw.text((tx + px_w // 2, ty + px_h // 2), label, font=font, fill=pill_fg, anchor="mm")

    return img.resize((canvas_size, canvas_size), Image.Resampling.LANCZOS), hit_zones


class FloatingDesktopWidget:
    """
    Always-on-top royal-glass Brady desktop orb widget styled identically to the in-app orb.
    Dynamically reads live size, opacity, layout ('arc'|'ring'), auto-theme, visibility,
    and enabled quick-orbs from GET /widget/settings.
    """

    ALL_ORB_IDS = ("mic", "chat", "cmd", "reminders", "voice", "docx", "screen", "open")
    VOICE_PRESETS = ("batman", "dark_knight", "aria", "andrew", "prabhat", "robot", "wizard", "pirate")

    def __init__(
        self,
        *,
        on_open_ui: Callable[[], None],
        on_toggle_mic: Callable[[], bool],
        on_single_mic: Callable[[], None],
        status_provider: Callable[[], tuple[bool, bool]] | None = None,
        api_url: str | None = None,
        api_token: str | None = None,
        size: int = 60,
    ):
        self._on_open_ui = on_open_ui
        self._on_toggle_mic = on_toggle_mic
        self._on_single_mic = on_single_mic
        self._status_provider = status_provider or (lambda: (True, False))
        self._api_url = (api_url or "").rstrip("/")
        self._api_token = (api_token or "").strip()
        self._size = max(42, min(120, size))
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._visible = threading.Event()
        self._visible.set()
        self._force_show = threading.Event()
        self._root = None
        self._last_show_nonce = 0
        self._http_tls = threading.local()
        self._logo: Image.Image | None = None
        logo_path = _resolve_logo_path()
        if logo_path is not None:
            try:
                raw = Image.open(logo_path).convert("RGBA")
                self._logo = ImageOps.contain(raw, (128, 128), Image.Resampling.LANCZOS)
            except Exception:
                self._logo = None

    def _get_session(self) -> requests.Session:
        sess = getattr(self._http_tls, "session", None)
        if sess is None:
            sess = requests.Session()
            self._http_tls.session = sess
        return sess

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self._api_token:
            h["Authorization"] = f"Bearer {self._api_token}"
        return h

    def _api_get(self, path: str, timeout: float = 4.0) -> dict[str, Any]:
        if not self._api_url:
            raise RuntimeError("Brady API URL is not configured.")
        r = self._get_session().get(f"{self._api_url}{path}", headers=self._headers(), timeout=timeout)
        r.raise_for_status()
        return r.json()

    def _api_post(self, path: str, payload: dict[str, Any] | None = None, timeout: float = 90.0) -> dict[str, Any]:
        if not self._api_url:
            raise RuntimeError("Brady API URL is not configured.")
        r = self._get_session().post(f"{self._api_url}{path}", json=payload or {}, headers=self._headers(), timeout=timeout)
        data = r.json() if r.content else {}
        if r.status_code >= 400:
            raise RuntimeError(str(data.get("detail") or f"Request failed ({r.status_code})"))
        return data

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            self._visible.set()
            return
        from interfaces.windows_node.desktop_host import WIDGET_MUTEX_NAME, acquire_named_mutex

        mutex_handle, already_running = acquire_named_mutex(WIDGET_MUTEX_NAME)
        if already_running:
            _log_widget_error("Another Brady floating orb already holds the widget mutex; refusing duplicate orb.")
            if mutex_handle:
                from interfaces.windows_node.desktop_host import release_named_mutex

                release_named_mutex(mutex_handle)
            return
        self._widget_mutex = mutex_handle
        self._stop_event.clear()
        self._visible.set()
        self._thread = threading.Thread(target=self._run_tk, daemon=True, name="brady-floating-widget")
        self._thread.start()

    def show_now(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self.start()
            return
        self._visible.set()
        self._force_show.set()

    def toggle_visibility(self) -> bool:
        if self._thread is None or not self._thread.is_alive():
            self.start()
            return True
        if self._visible.is_set():
            self._visible.clear()
            return False
        self._visible.set()
        self._force_show.set()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        root = self._root
        if root is not None:
            try:
                root.after(0, root.destroy)
            except Exception:
                pass

    def _run_tk(self) -> None:
        def _release_mutex() -> None:
            mtx = getattr(self, "_widget_mutex", None)
            if mtx:
                try:
                    from interfaces.windows_node.desktop_host import release_named_mutex

                    release_named_mutex(mtx)
                except Exception:
                    pass
                self._widget_mutex = None

        try:
            import tkinter as tk
        except Exception as err:
            _log_widget_error(f"tkinter unavailable: {err}")
            _release_mutex()
            return

        # Must run BEFORE tk.Tk() / winfo_screenwidth() so Tk coords match Win32 physical pixels
        # and the orb is never trapped inside the scaled 1536x864 / 1280x720 corner of a 1920x1080 screen.
        try:
            from tools.computer_tools import ensure_dpi_aware

            ensure_dpi_aware()
        except Exception:
            pass

        try:
            root = tk.Tk()
        except Exception as err:
            _log_widget_error(f"Failed to create Tk root window: {err}")
            _release_mutex()
            return
        self._root = root
        root.title("Brady Widget")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg=_TRANSPARENT_KEY)
        if sys.platform == "win32":
            try:
                root.attributes("-transparentcolor", _TRANSPARENT_KEY)
            except Exception:
                pass

        def _desktop_bounds() -> tuple[int, int, int, int]:
            """Return live (left, top, right, bottom) covering all connected monitors in physical px."""
            if sys.platform == "win32":
                try:
                    import ctypes

                    u = ctypes.windll.user32
                    vx = int(u.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
                    vy = int(u.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
                    vw = int(u.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
                    vh = int(u.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
                    if vw > 0 and vh > 0:
                        return vx, vy, vx + vw, vy + vh
                    sw = int(u.GetSystemMetrics(0))
                    sh = int(u.GetSystemMetrics(1))
                    if sw > 0 and sh > 0:
                        return 0, 0, sw, sh
                except Exception:
                    pass
            sw = max(320, int(root.winfo_screenwidth()))
            sh = max(240, int(root.winfo_screenheight()))
            return 0, 0, sw, sh

        def _primary_work_center() -> tuple[int, int]:
            bx0, by0, bx1, by1 = _desktop_bounds()
            return (bx0 + bx1) // 2, (by0 + by1) // 2

        bx0, by0, bx1, by1 = _desktop_bounds()
        scr_w = bx1 - bx0
        scr_h = by1 - by0

        state: dict[str, Any] = {
            "orb_size": self._size,
            "opacity": 0.94,
            "layout": "arc",
            "auto_theme": True,
            "enabled_orbs": list(self.ALL_ORB_IDS),
            "remote_enabled": True,
            "cx": max(bx0 + 52, bx1 - 64),
            "cy": max(by0 + 52, by1 - 148),
            "last_draw_sig": None,
            "drag_sx": 0,
            "drag_sy": 0,
            "start_cx": 0,
            "start_cy": 0,
            "moved": False,
            "expanded": False,
            "anim_prog": 0.0,
            "animating": False,
            "hovered_idx": None,
            "hit_zones": [],
            "online": True,
            "live": False,
            "is_light": False,
            "photo": None,
            "item": None,
            "hidden": False,
            "busy": False,
            "last_docx_path": None,
            "mini_win": None,
            "mini_log": None,
            "mini_status": None,
            "mini_open_btn": None,
            "mini_stop_btn": None,
            "cmd_win": None,
            "voice_win": None,
            "rem_win": None,
            "rem_toast_win": None,
            "unread_reminders": 0,
            "latest_reminder_id": 0,
            "latest_reminder_title": "",
            "last_seen_reminder_id": 0,
        }

        def _collapsed_canvas() -> int:
            return max(56, min(140, int(round(state["orb_size"] * 1.24))))

        def _expanded_canvas() -> int:
            return max(360, min(500, int(round(state["orb_size"] * 5.9))))

        canvas = tk.Canvas(
            root,
            width=_collapsed_canvas(),
            height=_collapsed_canvas(),
            bg=_TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        canvas.pack()

        def _palette() -> dict[str, str]:
            if state["is_light"]:
                return {
                    "bg": "#F4F6FA", "card": "#FFFFFF", "user": "#E4E8F0",
                    "border": "#C9D1DF", "fg": "#14181F", "muted": "#5A6373",
                    "btn": "#171B22", "btn_fg": "#F5F7FA", "stop": "#B84747",
                }
            return {
                "bg": "#12151C", "card": "#1B2029", "user": "#272D38",
                "border": "#3A4252", "fg": "#F1F3F7", "muted": "#9AA4B4",
                "btn": "#EEF1F6", "btn_fg": "#14181F", "stop": "#D46A6A",
            }

        def _all_options() -> list[dict[str, Any]]:
            enabled = set(state["enabled_orbs"])
            unread = int(state.get("unread_reminders") or 0)
            if unread > 0:
                enabled.add("reminders")
            full = [
                {"id": "mic", "label": "Live Mic: ON" if state["live"] else "Live Mic: OFF", "active": state["live"]},
                {"id": "chat", "label": "Mini Side Chat", "active": state["mini_win"] is not None},
                {"id": "cmd", "label": "Quick 1-Turn Command", "active": state["cmd_win"] is not None},
                {
                    "id": "reminders",
                    "label": f"Reminders ({unread} due)" if unread > 0 else "Reminders",
                    "active": state["rem_win"] is not None,
                    "badge": unread if unread > 0 else 0,
                },
                {"id": "voice", "label": "Voice & Speech Style", "active": state["voice_win"] is not None},
                {"id": "docx", "label": "Analyze Website → Word Doc", "active": False},
                {"id": "screen", "label": "Explain My Screen", "active": False},
                {"id": "open", "label": "Open Brady Studio", "active": False},
            ]
            return [o for o in full if o["id"] in enabled] or full[:1]

        def _base_arc_angle() -> float:
            # Smart inward fan pointing toward monitor center (identical to Flutter orb!)
            mid_x, mid_y = _primary_work_center()
            dx = mid_x - state["cx"]
            dy = mid_y - state["cy"]
            if abs(dx) < 35 and abs(dy) < 35:
                return -math.pi * 0.75
            return math.atan2(dy, dx)

        def _clamp_center(cx: int, cy: int, half: int) -> tuple[int, int]:
            vx0, vy0, vx1, vy1 = _desktop_bounds()
            # Clamp the visible orb center strictly inside full virtual desktop bounds
            # (never lock out the right ~20-33% of the monitor due to stale DPI/expanded margins).
            pad = min(half, max(24, int(state["orb_size"]) // 2 + 2))
            clamped_x = max(vx0 + pad, min(vx1 - pad, int(cx)))
            clamped_y = max(vy0 + pad, min(vy1 - pad, int(cy)))
            return clamped_x, clamped_y

        def _apply_geometry() -> None:
            is_exp = state["expanded"] or state["anim_prog"] > 0.02
            cur_sz = _expanded_canvas() if is_exp else _collapsed_canvas()
            half = cur_sz // 2
            clamped_cx, clamped_cy = _clamp_center(int(state["cx"]), int(state["cy"]), half)
            if not is_exp:
                state["cx"] = clamped_cx
                state["cy"] = clamped_cy
            canvas.config(width=cur_sz, height=cur_sz)
            root.geometry(f"{cur_sz}x{cur_sz}+{clamped_cx - half}+{clamped_cy - half}")
            try:
                root.attributes("-alpha", max(0.45, min(1.0, float(state["opacity"]))))
            except Exception:
                pass

        def _draw(angle: float = 0.0, *, force: bool = False) -> None:
            is_exp = state["expanded"] or state["anim_prog"] > 0.02
            cur_sz = _expanded_canvas() if is_exp else _collapsed_canvas()
            unread = int(state.get("unread_reminders") or 0)
            draw_sig = (
                is_exp,
                cur_sz,
                int(state["orb_size"]),
                str(state["layout"]),
                round(float(state["anim_prog"]), 3),
                state["hovered_idx"],
                round(float(angle), 1),
                bool(state["online"]),
                bool(state["live"]),
                bool(state["is_light"]),
                unread,
                tuple(state["enabled_orbs"]),
                round(_base_arc_angle(), 2) if is_exp else 0.0,
            )
            if not force and state.get("last_draw_sig") == draw_sig and state.get("photo") is not None:
                return
            state["last_draw_sig"] = draw_sig
            if is_exp:
                frame, hits = _render_expanded_ring_frame(
                    cur_sz,
                    _all_options(),
                    progress=state["anim_prog"],
                    hovered_idx=state["hovered_idx"],
                    angle_deg=angle,
                    online=state["online"],
                    live_active=state["live"],
                    logo_img=self._logo,
                    is_light=state["is_light"],
                    orb_size=int(state["orb_size"]),
                    layout=str(state["layout"]),
                    base_angle_rad=_base_arc_angle(),
                    unread_reminders=unread,
                )
                state["hit_zones"] = hits
            else:
                frame = render_floating_orb_frame(
                    cur_sz,
                    angle_deg=angle,
                    scale=1.0,
                    online=state["online"],
                    live_active=state["live"],
                    logo_img=self._logo,
                    is_light=state["is_light"],
                    unread_reminders=unread,
                )
                state["hit_zones"] = []
            photo = ImageTk.PhotoImage(frame, master=root)
            state["photo"] = photo
            if state["item"] is None:
                state["item"] = canvas.create_image(cur_sz // 2, cur_sz // 2, image=photo)
            else:
                canvas.coords(state["item"], cur_sz // 2, cur_sz // 2)
                canvas.itemconfig(state["item"], image=photo)

        def _animate_ring(expand: bool) -> None:
            if expand:
                state["expanded"] = True
                _apply_geometry()
            state["animating"] = True
            start_t = time.monotonic()
            dur = 0.24
            p0 = state["anim_prog"]
            p1 = 1.0 if expand else 0.0

            def _step() -> None:
                if self._stop_event.is_set():
                    return
                t = min(1.0, (time.monotonic() - start_t) / dur)
                ease = 1.0 - (1.0 - t) ** 3
                state["anim_prog"] = p0 + (p1 - p0) * ease
                _draw((360.0 * ease) if expand else (360.0 * (1.0 - ease)))
                if t < 1.0:
                    root.after(16, _step)
                else:
                    state["animating"] = False
                    state["anim_prog"] = p1
                    if not expand:
                        state["expanded"] = False
                        state["hovered_idx"] = None
                        _apply_geometry()
                    _draw(0.0)

            _step()

        def _dock_pos(w: int, h: int) -> tuple[int, int]:
            vx0, vy0, vx1, vy1 = _desktop_bounds()
            half = _collapsed_canvas() // 2
            mid_x = (vx0 + vx1) // 2
            if state["cx"] > mid_x:
                x = max(vx0 + 12, int(state["cx"]) - half - w - 16)
            else:
                x = min(vx1 - w - 12, int(state["cx"]) + half + 16)
            y = max(vy0 + 16, min(vy1 - h - 52, int(state["cy"]) - h // 2))
            return x, y

        def _set_busy(busy: bool, status_msg: str | None = None) -> None:
            state["busy"] = busy
            lbl = state.get("mini_status")
            if lbl is not None and status_msg is not None:
                try:
                    lbl.config(text=status_msg)
                except Exception:
                    pass
            stop_b = state.get("mini_stop_btn")
            if stop_b is not None:
                try:
                    if busy:
                        stop_b.pack(side="right", padx=(6, 0))
                    else:
                        stop_b.pack_forget()
                except Exception:
                    pass

        def _interrupt_brady() -> None:
            def _w():
                try:
                    self._api_post("/chat/interrupt", {}, timeout=5.0)
                except Exception:
                    pass
                root.after(0, lambda: _set_busy(False, "Interrupted"))
            threading.Thread(target=_w, daemon=True).start()

        def _append_mini(sender: str, text: str, docx_path: str | None = None) -> None:
            log = state.get("mini_log")
            if log is None:
                return
            try:
                log.config(state="normal")
                tag = "user" if sender.startswith("You") else "brady"
                log.insert("end", f"{sender}\n", (f"{tag}_hdr",))
                log.insert("end", f"{text.strip()}\n\n", (tag,))
                log.see("end")
                log.config(state="disabled")
                if docx_path:
                    state["last_docx_path"] = docx_path
                    btn = state.get("mini_open_btn")
                    if btn is not None:
                        btn.pack(side="right", padx=(6, 0))
            except Exception:
                pass

        def _open_mini_chat() -> None:
            existing = state.get("mini_win")
            if existing is not None:
                try:
                    existing.destroy()
                except Exception:
                    pass
                state["mini_win"] = state["mini_log"] = state["mini_status"] = state["mini_open_btn"] = state["mini_stop_btn"] = None
                return

            pal = _palette()
            w, h = 340, 440
            x, y = _dock_pos(w, h)
            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            try:
                win.attributes("-alpha", max(0.75, float(state["opacity"])))
            except Exception:
                pass
            win.geometry(f"{w}x{h}+{x}+{y}")
            win.configure(bg=pal["border"])
            state["mini_win"] = win

            frame = tk.Frame(win, bg=pal["bg"], bd=0)
            frame.pack(fill="both", expand=True, padx=1, pady=1)

            hdr = tk.Frame(frame, bg=pal["card"], height=46)
            hdr.pack(fill="x")
            hdr.pack_propagate(False)
            title = tk.Label(hdr, text="Brady  ✦", bg=pal["card"], fg=pal["fg"], font=("Segoe Script", 14, "bold"))
            title.pack(side="left", padx=12)
            tk.Button(hdr, text="✕", command=_open_mini_chat, bg=pal["card"], fg=pal["muted"], bd=0, relief="flat", cursor="hand2", font=("Segoe UI", 10)).pack(side="right", padx=8)
            tk.Button(hdr, text="⤢", command=lambda: threading.Thread(target=self._on_open_ui, daemon=True).start(), bg=pal["card"], fg=pal["muted"], bd=0, relief="flat", cursor="hand2", font=("Segoe UI", 11)).pack(side="right", padx=2)

            drag = {"x": 0, "y": 0}
            hdr.bind("<ButtonPress-1>", lambda ev: drag.update({"x": ev.x_root - win.winfo_x(), "y": ev.y_root - win.winfo_y()}))
            hdr.bind("<B1-Motion>", lambda ev: win.geometry(f"+{ev.x_root - drag['x']}+{ev.y_root - drag['y']}"))
            title.bind("<ButtonPress-1>", lambda ev: drag.update({"x": ev.x_root - win.winfo_x(), "y": ev.y_root - win.winfo_y()}))
            title.bind("<B1-Motion>", lambda ev: win.geometry(f"+{ev.x_root - drag['x']}+{ev.y_root - drag['y']}"))

            sbar = tk.Frame(frame, bg=pal["bg"])
            sbar.pack(fill="x", padx=10, pady=(6, 2))
            status_lbl = tk.Label(sbar, text="Side Quick Chat", bg=pal["bg"], fg=pal["muted"], font=("Segoe UI", 8))
            status_lbl.pack(side="left")
            state["mini_status"] = status_lbl

            stop_btn = tk.Button(sbar, text="■ Stop", command=_interrupt_brady, bg=pal["stop"], fg="#FFFFFF", bd=0, padx=8, pady=2, font=("Segoe UI", 8, "bold"), cursor="hand2")
            state["mini_stop_btn"] = stop_btn

            open_btn = tk.Button(
                sbar, text="Open Word Doc",
                command=lambda: state.get("last_docx_path") and threading.Thread(target=lambda: self._api_post("/tools/open_file", {"path": state["last_docx_path"]}), daemon=True).start(),
                bg=pal["btn"], fg=pal["btn_fg"], bd=0, padx=8, pady=2, font=("Segoe UI", 8, "bold"), cursor="hand2",
            )
            state["mini_open_btn"] = open_btn
            if state.get("last_docx_path"):
                open_btn.pack(side="right", padx=(6, 0))

            log = tk.Text(frame, bg=pal["bg"], fg=pal["fg"], bd=0, wrap="word", font=("Segoe UI", 9), padx=12, pady=8, state="disabled", highlightthickness=0, relief="flat")
            log.tag_configure("user_hdr", foreground=pal["muted"], font=("Segoe UI", 8, "bold"))
            log.tag_configure("brady_hdr", foreground=pal["fg"], font=("Segoe UI", 8, "bold"))
            log.tag_configure("user", foreground=pal["fg"], lmargin1=24, lmargin2=24, rmargin=4, spacing3=2)
            log.tag_configure("brady", foreground=pal["fg"], lmargin1=2, lmargin2=2, rmargin=14, spacing3=2)
            log.pack(fill="both", expand=True)
            state["mini_log"] = log

            comp = tk.Frame(frame, bg=pal["card"], pady=8, padx=8)
            comp.pack(fill="x")
            entry = tk.Entry(comp, bg=pal["user"], fg=pal["fg"], insertbackground=pal["fg"], bd=0, relief="flat", font=("Segoe UI", 9))
            entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 6))

            def _send(_ev=None):
                msg = entry.get().strip()
                if not msg:
                    return
                entry.delete(0, "end")
                was_busy = bool(state["busy"])
                _append_mini("You", msg)
                _set_busy(True, "Redirecting..." if was_busy else "Working...")
                def _worker():
                    try:
                        if was_busy:
                            try:
                                self._api_post("/chat/interrupt", {"reason": "Redirected to new instruction."}, timeout=4.0)
                                time.sleep(0.18)
                            except Exception:
                                pass
                        res = self._api_post("/chat", {"message": msg}, timeout=90.0)
                        reply = str(res.get("reply") or "Done.")
                        root.after(0, lambda: (_append_mini("Brady", reply), _set_busy(False, "Ready")))
                    except Exception as err:
                        root.after(0, lambda e=str(err): (_append_mini("Brady (Error)", e), _set_busy(False, "Offline")))
                threading.Thread(target=_worker, daemon=True).start()

            tk.Button(comp, text="Send", command=_send, bg=pal["btn"], fg=pal["btn_fg"], bd=0, padx=12, pady=5, font=("Segoe UI", 9, "bold"), cursor="hand2").pack(side="right")
            entry.bind("<Return>", _send)
            entry.focus_set()

            def _load_hist():
                try:
                    data = self._api_get("/chat/history?limit=10", timeout=4.0)
                    msgs = data.get("messages") or []
                    def _fill():
                        if not msgs:
                            _append_mini("Brady", "Ready beside your desktop. Try Web → Word or Explain Screen!")
                        for m in msgs:
                            _append_mini("You" if str(m.get("role")) == "user" else "Brady", str(m.get("content") or ""))
                    root.after(0, _fill)
                except Exception:
                    root.after(0, lambda: _append_mini("Brady", "Quick side chat ready."))
            threading.Thread(target=_load_hist, daemon=True).start()

        def _open_command_capsule() -> None:
            existing = state.get("cmd_win")
            if existing is not None:
                try:
                    existing.destroy()
                except Exception:
                    pass
                state["cmd_win"] = None
                return
            pal = _palette()
            w, h = 370, 56
            x, y = _dock_pos(w, h)
            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            try:
                win.attributes("-alpha", max(0.78, float(state["opacity"])))
            except Exception:
                pass
            win.geometry(f"{w}x{h}+{x}+{y}")
            win.configure(bg=pal["border"])
            state["cmd_win"] = win
            inner = tk.Frame(win, bg=pal["card"], padx=10, pady=8)
            inner.pack(fill="both", expand=True, padx=1, pady=1)

            ent = tk.Entry(inner, bg=pal["user"], fg=pal["fg"], insertbackground=pal["fg"], bd=0, font=("Segoe UI", 10))
            ent.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 6))

            def _submit(_ev=None):
                cmd = ent.get().strip()
                if not cmd:
                    return
                win.destroy()
                state["cmd_win"] = None
                if state["mini_win"] is None:
                    _open_mini_chat()
                root.after(120, lambda: (_append_mini("You", cmd), _set_busy(True, "Executing...")))
                def _worker():
                    try:
                        res = self._api_post("/chat", {"message": cmd}, timeout=90.0)
                        reply = str(res.get("reply") or "Done.")
                        root.after(0, lambda: (_append_mini("Brady", reply), _set_busy(False, "Ready")))
                    except Exception as err:
                        root.after(0, lambda e=str(err): (_append_mini("Brady", e), _set_busy(False, "Error")))
                threading.Thread(target=_worker, daemon=True).start()

            tk.Button(inner, text="🎙", command=lambda: (win.destroy(), state.__setitem__("cmd_win", None), threading.Thread(target=self._on_single_mic, daemon=True).start()), bg=pal["user"], fg=pal["fg"], bd=0, padx=8, pady=4, cursor="hand2").pack(side="left", padx=(0, 6))
            tk.Button(inner, text="Go", command=_submit, bg=pal["btn"], fg=pal["btn_fg"], bd=0, padx=12, pady=4, font=("Segoe UI", 9, "bold"), cursor="hand2").pack(side="left")
            ent.bind("<Return>", _submit)
            ent.bind("<Escape>", lambda _e: (win.destroy(), state.__setitem__("cmd_win", None)))
            ent.focus_set()

        def _open_voice_switcher() -> None:
            existing = state.get("voice_win")
            if existing is not None:
                try:
                    existing.destroy()
                except Exception:
                    pass
                state["voice_win"] = None
                return
            pal = _palette()
            w, h = 258, 250
            x, y = _dock_pos(w, h)
            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            try:
                win.attributes("-alpha", max(0.78, float(state["opacity"])))
            except Exception:
                pass
            win.geometry(f"{w}x{h}+{x}+{y}")
            win.configure(bg=pal["border"])
            state["voice_win"] = win
            inner = tk.Frame(win, bg=pal["bg"], padx=10, pady=10)
            inner.pack(fill="both", expand=True, padx=1, pady=1)

            hdr = tk.Frame(inner, bg=pal["bg"])
            hdr.pack(fill="x", pady=(0, 6))
            tk.Label(hdr, text="Voice Studio", bg=pal["bg"], fg=pal["fg"], font=("Segoe UI", 10, "bold")).pack(side="left")
            tk.Button(hdr, text="✕", command=_open_voice_switcher, bg=pal["bg"], fg=pal["muted"], bd=0, cursor="hand2").pack(side="right")

            grid = tk.Frame(inner, bg=pal["bg"])
            grid.pack(fill="x", pady=(0, 8))
            for i, preset in enumerate(self.VOICE_PRESETS):
                def _pick(v=preset):
                    def _w():
                        try:
                            self._api_post("/voice/settings", {"tts_voice": v}, timeout=8.0)
                            self._api_post("/voice/preview", {"tts_voice": v}, timeout=20.0)
                        except Exception:
                            pass
                    threading.Thread(target=_w, daemon=True).start()
                tk.Button(grid, text=preset, command=_pick, bg=pal["card"], fg=pal["fg"], bd=0, pady=5, font=("Segoe UI", 8, "bold"), cursor="hand2").grid(row=i // 2, column=i % 2, sticky="ew", padx=3, pady=3)
            grid.columnconfigure(0, weight=1)
            grid.columnconfigure(1, weight=1)

            row = tk.Frame(inner, bg=pal["bg"])
            row.pack(fill="x", pady=(4, 0))
            tk.Button(row, text="Toggle Fast TTS", command=lambda: threading.Thread(target=self._toggle_fast_tts_flag, daemon=True).start(), bg=pal["btn"], fg=pal["btn_fg"], bd=0, pady=5, font=("Segoe UI", 8, "bold"), cursor="hand2").pack(side="left", fill="x", expand=True, padx=(0, 4))
            tk.Button(row, text="Mute / Unmute", command=lambda: threading.Thread(target=self._toggle_speak_flag, daemon=True).start(), bg=pal["card"], fg=pal["fg"], bd=0, pady=5, font=("Segoe UI", 8), cursor="hand2").pack(side="left", fill="x", expand=True, padx=(4, 0))

        def _trigger_web_to_docx() -> None:
            if state["mini_win"] is None:
                _open_mini_chat()
            root.after(100, lambda: (_append_mini("You", "Analyze open website → create Word doc"), _set_busy(True, "Reading browser & building .docx...")))
            def _worker():
                try:
                    res = self._api_post("/tools/summarize_browser_to_docx", {"open_after": True}, timeout=90.0)
                    msg = f"Word Digest Ready: {res.get('title')}\nSaved: {res.get('path')}\n\n{res.get('executive_summary', '')}"
                    root.after(0, lambda: (_append_mini("Brady", msg, docx_path=str(res.get("path") or "")), _set_busy(False, "Word Doc Created")))
                except Exception as err:
                    root.after(0, lambda e=str(err): (_append_mini("Brady (Digest)", e), _set_busy(False, "Could not read tab")))
            threading.Thread(target=_worker, daemon=True).start()

        def _trigger_explain_screen() -> None:
            if state["mini_win"] is None:
                _open_mini_chat()
            root.after(100, lambda: (_append_mini("You", "Explain what is on my screen"), _set_busy(True, "Analyzing screen...")))
            def _worker():
                try:
                    res = self._api_post("/tools/explain_screen", {}, timeout=45.0)
                    root.after(0, lambda: (_append_mini("Brady", str(res.get("analysis") or "Analyzed screen.")), _set_busy(False, "Ready")))
                except Exception as err:
                    root.after(0, lambda e=str(err): (_append_mini("Brady (Screen)", e), _set_busy(False, "Error")))
            threading.Thread(target=_worker, daemon=True).start()

        def _dismiss_reminder_toast() -> None:
            tw = state.get("rem_toast_win")
            if tw is not None:
                try:
                    tw.destroy()
                except Exception:
                    pass
                state["rem_toast_win"] = None

        def _show_reminder_toast_pill(rem_id: int, rem_title: str, unread_count: int) -> None:
            _dismiss_reminder_toast()
            try:
                from interfaces.windows_node.desktop_host import show_windows_toast

                show_windows_toast(f"Brady Reminder ({unread_count})", rem_title)
            except Exception:
                pass
            pal = _palette()
            w, h = 300, 92
            x, y = _dock_pos(w, h)
            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            try:
                win.attributes("-alpha", 0.96)
            except Exception:
                pass
            win.geometry(f"{w}x{h}+{x}+{y}")
            win.configure(bg="#EF4444")
            state["rem_toast_win"] = win
            inner = tk.Frame(win, bg=pal["bg"], padx=10, pady=8)
            inner.pack(fill="both", expand=True, padx=1, pady=1)

            top = tk.Frame(inner, bg=pal["bg"])
            top.pack(fill="x")
            tk.Label(
                top,
                text=f"Reminder Due  •  {unread_count}",
                bg=pal["bg"],
                fg="#EF4444",
                font=("Segoe UI", 8, "bold"),
            ).pack(side="left")
            tk.Button(top, text="✕", command=_dismiss_reminder_toast, bg=pal["bg"], fg=pal["muted"], bd=0, cursor="hand2").pack(side="right")
            tk.Label(
                inner,
                text=(rem_title or "Scheduled reminder")[:80],
                bg=pal["bg"],
                fg=pal["fg"],
                anchor="w",
                justify="left",
                wraplength=270,
                font=("Segoe UI", 9, "bold"),
            ).pack(fill="x", pady=(2, 6))

            btns = tk.Frame(inner, bg=pal["bg"])
            btns.pack(fill="x")

            def _do_ack():
                _dismiss_reminder_toast()
                threading.Thread(target=lambda: self._api_post(f"/reminders/{rem_id}/ack", {}, timeout=6.0), daemon=True).start()

            def _do_snooze():
                _dismiss_reminder_toast()
                threading.Thread(target=lambda: self._api_post(f"/reminders/{rem_id}/snooze", {"minutes": 10}, timeout=6.0), daemon=True).start()

            tk.Button(btns, text="Done", command=_do_ack, bg="#22C55E", fg="#0B1A10", bd=0, padx=10, pady=2, font=("Segoe UI", 8, "bold"), cursor="hand2").pack(side="left", padx=(0, 6))
            tk.Button(btns, text="Snooze 10m", command=_do_snooze, bg=pal["card"], fg=pal["fg"], bd=0, padx=10, pady=2, font=("Segoe UI", 8), cursor="hand2").pack(side="left", padx=(0, 6))
            tk.Button(btns, text="All", command=lambda: (_dismiss_reminder_toast(), _open_reminders_panel()), bg=pal["btn"], fg=pal["btn_fg"], bd=0, padx=10, pady=2, font=("Segoe UI", 8, "bold"), cursor="hand2").pack(side="right")
            root.after(12000, lambda tw=win: state.get("rem_toast_win") is tw and _dismiss_reminder_toast())

        def _open_reminders_panel() -> None:
            existing = state.get("rem_win")
            if existing is not None:
                try:
                    existing.destroy()
                except Exception:
                    pass
                state["rem_win"] = None
                return
            _dismiss_reminder_toast()
            pal = _palette()
            w, h = 340, 390
            x, y = _dock_pos(w, h)
            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            try:
                win.attributes("-alpha", max(0.84, float(state["opacity"])))
            except Exception:
                pass
            win.geometry(f"{w}x{h}+{x}+{y}")
            win.configure(bg=pal["border"])
            state["rem_win"] = win

            frame = tk.Frame(win, bg=pal["bg"])
            frame.pack(fill="both", expand=True, padx=1, pady=1)

            hdr = tk.Frame(frame, bg=pal["card"], height=42)
            hdr.pack(fill="x")
            hdr.pack_propagate(False)
            tk.Label(hdr, text="Reminders", bg=pal["card"], fg=pal["fg"], font=("Segoe UI", 11, "bold")).pack(side="left", padx=12)
            tk.Button(hdr, text="✕", command=_open_reminders_panel, bg=pal["card"], fg=pal["muted"], bd=0, cursor="hand2").pack(side="right", padx=8)
            clear_btn = tk.Button(
                hdr,
                text="Clear All",
                command=lambda: threading.Thread(target=lambda: (self._api_post("/reminders/ack_all", {}, timeout=6.0), root.after(50, _refresh)), daemon=True).start(),
                bg=pal["user"], fg=pal["fg"], bd=0, padx=8, pady=2, font=("Segoe UI", 8, "bold"), cursor="hand2",
            )
            clear_btn.pack(side="right", padx=4)

            body = tk.Frame(frame, bg=pal["bg"], padx=10, pady=6)
            body.pack(fill="both", expand=True)

            add_bar = tk.Frame(frame, bg=pal["card"], padx=8, pady=8)
            add_bar.pack(fill="x")
            add_ent = tk.Entry(add_bar, bg=pal["user"], fg=pal["fg"], insertbackground=pal["fg"], bd=0, font=("Segoe UI", 9))
            add_ent.pack(fill="x", ipady=5, pady=(0, 6))
            quick_row = tk.Frame(add_bar, bg=pal["card"])
            quick_row.pack(fill="x")

            def _quick_add(mins: int):
                txt = add_ent.get().strip()
                if not txt:
                    return
                add_ent.delete(0, "end")
                def _w():
                    try:
                        self._api_post("/reminders", {"title": txt, "minutes_from_now": mins}, timeout=6.0)
                    except Exception:
                        pass
                    root.after(40, _refresh)
                threading.Thread(target=_w, daemon=True).start()

            tk.Label(quick_row, text="Quick add:", bg=pal["card"], fg=pal["muted"], font=("Segoe UI", 8)).pack(side="left", padx=(0, 6))
            for lbl, m in (("+5m", 5), ("+15m", 15), ("+1h", 60)):
                tk.Button(quick_row, text=lbl, command=lambda mins=m: _quick_add(mins), bg=pal["btn"], fg=pal["btn_fg"], bd=0, padx=8, pady=2, font=("Segoe UI", 8, "bold"), cursor="hand2").pack(side="left", padx=2)
            add_ent.bind("<Return>", lambda _e: _quick_add(15))

            def _render_list(pending: list[dict[str, Any]], triggered: list[dict[str, Any]]) -> None:
                if state.get("rem_win") is not win:
                    return
                for child in body.winfo_children():
                    child.destroy()
                state["unread_reminders"] = len(triggered)
                _draw(0.0)
                if triggered:
                    tk.Label(body, text=f"DUE NOW ({len(triggered)})", bg=pal["bg"], fg="#EF4444", font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(2, 4))
                    for item in triggered[:4]:
                        rid = int(item.get("id") or 0)
                        row = tk.Frame(body, bg=pal["card"], padx=8, pady=6)
                        row.pack(fill="x", pady=2)
                        tk.Label(row, text=str(item.get("title") or "")[:48], bg=pal["card"], fg=pal["fg"], font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x")
                        act = tk.Frame(row, bg=pal["card"])
                        act.pack(fill="x", pady=(4, 0))
                        tk.Button(act, text="Done", command=lambda i=rid: threading.Thread(target=lambda: (self._api_post(f"/reminders/{i}/ack", {}, timeout=6.0), root.after(40, _refresh)), daemon=True).start(), bg="#22C55E", fg="#0B1A10", bd=0, padx=8, pady=1, font=("Segoe UI", 8, "bold"), cursor="hand2").pack(side="left", padx=(0, 4))
                        tk.Button(act, text="Snooze 10m", command=lambda i=rid: threading.Thread(target=lambda: (self._api_post(f"/reminders/{i}/snooze", {"minutes": 10}, timeout=6.0), root.after(40, _refresh)), daemon=True).start(), bg=pal["user"], fg=pal["fg"], bd=0, padx=8, pady=1, font=("Segoe UI", 8), cursor="hand2").pack(side="left")
                tk.Label(body, text=f"UPCOMING ({len(pending)})", bg=pal["bg"], fg=pal["muted"], font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(8, 4))
                if not pending and not triggered:
                    tk.Label(body, text="No active reminders. Type below to add one!", bg=pal["bg"], fg=pal["muted"], font=("Segoe UI", 9)).pack(pady=18)
                    return
                for item in pending[:6]:
                    rid = int(item.get("id") or 0)
                    row = tk.Frame(body, bg=pal["card"], padx=8, pady=5)
                    row.pack(fill="x", pady=2)
                    tk.Label(row, text=str(item.get("title") or "")[:42], bg=pal["card"], fg=pal["fg"], font=("Segoe UI", 9), anchor="w").pack(side="left", fill="x", expand=True)
                    tk.Button(row, text="Cancel", command=lambda i=rid: threading.Thread(target=lambda: (self._api_post(f"/reminders/{i}/cancel", {}, timeout=6.0), root.after(40, _refresh)), daemon=True).start(), bg=pal["user"], fg=pal["muted"], bd=0, padx=6, pady=1, font=("Segoe UI", 8), cursor="hand2").pack(side="right")

            def _refresh() -> None:
                def _w():
                    try:
                        data = self._api_get("/reminders", timeout=4.0)
                        pend = list(data.get("reminders") or [])
                        trig = list(data.get("triggered") or [])
                        root.after(0, lambda: _render_list(pend, trig))
                    except Exception:
                        root.after(0, lambda: _render_list([], []))
                threading.Thread(target=_w, daemon=True).start()

            _refresh()

        def _dispatch_option(opt_id: str) -> None:
            if opt_id == "mic":
                def _toggle():
                    new_live = self._on_toggle_mic()
                    root.after(0, lambda: (state.__setitem__("live", bool(new_live)), _draw(0.0)))
                threading.Thread(target=_toggle, daemon=True).start()
                return
            _animate_ring(False)
            if opt_id == "chat":
                _open_mini_chat()
            elif opt_id == "cmd":
                _open_command_capsule()
            elif opt_id == "reminders":
                _open_reminders_panel()
            elif opt_id == "voice":
                _open_voice_switcher()
            elif opt_id == "docx":
                _trigger_web_to_docx()
            elif opt_id == "screen":
                _trigger_explain_screen()
            elif opt_id == "open":
                threading.Thread(target=self._on_open_ui, daemon=True).start()

        def _hit_test_orb(x: int, y: int) -> tuple[int | None, str | None]:
            for idx, (oid, hx, hy, hr) in enumerate(state["hit_zones"]):
                if (x - hx) ** 2 + (y - hy) ** 2 <= hr ** 2:
                    return idx, oid
            return None, None

        def _on_motion(ev) -> None:
            if not state["expanded"] or state["animating"]:
                return
            idx, _ = _hit_test_orb(ev.x, ev.y)
            if idx != state["hovered_idx"]:
                state["hovered_idx"] = idx
                _draw(0.0)

        def _on_press(ev) -> None:
            state["drag_sx"] = ev.x_root
            state["drag_sy"] = ev.y_root
            state["start_cx"] = state["cx"]
            state["start_cy"] = state["cy"]
            state["moved"] = False

        def _on_drag(ev) -> None:
            dx = ev.x_root - state["drag_sx"]
            dy = ev.y_root - state["drag_sy"]
            if abs(dx) >= 5 or abs(dy) >= 5:
                state["moved"] = True
            if not state["moved"]:
                return
            cur_sz = _expanded_canvas() if state["expanded"] else _collapsed_canvas()
            half = cur_sz // 2
            cx, cy = _clamp_center(state["start_cx"] + dx, state["start_cy"] + dy, half)
            state["cx"] = cx
            state["cy"] = cy
            root.geometry(f"+{int(cx) - half}+{int(cy) - half}")

        def _on_release(ev) -> None:
            if state["moved"] or state["animating"]:
                return
            if state["expanded"]:
                _, oid = _hit_test_orb(ev.x, ev.y)
                if oid is not None:
                    _dispatch_option(oid)
                    return
                _animate_ring(False)
            else:
                _animate_ring(True)

        menu = tk.Menu(root, tearoff=0, bg="#161A22", fg="#F1F3F7", activebackground="#2A3140", activeforeground="#FFFFFF")
        menu.add_command(label="Open Brady Studio", command=lambda: threading.Thread(target=self._on_open_ui, daemon=True).start())
        menu.add_command(label="Mini Side Chat", command=_open_mini_chat)
        menu.add_command(label="Reminders", command=_open_reminders_panel)
        menu.add_command(label="Stop Current Action", command=_interrupt_brady)
        menu.add_command(label="Analyze Website → Word Doc", command=_trigger_web_to_docx)
        menu.add_command(label="Explain My Screen", command=_trigger_explain_screen)
        menu.add_command(label="Toggle Live Mic", command=lambda: _dispatch_option("mic"))
        menu.add_command(label="Voice Studio", command=_open_voice_switcher)
        menu.add_separator()
        menu.add_command(label="Hide Widget", command=self._visible.clear)

        def _on_right_click(ev) -> None:
            try:
                menu.tk_popup(ev.x_root, ev.y_root)
            finally:
                menu.grab_release()

        canvas.bind("<Motion>", _on_motion)
        canvas.bind("<ButtonPress-1>", _on_press)
        canvas.bind("<B1-Motion>", _on_drag)
        canvas.bind("<ButtonRelease-1>", _on_release)
        canvas.bind("<Button-3>", _on_right_click)

        remote_lock = threading.Lock()
        remote_snapshot: dict[str, Any] = {
            "cfg": None,
            "online": True,
            "live": False,
        }

        def _bg_remote_poller() -> None:
            while not self._stop_event.is_set():
                cfg = None
                online, live = remote_snapshot["online"], remote_snapshot["live"]
                if self._api_url:
                    try:
                        cfg = self._api_get("/widget/settings", timeout=1.6)
                    except Exception:
                        cfg = None
                try:
                    online, live = self._status_provider()
                except Exception:
                    online, live = False, False
                with remote_lock:
                    if cfg is not None:
                        remote_snapshot["cfg"] = cfg
                    remote_snapshot["online"] = bool(online)
                    remote_snapshot["live"] = bool(live)
                self._stop_event.wait(1.3)

        poller_thread = threading.Thread(
            target=_bg_remote_poller,
            daemon=True,
            name="brady-widget-poller",
        )
        poller_thread.start()

        def _apply_remote_snapshot() -> None:
            with remote_lock:
                cfg = remote_snapshot["cfg"]
                remote_snapshot["cfg"] = None
                state["online"] = bool(remote_snapshot["online"])
                state["live"] = bool(remote_snapshot["live"])
            if not isinstance(cfg, dict):
                return
            changed = False
            new_sz = max(40, min(120, int(cfg.get("desktop_widget_size", state["orb_size"]))))
            if new_sz != state["orb_size"]:
                state["orb_size"] = new_sz
                changed = True
            new_op = max(0.45, min(1.0, float(cfg.get("desktop_widget_opacity", state["opacity"]))))
            if abs(new_op - state["opacity"]) > 0.01:
                state["opacity"] = new_op
                changed = True
            new_lay = str(cfg.get("desktop_widget_layout", state["layout"])).lower()
            if new_lay in {"arc", "ring"} and new_lay != state["layout"]:
                state["layout"] = new_lay
                changed = True
            new_auto = bool(cfg.get("desktop_widget_auto_theme", state["auto_theme"]))
            if new_auto != state["auto_theme"]:
                state["auto_theme"] = new_auto
                changed = True
            new_orbs = cfg.get("widget_orbs_enabled")
            if isinstance(new_orbs, list) and new_orbs and list(new_orbs) != state["enabled_orbs"]:
                state["enabled_orbs"] = [str(x) for x in new_orbs]
                changed = True
            state["remote_enabled"] = bool(cfg.get("desktop_widget_enabled", True))
            nonce = int(cfg.get("show_nonce") or 0)
            if nonce > self._last_show_nonce:
                self._last_show_nonce = nonce
                state["remote_enabled"] = True
                self._visible.set()
                self._force_show.set()
                changed = True
            new_unread = max(0, int(cfg.get("unread_reminders") or 0))
            new_rem_id = int(cfg.get("latest_reminder_id") or 0)
            new_rem_title = str(cfg.get("latest_reminder_title") or "")
            if new_unread != int(state.get("unread_reminders") or 0):
                state["unread_reminders"] = new_unread
                changed = True
            state["latest_reminder_id"] = new_rem_id
            state["latest_reminder_title"] = new_rem_title
            if new_unread > 0 and new_rem_id > int(state.get("last_seen_reminder_id") or 0):
                prev_seen = int(state.get("last_seen_reminder_id") or 0)
                state["last_seen_reminder_id"] = new_rem_id
                if prev_seen >= 0 and new_rem_title:
                    _show_reminder_toast_pill(new_rem_id, new_rem_title, new_unread)
            elif new_unread == 0:
                _dismiss_reminder_toast()
            if changed:
                _apply_geometry()
                _draw(0.0)

        def _poll_status() -> None:
            if self._stop_event.is_set():
                try:
                    root.destroy()
                except Exception:
                    pass
                return
            _apply_remote_snapshot()
            forced = self._force_show.is_set()
            if forced:
                self._force_show.clear()
            want_visible = self._visible.is_set() and bool(state["remote_enabled"])
            if want_visible and (state["hidden"] or forced):
                root.deiconify()
                root.lift()
                root.attributes("-topmost", True)
                state["hidden"] = False
                _apply_geometry()
                _draw(0.0)
            elif not want_visible and not state["hidden"]:
                root.withdraw()
                state["hidden"] = True

            if not state["hidden"] and not state["animating"]:
                if state["auto_theme"]:
                    state["is_light"] = _sample_is_light_at(int(state["cx"]), int(state["cy"]), int(state["orb_size"]))
                else:
                    state["is_light"] = False
                _draw(0.0)
            root.after(700, _poll_status)

        try:
            _apply_geometry()
            _draw(0.0)
            root.lift()
            root.attributes("-topmost", True)
            root.after(500, _poll_status)
            root.mainloop()
        except Exception as err:
            _log_widget_error(f"Tk widget crashed: {err}")
        finally:
            self._root = None
            try:
                root.destroy()
            except Exception:
                pass
            _release_mutex()

    def _toggle_speak_flag(self) -> None:
        try:
            st = self._api_get("/voice/status", timeout=4.0)
            cur = bool(st.get("speak_replies", True))
            self._api_post("/voice/settings", {"speak_replies": not cur}, timeout=6.0)
        except Exception:
            pass

    def _toggle_fast_tts_flag(self) -> None:
        try:
            st = self._api_get("/voice/status", timeout=4.0)
            cur = bool(st.get("fast_tts", False))
            self._api_post("/voice/settings", {"fast_tts": not cur}, timeout=6.0)
        except Exception:
            pass
