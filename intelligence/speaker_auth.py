from dataclasses import dataclass
from io import BytesIO
import math
import os
from pathlib import Path
import secrets
import struct
import threading
from typing import Any, Callable
import wave

import numpy as np

from core.safety import AuditLogger
from memory.repositories import SpeakerProfileRepository


UNKNOWN_SPEAKER_REPLY = "Do I know you? You don't sound familiar."
DEFAULT_SIMILARITY_THRESHOLD = 0.80
DEFAULT_NEURAL_THRESHOLD = 0.36
NEURAL_SPEAKER_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
)
NEURAL_SPEAKER_MODEL_PATH = (
    Path.home() / ".cache" / "brady" / "models" / "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
)

_NEURAL_EXTRACTOR_LOCK = threading.Lock()
_NEURAL_INFER_LOCK = threading.Lock()
_NEURAL_EXTRACTOR_CACHE: dict[str, object] = {}


def _hz_to_mel(hz: float) -> float:
    return 2595.0 * math.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: float) -> float:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _build_mel_filterbank(sample_rate: int, n_fft: int, n_mels: int = 24) -> np.ndarray:
    """Build triangular Mel filterbank covering human speech frequencies (80 Hz - 7600 Hz)."""
    low_mel = _hz_to_mel(80.0)
    high_mel = _hz_to_mel(min(7600.0, sample_rate * 0.48))
    mel_points = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_points = np.array([_mel_to_hz(m) for m in mel_points])
    bins = np.floor((n_fft + 1) * hz_points / sample_rate).astype(int)

    n_freqs = n_fft // 2 + 1
    fbank = np.zeros((n_mels, n_freqs), dtype=np.float64)
    for m in range(1, n_mels + 1):
        f_left, f_center, f_right = bins[m - 1], bins[m], bins[m + 1]
        if f_center <= f_left:
            f_center = f_left + 1
        if f_right <= f_center:
            f_right = f_center + 1
        for k in range(max(0, f_left), min(n_freqs, f_center)):
            fbank[m - 1, k] = (k - f_left) / float(f_center - f_left)
        for k in range(max(0, f_center), min(n_freqs, f_right)):
            fbank[m - 1, k] = (f_right - k) / float(f_right - f_center)
    return fbank


def _dct_type2(matrix: np.ndarray, n_ceps: int = 12) -> np.ndarray:
    """Orthonormal DCT-II over the last axis to produce MFCCs without extra dependencies."""
    n = matrix.shape[-1]
    k = np.arange(n_ceps, dtype=np.float64)[:, None]
    i = np.arange(n, dtype=np.float64)[None, :]
    basis = np.cos(math.pi * k * (2.0 * i + 1.0) / (2.0 * n))
    return matrix @ basis.T


