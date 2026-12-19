import ctypes
from types import SimpleNamespace
import sys

import openpyxl
import pytest

from agent.brain import BradyBrain
from intelligence.local_vlm import _select_relevant_tools
from tools.doc_tools import DocToolkit
from tools.file_tools import FileToolkit
from tools.gui_tools import (
    GuiToolkit,
    WindowsGuiBackend,
    normalize_click_button,
    resolve_physical_mouse_button,
)
from tools.uia_tools import PywinautoUiaBackend, UiaToolkit
from tools.window_tools import WindowToolkit


class _FakeRect:
    def __init__(self, left: int, top: int, right: int, bottom: int):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


class _FakeCtrl:
    def __init__(
        self,
        name: str,
        ctype: str,
        rect: tuple[int, int, int, int],
        *,
        automation_id: str = "",
        enabled: bool = True,
        focused: bool = False,
        edit_sticks: bool = True,
        events: list | None = None,
    ):
        self.element_info = SimpleNamespace(
            control_type=ctype,
            name=name,
            automation_id=automation_id or name.lower().replace(" ", "_"),
            rectangle=_FakeRect(*rect),
            enabled=enabled,
        )
        self._focused = focused
        self._edit_sticks = edit_sticks
        self._text = ""
        self.events = events if events is not None else []

    def scroll_into_view(self):
        self.events.append(("scroll", self.element_info.name))

    def select(self):
        self.events.append(("select", self.element_info.name))

    def invoke(self):
        self.events.append(("invoke", self.element_info.name))

    def click_input(self, **kwargs):
        self.events.append(("click_input", self.element_info.name, kwargs))

    def set_focus(self):
        self.events.append(("set_focus", self.element_info.name))

    def set_edit_text(self, text: str):
        self.events.append(("set_edit_text", self.element_info.name, text))
        if self._edit_sticks:
            self._text = text

    def window_text(self) -> str:
        return self._text

    def type_keys(self, keys: str, **_kwargs):
        self.events.append(("type_keys", self.element_info.name, keys))

    def has_keyboard_focus(self) -> bool:
        return self._focused


def test_normalize_and_swap_button_mapping():
    assert normalize_click_button(None) == "tap"
    assert normalize_click_button("primary") == "tap"
    assert normalize_click_button("single_finger_tap") == "tap"
    assert normalize_click_button("left") == "left"
    assert normalize_click_button("secondary") == "right"
    assert normalize_click_button("context_menu") == "right"
    assert normalize_click_button("two_finger_tap") == "right"
    assert normalize_click_button("double_tap") == "double"

    with pytest.raises(ValueError, match="tap"):
        normalize_click_button("middle_weird")

    # Right-handed Windows (SM_SWAPBUTTON = 0)
    assert resolve_physical_mouse_button("tap", swapped=False) == "left"
    assert resolve_physical_mouse_button("left", swapped=False) == "left"
    assert resolve_physical_mouse_button("double", swapped=False) == "left"
    assert resolve_physical_mouse_button("right", swapped=False) == "right"

    # Left-handed / swapped Windows (SM_SWAPBUTTON = 1)
    assert resolve_physical_mouse_button("tap", swapped=True) == "right"
    assert resolve_physical_mouse_button("left", swapped=True) == "right"
    assert resolve_physical_mouse_button("double", swapped=True) == "right"
    assert resolve_physical_mouse_button("right", swapped=True) == "left"


