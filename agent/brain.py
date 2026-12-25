from datetime import datetime, timezone
from typing import Any, Literal, Optional, Sequence
from pathlib import Path

from google.genai import types
from pydantic import Field

from config.settings import settings
from core.agent import AgentEngine, AgentTurnResult
from core.recall_lite import RecallLite
from core.skills import SkillStore
from core.task_state import TaskStateLedger
from core.tool_executor import ToolExecutor
from core.tool_registry import EmptyArgs, ToolArgs, ToolRegistry
from config.runtime_prefs import get_runtime_prefs_path
from intelligence.context_builder import ContextBuilder
from intelligence.gemini_client import GeminiClient
from intelligence.interaction_extractor import InteractionExtractor
from intelligence.local_vlm import HybridLLMClient
from memory.fts_memory import search_memories_hybrid
from memory.memory_manager import process_memory_proposal, retrieve_memory
from memory.repositories import (
    ProjectRepository,
    ReminderRepository,
    SessionRepository,
    TaskRepository,
)
from tools.browser_tools import BrowserToolkit
from tools.browser_tabs import BrowserTabToolkit
from tools.computer_tools import ComputerToolkit
from tools.doc_tools import DocToolkit
from tools.file_tools import FileToolkit
from tools.gui_tools import GuiToolkit
from tools.live_browser import LiveBrowserSession
from tools.paint_tools import PaintToolkit
from tools.sensors import SensorToolkit
from tools.system_tools import ALLOWED_APPS, SystemToolkit
from tools.teaching_mode import show_teaching_steps as emit_teaching_steps
from tools.uia_tools import UiaToolkit
from tools.window_tools import WindowToolkit


class SearchMemoryArgs(ToolArgs):
    category: Optional[
        Literal["preference", "background", "skill", "long_term_goal", "interest"]
    ] = Field(default=None, description="Optional memory category filter")
    keyword: Optional[str] = Field(default=None, description="Optional keyword to search")


class SaveMemoryArgs(ToolArgs):
    category: Literal["preference", "background", "skill", "long_term_goal", "interest"] = Field(
        ..., description="Category of the memory"
    )
    content: str = Field(..., description="Clear factual statement to remember")
    sensitivity: Literal["non_sensitive", "sensitive"] = Field(
        default="non_sensitive",
        description="Use 'sensitive' for private, financial, health, credential, or address info",
    )
    memory_key: Optional[str] = Field(
        default=None,
        description="Optional unique key for tracking updates to the same topic",
    )


class ManageTaskArgs(ToolArgs):
    action: Literal["create", "complete"] = Field(..., description="Create or complete a task")
    title: Optional[str] = Field(default=None, description="Task title (required for create)")
    task_id: Optional[int] = Field(default=None, description="Task ID (required for complete)")
    deadline: Optional[str] = Field(default=None, description="Optional deadline text")


class ManageReminderArgs(ToolArgs):
    action: Literal["create", "list", "cancel"] = Field(
        ..., description="Create, list, or cancel a reminder"
    )
    title: Optional[str] = Field(default=None, description="Reminder title (for create)")
    remind_at: Optional[str] = Field(
        default=None,
        description="ISO-8601 UTC timestamp such as 2026-12-18T18:00:00+00:00 (for create)",
    )
    reminder_id: Optional[int] = Field(default=None, description="Reminder ID (for cancel)")


class DirArg(ToolArgs):
    directory: str = Field(default=".", description="Permitted directory path to inspect or organize")


class ReadFileArg(ToolArgs):
    path: str = Field(..., description="Permitted file path to read")
    max_chars: int = Field(default=8000, ge=100, le=50000, description="Max characters to read")


class UndoFileArg(ToolArgs):
    undo_id: Optional[int] = Field(default=None, description="Optional undo log ID (defaults to latest)")


class SearchFilesArg(ToolArgs):
    directory: str = Field(..., description="Permitted directory path to search inside")
    query: str = Field(..., description="Filename or small text snippet substring to match")
    max_results: int = Field(default=25, ge=1, le=100)


class DiskUsageArg(ToolArgs):
    directory: str = Field(default=".", description="Permitted directory path to analyze disk usage")
    max_depth: int = Field(default=2, ge=1, le=6)
    top_n: int = Field(default=15, ge=1, le=50)


class DuplicateFilesArg(ToolArgs):
    directory: str = Field(default=".", description="Permitted directory path to scan for exact duplicate files")
    min_bytes: int = Field(default=1024, ge=1, description="Ignore files smaller than this size in bytes")
    max_groups: int = Field(default=25, ge=1, le=100)


class SaveSkillArg(ToolArgs):
    name: str = Field(..., min_length=1, max_length=80, description="Short unique skill name")
    steps: list[dict[str, Any]] = Field(..., min_length=1, max_length=25, description="List of {'tool': ..., 'args': {...}} steps (supports {{param}} placeholders)")
    trigger_phrase: str = Field(default="", max_length=160)
    description: str = Field(default="", max_length=400)


class ListSkillsArg(ToolArgs):
    query: Optional[str] = Field(default=None, description="Optional search keyword")


class RunSkillArg(ToolArgs):
    identifier: str = Field(..., min_length=1, description="Skill ID or name to replay")
    params: Optional[dict[str, Any]] = Field(default=None, description="Optional placeholder values")


class DeleteSkillArg(ToolArgs):
    identifier: str = Field(..., min_length=1, description="Skill ID or name to delete")


class RecallSearchArg(ToolArgs):
    query: str = Field(default="", max_length=200, description="Keyword to search Brady Recall Lite work timeline")
    limit: int = Field(default=20, ge=1, le=50)


class TeachingStepItem(ToolArgs):
    label: str = Field(..., min_length=1, max_length=96)
    x: int = Field(..., ge=0, le=8000)
    y: int = Field(..., ge=0, le=8000)
    w: Optional[int] = Field(default=None, ge=24, le=1600)
    h: Optional[int] = Field(default=None, ge=24, le=1000)


class TeachingStepsArg(ToolArgs):
    steps: list[TeachingStepItem] = Field(..., min_length=1, max_length=8, description="Numbered visual callouts to draw on screen")
    window_title: str = Field(default="", max_length=80)
    duration_ms: int = Field(default=12000, ge=2500, le=45000)


class ListUndoHistoryArg(ToolArgs):
    limit: int = Field(default=10, ge=1, le=50)


class OpenAppArg(ToolArgs):
    app_name: str = Field(
        ...,
        min_length=1,
        description=(
            "Desktop or Store app name/alias to launch without permission prompts "
            "(e.g. 'brave', 'chrome', 'edge', 'spotify', 'whatsapp', 'calculator', 'camera', 'vscode', 'notepad')"
        ),
    )
    target_path: Optional[str] = Field(
        default=None, description="Optional file or project folder path to open (use open_url_in_browser for websites)"
    )


class OpenUrlArg(ToolArgs):
    url: str = Field(
        ...,
        min_length=1,
        description="Website URL, domain, or alias (e.g. 'https://mail.google.com', 'gmail', 'youtube', 'github.com')",
    )
    browser: str = Field(
        default="default",
        description="Browser to open the tab in: 'brave', 'chrome', 'edge', 'firefox', or 'default'",
    )


class ListAppsArg(ToolArgs):
    query: str = Field(default="", description="Optional search keyword to filter installed apps")


class AssistantControlArg(ToolArgs):
    action: Literal["sleep", "stop", "mute"] = Field(
        default="sleep",
        description="Stop/sleep Brady voice listening (never powers off the PC)",
    )


class PowerActionArg(ToolArgs):
    action: Literal["lock", "sleep", "shutdown", "restart"] = Field(
        ...,
        description=(
            "PC hardware power action ONLY (lock, sleep, shutdown, restart the Windows computer). "
            "NEVER call this to stop or sleep Brady itself."
        ),
    )
    delay_seconds: int = Field(
        default=30,
        ge=10,
        le=3600,
        description="Grace countdown in seconds for shutdown/restart (10-3600s)",
    )


class SearchWebArg(ToolArgs):
    query: str = Field(..., description="Web search query (e.g., 'FastAPI WebSocket tutorial')")
    max_results: int = Field(default=5, ge=1, le=10, description="Max search results")


class FetchWebpageArg(ToolArgs):
    url: str = Field(..., description="Public http/https URL to read and summarize")
    max_chars: int = Field(default=6000, ge=200, le=20000, description="Max extracted chars")


