import asyncio
import base64
from io import BytesIO
import math
from pathlib import Path
import subprocess
import sys
import threading
from typing import Callable

from config.settings import settings
from core.safety import redact_secrets


MAX_TTS_CHARS = 1500
PIPER_MODEL_DIR = Path.home() / ".cache" / "brady" / "piper"
DEFAULT_PIPER_VOICE = "en_US-ryan-medium"
_PIPER_LOCK = threading.Lock()
_AUDIO_OUT_LOCK = threading.Lock()
_PIPER_CACHE: dict[str, object] = {}

VOICE_PROFILES: dict[str, dict[str, str | None]] = {
    # Stylized cinematic / cartoon character DSP presets (original signal processing; work online & offline)
    "batman": {
        "voice": "en-US-ChristopherNeural",
        "piper": "en_US-ryan-medium",
        "pitch": "-26Hz",
        "rate": "-10%",
        "dsp": "batman",
    },
    "dark_knight": {
        "voice": "en-US-SteffanNeural",
        "piper": "en_US-ryan-medium",
        "pitch": "-32Hz",
        "rate": "-14%",
        "dsp": "dark_knight",
    },
    "villain": {
        "voice": "en-US-ChristopherNeural",
        "piper": "en_US-ryan-medium",
        "pitch": "-24Hz",
        "rate": "-10%",
        "dsp": "villain",
    },
    "ogre": {
        "voice": "en-US-GuyNeural",
        "piper": "en_US-ryan-medium",
        "pitch": "-36Hz",
        "rate": "-18%",
        "dsp": "ogre",
    },
    "robot": {
        "voice": "en-US-AndrewNeural",
        "piper": "en_US-ryan-medium",
        "pitch": "-6Hz",
        "rate": "+0%",
        "dsp": "robot",
    },
    "chipmunk": {
        "voice": "en-US-AnaNeural",
        "piper": "en_US-amy-medium",
        "pitch": "+28Hz",
        "rate": "+18%",
        "dsp": "chipmunk",
    },
    "elf": {
        "voice": "en-US-JennyNeural",
        "piper": "en_US-amy-medium",
        "pitch": "+18Hz",
        "rate": "+12%",
        "dsp": "elf",
    },
    "pirate": {
        "voice": "en-GB-RyanNeural",
        "piper": "en_GB-alan-medium",
        "pitch": "-14Hz",
        "rate": "-8%",
        "dsp": "pirate",
    },
    "wizard": {
        "voice": "en-GB-RyanNeural",
        "piper": "en_GB-alan-medium",
        "pitch": "-16Hz",
        "rate": "-14%",
        "dsp": "wizard",
    },
    "alien": {
        "voice": "en-US-AriaNeural",
        "piper": "en_US-amy-medium",
        "pitch": "+8Hz",
        "rate": "+4%",
        "dsp": "alien",
    },
    "announcer": {
        "voice": "en-US-GuyNeural",
        "piper": "en_GB-alan-medium",
        "pitch": "-10Hz",
        "rate": "+4%",
        "dsp": "announcer",
    },
    # Natural voices (Piper offline maps to distinct US male / US female / UK male models)
    "andrew": {"voice": "en-US-AndrewNeural", "piper": "en_US-ryan-medium", "pitch": "+0Hz", "rate": "+0%", "dsp": None},
    "brian": {"voice": "en-US-BrianNeural", "piper": "en_US-ryan-medium", "pitch": "+0Hz", "rate": "+0%", "dsp": None},
    "guy": {"voice": "en-US-GuyNeural", "piper": "en_US-ryan-medium", "pitch": "+0Hz", "rate": "+0%", "dsp": None},
    "aria": {"voice": "en-US-AriaNeural", "piper": "en_US-amy-medium", "pitch": "+0Hz", "rate": "+0%", "dsp": None},
    "jenny": {"voice": "en-US-JennyNeural", "piper": "en_US-amy-medium", "pitch": "+0Hz", "rate": "+0%", "dsp": None},
    "ryan": {"voice": "en-GB-RyanNeural", "piper": "en_GB-alan-medium", "pitch": "+0Hz", "rate": "+0%", "dsp": None},
    "sonia": {"voice": "en-GB-SoniaNeural", "piper": "en_US-amy-medium", "pitch": "+0Hz", "rate": "+0%", "dsp": None},
    "prabhat": {"voice": "en-IN-PrabhatNeural", "piper": "en_GB-alan-medium", "pitch": "+0Hz", "rate": "+0%", "dsp": None},
    "neerja": {"voice": "en-IN-NeerjaNeural", "piper": "en_US-amy-medium", "pitch": "+0Hz", "rate": "+0%", "dsp": None},
}

