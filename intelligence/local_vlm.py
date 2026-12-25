import base64
import json
import re
import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from google.genai import types
import requests

from config.settings import settings

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post


_TOOL_KEYWORD_BOOSTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("time", "clock", "date", "today", "hour"), ("get_time",)),
    (("open", "launch", "start", "run", "app", "brave", "chrome", "edge", "firefox", "gmail", "youtube", "tab", "notepad", "calculator", "spotify", "vscode", "camera", "whatsapp"), ("open_url_in_browser", "open_application", "list_installed_apps", "focus_window")),
    (("window", "focus", "switch", "minimize", "maximize", "restore", "close", "tile", "snap", "side by side", "split"), ("list_open_windows", "focus_window", "window_action", "snap_window", "tile_windows")),
    (("menu", "button", "tab", "type", "ui", "control", "inspect"), ("inspect_app_ui", "ui_click", "ui_type", "ui_read_text", "navigate_menu_path")),
    (("screen", "see", "visible", "screenshot", "click", "tap", "right click", "left click", "double click", "visual", "look"), ("analyze_screen", "visual_click", "gui_click", "ui_click")),
    (("image", "picture", "photo", "selfie", "palm", "smile", "clap", "gesture", "cam"), ("capture_photo", "watch_and_capture", "analyze_image_file", "open_application")),
    (("file", "folder", "dir", "directory", "downloads", "sort", "organize", "rename", "undo"), ("list_permitted_directory", "read_permitted_file", "plan_organize_directory", "execute_organize_directory", "plan_smart_organize", "execute_smart_organize", "plan_batch_rename", "execute_batch_rename", "undo_last_file_action")),
    (("pdf", "doc", "docx", "word", "excel", "xlsx", "sheet", "column", "cell", "row", "slide", "pptx", "invoice", "report"), ("extract_document_text", "append_excel_rows", "write_excel_cells", "create_slide_table", "append_docx_notes")),
    (("clipboard", "copy", "paste", "draft", "rewrite", "message", "email", "reply"), ("read_clipboard", "write_clipboard", "read_focused_editor", "replace_focused_editor")),
    (("web", "search", "google", "internet", "url", "website", "browse", "page", "link", "tab", "gmail", "youtube", "brave"), ("open_url_in_browser", "search_web", "fetch_webpage", "browser_navigate", "browser_read_page", "browser_click", "browser_type", "browser_fill_form_batch")),
    (("memory", "remember", "preference", "fact", "know about me", "forget"), ("search_memories", "save_user_memory")),
    (("task", "todo", "to-do", "project", "work", "pending"), ("list_projects_and_tasks", "manage_task")),
    (("remind", "reminder", "alarm", "schedule"), ("manage_reminder",)),
    (("system", "disk", "os", "python", "git", "branch", "status", "repo"), ("get_system_info", "inspect_project_status")),
    (("shutdown", "shut down", "restart", "reboot", "lock", "sleep", "power", "cancel"), ("assistant_control", "power_action", "cancel_pending_shutdown")),
    (("stop", "mute", "quiet", "pause", "standby"), ("assistant_control",)),
    (("volume", "louder", "quieter", "music", "track", "song", "hotkey", "press", "scroll", "brightness", "mute"), ("set_volume", "get_volume", "set_mute", "set_brightness", "get_brightness", "gui_hotkey", "gui_scroll")),
    (("copy", "paste", "attach", "upload", "dialog", "whatsapp", "discord"), ("copy_image_to_clipboard", "copy_file_to_clipboard", "select_file_in_dialog", "gui_hotkey", "visual_click")),
    (("paint", "draw", "sketch", "illustrate", "picture", "figure", "color", "colour", "artwork", "canvas", "mspaint", "mask", "portrait"), ("paint_generate_art", "paint_trace_reference", "paint_live_sketch_image", "paint_open", "paint_draw_preset", "paint_draw_scene", "paint_live_draw")),
)

_COMPILED_BOOSTS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = tuple(
    (re.compile(r"\b(?:" + "|".join(re.escape(t) for t in triggers) + r")\b", re.IGNORECASE), names)
    for triggers, names in _TOOL_KEYWORD_BOOSTS
)