def _decode_pcm_mono(audio_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode 16-bit PCM WAV bytes into normalized mono float64 waveform."""
    if not isinstance(audio_bytes, (bytes, bytearray)) or not audio_bytes:
        raise ValueError("Audio bytes cannot be empty.")

    try:
        with wave.open(BytesIO(bytes(audio_bytes)), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            sample_rate = wf.getframerate()
            raw_frames = wf.readframes(wf.getnframes())
    except (wave.Error, EOFError, struct.error) as error:
        raise ValueError(f"Invalid WAV audio for voiceprint extraction: {error}") from error

    if channels <= 0 or sample_rate <= 0 or sampwidth != 2 or not raw_frames:
        raise ValueError("Voiceprint requires non-empty 16-bit PCM WAV audio.")

    usable_bytes = len(raw_frames) - (len(raw_frames) % (2 * channels))
    if usable_bytes <= 0:
        raise ValueError("Audio contains no samples.")

    pcm = np.frombuffer(raw_frames[:usable_bytes], dtype=np.int16).astype(np.float64) / 32768.0
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1)

    if len(pcm) == 0:
        raise ValueError("Audio contains no samples.")

    peak = float(np.max(np.abs(pcm)))
    if peak <= 1e-6:
        raise ValueError("Audio is completely silent; cannot extract voiceprint.")

    return pcm, sample_rate


def _trim_outer_silence(
    signal: np.ndarray,
    sample_rate: int,
    pad_seconds: float = 0.12,
) -> np.ndarray:
    """
    Remove DC offset and trim only leading/trailing silence while preserving
    contiguous interior speech, pauses, and consonants (plus click immunity).
    """
    sig = signal - float(np.mean(signal))
    peak = float(np.max(np.abs(sig)))
    if peak <= 1e-6:
        raise ValueError("Audio is completely silent; cannot extract voiceprint.")

    win = max(128, int(sample_rate * 0.02))
    n_frames = len(sig) // win
    if n_frames < 4:
        return sig

    frames = sig[: n_frames * win].reshape(n_frames, win)
    frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
    noise_est = float(np.percentile(frame_rms, 20))
    speech_ref = float(np.percentile(frame_rms, 90))
    if speech_ref <= 1e-6:
        return sig

    # Continuous signal with no real silence boundary (e.g., steady tones)
    if noise_est >= speech_ref * 0.65:
        return sig

    keep_thresh = max(0.004, noise_est * 2.2, speech_ref * 0.10)
    active = frame_rms >= keep_thresh
    if not np.any(active):
        return sig

    # Group contiguous active frames so isolated <40ms keyboard clicks are ignored
    runs: list[tuple[int, int]] = []
    start_idx: int | None = None
    for idx, flag in enumerate(active):
        if flag and start_idx is None:
            start_idx = idx
        elif not flag and start_idx is not None:
            runs.append((start_idx, idx - 1))
            start_idx = None
    if start_idx is not None:
        runs.append((start_idx, len(active) - 1))

    sustained = [r for r in runs if (r[1] - r[0] + 1) >= 2]
    chosen = sustained if sustained else runs
    pad_frames = max(1, int(round(pad_seconds / 0.02)))
    first_frame = max(0, chosen[0][0] - pad_frames)
    last_frame = min(n_frames - 1, chosen[-1][1] + pad_frames)
    start_sample = first_frame * win
    end_sample = min(len(sig), (last_frame + 1) * win)
    return sig[start_sample:end_sample]


def _highpass_speech_16k(signal: np.ndarray, cutoff_hz: float = 65.0) -> np.ndarray:
    """Zero-phase FFT high-pass filter removing DC drift and <65 Hz fan/mic rumble."""
    if len(signal) < 64:
        return signal - float(np.mean(signal))
    freqs = np.fft.rfftfreq(len(signal), d=1.0 / 16000.0)
    spec = np.fft.rfft(signal)
    spec[freqs < cutoff_hz] = 0.0
    filtered = np.fft.irfft(spec, n=len(signal))
    return filtered


def _decode_and_trim_wav(audio_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode 16-bit PCM WAV to peak-normalized mono float64 waveform with outer silence trimmed."""
    pcm, sample_rate = _decode_pcm_mono(audio_bytes)
    trimmed = _trim_outer_silence(pcm, sample_rate, pad_seconds=0.06)
    peak = float(np.max(np.abs(trimmed)))
    if peak <= 1e-6:
        raise ValueError("Audio is completely silent; cannot extract voiceprint.")
    return trimmed / peak, sample_rate


def extract_wav_voiceprint(audio_bytes: bytes) -> list[float]:
    """
    Extract an L2-normalized 62-dim acoustic speaker voiceprint (24 Mel-filterbank log
    means, 24 Mel log stds, 12 MFCC vocal-tract means, spectral centroid, and ZCR).
    """
    signal, sample_rate = _decode_and_trim_wav(audio_bytes)
    signal = signal[: min(len(signal), sample_rate * 3)]

    n_fft = 512
    frame_len = min(n_fft, len(signal))
    hop = max(64, frame_len // 2)
    hann = np.hanning(frame_len)

    starts = list(range(0, max(1, len(signal) - frame_len + 1), hop))[:80]
    frames = np.zeros((len(starts), n_fft), dtype=np.float64)
    for idx, st in enumerate(starts):
        seg = signal[st : st + frame_len]
        frames[idx, :frame_len] = seg * hann

    spectrum = np.abs(np.fft.rfft(frames, n=n_fft)) ** 2
    fbank = _build_mel_filterbank(sample_rate, n_fft=n_fft, n_mels=24)
    mel_energies = np.log1p((spectrum @ fbank.T) * 50.0)

    mel_mean = np.mean(mel_energies, axis=0)
    mel_std = np.std(mel_energies, axis=0) * 0.35
    mfccs = _dct_type2(mel_energies, n_ceps=12)
    mfcc_mean = np.mean(mfccs, axis=0) * 0.25

    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)
    spec_sum = np.sum(spectrum, axis=1) + 1e-12
    centroid_norm = float(np.mean((spectrum @ freqs) / spec_sum) / max(1.0, sample_rate * 0.5))

    if len(signal) > 1:
        signs = np.signbit(signal)
        zcr = float(np.mean(signs[1:] != signs[:-1]))
    else:
        zcr = 0.0

    features = np.concatenate([
        mel_mean,
        mel_std,
        mfcc_mean,
        np.array([centroid_norm * 2.0, zcr * 0.5], dtype=np.float64),
    ])
    norm = float(np.linalg.norm(features))
    if norm <= 1e-12 or not np.all(np.isfinite(features)):
        raise ValueError("Audio is completely silent; cannot extract voiceprint.")

    return (features / norm).tolist()


def is_neural_speaker_model_ready(model_path: Path | None = None) -> bool:
    target = model_path or NEURAL_SPEAKER_MODEL_PATH
    if not target.is_file() or target.stat().st_size < 1_000_000:
        return False
    try:
        import sherpa_onnx  # noqa: F401

        return True
    except ImportError:
        return False


def ensure_neural_speaker_model(model_path: Path | None = None) -> Path:
    """Ensure the 3D-Speaker CAM++ ONNX model is cached locally."""
    target = model_path or NEURAL_SPEAKER_MODEL_PATH
    if target.is_file() and target.stat().st_size >= 1_000_000:
        return target
    import urllib.request

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(".tmp")
    urllib.request.urlretrieve(NEURAL_SPEAKER_MODEL_URL, str(tmp_path))
    tmp_path.replace(target)
    return target


def _get_neural_extractor(model_path: Path):
    key = str(model_path.resolve())
    with _NEURAL_EXTRACTOR_LOCK:
        cached = _NEURAL_EXTRACTOR_CACHE.get(key)
        if cached is not None:
            return cached
        import sherpa_onnx

        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=key,
            num_threads=2,
            provider="cpu",
        )
        extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        _NEURAL_EXTRACTOR_CACHE[key] = extractor
        return extractor


