"""Persistent sub-second Windows 11 voice assistant daemon ("Jarvis")."""

from __future__ import annotations

import argparse
import json
import logging
import queue
import signal
import sys
import threading
import time
from typing import Any, Optional

import numpy as np

from brain.agent import AgentResponse, JarvisAgent
from brain.fast_router import FastRouter, RouteResult
from config import JarvisConfig, load_config
from hud.server import JarvisHudServer, open_hud_window
from tools.safety import SafetyAssessment, SafetyGuard, parse_confirmation_utterance
from tools.win_full_control import WinFullControl
from voice.audio_io import (
    AudioOutputPlayer,
    SileroVADTracker,
    VADFrameEvent,
    WASAPIAudioPipeline,
    calibrate_microphone,
    list_wasapi_devices,
)
from voice.stt import CudaWhisperSTT
from voice.tts import PiperStreamingTTS

logger = logging.getLogger("jarvis.daemon")


def _configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )


class JarvisDaemon:
    """Zero-cold-start persistent voice & Windows 11 automation daemon."""

    def __init__(
        self,
        config: Optional[JarvisConfig] = None,
        enable_audio: bool = True,
        enable_tts: bool = True,
        enable_hud: Optional[bool] = None,
    ) -> None:
        self.config = config or load_config()
        self.enable_audio = enable_audio
        self.enable_tts = enable_tts
        self.enable_hud = self.config.hud_enabled if enable_hud is None else bool(enable_hud)

        self.safety = SafetyGuard()
        self.control = WinFullControl(
            safety_guard=self.safety,
            confirm_callback=self._confirm_destructive_action,
            cdp_url=self.config.cdp_url,
        )
        self.fast_router = FastRouter(self.control, on_open_hud=self.launch_hud)
        self.agent = JarvisAgent(self.config, self.control)
        self.hud_server: Optional[JarvisHudServer] = (
            JarvisHudServer(
                control=self.control,
                command_handler=lambda txt: self.handle_text_turn(txt, speak=self.enable_tts),
                action_handler=self._handle_hud_action,
                host=self.config.hud_host,
                port=self.config.hud_port,
            )
            if self.enable_hud
            else None
        )

        self.output_player = AudioOutputPlayer(self.config) if (enable_audio or enable_tts) else None
        self.vad = SileroVADTracker(self.config) if enable_audio else None
        self.stt = CudaWhisperSTT(self.config) if enable_audio else None
        self.tts = PiperStreamingTTS(self.config, output_player=self.output_player) if enable_tts else None
        self.audio_pipeline = (
            WASAPIAudioPipeline(
                config=self.config,
                vad=self.vad,
                output_player=self.output_player,
                on_utterance=self._on_utterance_audio,
                on_barge_in=self.handle_barge_in,
                on_vad_frame=self._on_vad_frame,
                is_tts_busy=(lambda: self.tts.is_busy) if self.tts is not None else None,
            )
            if enable_audio
            else None
        )

        self._turn_cancel_event = threading.Event()
        self._utterance_queue: queue.Queue[Optional[str]] = queue.Queue()
        self._running = threading.Event()
        self._turn_thread: Optional[threading.Thread] = None

        # Fast Confirm/Cancel synchronization (voice or hotkey)
        self._awaiting_confirmation = threading.Event()
        self._confirm_reply_event = threading.Event()
        self._confirm_decision: Optional[bool] = None
        self._confirm_lock = threading.Lock()
        self._hotkey_registered = False

    def launch_hud(self) -> dict[str, Any]:
        """Ensure the 4K 3D HUD server is running and open it in app-mode browser."""
        if self.hud_server is None:
            self.hud_server = JarvisHudServer(
                control=self.control,
                command_handler=lambda txt: self.handle_text_turn(txt, speak=self.enable_tts),
                action_handler=self._handle_hud_action,
                host=self.config.hud_host,
                port=self.config.hud_port,
            )
        url = self.hud_server.start()
        self.hud_server.update_status(
            mode="standby",
            stt_device=self.stt.active_device if self.stt else "off",
            ollama_model=self.agent._active_model,
        )
        res = open_hud_window(url)
        res["hud_url"] = url
        return res

    def _emit_hud(self, event_name: str, payload: dict[str, Any]) -> None:
        if self.hud_server is not None:
            self.hud_server.emit_event(event_name, payload)

    def _set_hud_mode(self, mode: str) -> None:
        if self.hud_server is not None:
            self.hud_server.update_status(mode=mode)

    def _on_vad_frame(self, frame: VADFrameEvent) -> None:
        if self.hud_server is None:
            return
        self.hud_server.emit_event(
            "mic_frame",
            {"rms": round(frame.rms_energy, 5), "vad_prob": round(frame.speech_prob, 3)},
        )
        if frame.event == "start":
            self._set_hud_mode("listening")

    def _handle_hud_action(self, msg: dict[str, Any]) -> dict[str, Any]:
        action = str(msg.get("action", "")).lower()
        if action == "barge_in":
            ms = self.handle_barge_in()
            return {"ok": True, "flush_ms": round(ms, 2)}
        if action == "confirm_decision":
            approved = bool(msg.get("approved", False))
            self._set_confirmation_decision(approved)
            return {"ok": True, "approved": approved}
        if action == "toggle_listening":
            self._on_hotkey_pressed()
            return {"ok": True}
        if action == "set_volume":
            return self.control.set_volume(int(msg.get("value", 50)))
        if action == "toggle_mute":
            return self.control.toggle_mute()
        if action == "set_brightness":
            return self.control.set_brightness(level=int(msg.get("value", 70)))
        if action == "snap_window":
            return self.control.snap_window(str(msg.get("position", "left")))
        if action == "lock_screen":
            return self.control.lock_screen()
        if action == "media":
            return self.control.media_control(str(msg.get("command", "play_pause")))
        if action == "screenshot":
            return self.control.take_screenshot()
        if action == "launch_app":
            return self.control.launch_app(str(msg.get("app", "notepad")))
        return {"ok": False, "error": f"Unknown HUD action '{action}'."}

    def warmup_all(self) -> dict[str, Any]:
        """Pre-warm VAD, CUDA Whisper STT, Piper TTS, and Ollama VRAM."""
        t0 = time.perf_counter()
        report: dict[str, Any] = {}

        if self.vad is not None:
            t_vad = time.perf_counter()
            self.vad.warmup()
            report["vad_ms"] = round((time.perf_counter() - t_vad) * 1000.0, 1)

        if self.stt is not None:
            report["stt_ms"] = round(self.stt.warmup(), 1)
            report["stt_device"] = self.stt.active_device

        if self.tts is not None:
            report["tts_ms"] = round(self.tts.warmup(), 1)

        report["ollama"] = self.agent.warmup()
        report["gpu"] = self.control.get_gpu_status()
        report["total_warmup_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        if self.hud_server is not None:
            self.hud_server.update_status(
                mode="standby",
                stt_device=self.stt.active_device if self.stt else "off",
                ollama_model=self.agent._active_model,
            )
        logger.info("Jarvis pre-warm complete in %sms.", report["total_warmup_ms"])
        return report

    def handle_barge_in(self) -> float:
        """Abort active LLM generation and flush audio buffer within <50ms."""
        t0 = time.perf_counter()
        self._turn_cancel_event.set()
        self.agent.cancel()
        if self.tts is not None:
            self.tts.interrupt()
        elif self.output_player is not None:
            self.output_player.flush()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self._emit_hud("barge_in", {"flush_ms": round(elapsed_ms, 2)})
        self._set_hud_mode("listening")
        logger.debug("Barge-in cancel completed in %.2fms.", elapsed_ms)
        return elapsed_ms

    def _confirm_destructive_action(self, assessment: SafetyAssessment) -> bool:
        """Speak brief Confirm/Cancel prompt and wait for voice or hotkey response."""
        with self._confirm_lock:
            self._confirm_decision = None
            self._confirm_reply_event.clear()
            self._awaiting_confirmation.set()

        logger.warning("Guardrail triggered [%s]: %s", assessment.category, assessment.reason)
        self._set_hud_mode("confirm_required")
        self._emit_hud("confirm_prompt", {"active": True, "prompt": assessment.confirmation_prompt, "category": assessment.category})
        if self.tts is not None and self.enable_tts:
            self.tts.speak_blocking(assessment.confirmation_prompt)
        else:
            print(f"\n[JARVIS GUARDRAIL] {assessment.confirmation_prompt}")

        # Wait for either voice utterance (resolved in _on_utterance_audio) or hotkey/console input
        hotkey_hooks: list[Any] = []
        try:
            import keyboard  # type: ignore

            def _accept() -> None:
                self._set_confirmation_decision(True)

            def _reject() -> None:
                self._set_confirmation_decision(False)

            hotkey_hooks.append(keyboard.add_hotkey("y", _accept))
            hotkey_hooks.append(keyboard.add_hotkey("enter", _accept))
            hotkey_hooks.append(keyboard.add_hotkey("n", _reject))
            hotkey_hooks.append(keyboard.add_hotkey("esc", _reject))
        except Exception:
            pass

        try:
            # If running in non-audio text mode, read stdin synchronously
            if not self.enable_audio:
                try:
                    raw = input("Confirm or Cancel: ")
                    parsed = parse_confirmation_utterance(raw)
                    self._set_confirmation_decision(bool(parsed))
                except EOFError:
                    self._set_confirmation_decision(False)
            else:
                self._confirm_reply_event.wait(timeout=self.config.confirmation_timeout_s)
        finally:
            self._awaiting_confirmation.clear()
            self._emit_hud("confirm_prompt", {"active": False})
            self._set_hud_mode("standby")
            try:
                import keyboard  # type: ignore

                for hook in hotkey_hooks:
                    keyboard.remove_hotkey(hook)
            except Exception:
                pass

        approved = bool(self._confirm_decision)
        if not approved:
            msg = "Action cancelled."
            if self.tts is not None and self.enable_tts:
                self.tts.enqueue_clause(msg)
            logger.info("Destructive action cancelled (%s).", assessment.category)
        return approved

    def _set_confirmation_decision(self, decision: bool) -> None:
        with self._confirm_lock:
            if not self._confirm_reply_event.is_set():
                self._confirm_decision = decision
                self._confirm_reply_event.set()

    def _on_utterance_audio(self, audio_16k: np.ndarray) -> None:
        """Transcribe completed speech segment via CUDA STT and dispatch."""
        if self.stt is None:
            return
        stt_res = self.stt.transcribe(audio_16k)
        text = stt_res.text.strip()
        if not text:
            return
        logger.info("User [STT %.1fms on %s]: %s", stt_res.latency_ms, stt_res.device_used, text)

        if self._awaiting_confirmation.is_set():
            decision = parse_confirmation_utterance(text)
            if decision is not None:
                self._set_confirmation_decision(decision)
                return

        self._utterance_queue.put(text)

    def handle_text_turn(self, text: str, speak: bool = True) -> dict[str, Any]:
        """Execute a single text turn through FastRouter -> JarvisAgent + streaming TTS."""
        cleaned = (text or "").strip()
        if not cleaned:
            return {"ok": False, "empty": True}

        self._turn_cancel_event.clear()
        self._emit_hud("transcript", {"role": "user", "text": cleaned})

        # 1. Zero-latency deterministic Fast-Path Router (<50ms)
        route: RouteResult = self.fast_router.route(cleaned)
        if route.matched:
            logger.info("FastRouter [%s | %.2fms]: %s", route.intent, route.elapsed_ms, route.response_text)
            self._emit_hud(
                "transcript",
                {"role": "jarvis", "text": route.response_text, "path": "fast_router", "elapsed_ms": round(route.elapsed_ms, 2)},
            )
            if speak and self.tts is not None and self.enable_tts:
                self._set_hud_mode("speaking")
                self.tts.enqueue_clause(route.response_text)
                threading.Thread(target=self._reset_hud_after_speech, daemon=True).start()
            else:
                self._set_hud_mode("standby")
            return {
                "ok": route.ok,
                "path": "fast_router",
                "intent": route.intent,
                "response": route.response_text,
                "elapsed_ms": round(route.elapsed_ms, 2),
                "data": route.data,
            }

        # 2. Streaming token-to-clause LLM Agent + Piper TTS
        self._set_hud_mode("thinking")

        def _on_clause(clause: str) -> None:
            if speak and self.tts is not None and self.enable_tts and not self._turn_cancel_event.is_set():
                self._set_hud_mode("speaking")
                self.tts.enqueue_clause(clause)

        resp: AgentResponse = self.agent.respond_stream(
            cleaned,
            on_clause=_on_clause,
            cancel_event=self._turn_cancel_event,
        )
        self._emit_hud(
            "transcript",
            {"role": "jarvis", "text": resp.text, "path": resp.provider, "elapsed_ms": round(resp.total_ms, 2)},
        )
        if speak and self.tts is not None and self.enable_tts and not resp.cancelled:
            threading.Thread(target=self._reset_hud_after_speech, daemon=True).start()
        else:
            self._set_hud_mode("standby")
        logger.info(
            "Agent [%s | ft=%.1fms | total=%.1fms | tools=%d | cancelled=%s]: %s",
            resp.provider,
            resp.first_token_ms or -1.0,
            resp.total_ms,
            resp.tool_calls_executed,
            resp.cancelled,
            resp.text,
        )
        return {
            "ok": not resp.cancelled,
            "path": "agent",
            "provider": resp.provider,
            "response": resp.text,
            "clauses": resp.clauses,
            "tool_calls": resp.tool_calls_executed,
            "cancelled": resp.cancelled,
            "first_token_ms": resp.first_token_ms,
            "elapsed_ms": round(resp.total_ms, 2),
        }

    def _turn_worker_loop(self) -> None:
        while self._running.is_set():
            try:
                text = self._utterance_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if text is None:
                self._utterance_queue.task_done()
                break
            try:
                self.handle_text_turn(text, speak=self.enable_tts)
            except Exception as exc:
                logger.exception("Turn execution error: %s", exc)
                if self.tts is not None and self.enable_tts:
                    self.tts.enqueue_clause("Apologies, that encountered an error.")
            finally:
                self._utterance_queue.task_done()

    def _on_hotkey_pressed(self) -> None:
        """Global hotkey (Ctrl+Space): barge-in if speaking, otherwise toggle listening."""
        if self.output_player is not None and self.output_player.is_playing:
            self.handle_barge_in()
            logger.info("Hotkey (%s): interrupted active playback.", self.config.hotkey)
            return
        if self.audio_pipeline is not None:
            paused = not self.audio_pipeline._listening_paused.is_set()
            self.audio_pipeline.pause_listening(paused)
            state = "paused" if paused else "listening"
            logger.info("Hotkey (%s): microphone %s.", self.config.hotkey, state)
            if self.tts is not None and self.enable_tts:
                self.tts.enqueue_clause("Listening." if not paused else "Standing by.")

    def start(self, announce: bool = True) -> None:
        """Start background audio, TTS, turn worker, and global hotkey daemon."""
        if self._running.is_set():
            return
        self.warmup_all()
        self._running.set()

        if self.tts is not None:
            if self.output_player is not None and not self.enable_audio:
                self.output_player.start()
            self.tts.start_worker()

        self._turn_thread = threading.Thread(target=self._turn_worker_loop, name="JarvisTurnWorker", daemon=True)
        self._turn_thread.start()

        if self.audio_pipeline is not None:
            self.audio_pipeline.start()
            if not self.config.always_listening:
                self.audio_pipeline.pause_listening(True)

        try:
            import keyboard  # type: ignore

            keyboard.add_hotkey(self.config.hotkey, self._on_hotkey_pressed)
            self._hotkey_registered = True
            logger.info("Global hotkey registered: %s", self.config.hotkey)
        except Exception as exc:
            logger.warning("Global hotkey '%s' unavailable: %s", self.config.hotkey, exc)

        if self.hud_server is not None:
            hud_url = self.hud_server.start()
            self.hud_server.update_status(
                mode="standby",
                stt_device=self.stt.active_device if self.stt else "off",
                ollama_model=self.agent._active_model,
            )
            if self.config.hud_open_browser:
                open_hud_window(hud_url)

        if announce and self.tts is not None and self.enable_tts:
            self._set_hud_mode("speaking")
            self.tts.enqueue_clause("Jarvis online, sir. All systems calibrated and awaiting your commands.")
            threading.Thread(target=self._reset_hud_after_speech, daemon=True).start()

    def _reset_hud_after_speech(self) -> None:
        if self.tts is not None:
            self.tts.wait_idle(timeout=15.0)
        if not self._awaiting_confirmation.is_set():
            self._set_hud_mode("standby")

    def stop(self) -> None:
        """Gracefully shut down all pipelines and release browser/audio resources."""
        self._running.clear()
        self.handle_barge_in()
        self._utterance_queue.put(None)
        if self._turn_thread is not None:
            self._turn_thread.join(timeout=2.0)
            self._turn_thread = None
        if self.audio_pipeline is not None:
            self.audio_pipeline.stop()
        if self.tts is not None:
            self.tts.stop_worker()
        elif self.output_player is not None:
            self.output_player.stop()
        if self._hotkey_registered:
            try:
                import keyboard  # type: ignore

                keyboard.unhook_all_hotkeys()
            except Exception:
                pass
            self._hotkey_registered = False
        if self.hud_server is not None:
            self.hud_server.stop()
        self.control.close()
        logger.info("Jarvis daemon stopped.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis Windows 11 Voice Assistant Daemon")
    parser.add_argument("--text", action="store_true", help="Run interactive text REPL instead of microphone daemon.")
    parser.add_argument("--no-tts", action="store_true", help="Disable spoken audio output.")
    parser.add_argument("--once", type=str, help="Execute a single command/query and exit.")
    parser.add_argument("--hud", action="store_true", help="Enable the 4K 3D Sci-Fi HUD WebSocket server.")
    parser.add_argument("--open-hud", action="store_true", help="Enable and automatically open the 4K 3D HUD window.")
    parser.add_argument("--list-devices", action="store_true", help="List available Windows WASAPI audio devices.")
    parser.add_argument("--calibrate", action="store_true", help="Calibrate microphone noise floor and barge-in threshold.")
    parser.add_argument("--warmup-only", action="store_true", help="Pre-warm GPU/models, print telemetry, and exit.")
    args = parser.parse_args()

    cfg = load_config()
    if args.hud or args.open_hud:
        cfg.hud_enabled = True
    if args.open_hud:
        cfg.hud_open_browser = True
    _configure_logging(cfg.log_level)

    if args.list_devices:
        print(json.dumps(list_wasapi_devices(), indent=2))
        return 0

    if args.calibrate:
        print("Measuring ambient room noise for 2 seconds... please stay quiet.")
        cal = calibrate_microphone(cfg, duration_s=2.0)
        print(json.dumps(cal, indent=2))
        print(
            f"\nRecommended .env values:\n"
            f"JARVIS_INPUT_DEVICE={cal['wasapi_input_device']}\n"
            f"JARVIS_OUTPUT_DEVICE={cal['wasapi_output_device']}\n"
            f"JARVIS_BARGE_IN_RMS_THRESHOLD={cal['recommended_barge_in_rms_threshold']}"
        )
        return 0

    if args.once:
        daemon = JarvisDaemon(cfg, enable_audio=False, enable_tts=not args.no_tts)
        if not args.no_tts and daemon.output_player:
            daemon.output_player.start()
        if not args.no_tts and daemon.tts:
            daemon.tts.warmup()
            daemon.tts.start_worker()
        result = daemon.handle_text_turn(args.once, speak=not args.no_tts)
        if not args.no_tts and daemon.tts:
            daemon.tts.wait_idle(timeout=15.0)
        print(json.dumps(result, indent=2, default=str))
        daemon.stop()
        return 0

    if args.warmup_only:
        daemon = JarvisDaemon(cfg, enable_audio=True, enable_tts=not args.no_tts)
        report = daemon.warmup_all()
        print(json.dumps(report, indent=2, default=str))
        daemon.stop()
        return 0

    if args.text:
        daemon = JarvisDaemon(cfg, enable_audio=False, enable_tts=not args.no_tts)
        daemon.start(announce=False)
        print("Jarvis text mode ready. Type 'exit' or Ctrl+C to quit.")
        try:
            while True:
                line = input("You> ").strip()
                if line.lower() in {"exit", "quit"}:
                    break
                if not line:
                    continue
                res = daemon.handle_text_turn(line, speak=not args.no_tts)
                print(f"Jarvis [{res.get('path')} | {res.get('elapsed_ms')}ms]> {res.get('response')}")
        except (KeyboardInterrupt, EOFError):
            pass
        finally:
            daemon.stop()
        return 0

    # Persistent voice daemon mode
    daemon = JarvisDaemon(cfg, enable_audio=True, enable_tts=not args.no_tts)
    stop_evt = threading.Event()

    def _sig_handler(_signum, _frame) -> None:
        stop_evt.set()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    daemon.start(announce=True)
    logger.info("Jarvis listening (hotkey: %s). Press Ctrl+C to exit.", cfg.hotkey)
    try:
        while not stop_evt.is_set():
            time.sleep(0.25)
    finally:
        daemon.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