_PURE_CHAT_RE = re.compile(
    r"^(?:hi|hello|hey|hey brady|yo|good morning|good afternoon|good evening|how are you|what's up|whats up|thanks|thank you|ok|okay|cool|nice|great|bye|goodbye)[!.?, ]*$",
    re.IGNORECASE,
)


def _select_relevant_tools(
    openai_tools: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    max_tools: int = 8,
) -> list[dict[str, Any]]:
    """Trim 60+ schemas down to top relevant tools so small local CPUs prefill in <1s instead of 25s."""
    if len(openai_tools) <= max_tools:
        return openai_tools

    # Collect latest user message text + any tool names already active in conversation history
    last_user_text = ""
    active_tool_names: set[str] = set()
    for msg in messages:
        for tc in msg.get("tool_calls") or []:
            fn_name = ((tc.get("function") or {}).get("name") or "").strip()
            if fn_name:
                active_tool_names.add(fn_name)
        if msg.get("role") == "tool" and msg.get("tool_name"):
            active_tool_names.add(str(msg["tool_name"]))
        if msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                last_user_text = content
            elif isinstance(content, list):
                last_user_text = " ".join(
                    str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text"
                )

    clean_user = (last_user_text or "").strip()
    if not active_tool_names and _PURE_CHAT_RE.match(clean_user):
        return []

    lowered = clean_user.lower()
    user_tokens = {tok for tok in re.findall(r"[a-z0-9]+", lowered) if len(tok) >= 3}
    boosted: set[str] = set(active_tool_names)
    for pattern, tool_names in _COMPILED_BOOSTS:
        if pattern.search(clean_user):
            boosted.update(tool_names)

    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, tool in enumerate(openai_tools):
        fn = tool.get("function") or {}
        name = str(fn.get("name") or "")
        desc = str(fn.get("description") or "").lower()
        score = 0
        if name in active_tool_names:
            score += 50
        if name in boosted:
            score += 20
        name_tokens = set(re.findall(r"[a-z0-9]+", name.lower()))
        score += len(user_tokens & name_tokens) * 5
        desc_tokens = set(re.findall(r"[a-z0-9]+", desc))
        score += len(user_tokens & desc_tokens)
        if name in {"get_time", "open_application", "assistant_control", "list_open_windows"}:
            score += 1
        scored.append((score, -idx, tool))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    chosen = [t for sc, _, t in scored[:max_tools] if sc > 0]
    if not chosen:
        return [t for _, _, t in scored[: min(4, len(scored))]]
    return chosen


def _model_matches(installed: list[str], target: str) -> bool:
    clean_t = (target or "").strip().lower()
    if not clean_t:
        return False
    return any(
        (m.lower() == clean_t or m.lower().startswith(f"{clean_t}-"))
        if ":" in clean_t
        else (m.lower() == clean_t or m.lower().split(":", 1)[0] == clean_t)
        for m in installed
    )


