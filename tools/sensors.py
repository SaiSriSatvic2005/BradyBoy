from io import BytesIO
import math
from pathlib import Path
from statistics import median
import struct
import sys
import time
from typing import Any, Callable
import wave

from core.safety import AuditLogger
from tools.file_tools import FileToolkit


ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}
ALLOWED_TRIGGERS = {"immediate", "clap", "smile", "palm", "two_palms", "gesture"}


def detect_clap_in_wav(
    audio_bytes: bytes,
    threshold_ratio: float = 4.0,
    min_peak_amplitude: float = 0.25,
) -> dict[str, Any]:
    """
    Detect a sharp percussive clap transient in 16-bit PCM WAV audio.
    Steady continuous tones yield ratio ~= 1.0 and do NOT false-trigger.
    """
    if not isinstance(audio_bytes, (bytes, bytearray)) or not audio_bytes:
        raise ValueError("Audio bytes cannot be empty.")

    try:
        with wave.open(BytesIO(bytes(audio_bytes)), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            sample_rate = wf.getframerate()
            raw_frames = wf.readframes(wf.getnframes())
    except wave.Error as error:
        raise ValueError(f"Invalid WAV audio: {error}") from error

    if channels <= 0 or sampwidth != 2 or not raw_frames or sample_rate <= 0:
        raise ValueError("Clap detector requires non-empty 16-bit PCM WAV audio.")

    total_ints = len(raw_frames) // 2
    pcm = struct.unpack(f"<{total_ints}h", raw_frames[: total_ints * 2])
    mono = [
        sum(pcm[i : i + channels]) / (channels * 32768.0)
        for i in range(0, len(pcm), channels)
    ]
    if not mono:
        raise ValueError("Audio contains no samples.")

    chunk_size = max(64, int(sample_rate * 0.02))  # 20 ms chunks
    chunk_rms: list[float] = []
    for i in range(0, len(mono), chunk_size):
        chunk = mono[i : i + chunk_size]
        if len(chunk) < chunk_size // 2:
            continue
        rms = math.sqrt(sum(s * s for s in chunk) / len(chunk))
        chunk_rms.append(rms)

    if not chunk_rms:
        chunk_rms = [math.sqrt(sum(s * s for s in mono) / len(mono))]

    max_abs = max(abs(s) for s in mono)
    peak_rms = max(chunk_rms)
    baseline_rms = max(median(chunk_rms), 1e-4)
    ratio = peak_rms / baseline_rms

    detected = bool(max_abs >= min_peak_amplitude and ratio >= threshold_ratio)
    return {
        "clap_detected": detected,
        "peak_amplitude": round(max_abs, 4),
        "peak_rms": round(peak_rms, 4),
        "baseline_rms": round(baseline_rms, 4),
        "spike_ratio": round(ratio, 2),
    }


def detect_smile_cv2(image_bytes: bytes) -> bool:
    """Detect a face + smile inside image bytes using optional OpenCV Haar cascades."""
    if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
        raise ValueError("Image bytes cannot be empty.")
    try:
        import cv2
        import numpy as np
    except ImportError as error:
        raise RuntimeError(
            "OpenCV (opencv-python) and numpy are required for live webcam smile detection."
        ) from error

    arr = np.frombuffer(bytes(image_bytes), dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if frame is None:
        raise ValueError("Could not decode image frame bytes.")

    if not hasattr(cv2, "CascadeClassifier"):
        raise RuntimeError(
            f"OpenCV {getattr(cv2, '__version__', 'unknown')} does not provide CascadeClassifier; "
            "use Vision LLM smile detection fallback."
        )

    face_cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    smile_cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_smile.xml")

    faces = face_cascade.detectMultiScale(frame, scaleFactor=1.3, minNeighbors=5)
    for (x, y, w, h) in faces:
        roi = frame[y : y + h, x : x + w]
        smiles = smile_cascade.detectMultiScale(roi, scaleFactor=1.7, minNeighbors=20)
        if len(smiles) > 0:
            return True
    return False


def detect_palms_cv2(image_bytes: bytes, min_palms: int = 2) -> bool:
    """Offline OpenCV fallback detecting open raised palms via YCrCb skin segmentation and hull defects."""
    if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
        raise ValueError("Image bytes cannot be empty.")
    try:
        import cv2
        import numpy as np
    except ImportError as error:
        raise RuntimeError(
            "OpenCV (opencv-python) and numpy are required for offline palm detection."
        ) from error

    arr = np.frombuffer(bytes(image_bytes), dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError("Could not decode image frame bytes.")

    ycrcb = cv2.cvtColor(bgr, cv2.COLOR_BGR2YCrCb)
    mask = cv2.inRange(ycrcb, np.array([0, 133, 77], dtype=np.uint8), np.array([255, 173, 127], dtype=np.uint8))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel, iterations=1)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_area = max(1500.0, (bgr.shape[0] * bgr.shape[1]) * 0.015)
    palm_hits = 0
    for cnt in contours:
        if cv2.contourArea(cnt) < min_area:
            continue
        hull_idx = cv2.convexHull(cnt, returnPoints=False)
        if hull_idx is None or len(hull_idx) < 4:
            continue
        defects = cv2.convexityDefects(cnt, hull_idx)
        if defects is None:
            continue
        finger_gaps = 0
        for i in range(defects.shape[0]):
            s, e, f, depth = defects[i, 0]
            start = cnt[s][0]
            end = cnt[e][0]
            far = cnt[f][0]
            a = float(np.linalg.norm(end - start))
            b = float(np.linalg.norm(far - start))
            c = float(np.linalg.norm(end - far))
            if b * c <= 1e-6:
                continue
            cos_val = max(-1.0, min(1.0, (b * b + c * c - a * a) / (2.0 * b * c)))
            angle_deg = math.degrees(math.acos(cos_val))
            if angle_deg <= 90.0 and (depth / 256.0) >= 12.0:
                finger_gaps += 1
        if finger_gaps >= 2:
            palm_hits += 1
    return palm_hits >= min_palms


def _resize_image_for_llm(image_bytes: bytes, max_width: int = 640) -> tuple[bytes, str]:
    from PIL import Image

    try:
        with Image.open(BytesIO(bytes(image_bytes))) as im:
            im = im.convert("RGB")
            if im.width > max_width:
                ratio = max_width / float(im.width)
                im = im.resize((max_width, max(1, int(im.height * ratio))), Image.Resampling.LANCZOS)
            out_buf = BytesIO()
            im.save(out_buf, format="JPEG", quality=80)
            return out_buf.getvalue(), "image/jpeg"
    except Exception:
        return bytes(image_bytes), "image/png"


def _detect_smile_with_llm(image_bytes: bytes, llm_client: Any) -> bool:
    """Use Vision LLM to detect a genuine smile (fallback for OpenCV 5.x builds without Haar cascades)."""
    from google.genai import types
    from tools.computer_tools import _parse_json_object

    send_bytes, send_mime = _resize_image_for_llm(image_bytes)
    vision_fn = getattr(llm_client, "vision_generate", None) or llm_client.generate
    response = vision_fn(
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text='Inspect this camera frame: is a person clearly smiling? Return ONLY JSON: {"smiling": true/false}'
                    ),
                    types.Part.from_bytes(data=send_bytes, mime_type=send_mime),
                ],
            )
        ],
        system_instruction="Be accurate and concise. Return only valid JSON.",
    )
    parsed = _parse_json_object(getattr(response, "text", None) or "")
    return bool(parsed.get("smiling") or parsed.get("detected"))


