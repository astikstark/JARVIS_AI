"""WASAPI low-latency audio I/O, ring buffer, 350ms Silero VAD, and <50ms hardware barge-in."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
import sounddevice as sd
import torch

from config import JarvisConfig

logger = logging.getLogger("jarvis.audio")


class AudioRingBuffer:
    """Thread-safe circular float32 buffer for zero-clipping pre-roll audio capture."""

    def __init__(self, capacity_samples: int) -> None:
        self.capacity = max(1, int(capacity_samples))
        self._buf = np.zeros(self.capacity, dtype=np.float32)
        self._write_pos = 0
        self._size = 0
        self._lock = threading.Lock()

    def write(self, samples: np.ndarray) -> None:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        n = len(arr)
        if n == 0:
            return
        with self._lock:
            if n >= self.capacity:
                self._buf[:] = arr[-self.capacity :]
                self._write_pos = 0
                self._size = self.capacity
                return
            end = self._write_pos + n
            if end <= self.capacity:
                self._buf[self._write_pos : end] = arr
            else:
                first = self.capacity - self._write_pos
                self._buf[self._write_pos :] = arr[:first]
                self._buf[: n - first] = arr[first:]
            self._write_pos = end % self.capacity
            self._size = min(self.capacity, self._size + n)

    def read_all(self) -> np.ndarray:
        """Return all stored samples in chronological order."""
        with self._lock:
            if self._size == 0:
                return np.empty(0, dtype=np.float32)
            if self._size < self.capacity:
                return self._buf[: self._size].copy()
            return np.concatenate((self._buf[self._write_pos :], self._buf[: self._write_pos])).copy()

    def read_last(self, n_samples: int) -> np.ndarray:
        data = self.read_all()
        if n_samples <= 0 or len(data) <= n_samples:
            return data
        return data[-n_samples:]

    def clear(self) -> None:
        with self._lock:
            self._buf.fill(0.0)
            self._write_pos = 0
            self._size = 0


def resample_audio(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Fast linear-interpolation resampler for real-time 32ms audio frames."""
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if src_rate == dst_rate or len(arr) == 0:
        return arr
    dst_len = max(1, int(round(len(arr) * (dst_rate / float(src_rate)))))
    x_old = np.linspace(0.0, 1.0, num=len(arr), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
    return np.interp(x_new, x_old, arr).astype(np.float32)


def find_wasapi_defaults() -> tuple[Optional[int], Optional[int]]:
    """Locate default WASAPI input and output device indices on Windows."""
    try:
        hostapis = sd.query_hostapis()
        for api in hostapis:
            if "wasapi" in api.get("name", "").lower():
                in_idx = api.get("default_input_device", -1)
                out_idx = api.get("default_output_device", -1)
                return (in_idx if in_idx >= 0 else None, out_idx if out_idx >= 0 else None)
    except Exception:
        pass
    return None, None


def resolve_wasapi_device(configured: Optional[int | str], kind: str = "input") -> Optional[int]:
    """Resolve a configured device index or name to a valid WASAPI device, falling back cleanly."""
    default_in, default_out = find_wasapi_defaults()
    fallback = default_in if kind == "input" else default_out
    chan_key = "max_input_channels" if kind == "input" else "max_output_channels"

    if configured is None or configured == "":
        return fallback

    try:
        hostapis = sd.query_hostapis()
        wasapi_idx = next((i for i, h in enumerate(hostapis) if "wasapi" in h.get("name", "").lower()), None)
        devices = list(sd.query_devices())
    except Exception:
        return fallback

    if isinstance(configured, int):
        if 0 <= configured < len(devices):
            dev = devices[configured]
            if dev.get(chan_key, 0) > 0 and (wasapi_idx is None or dev.get("hostapi") == wasapi_idx):
                return configured
        logger.warning(
            "Configured WASAPI %s device index %s is invalid or shifted; using default WASAPI device %s.",
            kind,
            configured,
            fallback,
        )
        return fallback

    needle = str(configured).strip().lower()
    for idx, dev in enumerate(devices):
        if (wasapi_idx is None or dev.get("hostapi") == wasapi_idx) and dev.get(chan_key, 0) > 0:
            if needle in (dev.get("name") or "").lower():
                return idx
    logger.warning("Configured WASAPI %s device '%s' not found; using default device %s.", kind, configured, fallback)
    return fallback


def list_wasapi_devices() -> list[dict]:
    """Return available WASAPI audio devices for calibration."""
    result: list[dict] = []
    try:
        hostapis = sd.query_hostapis()
        wasapi_idx = next((i for i, h in enumerate(hostapis) if "wasapi" in h.get("name", "").lower()), None)
        for idx, dev in enumerate(sd.query_devices()):
            if wasapi_idx is None or dev.get("hostapi") == wasapi_idx:
                result.append(
                    {
                        "index": idx,
                        "name": dev.get("name"),
                        "max_input_channels": dev.get("max_input_channels", 0),
                        "max_output_channels": dev.get("max_output_channels", 0),
                        "default_samplerate": dev.get("default_samplerate", 48000),
                    }
                )
    except Exception as exc:
        logger.warning("Failed to list audio devices: %s", exc)
    return result


@dataclass
class VADFrameEvent:
    """Single 32ms frame evaluation from Silero VAD."""

    speech_prob: float
    rms_energy: float
    event: Optional[str] = None  # "start", "end", or None


class SileroVADTracker:
    """Single-pass Silero VAD wrapper tuned for 350ms end-of-speech turn detection."""

    def __init__(self, config: JarvisConfig, model: Optional[object] = None) -> None:
        self.config = config
        self.sampling_rate = config.sample_rate
        self.threshold = config.vad_threshold
        self.neg_threshold = config.vad_neg_threshold
        self.min_silence_samples = int((config.vad_silence_ms / 1000.0) * self.sampling_rate)
        self.speech_pad_samples = int((config.vad_speech_pad_ms / 1000.0) * self.sampling_rate)
        self._model = model
        self._triggered = False
        self._temp_end = 0
        self._current_sample = 0

    def warmup(self) -> None:
        """Load Silero VAD into memory and run a dummy 512-sample pass."""
        if self._model is None:
            from silero_vad import load_silero_vad  # type: ignore

            self._model = load_silero_vad(onnx=self.config.use_onnx_vad)
        dummy = torch.zeros(self.config.vad_frame_samples, dtype=torch.float32)
        with torch.no_grad():
            _ = float(self._model(dummy, self.sampling_rate).item())  # type: ignore[operator]
        self.reset()
        logger.info("Silero VAD pre-warmed (onnx=%s, silence_ms=%d).", self.config.use_onnx_vad, self.config.vad_silence_ms)

    def reset(self) -> None:
        self._triggered = False
        self._temp_end = 0
        self._current_sample = 0
        if self._model is not None and hasattr(self._model, "reset_states"):
            try:
                self._model.reset_states()  # type: ignore[attr-defined]
            except Exception:
                pass

    @property
    def is_speaking(self) -> bool:
        return self._triggered

    def process_frame(self, frame_16k: np.ndarray) -> VADFrameEvent:
        """Evaluate one 512-sample (32ms) float32 frame at 16 kHz."""
        if self._model is None:
            self.warmup()

        arr = np.asarray(frame_16k, dtype=np.float32).reshape(-1)
        rms = float(np.sqrt(np.mean(np.square(arr)))) if len(arr) else 0.0
        self._current_sample += len(arr)

        tensor = torch.from_numpy(arr)
        with torch.no_grad():
            prob = float(self._model(tensor, self.sampling_rate).item())  # type: ignore[operator]

        evt: Optional[str] = None
        if prob >= self.threshold and self._temp_end:
            self._temp_end = 0

        if prob >= self.threshold and not self._triggered:
            self._triggered = True
            evt = "start"
        elif prob < self.neg_threshold and self._triggered:
            if not self._temp_end:
                self._temp_end = max(1, self._current_sample - len(arr))
            if (self._current_sample - self._temp_end) >= self.min_silence_samples:
                self._temp_end = 0
                self._triggered = False
                evt = "end"

        return VADFrameEvent(speech_prob=prob, rms_energy=rms, event=evt)


class AudioOutputPlayer:
    """Streaming WASAPI PCM output buffer with <20ms flush for hardware barge-in."""

    def __init__(self, config: JarvisConfig, sample_rate: int = 22050) -> None:
        self.config = config
        self.source_rate = sample_rate
        self._stream_rate = sample_rate
        self._stream_channels = 1
        self._queue: deque[np.ndarray] = deque()
        self._current: Optional[np.ndarray] = None
        self._offset = 0
        self._lock = threading.Lock()
        self._stream: Optional[sd.OutputStream] = None
        self._speaking_event = threading.Event()
        self._idle_event = threading.Event()
        self._idle_event.set()

    @property
    def is_playing(self) -> bool:
        return self._speaking_event.is_set()

    def start(self) -> None:
        """Open low-latency WASAPI output stream."""
        if self._stream is not None:
            return
        dev = resolve_wasapi_device(self.config.output_device, "output")

        # Prefer WASAPI shared low-latency auto_convert at native Piper rate (22050Hz)
        attempts = [
            (self.source_rate, 1, sd.WasapiSettings(exclusive=False, auto_convert=True)),
            (48000, 2, sd.WasapiSettings(exclusive=False, auto_convert=True)),
            (self.source_rate, 1, None),
        ]
        last_err: Optional[Exception] = None
        for rate, ch, extra in attempts:
            try:
                stream = sd.OutputStream(
                    samplerate=rate,
                    channels=ch,
                    dtype="int16",
                    device=dev,
                    blocksize=int(rate * 0.02),  # 20ms block for rapid flush
                    latency="low",
                    extra_settings=extra,
                    callback=self._audio_callback,
                )
                stream.start()
                self._stream = stream
                self._stream_rate = rate
                self._stream_channels = ch
                logger.info("WASAPI output stream opened (device=%s, rate=%d, ch=%d).", dev, rate, ch)
                return
            except Exception as exc:
                last_err = exc
        logger.warning("Could not open audio output stream: %s", last_err)

    def _audio_callback(self, outdata: np.ndarray, frames: int, _time_info, _status) -> None:
        out = np.zeros((frames, self._stream_channels), dtype=np.int16)
        written = 0

        with self._lock:
            while written < frames:
                if self._current is None:
                    if not self._queue:
                        break
                    self._current = self._queue.popleft()
                    self._offset = 0
                avail = len(self._current) - self._offset
                if avail <= 0:
                    self._current = None
                    continue
                take = min(frames - written, avail)
                chunk = self._current[self._offset : self._offset + take]
                if self._stream_channels == 1:
                    out[written : written + take, 0] = chunk
                else:
                    out[written : written + take, :] = chunk[:, None]
                self._offset += take
                written += take
                if self._offset >= len(self._current):
                    self._current = None
                    self._offset = 0

            has_more = self._current is not None or bool(self._queue)
            if not has_more and written == 0:
                self._speaking_event.clear()
                self._idle_event.set()

        outdata[:] = out

    def enqueue_pcm16(self, pcm_int16: np.ndarray, sample_rate: Optional[int] = None) -> None:
        """Push raw int16 mono PCM chunk directly into the output playback buffer."""
        arr = np.asarray(pcm_int16, dtype=np.int16).reshape(-1)
        if len(arr) == 0:
            return
        src_rate = sample_rate or self.source_rate
        if src_rate != self._stream_rate:
            float_res = resample_audio(arr.astype(np.float32) / 32768.0, src_rate, self._stream_rate)
            arr = np.clip(float_res * 32767.0, -32768, 32767).astype(np.int16)

        with self._lock:
            self._queue.append(arr)
            self._speaking_event.set()
            self._idle_event.clear()

    def flush(self) -> float:
        """Immediately flush queued audio output for <50ms barge-in. Returns flush latency in ms."""
        t0 = time.perf_counter()
        with self._lock:
            self._queue.clear()
            self._current = None
            self._offset = 0
            self._speaking_event.clear()
            self._idle_event.set()
        return (time.perf_counter() - t0) * 1000.0

    def wait_until_done(self, timeout: Optional[float] = None) -> bool:
        return self._idle_event.wait(timeout=timeout)

    def stop(self) -> None:
        self.flush()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


class WASAPIAudioPipeline:
    """Full-duplex WASAPI mic capture + 350ms Silero VAD + <50ms barge-in controller."""

    def __init__(
        self,
        config: JarvisConfig,
        vad: Optional[SileroVADTracker] = None,
        output_player: Optional[AudioOutputPlayer] = None,
        on_utterance: Optional[Callable[[np.ndarray], None]] = None,
        on_barge_in: Optional[Callable[[], None]] = None,
        on_vad_frame: Optional[Callable[[VADFrameEvent], None]] = None,
        is_tts_busy: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.config = config
        self.vad = vad or SileroVADTracker(config)
        self.output_player = output_player or AudioOutputPlayer(config)
        self.on_utterance = on_utterance
        self.on_barge_in = on_barge_in
        self.on_vad_frame = on_vad_frame
        self.is_tts_busy = is_tts_busy
        self._vad_frame_counter = 0
        self._was_playing = False
        self._echo_cooldown_until = 0.0
        self.echo_cooldown_s = 0.28

        pre_roll_samples = int((config.pre_roll_ms / 1000.0) * config.sample_rate)
        self.ring_buffer = AudioRingBuffer(max(pre_roll_samples, config.vad_frame_samples * 8))

        self._raw_frame_queue: deque[np.ndarray] = deque(maxlen=256)
        self._raw_cond = threading.Condition()
        self._speech_frames: list[np.ndarray] = []
        self._barge_in_hits = 0
        self._input_rate = config.sample_rate
        self._input_channels = 1
        self._stream: Optional[sd.InputStream] = None
        self._running = threading.Event()
        self._listening_paused = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

    def _mic_callback(self, indata: np.ndarray, _frames: int, _time_info, status) -> None:
        if status:
            logger.debug("Audio input status: %s", status)
        # Convert to mono float32 and resample to 16 kHz if needed
        mono = indata.mean(axis=1) if indata.ndim == 2 and indata.shape[1] > 1 else indata.reshape(-1)
        mono_f32 = np.asarray(mono, dtype=np.float32)
        if self._input_rate != self.config.sample_rate:
            mono_f32 = resample_audio(mono_f32, self._input_rate, self.config.sample_rate)
        with self._raw_cond:
            self._raw_frame_queue.append(mono_f32)
            self._raw_cond.notify()

    def _open_input_stream(self) -> sd.InputStream:
        dev = resolve_wasapi_device(self.config.input_device, "input")

        native_rate = int(sd.query_devices(dev, "input").get("default_samplerate", 48000)) if dev is not None else 48000
        native_ch = min(2, max(1, int(sd.query_devices(dev, "input").get("max_input_channels", 1)))) if dev is not None else 1

        candidates: list[tuple[int, int, Optional[sd.WasapiSettings]]] = []
        if self.config.wasapi_exclusive:
            candidates.append((self.config.sample_rate, 1, sd.WasapiSettings(exclusive=True)))
            candidates.append((native_rate, native_ch, sd.WasapiSettings(exclusive=True)))
        candidates.append((self.config.sample_rate, 1, sd.WasapiSettings(exclusive=False, auto_convert=True)))
        candidates.append((native_rate, native_ch, sd.WasapiSettings(exclusive=False, auto_convert=True)))
        candidates.append((self.config.sample_rate, 1, None))

        last_err: Optional[Exception] = None
        for rate, ch, extra in candidates:
            try:
                block = max(128, int(round(self.config.vad_frame_samples * (rate / self.config.sample_rate))))
                stream = sd.InputStream(
                    samplerate=rate,
                    channels=ch,
                    dtype="float32",
                    device=dev,
                    blocksize=block,
                    latency="low",
                    extra_settings=extra,
                    callback=self._mic_callback,
                )
                stream.start()
                self._input_rate = rate
                self._input_channels = ch
                mode = "WASAPI-exclusive" if (extra and getattr(extra, "exclusive", False)) else "WASAPI-shared"
                logger.info("Mic stream opened (%s, device=%s, rate=%d, ch=%d).", mode, dev, rate, ch)
                return stream
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"Unable to open WASAPI input stream: {last_err}")

    def start(self) -> None:
        if self._running.is_set():
            return
        self.vad.warmup()
        self.output_player.start()
        self._stream = self._open_input_stream()
        self._running.set()
        self._worker_thread = threading.Thread(target=self._process_loop, name="JarvisAudioLoop", daemon=True)
        self._worker_thread.start()

    def stop(self) -> None:
        self._running.clear()
        with self._raw_cond:
            self._raw_cond.notify_all()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=1.5)
            self._worker_thread = None
        self.output_player.stop()

    def pause_listening(self, paused: bool) -> None:
        if paused:
            self._listening_paused.set()
        else:
            self._listening_paused.clear()

    def _trigger_barge_in(self) -> None:
        """Immediately flush audio output and notify daemon/agent to cancel LLM."""
        flush_ms = self.output_player.flush()
        logger.info("Hardware barge-in triggered (output flushed in %.2fms).", flush_ms)
        if self.on_barge_in:
            try:
                self.on_barge_in()
            except Exception as exc:
                logger.debug("Barge-in callback error: %s", exc)

    def feed_audio_for_test(self, samples_16k: np.ndarray) -> None:
        """Deterministic injection hook for unit/integration testing without mic hardware."""
        arr = np.asarray(samples_16k, dtype=np.float32).reshape(-1)
        self._consume_16k_samples(arr, np.empty(0, dtype=np.float32))

    def _consume_16k_samples(self, pending: np.ndarray, leftover: np.ndarray) -> np.ndarray:
        combined = np.concatenate((leftover, pending)) if len(leftover) else pending
        frame_len = self.config.vad_frame_samples
        idx = 0
        max_samples = int(self.config.max_utterance_s * self.config.sample_rate)

        while idx + frame_len <= len(combined):
            frame = combined[idx : idx + frame_len]
            idx += frame_len

            if self._listening_paused.is_set():
                continue

            res = self.vad.process_frame(frame)
            self._vad_frame_counter += 1
            if self.on_vad_frame is not None and (self._vad_frame_counter % 2 == 0 or res.event is not None):
                try:
                    self.on_vad_frame(res)
                except Exception:
                    pass

            playing = self.output_player.is_playing or (self.is_tts_busy() if self.is_tts_busy else False)
            barged_in = False

            if playing:
                self._was_playing = True
                # Hardware Barge-In monitor during active TTS playback
                if self.config.barge_in_enabled and self.output_player.is_playing:
                    if res.rms_energy >= self.config.barge_in_rms_threshold and res.speech_prob >= self.config.barge_in_vad_threshold:
                        self._barge_in_hits += 1
                        if self._barge_in_hits >= self.config.barge_in_consecutive_frames:
                            self._barge_in_hits = 0
                            self._was_playing = False
                            self._echo_cooldown_until = 0.0
                            self._trigger_barge_in()
                            barged_in = True
                    else:
                        self._barge_in_hits = 0

                if not barged_in:
                    # Gate speaker bleed so Jarvis never transcribes his own voice
                    if self._speech_frames:
                        self._speech_frames.clear()
                    self.ring_buffer.clear()
                    continue

            elif self._was_playing:
                self._was_playing = False
                self._echo_cooldown_until = time.monotonic() + self.echo_cooldown_s
                self._speech_frames.clear()
                self.ring_buffer.clear()
                self.vad.reset()
                continue

            if not barged_in and time.monotonic() < self._echo_cooldown_until:
                continue

            if res.event == "start" or (barged_in and not self._speech_frames):
                pre_roll = self.ring_buffer.read_all()
                self._speech_frames = [pre_roll, frame.copy()] if len(pre_roll) else [frame.copy()]
            elif self.vad.is_speaking:
                self._speech_frames.append(frame.copy())
                total_len = sum(len(chunk) for chunk in self._speech_frames)
                if total_len >= max_samples:
                    utterance = np.concatenate(self._speech_frames)
                    self._speech_frames.clear()
                    self.vad.reset()
                    if self.on_utterance:
                        self.on_utterance(utterance)
            elif res.event == "end":
                if self._speech_frames:
                    self._speech_frames.append(frame.copy())
                    utterance = np.concatenate(self._speech_frames)
                    self._speech_frames.clear()
                    if self.on_utterance:
                        self.on_utterance(utterance)
            else:
                self.ring_buffer.write(frame)

        return combined[idx:]

    def _process_loop(self) -> None:
        leftover = np.empty(0, dtype=np.float32)
        while self._running.is_set():
            chunk: Optional[np.ndarray] = None
            with self._raw_cond:
                while not self._raw_frame_queue and self._running.is_set():
                    self._raw_cond.wait(timeout=0.1)
                if not self._running.is_set():
                    break
                if self._raw_frame_queue:
                    batches = list(self._raw_frame_queue)
                    self._raw_frame_queue.clear()
                    chunk = np.concatenate(batches) if len(batches) > 1 else batches[0]
            if chunk is not None and len(chunk):
                leftover = self._consume_16k_samples(chunk, leftover)