class LocalVLMClient:
    """
    Client for local multimodal & fast instruct LLMs (Qwen2.5-1.5B, Qwen3-VL-2B, Qwen2.5-VL-3B, Gemma 3 4B)
    over Ollama (/api/chat) OR OpenAI-compatible servers (llama.cpp Vulkan / OpenVINO /v1/chat/completions).
    """

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        chat_model: str | None = None,
        timeout_seconds: float = 90.0,
        probe_cache_ttl: float = 15.0,
    ):
        raw_url = (base_url if base_url is not None else settings.local_llm_url).strip().rstrip("/")
        self.base_url = raw_url or "http://127.0.0.1:11434"
        self.model = (model if model is not None else settings.local_vlm_model).strip() or "qwen3-vl:2b"
        raw_chat = settings.local_chat_model if chat_model is None else chat_model
        self.chat_model = (raw_chat or "").strip()
        self.timeout_seconds = float(timeout_seconds)
        self.probe_cache_ttl = float(probe_cache_ttl)
        self.keep_alive = "15m"
        self._probe_cache: tuple[float, dict[str, Any]] | None = None
        self._probe_lock = threading.Lock()
        self._http_tls = threading.local()
        self.last_used_model: str = self.model

    def _get_session(self) -> requests.Session:
        sess = getattr(self._http_tls, "session", None)
        if sess is None:
            sess = requests.Session()
            self._http_tls.session = sess
        return sess

    def _http_get(self, url: str, **kwargs):
        if requests.get is not _ORIG_REQUESTS_GET:
            return requests.get(url, **kwargs)
        return self._get_session().get(url, **kwargs)

    def _http_post(self, url: str, **kwargs):
        if requests.post is not _ORIG_REQUESTS_POST:
            return requests.post(url, **kwargs)
        return self._get_session().post(url, **kwargs)

    def warmup(self, model: str | None = None, timeout: float = 20.0) -> bool:
        """Send an empty Ollama generate request to pre-load the model into RAM/VRAM."""
        if self._is_openai_style():
            return False
        probe = self.is_available(timeout=2.0, use_cache=True)
        if not probe.get("available"):
            return False
        target = (model or probe.get("chat_model") or self.model).strip()
        if not target:
            return False
        try:
            resp = self._http_post(
                f"{self.base_url}/api/generate",
                json={"model": target, "prompt": "", "stream": False, "keep_alive": self.keep_alive},
                timeout=(3.0, timeout),
            )
            return resp.status_code == 200
        except Exception:
            return False

    def _is_openai_style(self) -> bool:
        return self.base_url.endswith("/v1") or ":8080" in self.base_url

    def invalidate_probe_cache(self) -> None:
        with self._probe_lock:
            self._probe_cache = None

    def is_available(self, timeout: float = 2.5, use_cache: bool = True) -> dict[str, Any]:
        """Fast TTL-cached health probe against local Ollama or OpenAI-compatible endpoint."""
        now = time.monotonic()
        with self._probe_lock:
            if (
                use_cache
                and self._probe_cache is not None
                and (now - self._probe_cache[0]) < self.probe_cache_ttl
                and self._probe_cache[1].get("model") == self.model
                and self._probe_cache[1].get("base_url") == self.base_url
                and self._probe_cache[1].get("req_chat_model") == self.chat_model
            ):
                return dict(self._probe_cache[1])

        parsed = urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"}:
            res = {
                "available": False,
                "server_online": False,
                "model_installed": False,
                "chat_model_installed": False,
                "backend": "none",
                "model": self.model,
                "chat_model": self.chat_model or self.model,
                "models": [],
            }
            with self._probe_lock:
                self._probe_cache = (now, res)
            return dict(res)
        try:
            if not self._is_openai_style():
                resp = self._http_get(f"{self.base_url}/api/tags", timeout=timeout)
                if resp.status_code == 200:
                    data = resp.json()
                    models = [str(m.get("name", "")) for m in data.get("models", []) if m.get("name")]
                    model_installed = _model_matches(models, self.model)
                    preferred_chat = self.chat_model or (
                        "qwen2.5:1.5b" if _model_matches(models, "qwen2.5:1.5b") else self.model
                    )
                    chat_installed = _model_matches(models, preferred_chat)
                    res = {
                        "available": bool(models) and (model_installed or chat_installed),
                        "server_online": True,
                        "model_installed": model_installed,
                        "chat_model_installed": chat_installed,
                        "backend": "ollama",
                        "model": self.model,
                        "base_url": self.base_url,
                        "req_chat_model": self.chat_model,
                        "chat_model": preferred_chat if chat_installed else self.model,
                        "models": models,
                    }
                    with self._probe_lock:
                        self._probe_cache = (now, res)
                    return dict(res)
            v1_base = self.base_url if self.base_url.endswith("/v1") else f"{self.base_url}/v1"
            resp = self._http_get(f"{v1_base}/models", timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                models = [str(m.get("id", "")) for m in data.get("data", []) if m.get("id")]
                res = {
                    "available": bool(models),
                    "server_online": True,
                    "model_installed": bool(models),
                    "chat_model_installed": bool(models),
                    "backend": "openai_compat",
                    "model": self.model,
                    "chat_model": self.chat_model or self.model,
                    "models": models,
                }
                with self._probe_lock:
                    self._probe_cache = (now, res)
                return dict(res)
        except Exception:
            pass
        res = {
            "available": False,
            "server_online": False,
            "model_installed": False,
            "chat_model_installed": False,
            "backend": "offline",
            "model": self.model,
            "base_url": self.base_url,
            "req_chat_model": self.chat_model,
            "chat_model": self.chat_model or self.model,
            "models": [],
        }
        with self._probe_lock:
            self._probe_cache = (now, res)
        return dict(res)

    @staticmethod
    def _schema_to_json(schema: Any) -> dict[str, Any]:
        if schema is None:
            return {"type": "object", "properties": {}}
        if isinstance(schema, dict):
            return schema
        out: dict[str, Any] = {}
        t = getattr(schema, "type", None)
        if t is not None:
            t_str = str(t.value if hasattr(t, "value") else t).lower()
            out["type"] = t_str
        desc = getattr(schema, "description", None)
        if desc:
            out["description"] = str(desc)
        props = getattr(schema, "properties", None)
        if isinstance(props, dict):
            out["properties"] = {k: LocalVLMClient._schema_to_json(v) for k, v in props.items()}
        req = getattr(schema, "required", None)
        if req:
            out["required"] = list(req)
        items = getattr(schema, "items", None)
        if items is not None:
            out["items"] = LocalVLMClient._schema_to_json(items)
        enum_vals = getattr(schema, "enum", None)
        if enum_vals:
            out["enum"] = list(enum_vals)
        return out or {"type": "object"}

    @staticmethod
    def _tools_to_openai(tools: list[types.Tool] | None) -> list[dict[str, Any]]:
        if not tools:
            return []
        converted: list[dict[str, Any]] = []
        for tool in tools:
            decls = getattr(tool, "function_declarations", None) or []
            for decl in decls:
                schema_obj = getattr(decl, "parameters_json_schema", None) or getattr(decl, "parameters", None)
                converted.append({
                    "type": "function",
                    "function": {
                        "name": decl.name,
                        "description": getattr(decl, "description", "") or "",
                        "parameters": LocalVLMClient._schema_to_json(schema_obj),
                    },
                })
        return converted

    @staticmethod
    def _contents_to_messages(
        contents: list[types.Content] | str,
        system_instruction: str = "",
        openai_format: bool = False,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if system_instruction and system_instruction.strip():
            messages.append({"role": "system", "content": system_instruction.strip()})

        if isinstance(contents, str):
            messages.append({"role": "user", "content": contents})
            return messages

        for item in contents:
            role_raw = getattr(item, "role", "user") or "user"
            role = "assistant" if role_raw == "model" else "user"
            parts = getattr(item, "parts", None) or []
            text_chunks: list[str] = []
            images_b64: list[tuple[str, str]] = []
            fn_calls_out: list[dict[str, Any]] = []
            tool_resp_msgs: list[dict[str, Any]] = []

            for part in parts:
                txt = getattr(part, "text", None)
                if txt:
                    text_chunks.append(txt)
                inline = getattr(part, "inline_data", None)
                if inline is not None and getattr(inline, "data", None):
                    mime = getattr(inline, "mime_type", None) or "image/png"
                    if mime.startswith("image/"):
                        img_bytes = bytes(inline.data)
                        if not openai_format:
                            # Downscale oversized screenshots for faster local CPU/iGPU prefill
                            try:
                                from io import BytesIO
                                from PIL import Image

                                with Image.open(BytesIO(img_bytes)) as im:
                                    if im.width > 768:
                                        im = im.convert("RGB")
                                        ratio = 768.0 / float(im.width)
                                        im = im.resize(
                                            (768, max(1, int(im.height * ratio))),
                                            Image.Resampling.LANCZOS,
                                        )
                                        out = BytesIO()
                                        im.save(out, format="JPEG", quality=82)
                                        img_bytes = out.getvalue()
                                        mime = "image/jpeg"
                            except Exception:
                                pass
                        b64 = base64.b64encode(img_bytes).decode("ascii")
                        images_b64.append((mime, b64))
                fn_call = getattr(part, "function_call", None)
                if fn_call is not None and getattr(fn_call, "name", None):
                    fc_args = dict(getattr(fn_call, "args", None) or {})
                    if openai_format:
                        fn_calls_out.append({
                            "id": getattr(fn_call, "id", None) or f"call_{len(fn_calls_out)}",
                            "type": "function",
                            "function": {
                                "name": str(fn_call.name),
                                "arguments": json.dumps(fc_args),
                            },
                        })
                    else:
                        fn_calls_out.append({
                            "function": {
                                "name": str(fn_call.name),
                                "arguments": fc_args,
                            },
                        })
                fn_resp = getattr(part, "function_response", None)
                if fn_resp is not None:
                    tr_msg: dict[str, Any] = {
                        "role": "tool",
                        "content": json.dumps(getattr(fn_resp, "response", {}) or {}),
                    }
                    fn_name = getattr(fn_resp, "name", None)
                    if fn_name:
                        tr_msg["tool_name" if not openai_format else "name"] = str(fn_name)
                    tool_resp_msgs.append(tr_msg)

            if tool_resp_msgs:
                messages.extend(tool_resp_msgs)
                continue

            if openai_format and images_b64:
                content_parts: list[dict[str, Any]] = []
                if text_chunks:
                    content_parts.append({"type": "text", "text": "\n".join(text_chunks)})
                for mime, b64 in images_b64:
                    content_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                msg: dict[str, Any] = {"role": role, "content": content_parts}
                if fn_calls_out:
                    msg["tool_calls"] = fn_calls_out
                messages.append(msg)
            else:
                msg = {"role": role, "content": "\n".join(text_chunks) or ""}
                if images_b64:
                    msg["images"] = [b64 for _, b64 in images_b64]
                if fn_calls_out:
                    msg["tool_calls"] = fn_calls_out
                messages.append(msg)
        return messages

    @staticmethod
    def _wrap_response(text: str, raw_tool_calls: list[dict[str, Any]] | None = None):
        parsed_calls = []
        model_parts: list[types.Part] = []
        if text:
            model_parts.append(types.Part.from_text(text=text))
        for idx, tc in enumerate(raw_tool_calls or []):
            fn = tc.get("function", {}) if isinstance(tc, dict) else {}
            name = str(fn.get("name", "")).strip()
            raw_args = fn.get("arguments", {})
            if isinstance(raw_args, str):
                try:
                    loaded = json.loads(raw_args)
                    if not isinstance(loaded, dict):
                        continue
                    args = loaded
                except json.JSONDecodeError:
                    # Never silently execute a tool with empty {} args on malformed JSON!
                    continue
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}
            if name:
                parsed_calls.append(SimpleNamespace(id=tc.get("id") or f"local_tc_{idx}", name=name, args=args))
                model_parts.append(types.Part.from_function_call(name=name, args=args))

        return SimpleNamespace(
            text=text,
            function_calls=parsed_calls,
            candidates=[
                SimpleNamespace(
                    content=types.Content(
                        role="model",
                        parts=model_parts or [types.Part.from_text(text=text or "")],
                    )
                )
            ],
        )

    @staticmethod
    def _messages_have_images(messages: list[dict[str, Any]]) -> bool:
        for m in messages:
            if m.get("images"):
                return True
            content = m.get("content")
            if isinstance(content, list) and any(
                isinstance(p, dict) and p.get("type") == "image_url" for p in content
            ):
                return True
        return False

    def _select_model_for_messages(self, has_images: bool, requested: str | None) -> str:
        if requested and requested.strip():
            return requested.strip()
        if has_images:
            return self.model
        if self.chat_model:
            return self.chat_model
        # Prefer cached fast non-thinking local chat model (qwen2.5:1.5b) automatically when present
        if not self._is_openai_style():
            probe = self.is_available()
            cand = str(probe.get("chat_model") or "").strip()
            if cand and probe.get("chat_model_installed"):
                return cand
        return self.model

    def generate(
        self,
        contents: list[types.Content] | str,
        system_instruction: str = "",
        tools: list[types.Tool] | None = None,
        model: str | None = None,
    ):
        openai_tools = self._tools_to_openai(tools)
        is_oai = self._is_openai_style()
        messages = self._contents_to_messages(contents, system_instruction, openai_format=is_oai)
        has_images = self._messages_have_images(messages)
        target_model = self._select_model_for_messages(has_images, model)
        filtered_tools = _select_relevant_tools(openai_tools, messages, max_tools=8) if openai_tools else []
        self.last_used_model = target_model

        if is_oai:
            v1_base = self.base_url if self.base_url.endswith("/v1") else f"{self.base_url}/v1"
            payload: dict[str, Any] = {
                "model": target_model,
                "messages": messages,
                "temperature": 0.1,
            }
            if filtered_tools:
                payload["tools"] = filtered_tools
            resp = self._http_post(
                f"{v1_base}/chat/completions",
                json=payload,
                timeout=(5.0, self.timeout_seconds),
            )
            resp.raise_for_status()
            data = resp.json()
            msg = ((data.get("choices") or [{}])[0]).get("message") or {}
            return self._wrap_response(str(msg.get("content") or ""), msg.get("tool_calls"))

        # Keep local prompts compact on CPU while preserving any verified user memory snippet
        compact_messages = list(messages)
        if not has_images and compact_messages and compact_messages[0].get("role") == "system":
            sys_txt = str(compact_messages[0].get("content") or "")
            if len(sys_txt) > 1200:
                memory_snippet = ""
                marker = "Known context about the user"
                if marker in sys_txt:
                    tail = sys_txt.split(marker, 1)[1].strip()
                    memory_snippet = "\n\nKnown context:\n" + tail[:500]
                compact_messages[0] = {
                    "role": "system",
                    "content": (
                        "You are Brady, a concise helpful local Windows AI assistant. "
                        "Use the provided tools accurately when needed. Never fabricate tool results or expose secrets. "
                        "To open websites or tabs (e.g. Gmail, YouTube, GitHub in Brave/Chrome/Edge/Firefox), call "
                        "open_url_in_browser(url='gmail', browser='brave') directly—never ask the user for well-known URLs "
                        "and never pass url= to open_application. "
                        "Never call power_action to stop Brady itself—use assistant_control instead."
                        + memory_snippet
                    ),
                }

        payload = {
            "model": target_model,
            "messages": compact_messages,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "num_ctx": 4096 if has_images else 2048,
                "temperature": 0.1,
                "num_predict": 256 if has_images else 384,
            },
        }
        if "qwen3" in target_model.lower() and not has_images:
            payload["think"] = False
        if filtered_tools:
            payload["tools"] = filtered_tools
        resp = self._http_post(
            f"{self.base_url}/api/chat",
            json=payload,
            timeout=(5.0, self.timeout_seconds),
        )
        if resp.status_code in {400, 404}:
            # Recover automatically when a non-vision model was handed an image (400) or a stale tag wasn't installed (404).
            probe = self.is_available(use_cache=False)
            installed = [str(m) for m in (probe.get("models") or [])]
            alt_model: str | None = None
            if has_images:
                for cand in installed:
                    low = cand.lower()
                    if any(tok in low for tok in ("vl", "vision", "gemma3", "llava")) and cand != target_model:
                        alt_model = cand
                        break
            else:
                for cand in installed:
                    if cand != target_model:
                        alt_model = cand
                        break
            if alt_model:
                payload["model"] = alt_model
                if "qwen3" in alt_model.lower() and not has_images:
                    payload["think"] = False
                else:
                    payload.pop("think", None)
                self.last_used_model = alt_model
                resp = self._http_post(
                    f"{self.base_url}/api/chat",
                    json=payload,
                    timeout=(5.0, self.timeout_seconds),
                )
        resp.raise_for_status()
        data = resp.json()
        msg = data.get("message") or {}
        content = str(msg.get("content") or "").strip()
        tool_calls = msg.get("tool_calls")
        if not content and not tool_calls and msg.get("thinking"):
            content = str(msg.get("thinking")).strip()
        return self._wrap_response(content, tool_calls)

    def generate_stream(
        self,
        contents: list[types.Content] | str,
        system_instruction: str = "",
        tools: list[types.Tool] | None = None,
        model: str | None = None,
    ):
        """Yield streamed response chunks from Ollama /api/chat (falls back cleanly to single chunk on OpenAI compat)."""
        is_oai = self._is_openai_style()
        openai_tools = self._tools_to_openai(tools)
        messages = self._contents_to_messages(contents, system_instruction, openai_format=is_oai)
        has_images = self._messages_have_images(messages)
        target_model = self._select_model_for_messages(has_images, model)
        filtered_tools = _select_relevant_tools(openai_tools, messages, max_tools=8) if openai_tools else []
        self.last_used_model = target_model

        if is_oai or filtered_tools:
            yield self.generate(contents, system_instruction=system_instruction, tools=tools, model=model)
            return

        payload = {
            "model": target_model,
            "messages": messages,
            "stream": True,
            "keep_alive": self.keep_alive,
            "options": {"num_ctx": 4096 if has_images else 2048, "temperature": 0.1, "num_predict": 384},
        }
        if "qwen3" in target_model.lower() and not has_images:
            payload["think"] = False
        resp = self._http_post(
            f"{self.base_url}/api/chat",
            json=payload,
            stream=True,
            timeout=(5.0, self.timeout_seconds),
        )
        resp.raise_for_status()
        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line:
                continue
            try:
                data = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            msg = data.get("message") or {}
            delta = str(msg.get("content") or "")
            if delta:
                yield SimpleNamespace(text=delta, function_calls=[])
            if data.get("done"):
                break