def _detect_gesture_with_llm(image_bytes: bytes, trigger: str, llm_client: Any) -> bool:
    """Use Vision LLM (resized frame for low latency) to detect raised palm(s) / hand gesture."""
    from google.genai import types
    from tools.computer_tools import _parse_json_object

    send_bytes, send_mime = _resize_image_for_llm(image_bytes)

    if trigger == "two_palms":
        target_desc = "BOTH open palms (2 distinct open hands/palms raised toward the camera)"
    elif trigger == "palm":
        target_desc = "at least ONE open palm clearly raised toward the camera"
    else:
        target_desc = "an intentional raised hand gesture (open palm, two palms, wave, or peace sign)"

    prompt = (
        f"Inspect this camera frame and check if the person is showing {target_desc}.\n"
        'Return ONLY JSON: {"detected": true/false, "palm_count": <int>, "reason": "..."}'
    )
    vision_fn = getattr(llm_client, "vision_generate", None) or llm_client.generate
    response = vision_fn(
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=prompt),
                    types.Part.from_bytes(data=send_bytes, mime_type=send_mime),
                ],
            )
        ],
        system_instruction="Be accurate and strict: only return detected=true when the target hand gesture is clearly visible.",
    )
    parsed = _parse_json_object(getattr(response, "text", None) or "")
    if trigger == "two_palms":
        return bool(parsed.get("detected")) and int(parsed.get("palm_count", 2) or 0) >= 2
    return bool(parsed.get("detected"))


