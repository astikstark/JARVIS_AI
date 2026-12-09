"""Zero-latency deterministic Fast-Path Command Router (<50ms).

Intercepts common system commands via compiled regex and lightweight
character/token cosine matching before touching the LLM.
"""

from __future__ import annotations

import datetime as _dt
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from tools.win_full_control import WinFullControl


@dataclass
class RouteResult:
    """Outcome of attempting to fast-route a user utterance."""

    matched: bool
    intent: str = ""
    response_text: str = ""
    ok: bool = True
    elapsed_ms: float = 0.0
    data: dict[str, Any] = field(default_factory=dict)


_LEADING_FILLER_RE = re.compile(
    r"^(?:(?:hey|ok|okay|hi|hello)\s+)?jarvis[\s,:\-]*|"
    r"^(?:please\s+|could\s+you\s+|can\s+you\s+|would\s+you\s+|kindly\s+)+",
    re.I,
)
_TRAILING_FILLER_RE = re.compile(r"[\s,!?.]+(?:please|now|for\s+me)$", re.I)

_MULTI_STEP_GUARD_RE = re.compile(
    r"\b(?:and\s+(?:then|search|find|summarize|read|write|type|click|open|close|play|check|email|send)|"
    r"summarize|explain|analyze|analyse|refactor|debug|create\s+a\s+(?:script|file|project)|write\s+(?:a|an|some))\b",
    re.I,
)

# --- Compiled high-speed deterministic command regexes ---

_VOL_SET_RE = re.compile(r"^(?:set\s+)?(?:master\s+)?(?:volume|sound|audio)\s*(?:level\s*)?(?:to\s*)?(\d{1,3})\s*%?$", re.I)
_VOL_UP_RE = re.compile(r"^(?:turn\s+up\s+(?:the\s+)?volume|volume\s+up|increase\s+(?:the\s+)?volume|louder|raise\s+(?:the\s+)?volume)$", re.I)
_VOL_DOWN_RE = re.compile(r"^(?:turn\s+down\s+(?:the\s+)?volume|volume\s+down|decrease\s+(?:the\s+)?volume|quieter|lower\s+(?:the\s+)?volume)$", re.I)
_MUTE_RE = re.compile(r"^(?:mute(?:\s+(?:the\s+)?(?:audio|sound|volume|speakers?))?|silence\s+audio)$", re.I)
_UNMUTE_RE = re.compile(r"^(?:unmute(?:\s+(?:the\s+)?(?:audio|sound|volume|speakers?))?)$", re.I)
_TOGGLE_MUTE_RE = re.compile(r"^toggle\s+mute$", re.I)

_BRIGHT_SET_RE = re.compile(r"^(?:set\s+)?(?:screen\s+|display\s+)?brightness\s*(?:to\s*)?(\d{1,3})\s*%?$", re.I)
_BRIGHT_UP_RE = re.compile(r"^(?:brightness\s+up|increase\s+brightness|turn\s+up\s+brightness|brighter)$", re.I)
_BRIGHT_DOWN_RE = re.compile(r"^(?:brightness\s+down|decrease\s+brightness|turn\s+down\s+brightness|dim(?:\s+the)?\s+screen)$", re.I)

_LOCK_RE = re.compile(r"^lock(?:\s+(?:the\s+|my\s+)?(?:screen|pc|computer|laptop|workstation))?$", re.I)

_MEDIA_PLAY_PAUSE_RE = re.compile(r"^(?:play\s*/?\s*pause|play|pause|resume)(?:\s+(?:music|media|video|playback|track|song))?$", re.I)
_MEDIA_NEXT_RE = re.compile(r"^(?:next(?:\s+(?:track|song))?|skip(?:\s+(?:track|song))?)$", re.I)
_MEDIA_PREV_RE = re.compile(r"^(?:previous(?:\s+(?:track|song))?|prev(?:\s+(?:track|song))?|last\s+(?:track|song))$", re.I)
_MEDIA_STOP_RE = re.compile(r"^stop(?:\s+(?:music|media|playback))$", re.I)

