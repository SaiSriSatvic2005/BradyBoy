from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw

from tools.file_tools import FileToolkit
from tools.paint_tools import (
    PaintToolkit,
    _extract_image_contours_normalized,
    _stylize_image_cv,
    render_scene_image,
)
from tools.web_digest import build_professional_summary_docx
from interfaces.windows_node.desktop_widget import (
    _render_expanded_ring_frame,
    render_floating_orb_frame,
)


def _sample_art_image(path: Path) -> Path:
    im = Image.new("RGB", (480, 360), (242, 242, 245))
    d = ImageDraw.Draw(im)
    d.ellipse([110, 50, 370, 320], fill=(186, 36, 36), outline=(15, 15, 18), width=6)
    d.polygon([(145, 150), (220, 185), (165, 220)], fill=(250, 250, 252), outline=(10, 10, 14), width=5)
    d.polygon([(335, 150), (260, 185), (315, 220)], fill=(250, 250, 252), outline=(10, 10, 14), width=5)
    d.line([(240, 55), (240, 315)], fill=(15, 15, 18), width=4)
    d.arc([135, 95, 345, 275], 0, 180, fill=(15, 15, 18), width=4)
    im.save(path, format="PNG")
    return path


def test_paint_scene_handles_explicit_none_fields_from_pydantic():
    # Exact payload pattern that crashed paint_draw_scene in audit_logs #287-#341
    img = render_scene_image(
        [
            {"type": "linear_gradient", "colors": ["#111318", "#2B303A"], "angle": None, "bounds": None, "opacity": None},
            {"type": "radial_shade", "cx": None, "cy": None, "rx": None, "ry": None, "r": None, "color": None, "softness": None},
            {"type": "rounded_rect", "x0": None, "y0": None, "x1": None, "y1": None, "radius": None, "fill": "#222630", "outline": "#F0F2F6", "outline_width": None},
            {"type": "ellipse", "cx": 0.5, "cy": 0.5, "rx": None, "ry": None, "r": 0.12, "fill": "#E6E9EF"},
            {"type": "polygon", "points": [[0.3, 0.3], [0.5, 0.15], [0.7, 0.3]], "fill": "#FFFFFF"},
        ],
        width=400,
        height=300,
    )
    assert img.size == (400, 300)


def test_paint_live_draw_works_with_real_gui_toolkit_signature(tmp_path):
    clicks = []
    drags = []

    class _RealLikeGui:
        def click_at(self, x: int, y: int, button: str = "tap"):
            clicks.append((x, y, button))

        def drag(self, start_x: int, start_y: int, end_x: int, end_y: int):
            drags.append((start_x, start_y, end_x, end_y))

    fake_win_tk = SimpleNamespace(
        list_open_windows=lambda: [{
            "handle": 99,
            "title": "Untitled - Paint",
            "process_name": "mspaint.exe",
            "bounds": {"left": 0, "top": 0, "width": 1000, "height": 700},
        }],
        backend=SimpleNamespace(focus_handle=lambda _h: True),
    )
    ptk = PaintToolkit(FileToolkit([tmp_path]), window_toolkit=fake_win_tk, gui_toolkit=_RealLikeGui(), process_launcher=lambda _c: None)
    res = ptk.live_draw([
        {"type": "line", "x0": 0.2, "y0": 0.2, "x1": 0.8, "y1": 0.8},
        {"type": "fill_at", "x": 0.5, "y": 0.5},
    ], launch_if_closed=False, stroke_delay=0.0)
    assert res["drawn_live"] is True
    assert res["actions_executed"] == 2
    assert len(drags) == 1
    assert len(clicks) == 1


def test_opencv_reference_stylizer_and_contour_extractor(tmp_path):
    ref_path = _sample_art_image(tmp_path / "spider_ref.png")
    with Image.open(ref_path) as ref_im:
        for style in ("cel_shaded", "clean_line_art", "pencil_sketch", "watercolor"):
            out = _stylize_image_cv(ref_im, style=style, colors=8)
            assert out.size == ref_im.size
            assert float(np.asarray(out).std()) > 5.0, style

        contours = _extract_image_contours_normalized(ref_im, max_strokes=25)
        assert len(contours) >= 3
        for stroke in contours:
            assert len(stroke) >= 2
            assert all(0.0 <= px <= 1.0 and 0.0 <= py <= 1.0 for px, py in stroke)

    launched = []
    ptk = PaintToolkit(FileToolkit([tmp_path]), process_launcher=lambda cmd: launched.append(cmd), api_key_getter=lambda: "")
    # No API key + reference image -> automatically falls back to accurate OpenCV cel-shaded render!
    gen_res = ptk.generate_artwork(
        prompt="Spider-Man mask",
        style="comic_ink",
        reference_path=str(ref_path),
        open_in_paint=True,
    )
    assert gen_res["drawn"] is True
    assert "opencv" in gen_res["engine"]
    assert gen_res["reference_used"] == "file:spider_ref.png"
    assert Path(gen_res["file_path"]).is_file()
    assert len(launched) == 1