class AnalyzeScreenArg(ToolArgs):
    question: str = Field(
        default="What is on my screen right now?",
        description="Specific question about what is visible on screen or whether a task completed",
    )
    annotate_grid: bool = Field(
        default=True,
        description="Overlay true-screen (x, y) pixel coordinate grid onto the screenshot",
    )


class VisualClickArg(ToolArgs):
    target_description: str = Field(
        ...,
        min_length=1,
        description="Exact visible label, tab title, icon, input field/column cell, or button to tap visually on screen",
    )
    button: Literal["tap", "left", "right", "double"] = Field(
        default="tap",
        description=(
            "Action type: 'tap' (single-finger primary tap, default — opens links/emails/videos and focuses inputs), "
            "'left' (logical primary click), 'double' (primary double-tap), or "
            "'right' (two-finger / secondary context-menu click — ONLY when explicitly requested)."
        ),
    )
    verify: bool = Field(
        default=True,
        description="Verify click took effect (fast pixel-diff check first; VLM verify only if screen did not visibly change)",
    )
    refine_zoom: bool = Field(
        default=False,
        description="Use extra Stage-2 zoomed crop refinement ONLY for tiny icons, dense tables, or small targets (default False for fast 1-call clicking)",
    )


class AnalyzeImageArg(ToolArgs):
    path: str = Field(..., description="Permitted image file path (.png, .jpg, .webp)")
    question: str = Field(
        default="Describe what is shown in this image.",
        description="Question about the image",
    )


class LiveBrowserNavigateArg(ToolArgs):
    url: str = Field(..., description="Public http/https URL to open interactively in Chrome")


class LiveBrowserClickArg(ToolArgs):
    selector: str = Field(..., description="CSS selector of the element to click")


class LiveBrowserTypeArg(ToolArgs):
    selector: str = Field(..., description="CSS selector of the input box")
    text: str = Field(..., description="Text to type into the input box")
    press_enter: bool = Field(default=False, description="Whether to press Enter after typing")


class LiveBrowserKeyArg(ToolArgs):
    key: str = Field(..., description="Key name to press in the live browser (e.g. 'Enter', 'Tab')")


class LiveBrowserReadArg(ToolArgs):
    max_chars: int = Field(default=4000, ge=100, le=20000, description="Max visible text chars to read")


class GuiClickArg(ToolArgs):
    x: int = Field(..., ge=0, description="Screen X coordinate")
    y: int = Field(..., ge=0, description="Screen Y coordinate")
    button: Literal["tap", "left", "right", "double"] = Field(
        default="tap",
        description=(
            "Action type: 'tap' (single-finger primary tap, default), 'left' (logical primary click), "
            "'double' (primary double-tap), or 'right' (secondary context-menu click ONLY when explicitly asked)."
        ),
    )


class GuiTypeArg(ToolArgs):
    text: str = Field(..., min_length=1, max_length=2000, description="Text to type into the active window")


class GuiHotkeyArg(ToolArgs):
    keys: list[str] = Field(..., min_length=1, max_length=4, description="1 to 4 key names (e.g. ['ctrl', 'c'])")


class GuiScrollArg(ToolArgs):
    clicks: int = Field(
        ...,
        ge=-20,
        le=20,
        description=(
            "Wheel notches (+ UP, - DOWN; 120 WHEEL_DELTA each). Use -5 for normal scroll down, "
            "-10 for large scroll down, +5 for normal scroll up, +10 for large scroll up. "
            "Leave x/y omitted to automatically scroll the active window content area."
        ),
    )
    x: Optional[int] = Field(default=None, ge=0, description="Optional screen X coordinate")
    y: Optional[int] = Field(default=None, ge=0, description="Optional screen Y coordinate")


class GuiDragArg(ToolArgs):
    start_x: int = Field(..., ge=0, description="Drag start X coordinate")
    start_y: int = Field(..., ge=0, description="Drag start Y coordinate")
    end_x: int = Field(..., ge=0, description="Drag end X coordinate")
    end_y: int = Field(..., ge=0, description="Drag end Y coordinate")


class WindowQueryArg(ToolArgs):
    title_query: str = Field(..., min_length=1, description="Window title or process name (e.g. 'Camera', 'Spotify')")


class WindowActionArg(ToolArgs):
    title_query: str = Field(..., min_length=1, description="Window title or process name")
    action: Literal["minimize", "maximize", "restore", "close"] = Field(
        ..., description="Window state action to apply"
    )


class WaitWindowArg(ToolArgs):
    title_query: str = Field(..., min_length=1, description="Window title or process name to wait for")
    timeout_seconds: float = Field(default=8.0, ge=0.2, le=30.0, description="Max wait seconds")


class InspectUiArg(ToolArgs):
    window_title: str = Field(..., min_length=1, description="Target open window title or process name")
    max_elements: int = Field(default=45, ge=1, le=100, description="Max interactive controls to return")
    control_type: Optional[str] = Field(
        default=None, description="Optional UIA control type filter (e.g. 'Button', 'Edit', 'MenuItem')"
    )


class UiClickArg(ToolArgs):
    window_title: str = Field(..., min_length=1, description="Target open window title or process name")
    element_name: str = Field(..., min_length=1, description="Button/menu/tab name or automation_id to tap")
    control_type: Optional[str] = Field(default=None, description="Optional UIA control type filter")
    button: Literal["tap", "left", "right", "double"] = Field(
        default="tap",
        description=(
            "Action type: 'tap' (single-finger primary tap, default), 'left' (logical primary click), "
            "'double' (primary double-tap), or 'right' (secondary context-menu click ONLY when explicitly asked)."
        ),
    )


class UiTypeArg(ToolArgs):
    window_title: str = Field(..., min_length=1, description="Target open window title or process name")
    text: str = Field(..., min_length=1, max_length=2000, description="Text to type into the control")
    element_name: str = Field(
        default="active",
        description="Target Edit/Document control name or automation_id (or 'active' for first text box)",
    )
    press_enter: bool = Field(default=False, description="Whether to press Enter after typing")


class UiReadArg(ToolArgs):
    window_title: str = Field(..., min_length=1, description="Target open window title or process name")
    max_chars: int = Field(default=4000, ge=100, le=20000, description="Max characters to read")


class CapturePhotoArg(ToolArgs):
    save_path: str = Field(..., description="Permitted .png/.jpg/.jpeg file path where photo will be saved")


class SensorTriggerArg(ToolArgs):
    trigger: Literal["immediate", "clap", "smile", "palm", "two_palms", "gesture"] = Field(
        ...,
        description="Trigger condition: 'two_palms', 'palm', 'gesture', 'smile', 'clap', or 'immediate'",
    )
    save_path: str = Field(
        default="Pictures/brady_capture.jpg",
        description="Permitted .png/.jpg/.jpeg file path where photo will be saved",
    )
    max_checks: int = Field(default=15, ge=1, le=30, description="Bounded trigger poll attempts (1-30)")


class SnapWindowArg(ToolArgs):
    title_query: str = Field(..., min_length=1, description="Window title or process name")
    zone: Literal[
        "left",
        "right",
        "top",
        "bottom",
        "top_left",
        "top_right",
        "bottom_left",
        "bottom_right",
        "left_70",
        "right_30",
        "center",
    ] = Field(default="left", description="Target monitor zone excluding taskbar")


class TileWindowsArg(ToolArgs):
    window_queries: list[str] = Field(..., min_length=2, max_length=4, description="2 to 4 window titles or process names")
    layout: Literal["split_50_50", "left_70_right_30", "stack_vertical", "grid_2x2"] = Field(
        default="split_50_50",
        description="Layout preset across the work area",
    )


class NavigateMenuArg(ToolArgs):
    window_title: str = Field(..., min_length=1, description="Target desktop app window title or process name")
    menu_path: list[str] = Field(..., min_length=1, max_length=6, description="Ordered menu/control names (e.g. ['View', 'Show Waveforms'])")
    control_type: Optional[str] = Field(default=None, description="Optional UIA control type filter")


class ReadClipboardArg(ToolArgs):
    max_chars: int = Field(default=8000, ge=100, le=16000, description="Max characters to read")


class WriteClipboardArg(ToolArgs):
    text: str = Field(..., max_length=16000, description="Text to place on the Windows clipboard")


class ReplaceEditorArg(ToolArgs):
    new_text: str = Field(..., min_length=1, max_length=16000, description="Rewritten draft text to paste into focused editor")
    restore_clipboard: bool = Field(default=True, description="Restore previous clipboard contents after pasting")


