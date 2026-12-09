"""Unit and live WebSocket/HTTP integration tests for the Jarvis 4K 3D HUD."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time

import httpx

from brain.fast_router import FastRouter
from hud.server import JarvisHudServer, TelemetryCollector
from tools.safety import SafetyGuard
from tools.win_full_control import WinFullControl


def _ws_masked_text_frame(text: str) -> bytes:
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    header = bytearray([0x81])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    else:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked


def _recv_exact(sock: socket.socket, n: int, leftover: bytearray) -> bytes:
    while len(leftover) < n:
        chunk = sock.recv(max(4096, n - len(leftover)))
        if not chunk:
            raise EOFError("Socket closed prematurely")
        leftover.extend(chunk)
    out = bytes(leftover[:n])
    del leftover[:n]
    return out


def _read_unmasked_ws_text(sock: socket.socket, leftover: bytearray) -> str:
    b1, b2 = _recv_exact(sock, 2, leftover)
    assert (b1 & 0x0F) == 0x1
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2, leftover))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8, leftover))[0]
    return _recv_exact(sock, length, leftover).decode("utf-8")


def test_telemetry_collector_snapshot() -> None:
    ctrl = WinFullControl(safety_guard=SafetyGuard())
    collector = TelemetryCollector(ctrl)
    try:
        snap = collector.snapshot()
        assert snap["cpu"]["cores_logical"] >= 1
        assert len(snap["cpu"]["per_core"]) >= 1
        assert snap["memory"]["total_gb"] > 0
        assert snap["disk"]["total_gb"] > 0
        assert snap["gpu"]["ok"] is True
        assert snap["gpu"]["vram_total_mb"] > 0
        assert snap["audio"]["ok"] is True
    finally:
        collector.close()


def test_hud_http_static_security_and_websocket_stream() -> None:
    ctrl = WinFullControl(safety_guard=SafetyGuard())
    server = JarvisHudServer(control=ctrl, host="127.0.0.1", port=0, telemetry_hz=10.0)
    url = server.start()
    try:
        with httpx.Client(timeout=5.0) as client:
            r_idx = client.get(f"{url}/")
            assert r_idx.status_code == 200
            assert "J.A.R.V.I.S." in r_idx.text

            r_gl = client.get(f"{url}/static/webgl_core.js")
            assert r_gl.status_code == 200 and "JarvisHologram3D" in r_gl.text

            r_tel = client.get(f"{url}/api/telemetry")
            assert r_tel.status_code == 200
            assert r_tel.json()["telemetry"]["gpu"]["ok"] is True

            # Path traversal must be rejected
            r_trav = client.get(f"{url}/static/../../config.py")
            assert r_trav.status_code == 404

            # Fast command endpoint
            r_cmd = client.post(f"{url}/api/command", json={"type": "command", "text": "check gpu"})
            assert r_cmd.status_code == 200
            assert r_cmd.json()["ok"] is True

        # Live RFC-6455 WebSocket handshake + telemetry push + command roundtrip
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        with socket.create_connection(("127.0.0.1", server.port), timeout=5.0) as sock:
            req = (
                f"GET /ws HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode("utf-8")
            sock.sendall(req)
            resp = bytearray()
            while b"\r\n\r\n" not in resp:
                resp.extend(sock.recv(1024))
            sep = resp.index(b"\r\n\r\n") + 4
            assert b"101 Switching Protocols" in bytes(resp[:sep])
            leftover = bytearray(resp[sep:])

            first_msg = json.loads(_read_unmasked_ws_text(sock, leftover))
            assert first_msg["type"] == "telemetry"
            assert first_msg["data"]["gpu"]["ok"] is True

            # Push custom command through WebSocket
            sock.sendall(_ws_masked_text_frame(json.dumps({"type": "command", "text": "what time is it"})))
            # Drain until command_result arrives (skipping any telemetry tick)
            got_result = None
            deadline = time.time() + 3.0
            while time.time() < deadline:
                pkt = json.loads(_read_unmasked_ws_text(sock, leftover))
                if pkt.get("type") == "command_result":
                    got_result = pkt["data"]
                    break
            assert got_result is not None and got_result["ok"] is True
    finally:
        server.stop()


def test_fast_router_open_hud_intent() -> None:
    ctrl = WinFullControl(safety_guard=SafetyGuard())
    called = []
    router = FastRouter(ctrl, on_open_hud=lambda: called.append(True) or {"ok": True})
    res = router.route("Hey Jarvis, open the 3d hud")
    assert res.matched is True
    assert res.intent == "open_hud"
    assert res.ok is True
    assert res.elapsed_ms < 50.0
    assert len(called) == 1