POPULAR_EDGE_VOICES: dict[str, str] = {
    key: str(cfg["voice"]) for key, cfg in VOICE_PROFILES.items()
}


def safe_windows_speak(
    text: str,
    silent: bool = False,
    voice_name: str | None = None,
    rate: int = 1,
) -> bool:
    """Speak redacted text via Windows System.Speech using Base64 UTF-8 stdin (injection-safe fallback)."""
    if not isinstance(text, str) or not text.strip():
        return False
    if sys.platform != "win32":
        return False

    clean = redact_secrets(text.strip())[:MAX_TTS_CHARS]
    payload_b64 = base64.b64encode(clean.encode("utf-8")).decode("ascii")
    output_cmd = "$s.SetOutputToNull(); " if silent else ""
    rate_val = max(-10, min(10, int(rate)))
    voice_select = ""
    if voice_name and isinstance(voice_name, str) and voice_name.strip():
        voice_b64 = base64.b64encode(voice_name.strip().encode("utf-8")).decode("ascii")
        voice_select = (
            f"$v = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{voice_b64}')); "
            "try { $s.SelectVoice($v) } catch {}; "
        )

    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$b64 = [Console]::In.ReadToEnd().Trim(); "
        "$text = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($b64)); "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"$s.Rate = {rate_val}; "
        f"{voice_select}"
        f"{output_cmd}"
        "$s.Speak($text); "
        "$s.Dispose()"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            input=payload_b64,
            text=True,
            encoding="ascii",
            capture_output=True,
            timeout=45,
            shell=False,
        )
        return completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _load_piper_voice(voice_name: str = DEFAULT_PIPER_VOICE):
    target_name = (voice_name or DEFAULT_PIPER_VOICE).strip() or DEFAULT_PIPER_VOICE
    model_path = PIPER_MODEL_DIR / f"{target_name}.onnx"
    if not model_path.is_file() and target_name != DEFAULT_PIPER_VOICE:
        model_path = PIPER_MODEL_DIR / f"{DEFAULT_PIPER_VOICE}.onnx"
    if not model_path.is_file():
        return None
    with _PIPER_LOCK:
        cached = _PIPER_CACHE.get(str(model_path))
        if cached is not None:
            return cached
        from piper_tts import PiperVoice

        loaded = PiperVoice.load(model_path)
        _PIPER_CACHE[str(model_path)] = loaded
        return loaded


def warmup_piper_voice(voice_name: str = DEFAULT_PIPER_VOICE) -> bool:
    """Pre-load Piper ONNX model into memory so the first offline reply speaks in ~220ms."""
    try:
        voice = _load_piper_voice(voice_name)
        if voice is None:
            return False
        for _ in voice.synthesize("ok"):
            break
        return True
    except Exception:
        return False