class FormFieldItem(ToolArgs):
    selector: str = Field(..., min_length=1, description="CSS selector of input/textarea")
    value: str = Field(..., max_length=2000, description="Value to fill into that field")


class FillFormBatchArg(ToolArgs):
    fields: list[FormFieldItem] = Field(..., min_length=1, max_length=25, description="List of {selector, value} fields to fill without submitting")


class ExtractDocArg(ToolArgs):
    path: str = Field(..., min_length=1, description="Permitted PDF, Word (.docx), Excel (.xlsx), PowerPoint (.pptx), CSV, or text path")
    max_pages: int = Field(default=12, ge=1, le=100, description="Max pages, sheets, or slides")
    max_chars: int = Field(default=12000, ge=100, le=50000, description="Max characters returned")


class AppendExcelArg(ToolArgs):
    path: str = Field(..., min_length=1, description="Permitted .xlsx workbook path")
    rows: list[list[str | int | float]] = Field(..., min_length=1, max_length=200, description="Rows to append at the next empty row")
    sheet_name: Optional[str] = Field(default=None, description="Optional worksheet name")
    column_headers: Optional[list[str]] = Field(
        default=None,
        description="Optional list of target column header names or letters matching each row position (e.g. ['Invoice', 'Total', 'Status'])",
    )
    create_missing_columns: bool = Field(
        default=False,
        description="Create new row-1 header columns if a name in column_headers does not exist yet",
    )


class ExcelCellUpdate(ToolArgs):
    cell: Optional[str] = Field(default=None, description="Optional exact A1 cell reference such as 'D3' or 'B12'")
    row: Optional[int] = Field(default=None, ge=1, description="1-based row number (required when 'cell' is omitted)")
    column: Optional[str] = Field(default=None, description="Exact row-1 column header name (e.g. 'Status') or column letter (e.g. 'D')")
    value: Optional[str | int | float | bool] = Field(default=None, description="Value to write into that cell")


class WriteExcelCellsArg(ToolArgs):
    path: str = Field(..., min_length=1, description="Permitted .xlsx workbook path")
    updates: list[ExcelCellUpdate] = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Specific cell updates by A1 coordinate or by row + exact column header/letter",
    )
    sheet_name: Optional[str] = Field(default=None, description="Optional existing worksheet name")
    create_missing_columns: bool = Field(
        default=False,
        description="Create a new row-1 header column if a named column does not exist yet",
    )


class CreateSlideTableArg(ToolArgs):
    path: str = Field(..., min_length=1, description="Permitted .pptx presentation path")
    title: str = Field(..., min_length=1, description="Slide title")
    headers: list[str] = Field(..., min_length=1, max_length=12, description="Table header columns")
    rows: list[list[str | int | float]] = Field(..., max_length=30, description="Table rows")


class AppendDocxArg(ToolArgs):
    path: str = Field(..., min_length=1, description="Permitted .docx Word document path")
    heading: str = Field(..., min_length=1, description="Section heading")
    bullets: list[str] = Field(..., min_length=1, max_length=50, description="Bullet points to append")


class SmartOrganizeArg(ToolArgs):
    directory: str = Field(..., min_length=1, description="Permitted directory to organize")
    categories: list[str] = Field(..., min_length=1, max_length=12, description="Target category folders (e.g. ['Receipts', 'Design Assets', 'Contracts'])")


class BatchRenameArg(ToolArgs):
    directory: str = Field(..., min_length=1, description="Permitted folder whose files will be batch-renamed")
    label: str = Field(default="Asset", min_length=1, max_length=40, description="Base client or project label")
    start_index: int = Field(default=1, ge=0, description="Starting sequence number")
    extensions: Optional[list[str]] = Field(default=None, description="Optional file extensions filter (e.g. ['.jpg', '.png'])")


class PaintOpenArg(ToolArgs):
    file_path: Optional[str] = Field(default=None, description="Optional permitted image path to open in MS Paint")


class PaintPresetArg(ToolArgs):
    subject: Literal[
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
    ] = Field(..., description="Built-in layered & shaded illustration preset to render and open in MS Paint")
    output_path: Optional[str] = Field(default=None, description="Optional permitted output .png path")
    width: int = Field(default=1280, ge=256, le=2560)
    height: int = Field(default=720, ge=256, le=2560)
    open_in_paint: bool = Field(default=True, description="Open the rendered artwork directly in MS Paint")
    delivery: Literal["file", "clipboard_paste"] = Field(default="file", description="Open saved file in Paint or paste via clipboard")


class PaintShapeItem(ToolArgs):
    type: Literal[
        "linear_gradient",
        "radial_shade",
        "rect",
        "rounded_rect",
        "ellipse",
        "circle",
        "polygon",
        "line",
        "polyline",
        "bezier",
        "arc",
        "chord",
        "pieslice",
        "star",
        "cloud",
        "heart",
        "text",
    ] = Field(..., description="Layer primitive type")
    x0: Optional[float] = None
    y0: Optional[float] = None
    x1: Optional[float] = None
    y1: Optional[float] = None
    cx: Optional[float] = None
    cy: Optional[float] = None
    rx: Optional[float] = None
    ry: Optional[float] = None
    r: Optional[float] = None
    radius: Optional[float] = None
    points: Optional[list[list[float]]] = None
    colors: Optional[list[str]] = None
    gradient: Optional[list[str]] = None
    bounds: Optional[list[float]] = None
    angle: Optional[float] = None
    fill: Optional[str] = None
    outline: Optional[str] = None
    outline_width: Optional[float] = None
    width: Optional[float] = None
    color: Optional[str] = None
    opacity: Optional[float] = None
    softness: Optional[float] = None
    start: Optional[float] = None
    end: Optional[float] = None
    spikes: Optional[int] = None
    outer_r: Optional[float] = None
    inner_r: Optional[float] = None
    scale: Optional[float] = None
    text: Optional[str] = None
    x: Optional[float] = None
    y: Optional[float] = None
    size: Optional[float] = None
    anchor: Optional[str] = None
    closed: Optional[bool] = None


class PaintSceneArg(ToolArgs):
    title: str = Field(..., min_length=1, max_length=80, description="Artwork title")
    shapes: list[PaintShapeItem] = Field(..., min_length=1, max_length=120, description="Ordered bottom-to-top layered shapes using normalized 0..1 coordinates")
    width: int = Field(default=1280, ge=256, le=2560)
    height: int = Field(default=720, ge=256, le=2560)
    background: str = Field(default="#F2F4F7", description="Base canvas hex color")
    output_path: Optional[str] = Field(default=None, description="Optional permitted output .png path")
    open_in_paint: bool = Field(default=True, description="Open rendered image directly in MS Paint")
    delivery: Literal["file", "clipboard_paste"] = Field(default="file")


class PaintLiveActionItem(ToolArgs):
    type: Literal["select_color", "select_tool", "line", "polyline", "rect", "circle", "ellipse", "dot", "fill_at"]
    name: Optional[str] = None
    x0: Optional[float] = None
    y0: Optional[float] = None
    x1: Optional[float] = None
    y1: Optional[float] = None
    cx: Optional[float] = None
    cy: Optional[float] = None
    rx: Optional[float] = None
    ry: Optional[float] = None
    r: Optional[float] = None
    x: Optional[float] = None
    y: Optional[float] = None
    points: Optional[list[list[float]]] = None
    segments: Optional[int] = None


class PaintLiveDrawArg(ToolArgs):
    actions: list[PaintLiveActionItem] = Field(..., min_length=1, max_length=80, description="Live mouse stroke actions using normalized 0..1 MS Paint canvas coordinates")
    launch_if_closed: bool = Field(default=True)
    stroke_delay: float = Field(default=0.015, ge=0.0, le=0.1)


class PaintGenerateArtArg(ToolArgs):
    prompt: str = Field(..., min_length=2, max_length=600, description="Detailed description of the artwork to generate accurately")
    style: Literal[
        "digital_illustration",
        "comic_ink",
        "pencil_sketch",
        "line_art",
        "watercolor",
        "vector_flat",
        "anime_cel",
        "realistic",
    ] = Field(default="digital_illustration")
    title: Optional[str] = Field(default=None, max_length=80)
    reference_path: Optional[str] = Field(default=None, description="Optional local reference image file path")
    reference_window: Optional[str] = Field(default=None, description="Optional open window title/process (e.g. 'Chrome', 'Brave', 'Paint') to screenshot directly as the visual reference")
    reference_url: Optional[str] = Field(default=None, description="Optional direct public image URL to use as reference")
    use_current_screen: bool = Field(default=False, description="Capture current monitor as visual reference when no specific window/path is passed")
    width: int = Field(default=1280, ge=256, le=2560)
    height: int = Field(default=720, ge=256, le=2560)
    output_path: Optional[str] = None
    open_in_paint: bool = Field(default=True)
    delivery: Literal["file", "clipboard_paste"] = Field(default="file")