def test_professional_summary_docx_builder(tmp_path):
    import docx

    out = tmp_path / "BradySummaries" / "test_digest.docx"
    build_professional_summary_docx(
        {
            "title": "AI Systems Architecture",
            "executive_summary": "A concise overview of modern glassmorphic AI assistants.",
            "takeaways": ["Glass optics improve visual hierarchy.", "Reference-guided drawing increases accuracy."],
            "key_facts": [{"topic": "Format", "detail": "DOCX Executive Digest"}],
            "detailed_notes": ["Paragraph one with structured context."],
        },
        source_url="https://example.com/article",
        source_mode="webpage_fetch",
        output_path=out,
    )
    assert out.is_file()
    loaded = docx.Document(str(out))
    assert len(loaded.tables) >= 2  # banner + executive summary + facts table
    all_text = "\n".join(p.text for p in loaded.paragraphs)
    assert "KEY TAKEAWAYS" in all_text
    assert "Glass optics improve visual hierarchy." in all_text


def test_widget_royal_glass_orbs_and_expanded_ring():
    dark_orb = render_floating_orb_frame(108, online=True, live_active=False, is_light=False)
    light_orb = render_floating_orb_frame(108, online=True, live_active=False, is_light=True)
    assert dark_orb.size == (108, 108)
    assert light_orb.size == (108, 108)
    assert dark_orb.tobytes() != light_orb.tobytes()

    opts = [
        {"id": "mic", "label": "Live Mic", "active": True},
        {"id": "chat", "label": "Mini Chat", "active": False},
        {"id": "cmd", "label": "Command", "active": False},
        {"id": "voice", "label": "Voice", "active": False},
        {"id": "docx", "label": "Web → Word", "active": False},
        {"id": "screen", "label": "Explain Screen", "active": False},
        {"id": "open", "label": "Open Studio", "active": False},
    ]
    ring, hit_zones = _render_expanded_ring_frame(
        310, opts, progress=1.0, hovered_idx=4, angle_deg=0.0,
        online=True, live_active=True, logo_img=None, is_light=False,
    )
    assert ring.size == (310, 310)
    assert len(hit_zones) == 7
    assert {h[0] for h in hit_zones} == {"mic", "chat", "cmd", "voice", "docx", "screen", "open"}


def test_browser_search_grid_isolates_single_subject_card():
    from tools.paint_tools import _detect_best_card_bbox_cv

    # Simulate a Google Images search grid tab (header + 4 distinct bordered cards)
    page = Image.new("RGB", (1280, 720), (255, 255, 255))
    d = ImageDraw.Draw(page)
    # Top search bar + filter chips
    d.rectangle([40, 20, 900, 75], outline=(180, 180, 185), width=3)
    d.rectangle([40, 100, 160, 135], outline=(180, 180, 185), width=2)
    # 4 thumbnail cards in results band (below y=200)
    cards = [(40, 230, 310, 520), (340, 230, 610, 520), (640, 230, 910, 520), (940, 230, 1210, 520)]
    for l, t, r, b in cards:
        d.rectangle([l, t, r, b], fill=(248, 248, 250), outline=(40, 40, 46), width=4)
        d.ellipse([l + 55, t + 55, r - 55, b - 75], fill=(25, 25, 32))

    box = _detect_best_card_bbox_cv(page)
    assert box is not None
    l, t, r, b = box
    # Must NEVER capture the Google search header or full grid width!
    assert t >= 200
    assert (r - l) < 400
    assert (b - t) < 400


def test_agent_engine_interrupt_aborts_mid_loop():
    from types import SimpleNamespace
    from core.agent import AgentEngine
    from core.tool_registry import ToolRegistry
    from core.tool_executor import ToolExecutor

    engine_holder = {}
    executed = []

    def slow_tool():
        executed.append("first")
        engine_holder["engine"].request_interrupt("Stopped mid-run by user.")
        return {"ok": True}

    reg = ToolRegistry()
    reg.register("slow_tool", "test tool", slow_tool, risk_tier="SAFE_READ")
    reg.register("second_tool", "should never run", lambda: executed.append("second") or {"ok": True}, risk_tier="SAFE_READ")

    class _FakeLLM:
        def generate(self, *args, **kwargs):
            return SimpleNamespace(
                function_calls=[
                    SimpleNamespace(name="slow_tool", args={}),
                    SimpleNamespace(name="second_tool", args={}),
                ],
                candidates=[],
                text=None,
            )

    eng = AgentEngine(_FakeLLM(), reg, ToolExecutor(reg))
    engine_holder["engine"] = eng
    res = eng.run_turn("Do two things")
    assert res.interrupted is True
    assert executed == ["first"]
    assert "Stopped mid-run" in res.reply
