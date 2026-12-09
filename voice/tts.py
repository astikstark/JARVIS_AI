"""Streaming British-accent Piper TTS (`en_GB-alan-medium`) piped to WASAPI PCM buffer."""

from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

import numpy as np

from config import JarvisConfig
from voice.audio_io import AudioOutputPlayer

logger = logging.getLogger("jarvis.tts")


class PiperStreamingTTS:
    """Pre-warmed Piper TTS engine streaming raw PCM chunks with instant barge-in."""

    def __init__(
        self,
        config: JarvisConfig,
        output_player: Optional[AudioOutputPlayer] = None,
        voice: Optional[Any] = None,
    ) -> None:
        self.config = config
        self.output_player = output_player
        self._voice = voice
        self.sample_rate = 22050
        self._text_queue: queue.Queue[Optional[str]] = queue.Queue()
        self._cancel_event = threading.Event()
        self._running = threading.Event()
        self._synthesizing = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

    @property
    def is_busy(self) -> bool:
        """True while clauses are queued, synthesizing, or playing back."""
        playing = self.output_player.is_playing if self.output_player is not None else False
        return playing or self._synthesizing.is_set() or (not self._text_queue.empty())

    def _resolve_voice_files(self) -> tuple[Path, Path]:
        self.config.piper_dir.mkdir(parents=True, exist_ok=True)
        voice_name = self.config.tts_voice
        model_path = self.config.piper_dir / f"{voice_name}.onnx"
        config_path = self.config.piper_dir / f"{voice_name}.onnx.json"

        if not model_path.is_file() or not config_path.is_file():
            logger.info("Downloading Piper voice '%s' to %s...", voice_name, self.config.piper_dir)
            from piper_tts.download_voices import download_voice  # type: ignore

            resolved_name = download_voice(voice_name, self.config.piper_dir)
            model_path = self.config.piper_dir / f"{resolved_name}.onnx"
            config_path = self.config.piper_dir / f"{resolved_name}.onnx.json"
        return model_path, config_path

    def load(self) -> None:
        """Load Piper ONNX voice model into memory."""
        if self._voice is not None:
            return
        from piper_tts import PiperVoice  # type: ignore

        model_path, config_path = self._resolve_voice_files()
        self._voice = PiperVoice.load(
            model_path=model_path,
            config_path=config_path,
            use_cuda=self.config.tts_use_cuda,
        )
        cfg = getattr(self._voice, "config", None)
        if cfg and getattr(cfg, "sample_rate", None):
            self.sample_rate = int(cfg.sample_rate)
            if self.output_player is not None:
                self.output_player.source_rate = self.sample_rate
        logger.info("Loaded Piper TTS voice '%s' (rate=%dHz).", self.config.tts_voice, self.sample_rate)

    def warmup(self) -> float:
        """Pre-warm Piper voice phonemizer and ONNX graph."""
        t0 = time.perf_counter()
        self.load()
        _ = list(self.synthesize_pcm_chunks("Ready."))
        elapsed = (time.perf_counter() - t0) * 1000.0
        logger.info("Piper TTS pre-warmed in %.1fms.", elapsed)
        return elapsed

    def synthesize_pcm_chunks(
        self,
        text: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> Iterator[tuple[np.ndarray, int]]:
        """Yield raw int16 numpy PCM chunks directly from Piper synthesis."""
        if not text or not text.strip():
            return
        if self._voice is None:
            self.load()

        from piper_tts import SynthesisConfig  # type: ignore

        syn_cfg = SynthesisConfig(length_scale=self.config.tts_length_scale)
        for chunk in self._voice.synthesize(text.strip(), syn_config=syn_cfg):
            if cancel_event is not None and cancel_event.is_set():
                break
            if self._cancel_event.is_set():
                break
            pcm = np.asarray(chunk.audio_int16_array, dtype=np.int16)
            sr = int(getattr(chunk, "sample_rate", self.sample_rate) or self.sample_rate)
            yield pcm, sr

    def start_worker(self) -> None:
        if self._running.is_set():
            return
        self._running.set()
        self._worker_thread = threading.Thread(target=self._worker_loop, name="JarvisTTSWorker", daemon=True)
        self._worker_thread.start()

    def stop_worker(self) -> None:
        self._running.clear()
        self.interrupt()
        self._text_queue.put(None)
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=1.5)
            self._worker_thread = None

    def enqueue_clause(self, clause: str) -> None:
        """Queue a completed clause/sentence for immediate synthesis & playback."""
        if not clause or not clause.strip():
            return
        if not self._running.is_set():
            self.start_worker()
        self._cancel_event.clear()
        self._text_queue.put(clause.strip())

    def speak_blocking(self, text: str, cancel_event: Optional[threading.Event] = None) -> bool:
        """Synthesize and stream text immediately, waiting for playback completion."""
        if not text or not text.strip():
            return True
        self._cancel_event.clear()
        for pcm, sr in self.synthesize_pcm_chunks(text, cancel_event=cancel_event):
            if self._cancel_event.is_set() or (cancel_event and cancel_event.is_set()):
                return False
            if self.output_player is not None:
                self.output_player.enqueue_pcm16(pcm, sample_rate=sr)
        if self.output_player is not None:
            self.output_player.wait_until_done(timeout=15.0)
        return not self._cancel_event.is_set()

    def interrupt(self) -> float:
        """Immediately cancel queued synthesis and flush audio buffer (<10ms)."""
        t0 = time.perf_counter()
        self._cancel_event.set()
        while True:
            try:
                self._text_queue.get_nowait()
                self._text_queue.task_done()
            except queue.Empty:
                break
        if self.output_player is not None:
            self.output_player.flush()
        return (time.perf_counter() - t0) * 1000.0

    def wait_idle(self, timeout: Optional[float] = None) -> None:
        self._text_queue.join()
        if self.output_player is not None:
            self.output_player.wait_until_done(timeout=timeout)

    def _worker_loop(self) -> None:
        while self._running.is_set():
            try:
                clause = self._text_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if clause is None:
                self._text_queue.task_done()
                break
            try:
                if not self._cancel_event.is_set():
                    self._synthesizing.set()
                    for pcm, sr in self.synthesize_pcm_chunks(clause):
                        if self._cancel_event.is_set():
                            break
                        if self.output_player is not None:
                            self.output_player.enqueue_pcm16(pcm, sample_rate=sr)
                    # Brief inter-sentence pause if configured and not interrupted
                    if not self._cancel_event.is_set() and self.config.tts_sentence_silence_ms > 0 and self.output_player is not None:
                        pad = np.zeros(int(self.sample_rate * (self.config.tts_sentence_silence_ms / 1000.0)), dtype=np.int16)
                        self.output_player.enqueue_pcm16(pad, sample_rate=self.sample_rate)
            except Exception as exc:
                logger.error("TTS synthesis error: %s", exc)
            finally:
                self._synthesizing.clear()
                self._text_queue.task_done()