class PaintTraceReferenceArg(ToolArgs):
    style: Literal["cel_shaded", "clean_line_art", "pencil_sketch", "watercolor"] = Field(default="cel_shaded")
    title: str = Field(default="Reference Artwork", max_length=80)
    reference_path: Optional[str] = None
    reference_window: Optional[str] = Field(default=None, description="Window title/app (e.g. 'Chrome', 'Brave', 'Paint') to capture and convert cleanly")
    reference_url: Optional[str] = None
    use_current_screen: bool = Field(default=True)
    colors: int = Field(default=12, ge=4, le=24)
    width: int = Field(default=1280, ge=256, le=2560)
    height: int = Field(default=720, ge=256, le=2560)
    output_path: Optional[str] = None
    open_in_paint: bool = Field(default=True)
    delivery: Literal["file", "clipboard_paste"] = Field(default="file")


class PaintLiveSketchArg(ToolArgs):
    reference_path: Optional[str] = None
    reference_window: Optional[str] = None
    reference_url: Optional[str] = None
    use_current_screen: bool = Field(default=False)
    max_strokes: int = Field(default=75, ge=5, le=180)
    launch_if_closed: bool = Field(default=True)


class WebDigestDocxArg(ToolArgs):
    url: Optional[str] = Field(default=None, description="Optional webpage URL; omit to auto-detect the open Chrome/Brave/Edge tab")
    instruction: Optional[str] = Field(default=None, description="Optional focus or summarization instruction")
    open_after: bool = Field(default=True, description="Open the generated Word (.docx) file immediately")


def _get_time() -> str:
    return datetime.now().strftime("%I:%M:%S %p")


def _list_project_files() -> list[str]:
    hidden = {".env", ".venv", ".git", "__pycache__", ".pytest_cache"}
    return sorted(
        item.name
        for item in settings.project_root.iterdir()
        if item.name not in hidden
    )


def _list_projects_and_tasks() -> dict[str, Any]:
    return {
        "projects": ProjectRepository.list_projects(status="active"),
        "pending_tasks": TaskRepository.list_tasks(status="pending"),
    }


def _manage_task(
    action: str,
    title: str | None = None,
    task_id: int | None = None,
    deadline: str | None = None,
) -> dict[str, Any]:
    if action == "create":
        clean_title = title.strip() if isinstance(title, str) else ""
        if not clean_title:
            return {"success": False, "error": "Task title is required to create a task."}
        new_id = TaskRepository.create_task(title=clean_title, deadline=deadline)
        return {"success": True, "task_id": new_id}

    if task_id is None or isinstance(task_id, bool):
        return {"success": False, "error": "task_id is required to complete a task."}
    updated = TaskRepository.update_task_status(task_id=task_id, status="completed")
    return {"success": updated, "task_id": task_id}


def _manage_reminder(
    action: str,
    title: str | None = None,
    remind_at: str | None = None,
    reminder_id: int | None = None,
) -> dict[str, Any]:
    if action == "list":
        return {"success": True, "reminders": ReminderRepository.list_pending_reminders()}
    if action == "create":
        clean_title = title.strip() if isinstance(title, str) else ""
        clean_remind_at = remind_at.strip() if isinstance(remind_at, str) else ""
        if not clean_title or not clean_remind_at:
            return {"success": False, "error": "Both title and remind_at are required."}
        try:
            new_id = ReminderRepository.create_reminder(title=clean_title, remind_at=clean_remind_at)
        except ValueError as error:
            return {"success": False, "error": str(error)}
        return {"success": True, "reminder_id": new_id}
    if reminder_id is None or isinstance(reminder_id, bool):
        return {"success": False, "error": "reminder_id is required to cancel."}
    return {"success": ReminderRepository.cancel_reminder(reminder_id), "reminder_id": reminder_id}


class LevelPercentArg(ToolArgs):
    level: int = Field(..., ge=0, le=100, description="Percentage level from 0 to 100")


class MuteArg(ToolArgs):
    muted: bool = Field(..., description="True to mute system audio, False to unmute")


class FilePathOnlyArg(ToolArgs):
    path: str = Field(..., min_length=1, description="Permitted image or file path")


class SelectFileDialogArg(ToolArgs):
    file_path: str = Field(..., min_length=1, description="Permitted file path to enter into the open Windows file picker")
    timeout_seconds: float = Field(default=6.0, ge=0.5, le=20.0)


class BrowserTabQueryArg(ToolArgs):
    query: str = Field(..., min_length=1, description="Tab title, site name, or URL keyword (e.g. 'Instagram', 'mail', 'AI Journey')")
    browser: str = Field(default="", description="Optional browser filter ('brave', 'chrome', 'edge')")


class CloseBrowserTabArg(ToolArgs):
    query: str = Field(default="", description="Tab title/keyword to close; leave empty to close ONLY the active tab via Ctrl+W")
    browser: str = Field(default="", description="Optional browser filter ('brave', 'chrome', 'edge')")
    close_all_matching: bool = Field(default=False, description="Close every open tab matching query (e.g. all extra Instagram tabs)")


class ListBrowserTabsArg(ToolArgs):
    browser: str = Field(default="", description="Optional browser filter ('brave', 'chrome', 'edge')")


class CdpClickTextArg(ToolArgs):
    target_text: str = Field(..., min_length=1, description="Visible button/link/tab text or aria-label to click via CDP")
    tab_query: str = Field(default="", description="Optional tab title or site keyword")


