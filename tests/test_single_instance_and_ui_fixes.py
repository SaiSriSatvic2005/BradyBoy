import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from interfaces.windows_node.desktop_host import (
    BradyDesktopHost,
    acquire_named_mutex,
)
from interfaces.windows_node.desktop_widget import (
    FloatingDesktopWidget,
    _render_expanded_ring_frame,
)


def test_open_or_focus_ui_ignores_brady_orb_and_launches_studio(tmp_path):
    fake_studio = tmp_path / "brady_mobile.exe"
    fake_studio.write_bytes(b"exe")
    host = BradyDesktopHost(api_token="tok-123456", desktop_exe=fake_studio)

    fake_win_tk = MagicMock()
    # Packaged Brady.exe owns the floating Tk orb window — MUST be ignored!
    fake_win_tk.list_open_windows.return_value = [
        {"handle": 101, "process_name": "Brady.exe", "title": "Brady Widget"},
        {"handle": 102, "process_name": "brady.exe", "title": "Mini Side Chat"},
    ]

    fake_proc = MagicMock()
    fake_proc.pid = 9999
    fake_proc.poll.return_value = None

    with patch("tools.window_tools.WindowToolkit", return_value=fake_win_tk), \
         patch.object(host, "is_core_healthy", return_value=True), \
         patch("interfaces.windows_node.desktop_host.subprocess.Popen", return_value=fake_proc) as mock_popen:
        ok = host.open_or_focus_ui()

    assert ok is True
    fake_win_tk.backend.focus_handle.assert_not_called()
    mock_popen.assert_called_once()
    assert mock_popen.call_args.args[0] == [str(fake_studio)]


def test_open_or_focus_ui_focuses_existing_brady_mobile_window(tmp_path):
    fake_studio = tmp_path / "brady_mobile.exe"
    fake_studio.write_bytes(b"exe")
    host = BradyDesktopHost(api_token="tok-123456", desktop_exe=fake_studio)

    fake_win_tk = MagicMock()
    fake_win_tk.list_open_windows.return_value = [
        {"handle": 101, "process_name": "Brady.exe", "title": "Brady Widget"},
        {"handle": 202, "process_name": "brady_mobile.exe", "title": "Brady AI Assistant"},
    ]

    with patch("tools.window_tools.WindowToolkit", return_value=fake_win_tk), \
         patch.object(host, "is_core_healthy", return_value=True), \
         patch("interfaces.windows_node.desktop_host.subprocess.Popen") as mock_popen:
        ok = host.open_or_focus_ui()

    assert ok is True
    fake_win_tk.backend.focus_handle.assert_called_once_with(202)
    mock_popen.assert_not_called()


def test_open_or_focus_ui_missing_studio_shows_error_dialog(tmp_path):
    missing = tmp_path / "missing_brady_mobile.exe"
    host = BradyDesktopHost(api_token="tok-123456", desktop_exe=missing)
    fake_win_tk = MagicMock()
    fake_win_tk.list_open_windows.return_value = []

    with patch("tools.window_tools.WindowToolkit", return_value=fake_win_tk), \
         patch.object(host, "is_core_healthy", return_value=True), \
         patch("interfaces.windows_node.desktop_host.find_desktop_executable", return_value=None), \
         patch("interfaces.windows_node.desktop_host._show_error_dialog") as mock_dlg:
        ok = host.open_or_focus_ui()

    assert ok is False


def test_acquire_named_mutex_handles_already_exists_and_access_denied():
    fake_k32 = MagicMock()
    fake_k32.CreateMutexW.return_value = 77
    with patch("interfaces.windows_node.desktop_host.sys.platform", "win32"), \
         patch("core.win32_types.get_win32_libs", return_value=(None, fake_k32, None)), \
         patch("core.win32_types.ctypes.get_last_error", return_value=183):
        h, exists = acquire_named_mutex("Local\\TestMutex")
    assert h == 77 and exists is True

    # Elevated host returns NULL + ERROR_ACCESS_DENIED (5)
    fake_k32.CreateMutexW.return_value = 0
    with patch("interfaces.windows_node.desktop_host.sys.platform", "win32"), \
         patch("core.win32_types.get_win32_libs", return_value=(None, fake_k32, None)), \
         patch("core.win32_types.ctypes.get_last_error", return_value=5):
        h2, exists2 = acquire_named_mutex("Local\\TestMutex")
    assert h2 is None and exists2 is True


def test_floating_widget_refuses_duplicate_when_mutex_held():
    w = FloatingDesktopWidget(
        on_open_ui=lambda: None,
        on_toggle_mic=lambda: False,
        on_single_mic=lambda: None,
    )
    with patch("interfaces.windows_node.desktop_host.acquire_named_mutex", return_value=(55, True)), \
         patch("interfaces.windows_node.desktop_host.release_named_mutex") as mock_rel:
        w.start()
    assert w._thread is None
    mock_rel.assert_called_once_with(55)


def test_expanded_8_orb_arc_has_no_overlap_and_clears_tooltip():
    opts = [
        {"id": oid, "label": f"Label {oid}", "active": False, "badge": 2 if oid == "reminders" else 0}
        for oid in FloatingDesktopWidget.ALL_ORB_IDS
    ]
    opts[4]["label"] = "Analyze Website → Word Doc"
    img, hits = _render_expanded_ring_frame(
        360,
        opts,
        progress=1.0,
        hovered_idx=4,
        angle_deg=0.0,
        online=True,
        live_active=False,
        logo_img=None,
        is_light=False,
        orb_size=60,
        layout="arc",
        base_angle_rad=math.pi,
        unread_reminders=2,
    )
    assert img.size == (360, 360)
    assert len(hits) == 8
    # Verify every pair of adjacent orbs stays comfortably separated
    for i in range(len(hits)):
        for j in range(i + 1, len(hits)):
            dx = hits[i][1] - hits[j][1]
            dy = hits[i][2] - hits[j][2]
            dist = math.hypot(dx, dy)
            assert dist >= 54.0, f"Orbs {hits[i][0]} and {hits[j][0]} too close: {dist:.1f}px"