def _default_camera_preview_capturer() -> bytes:
    """Capture the live preview inside an open Windows Camera window without seizing webcam lock."""
    if sys.platform != "win32":
        raise RuntimeError("Windows Camera preview capture is only supported on Windows.")
    from PIL import Image
    from tools.computer_tools import ensure_dpi_aware
    from tools.window_tools import WindowToolkit

    ensure_dpi_aware()
    win = WindowToolkit()._find_matching_window("Camera")
    bounds = win.get("bounds") or {}
    left = int(bounds.get("left", 0))
    top = int(bounds.get("top", 0))
    width = int(bounds.get("width", 0))
    height = int(bounds.get("height", 0))
    if width <= 40 or height <= 40:
        raise RuntimeError("Windows Camera window bounds are unavailable.")

    import mss

    mss_cls = getattr(mss, "MSS", mss.mss)
    with mss_cls() as sct:
        raw = sct.grab({"left": left, "top": top, "width": width, "height": height})
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _is_windows_camera_running() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import psutil

        for proc in psutil.process_iter(["name"]):
            if (proc.info.get("name") or "").lower() == "windowscamera.exe":
                return True
    except Exception:
        return False
    return False


def _default_frame_capturer() -> bytes:
    """Capture a single PNG frame from webcam using DirectShow/MSMF backends + warmup frames."""
    try:
        import cv2
    except ImportError as error:
        raise RuntimeError(
            "OpenCV (opencv-python) is required to capture frames from the webcam."
        ) from error

    backends = [cv2.CAP_DSHOW, cv2.CAP_MSMF, cv2.CAP_ANY] if sys.platform == "win32" else [cv2.CAP_ANY]
    last_error = "Could not access webcam device 0."

    for index in (0, 1):
        for backend in backends:
            cap = cv2.VideoCapture(index, backend)
            if not cap.isOpened():
                cap.release()
                continue
            try:
                frame = None
                ok = False
                # Discard brief auto-exposure warmup frames so capture is sharp & reliable
                for _ in range(5):
                    ok, candidate = cap.read()
                    if ok and candidate is not None:
                        frame = candidate
                if ok and frame is not None:
                    ok_enc, buf = cv2.imencode(".png", frame)
                    if ok_enc:
                        return buf.tobytes()
                last_error = "Failed to read frame from webcam."
            finally:
                cap.release()

    if _is_windows_camera_running():
        raise RuntimeError(
            "Windows Camera app is holding exclusive access to the webcam."
        )
    raise RuntimeError(last_error)


def _default_camera_app_capturer(timeout_seconds: float = 5.0) -> bytes:
    """Trigger shutter inside the open Windows Camera app and return the newly captured image bytes."""
    if sys.platform != "win32":
        raise RuntimeError("Windows Camera app capture is only supported on Windows.")

    from tools.gui_tools import GuiToolkit
    from tools.uia_tools import UiaToolkit
    from tools.window_tools import WindowToolkit

    camera_roll = Path.home() / "Pictures" / "Camera Roll"
    before_files = (
        {p: p.stat().st_mtime for p in camera_roll.iterdir() if p.is_file()}
        if camera_roll.is_dir()
        else {}
    )
    started_at = time.time()

    win_tk = WindowToolkit()
    win = win_tk.wait_for_window("Camera", timeout_seconds=4.0)
    if not win.get("found"):
        raise RuntimeError("Windows Camera window was not found.")

    uia_tk = UiaToolkit(window_toolkit=win_tk)
    clicked = False
    for target in ("Take photo", "Take Photo", "CaptureButton", "Photo"):
        try:
            uia_tk.ui_click("Camera", target)
            clicked = True
            break
        except Exception:
            continue

    if not clicked:
        win_tk.focus_window("Camera")
        time.sleep(0.2)
        GuiToolkit().press_hotkey(["space"])

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if camera_roll.is_dir():
            candidates = []
            for p in camera_roll.iterdir():
                if not p.is_file() or p.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
                    continue
                mtime = p.stat().st_mtime
                prev_mtime = before_files.get(p)
                if prev_mtime is None or mtime > prev_mtime or mtime >= started_at - 0.5:
                    candidates.append((mtime, p))
            if candidates:
                candidates.sort(key=lambda item: item[0], reverse=True)
                newest = candidates[0][1]
                time.sleep(0.15)
                data = newest.read_bytes()
                if data:
                    return data
        time.sleep(0.2)

    raise RuntimeError(
        "Triggered Windows Camera shutter, but no new photo appeared in Pictures\\Camera Roll."
    )


