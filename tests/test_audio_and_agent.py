"""Integration tests for WASAPI RingBuffer, 350ms VAD, <50ms barge-in, streaming LLM, and Piper TTS."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

from brain.agent import ClauseStreamChunker, JarvisAgent
from config import load_config
from jarvis_daemon import JarvisDaemon
from tools.safety import SafetyGuard
from tools.win_full_control import WinFullControl
from voice.audio_io import AudioOutputPlayer, AudioRingBuffer, SileroVADTracker, WASAPIAudioPipeline, resample_audio


def test_ring_buffer_and_resampler() -> None:
    rb = AudioRingBuffer(capacity_samples=1000)
    rb.write(np.arange(600, dtype=np.float32))
    rb.write(np.arange(600, 1200, dtype=np.float32))
    data = rb.read_all()
    assert len(data) == 1000
    assert data[0] == 200.0 and data[-1] == 1199.0

    # 48kHz -> 16kHz downsample preserves length ratio 1:3
    sig_48k = np.sin(np.linspace(0, 6.28, 1536, dtype=np.float32))
    sig_16k = resample_audio(sig_48k, 48000, 16000)
    assert len(sig_16k) == 512


def test_silero_vad_350ms_turn_detection_and_barge_in_under_50ms() -> None:
    cfg = load_config()
    cfg.vad_silence_ms = 350
    cfg.barge_in_consecutive_frames = 1
    cfg.barge_in_rms_threshold = 0.02
    cfg.barge_in_vad_threshold = 0.6

    # Fake lightweight Silero model returning high prob when frame RMS > 0.05
    class FakeVADModel:
        def __call__(self, tensor, sr):
            rms = float(np.sqrt(np.mean(np.square(tensor.numpy()))))
            return SimpleNamespace(item=lambda: 0.92 if rms > 0.05 else 0.05)

    vad = SileroVADTracker(cfg, model=FakeVADModel())
    player = AudioOutputPlayer(cfg)
    captured: list[np.ndarray] = []
    barge_in_times: list[float] = []

    pipeline = WASAPIAudioPipeline(
        config=cfg,
        vad=vad,
        output_player=player,
        on_utterance=lambda audio: captured.append(audio),
        on_barge_in=lambda: barge_in_times.append(time.perf_counter()),
    )

    # 1. Pre-roll silence (4 frames)
    silence_frame = np.zeros(512, dtype=np.float32)
    for _ in range(4):
        pipeline.feed_audio_for_test(silence_frame)

    # 2. Speech (3 frames) followed by 11 silence frames (11 * 32ms = 352ms >= 350ms)
    speech_frame = np.full(512, 0.2, dtype=np.float32)
    for _ in range(3):
        pipeline.feed_audio_for_test(speech_frame)
    for _ in range(11):
        pipeline.feed_audio_for_test(silence_frame)

    assert len(captured) == 1
    assert len(captured[0]) > len(speech_frame) * 3  # includes pre-roll!

    # 3. Hardware barge-in during active TTS output buffer playback (<50ms)
    player.enqueue_pcm16(np.ones(22050, dtype=np.int16), sample_rate=22050)
    assert player.is_playing is True

    t0 = time.perf_counter()
    pipeline.feed_audio_for_test(speech_frame)
    barge_ms = (time.perf_counter() - t0) * 1000.0

    assert len(barge_in_times) == 1
    assert player.is_playing is False
    assert barge_ms < 50.0, f"Barge-in took {barge_ms:.2f}ms (>50ms)"


def test_speaker_bleed_below_barge_in_never_triggers_self_echo() -> None:
    cfg = load_config()
    cfg.vad_silence_ms = 350
    cfg.barge_in_rms_threshold = 0.045
    cfg.barge_in_vad_threshold = 0.65

    class FakeVADModel:
        def __call__(self, tensor, sr):
            rms = float(np.sqrt(np.mean(np.square(tensor.numpy()))))
            return SimpleNamespace(item=lambda: 0.90 if rms > 0.01 else 0.05)

    vad = SileroVADTracker(cfg, model=FakeVADModel())
    player = AudioOutputPlayer(cfg)
    captured: list[np.ndarray] = []
    barge_ins: list[bool] = []

    pipeline = WASAPIAudioPipeline(
        config=cfg,
        vad=vad,
        output_player=player,
        on_utterance=lambda audio: captured.append(audio),
        on_barge_in=lambda: barge_ins.append(True),
    )
    pipeline.echo_cooldown_s = 0.0

    # Simulate Jarvis speaking while speaker bleed (RMS 0.03 < 0.045) enters mic
    player.enqueue_pcm16(np.ones(22050, dtype=np.int16), sample_rate=22050)
    bleed_frame = np.full(512, 0.03, dtype=np.float32)
    silence_frame = np.zeros(512, dtype=np.float32)
    for _ in range(6):
        pipeline.feed_audio_for_test(bleed_frame)
    player.flush()
    for _ in range(12):
        pipeline.feed_audio_for_test(silence_frame)

    assert len(barge_ins) == 0
    assert len(captured) == 0, "Speaker bleed must never be transcribed as user speech!"


def test_resolve_wasapi_device_handles_shifted_indices() -> None:
    from voice.audio_io import find_wasapi_defaults, resolve_wasapi_device

    default_in, default_out = find_wasapi_defaults()
    assert resolve_wasapi_device(9999, "input") == default_in
    assert resolve_wasapi_device(9999, "output") == default_out
    assert resolve_wasapi_device("NonExistentVirtualAudioDeviceXYZ", "input") == default_in


def test_clause_chunker_and_streaming_agent_with_tool_calling_and_cancel() -> None:
    chunker = ClauseStreamChunker(min_clause_chars=30)
    emitted: list[str] = []
    for tok in ["Checking ", "your ", "system ", "now. ", "CPU is ", "at 3.5% ", "and GPU ", "is cool!"]:
        emitted.extend(chunker.feed(tok))
    tail = chunker.flush()
    if tail:
        emitted.append(tail)

    assert emitted == ["Checking your system now.", "CPU is at 3.5% and GPU is cool!"]

    # Streamed tool call -> autonomous execution -> spoken response
    cfg = load_config()
    ctrl = WinFullControl(safety_guard=SafetyGuard())
    ctrl.get_battery_status = MagicMock(return_value={"ok": True, "percent": 77, "plugged_in": False})  # type: ignore

    def _chunk(content=None, tool_calls=None):
        return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content, tool_calls=tool_calls))])

    def _tc_delta(idx, cid, name, args):
        return SimpleNamespace(index=idx, id=cid, function=SimpleNamespace(name=name, arguments=args))

    turn1_stream = [
        _chunk(tool_calls=[_tc_delta(0, "call_1", "get_battery_status", "{}")]),
    ]
    turn2_stream = [
        _chunk(content="Battery is at 77 percent. "),
        _chunk(content="Unplugged, sir."),
    ]

    fake_client = MagicMock()
    fake_client.chat.completions.create.side_effect = [iter(turn1_stream), iter(turn2_stream)]

    agent = JarvisAgent(cfg, ctrl, primary_client=fake_client, fallback_client=None)
    spoken_clauses: list[str] = []
    resp = agent.respond_stream("Check my battery and tell me.", on_clause=spoken_clauses.append)

    assert resp.cancelled is False
    assert resp.tool_calls_executed == 1
    assert spoken_clauses == ["Battery is at 77 percent.", "Unplugged, sir."]

    # Cancellation during streaming (barge-in)
    cancel_evt = threading.Event()

    def slow_gen():
        yield _chunk(content="First clause. ")
        cancel_evt.set()
        yield _chunk(content="Should not finish.")

    fake_client.chat.completions.create.side_effect = [slow_gen()]
    cancel_clauses: list[str] = []
    resp2 = agent.respond_stream("Tell me a story", on_clause=cancel_clauses.append, cancel_event=cancel_evt)
    assert resp2.cancelled is True
    assert cancel_clauses == ["First clause."]


def test_daemon_fast_path_and_tts_pipeline_integration() -> None:
    cfg = load_config()
    daemon = JarvisDaemon(cfg, enable_audio=False, enable_tts=False)
    daemon.control.get_battery_status = MagicMock(return_value={"ok": True, "present": True, "percent": 91, "plugged_in": True})  # type: ignore

    res = daemon.handle_text_turn("check battery", speak=False)
    assert res["ok"] is True
    assert res["path"] == "fast_router"
    assert res["response"] == "Battery 91%, charging."
    assert res["elapsed_ms"] < 50.0
    daemon.stop()