_SNAP_RE = re.compile(
    r"^(?:snap|tile|dock|move)\s+(?:the\s+|this\s+|active\s+)?(?:window\s+)?(?:to\s+(?:the\s+)?)?"
    r"(top[\s_-]?left|top[\s_-]?right|bottom[\s_-]?left|bottom[\s_-]?right|left|right|top|bottom|center)$",
    re.I,
)
_WINDOW_MANAGE_RE = re.compile(r"^(maximize|minimize|restore)(?:\s+(?:the\s+|this\s+)?window)?$", re.I)
_DESKTOP_RE = re.compile(
    r"^(?:(?:switch|go|move)\s+(?:to\s+)?(?:the\s+)?)?(?:(next|right|previous|prev|left|new|create|close)\s+)?(?:virtual\s+)?desktop(?:\s+(left|right))?$",
    re.I,
)

_HUD_OPEN_RE = re.compile(
    r"^(?:open|show|launch|display)\s+(?:the\s+|jarvis\s+)?(?:3d\s+|4k\s+)?(?:hud|hologram|dashboard)$",
    re.I,
)
_OPEN_APP_RE = re.compile(r"^(?:open|launch|start|run)\s+([a-z0-9][a-z0-9\s._\-+]{0,40})$", re.I)
_CLOSE_APP_RE = re.compile(r"^(?:close|quit|exit|kill)\s+([a-z0-9][a-z0-9\s._\-+]{0,40})$", re.I)

_BATTERY_RE = re.compile(r"^(?:check\s+|what(?:'s|\s+is)\s+(?:my\s+|the\s+)?)?battery(?:\s+(?:level|status|percentage))?$", re.I)
_GPU_RE = re.compile(r"^(?:check\s+|what(?:'s|\s+is)\s+(?:my\s+|the\s+)?)?(?:gpu|graphics|vram)(?:\s+(?:status|stats|usage|temp|temperature))?$", re.I)
_TELEMETRY_RE = re.compile(r"^(?:check\s+)?(?:system\s+(?:status|stats|telemetry)|cpu\s+and\s+ram|ram\s+usage|cpu\s+usage)$", re.I)

_WIFI_RE = re.compile(r"^(?:turn\s+(on|off)|enable|disable)\s+wi-?fi$", re.I)
_BT_RE = re.compile(r"^(?:turn\s+(on|off)|enable|disable)\s+bluetooth$", re.I)
_TIME_RE = re.compile(
    r"^(?:what\s+time\s+is\s+it|what(?:'s|\s+is)\s+(?:the\s+)?time(?:\s+now)?|current\s+time|tell\s+me\s+the\s+time)$",
    re.I,
)
_DATE_RE = re.compile(
    r"^(?:what(?:'s|\s+is)\s+(?:today'?s?\s+|the\s+)?date|today'?s?\s+date|what\s+day\s+is\s+it)$",
    re.I,
)
_SCREENSHOT_RE = re.compile(r"^(?:take\s+(?:a\s+)?)?screenshot$", re.I)
_CLIPBOARD_READ_RE = re.compile(r"^(?:read|check|what(?:'s|\s+is)\s+(?:on|in)\s+(?:my\s+)?)(?:the\s+)?clipboard$", re.I)


def _normalize_utterance(text: str) -> str:
    cleaned = (text or "").strip()
    # Repeatedly strip leading filler/wake words
    for _ in range(3):
        nxt = _LEADING_FILLER_RE.sub("", cleaned).strip()
        if nxt == cleaned:
            break
        cleaned = nxt
    cleaned = _TRAILING_FILLER_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"[?!.]+$", "", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def _char_ngram_vector(text: str) -> Counter[str]:
    """Build lightweight word + 3-gram vector for zero-latency semantic fallback."""
    norm = re.sub(r"[^a-z0-9\s]", "", text.lower()).strip()
    vec: Counter[str] = Counter()
    for word in norm.split():
        vec[f"w:{word}"] += 2
        padded = f"^{word}$"
        for i in range(max(1, len(padded) - 2)):
            vec[f"g:{padded[i:i+3]}"] += 1
    return vec