class HybridLLMClient:
    """
    3-Tier Hybrid LLM Router:
    - 'cloud': Always uses Cloud Gemini (never calls local Ollama).
    - 'local': Always uses local Ollama / OpenVINO / llama.cpp Vulkan (100% offline, never calls cloud).
    - 'hybrid': Cloud primary for multi-step planning with automatic local failover,
      plus optional local VLM routing for screenshots (`prefer_local_vision=True`).
    """

    def __init__(
        self,
        cloud_client: Any,
        local_client: LocalVLMClient | None = None,
        mode: str | None = None,
        prefer_local_vision: bool = False,
    ):
        self.cloud = cloud_client
        self.local = local_client or LocalVLMClient()
        self.mode = self._normalize_mode(mode or settings.brain_mode)
        self.prefer_local_vision = bool(prefer_local_vision)
        self.last_route: str = self.mode
        self.last_model: str = str(getattr(self.cloud, "model", settings.default_model))

    @staticmethod
    def _normalize_mode(mode: str) -> str:
        clean = (mode or "hybrid").strip().lower()
        return clean if clean in {"cloud", "hybrid", "local"} else "hybrid"

    def set_mode(self, mode: str) -> str:
        self.mode = self._normalize_mode(mode)
        return self.mode

    def status(self) -> dict[str, Any]:
        probe = self.local.is_available()
        return {
            "brain_mode": self.mode,
            "prefer_local_vision": self.prefer_local_vision,
            "cloud_model": getattr(self.cloud, "model", settings.default_model),
            "cloud_fallback_models": list(getattr(self.cloud, "fallback_models", ())),
            "last_route": self.last_route,
            "last_model": self.last_model,
            "local_url": self.local.base_url,
            "local_vlm_model": self.local.model,
            "local_chat_model": probe.get("chat_model") or self.local.chat_model or self.local.model,
            "local_server": probe,
        }

    def generate(
        self,
        contents: list[types.Content],
        system_instruction: str = "",
        tools: list[types.Tool] | None = None,
        model: str | None = None,
        allow_local_fallback: bool = True,
    ):
        if self.mode == "local":
            res = self.local.generate(contents, system_instruction=system_instruction, tools=tools, model=model)
            self.last_route = "local"
            self.last_model = str(getattr(self.local, "last_used_model", self.local.model))
            return res
        if self.mode == "cloud":
            res = self.cloud.generate(contents, system_instruction=system_instruction, tools=tools, model=model)
            self.last_route = "cloud"
            self.last_model = str(getattr(self.cloud, "last_used_model", getattr(self.cloud, "model", "")))
            return res

        # Hybrid: prefer cloud when configured; transparently fall back to local if offline/unconfigured
        try:
            res = self.cloud.generate(contents, system_instruction=system_instruction, tools=tools, model=model)
            self.last_route = "hybrid_cloud"
            self.last_model = str(getattr(self.cloud, "last_used_model", getattr(self.cloud, "model", "")))
            return res
        except Exception:
            if allow_local_fallback and self.local.is_available().get("available"):
                res = self.local.generate(contents, system_instruction=system_instruction, tools=tools)
                self.last_route = "hybrid_local_fallback"
                self.last_model = str(getattr(self.local, "last_used_model", self.local.model))
                return res
            raise

    def generate_stream(
        self,
        contents: list[types.Content],
        system_instruction: str = "",
        tools: list[types.Tool] | None = None,
        model: str | None = None,
    ):
        """Stream partial response chunks from active brain route (local, cloud, or hybrid with fallback)."""
        if self.mode == "local":
            self.last_route = "local"
            yield from self.local.generate_stream(contents, system_instruction=system_instruction, tools=tools, model=model)
            self.last_model = str(getattr(self.local, "last_used_model", self.local.model))
            return
        stream_fn = getattr(self.cloud, "generate_stream", None)
        if not callable(stream_fn):
            yield self.generate(contents, system_instruction=system_instruction, tools=tools, model=model)
            return
        try:
            self.last_route = "cloud" if self.mode == "cloud" else "hybrid_cloud"
            emitted_any = False
            for chunk in stream_fn(contents, system_instruction=system_instruction, tools=tools, model=model):
                emitted_any = True
                yield chunk
            self.last_model = str(getattr(self.cloud, "last_used_model", getattr(self.cloud, "model", "")))
        except Exception:
            if not emitted_any and self.mode == "hybrid" and self.local.is_available().get("available"):
                self.last_route = "hybrid_local_fallback"
                yield from self.local.generate_stream(contents, system_instruction=system_instruction, tools=tools)
                self.last_model = str(getattr(self.local, "last_used_model", self.local.model))
                return
            raise

    def vision_generate(
        self,
        contents: list[types.Content],
        system_instruction: str = "",
        tools: list[types.Tool] | None = None,
        model: str | None = None,
    ):
        if self.mode == "local" or (self.mode == "hybrid" and self.prefer_local_vision and self.local.is_available().get("available")):
            try:
                res = self.local.generate(contents, system_instruction=system_instruction, tools=tools)
                self.last_route = "local_vision"
                self.last_model = str(getattr(self.local, "last_used_model", self.local.model))
                return res
            except Exception:
                if self.mode == "local":
                    raise
        # Never silently fall back to 90-120s CPU qwen3-vl:2b during interactive cloud clicks/vision!
        return self.generate(
            contents,
            system_instruction=system_instruction,
            tools=tools,
            model=model,
            allow_local_fallback=False,
        )

    def generate_json(
        self,
        prompt: str,
        response_schema: type,
        system_instruction: str = "",
        model: str | None = None,
    ) -> str:
        if self.mode == "local":
            resp = self.local.generate(prompt, system_instruction=f"{system_instruction}\nReturn valid JSON only.")
            self.last_route = "local"
            self.last_model = str(getattr(self.local, "last_used_model", self.local.model))
            return str(getattr(resp, "text", None) or "{}")
        res = self.cloud.generate_json(prompt, response_schema=response_schema, system_instruction=system_instruction, model=model)
        self.last_route = "cloud" if self.mode == "cloud" else "hybrid_cloud"
        self.last_model = str(getattr(self.cloud, "last_used_model", getattr(self.cloud, "model", "")))
        return res