def calibrate_microphone(config: JarvisConfig, duration_s: float = 2.0) -> dict:
    """Measure ambient microphone noise floor and recommend WASAPI/barge-in settings."""
    dev = resolve_wasapi_device(config.input_device, "input")
    default_out = resolve_wasapi_device(config.output_device, "output")
    info = sd.query_devices(dev, "input") if dev is not None else {}
    rate = int(info.get("default_samplerate", 48000))
    ch = min(2, max(1, int(info.get("max_input_channels", 1))))

    frames: list[np.ndarray] = []
    with sd.InputStream(
        samplerate=rate,
        channels=ch,
        dtype="float32",
        device=dev,
        extra_settings=sd.WasapiSettings(exclusive=False, auto_convert=True),
    ) as stream:
        total_blocks = max(1, int((duration_s * rate) / 1024))
        for _ in range(total_blocks):
            data, _ = stream.read(1024)
            mono = data.mean(axis=1) if data.ndim == 2 and data.shape[1] > 1 else data.reshape(-1)
            frames.append(mono.copy())

    all_audio = np.concatenate(frames) if frames else np.zeros(1, dtype=np.float32)
    rms_floor = float(np.sqrt(np.mean(np.square(all_audio))))
    peak = float(np.max(np.abs(all_audio)))
    rec_barge_in = round(max(0.015, min(0.15, rms_floor * 3.5)), 4)
    return {
        "wasapi_input_device": dev,
        "wasapi_input_name": info.get("name"),
        "wasapi_output_device": default_out,
        "ambient_rms_floor": round(rms_floor, 5),
        "peak_amplitude": round(peak, 5),
        "recommended_barge_in_rms_threshold": rec_barge_in,
    }