def _cosine_similarity(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a.keys()) & set(b.keys())
    if not common:
        return 0.0
    dot = sum(a[k] * b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class FastRouter:
    """Deterministic <50ms fast-path command router."""

    def __init__(
        self,
        control: WinFullControl,
        similarity_threshold: float = 0.72,
        on_open_hud: Optional[Callable[[], dict[str, Any]]] = None,
    ) -> None:
        self.control = control
        self.similarity_threshold = similarity_threshold
        self.on_open_hud = on_open_hud
        self._intent_handlers: dict[str, tuple[str, Callable[[], RouteResult]]] = {
            "volume_up": ("volume up", self._do_volume_up),
            "volume_down": ("volume down", self._do_volume_down),
            "mute": ("mute audio", self._do_mute),
            "unmute": ("unmute audio", self._do_unmute),
            "brightness_up": ("brightness up", self._do_brightness_up),
            "brightness_down": ("brightness down", self._do_brightness_down),
            "lock_screen": ("lock screen", self._do_lock),
            "media_play_pause": ("play pause media", lambda: self._do_media("play_pause", "Done.")),
            "media_next": ("next track", lambda: self._do_media("next", "Next track.")),
            "media_prev": ("previous track", lambda: self._do_media("previous", "Previous track.")),
            "snap_left": ("snap window left", lambda: self._do_snap("left")),
            "snap_right": ("snap window right", lambda: self._do_snap("right")),
            "maximize": ("maximize window", lambda: self._do_manage_window("maximize", "Maximized.")),
            "minimize": ("minimize window", lambda: self._do_manage_window("minimize", "Minimized.")),
            "battery": ("check battery status", self._do_battery),
            "gpu": ("check gpu stats", self._do_gpu),
            "telemetry": ("check system status", self._do_telemetry),
            "screenshot": ("take screenshot", self._do_screenshot),
        }
        self._canonical_vectors: list[tuple[str, Counter[str]]] = [
            ("volume_up", _char_ngram_vector("boost volume louder sound up")),
            ("volume_down", _char_ngram_vector("lower volume quieter sound down")),
            ("mute", _char_ngram_vector("mute silence audio sound off")),
            ("unmute", _char_ngram_vector("unmute restore audio sound on")),
            ("lock_screen", _char_ngram_vector("lock screen laptop computer")),
            ("battery", _char_ngram_vector("battery charge power level left")),
            ("gpu", _char_ngram_vector("nvidia gpu graphics vram temperature")),
            ("telemetry", _char_ngram_vector("system health cpu memory ram usage")),
            ("snap_left", _char_ngram_vector("snap window left half")),
            ("snap_right", _char_ngram_vector("snap window right half")),
        ]

    # --- Concrete execution helpers (concise British-butler replies) ---

    def _do_volume_set(self, level: int) -> RouteResult:
        clamped = max(0, min(100, level))
        res = self.control.set_volume(clamped)
        ok = bool(res.get("ok"))
        return RouteResult(
            matched=True,
            intent="set_volume",
            ok=ok,
            response_text=f"Volume at {clamped}%." if ok else "Volume adjustment failed.",
            data=res,
        )

    def _do_volume_up(self) -> RouteResult:
        res = self.control.adjust_volume(10)
        ok = bool(res.get("ok"))
        vol = res.get("volume")
        msg = f"Volume at {vol}%." if ok and vol is not None else ("Volume up." if ok else "Volume adjustment failed.")
        return RouteResult(matched=True, intent="volume_up", ok=ok, response_text=msg, data=res)

    def _do_volume_down(self) -> RouteResult:
        res = self.control.adjust_volume(-10)
        ok = bool(res.get("ok"))
        vol = res.get("volume")
        msg = f"Volume at {vol}%." if ok and vol is not None else ("Volume down." if ok else "Volume adjustment failed.")
        return RouteResult(matched=True, intent="volume_down", ok=ok, response_text=msg, data=res)

    def _do_mute(self) -> RouteResult:
        res = self.control.set_mute(True)
        ok = bool(res.get("ok"))
        return RouteResult(matched=True, intent="mute", ok=ok, response_text="Muted." if ok else "Mute failed.", data=res)

    def _do_unmute(self) -> RouteResult:
        res = self.control.set_mute(False)
        ok = bool(res.get("ok"))
        return RouteResult(matched=True, intent="unmute", ok=ok, response_text="Unmuted." if ok else "Unmute failed.", data=res)

    def _do_brightness_set(self, level: int) -> RouteResult:
        clamped = max(0, min(100, level))
        res = self.control.set_brightness(level=clamped)
        ok = bool(res.get("ok"))
        return RouteResult(
            matched=True,
            intent="set_brightness",
            ok=ok,
            response_text=f"Brightness at {clamped}%." if ok else "Brightness failed.",
            data=res,
        )

    def _do_brightness_up(self) -> RouteResult:
        res = self.control.set_brightness(delta=15)
        ok = bool(res.get("ok"))
        lvl = res.get("brightness")
        msg = f"Brightness at {lvl}%." if ok and lvl is not None else ("Brightness up." if ok else "Brightness failed.")
        return RouteResult(matched=True, intent="brightness_up", ok=ok, response_text=msg, data=res)

    def _do_brightness_down(self) -> RouteResult:
        res = self.control.set_brightness(delta=-15)
        ok = bool(res.get("ok"))
        lvl = res.get("brightness")
        msg = f"Brightness at {lvl}%." if ok and lvl is not None else ("Screen dimmed." if ok else "Brightness failed.")
        return RouteResult(matched=True, intent="brightness_down", ok=ok, response_text=msg, data=res)

    def _do_lock(self) -> RouteResult:
        res = self.control.lock_screen()
        ok = bool(res.get("ok"))
        return RouteResult(matched=True, intent="lock_screen", ok=ok, response_text="Screen locked." if ok else "Lock failed.", data=res)

    def _do_media(self, action: str, reply: str) -> RouteResult:
        res = self.control.media_control(action)
        ok = bool(res.get("ok"))
        return RouteResult(matched=True, intent=f"media_{action}", ok=ok, response_text=reply if ok else "Media control failed.", data=res)

    def _do_snap(self, position: str) -> RouteResult:
        norm_pos = position.lower().replace(" ", "_").replace("-", "_")
        res = self.control.snap_window(norm_pos)
        ok = bool(res.get("ok"))
        label = norm_pos.replace("_", " ")
        return RouteResult(matched=True, intent="snap_window", ok=ok, response_text=f"Snapped {label}." if ok else "Window snap failed.", data=res)

    def _do_manage_window(self, action: str, reply: str) -> RouteResult:
        res = self.control.manage_window(action)
        ok = bool(res.get("ok"))
        return RouteResult(matched=True, intent=f"window_{action}", ok=ok, response_text=reply if ok else "Window action failed.", data=res)

    def _do_battery(self) -> RouteResult:
        res = self.control.get_battery_status()
        if not res.get("ok"):
            return RouteResult(matched=True, intent="battery", ok=False, response_text="Battery check failed.", data=res)
        if not res.get("present", True):
            return RouteResult(matched=True, intent="battery", ok=True, response_text="Running on AC power.", data=res)
        pct = res.get("percent", "?")
        state = "charging" if res.get("plugged_in") else "on battery"
        return RouteResult(matched=True, intent="battery", ok=True, response_text=f"Battery {pct}%, {state}.", data=res)

    def _do_gpu(self) -> RouteResult:
        res = self.control.get_gpu_status()
        if not res.get("ok"):
            return RouteResult(matched=True, intent="gpu", ok=False, response_text="GPU telemetry unavailable.", data=res)
        util = res.get("gpu_util_percent", 0)
        used = res.get("vram_used_mb", 0)
        total = res.get("vram_total_mb", 0)
        temp = res.get("temperature_c", "?")
        return RouteResult(
            matched=True,
            intent="gpu",
            ok=True,
            response_text=f"GPU {util}%, {used} of {total} MB VRAM, {temp}C.",
            data=res,
        )

    def _do_telemetry(self) -> RouteResult:
        res = self.control.get_system_telemetry()
        if not res.get("ok"):
            return RouteResult(matched=True, intent="telemetry", ok=False, response_text="Telemetry failed.", data=res)
        cpu = res.get("cpu_percent", 0)
        ram = res.get("ram_percent", 0)
        gpu = res.get("gpu", {})
        if gpu.get("ok"):
            msg = f"CPU {cpu}%, RAM {ram}%, GPU {gpu.get('gpu_util_percent', 0)}%."
        else:
            msg = f"CPU {cpu}%, RAM {ram}%."
        return RouteResult(matched=True, intent="telemetry", ok=True, response_text=msg, data=res)

    def _do_screenshot(self) -> RouteResult:
        res = self.control.take_screenshot()
        ok = bool(res.get("ok"))
        return RouteResult(matched=True, intent="screenshot", ok=ok, response_text="Screenshot saved." if ok else "Screenshot failed.", data=res)

    # --- Main entry point ---

    def route(self, transcript: str) -> RouteResult:
        """Attempt to match and execute a transcript in <50ms."""
        t0 = time.perf_counter()
        norm = _normalize_utterance(transcript)
        if not norm:
            return RouteResult(matched=False, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

        # Defer multi-step / complex natural language to the LLM agent
        if _MULTI_STEP_GUARD_RE.search(norm):
            return RouteResult(matched=False, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

        res: Optional[RouteResult] = None

        if m := _VOL_SET_RE.match(norm):
            res = self._do_volume_set(int(m.group(1)))
        elif _VOL_UP_RE.match(norm):
            res = self._do_volume_up()
        elif _VOL_DOWN_RE.match(norm):
            res = self._do_volume_down()
        elif _MUTE_RE.match(norm):
            res = self._do_mute()
        elif _UNMUTE_RE.match(norm):
            res = self._do_unmute()
        elif _TOGGLE_MUTE_RE.match(norm):
            out = self.control.toggle_mute()
            ok = bool(out.get("ok"))
            reply = ("Muted." if out.get("muted") else "Unmuted.") if ok else "Mute toggle failed."
            res = RouteResult(matched=True, intent="toggle_mute", ok=ok, response_text=reply, data=out)
        elif m := _BRIGHT_SET_RE.match(norm):
            res = self._do_brightness_set(int(m.group(1)))
        elif _BRIGHT_UP_RE.match(norm):
            res = self._do_brightness_up()
        elif _BRIGHT_DOWN_RE.match(norm):
            res = self._do_brightness_down()
        elif _LOCK_RE.match(norm):
            res = self._do_lock()
        elif _MEDIA_PLAY_PAUSE_RE.match(norm):
            res = self._do_media("play_pause", "Done.")
        elif _MEDIA_NEXT_RE.match(norm):
            res = self._do_media("next", "Next track.")
        elif _MEDIA_PREV_RE.match(norm):
            res = self._do_media("previous", "Previous track.")
        elif _MEDIA_STOP_RE.match(norm):
            res = self._do_media("stop", "Stopped.")
        elif m := _SNAP_RE.match(norm):
            res = self._do_snap(m.group(1))
        elif m := _WINDOW_MANAGE_RE.match(norm):
            act = m.group(1).lower()
            reply = {"maximize": "Maximized.", "minimize": "Minimized.", "restore": "Restored."}[act]
            res = self._do_manage_window(act, reply)
        elif m := _DESKTOP_RE.match(norm):
            d = (m.group(1) or m.group(2) or "right").lower()
            out = self.control.switch_virtual_desktop(d)
            ok = bool(out.get("ok"))
            res = RouteResult(matched=True, intent="virtual_desktop", ok=ok, response_text="Done." if ok else "Desktop switch failed.", data=out)
        elif _BATTERY_RE.match(norm):
            res = self._do_battery()
        elif _GPU_RE.match(norm):
            res = self._do_gpu()
        elif _TELEMETRY_RE.match(norm):
            res = self._do_telemetry()
        elif m := _WIFI_RE.match(norm):
            enable = (m.group(1) or ("enable" if "enable" in norm.lower() else "off")).lower() in {"on", "enable"}
            out = self.control.toggle_wifi(enable)
            ok = bool(out.get("ok"))
            res = RouteResult(
                matched=True,
                intent="wifi_toggle",
                ok=ok,
                response_text=("Wi-Fi enabled." if enable else "Wi-Fi disabled.") if ok else "Wi-Fi toggle failed.",
                data=out,
            )
        elif m := _BT_RE.match(norm):
            enable = (m.group(1) or ("enable" if "enable" in norm.lower() else "off")).lower() in {"on", "enable"}
            out = self.control.toggle_bluetooth(enable)
            ok = bool(out.get("ok"))
            res = RouteResult(
                matched=True,
                intent="bluetooth_toggle",
                ok=ok,
                response_text=("Bluetooth enabled." if enable else "Bluetooth disabled.") if ok else "Bluetooth toggle failed.",
                data=out,
            )
        elif _TIME_RE.match(norm):
            now_str = _dt.datetime.now().strftime("%I:%M %p").lstrip("0")
            res = RouteResult(matched=True, intent="time", ok=True, response_text=f"It's {now_str}.")
        elif _DATE_RE.match(norm):
            date_str = _dt.datetime.now().strftime("%A, %B %d")
            res = RouteResult(matched=True, intent="date", ok=True, response_text=f"Today is {date_str}.")
        elif _SCREENSHOT_RE.match(norm):
            res = self._do_screenshot()
        elif _CLIPBOARD_READ_RE.match(norm):
            out = self.control.read_clipboard()
            clip = (out.get("text") or "").strip()
            if not out.get("ok"):
                res = RouteResult(matched=True, intent="read_clipboard", ok=False, response_text="Clipboard unavailable.", data=out)
            elif not clip:
                res = RouteResult(matched=True, intent="read_clipboard", ok=True, response_text="Clipboard is empty.", data=out)
            else:
                preview = clip[:100] + ("..." if len(clip) > 100 else "")
                res = RouteResult(matched=True, intent="read_clipboard", ok=True, response_text=f"Clipboard reads: {preview}", data=out)
        elif _HUD_OPEN_RE.match(norm):
            if self.on_open_hud is not None:
                out = self.on_open_hud()
                ok = bool(out.get("ok", True))
                res = RouteResult(matched=True, intent="open_hud", ok=ok, response_text="Opening Jarvis HUD." if ok else "HUD launch failed.", data=out)
            else:
                res = RouteResult(matched=True, intent="open_hud", ok=False, response_text="HUD server is not enabled.")
        elif m := _OPEN_APP_RE.match(norm):
            app = m.group(1).strip()
            if app.lower() not in {"the", "this", "a", "an", "it"}:
                out = self.control.launch_app(app)
                ok = bool(out.get("ok"))
                pretty = "VS Code" if app.lower() in {"vs code", "vscode", "code"} else app.title()
                res = RouteResult(
                    matched=True,
                    intent="open_app",
                    ok=ok,
                    response_text=f"Opening {pretty}." if ok else f"Could not open {pretty}.",
                    data=out,
                )
        elif m := _CLOSE_APP_RE.match(norm):
            app = m.group(1).strip()
            if app.lower() not in {"the", "this", "a", "an", "it"}:
                out = self.control.close_app(app)
                ok = bool(out.get("ok"))
                res = RouteResult(
                    matched=True,
                    intent="close_app",
                    ok=ok,
                    response_text=f"Closing {app.title()}." if ok else f"Could not close {app.title()}.",
                    data=out,
                )

        # Stage 2: Lightweight n-gram cosine similarity fallback for phrasing variations
        if res is None:
            q_vec = _char_ngram_vector(norm)
            best_intent = ""
            best_score = 0.0
            for intent_name, canon_vec in self._canonical_vectors:
                score = _cosine_similarity(q_vec, canon_vec)
                if score > best_score:
                    best_score = score
                    best_intent = intent_name
            if best_score >= self.similarity_threshold and best_intent in self._intent_handlers:
                _, handler = self._intent_handlers[best_intent]
                res = handler()

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if res is None:
            return RouteResult(matched=False, elapsed_ms=elapsed_ms)
        res.elapsed_ms = elapsed_ms
        return res