def warmup_neural_speaker_model(model_path: Path | None = None) -> bool:
    """Preload the cached CAM++ speaker ONNX extractor to eliminate first-turn voice cold start."""
    target = model_path or NEURAL_SPEAKER_MODEL_PATH
    if not is_neural_speaker_model_ready(target):
        return False
    try:
        _get_neural_extractor(target)
        return True
    except Exception:
        return False


def extract_neural_wav_voiceprint(
    audio_bytes: bytes,
    model_path: Path | None = None,
) -> list[float]:
    """
    Extract an L2-normalized 512-dim VoxCeleb neural speaker embedding using
    sherpa-onnx + 3D-Speaker CAM++.
    """
    target = model_path or NEURAL_SPEAKER_MODEL_PATH
    if not target.is_file():
        raise RuntimeError(f"Neural speaker model not found at '{target}'.")

    signal, sample_rate = _decode_pcm_mono(audio_bytes)
    if sample_rate != 16000:
        x_old = np.linspace(0.0, 1.0, len(signal), dtype=np.float64)
        x_new = np.linspace(0.0, 1.0, max(1, int(len(signal) * 16000 / sample_rate)), dtype=np.float64)
        signal = np.interp(x_new, x_old, signal)

    signal = _highpass_speech_16k(signal, cutoff_hz=65.0)
    signal = _trim_outer_silence(signal, 16000, pad_seconds=0.12)

    # Require at least 0.20s of active speech so short commands ('Hey Brady', 'Yes') still work
    if len(signal) < 3200:
        raise ValueError("Spoken sample is too short (<0.20s active speech) for neural voiceprint.")

    signal = signal[: min(len(signal), 16000 * 6)]
    rms = float(np.sqrt(np.mean(signal * signal)))
    if rms <= 1e-6:
        raise ValueError("Audio is completely silent; cannot extract neural voiceprint.")
    signal = np.clip(signal * (0.08 / rms), -0.95, 0.95).astype(np.float32)

    extractor = _get_neural_extractor(target)
    with _NEURAL_INFER_LOCK:
        stream = extractor.create_stream()
        stream.accept_waveform(16000, signal)
        stream.input_finished()
        if not extractor.is_ready(stream):
            raise ValueError("Audio stream was insufficient for neural voiceprint extraction.")

        vec = np.asarray(extractor.compute(stream), dtype=np.float64)
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-12 or not np.all(np.isfinite(vec)):
        raise ValueError("Neural speaker extractor produced an invalid embedding.")
    return (vec / norm).tolist()


