"""Real-time asyncio HTTP + RFC-6455 WebSocket server for the Jarvis 4K 3D HUD."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import platform
import shutil
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

import psutil

from tools.win_full_control import WinFullControl, _com_thread, _get_endpoint_volume

logger = logging.getLogger("jarvis.hud")

STATIC_DIR = Path(__file__).resolve().parent / "static"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class TelemetryCollector:
    """High-frequency, low-overhead Windows 11 laptop telemetry sampler."""

    def __init__(self, control: WinFullControl) -> None:
        self.control = control
        self._nvml_ready = False
        self._gpu_handle: Any = None
        self._last_net = psutil.net_io_counters()
        self._last_net_ts = time.perf_counter()
        self._last_slow_ts = 0.0
        self._cached_brightness: Optional[int] = None
        self._cached_processes: list[dict[str, Any]] = []
        self._slow_refreshing = True
        self._last_snapshot: Optional[dict[str, Any]] = None
        self._last_snap_ts = 0.0
        self._snap_lock = threading.Lock()
        self._audio_cache: dict[str, Any] = {"ok": False, "volume": 0, "muted": False}
        self._audio_stop = threading.Event()
        self._boot_time = psutil.boot_time()

        # Prime cpu_percent so subsequent calls return non-zero utilization
        psutil.cpu_percent(interval=None, percpu=True)
        self._init_nvml()
        # Start dedicated persistent COM-apartment audio poller (prevents thread-pool IUnknown warnings)
        self._audio_thread = threading.Thread(target=self._audio_poll_loop, name="HudAudioPoller", daemon=True)
        self._audio_thread.start()
        # Prime brightness & process table immediately in background
        threading.Thread(target=self._refresh_slow_metrics, name="HudSlowWarmup", daemon=True).start()

    def _audio_poll_loop(self) -> None:
        initialized = False
        try:
            import pythoncom  # type: ignore

            pythoncom.CoInitialize()
            initialized = True
        except Exception:
            pass
        try:
            ev = None
            while not self._audio_stop.is_set():
                try:
                    if ev is None:
                        ev = _get_endpoint_volume()
                    self._audio_cache = {
                        "ok": True,
                        "volume": round(float(ev.GetMasterVolumeLevelScalar()) * 100),
                        "muted": bool(ev.GetMute()),
                    }
                except Exception:
                    ev = None
                self._audio_stop.wait(0.25)
            ev = None
        finally:
            if initialized:
                try:
                    import gc
                    import pythoncom  # type: ignore

                    gc.collect()
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    def _refresh_slow_metrics(self) -> None:
        try:
            br = self.control.get_brightness()
            if br.get("ok"):
                self._cached_brightness = int(br["brightness"])
            proc_res = self.control.list_processes(limit=6)
            if proc_res.get("ok"):
                self._cached_processes = proc_res.get("processes", [])[:6]
        except Exception:
            pass
        finally:
            self._slow_refreshing = False

    def _init_nvml(self) -> None:
        try:
            import pynvml  # type: ignore

            pynvml.nvmlInit()
            self._gpu_handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            self._nvml_ready = True
        except Exception:
            self._nvml_ready = False
            self._gpu_handle = None

    def _sample_gpu(self) -> dict[str, Any]:
        if not self._nvml_ready or self._gpu_handle is None:
            return {"ok": False}
        try:
            import pynvml  # type: ignore

            h = self._gpu_handle
            name = pynvml.nvmlDeviceGetName(h)
            if isinstance(name, bytes):
                name = name.decode("utf-8", errors="ignore")
            mem = pynvml.nvmlDeviceGetMemoryInfo(h)
            util = pynvml.nvmlDeviceGetUtilizationRates(h)
            temp = pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
            try:
                power_w = round(pynvml.nvmlDeviceGetPowerUsage(h) / 1000.0, 1)
            except Exception:
                power_w = 0.0
            try:
                clock_mhz = int(pynvml.nvmlDeviceGetClockInfo(h, pynvml.NVML_CLOCK_GRAPHICS))
            except Exception:
                clock_mhz = 0
            return {
                "ok": True,
                "name": name,
                "gpu_util_percent": int(util.gpu),
                "mem_util_percent": int(util.memory),
                "vram_used_mb": int(mem.used // (1024 * 1024)),
                "vram_total_mb": int(mem.total // (1024 * 1024)),
                "temperature_c": int(temp),
                "power_watts": power_w,
                "clock_mhz": clock_mhz,
            }
        except Exception:
            return {"ok": False}

    def _sample_audio_fast(self) -> dict[str, Any]:
        if self._audio_cache.get("ok"):
            return dict(self._audio_cache)
        return self.control.get_volume()

    @staticmethod
    def _sample_active_window() -> str:
        try:
            import win32gui  # type: ignore

            hwnd = win32gui.GetForegroundWindow()
            return (win32gui.GetWindowText(hwnd) or "Desktop") if hwnd else "Desktop"
        except Exception:
            return "Windows 11"

    def snapshot(self) -> dict[str, Any]:
        """Collect complete real-time laptop status snapshot (cached within 80ms to keep CPU% delta valid)."""
        with self._snap_lock:
            now = time.perf_counter()
            if self._last_snapshot is not None and (now - self._last_snap_ts) < 0.08:
                return self._last_snapshot

            per_core = psutil.cpu_percent(interval=None, percpu=True)
            cpu_avg = round(sum(per_core) / len(per_core), 1) if per_core else 0.0
            freq = psutil.cpu_freq()
            vm = psutil.virtual_memory()
            sys_drive = os.environ.get("SystemDrive", "C:") + "\\"
            disk = psutil.disk_usage(sys_drive)

            # Network throughput KB/s
            net_now = psutil.net_io_counters()
            dt = max(0.05, now - self._last_net_ts)
            rx_kbps = round(((net_now.bytes_recv - self._last_net.bytes_recv) / 1024.0) / dt, 1)
            tx_kbps = round(((net_now.bytes_sent - self._last_net.bytes_sent) / 1024.0) / dt, 1)
            self._last_net = net_now
            self._last_net_ts = now

            # Refresh brightness & top processes asynchronously every 2.0s so fast snapshot stays <10ms
            if (now - self._last_slow_ts) >= 2.0 and not self._slow_refreshing:
                self._last_slow_ts = now
                self._slow_refreshing = True
                threading.Thread(target=self._refresh_slow_metrics, daemon=True).start()

            bat = self.control.get_battery_status()
            gpu = self._sample_gpu()
            audio = self._sample_audio_fast()

            snap = {
                "ts": time.time(),
                "host": platform.node(),
                "os": f"{platform.system()} {platform.release()}",
                "uptime_s": int(time.time() - self._boot_time),
                "cpu": {
                    "percent": cpu_avg,
                    "per_core": [round(float(c), 1) for c in per_core],
                    "freq_mhz": round(freq.current) if freq else 0,
                    "cores_logical": psutil.cpu_count(logical=True) or len(per_core),
                    "cores_physical": psutil.cpu_count(logical=False) or len(per_core),
                },
                "memory": {
                    "used_gb": round(vm.used / (1024**3), 2),
                    "total_gb": round(vm.total / (1024**3), 2),
                    "percent": round(vm.percent, 1),
                },
                "disk": {
                    "used_gb": round(disk.used / (1024**3), 1),
                    "free_gb": round(disk.free / (1024**3), 1),
                    "total_gb": round(disk.total / (1024**3), 1),
                    "percent": round(disk.percent, 1),
                },
                "network": {
                    "rx_kbps": max(0.0, rx_kbps),
                    "tx_kbps": max(0.0, tx_kbps),
                },
                "battery": bat,
                "gpu": gpu,
                "audio": audio,
                "brightness": self._cached_brightness,
                "active_window": self._sample_active_window(),
                "processes": self._cached_processes,
            }
            self._last_snapshot = snap
            self._last_snap_ts = now
            return snap

    def close(self) -> None:
        self._audio_stop.set()
        if hasattr(self, "_audio_thread") and self._audio_thread.is_alive():
            self._audio_thread.join(timeout=1.0)
        if self._nvml_ready:
            try:
                import pynvml  # type: ignore

                pynvml.nvmlShutdown()
            except Exception:
                pass
            self._nvml_ready = False


def encode_ws_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """Encode an unmasked server-to-client RFC-6455 WebSocket frame."""
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


async def read_ws_frame(reader: asyncio.StreamReader) -> Optional[tuple[int, bytes]]:
    """Read one RFC-6455 WebSocket frame; returns (opcode, unmasked_payload) or None on EOF."""
    try:
        b1, b2 = await reader.readexactly(2)
    except asyncio.IncompleteReadError:
        return None
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    mask_key = await reader.readexactly(4) if masked else b""
    data = bytearray(await reader.readexactly(length)) if length else bytearray()
    if masked:
        for i in range(length):
            data[i] ^= mask_key[i % 4]
    return opcode, bytes(data)


def find_browser_executable() -> Optional[str]:
    """Locate Microsoft Edge or Google Chrome on Windows for app-mode HUD launch."""
    for name in ("msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


def open_hud_window(url: str) -> dict[str, Any]:
    """Launch the 4K 3D HUD in frameless Edge/Chrome app mode or default browser."""
    exe = find_browser_executable()
    if exe:
        try:
            subprocess.Popen(
                [exe, f"--app={url}", "--start-maximized"],
                creationflags=0x00000008 | 0x08000000,
            )
            return {"ok": True, "url": url, "browser": exe, "mode": "app"}
        except Exception as exc:
            logger.warning("Failed app-mode browser launch (%s); falling back to default.", exc)
    try:
        os.startfile(url)  # type: ignore[attr-defined]
        return {"ok": True, "url": url, "mode": "default"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


class JarvisHudServer:
    """Thread-hosted asyncio HTTP + WebSocket HUD server streaming at up to 20 Hz."""

    def __init__(
        self,
        control: WinFullControl,
        command_handler: Optional[Callable[[str], dict[str, Any]]] = None,
        action_handler: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
        host: str = "127.0.0.1",
        port: int = 8765,
        telemetry_hz: float = 8.0,
    ) -> None:
        self.control = control
        self.command_handler = command_handler
        self.action_handler = action_handler
        self.host = host
        self.port = port
        self.telemetry_interval = 1.0 / max(1.0, telemetry_hz)
        self.collector = TelemetryCollector(control)

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._clients: set[asyncio.StreamWriter] = set()
        self._started_evt = threading.Event()
        self._stop_requested = False
        self._state: dict[str, Any] = {
            "mode": "standby",
            "stt_device": "cuda",
            "ollama_model": "qwen2.5:7b",
            "listening": True,
        }

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> str:
        """Start the HUD HTTP/WebSocket server on a background daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return self.url
        self._stop_requested = False
        self._started_evt.clear()
        self._thread = threading.Thread(target=self._run_loop, name="JarvisHudServer", daemon=True)
        self._thread.start()
        self._started_evt.wait(timeout=5.0)
        return self.url

    def stop(self) -> None:
        """Stop the server and clean up NVML telemetry handles."""
        self._stop_requested = True
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._shutdown_async)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self.collector.close()

    def _shutdown_async(self) -> None:
        for writer in list(self._clients):
            try:
                writer.close()
            except Exception:
                pass
        self._clients.clear()
        if self._server is not None:
            self._server.close()

    def update_status(self, **fields: Any) -> None:
        """Update Jarvis daemon status and push immediately to HUD clients."""
        self._state.update(fields)
        self.emit_event("daemon_state", dict(self._state))

    def emit_event(self, event_name: str, payload: dict[str, Any]) -> None:
        """Thread-safe push of real-time daemon events (transcript, VAD/mic, barge-in, tool)."""
        if self._loop is None or not self._loop.is_running() or not self._clients:
            return
        msg = json.dumps({"type": "event", "event": event_name, "data": payload}, default=str)
        self._loop.call_soon_threadsafe(self._schedule_broadcast, msg)

    def _schedule_broadcast(self, text_payload: str) -> None:
        frame = encode_ws_frame(text_payload.encode("utf-8"), opcode=0x1)
        dead: list[asyncio.StreamWriter] = []
        for w in list(self._clients):
            try:
                w.write(frame)
            except Exception:
                dead.append(w)
        for w in dead:
            self._clients.discard(w)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve(loop))
        except Exception as exc:
            logger.error("HUD server error: %s", exc)
        finally:
            loop.close()
            self._loop = None

    async def _serve(self, loop: asyncio.AbstractEventLoop) -> None:
        self._server = await asyncio.start_server(self._handle_conn, self.host, self.port)
        # Update assigned port if port=0 was passed in tests
        sockets = self._server.sockets
        if sockets:
            self.port = int(sockets[0].getsockname()[1])
        self._started_evt.set()
        logger.info("Jarvis 4K 3D HUD live at %s", self.url)

        telemetry_task = asyncio.create_task(self._telemetry_loop())
        try:
            while not self._stop_requested:
                await asyncio.sleep(0.1)
        finally:
            telemetry_task.cancel()
            try:
                await telemetry_task
            except asyncio.CancelledError:
                pass
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()

    async def _telemetry_loop(self) -> None:
        while not self._stop_requested:
            if self._clients:
                snap = await asyncio.to_thread(self.collector.snapshot)
                msg = json.dumps({"type": "telemetry", "data": snap, "state": self._state}, default=str)
                self._schedule_broadcast(msg)
            await asyncio.sleep(self.telemetry_interval)

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        except Exception:
            writer.close()
            return

        lines = raw_head.decode("utf-8", errors="replace").split("\r\n")
        if not lines or " " not in lines[0]:
            writer.close()
            return
        method, raw_path, _ = lines[0].split(" ", 2)
        path = raw_path.split("?", 1)[0]
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if headers.get("upgrade", "").lower() == "websocket" and "sec-websocket-key" in headers:
            await self._handle_websocket(reader, writer, headers["sec-websocket-key"])
            return

        content_len = int(headers.get("content-length", "0") or "0")
        body = await reader.readexactly(content_len) if content_len > 0 else b""
        await self._handle_http(method.upper(), path, body, writer)

    async def _handle_http(
        self,
        method: str,
        path: str,
        body: bytes,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            if method == "GET" and path == "/api/telemetry":
                snap = await asyncio.to_thread(self.collector.snapshot)
                payload = json.dumps({"ok": True, "telemetry": snap, "state": self._state}, default=str).encode("utf-8")
                await self._send_http(writer, 200, "application/json", payload)
                return

            if method == "POST" and path == "/api/command":
                data = json.loads(body.decode("utf-8") or "{}")
                result = await asyncio.to_thread(self._dispatch_ui_message, data)
                payload = json.dumps(result, default=str).encode("utf-8")
                await self._send_http(writer, 200, "application/json", payload)
                return

            if method == "GET":
                rel = "index.html" if path in {"/", ""} else path.lstrip("/")
                if rel.startswith("static/"):
                    rel = rel[len("static/") :]
                candidate = (STATIC_DIR / rel).resolve()
                if STATIC_DIR.resolve() in candidate.parents and candidate.is_file():
                    ctype, _ = mimetypes.guess_type(str(candidate))
                    await self._send_http(writer, 200, ctype or "application/octet-stream", candidate.read_bytes())
                    return

            await self._send_http(writer, 404, "text/plain", b"Not Found")
        finally:
            try:
                writer.close()
            except Exception:
                pass

    @staticmethod
    async def _send_http(writer: asyncio.StreamWriter, status: int, content_type: str, body: bytes) -> None:
        reason = {200: "OK", 404: "Not Found", 400: "Bad Request"}.get(status, "OK")
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Cache-Control: no-store\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(head + body)
        await writer.drain()

    async def _handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        ws_key: str,
    ) -> None:
        accept = base64.b64encode(hashlib.sha1((ws_key + _WS_GUID).encode("utf-8")).digest()).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("utf-8")
        writer.write(handshake)
        await writer.drain()

        self._clients.add(writer)
        try:
            # Push immediate snapshot upon connect
            snap = await asyncio.to_thread(self.collector.snapshot)
            init_msg = json.dumps({"type": "telemetry", "data": snap, "state": self._state}, default=str)
            writer.write(encode_ws_frame(init_msg.encode("utf-8"), opcode=0x1))
            await writer.drain()

            while not self._stop_requested:
                frame = await read_ws_frame(reader)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:  # Close
                    break
                if opcode == 0x9:  # Ping -> Pong
                    writer.write(encode_ws_frame(payload, opcode=0xA))
                    await writer.drain()
                    continue
                if opcode == 0x1:
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                        res = await asyncio.to_thread(self._dispatch_ui_message, msg)
                        reply = json.dumps({"type": "command_result", "data": res}, default=str)
                        writer.write(encode_ws_frame(reply.encode("utf-8"), opcode=0x1))
                        await writer.drain()
                    except Exception as exc:
                        err = json.dumps({"type": "command_result", "data": {"ok": False, "error": str(exc)}})
                        writer.write(encode_ws_frame(err.encode("utf-8"), opcode=0x1))
                        await writer.drain()
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            pass
        finally:
            self._clients.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    def _dispatch_ui_message(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Handle HUD button/command interactions safely in a worker thread."""
        kind = str(msg.get("type", "action")).lower()
        if kind == "command" or "text" in msg:
            text = str(msg.get("text", "")).strip()
            if not text:
                return {"ok": False, "error": "Empty command."}
            self.emit_event("transcript", {"role": "user", "text": text, "source": "hud"})
            if self.command_handler:
                return self.command_handler(text)
            # Standalone fallback using FastRouter
            from brain.fast_router import FastRouter

            res = FastRouter(self.control).route(text)
            reply = res.response_text if res.matched else "HUD standalone mode: start jarvis_daemon.py --hud for LLM chat."
            self.emit_event(
                "transcript",
                {"role": "jarvis", "text": reply, "path": "fast_router" if res.matched else "hud", "elapsed_ms": round(res.elapsed_ms, 2)},
            )
            return {"ok": res.ok, "response": reply, "path": "fast_router" if res.matched else "hud"}

        if self.action_handler:
            return self.action_handler(msg)

        action = str(msg.get("action", "")).lower()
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


def main() -> int:
    import argparse
    import signal

    parser = argparse.ArgumentParser(description="Jarvis 4K 3D Iron Man HUD Standalone Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="Open HUD automatically in app-mode browser.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
    control = WinFullControl()
    server = JarvisHudServer(control=control, host=args.host, port=args.port)
    url = server.start()
    print(f"Jarvis 4K 3D HUD live at {url}")
    if args.open:
        open_hud_window(url)

    stop_evt = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop_evt.set())
    signal.signal(signal.SIGTERM, lambda *_: stop_evt.set())
    try:
        while not stop_evt.is_set():
            time.sleep(0.25)
    finally:
        server.stop()
        control.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
