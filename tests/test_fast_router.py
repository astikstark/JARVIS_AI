"""Unit & latency tests for brain/fast_router.py (<50ms deterministic routing)."""

from __future__ import annotations

from typing import Any

from brain.fast_router import FastRouter


class FakeControl:
    """Deterministic stub mimicking WinFullControl for fast-router testing."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.volume = 50
        self.muted = False
        self.brightness = 70

    def set_volume(self, level: int) -> dict[str, Any]:
        self.volume = level
        self.calls.append(("set_volume", level))
        return {"ok": True, "volume": level}

    def adjust_volume(self, delta: int) -> dict[str, Any]:
        self.volume = max(0, min(100, self.volume + delta))
        self.calls.append(("adjust_volume", delta))
        return {"ok": True, "volume": self.volume}

    def set_mute(self, muted: bool) -> dict[str, Any]:
        self.muted = muted
        self.calls.append(("set_mute", muted))
        return {"ok": True, "muted": muted}

    def toggle_mute(self) -> dict[str, Any]:
        self.muted = not self.muted
        self.calls.append(("toggle_mute", self.muted))
        return {"ok": True, "muted": self.muted}

    def set_brightness(self, level: int | None = None, delta: int | None = None) -> dict[str, Any]:
        if delta is not None and level is None:
            self.brightness = max(0, min(100, self.brightness + delta))
        else:
            self.brightness = int(level or 50)
        self.calls.append(("set_brightness", self.brightness))
        return {"ok": True, "brightness": self.brightness}

    def lock_screen(self) -> dict[str, Any]:
        self.calls.append(("lock_screen", True))
        return {"ok": True, "locked": True}

    def media_control(self, action: str) -> dict[str, Any]:
        self.calls.append(("media_control", action))
        return {"ok": True, "action": action}

    def snap_window(self, position: str) -> dict[str, Any]:
        self.calls.append(("snap_window", position))
        return {"ok": True, "position": position}

    def manage_window(self, action: str) -> dict[str, Any]:
        self.calls.append(("manage_window", action))
        return {"ok": True, "action": action}

    def switch_virtual_desktop(self, direction: str) -> dict[str, Any]:
        self.calls.append(("switch_virtual_desktop", direction))
        return {"ok": True, "action": direction}

    def launch_app(self, app_name: str) -> dict[str, Any]:
        self.calls.append(("launch_app", app_name))
        return {"ok": True, "app": app_name}

    def close_app(self, app_name: str) -> dict[str, Any]:
        self.calls.append(("close_app", app_name))
        return {"ok": True, "app": app_name}

    def get_battery_status(self) -> dict[str, Any]:
        self.calls.append(("get_battery_status", None))
        return {"ok": True, "present": True, "percent": 82, "plugged_in": True}

    def get_gpu_status(self) -> dict[str, Any]:
        self.calls.append(("get_gpu_status", None))
        return {"ok": True, "name": "RTX 4050", "gpu_util_percent": 15, "vram_used_mb": 1200, "vram_total_mb": 6141, "temperature_c": 52}

    def get_system_telemetry(self) -> dict[str, Any]:
        self.calls.append(("get_system_telemetry", None))
        return {"ok": True, "cpu_percent": 12.4, "ram_percent": 44.1, "gpu": {"ok": True, "gpu_util_percent": 15}}

    def toggle_wifi(self, enable: bool) -> dict[str, Any]:
        self.calls.append(("toggle_wifi", enable))
        return {"ok": True, "wifi_enabled": enable}

    def toggle_bluetooth(self, enable: bool) -> dict[str, Any]:
        self.calls.append(("toggle_bluetooth", enable))
        return {"ok": True, "bluetooth_enabled": enable}

    def take_screenshot(self) -> dict[str, Any]:
        self.calls.append(("take_screenshot", None))
        return {"ok": True, "path": "shot.png"}

    def read_clipboard(self) -> dict[str, Any]:
        self.calls.append(("read_clipboard", None))
        return {"ok": True, "text": "hello clipboard"}


def test_fast_router_deterministic_commands_under_50ms() -> None:
    ctrl = FakeControl()
    router = FastRouter(ctrl)  # type: ignore[arg-type]

    cases = [
        ("Hey Jarvis, set volume to 60% please", "set_volume", "Volume at 60%."),
        ("volume up", "volume_up", "Volume at 70%."),
        ("mute", "mute", "Muted."),
        ("unmute", "unmute", "Unmuted."),
        ("set brightness to 85", "set_brightness", "Brightness at 85%."),
        ("dim the screen", "brightness_down", "Brightness at 70%."),
        ("lock screen", "lock_screen", "Screen locked."),
        ("pause music", "media_play_pause", "Done."),
        ("next track", "media_next", "Next track."),
        ("snap window left", "snap_window", "Snapped left."),
        ("maximize window", "window_maximize", "Maximized."),
        ("switch to next virtual desktop", "virtual_desktop", "Done."),
        ("open vs code", "open_app", "Opening VS Code."),
        ("close chrome", "close_app", "Closing Chrome."),
        ("check battery", "battery", "Battery 82%, charging."),
        ("check gpu", "gpu", "GPU 15%, 1200 of 6141 MB VRAM, 52C."),
        ("turn off wifi", "wifi_toggle", "Wi-Fi disabled."),
    ]

    for utterance, expected_intent, expected_reply in cases:
        res = router.route(utterance)
        assert res.matched is True, f"Failed to match: {utterance}"
        assert res.intent == expected_intent
        assert res.response_text == expected_reply
        assert res.elapsed_ms < 50.0, f"Router took {res.elapsed_ms:.2f}ms (>50ms) for {utterance}"

    time_res = router.route("what time is it")
    assert time_res.matched is True and time_res.intent == "time" and time_res.elapsed_ms < 50.0
    date_res = router.route("what's the date")
    assert date_res.matched is True and date_res.intent == "date" and date_res.elapsed_ms < 50.0


def test_fast_router_defers_complex_or_multistep_requests_to_llm() -> None:
    ctrl = FakeControl()
    router = FastRouter(ctrl)  # type: ignore[arg-type]

    complex_queries = [
        "Open Chrome and summarize the top AI articles",
        "Write a Python script that monitors GPU temperatures and logs them",
        "Explain how Windows WASAPI exclusive mode works",
        "Search my workspace for memory leaks and fix them",
    ]
    for query in complex_queries:
        res = router.route(query)
        assert res.matched is False, f"Complex query should route to LLM, not fast path: {query}"
        assert res.elapsed_ms < 50.0
    assert len(ctrl.calls) == 0


def test_fast_router_similarity_fallback() -> None:
    ctrl = FakeControl()
    router = FastRouter(ctrl)  # type: ignore[arg-type]

    res = router.route("boost the volume louder")
    assert res.matched is True
    assert res.intent == "volume_up"
    assert res.elapsed_ms < 50.0