def _speak_piper_streaming(
    text: str,
    voice_name: str = DEFAULT_PIPER_VOICE,
    stop_event: threading.Event | None = None,
    dsp_effect: str | None = None,
) -> bool:
    """Offline neural ONNX TTS via Piper streaming chunks directly to audio output (~100ms startup)."""
    if not isinstance(text, str) or not text.strip():
        return False
    try:
        voice = _load_piper_voice(voice_name)
        if voice is None:
            return False
        import numpy as np
        import sounddevice as sd

        clean = redact_secrets(text.strip())[:MAX_TTS_CHARS]
        stream = None
        played = False
        with _AUDIO_OUT_LOCK:
            try:
                for chunk in voice.synthesize(clean):
                    if stop_event is not None and stop_event.is_set():
                        break
                    pcm = getattr(chunk, "audio_int16_bytes", b"")
                    if not pcm:
                        continue
                    sr = int(getattr(chunk, "sample_rate", 22050) or 22050)
                    ch = int(getattr(chunk, "sample_channels", 1) or 1)
                    if dsp_effect:
                        arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
                        if ch > 1:
                            arr = arr.reshape(-1, ch)
                        processed = _apply_voice_dsp(arr, sr, dsp_effect)
                        pcm = (np.clip(processed, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
                    if stream is None:
                        stream = sd.RawOutputStream(samplerate=sr, channels=ch, dtype="int16")
                        stream.start()
                    stream.write(pcm)
                    played = True
            finally:
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:
                        pass
        return played
    except Exception:
        return False


def _fast_com_speak(
    text: str,
    voice_name: str | None = None,
    rate: int = 1,
    stop_event: threading.Event | None = None,
) -> bool:
    """In-process Windows COM SAPI speech (~20-40ms startup) with instant barge-in cancellation."""
    if sys.platform != "win32" or not isinstance(text, str) or not text.strip():
        return False
    clean = redact_secrets(text.strip())[:MAX_TTS_CHARS]
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        return safe_windows_speak(clean, silent=False, voice_name=voice_name, rate=rate)

    initialized = False
    try:
        pythoncom.CoInitialize()
        initialized = True
        sp_voice = win32com.client.Dispatch("SAPI.SpVoice")
        sp_voice.Rate = max(-10, min(10, int(rate)))
        if voice_name and voice_name.strip():
            target = voice_name.strip().lower()
            for v in sp_voice.GetVoices():
                if target in str(v.GetDescription()).lower():
                    sp_voice.Voice = v
                    break
        # SVSFlagsAsync = 1 | SVSFPurgeBeforeSpeak = 2 (instant barge-in interruptible)
        sp_voice.Speak(clean, 1 | 2)
        while not sp_voice.WaitUntilDone(40):
            if stop_event is not None and stop_event.is_set():
                sp_voice.Speak("", 2)
                return True
        return True
    except Exception:
        return safe_windows_speak(clean, silent=False, voice_name=voice_name, rate=rate)
    finally:
        if initialized:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


def _apply_voice_dsp(samples, sample_rate: int, effect: str | None = "batman"):
    """Apply distinct stylized character DSP effects (works offline on Piper & online on Edge-TTS)."""
    import numpy as np

    arr = np.asarray(samples, dtype=np.float32)
    eff = (effect or "").strip().lower()
    if not eff or arr.size < 16 or sample_rate <= 0:
        return arr

    was_1d = arr.ndim == 1
    if was_1d:
        arr = arr[:, None]

    def _resample_pitch(signal: np.ndarray, pitch_ratio: float) -> np.ndarray:
        if abs(pitch_ratio - 1.0) < 0.01:
            return signal.copy()
        n_in = signal.shape[0]
        n_out = max(16, int(n_in / pitch_ratio))
        x_old = np.linspace(0.0, 1.0, n_in, dtype=np.float64)
        x_new = np.linspace(0.0, 1.0, n_out, dtype=np.float64)
        out = np.empty((n_out, signal.shape[1]), dtype=np.float32)
        for ch in range(signal.shape[1]):
            out[:, ch] = np.interp(x_new, x_old, signal[:, ch]).astype(np.float32)
        return out

    def _fast_lowpass(signal: np.ndarray, cutoff_hz: float) -> np.ndarray:
        # Exact 1-pole recursive IIR filter (faster, zero FIR kernel truncation artifacts)
        alpha = min(0.95, (2.0 * math.pi * cutoff_hz) / (sample_rate + 2.0 * math.pi * cutoff_hz))
        n = signal.shape[0]
        if n <= 1:
            return signal.copy()
        try:
            from scipy.signal import lfilter

            return lfilter([alpha], [1.0, -(1.0 - alpha)], signal, axis=0).astype(np.float32)
        except Exception:
            win = max(16, min(512, int(math.ceil(5.5 / max(alpha, 1e-4)))))
            kernel = (alpha * ((1.0 - alpha) ** np.arange(win, dtype=np.float32))).astype(np.float32)
            ksum = float(np.sum(kernel))
            if ksum > 0:
                kernel /= ksum
            out = np.empty_like(signal)
            for ch_idx in range(signal.shape[1]):
                out[:, ch_idx] = np.convolve(signal[:, ch_idx], kernel, mode="full")[:n]
            return out

    def _add_echo(signal: np.ndarray, delay_ms: float, gain: float) -> np.ndarray:
        delay = max(1, int(sample_rate * (delay_ms / 1000.0)))
        if signal.shape[0] > delay:
            signal = signal.copy()
            signal[delay:] += gain * signal[:-delay]
        return signal

    n_ch = arr.shape[1]
    if eff == "batman":
        pitched = _resample_pitch(arr, 0.80)
        low = _fast_lowpass(pitched, 175.0)
        high = pitched - _fast_lowpass(pitched, 850.0)
        grit = np.tanh(high * 3.4)
        mixed = pitched + (0.85 * low) + (0.28 * grit)
        mixed = _add_echo(mixed, 18.0, 0.14)
    elif eff == "dark_knight":
        pitched = _resample_pitch(arr, 0.75)
        low = _fast_lowpass(pitched, 155.0)
        high = pitched - _fast_lowpass(pitched, 780.0)
        grit = np.tanh(high * 4.0)
        mixed = pitched + (1.05 * low) + (0.32 * grit)
        mixed = _add_echo(mixed, 24.0, 0.18)
    elif eff == "villain":
        pitched = _resample_pitch(arr, 0.76)
        t = (np.arange(pitched.shape[0], dtype=np.float32) / float(sample_rate))[:, None]
        low = _fast_lowpass(pitched, 160.0)
        mod = pitched * (0.72 + 0.28 * np.sin(2.0 * math.pi * 46.0 * t))
        mixed = mod + (0.90 * low)
        mixed = _add_echo(mixed, 28.0, 0.22)
    elif eff == "ogre":
        pitched = _resample_pitch(arr, 0.68)
        low = _fast_lowpass(pitched, 140.0)
        mixed = np.tanh((pitched + 1.2 * low) * 1.45)
        mixed = _add_echo(mixed, 44.0, 0.24)
    elif eff == "chipmunk":
        pitched = _resample_pitch(arr, 1.38)
        bright = pitched - _fast_lowpass(pitched, 1200.0)
        mixed = pitched + 0.35 * bright
    elif eff == "elf":
        pitched = _resample_pitch(arr, 1.24)
        bright = pitched - _fast_lowpass(pitched, 1500.0)
        mixed = pitched + 0.28 * bright
        mixed = _add_echo(mixed, 14.0, 0.08)
    elif eff == "robot":
        t = (np.arange(arr.shape[0], dtype=np.float32) / float(sample_rate))[:, None]
        carrier = np.sin(2.0 * math.pi * 55.0 * t)
        band = arr - _fast_lowpass(arr, 320.0)
        mixed = (0.55 * band * carrier) + (0.50 * band)
        mixed = _add_echo(mixed, 7.5, 0.32)
    elif eff == "pirate":
        pitched = _resample_pitch(arr, 0.84)
        low = _fast_lowpass(pitched, 220.0)
        mid = _fast_lowpass(pitched, 1600.0) - low
        mixed = pitched + (0.50 * low) + (0.45 * np.tanh(mid * 3.8))
    elif eff == "wizard":
        pitched = _resample_pitch(arr, 0.88)
        warm = _fast_lowpass(pitched, 420.0)
        mixed = pitched + (0.45 * warm)
        mixed = _add_echo(mixed, 35.0, 0.20)
        mixed = _add_echo(mixed, 75.0, 0.12)
    elif eff == "alien":
        t = (np.arange(arr.shape[0], dtype=np.float32) / float(sample_rate))[:, None]
        wobble = 1.0 + 0.30 * np.sin(2.0 * math.pi * 7.0 * t)
        shimmer = np.sin(2.0 * math.pi * 115.0 * t)
        mixed = (arr * wobble) + (0.22 * arr * shimmer)
        mixed = _add_echo(mixed, 22.0, 0.18)
    elif eff == "announcer":
        low = _fast_lowpass(arr, 210.0)
        high = arr - _fast_lowpass(arr, 2200.0)
        mixed = np.tanh((arr + 0.55 * low + 0.35 * high) * 1.4)
    else:
        mixed = arr

    peak = float(np.max(np.abs(mixed)))
    if peak > 1e-5:
        mixed = mixed * (0.90 / max(peak, 0.90))
    if mixed.shape[1] != n_ch:
        mixed = mixed[:, :n_ch]
    return mixed[:, 0] if was_1d else mixed


def _apply_batman_dsp(samples, sample_rate: int):
    """Apply deep gravelly vigilante baritone DSP."""
    return _apply_voice_dsp(samples, sample_rate, "batman")


def _synthesize_edge_mp3(
    text: str,
    voice: str,
    rate: str = "+0%",
    pitch: str = "+0Hz",
) -> bytes:
    """Synthesize MP3 audio bytes using Microsoft Edge online neural voices."""
    import edge_tts

    async def _run() -> bytes:
        comm = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch)
        buf = BytesIO()
        async for chunk in comm.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                buf.write(chunk["data"])
        return buf.getvalue()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_run())

    result_box: list[bytes] = []
    err_box: list[BaseException] = []

    def _runner():
        try:
            result_box.append(asyncio.run(_run()))
        except BaseException as exc:
            err_box.append(exc)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join(timeout=20)
    if err_box:
        raise err_box[0]
    return result_box[0] if result_box else b""


