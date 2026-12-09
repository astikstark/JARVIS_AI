"""CUDA-accelerated streaming STT using faster-whisper (`distil-large-v3` / `small.en`)."""

from __future__ import annotations

import logging
import os
import site
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import numpy as np

from config import JarvisConfig

logger = logging.getLogger("jarvis.stt")

_DLL_HANDLES: list[Any] = []


def register_cuda_dll_directories() -> list[str]:
    """Ensure Windows can find pip-installed NVIDIA cuBLAS/cuDNN DLLs inside venv."""
    added: list[str] = []
    if sys.platform != "win32" or not hasattr(os, "add_dll_directory"):
        return added

    search_roots = list(site.getsitepackages()) + [str(Path(sys.prefix) / "Lib" / "site-packages")]
    for root in search_roots:
        nvidia_dir = Path(root) / "nvidia"
        if not nvidia_dir.is_dir():
            continue
        for bin_dir in nvidia_dir.glob("*/bin"):
            if bin_dir.is_dir():
                try:
                    _DLL_HANDLES.append(os.add_dll_directory(str(bin_dir)))
                    os.environ["PATH"] = f"{bin_dir};{os.environ.get('PATH', '')}"
                    added.append(str(bin_dir))
                except Exception:
                    pass
    return added


@dataclass
class STTResult:
    """Output of a single transcription pass."""

    text: str
    latency_ms: float
    language: str = "en"
    language_probability: float = 1.0
    device_used: str = "cuda"


class CudaWhisperSTT:
    """Pre-warmed faster-whisper STT engine targeting sub-150ms GPU transcription."""

    def __init__(self, config: JarvisConfig, model: Optional[Any] = None) -> None:
        self.config = config
        self._model = model
        self.active_device = config.stt_device
        self.active_compute_type = config.stt_compute_type

    def load(self) -> None:
        """Load WhisperModel into NVIDIA CUDA VRAM (with clean CPU fallback if DLLs missing)."""
        if self._model is not None:
            return
        register_cuda_dll_directories()
        self.config.whisper_dir.mkdir(parents=True, exist_ok=True)

        from faster_whisper import WhisperModel  # type: ignore

        model_tag = self.config.stt_model.replace("/", "--")
        local_only = any(self.config.whisper_dir.glob(f"models--*{model_tag}*/snapshots/*/model.bin"))

        try:
            self._model = WhisperModel(
                self.config.stt_model,
                device=self.config.stt_device,
                compute_type=self.config.stt_compute_type,
                download_root=str(self.config.whisper_dir),
                local_files_only=local_only,
            )
            self.active_device = self.config.stt_device
            self.active_compute_type = self.config.stt_compute_type
            logger.info(
                "Loaded faster-whisper '%s' on %s (%s).",
                self.config.stt_model,
                self.active_device,
                self.active_compute_type,
            )
        except Exception as exc:
            if self.config.stt_device != "cpu":
                logger.warning(
                    "CUDA STT load failed (%s); falling back to CPU int8. "
                    "Install nvidia-cublas-cu12 & nvidia-cudnn-cu12 via setup_windows.ps1 for GPU acceleration.",
                    exc,
                )
                self._model = WhisperModel(
                    self.config.stt_model,
                    device="cpu",
                    compute_type="int8",
                    download_root=str(self.config.whisper_dir),
                )
                self.active_device = "cpu"
                self.active_compute_type = "int8"
            else:
                raise

    def warmup(self) -> float:
        """Pre-warm GPU kernels by transcribing 0.5s of silence. Returns warmup ms."""
        t0 = time.perf_counter()
        self.load()
        silence = np.zeros(int(self.config.sample_rate * 0.5), dtype=np.float32)
        try:
            segments, _ = self._model.transcribe(
                silence,
                beam_size=self.config.stt_beam_size,
                language=self.config.stt_language,
                vad_filter=False,
                condition_on_previous_text=False,
                without_timestamps=True,
            )
            _ = list(segments)
        except Exception as exc:
            # Some Windows machines lack cublas64_12.dll until runtime transcription runs
            if self.active_device != "cpu":
                logger.warning("CUDA STT inference failed during warmup (%s); switching to CPU int8.", exc)
                from faster_whisper import WhisperModel  # type: ignore

                self._model = WhisperModel(
                    self.config.stt_model,
                    device="cpu",
                    compute_type="int8",
                    download_root=str(self.config.whisper_dir),
                )
                self.active_device = "cpu"
                self.active_compute_type = "int8"
                segments, _ = self._model.transcribe(
                    silence,
                    beam_size=self.config.stt_beam_size,
                    language=self.config.stt_language,
                    vad_filter=False,
                    without_timestamps=True,
                )
                _ = list(segments)
            else:
                raise

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        logger.info("STT pre-warmed on %s in %.1fms.", self.active_device, elapsed_ms)
        return elapsed_ms

    def transcribe(self, audio_16k: np.ndarray) -> STTResult:
        """Transcribe a 16 kHz mono float32 utterance directly from RAM."""
        if self._model is None:
            self.load()

        arr = np.asarray(audio_16k, dtype=np.float32).reshape(-1)
        if len(arr) < 1600:  # < 100ms audio is noise
            return STTResult(text="", latency_ms=0.0, device_used=self.active_device)

        t0 = time.perf_counter()
        segments, info = self._model.transcribe(
            arr,
            beam_size=self.config.stt_beam_size,
            language=self.config.stt_language,
            vad_filter=False,
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        text = " ".join(seg.text.strip() for seg in segments if getattr(seg, "text", "").strip()).strip()
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return STTResult(
            text=text,
            latency_ms=latency_ms,
            language=getattr(info, "language", self.config.stt_language) or self.config.stt_language,
            language_probability=float(getattr(info, "language_probability", 1.0) or 1.0),
            device_used=self.active_device,
        )