def _default_audio_capturer(seconds: float) -> bytes:
    from intelligence.voice import record_microphone_wav

    return record_microphone_wav(duration_seconds=seconds)


class SensorToolkit:
    """Bounded camera capture & physical-world trigger watcher (clap / smile)."""

    def __init__(
        self,
        file_toolkit: FileToolkit,
        frame_capturer: Callable[[], bytes] | None = None,
        audio_capturer: Callable[[float], bytes] | None = None,
        smile_detector: Callable[[bytes], bool] | None = None,
        audit_logger: AuditLogger | None = None,
        camera_app_capturer: Callable[[], bytes] | None = None,
        gesture_detector: Callable[[bytes, str], bool] | None = None,
        preview_capturer: Callable[[], bytes] | None = None,
        llm_client: Any | None = None,
    ):
        self.file_toolkit = file_toolkit
        self.frame_capturer = frame_capturer or _default_frame_capturer
        self.audio_capturer = audio_capturer or _default_audio_capturer
        self.smile_detector = smile_detector or detect_smile_cv2
        self.audit = audit_logger or AuditLogger()
        self.camera_app_capturer = camera_app_capturer or _default_camera_app_capturer
        self.llm_client = llm_client
        self.gesture_detector = gesture_detector
        self.preview_capturer = preview_capturer or _default_camera_preview_capturer

    def _resolve_photo_path(self, save_path: str):
        target = self.file_toolkit.resolve_safe_path(save_path)
        if target.suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS:
            raise ValueError(
                f"Photo save_path must end in one of {sorted(ALLOWED_IMAGE_EXTENSIONS)}."
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def _capture_valid_frame(self) -> bytes:
        frame_bytes = self.frame_capturer()
        if not isinstance(frame_bytes, (bytes, bytearray)) or not frame_bytes:
            raise RuntimeError("Captured camera frame was empty.")
        return bytes(frame_bytes)

    def _capture_preview_or_frame(self) -> tuple[bytes, bool]:
        """Return (frame_bytes, used_camera_app_preview) for polling triggers even while Camera app is open."""
        try:
            return self._capture_valid_frame(), False
        except RuntimeError as direct_err:
            if "Windows Camera" in str(direct_err) or _is_windows_camera_running():
                preview = self.preview_capturer()
                if not isinstance(preview, (bytes, bytearray)) or not preview:
                    raise RuntimeError("Captured Camera preview frame was empty.") from direct_err
                return bytes(preview), True
            raise

    def _check_smile(self, frame_bytes: bytes) -> bool:
        try:
            return bool(self.smile_detector(frame_bytes))
        except (AttributeError, RuntimeError):
            if self.llm_client is not None:
                return _detect_smile_with_llm(frame_bytes, self.llm_client)
            raise

    def _check_gesture(self, frame_bytes: bytes, trigger: str) -> bool:
        if self.gesture_detector is not None:
            return bool(self.gesture_detector(frame_bytes, trigger))
        if self.llm_client is not None:
            return _detect_gesture_with_llm(frame_bytes, trigger, self.llm_client)
        min_palms = 2 if trigger == "two_palms" else 1
        return detect_palms_cv2(frame_bytes, min_palms=min_palms)

    def capture_photo(self, save_path: str) -> dict[str, Any]:
        target = self._resolve_photo_path(save_path)
        capture_source = "webcam"
        try:
            frame_bytes = self._capture_valid_frame()
        except RuntimeError as direct_err:
            # If the Windows Camera app holds the exclusive hardware lock, snap via Camera UI!
            if "Windows Camera" in str(direct_err) or _is_windows_camera_running():
                frame_bytes = self.camera_app_capturer()
                if not isinstance(frame_bytes, (bytes, bytearray)) or not frame_bytes:
                    raise RuntimeError("Captured Camera app photo was empty.") from direct_err
                capture_source = "windows_camera_app"
            else:
                raise
        out_bytes = bytes(frame_bytes)
        try:
            suf = target.suffix.lower()
            fmt_map = {".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP", ".png": "PNG"}
            want_fmt = fmt_map.get(suf)
            if want_fmt:
                from PIL import Image

                with Image.open(BytesIO(out_bytes)) as im:
                    detected = (im.format or "").upper()
                    if detected and detected != want_fmt:
                        buf = BytesIO()
                        (im.convert("RGB") if want_fmt == "JPEG" else im).save(buf, format=want_fmt)
                        out_bytes = buf.getvalue()
        except Exception:
            pass
        target.write_bytes(out_bytes)
        self.audit.record(
            "capture_photo",
            "REVERSIBLE_WRITE",
            "allowed",
            {"path": str(target), "source": capture_source},
            "saved",
        )
        return {
            "captured": True,
            "trigger": "immediate",
            "source": capture_source,
            "saved_path": str(target),
            "bytes": len(out_bytes),
        }

    def watch_and_capture(
        self,
        trigger: str,
        save_path: str,
        max_checks: int = 12,
        sample_seconds: float = 0.5,
    ) -> dict[str, Any]:
        clean_trigger = (trigger or "").strip().lower()
        if clean_trigger not in ALLOWED_TRIGGERS:
            raise ValueError(f"Unsupported trigger '{trigger}'. Allowed: {sorted(ALLOWED_TRIGGERS)}")
        if isinstance(max_checks, bool) or not isinstance(max_checks, int) or not (1 <= max_checks <= 30):
            raise ValueError("max_checks must be an integer between 1 and 30.")
        if isinstance(sample_seconds, bool) or not isinstance(sample_seconds, (int, float)) or not (0.1 <= sample_seconds <= 5.0):
            raise ValueError("sample_seconds must be between 0.1 and 5.0.")

        target = self._resolve_photo_path(save_path)

        if clean_trigger == "immediate":
            return self.capture_photo(save_path)

        started_wall = time.monotonic()
        max_wall_seconds = 35.0
        checks_done = 0
        for check_num in range(1, max_checks + 1):
            if check_num > 1 and (time.monotonic() - started_wall) >= max_wall_seconds:
                break
            checks_done = check_num
            if clean_trigger == "clap":
                wav_bytes = self.audio_capturer(float(sample_seconds))
                clap_res = detect_clap_in_wav(wav_bytes)
                if clap_res["clap_detected"]:
                    saved = self.capture_photo(save_path)
                    self.audit.record(
                        "watch_and_capture",
                        "EXTERNAL_OR_OS",
                        "allowed",
                        {"trigger": "clap", "check": check_num, "path": str(target)},
                        "captured",
                    )
                    return {
                        **saved,
                        "trigger": "clap",
                        "checks_run": check_num,
                        "trigger_metrics": clap_res,
                    }
            else:
                frame_bytes, used_preview = self._capture_preview_or_frame()
                matched = (
                    self._check_smile(frame_bytes)
                    if clean_trigger == "smile"
                    else self._check_gesture(frame_bytes, clean_trigger)
                )
                if matched:
                    if used_preview:
                        saved = self.capture_photo(save_path)
                    else:
                        target.write_bytes(frame_bytes)
                        saved = {
                            "captured": True,
                            "source": "webcam",
                            "saved_path": str(target),
                            "bytes": len(frame_bytes),
                        }
                    self.audit.record(
                        "watch_and_capture",
                        "EXTERNAL_OR_OS",
                        "allowed",
                        {"trigger": clean_trigger, "check": check_num, "path": str(target)},
                        "captured",
                    )
                    return {
                        **saved,
                        "trigger": clean_trigger,
                        "checks_run": check_num,
                    }
                if check_num < max_checks:
                    time.sleep(float(sample_seconds))

        self.audit.record(
            "watch_and_capture",
            "EXTERNAL_OR_OS",
            "allowed",
            {"trigger": clean_trigger, "max_checks": max_checks, "checks_run": checks_done},
            "timeout_no_trigger",
        )
        return {
            "captured": False,
            "trigger": clean_trigger,
            "checks_run": checks_done,
            "saved_path": None,
            "reason": f"Trigger '{clean_trigger}' was not observed within {checks_done} checks.",
        }
