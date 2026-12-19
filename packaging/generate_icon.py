import base64
from io import BytesIO
from pathlib import Path
import re

from PIL import Image, ImageDraw


def _load_sloth_png(svg_path: Path) -> Image.Image:
    svg_text = svg_path.read_text(encoding="utf-8")
    match = re.search(r"data:image/png;base64,([A-Za-z0-9+/=\s]+)", svg_text)
    if not match:
        raise ValueError(f"No embedded PNG image found inside {svg_path}")
    raw = base64.b64decode(re.sub(r"\s+", "", match.group(1)))
    img = Image.open(BytesIO(raw)).convert("RGBA")
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    return img


def build_brady_icon(svg_path: Path, size: int = 512) -> Image.Image:
    """Place the dark sloth silhouette onto a clean light rounded-square badge for dark/light themes."""
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    pad = int(size * 0.03)
    radius = int(size * 0.22)
    draw.rounded_rectangle(
        (pad, pad, size - pad, size - pad),
        radius=radius,
        fill=(248, 250, 252, 255),
        outline=(203, 213, 225, 255),
        width=max(2, int(size * 0.016)),
    )

    sloth = _load_sloth_png(svg_path)
    inner_w = int(size * 0.80)
    inner_h = int(size * 0.78)
    ratio = min(inner_w / float(sloth.width), inner_h / float(sloth.height))
    new_w = max(1, int(round(sloth.width * ratio)))
    new_h = max(1, int(round(sloth.height * ratio)))
    sloth_resized = sloth.resize((new_w, new_h), Image.Resampling.LANCZOS)

    offset_x = (size - new_w) // 2
    offset_y = (size - new_h) // 2 + int(size * 0.01)
    canvas.alpha_composite(sloth_resized, dest=(offset_x, offset_y))
    return canvas


def main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    svg_path = repo_root / "brady_sloth_silhouette.svg"
    if not svg_path.is_file():
        raise FileNotFoundError(f"Missing icon source: {svg_path}")

    base = build_brady_icon(svg_path, size=512)
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]

    out_pkg = repo_root / "packaging" / "Brady.ico"
    out_pkg.parent.mkdir(parents=True, exist_ok=True)
    base.save(out_pkg, format="ICO", sizes=sizes)

    out_png = repo_root / "packaging" / "Brady_tray.png"
    base.resize((64, 64), Image.Resampling.LANCZOS).save(out_png, format="PNG")

    out_logo = repo_root / "packaging" / "Brady_logo.png"
    base.resize((256, 256), Image.Resampling.LANCZOS).save(out_logo, format="PNG")

    out_flutter = repo_root / "mobile" / "windows" / "runner" / "resources" / "app_icon.ico"
    if out_flutter.parent.is_dir():
        base.save(out_flutter, format="ICO", sizes=sizes)

    print(f"Generated {out_pkg}, {out_png}, {out_logo}, and {out_flutter} from {svg_path.name}")


if __name__ == "__main__":
    main()
