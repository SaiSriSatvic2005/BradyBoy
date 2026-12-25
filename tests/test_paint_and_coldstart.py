from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image

from agent.brain import BradyBrain
from intelligence.local_vlm import LocalVLMClient, _select_relevant_tools
from interfaces.api import app as api_app_mod
from interfaces.windows_node.desktop_widget import render_floating_orb_frame
from tools.file_tools import FileToolkit
from tools.paint_tools import PaintToolkit, render_scene_image


def test_paint_presets_render_rich_multicolor_images_and_launch(tmp_path):
    launched: list[list[str]] = []
    ftk = FileToolkit([tmp_path])
    ptk = PaintToolkit(ftk, process_launcher=lambda cmd: launched.append(cmd))

    presets = (
        "sunset_landscape",
        "house",
        "robot",
        "flower",
        "cat",
        "car",
        "tree",
        "human_figure",
        "solar_system",
        "heart",
    )
    for preset in presets:
        res = ptk.draw_preset(preset, width=640, height=360, open_in_paint=True)
        assert res["drawn"] is True
        assert res["opened_in_paint"] is True
        p = Path(res["file_path"])
        assert p.is_file()
        with Image.open(p) as im:
            assert im.size == (640, 360)
            arr = np.asarray(im.convert("RGB"))
            # Ensure artwork has real visual variation (not flat blank canvas)
            assert float(arr.std()) > 15.0, preset
    assert len(launched) == len(presets)
    assert all("mspaint" in cmd[0].lower() for cmd in launched)


def test_paint_custom_scene_and_live_strokes_bounds(tmp_path):
    ftk = FileToolkit([tmp_path])
    drags: list[tuple[int, int, int, int]] = []
    clicks: list[tuple[int, int]] = []
    fake_win_tk = SimpleNamespace(
        list_open_windows=lambda: [{
            "handle": 42,
            "title": "Untitled - Paint",
            "process_name": "mspaint.exe",
            "bounds": {"left": 100, "top": 50, "width": 1000, "height": 700},
        }],
        backend=SimpleNamespace(focus_handle=lambda _h: True),
    )
    fake_gui_tk = SimpleNamespace(
        drag=lambda x0, y0, x1, y1, duration=0.1: drags.append((x0, y0, x1, y1)),
        click=lambda x, y: clicks.append((x, y)),
        hotkey=lambda _keys: None,
    )
    ptk = PaintToolkit(ftk, window_toolkit=fake_win_tk, gui_toolkit=fake_gui_tk, process_launcher=lambda _c: None)

    img = render_scene_image(
        [
            {"type": "linear_gradient", "colors": ["#141D25", "#354954"], "angle": 90},
            {"type": "radial_shade", "cx": 0.5, "cy": 0.5, "r": 0.25, "color": "#FFFFFF55"},
            {"type": "rounded_rect", "x0": 0.25, "y0": 0.25, "x1": 0.75, "y1": 0.75, "radius": 0.04, "gradient": ["#83ACA4", "#4A6E68"], "outline": "#10181C", "outline_width": 3},
            {"type": "bezier", "points": [[0.2, 0.8], [0.5, 0.2], [0.8, 0.8]], "width": 4, "outline": "#F2DEC0"},
            {"type": "cloud", "cx": 0.3, "cy": 0.2, "scale": 0.06, "fill": "#FFFFFF"},
            {"type": "star", "cx": 0.8, "cy": 0.2, "outer_r": 0.05, "fill": "#F5D991"},
            {"type": "text", "x": 0.5, "y": 0.12, "text": "Brady Paint Studio", "size": 24, "color": "#E8EEF2"},
        ],
        width=512,
        height=320,
    )
    assert img.size == (512, 320)

    live_res = ptk.live_draw([
        {"type": "rect", "x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9},
        {"type": "circle", "cx": 0.5, "cy": 0.5, "rx": 0.1, "ry": 0.1, "segments": 12},
        {"type": "fill_at", "x": 0.5, "y": 0.5},
    ], launch_if_closed=False, stroke_delay=0.0)
    assert live_res["drawn_live"] is True
    assert live_res["actions_executed"] == 3
    region = live_res["canvas_region"]
    assert all(region["left"] <= x0 <= region["right"] and region["left"] <= x1 <= region["right"] for x0, _, x1, _ in drags)
    assert all(region["top"] <= y0 <= region["bottom"] and region["top"] <= y1 <= region["bottom"] for _, y0, _, y1 in drags)
    assert len(clicks) == 1


def test_brain_registers_paint_tools_and_local_router_boosts_them(tmp_path):
    class _StubLLM:
        def generate(self, *args, **kwargs):
            return SimpleNamespace(text="ok", function_calls=[])

    brain = BradyBrain(llm_client=_StubLLM(), allowed_roots=[tmp_path])
    gemini_tools = brain.registry.to_gemini_tools()
    names = {d.name for t in gemini_tools for d in (t.function_declarations or [])}
    assert {"paint_open", "paint_draw_preset", "paint_draw_scene", "paint_live_draw"} <= names

    # Check tool boosting for Paint requests
    oai_tools = LocalVLMClient._tools_to_openai(gemini_tools)
    selected = _select_relevant_tools(
        oai_tools,
        [{"role": "user", "content": "draw a sunset landscape and color it in paint"}],
        max_tools=8,
    )
    selected_names = {t["function"]["name"] for t in selected}
    assert "paint_draw_preset" in selected_names or "paint_draw_scene" in selected_names


def test_cold_start_ollama_warmup_and_lan_url_cache(monkeypatch):
    import intelligence.local_vlm as lv_mod

    posts: list[dict] = []

    def fake_get(url, timeout=None):
        if url.endswith("/api/tags"):
            return SimpleNamespace(status_code=200, json=lambda: {"models": [{"name": "qwen2.5:1.5b"}]})
        raise AssertionError(url)

    def fake_post(url, json=None, timeout=None):
        posts.append({"url": url, "json": json})
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(lv_mod.requests, "get", fake_get)
    monkeypatch.setattr(lv_mod.requests, "post", fake_post)

    client = LocalVLMClient("http://127.0.0.1:11434", model="qwen3-vl:2b")
    assert client.keep_alive == "15m"
    assert client.warmup() is True
    assert len(posts) == 1
    assert posts[0]["url"].endswith("/api/generate")
    assert posts[0]["json"]["keep_alive"] == "15m"
    assert posts[0]["json"]["prompt"] == ""

    # LAN URL discovery caches for 20s to avoid repeated 1.5s tailscale subprocess stalls
    api_app_mod._LAN_URLS_CACHE.clear()
    first = api_app_mod._discover_lan_urls(18765)
    assert isinstance(first, list)
    import subprocess
    calls = {"n": 0}
    real_run = subprocess.run

    def counting_run(*args, **kwargs):
        calls["n"] += 1
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counting_run)
    second = api_app_mod._discover_lan_urls(18765)
    assert second == first
    assert calls["n"] == 0


def test_floating_desktop_orb_frame_renders_cleanly():
    f0 = render_floating_orb_frame(108, angle_deg=0.0, scale=1.0, online=True, live_active=False)
    f1 = render_floating_orb_frame(108, angle_deg=145.0, scale=1.2, online=True, live_active=True)
    f2 = render_floating_orb_frame(108, angle_deg=0.0, scale=1.0, online=False, live_active=False)
    assert f0.size == (108, 108)
    assert f0.mode == "RGBA"
    assert f0.tobytes() != f1.tobytes()
    assert f0.tobytes() != f2.tobytes()