def cosine_similarity(vec_a: list[float] | np.ndarray, vec_b: list[float] | np.ndarray) -> float:
    if len(vec_a) != len(vec_b) or len(vec_a) == 0:
        raise ValueError("Voiceprint vector dimension mismatch.")
    a = np.asarray(vec_a, dtype=np.float64)
    b = np.asarray(vec_b, dtype=np.float64)
    norm_a = float(np.linalg.norm(a))
    norm_b = float(np.linalg.norm(b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return float(np.dot(a, b) / (norm_a * norm_b))


@dataclass(frozen=True)
class SpeakerAuthResult:
    verified: bool
    similarity: float
    reason: str
    reply_message: str = ""


class SpeakerAuthenticator:
    """Enrolls owner voiceprints and gates voice commands against unauthorized speakers."""

    def __init__(
        self,
        embedder: Callable[[bytes], list[float]] | None = None,
        threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
        fallback_passphrase: str | None = None,
        audit_logger: AuditLogger | None = None,
        neural_threshold: float = DEFAULT_NEURAL_THRESHOLD,
    ):
        self._explicit_embedder = embedder is not None
        self.embedder = embedder or extract_wav_voiceprint
        self.threshold = threshold
        self.neural_threshold = neural_threshold
        self.fallback_passphrase = fallback_passphrase
        self.audit = audit_logger or AuditLogger()
        self._owner_vec_cache: tuple[tuple[Any, ...], np.ndarray] | None = None

    def _invalidate_owner_cache(self) -> None:
        self._owner_vec_cache = None

    def _get_normalized_profile_vec(self, label: str, profile: dict) -> np.ndarray:
        emb = profile["embedding"]
        key = (
            os.environ.get("BRADY_DB_PATH", ""),
            label,
            profile.get("id"),
            profile.get("updated_at"),
            profile.get("sample_count"),
            len(emb),
        )
        if self._owner_vec_cache is not None and self._owner_vec_cache[0] == key:
            return self._owner_vec_cache[1]
        arr = np.asarray(emb, dtype=np.float64)
        norm = float(np.linalg.norm(arr))
        if norm > 1e-12:
            arr = arr / norm
        self._owner_vec_cache = (key, arr)
        return arr

    @classmethod
    def create_advanced(
        cls,
        threshold: float | None = None,
        fallback_passphrase: str | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> "SpeakerAuthenticator":
        """Build an authenticator preferring 512-dim CAM++ neural embeddings when available."""
        if is_neural_speaker_model_ready():
            return cls(
                embedder=extract_neural_wav_voiceprint,
                threshold=DEFAULT_SIMILARITY_THRESHOLD,
                fallback_passphrase=fallback_passphrase,
                audit_logger=audit_logger,
                neural_threshold=DEFAULT_NEURAL_THRESHOLD if threshold is None else threshold,
            )
        return cls(
            embedder=extract_wav_voiceprint,
            threshold=DEFAULT_SIMILARITY_THRESHOLD if threshold is None else threshold,
            fallback_passphrase=fallback_passphrase,
            audit_logger=audit_logger,
            neural_threshold=DEFAULT_NEURAL_THRESHOLD if threshold is None else threshold,
        )

    def active_engine_label(self) -> str:
        return "neural_campplus_512" if self.embedder is extract_neural_wav_voiceprint else "acoustic_mel_mfcc_62"

    def has_enrolled_profile(self, label: str = "owner") -> bool:
        return SpeakerProfileRepository.get_profile(label=label) is not None

    def delete_profile(self, label: str = "owner") -> bool:
        """Delete an enrolled speaker profile and record the action in audit logs."""
        deleted = SpeakerProfileRepository.delete_profile(label=label)
        self._invalidate_owner_cache()
        self.audit.record(
            "speaker_auth",
            "SENSITIVE",
            "allowed",
            {"label": label, "action": "delete_profile"},
            "deleted" if deleted else "not_found",
        )
        return deleted

    def get_status(self, label: str = "owner") -> dict:
        profile = SpeakerProfileRepository.get_profile(label=label)
        total_profiles = SpeakerProfileRepository.count_profiles()
        if profile is None:
            active_engine = self.active_engine_label()
            eff_thresh = self.neural_threshold if active_engine == "neural_campplus_512" else self.threshold
            return {
                "enrolled": False,
                "label": label,
                "engine": active_engine,
                "single_voiceprint_only": True,
                "profile_count": total_profiles,
                "max_profiles": 1,
                "sample_count": 0,
                "embedding_dim": 0,
                "threshold": eff_thresh,
                "updated_at": None,
            }
        dim = len(profile["embedding"])
        engine = "neural_campplus_512" if dim == 512 else "acoustic_mel_mfcc_62"
        use_auto_neural = (
            not self._explicit_embedder or self.embedder in (extract_wav_voiceprint, extract_neural_wav_voiceprint)
        )
        eff_thresh = self.neural_threshold if (use_auto_neural and dim == 512) else self.threshold
        return {
            "enrolled": True,
            "label": label,
            "engine": engine,
            "single_voiceprint_only": True,
            "profile_count": total_profiles,
            "max_profiles": 1,
            "sample_count": profile["sample_count"],
            "embedding_dim": dim,
            "threshold": eff_thresh,
            "updated_at": profile.get("updated_at"),
        }

    def enroll_owner(
        self,
        samples: list[bytes],
        label: str = "owner",
        passphrase: str | None = None,
        verify_existing: bool = True,
    ) -> dict:
        clean_label = (label or "").strip() or "owner"
        if clean_label != "owner":
            self.audit.record("speaker_auth", "SENSITIVE", "blocked", {"label": clean_label}, "single_voiceprint_only")
            raise PermissionError("Only 1 owner voiceprint ('owner') is allowed.")
        if not samples:
            raise ValueError("At least one audio sample is required for enrollment.")

        if verify_existing and self.has_enrolled_profile("owner"):
            existing_check = self.verify_speaker(samples[0], label="owner", passphrase=passphrase)
            if not existing_check.verified:
                self.audit.record(
                    "speaker_auth",
                    "SENSITIVE",
                    "blocked",
                    {"similarity": round(existing_check.similarity, 3)},
                    "unauthorized_reenroll",
                )
                raise PermissionError(
                    "Only 1 voiceprint is allowed and existing owner verification failed."
                )

        vectors = [self.embedder(sample) for sample in samples]
        dim = len(vectors[0])
        if any(len(v) != dim for v in vectors):
            raise ValueError("Inconsistent voiceprint dimensions during enrollment.")

        pair_scores: list[float] = []
        for i in range(len(vectors)):
            for j in range(i + 1, len(vectors)):
                pair_scores.append(cosine_similarity(vectors[i], vectors[j]))

        averaged = [sum(vec[i] for vec in vectors) / len(vectors) for i in range(dim)]
        norm = math.sqrt(sum(x * x for x in averaged))
        normalized = [x / norm for x in averaged] if norm > 1e-12 else averaged

        profile_id = SpeakerProfileRepository.upsert_profile(
            label="owner",
            embedding=normalized,
            sample_count=len(samples),
        )
        self._invalidate_owner_cache()
        eff_thresh = self.neural_threshold if dim == 512 else self.threshold
        return {
            "enrolled": True,
            "profile_id": profile_id,
            "single_voiceprint_only": True,
            "profile_count": SpeakerProfileRepository.count_profiles(),
            "sample_count": len(samples),
            "embedding_dim": dim,
            "engine": "neural_campplus_512" if dim == 512 else "acoustic_mel_mfcc_62",
            "threshold": eff_thresh,
            "consistency_min": round(min(pair_scores), 3) if pair_scores else 1.0,
            "consistency_mean": round(sum(pair_scores) / len(pair_scores), 3) if pair_scores else 1.0,
        }

    def verify_speaker(
        self,
        audio_bytes: bytes,
        label: str = "owner",
        passphrase: str | None = None,
        threshold_override: float | None = None,
    ) -> SpeakerAuthResult:
        if not isinstance(audio_bytes, (bytes, bytearray)) or not audio_bytes:
            raise ValueError("Audio bytes cannot be empty.")

        if (
            self.fallback_passphrase
            and isinstance(passphrase, str)
            and secrets.compare_digest(passphrase.strip(), self.fallback_passphrase)
        ):
            self.audit.record("speaker_auth", "SENSITIVE", "allowed", {"method": "passphrase"}, "verified")
            return SpeakerAuthResult(verified=True, similarity=1.0, reason="Verified via fallback passphrase.")

        profile = SpeakerProfileRepository.get_profile(label=label)
        if profile is None:
            self.audit.record("speaker_auth", "SENSITIVE", "blocked", {"label": label}, "no_enrolled_profile")
            return SpeakerAuthResult(
                verified=False,
                similarity=0.0,
                reason="No enrolled owner voiceprint found.",
                reply_message=UNKNOWN_SPEAKER_REPLY,
            )

        stored_dim = len(profile["embedding"])
        active_embedder = self.embedder
        active_threshold = self.threshold

        # Auto-match embedder to stored profile dimension when using default embedder
        if not self._explicit_embedder or self.embedder in (extract_wav_voiceprint, extract_neural_wav_voiceprint):
            if stored_dim == 512 and is_neural_speaker_model_ready():
                active_embedder = extract_neural_wav_voiceprint
                active_threshold = self.neural_threshold
            elif stored_dim == 62:
                active_embedder = extract_wav_voiceprint

        incoming = active_embedder(audio_bytes)
        if len(incoming) != stored_dim:
            self.audit.record(
                "speaker_auth",
                "SENSITIVE",
                "blocked",
                {"reason": "dimension_mismatch"},
                "re_enroll_required",
            )
            return SpeakerAuthResult(
                verified=False,
                similarity=0.0,
                reason="Enrolled voiceprint format is outdated; please re-enroll with /enroll.",
                reply_message=UNKNOWN_SPEAKER_REPLY,
            )

        owner_vec = self._get_normalized_profile_vec(label, profile)
        incoming_arr = np.asarray(incoming, dtype=np.float64)
        in_norm = float(np.linalg.norm(incoming_arr))
        if in_norm <= 1e-12:
            score = 0.0
        else:
            score = float(np.dot(incoming_arr / in_norm, owner_vec))
        if threshold_override is not None:
            active_threshold = max(0.20, min(0.99, float(threshold_override)))

        if score >= active_threshold:
            self.audit.record(
                "speaker_auth",
                "SENSITIVE",
                "allowed",
                {"similarity": round(score, 3), "dim": stored_dim, "threshold": round(active_threshold, 3)},
                "verified",
            )
            return SpeakerAuthResult(
                verified=True,
                similarity=score,
                reason="Speaker voiceprint matched.",
            )

        self.audit.record(
            "speaker_auth",
            "SENSITIVE",
            "blocked",
            {"similarity": round(score, 3), "dim": stored_dim, "threshold": round(active_threshold, 3)},
            "speaker_mismatch",
        )
        return SpeakerAuthResult(
            verified=False,
            similarity=score,
            reason=f"Speaker similarity {score:.2f} below threshold {active_threshold:.2f}.",
            reply_message=UNKNOWN_SPEAKER_REPLY,
        )