def _play_mp3_bytes(
    mp3_bytes: bytes,
    stop_event: threading.Event | None = None,
    dsp_effect: str | None = None,
) -> bool:
    """Decode MP3 bytes via miniaudio, optionally apply DSP (e.g. Batman), and play via sounddevice."""
    if not mp3_bytes:
        return False
    import miniaudio
    import numpy as np
    import sounddevice as sd

    decoded = miniaudio.decode(mp3_bytes, output_format=miniaudio.SampleFormat.FLOAT32)
    samples = np.frombuffer(decoded.samples, dtype=np.float32).copy()
    if decoded.nchannels > 1:
        samples = samples.reshape(-1, decoded.nchannels)

    if dsp_effect:
        samples = _apply_voice_dsp(samples, decoded.sample_rate, dsp_effect)

    sd.stop()
    sd.play(samples, samplerate=decoded.sample_rate)
    duration = len(samples) / float(decoded.sample_rate)
    if stop_event is None:
        sd.wait()
        return True

    elapsed = 0.0
    step = 0.05
    while elapsed < duration + 0.08:
        if stop_event.wait(step):
            sd.stop()
            return True
        elapsed += step
    sd.wait()
    return True


class TTSEngine:
    """
    Unified text-to-speech engine with natural neural voices (`edge-tts`),
    Batman dark-knight DSP preset, and automatic offline Windows SAPI fallback.
    """

    def __init__(
        self,
        provider: str | None = None,
        voice: str | None = None,
        rate: str | None = None,
        pitch: str | None = None,
        fallback_speaker: Callable[[str], bool] | None = None,
    ):
        self.provider = (provider or settings.tts_provider or "edge").strip().lower()
        self.set_voice(voice or settings.tts_voice)
        if rate is not None:
            self.rate = rate.strip()
        elif settings.tts_rate and settings.tts_rate.strip() and settings.tts_rate.strip() != "+0%":
            self.rate = settings.tts_rate.strip()
        if pitch is not None:
            self.pitch = pitch.strip()
        self.fallback_speaker = fallback_speaker or safe_windows_speak
        self._speaking_lock = threading.Lock()
        self._is_speaking = threading.Event()
        self._stop_event = threading.Event()

    @property
    def is_speaking(self) -> bool:
        return self._is_speaking.is_set()

    def set_voice(self, voice_name: str) -> str:
        clean = (voice_name or "").strip()
        key = clean.lower()
        if key in VOICE_PROFILES:
            profile = VOICE_PROFILES[key]
            self.preset_name = key
            self.voice = str(profile["voice"])
            self.piper_voice = str(profile.get("piper") or DEFAULT_PIPER_VOICE)
            self.pitch = str(profile["pitch"] or "+0Hz")
            self.rate = str(profile["rate"] or "+0%")
            self.dsp_effect = profile["dsp"]
            return f"{key} ({self.voice})"

        self.preset_name = "custom"
        self.voice = clean or "en-US-AndrewNeural"
        self.piper_voice = DEFAULT_PIPER_VOICE
        self.pitch = "+0Hz"
        self.rate = "+0%"
        self.dsp_effect = None
        return self.voice

    def stop(self) -> None:
        self._stop_event.set()
        try:
            import sounddevice as sd

            sd.stop()
        except Exception:
            pass

    @staticmethod
    def _split_tts_chunks(clean: str) -> list[str]:
        import re

        if len(clean) <= 110:
            return [clean]
        parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", clean) if p.strip()]
        if len(parts) <= 1:
            return [clean]
        chunks: list[str] = []
        buf = ""
        for part in parts:
            if not buf:
                buf = part
            elif len(buf) + 1 + len(part) <= 140:
                buf = f"{buf} {part}"
            else:
                chunks.append(buf)
                buf = part
        if buf:
            chunks.append(buf)
        return chunks or [clean]

    def set_provider(self, provider: str) -> str:
        clean = (provider or "edge").strip().lower()
        if clean not in {"edge", "fast", "sapi", "piper"}:
            raise ValueError("TTS provider must be 'edge', 'piper', 'fast', or 'sapi'.")
        self.provider = clean
        return self.provider

    def speak(self, text: str, silent: bool = False) -> bool:
        if not isinstance(text, str) or not text.strip():
            return False

        clean = redact_secrets(text.strip())[:MAX_TTS_CHARS]
        if silent:
            return (
                self.fallback_speaker(clean)
                if self.fallback_speaker is not safe_windows_speak
                else safe_windows_speak(clean, silent=True)
            )

        with self._speaking_lock:
            self._stop_event.clear()
            self._is_speaking.set()
            try:
                if self.provider == "edge":
                    try:
                        from concurrent.futures import ThreadPoolExecutor

                        chunks = self._split_tts_chunks(clean)
                        if len(chunks) == 1:
                            mp3 = _synthesize_edge_mp3(
                                chunks[0],
                                voice=self.voice,
                                rate=self.rate,
                                pitch=self.pitch,
                            )
                            if mp3 and _play_mp3_bytes(
                                mp3,
                                stop_event=self._stop_event,
                                dsp_effect=self.dsp_effect,
                            ):
                                return True
                        else:
                            # Pipeline next chunk synthesis while current chunk plays for sub-second first audio
                            pool = ThreadPoolExecutor(max_workers=1)
                            try:
                                next_fut = pool.submit(
                                    _synthesize_edge_mp3,
                                    chunks[0],
                                    self.voice,
                                    self.rate,
                                    self.pitch,
                                )
                                played_any = False
                                for idx in range(len(chunks)):
                                    if self._stop_event.is_set():
                                        break
                                    mp3 = next_fut.result(timeout=20)
                                    if idx + 1 < len(chunks) and not self._stop_event.is_set():
                                        next_fut = pool.submit(
                                            _synthesize_edge_mp3,
                                            chunks[idx + 1],
                                            self.voice,
                                            self.rate,
                                            self.pitch,
                                        )
                                    if mp3 and _play_mp3_bytes(
                                        mp3,
                                        stop_event=self._stop_event,
                                        dsp_effect=self.dsp_effect,
                                    ):
                                        played_any = True
                                if played_any:
                                    return True
                            finally:
                                # Never block barge-in waiting up to 20s for an abandoned HTTP synth
                                pool.shutdown(wait=False, cancel_futures=True)
                    except Exception:
                        pass
                if self.provider in {"piper", "fast"} and self.fallback_speaker is safe_windows_speak:
                    if _speak_piper_streaming(
                        clean,
                        voice_name=getattr(self, "piper_voice", DEFAULT_PIPER_VOICE),
                        stop_event=self._stop_event,
                        dsp_effect=self.dsp_effect,
                    ):
                        return True
                    if self.provider == "piper":
                        return _fast_com_speak(clean, rate=1, stop_event=self._stop_event)
                if self.fallback_speaker is safe_windows_speak:
                    voice_pref = "Microsoft David" if self.dsp_effect == "batman" else None
                    rate_val = 1 if self.provider == "fast" else (-2 if self.dsp_effect == "batman" else 1)
                    return _fast_com_speak(
                        clean,
                        voice_name=voice_pref,
                        rate=rate_val,
                        stop_event=self._stop_event,
                    )
                return bool(self.fallback_speaker(clean))
            finally:
                self._is_speaking.clear()

    def __call__(self, text: str) -> bool:
        return self.speak(text)