def test_windows_gui_backend_respects_sm_swapbutton_for_tap_right_double_drag(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Win32 user32 mock test")

    mouse_events: list[int] = []
    cursor_moves: list[tuple[int, int]] = []

    class _FakeUser32:
        def GetSystemMetrics(self, idx: int) -> int:
            return 1 if idx == 23 else 1920  # SM_SWAPBUTTON = 1

        def SetCursorPos(self, x: int, y: int) -> int:
            cursor_moves.append((x, y))
            return 1

        def GetCursorPos(self, pt_ptr) -> int:
            return 0

        def mouse_event(self, flags: int, *_args) -> None:
            mouse_events.append(flags)

    fake_windll = SimpleNamespace(user32=_FakeUser32(), shcore=SimpleNamespace(SetProcessDpiAwareness=lambda _v: 0))
    monkeypatch.setattr(ctypes, "windll", fake_windll)

    backend = WindowsGuiBackend()

    # Single-finger tap under SM_SWAPBUTTON=1 sends physical RIGHTDOWN/RIGHTUP -> OS delivers primary tap
    backend.click(120, 340, "tap")
    assert mouse_events == [0x0008, 0x0010]
    assert cursor_moves[-1] == (120, 340)

    # Logical left click also maps to primary tap (no accidental context menu)
    mouse_events.clear()
    backend.click(200, 300, "left")
    assert mouse_events == [0x0008, 0x0010]

    # Explicit right click maps to physical LEFTDOWN/LEFTUP -> OS delivers secondary context menu
    mouse_events.clear()
    backend.click(200, 300, "right")
    assert mouse_events == [0x0002, 0x0004]

    # Double-tap sends two logical primary taps
    mouse_events.clear()
    backend.click(250, 400, "double")
    assert mouse_events == [0x0008, 0x0010, 0x0008, 0x0010]

    # Drag uses logical primary button
    mouse_events.clear()
    backend.drag(100, 100, 300, 200, duration=0.06)
    assert mouse_events == [0x0008, 0x0010]
    assert cursor_moves[-1] == (300, 200)


def test_gui_toolkit_default_tap_and_primary_flag():
    calls: list[tuple[int, int, str]] = []
    backend = SimpleNamespace(
        screen_size=lambda: (1920, 1080),
        click=lambda x, y, button: calls.append((x, y, button)),
        write=lambda _t, interval=0.0: None,
        hotkey=lambda _k: None,
    )
    gui = GuiToolkit(backend=backend, window_title_getter=lambda: "Google Chrome")
    r_tap = gui.click_at(400, 300)
    r_right = gui.click_at(400, 300, button="right")
    r_double = gui.click_at(400, 300, button="double_tap")

    assert r_tap["button"] == "tap" and r_tap["is_primary_tap"] is True
    assert r_right["button"] == "right" and r_right["is_primary_tap"] is False
    assert r_double["button"] == "double" and r_double["is_primary_tap"] is True
    assert calls == [(400, 300, "tap"), (400, 300, "right"), (400, 300, "double")]


def test_uia_click_supports_right_and_double_without_select_or_invoke():
    events: list = []
    tab = _FakeCtrl("Inbox", "TabItem", (10, 10, 120, 40), events=events)
    backend = PywinautoUiaBackend()
    backend._get_window = lambda _h: SimpleNamespace(descendants=lambda **kw: [tab])

    out_right = backend.click_control(1, "Inbox", button="right")
    assert out_right["button"] == "right"
    assert events == [("scroll", "Inbox"), ("click_input", "Inbox", {"button": "right"})]

    events.clear()
    out_double = backend.click_control(1, "Inbox", button="double")
    assert out_double["button"] == "double"
    assert events == [("scroll", "Inbox"), ("click_input", "Inbox", {"button": "left", "double": True})]

    events.clear()
    out_tap = backend.click_control(1, "Inbox", button="tap")
    assert out_tap["button"] == "tap"
    assert ("select", "Inbox") in events


def test_uia_set_text_prefers_editable_resolves_columns_labels_and_focus():
    events: list = []
    # 1. Button("Search") must NOT beat Edit("Search YouTube")
    btn_search = _FakeCtrl("Search", "Button", (900, 50, 960, 88), events=events)
    edit_search = _FakeCtrl("Search YouTube", "Edit", (500, 50, 895, 88), events=events)
    backend = PywinautoUiaBackend()
    backend._get_window = lambda _h: SimpleNamespace(descendants=lambda **kw: [btn_search, edit_search])

    res = backend.set_text_control(1, "Search", "flashing lights", press_enter=True)
    assert res["typed_into"] == "Search YouTube"
    assert res["control_type"] == "Edit"

    # 2a. HeaderItem("Status") resolves to an unlabeled DataItem cell below it without Ctrl+A wipe
    events.clear()
    hdr_name = _FakeCtrl("Name", "HeaderItem", (100, 100, 250, 130), events=events)
    hdr_status = _FakeCtrl("Status", "HeaderItem", (250, 100, 400, 130), events=events)
    cell_name = _FakeCtrl("Cell A2", "DataItem", (100, 132, 250, 162), events=events)
    cell_status = _FakeCtrl("Cell B2", "DataItem", (250, 132, 400, 162), events=events)
    backend._get_window = lambda _h: SimpleNamespace(
        descendants=lambda **kw: [hdr_name, hdr_status, cell_name, cell_status]
    )

    col_res = backend.set_text_control(1, "Status", "Applied")
    assert col_res["typed_into"] == "Cell B2"
    assert col_res["resolved_from_label"] == "Status"
    assert not any(ev[0] == "type_keys" and "^a" in ev[2] for ev in events)
    assert ("type_keys", "Cell B2", "Applied") in events

    # 2b. When a DataItem directly includes the column name, prefer_editable picks it directly
    events.clear()
    named_status = _FakeCtrl("Row 1 Status", "DataItem", (250, 132, 400, 162), events=events)
    backend._get_window = lambda _h: SimpleNamespace(
        descendants=lambda **kw: [hdr_name, hdr_status, cell_name, named_status]
    )
    direct_col = backend.set_text_control(1, "Status", "Pending")
    assert direct_col["typed_into"] == "Row 1 Status"
    assert "resolved_from_label" not in direct_col

    # 3. Static Text("Subject") resolves to adjacent unlabeled Edit box on same row
    events.clear()
    lbl_subject = _FakeCtrl("Subject", "Text", (500, 300, 560, 326), events=events)
    inp_subject = _FakeCtrl("", "Edit", (568, 298, 900, 328), automation_id="field_2", events=events)
    backend._get_window = lambda _h: SimpleNamespace(descendants=lambda **kw: [lbl_subject, inp_subject])

    lbl_res = backend.set_text_control(1, "Subject", "Hello Brady")
    assert lbl_res["typed_into"] == "field_2"
    assert lbl_res["resolved_from_label"] == "Subject"

    # 4. "active" prefers the focused Edit box rather than first Edit (browser URL bar)
    events.clear()
    url_bar = _FakeCtrl("Address bar", "Edit", (100, 40, 800, 72), focused=False, events=events)
    compose_body = _FakeCtrl("Message Body", "Document", (500, 400, 900, 600), focused=True, events=events)
    backend._get_window = lambda _h: SimpleNamespace(descendants=lambda **kw: [url_bar, compose_body])

    act_res = backend.set_text_control(1, "active", "Draft text")
    assert act_res["typed_into"] == "Message Body"

    # 5. Chromium silent set_edit_text fallback checks readback and falls back to click + type_keys
    events.clear()
    stubborn = _FakeCtrl("To", "Edit", (500, 260, 850, 290), edit_sticks=False, events=events)
    backend._get_window = lambda _h: SimpleNamespace(descendants=lambda **kw: [stubborn])

    backend.set_text_control(1, "To", "chaki.art73@gmail.com")
    assert any(ev[0] == "set_edit_text" for ev in events)
    assert any(ev[0] == "click_input" and ev[1] == "To" for ev in events)
    assert any(ev[0] == "type_keys" and ev[2] == "chaki.art73@gmail.com" for ev in events)


def test_excel_column_aligned_append_and_write_cells(tmp_path):
    dtk = DocToolkit(FileToolkit([tmp_path]))
    xlsx = tmp_path / "tracker.xlsx"

    # Seed sheet with headers
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Jobs"
    ws.append(["Date", "Company", "Status", "Notes"])
    ws.append(["2026-12-18", "Acme", "Pending", "Initial"])
    wb.save(str(xlsx))
    wb.close()

    # Dict rows align precisely to named columns even out of order / sparse
    res1 = dtk.append_excel_rows(
        str(xlsx),
        [{"Company": "Capgemini", "Status": "Applied"}],
        sheet_name="Jobs",
    )
    assert res1["row_numbers"] == [3]
    assert {c["cell"]: c["value"] for c in res1["cells_written"]} == {
        "B3": "Capgemini",
        "C3": "Applied",
    }

    # Positional rows with column_headers align to exact named columns
    res2 = dtk.append_excel_rows(
        str(xlsx),
        [["Infosys", "Interview"]],
        sheet_name="Jobs",
        column_headers=["Company", "Status"],
    )
    assert res2["row_numbers"] == [4]
    assert {c["cell"]: c["value"] for c in res2["cells_written"]} == {
        "B4": "Infosys",
        "C4": "Interview",
    }

    # Typo column fails loudly with existing headers and does NOT mutate workbook
    with pytest.raises(ValueError, match="Available headers"):
        dtk.append_excel_rows(
            str(xlsx),
            [["Bad"]],
            sheet_name="Jobs",
            column_headers=["Sttaus"],
        )

    # 2-letter header typo 'ID' must NOT silently write into Excel column 238
    with pytest.raises(ValueError, match="Available headers"):
        dtk.write_excel_cells(
            str(xlsx),
            [{"row": 2, "column": "ID", "value": "oops"}],
            sheet_name="Jobs",
        )

    # Exact targeted cell updates by row + header name AND by A1 reference
    upd = dtk.write_excel_cells(
        str(xlsx),
        [
            {"row": 2, "column": "status", "value": "Offer"},
            {"cell": "D3", "value": "Follow up Monday"},
        ],
        sheet_name="Jobs",
    )
    assert upd["updated_count"] == 2

    # Missing sheet fails loudly
    with pytest.raises(ValueError, match="Available sheets"):
        dtk.write_excel_cells(
            str(xlsx),
            [{"cell": "A1", "value": "x"}],
            sheet_name="NoSuchSheet",
        )

    # Verify workbook values on disk
    wb_check = openpyxl.load_workbook(str(xlsx), data_only=True)
    try:
        s = wb_check["Jobs"]
        assert s["C2"].value == "Offer"
        assert s["B3"].value == "Capgemini"
        assert s["C3"].value == "Applied"
        assert s["D3"].value == "Follow up Monday"
        assert s["B4"].value == "Infosys"
        assert s["C4"].value == "Interview"
    finally:
        wb_check.close()


def test_excel_empty_sheet_seeds_column_headers(tmp_path):
    dtk = DocToolkit(FileToolkit([tmp_path]))
    xlsx = tmp_path / "fresh.xlsx"
    res = dtk.append_excel_rows(
        str(xlsx),
        [["INV-01", 250.0]],
        column_headers=["Invoice", "Total"],
    )
    assert res["headers"] == ["Invoice", "Total"]
    assert res["row_numbers"] == [2]
    assert {c["cell"]: c["value"] for c in res["cells_written"]} == {"A2": "INV-01", "B2": 250.0}


def test_brain_registers_tap_defaults_write_excel_cells_and_local_boosts(tmp_path):
    brain = BradyBrain(llm_client=SimpleNamespace(), allowed_roots=[tmp_path])
    for tool_name in ("visual_click", "gui_click", "ui_click"):
        spec = brain.registry.get(tool_name)
        assert spec is not None
        props = spec.args_schema.model_json_schema()["properties"]
        assert props["button"]["default"] == "tap"
        assert "tap" in props["button"]["enum"]
        assert "right" in props["button"]["enum"]
        assert "left" in props["button"]["enum"]
        assert "double" in props["button"]["enum"]

    assert brain.registry.get("write_excel_cells") is not None

    from intelligence.local_vlm import LocalVLMClient
    openai_tools = LocalVLMClient._tools_to_openai(brain.registry.to_gemini_tools())
    chosen_excel = [
        t["function"]["name"]
        for t in _select_relevant_tools(
            openai_tools,
            [{"role": "user", "content": "write Paid into the Status column in excel sheet"}],
        )
    ]
    assert "write_excel_cells" in chosen_excel
    assert "append_excel_rows" in chosen_excel

    chosen_tap = [
        t["function"]["name"]
        for t in _select_relevant_tools(
            openai_tools,
            [{"role": "user", "content": "tap the first video or right click it"}],
        )
    ]
    assert "visual_click" in chosen_tap or "ui_click" in chosen_tap


def test_uia_toolkit_forwards_non_default_button():
    recorded = []
    fake_win = SimpleNamespace(
        list_windows=lambda: [
            {"handle": 9, "title": "Notepad", "raw_title": "Notepad", "process_name": "notepad.exe", "pid": 1, "bounds": {}, "is_minimized": False, "is_active": True, "is_sensitive": False}
        ],
        focus_handle=lambda _h: True,
        set_window_state=lambda _h, _a: True,
    )
    fake_backend = SimpleNamespace(
        inspect_controls=lambda *a, **k: [],
        click_control=lambda h, q, ct=None, button="tap": recorded.append((h, q, ct, button)) or {"clicked_element": q},
        set_text_control=lambda *a, **k: {},
        read_window_text=lambda *a, **k: "",
    )
    utk = UiaToolkit(window_toolkit=WindowToolkit(fake_win), backend=fake_backend)
    out = utk.ui_click("Notepad", "File", button="right")
    assert out["button"] == "right"
    assert recorded == [(9, "File", None, "right")]