def _build_default_registry(
    file_toolkit: FileToolkit,
    system_toolkit: SystemToolkit,
    browser_toolkit: BrowserToolkit,
    computer_toolkit: ComputerToolkit,
    live_browser: LiveBrowserSession,
    gui_toolkit: GuiToolkit,
    sensor_toolkit: SensorToolkit,
    window_toolkit: WindowToolkit,
    uia_toolkit: UiaToolkit,
    doc_toolkit: DocToolkit,
    paint_toolkit: PaintToolkit,
    browser_tab_toolkit: BrowserTabToolkit | None = None,
    llm_client: Any = None,
    skill_store: SkillStore | None = None,
    recall_lite: RecallLite | None = None,
    teaching_emitter: Any | None = None,
) -> ToolRegistry:
    registry = ToolRegistry()

    registry.register("get_time", "Returns the current system time.", _get_time)
    registry.register(
        "list_files",
        "Lists top-level files and folders in the Brady project.",
        _list_project_files,
    )
    registry.register(
        "search_memories",
        "Searches Brady's saved long-term memories by optional category or keyword.",
        lambda category=None, keyword=None: retrieve_memory(category=category, keyword=keyword),
        args_schema=SearchMemoryArgs,
    )
    registry.register(
        "save_user_memory",
        "Proposes saving a new user fact or preference through Brady's memory policy.",
        lambda category, content, sensitivity="non_sensitive", memory_key=None: process_memory_proposal(
            category=category,
            content=content,
            source="assistant_tool",
            classification="new",
            sensitivity=sensitivity,
            confidence=0.9,
            memory_key=memory_key,
        ),
        args_schema=SaveMemoryArgs,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "list_projects_and_tasks",
        "Lists active projects and pending tasks so Brady can continue ongoing work.",
        _list_projects_and_tasks,
    )
    registry.register(
        "manage_task",
        "Creates a new task or marks an existing pending task as completed.",
        _manage_task,
        args_schema=ManageTaskArgs,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "manage_reminder",
        "Creates, lists, or cancels scheduled reminders.",
        _manage_reminder,
        args_schema=ManageReminderArgs,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "list_permitted_directory",
        "Lists files and folders inside a permitted directory.",
        file_toolkit.list_directory,
        args_schema=DirArg,
        checks_paths=True,
    )
    registry.register(
        "read_permitted_file",
        "Reads a text file inside permitted directories with secrets redacted.",
        file_toolkit.read_file,
        args_schema=ReadFileArg,
        checks_paths=True,
    )
    registry.register(
        "plan_organize_directory",
        "Previews how loose files in a directory would be organized without moving anything.",
        file_toolkit.plan_organize_directory,
        args_schema=DirArg,
        checks_paths=True,
    )
    registry.register(
        "execute_organize_directory",
        "Organizes loose files into category folders and saves an undo log (requires approval).",
        file_toolkit.execute_organize_directory,
        args_schema=DirArg,
        risk_tier="EXTERNAL_OR_OS",
        checks_paths=True,
    )
    registry.register(
        "undo_last_file_action",
        "Reverts the most recent file organization action (requires approval).",
        file_toolkit.undo_file_action,
        args_schema=UndoFileArg,
        risk_tier="EXTERNAL_OR_OS",
    )
    registry.register(
        "search_files",
        "Recursively searches filenames and small text previews inside a permitted directory.",
        file_toolkit.search_files,
        args_schema=SearchFilesArg,
        risk_tier="SAFE_READ",
        checks_paths=True,
    )
    registry.register(
        "list_undo_history",
        "Lists recent reversible file organization/rename undo log entries.",
        file_toolkit.list_undo_history,
        args_schema=ListUndoHistoryArg,
        risk_tier="SAFE_READ",
    )
    registry.register(
        "get_system_info",
        "Returns current OS, Python version, allowed file roots, and free disk space.",
        system_toolkit.get_system_info,
    )
    registry.register(
        "inspect_project_status",
        "Inspects a permitted project folder for tech stack, git branch, changed files, and recent commits.",
        system_toolkit.inspect_project_status,
        args_schema=DirArg,
        checks_paths=True,
    )
    registry.register(
        "open_application",
        f"Launches any installed desktop/Store app immediately (aliases: {', '.join(sorted(ALLOWED_APPS))}), optionally at a path.",
        system_toolkit.open_application,
        args_schema=OpenAppArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "open_url_in_browser",
        "Opens any public website or alias ('gmail', 'youtube', 'github', etc.) directly as a new tab in the user's chosen browser ('brave', 'chrome', 'edge', 'firefox', or 'default') without asking permission.",
        system_toolkit.open_url_in_browser,
        args_schema=OpenUrlArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "list_installed_apps",
        "Searches installed Windows desktop and Store apps by optional keyword.",
        system_toolkit.list_installed_apps,
        args_schema=ListAppsArg,
    )
    registry.register(
        "assistant_control",
        "Stops, sleeps, or mutes Brady voice listening cleanly (never touches PC OS power).",
        system_toolkit.assistant_control,
        args_schema=AssistantControlArg,
    )
    registry.register(
        "power_action",
        "Locks, sleeps, shuts down, or restarts the Windows PC with a cancelable countdown (requires explicit confirmation; NEVER use to stop Brady).",
        system_toolkit.power_action,
        args_schema=PowerActionArg,
        risk_tier="EXTERNAL_OR_OS",
    )
    registry.register(
        "cancel_pending_shutdown",
        "Aborts a pending Windows shutdown or restart countdown immediately.",
        system_toolkit.cancel_pending_shutdown,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "search_web",
        "Searches the public web for tutorials, docs, and information.",
        browser_toolkit.search_web,
        args_schema=SearchWebArg,
    )
    registry.register(
        "fetch_webpage",
        "Fetches and extracts readable text from a public http/https webpage safely.",
        browser_toolkit.fetch_webpage,
        args_schema=FetchWebpageArg,
    )
    registry.register(
        "analyze_screen",
        "Captures the current screen with a true-pixel coordinate grid (respecting privacy blocklists) without asking permission to inspect UI or visually verify task completion.",
        computer_toolkit.analyze_screen,
        args_schema=AnalyzeScreenArg,
        risk_tier="SAFE_READ",
    )
    registry.register(
        "visual_click",
        "Visually locates a tab, button, link, input field/column cell, or icon on screen using two-stage coarse-to-fine pixel targeting, performs a single-finger primary tap by default (or explicit left/right/double click), and verifies via a follow-up screenshot.",
        computer_toolkit.visual_click,
        args_schema=VisualClickArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "analyze_image_file",
        "Reads and analyzes an image file inside permitted directories.",
        computer_toolkit.analyze_image_file,
        args_schema=AnalyzeImageArg,
        checks_paths=True,
    )
    registry.register(
        "browser_navigate",
        "Opens a public website live in an interactive Chromium browser automation session without asking permission (still SSRF-protected). Prefer open_url_in_browser when the user specifies a browser like Brave or wants a regular tab.",
        live_browser.navigate,
        args_schema=LiveBrowserNavigateArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "browser_click",
        "Clicks an element matching a CSS selector in the live browser (runs directly for play/pause/navigation; asks approval only on sensitive actions like Send, Subscribe, Forward, Pay, or Delete).",
        live_browser.click,
        args_schema=LiveBrowserClickArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "browser_type",
        "Types text into an input matching a CSS selector in the live browser (asks approval only when submitting sensitive controls).",
        live_browser.type_text,
        args_schema=LiveBrowserTypeArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "browser_press_key",
        "Presses a keyboard key inside the live browser session (e.g. Space for play/pause, arrows for seek).",
        live_browser.press_key,
        args_schema=LiveBrowserKeyArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "browser_read_page",
        "Reads quarantined visible text from the current live browser page.",
        live_browser.read_page,
        args_schema=LiveBrowserReadArg,
    )
    registry.register(
        "list_open_windows",
        "Lists currently visible desktop windows, process names, and bounds (sensitive titles redacted).",
        window_toolkit.list_open_windows,
    )
    registry.register(
        "focus_window",
        "Brings an open desktop application window to the foreground (restores if minimized).",
        window_toolkit.focus_window,
        args_schema=WindowQueryArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "window_action",
        "Minimizes, maximizes, restores, or closes an open desktop window.",
        window_toolkit.window_action,
        args_schema=WindowActionArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "wait_for_window",
        "Waits briefly for a newly launched desktop application window to appear.",
        window_toolkit.wait_for_window,
        args_schema=WaitWindowArg,
    )
    registry.register(
        "inspect_app_ui",
        "Inspects interactive UI buttons, text inputs, tabs, and menus inside an open desktop window.",
        uia_toolkit.inspect_app_ui,
        args_schema=InspectUiArg,
    )
    registry.register(
        "ui_click",
        "Taps/invokes a named UI button, tab, cell, or menu inside an open desktop app (defaults to single-finger primary tap; supports explicit right/double click; pauses only on sensitive Send/Delete/Pay controls).",
        uia_toolkit.ui_click,
        args_schema=UiClickArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "ui_type",
        "Types text into a named input box, form field, table column cell, or active editor inside an open desktop app (prefers editable controls and resolves HeaderItem/Text labels cleanly).",
        uia_toolkit.ui_type,
        args_schema=UiTypeArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "ui_read_text",
        "Reads visible UI labels or document text inside an open non-sensitive desktop app.",
        uia_toolkit.ui_read_text,
        args_schema=UiReadArg,
    )
    registry.register(
        "gui_click",
        "Performs a single-finger primary tap (default) or explicit left/right/double click at screen coordinates with SM_SWAPBUTTON handling and active-window privacy checks.",
        gui_toolkit.click_at,
        args_schema=GuiClickArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "gui_type",
        "Types text into the active non-sensitive desktop window.",
        gui_toolkit.type_text,
        args_schema=GuiTypeArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "gui_hotkey",
        "Presses a desktop hotkey combination in a non-sensitive window.",
        gui_toolkit.press_hotkey,
        args_schema=GuiHotkeyArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "gui_scroll",
        "Scrolls up or down in the active non-sensitive window.",
        gui_toolkit.scroll,
        args_schema=GuiScrollArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "gui_drag",
        "Drags the mouse between two screen coordinates in a non-sensitive window.",
        gui_toolkit.drag,
        args_schema=GuiDragArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "capture_photo",
        "Captures a photo (via direct webcam or the open Windows Camera app) and saves it inside a permitted folder.",
        sensor_toolkit.capture_photo,
        args_schema=CapturePhotoArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "watch_and_capture",
        "Watches live webcam or open Camera app preview for 'two_palms', 'palm', 'gesture', 'smile', or 'clap' and captures a photo into a permitted folder.",
        sensor_toolkit.watch_and_capture,
        args_schema=SensorTriggerArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "snap_window",
        "Snaps an open window cleanly to half, quarter, or 70/30 monitor zones excluding the taskbar.",
        window_toolkit.snap_window,
        args_schema=SnapWindowArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "tile_windows",
        "Tiles 2 to 4 open apps side-by-side or in a 2x2 grid cleanly without overlapping the taskbar.",
        window_toolkit.tile_windows,
        args_schema=TileWindowsArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "navigate_menu_path",
        "Clicks a sequence of nested menu items or UI buttons in one call cleanly with sensitive-action checks.",
        uia_toolkit.navigate_menu_path,
        args_schema=NavigateMenuArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "read_clipboard",
        "Reads redacted text currently on the Windows clipboard.",
        gui_toolkit.read_clipboard,
        args_schema=ReadClipboardArg,
        risk_tier="SAFE_READ",
    )
    registry.register(
        "write_clipboard",
        "Copies text cleanly to the Windows clipboard for fast pasting.",
        gui_toolkit.write_clipboard,
        args_schema=WriteClipboardArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "read_focused_editor",
        "Reads text from the currently focused message box or editor without sending.",
        gui_toolkit.read_focused_editor,
        args_schema=EmptyArgs,
        risk_tier="SAFE_READ",
    )
    registry.register(
        "replace_focused_editor",
        "Replaces text in the currently focused email/chat draft box and pauses with the cursor parked cleanly (never sends).",
        gui_toolkit.replace_focused_editor,
        args_schema=ReplaceEditorArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "browser_fill_form_batch",
        "Fills multiple browser form fields cleanly in one step and parks before submission for human review.",
        live_browser.fill_form_batch,
        args_schema=FillFormBatchArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "extract_document_text",
        "Extracts readable text and tables from PDF, Word (.docx), Excel (.xlsx), PowerPoint (.pptx), CSV, or text files.",
        doc_toolkit.extract_document_text,
        args_schema=ExtractDocArg,
        risk_tier="SAFE_READ",
        checks_paths=True,
    )
    registry.register(
        "append_excel_rows",
        "Appends rows to the next empty row of a permitted .xlsx workbook, aligning values to exact named column headers or letters when column_headers is provided.",
        doc_toolkit.append_excel_rows,
        args_schema=AppendExcelArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "write_excel_cells",
        "Writes or updates specific cells in a permitted .xlsx workbook by exact A1 coordinate or by row + column header/letter (fails loudly if column name is missing).",
        doc_toolkit.write_excel_cells,
        args_schema=WriteExcelCellsArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "create_slide_table",
        "Adds a comparison table slide to a permitted .pptx presentation.",
        doc_toolkit.create_slide_table,
        args_schema=CreateSlideTableArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "append_docx_notes",
        "Appends a section heading and bullet notes cleanly to a permitted .docx Word file.",
        doc_toolkit.append_docx_notes,
        args_schema=AppendDocxArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "plan_smart_organize",
        "Dry-run preview sorting loose files into custom content-based folders (e.g. Receipts, Contracts, Design Assets).",
        file_toolkit.plan_smart_organize,
        args_schema=SmartOrganizeArg,
        risk_tier="SAFE_READ",
        checks_paths=True,
    )
    registry.register(
        "execute_smart_organize",
        "Moves loose files into custom content-based folders with full reversible undo logging (requires approval).",
        file_toolkit.execute_smart_organize,
        args_schema=SmartOrganizeArg,
        risk_tier="EXTERNAL_OR_OS",
        checks_paths=True,
    )
    registry.register(
        "plan_batch_rename",
        "Dry-run chronological batch rename preview using YYYY-MM-DD_Label_01 format.",
        file_toolkit.plan_batch_rename,
        args_schema=BatchRenameArg,
        risk_tier="SAFE_READ",
        checks_paths=True,
    )
    registry.register(
        "execute_batch_rename",
        "Renames files chronologically in YYYY-MM-DD_Label_01 order with full reversible undo logging (requires approval).",
        file_toolkit.execute_batch_rename,
        args_schema=BatchRenameArg,
        risk_tier="EXTERNAL_OR_OS",
        checks_paths=True,
    )
    registry.register(
        "paint_open",
        "Opens Windows MS Paint, optionally loading a permitted image file directly for editing.",
        paint_toolkit.open_paint,
        args_schema=PaintOpenArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "paint_draw_preset",
        "Renders a high-craft layered, shaded illustration (sunset_landscape, house, robot, flower, cat, car, tree, human_figure, solar_system, heart) and opens it in MS Paint.",
        paint_toolkit.draw_preset,
        args_schema=PaintPresetArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "paint_draw_scene",
        "Draws and colors a custom layered anti-aliased illustration (gradients, bezier curves, soft shading, outlines, text) using normalized 0..1 coordinates and opens it in MS Paint.",
        lambda title, shapes, width=1280, height=720, background="#F2F4F7", output_path=None, open_in_paint=True, delivery="file": paint_toolkit.draw_scene(
            title=title,
            shapes=[s.model_dump(exclude_none=True) if hasattr(s, "model_dump") else dict(s) for s in shapes],
            width=width,
            height=height,
            background=background,
            output_path=output_path,
            open_in_paint=open_in_paint,
            delivery=delivery,
        ),
        args_schema=PaintSceneArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "paint_live_draw",
        "Executes live stroke-by-stroke mouse drawing actions (lines, rectangles, ellipses, polylines, color/tool selection, fill) directly on the MS Paint canvas.",
        lambda actions, launch_if_closed=True, stroke_delay=0.015: paint_toolkit.live_draw(
            actions=[a.model_dump(exclude_none=True) if hasattr(a, "model_dump") else dict(a) for a in actions],
            launch_if_closed=launch_if_closed,
            stroke_delay=stroke_delay,
        ),
        args_schema=PaintLiveDrawArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "paint_generate_art",
        "PREFERRED tool for accurate, professional-level drawings (characters like Spider-Man/Batman, portraits, detailed illustrations, scenes, or browser references). Generates high-craft artwork using Gemini image generation — optionally attaching a REAL screenshot from Chrome/Brave/Paint/file/URL as reference — with automatic offline OpenCV fallback, and opens it directly in MS Paint.",
        paint_toolkit.generate_artwork,
        args_schema=PaintGenerateArtArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "paint_trace_reference",
        "Offline OpenCV studio tracer that captures an actual browser/screen/file image reference and converts it into crisp cel-shaded art, clean line art for coloring, pencil sketch, or watercolor and opens it in MS Paint.",
        paint_toolkit.trace_reference_to_art,
        args_schema=PaintTraceReferenceArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "paint_live_sketch_image",
        "Extracts accurate ordered vector contours from a generated or reference image (browser window, file, or screen) and sketches them stroke-by-stroke with the live mouse on the MS Paint canvas.",
        paint_toolkit.live_sketch_image,
        args_schema=PaintLiveSketchArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    def _summarize_browser_docx(url: str | None = None, instruction: str | None = None, open_after: bool = True) -> dict[str, Any]:
        from tools.web_digest import summarize_browser_to_docx

        return summarize_browser_to_docx(
            file_toolkit=file_toolkit,
            browser_toolkit=browser_toolkit,
            window_toolkit=window_toolkit,
            computer_toolkit=computer_toolkit,
            llm_client=llm_client,
            url=url,
            instruction=instruction,
            open_after=open_after,
            cdp_url=settings.chrome_cdp_url,
        )

    registry.register(
        "get_volume",
        "Reads the current Windows master output volume percentage (0-100%) and mute state.",
        system_toolkit.get_volume,
        risk_tier="SAFE_READ",
    )
    registry.register(
        "set_volume",
        "Sets Windows master output volume directly (0-100%) without opening Settings.",
        system_toolkit.set_volume,
        args_schema=LevelPercentArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "set_mute",
        "Mutes or unmutes Windows master audio output directly.",
        system_toolkit.set_mute,
        args_schema=MuteArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "get_brightness",
        "Reads the current Windows display brightness percentage (0-100%).",
        system_toolkit.get_brightness,
        risk_tier="SAFE_READ",
    )
    registry.register(
        "set_brightness",
        "Sets Windows laptop display brightness directly (0-100%) without opening Settings.",
        system_toolkit.set_brightness,
        args_schema=LevelPercentArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "copy_image_to_clipboard",
        "Copies a permitted image file (.png, .jpg, .jpeg, .bmp, .webp) onto the Windows clipboard as CF_DIB so Ctrl+V pastes it directly into WhatsApp Web, Discord, Gmail, or Paint.",
        lambda path: gui_toolkit.copy_image_to_clipboard(path, file_toolkit=file_toolkit),
        args_schema=FilePathOnlyArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "copy_file_to_clipboard",
        "Copies any permitted file onto the Windows clipboard as CF_HDROP so Ctrl+V pastes/attaches it into WhatsApp Web, Discord, Gmail, or Explorer.",
        lambda path: gui_toolkit.copy_file_to_clipboard(path, file_toolkit=file_toolkit),
        args_schema=FilePathOnlyArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "select_file_in_dialog",
        "Enters a permitted file path into an open Windows '#32770' Open/Attach File dialog and presses Enter to attach it reliably.",
        lambda file_path, timeout_seconds=6.0: gui_toolkit.select_file_in_dialog(
            file_path, file_toolkit=file_toolkit, timeout_seconds=timeout_seconds
        ),
        args_schema=SelectFileDialogArg,
        risk_tier="REVERSIBLE_WRITE",
        checks_paths=True,
    )
    registry.register(
        "summarize_browser_to_docx",
        "Detects the currently open browser tab/website (or given URL), extracts and summarizes key info, builds a styled Word document (.docx), and optionally opens it.",
        _summarize_browser_docx,
        args_schema=WebDigestDocxArg,
        risk_tier="REVERSIBLE_WRITE",
    )
    if browser_tab_toolkit is not None:
        registry.register(
            "list_browser_tabs",
            "Lists open tabs across Brave/Chrome/Edge directly via CDP (preferred) or Windows UIA without screenshots.",
            browser_tab_toolkit.list_tabs,
            args_schema=ListBrowserTabsArg,
            risk_tier="SAFE_READ",
        )
        registry.register(
            "switch_browser_tab",
            "Switches directly to an already-open browser tab matching title/URL query instead of opening a duplicate.",
            browser_tab_toolkit.switch_tab,
            args_schema=BrowserTabQueryArg,
            risk_tier="REVERSIBLE_WRITE",
        )
        registry.register(
            "close_browser_tab",
            "Closes exact matching browser tab(s) via CDP /json/close or UIA+Ctrl+W without closing the browser window.",
            browser_tab_toolkit.close_tab,
            args_schema=CloseBrowserTabArg,
            risk_tier="REVERSIBLE_WRITE",
        )
        registry.register(
            "cdp_click_text",
            "Clicks a visible webpage button/link by text/aria-label directly via CDP WebSocket (zero screenshots; asks permission on sensitive controls).",
            browser_tab_toolkit.cdp_click_text,
            args_schema=CdpClickTextArg,
            risk_tier="REVERSIBLE_WRITE",
        )

    registry.register(
        "analyze_disk_usage",
        "Fast read-only disk bloat analyzer returning total size, top folders, top extensions, and largest files inside a permitted directory.",
        file_toolkit.analyze_disk_usage,
        args_schema=DiskUsageArg,
        risk_tier="SAFE_READ",
        checks_paths=True,
    )
    registry.register(
        "find_duplicate_files",
        "Read-only duplicate finder using size grouping -> partial SHA-256 -> full SHA-256 confirmation to locate exact wasted space.",
        file_toolkit.find_duplicate_files,
        args_schema=DuplicateFilesArg,
        risk_tier="SAFE_READ",
        checks_paths=True,
    )
    if skill_store is not None:
        registry.register(
            "save_skill",
            "Saves a verified multi-step tool sequence as a reusable zero-LLM-token skill (supports {{param}} placeholders).",
            lambda name, steps, trigger_phrase="", description="": skill_store.save_skill(
                name=name, steps=steps, trigger_phrase=trigger_phrase, description=description
            ),
            args_schema=SaveSkillArg,
            risk_tier="REVERSIBLE_WRITE",
        )
        registry.register(
            "list_skills",
            "Lists saved crystallized skills/macros that Brady can replay instantly with zero LLM tokens.",
            lambda query=None: {"skills": skill_store.list_skills(query=query)},
            args_schema=ListSkillsArg,
            risk_tier="SAFE_READ",
        )
        registry.register(
            "delete_skill",
            "Deletes a saved crystallized skill by ID or name.",
            lambda identifier: skill_store.delete_skill(identifier),
            args_schema=DeleteSkillArg,
            risk_tier="REVERSIBLE_WRITE",
        )
    if recall_lite is not None:
        registry.register(
            "search_work_timeline",
            "Searches Brady Recall Lite (zero-video SQLite FTS5 timeline of non-sensitive apps, window titles, and recent Brady actions).",
            lambda query="", limit=20: {"events": recall_lite.search_timeline(query=query, limit=limit)},
            args_schema=RecallSearchArg,
            risk_tier="SAFE_READ",
        )
    if teaching_emitter is not None:
        registry.register(
            "show_teaching_steps",
            "Teaching Mode ('Show Me How'): draws numbered click-through callout circles and labels over the user's screen without hijacking input.",
            lambda steps, window_title="", duration_ms=12000: teaching_emitter(
                [s.model_dump(exclude_none=True) if hasattr(s, "model_dump") else dict(s) for s in steps],
                window_title=window_title,
                duration_ms=duration_ms,
            ),
            args_schema=TeachingStepsArg,
            risk_tier="REVERSIBLE_WRITE",
        )

    return registry


class BradyBrain:
    """High-level facade connecting Gemini, safety approvals, sessions, and hybrid memory."""

    def __init__(
        self,
        llm_client: Any | None = None,
        session_title: str | None = None,
        allowed_roots: Sequence[Path] | None = None,
        app_launcher: Any | None = None,
        power_runner: Any | None = None,
        browser_toolkit: BrowserToolkit | None = None,
        computer_toolkit: ComputerToolkit | None = None,
        live_browser: LiveBrowserSession | None = None,
        gui_toolkit: GuiToolkit | None = None,
        sensor_toolkit: SensorToolkit | None = None,
        window_toolkit: WindowToolkit | None = None,
        uia_toolkit: UiaToolkit | None = None,
        doc_toolkit: DocToolkit | None = None,
        paint_toolkit: PaintToolkit | None = None,
    ):
        self.llm = llm_client or HybridLLMClient(GeminiClient())
        self.file_toolkit = FileToolkit(allowed_roots or settings.allowed_file_roots)
        self.system_toolkit = SystemToolkit(
            self.file_toolkit,
            launcher=app_launcher,
            power_runner=power_runner,
        )
        self.browser_toolkit = browser_toolkit or BrowserToolkit()
        self.gui_toolkit = gui_toolkit or GuiToolkit()
        self.window_toolkit = window_toolkit or WindowToolkit()
        self.browser_tab_toolkit = BrowserTabToolkit(
            cdp_url=settings.chrome_cdp_url,
            window_toolkit=self.window_toolkit,
            gui_toolkit=self.gui_toolkit,
        )
        self.computer_toolkit = computer_toolkit or ComputerToolkit(
            self.file_toolkit, self.llm, gui_toolkit=self.gui_toolkit
        )
        self.doc_toolkit = doc_toolkit or DocToolkit(
            self.file_toolkit,
            vision_reader=lambda data, mime, prompt: self.computer_toolkit._analyze_image_bytes(
                data, mime, prompt
            ),
        )
        self.live_browser = live_browser or LiveBrowserSession(cdp_url=settings.chrome_cdp_url)
        self.sensor_toolkit = sensor_toolkit or SensorToolkit(
            self.file_toolkit, llm_client=self.llm
        )
        self.uia_toolkit = uia_toolkit or UiaToolkit(
            window_toolkit=self.window_toolkit,
            visual_clicker=lambda target: self.computer_toolkit.visual_click(target, verify=False),
        )
        if getattr(self.computer_toolkit, "uia_locator", None) is None:
            self.computer_toolkit.uia_locator = self.uia_toolkit.find_foreground_element
        if getattr(self.computer_toolkit, "uia_elements_getter", None) is None:
            self.computer_toolkit.uia_elements_getter = self.uia_toolkit.list_foreground_elements
        self.paint_toolkit = paint_toolkit or PaintToolkit(
            self.file_toolkit,
            window_toolkit=self.window_toolkit,
            gui_toolkit=self.gui_toolkit,
        )
        self.skill_store = SkillStore()
        self.recall_lite = RecallLite()
        self._overlay_notifier: Any | None = None
        self.registry = _build_default_registry(
            self.file_toolkit,
            self.system_toolkit,
            self.browser_toolkit,
            self.computer_toolkit,
            self.live_browser,
            self.gui_toolkit,
            self.sensor_toolkit,
            self.window_toolkit,
            self.uia_toolkit,
            self.doc_toolkit,
            self.paint_toolkit,
            browser_tab_toolkit=self.browser_tab_toolkit,
            llm_client=self.llm,
            skill_store=self.skill_store,
            recall_lite=self.recall_lite,
            teaching_emitter=lambda steps, window_title="", duration_ms=12000: emit_teaching_steps(
                steps,
                overlay_notifier=self._overlay_notifier,
                window_title=window_title,
                duration_ms=duration_ms,
            ),
        )
        prefs_path = get_runtime_prefs_path()
        state_path = prefs_path.with_name("task_state.json") if prefs_path is not None else None
        self.task_state = TaskStateLedger(max_failures=2, persist_path=state_path)
        self.executor = ToolExecutor(self.registry, task_state=self.task_state)
        self.registry.register(
            "run_skill",
            "Replays a saved crystallized skill step-by-step through ToolExecutor with zero LLM tokens (stops safely on error or approval).",
            lambda identifier, params=None: self.skill_store.run_skill(
                identifier, self.executor, params=params
            ),
            args_schema=RunSkillArg,
            risk_tier="REVERSIBLE_WRITE",
        )
        self.engine = AgentEngine(
            llm_client=self.llm,
            registry=self.registry,
            executor=self.executor,
        )
        self.input_guard = None
        if hasattr(self.paint_toolkit, "set_interrupt_check"):
            self.paint_toolkit.set_interrupt_check(self.engine.is_interrupted)
        if hasattr(self.gui_toolkit, "set_interrupt_check"):
            self.gui_toolkit.set_interrupt_check(self.engine.is_interrupted)
        self.context_builder = ContextBuilder()
        self.extractor = InteractionExtractor(self.llm)
        self.session_id = SessionRepository.create_session(title=session_title)
        self._pending_user_message: str | None = None

    def set_overlay_notifier(self, notifier: Any | None) -> None:
        self._overlay_notifier = notifier
        if hasattr(self.computer_toolkit, "overlay_notifier"):
            self.computer_toolkit.overlay_notifier = notifier

    def set_comfort_preset(self, preset: str) -> str:
        return self.executor.set_comfort_preset(preset)

    def attach_input_guard(self, guard: Any | None) -> None:
        self.input_guard = guard
        if guard is not None:
            self.executor.acting_hook = guard.set_agent_acting
        else:
            self.executor.acting_hook = None

    def get_startup_briefing(self) -> str:
        """Return a short proactive greeting including due reminders and prior context."""
        lines: list[str] = []
        now_iso = datetime.now(timezone.utc).isoformat()
        due_reminders = ReminderRepository.get_due_reminders(now_iso)
        for rem in due_reminders:
            if ReminderRepository.mark_triggered(rem["id"]):
                lines.append(f"Reminder due [#{rem['id']}]: {rem['title']} (at {rem['remind_at']})")

        projects = ProjectRepository.list_projects(status="active")[:2]
        tasks = TaskRepository.list_tasks(status="pending")[:3]
        summaries = SessionRepository.get_recent_summaries(limit=1)

        if projects:
            lines.append(
                "Active project(s): "
                + ", ".join(f"{p['name']} ({p.get('current_progress') or 'active'})" for p in projects)
            )
        if tasks:
            lines.append(
                "Pending task(s): "
                + ", ".join(f"[#{t['id']}] {t['title']}" for t in tasks)
            )
        if summaries:
            lines.append(f"Last session: {summaries[0]['summary']}")

        return "\n".join(lines)

    def chat(self, user_message: str, on_delta: Any | None = None) -> AgentTurnResult:
        if not isinstance(user_message, str) or not user_message.strip():
            raise ValueError("Message content cannot be empty.")
        clean_message = user_message.strip()
        if hasattr(self, "task_state") and self.task_state is not None:
            self.task_state.set_goal(clean_message)
        memory_summary = self.context_builder.build(clean_message)
        turn = self.engine.run_turn(clean_message, memory_summary=memory_summary, on_delta=on_delta)
        if turn.approval_request is not None:
            self._pending_user_message = clean_message
            return turn

        SessionRepository.append_message(self.session_id, "user", clean_message)
        SessionRepository.append_message(self.session_id, "model", turn.reply)
        if getattr(self, "recall_lite", None) is not None and turn.tool_events:
            try:
                fg_title = ""
                if hasattr(self.window_toolkit, "get_active_window_title"):
                    fg_title = str(self.window_toolkit.get_active_window_title() or "")
                tools_used = ", ".join(str(e.get("tool") or "") for e in turn.tool_events[:4] if isinstance(e, dict))
                self.recall_lite.record_event(
                    app_name=fg_title.split(" - ")[-1][:80] if " - " in fg_title else "",
                    window_title=fg_title,
                    action_summary=f"{clean_message[:120]} [{tools_used}]" if tools_used else clean_message[:140],
                )
            except Exception:
                pass
        return turn

    def chat_with_media(
        self,
        user_message: str,
        media_bytes: bytes,
        mime_type: str,
    ) -> AgentTurnResult:
        """Process a multimodal message carrying an image or audio clip cleanly."""
        if not isinstance(media_bytes, (bytes, bytearray)) or not media_bytes:
            raise ValueError("Media bytes cannot be empty.")
        if len(media_bytes) > 20 * 1024 * 1024:
            raise ValueError("Attached media exceeds 20 MB limit.")
        if not isinstance(mime_type, str) or not mime_type.strip():
            raise ValueError("mime_type is required.")

        clean_mime = mime_type.strip()
        prompt_text = (
            user_message.strip()
            if isinstance(user_message, str) and user_message.strip()
            else "Analyze the attached media."
        )
        memory_summary = self.context_builder.build(prompt_text)
        media_part = types.Part.from_bytes(data=bytes(media_bytes), mime_type=clean_mime)
        turn = self.engine.run_turn(
            prompt_text,
            memory_summary=memory_summary,
            extra_parts=[media_part],
        )
        stored_label = f"[{clean_mime} attached] {prompt_text}"
        if turn.approval_request is not None:
            self._pending_user_message = stored_label
            return turn

        SessionRepository.append_message(self.session_id, "user", stored_label)
        SessionRepository.append_message(self.session_id, "model", turn.reply)
        self.engine.conversation.prune_media_blobs()
        return turn

    def resolve_pending_tool(self, approved: bool) -> AgentTurnResult:
        """Approve or deny a paused Tier-2 tool call and finish the turn."""
        try:
            turn = self.engine.resolve_approval(approved=approved)
        except Exception:
            self._pending_user_message = None
            raise

        if turn.approval_request is None and self._pending_user_message is not None:
            SessionRepository.append_message(self.session_id, "user", self._pending_user_message)
            SessionRepository.append_message(self.session_id, "model", turn.reply)
            self._pending_user_message = None
            self.engine.conversation.prune_media_blobs()
        return turn

    def cancel_pending_tool(self, context_note: str | None = None) -> None:
        """Cancel a paused approval cleanly if user aborts or confirmation expires."""
        self._pending_user_message = None
        self.engine.cancel_pending_approval(context_note=context_note)

    def interrupt(self, reason: str = "Stopped by user. Ready for your next instruction.") -> None:
        """Interrupt any active turn/tool loop immediately and cancel any paused approval."""
        self._pending_user_message = None
        self.engine.request_interrupt(reason=reason)
        self.engine.cancel_pending_approval(context_note=reason)

    def end_session(self, use_llm: bool = True) -> str | None:
        """Summarize and persist the current session for future cross-session recall."""
        try:
            self.live_browser.close()
        except Exception:
            pass
        messages = SessionRepository.get_session_messages(self.session_id, limit=50, from_end=True)
        if not messages:
            return None

        transcript = "\n".join(f"{m['role']}: {m['content']}" for m in messages[-12:])
        summary = ""

        if use_llm:
            try:
                prompt = (
                    "Summarize what the user worked on and any decisions/next steps "
                    "in 1-2 concise sentences:\n\n" + transcript
                )
                resp = self.llm.generate(
                    contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                    system_instruction="Write a factual 1-2 sentence session summary.",
                )
                summary = (getattr(resp, "text", None) or "").strip()
            except Exception:
                summary = ""

        if not summary:
            user_msgs = [m["content"] for m in messages if m["role"] == "user"]
            summary = "User discussed: " + "; ".join(msg[:80] for msg in user_msgs[-3:])

        SessionRepository.upsert_session_summary(self.session_id, summary)
        return summary
