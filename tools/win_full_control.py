"""Windows 11 system, UI, audio, file, and browser control tools for Jarvis.

Covers:
1. Unrestricted PowerShell & WMI/CIM + WSL2 execution (guarded by SafetyGuard).
2. Windows UI Automation (`uiautomation` & `pywinauto`).
3. Window, Display, App/UWP Launcher & Virtual Desktop control (`pywin32`, `pygetwindow`, `screen_brightness_control`).
4. Master/per-app Audio, Media keys, Clipboard & CPU/RAM/Battery/NVIDIA GPU telemetry (`pycaw`, `psutil`, `pynvml`, `pyperclip`).
5. File system, Workspace, VS Code, Archive & Git automation.
6. Active Browser Control via Playwright / Chrome DevTools Protocol (CDP).
7. Precision mouse/keyboard/screenshot fallback (`pyautogui`).
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

import psutil
import pyperclip
from tools.safety import SafetyAssessment, SafetyGuard

logger = logging.getLogger("jarvis.tools")

_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS = 0x00000008

# Win32 Virtual Key codes for instant hardware-level media & virtual-desktop control
_VK_MEDIA_NEXT_TRACK = 0xB0
_VK_MEDIA_PREV_TRACK = 0xB1
_VK_MEDIA_STOP = 0xB2
_VK_MEDIA_PLAY_PAUSE = 0xB3
_VK_LWIN = 0x5B
_VK_LCONTROL = 0xA2
_VK_LEFT = 0x25
_VK_RIGHT = 0x27
_VK_D = 0x44
_VK_F4 = 0x73
_KEYEVENTF_KEYUP = 0x0002

_APP_ALIASES: dict[str, str] = {
    "vs code": "code",
    "vscode": "code",
    "visual studio code": "code",
    "code": "code",
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "notepad": "notepad",
    "terminal": "wt",
    "windows terminal": "wt",
    "wt": "wt",
    "powershell": "powershell",
    "cmd": "cmd",
    "command prompt": "cmd",
    "explorer": "explorer",
    "file explorer": "explorer",
    "files": "explorer",
    "calculator": "calc",
    "calc": "calc",
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "task manager": "taskmgr",
    "paint": "mspaint",
    "snipping tool": "ms-screenclip:",
    "control panel": "control",
    "spotify": "spotify",
    "discord": "discord",
    "slack": "slack",
    "word": "winword",
    "excel": "excel",
    "powerpoint": "powerpnt",
    "outlook": "outlook",
    "vlc": "vlc",
    "obs": "obs64",
}

_SKIP_SEARCH_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}


@contextlib.contextmanager
def _com_thread() -> Iterator[None]:
    """Initialize COM apartment safely for worker threads calling pycaw/WMI/UIA."""
    initialized = False
    try:
        import pythoncom  # type: ignore

        pythoncom.CoInitialize()
        initialized = True
    except Exception:
        pass
    try:
        yield
    finally:
        if initialized:
            try:
                import pythoncom  # type: ignore

                pythoncom.CoUninitialize()
            except Exception:
                pass


def _send_vk(vk_code: int) -> None:
    import win32api  # type: ignore

    win32api.keybd_event(vk_code, 0, 0, 0)
    time.sleep(0.01)
    win32api.keybd_event(vk_code, 0, _KEYEVENTF_KEYUP, 0)


def _send_vk_combo(*vk_codes: int) -> None:
    import win32api  # type: ignore

    for vk in vk_codes:
        win32api.keybd_event(vk, 0, 0, 0)
        time.sleep(0.01)
    for vk in reversed(vk_codes):
        win32api.keybd_event(vk, 0, _KEYEVENTF_KEYUP, 0)
        time.sleep(0.01)


def _get_endpoint_volume():
    """Return IAudioEndpointVolume from pycaw across old/new pycaw versions."""
    import pycaw.pycaw as pc  # type: ignore

    speakers = pc.AudioUtilities.GetSpeakers()
    if hasattr(speakers, "EndpointVolume"):
        return speakers.EndpointVolume
    from comtypes import CLSCTX_ALL  # type: ignore
    from ctypes import POINTER, cast

    interface = speakers.Activate(pc.IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(interface, POINTER(pc.IAudioEndpointVolume))


class WinFullControl:
    """Unified, modular Windows 11 full-control facade for Jarvis."""

    def __init__(
        self,
        safety_guard: Optional[SafetyGuard] = None,
        confirm_callback: Optional[Callable[[SafetyAssessment], bool]] = None,
        cdp_url: str = "http://localhost:9222",
    ) -> None:
        self.safety = safety_guard or SafetyGuard()
        self.confirm_callback = confirm_callback
        self.cdp_url = cdp_url
        self._pw: Any = None
        self._browser: Any = None
        self._owns_browser = False

    def _authorize(
        self,
        action_type: str,
        target: Optional[str] = None,
        command: Optional[str] = None,
        args: Optional[dict[str, Any]] = None,
        preconfirmed: bool = False,
    ) -> tuple[bool, str, SafetyAssessment]:
        assessment = self.safety.assess_action(
            action_type=action_type,
            target=target,
            command=command,
            args=args,
        )
        ok, msg = self.safety.authorize(
            assessment,
            confirm_callback=self.confirm_callback,
            preconfirmed=preconfirmed,
        )
        return ok, msg, assessment

    # ------------------------------------------------------------------
    # 1. PowerShell, WMI/CIM, Services, Network, Power Plans, WSL2
    # ------------------------------------------------------------------

    def run_powershell(
        self,
        command: str,
        timeout: int = 30,
        preconfirmed: bool = False,
    ) -> dict[str, Any]:
        """Execute a PowerShell command via powershell.exe -NoProfile -NonInteractive."""
        ok, msg, assessment = self._authorize(
            "powershell",
            command=command,
            preconfirmed=preconfirmed,
        )
        if not ok:
            return {"ok": False, "blocked": True, "category": assessment.category, "error": msg}

        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    command,
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=_CREATE_NO_WINDOW,
            )
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"PowerShell command timed out after {timeout}s."}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def run_wsl(self, command: str, distro: Optional[str] = None, timeout: int = 30) -> dict[str, Any]:
        """Run a Linux command inside WSL2."""
        ok, msg, assessment = self._authorize("wsl", command=command)
        if not ok:
            return {"ok": False, "blocked": True, "category": assessment.category, "error": msg}

        cmd = ["wsl.exe"]
        if distro:
            cmd.extend(["-d", distro])
        cmd.extend(["-e", "bash", "-lc", command])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=_CREATE_NO_WINDOW,
            )
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def query_wmi(
        self,
        wmi_class: str,
        namespace: str = "root/cimv2",
        properties: Optional[list[str]] = None,
        where: Optional[str] = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Query Windows WMI/CIM objects cleanly."""
        prop_clause = ", ".join(properties) if properties else "*"
        wql = f"SELECT {prop_clause} FROM {wmi_class}"
        if where:
            wql += f" WHERE {where}"
        try:
            with _com_thread():
                import wmi  # type: ignore

                conn = wmi.WMI(namespace=namespace)
                rows = []
                for idx, obj in enumerate(conn.query(wql)):
                    if idx >= limit:
                        break
                    fields = properties or list(getattr(obj, "properties", {}).keys())
                    rows.append({f: getattr(obj, f, None) for f in fields})
                return {"ok": True, "count": len(rows), "items": rows}
        except Exception as exc:
            # Fallback to CIM in PowerShell
            ps = f"Get-CimInstance -Namespace '{namespace}' -ClassName '{wmi_class}'"
            if where:
                ps += f" -Filter \"{where.replace('\"', '`\"')}\""
            ps += f" | Select-Object -First {limit} | ConvertTo-Json -Depth 2"
            res = self.run_powershell(ps)
            if res.get("ok") and res.get("stdout"):
                try:
                    parsed = json.loads(res["stdout"])
                    items = parsed if isinstance(parsed, list) else [parsed]
                    return {"ok": True, "count": len(items), "items": items}
                except Exception:
                    pass
            return {"ok": False, "error": str(exc)}

    def list_services(self, filter_text: str = "", limit: int = 30) -> dict[str, Any]:
        """List Windows services matching an optional substring."""
        flt = filter_text.replace("'", "''")
        ps = (
            f"Get-Service | Where-Object {{ $_.Name -like '*{flt}*' -or $_.DisplayName -like '*{flt}*' }} "
            f"| Select-Object -First {limit} Name, DisplayName, Status, StartType | ConvertTo-Json -Depth 2"
        )
        res = self.run_powershell(ps)
        if not res["ok"]:
            return res
        try:
            data = json.loads(res["stdout"]) if res["stdout"] else []
            items = data if isinstance(data, list) else [data]
            return {"ok": True, "services": items}
        except Exception:
            return {"ok": True, "raw": res["stdout"]}

    def control_service(self, name: str, action: str) -> dict[str, Any]:
        """Start, stop, or restart a Windows service."""
        act = action.strip().lower()
        verb_map = {"start": "Start-Service", "stop": "Stop-Service", "restart": "Restart-Service"}
        if act not in verb_map:
            return {"ok": False, "error": f"Unsupported service action '{action}'."}
        safe_name = name.replace("'", "''")
        return self.run_powershell(f"{verb_map[act]} -Name '{safe_name}' -PassThru | Select-Object Name, Status | ConvertTo-Json")

    def list_processes(self, filter_text: str = "", limit: int = 25) -> dict[str, Any]:
        """List top running processes sorted by memory usage."""
        needle = filter_text.strip().lower()
        procs: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name", "memory_info", "status"]):
            try:
                info = proc.info
                pname = info.get("name") or ""
                if needle and needle not in pname.lower():
                    continue
                mem_mb = round((info["memory_info"].rss / (1024 * 1024)), 1) if info.get("memory_info") else 0.0
                procs.append({"pid": info["pid"], "name": pname, "memory_mb": mem_mb, "status": info.get("status")})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        procs.sort(key=lambda item: item["memory_mb"], reverse=True)
        return {"ok": True, "count": len(procs[:limit]), "processes": procs[:limit]}

    def kill_process(self, name_or_pid: str | int) -> dict[str, Any]:
        """Terminate a process by PID or name."""
        if isinstance(name_or_pid, int) or str(name_or_pid).isdigit():
            pid = int(name_or_pid)
            try:
                proc = psutil.Process(pid)
                pname = proc.name()
                proc.terminate()
                return {"ok": True, "terminated": [{"pid": pid, "name": pname}]}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        target = str(name_or_pid).strip().lower()
        if not target.endswith(".exe"):
            candidates = {target, f"{target}.exe"}
        else:
            candidates = {target}
        killed: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pname = (proc.info.get("name") or "").lower()
                if pname in candidates or target in pname:
                    proc.terminate()
                    killed.append({"pid": proc.info["pid"], "name": proc.info.get("name")})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if not killed:
            return {"ok": False, "error": f"No running process matched '{name_or_pid}'."}
        return {"ok": True, "terminated": killed}

    def get_network_adapters(self) -> dict[str, Any]:
        """List Windows network adapters and status."""
        ps = "Get-NetAdapter | Select-Object Name, InterfaceDescription, Status, LinkSpeed | ConvertTo-Json -Depth 2"
        res = self.run_powershell(ps)
        if res["ok"] and res["stdout"]:
            try:
                parsed = json.loads(res["stdout"])
                return {"ok": True, "adapters": parsed if isinstance(parsed, list) else [parsed]}
            except Exception:
                pass
        return res

    def toggle_wifi(self, enable: bool) -> dict[str, Any]:
        """Enable or disable the Windows Wi-Fi adapter."""
        cmd = "Enable-NetAdapter" if enable else "Disable-NetAdapter"
        ps = f"Get-NetAdapter -Name '*Wi-Fi*','*Wireless*' -ErrorAction SilentlyContinue | {cmd} -Confirm:$false"
        res = self.run_powershell(ps)
        if res["ok"]:
            return {"ok": True, "wifi_enabled": enable, "message": f"Wi-Fi {'enabled' if enable else 'disabled'}."}
        return res

    def toggle_bluetooth(self, enable: bool) -> dict[str, Any]:
        """Toggle Windows Bluetooth radio state using WinRT Radio API via PowerShell."""
        target_state = "On" if enable else "Off"
        ps = f"""
        Add-Type -AssemblyName System.Runtime.WindowsRuntime
        $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]
        function Await($WinRtTask, $ResultType) {{
            $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
            $netTask.Wait(-1) | Out-Null
            $netTask.Result
        }}
        [Windows.Devices.Radios.Radio,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
        [Windows.Devices.Radios.RadioAccessStatus,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
        [Windows.Devices.Radios.RadioState,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
        Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus]) | Out-Null
        $radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
        $bt = $radios | Where-Object {{ $_.Kind -eq 'Bluetooth' }}
        foreach ($r in $bt) {{
            Await ($r.SetStateAsync([Windows.Devices.Radios.RadioState]::{target_state})) ([Windows.Devices.Radios.RadioAccessStatus]) | Out-Null
        }}
        if ($bt) {{ 'OK' }} else {{ 'NO_BT_RADIO' }}
        """
        res = self.run_powershell(ps)
        if res["ok"] and "OK" in res.get("stdout", ""):
            return {"ok": True, "bluetooth_enabled": enable}
        return {"ok": False, "error": res.get("stderr") or res.get("stdout") or "Bluetooth toggle failed."}

    def set_power_plan(self, plan: str) -> dict[str, Any]:
        """Switch Windows power plan ('balanced', 'high_performance', 'power_saver')."""
        aliases = {
            "balanced": "381b4222-f694-41f0-9685-ff5bb260df2e",
            "high": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
            "high_performance": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
            "performance": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
            "power_saver": "a1841308-3541-4fab-bc81-f71556f20b4a",
            "saver": "a1841308-3541-4fab-bc81-f71556f20b4a",
        }
        guid = aliases.get(plan.strip().lower().replace(" ", "_"))
        if not guid:
            return {"ok": False, "error": f"Unknown power plan '{plan}'."}
        res = self.run_powershell(f"powercfg /setactive {guid}")
        if res["ok"]:
            return {"ok": True, "plan": plan, "guid": guid}
        return res

    def list_scheduled_tasks(self, filter_text: str = "", limit: int = 25) -> dict[str, Any]:
        """List Windows scheduled tasks."""
        flt = filter_text.replace("'", "''")
        ps = (
            f"Get-ScheduledTask | Where-Object {{ $_.TaskName -like '*{flt}*' }} "
            f"| Select-Object -First {limit} TaskName, State, TaskPath | ConvertTo-Json -Depth 2"
        )
        res = self.run_powershell(ps)
        if res["ok"] and res["stdout"]:
            try:
                parsed = json.loads(res["stdout"])
                return {"ok": True, "tasks": parsed if isinstance(parsed, list) else [parsed]}
            except Exception:
                pass
        return res

    def get_env_var(self, name: str) -> dict[str, Any]:
        """Read an environment variable."""
        return {"ok": True, "name": name, "value": os.environ.get(name)}

    def set_env_var(self, name: str, value: str, scope: str = "User") -> dict[str, Any]:
        """Set a persistent User or Process environment variable."""
        os.environ[name] = value
        if scope.lower() == "process":
            return {"ok": True, "name": name, "scope": "Process"}
        safe_name = name.replace("'", "''")
        safe_val = value.replace("'", "''")
        safe_scope = "Machine" if scope.lower() == "machine" else "User"
        return self.run_powershell(f"[Environment]::SetEnvironmentVariable('{safe_name}', '{safe_val}', '{safe_scope}')")

    # ------------------------------------------------------------------
    # 2. Windows UI Automation (uiautomation & pywinauto)
    # ------------------------------------------------------------------

    def _find_uia_window(self, window_title: Optional[str] = None):
        import uiautomation as auto  # type: ignore

        if not window_title:
            return auto.GetForegroundControl()
        needle = window_title.strip().lower()
        root = auto.GetRootControl()
        for child in root.GetChildren():
            name = (child.Name or "").lower()
            if needle in name:
                return child
        return auto.WindowControl(searchDepth=1, SubName=window_title)

    def inspect_ui_tree(
        self,
        window_title: Optional[str] = None,
        max_depth: int = 3,
        max_nodes: int = 80,
    ) -> dict[str, Any]:
        """Inspect the accessibility tree of the active or named Windows app."""
        try:
            with _com_thread():
                win = self._find_uia_window(window_title)
                if not win or not win.Exists(0.5, 0.1):
                    return {"ok": False, "error": f"Window '{window_title or 'active'}' not found."}

                nodes: list[dict[str, Any]] = []

                def walk(ctrl: Any, depth: int) -> None:
                    if len(nodes) >= max_nodes or depth > max_depth:
                        return
                    rect = ctrl.BoundingRectangle
                    nodes.append(
                        {
                            "depth": depth,
                            "name": ctrl.Name or "",
                            "control_type": ctrl.ControlTypeName or "",
                            "automation_id": ctrl.AutomationId or "",
                            "rect": [rect.left, rect.top, rect.right, rect.bottom] if rect else None,
                        }
                    )
                    if depth < max_depth:
                        for child in ctrl.GetChildren():
                            if len(nodes) >= max_nodes:
                                break
                            walk(child, depth + 1)

                walk(win, 0)
                return {"ok": True, "window": win.Name, "count": len(nodes), "nodes": nodes}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def read_window_text(self, window_title: Optional[str] = None, max_chars: int = 8000) -> dict[str, Any]:
        """Extract visible text from the active or specified Windows app via UIA."""
        try:
            with _com_thread():
                win = self._find_uia_window(window_title)
                if not win or not win.Exists(0.5, 0.1):
                    return {"ok": False, "error": "Target window not found."}
                chunks: list[str] = []
                seen: set[str] = set()

                def collect(ctrl: Any, depth: int) -> None:
                    if depth > 6 or sum(len(c) for c in chunks) >= max_chars:
                        return
                    for candidate in (ctrl.Name,):
                        if candidate and candidate.strip() and candidate not in seen:
                            seen.add(candidate)
                            chunks.append(candidate.strip())
                    try:
                        vp = ctrl.GetValuePattern()
                        if vp and vp.Value and vp.Value.strip() and vp.Value not in seen:
                            seen.add(vp.Value)
                            chunks.append(vp.Value.strip())
                    except Exception:
                        pass
                    for child in ctrl.GetChildren():
                        collect(child, depth + 1)

                collect(win, 0)
                text = "\n".join(chunks)[:max_chars]
                return {"ok": True, "window": win.Name, "text": text}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def click_ui_element(
        self,
        name: Optional[str] = None,
        automation_id: Optional[str] = None,
        control_type: Optional[str] = None,
        window_title: Optional[str] = None,
    ) -> dict[str, Any]:
        """Click a button, tab, link, or UI control via Windows UI Automation."""
        if not name and not automation_id:
            return {"ok": False, "error": "Provide 'name' or 'automation_id' to click."}
        try:
            with _com_thread():
                import uiautomation as auto  # type: ignore

                win = self._find_uia_window(window_title)
                if not win or not win.Exists(0.5, 0.1):
                    return {"ok": False, "error": "Target window not found."}

                kwargs: dict[str, Any] = {"searchDepth": 8}
                if name:
                    kwargs["SubName"] = name
                if automation_id:
                    kwargs["AutomationId"] = automation_id
                if control_type and hasattr(auto.ControlType, control_type):
                    kwargs["ControlType"] = getattr(auto.ControlType, control_type)

                ctrl = win.Control(**kwargs)
                if not ctrl.Exists(1.0, 0.1):
                    # Fallback to pywinauto UIA backend
                    from pywinauto import Desktop  # type: ignore

                    desk = Desktop(backend="uia")
                    pw_win = desk.window(title_re=f".*{re.escape(window_title)}.*") if window_title else desk.active()
                    spec = pw_win.child_window(title_re=f".*{re.escape(name or '')}.*")
                    spec.click_input()
                    return {"ok": True, "clicked": name or automation_id, "backend": "pywinauto"}

                try:
                    invoke = ctrl.GetInvokePattern()
                    if invoke:
                        invoke.Invoke()
                        return {"ok": True, "clicked": ctrl.Name or automation_id, "method": "InvokePattern"}
                except Exception:
                    pass
                ctrl.Click()
                return {"ok": True, "clicked": ctrl.Name or automation_id, "method": "Click"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_ui_text(
        self,
        text: str,
        name: Optional[str] = None,
        automation_id: Optional[str] = None,
        window_title: Optional[str] = None,
        submit: bool = False,
    ) -> dict[str, Any]:
        """Fill an input box in the active or named Windows application."""
        try:
            with _com_thread():
                win = self._find_uia_window(window_title)
                if not win or not win.Exists(0.5, 0.1):
                    return {"ok": False, "error": "Target window not found."}
                kwargs: dict[str, Any] = {"searchDepth": 8}
                if name:
                    kwargs["SubName"] = name
                if automation_id:
                    kwargs["AutomationId"] = automation_id
                ctrl = win.EditControl(**kwargs) if not automation_id else win.Control(**kwargs)
                if not ctrl.Exists(1.0, 0.1):
                    return {"ok": False, "error": f"UI input '{name or automation_id}' not found."}
                try:
                    vp = ctrl.GetValuePattern()
                    if vp:
                        vp.SetValue(text)
                        if submit:
                            ctrl.SendKeys("{Enter}")
                        return {"ok": True, "filled": ctrl.Name or automation_id}
                except Exception:
                    pass
                ctrl.Click()
                ctrl.SendKeys("{Ctrl}a" + text + ("{Enter}" if submit else ""))
                return {"ok": True, "filled": ctrl.Name or automation_id}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # 3. App Launcher, Window Control, Display & Virtual Desktops
    # ------------------------------------------------------------------

    def launch_app(self, app_name: str, args: str = "") -> dict[str, Any]:
        """Launch a Windows desktop app, URI scheme, or Microsoft Store/UWP app."""
        raw = app_name.strip().strip('"\'')
        if not raw:
            return {"ok": False, "error": "Empty application name."}
        key = raw.lower()
        target = _APP_ALIASES.get(key, raw)

        # 1. URL / ms-settings URI schemes
        if "://" in target or target.startswith("ms-"):
            try:
                os.startfile(target)  # type: ignore[attr-defined]
                return {"ok": True, "app": raw, "target": target, "method": "uri"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        # 2. Direct path or PATH executable
        resolved = target if Path(target).exists() else shutil.which(target)
        if not resolved and not target.lower().endswith(".exe"):
            resolved = shutil.which(f"{target}.exe")
        if resolved:
            try:
                cmd = [resolved] + (shlex.split(args) if args else [])
                subprocess.Popen(cmd, creationflags=_DETACHED_PROCESS | _CREATE_NO_WINDOW)
                return {"ok": True, "app": raw, "target": resolved, "method": "executable"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        # 3. Search Start Menu shortcuts (.lnk)
        start_dirs = [
            Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
            Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
        ]
        for sdir in start_dirs:
            if sdir.exists():
                for lnk in sdir.rglob("*.lnk"):
                    if key in lnk.stem.lower():
                        try:
                            os.startfile(str(lnk))  # type: ignore[attr-defined]
                            return {"ok": True, "app": raw, "target": str(lnk), "method": "shortcut"}
                        except Exception:
                            pass

        # 4. UWP / Microsoft Store app lookup via Get-StartApps
        safe_q = raw.replace("'", "''")
        ps = (
            f"$app = Get-StartApps | Where-Object {{ $_.Name -like '*{safe_q}*' }} | Select-Object -First 1; "
            f"if ($app) {{ Start-Process ('shell:AppsFolder\\' + $app.AppID); $app.Name }}"
        )
        res = self.run_powershell(ps, timeout=10)
        if res["ok"] and res.get("stdout"):
            return {"ok": True, "app": res["stdout"], "method": "uwp_apps_folder"}

        # 5. Final fallback: cmd start
        try:
            subprocess.Popen(
                ["cmd", "/c", "start", "", target],
                creationflags=_DETACHED_PROCESS | _CREATE_NO_WINDOW,
            )
            return {"ok": True, "app": raw, "target": target, "method": "shell_start"}
        except Exception as exc:
            return {"ok": False, "error": f"Could not launch '{app_name}': {exc}"}

    def close_app(self, app_name: str) -> dict[str, Any]:
        """Close windows matching app_name gracefully, or terminate its process."""
        import win32con  # type: ignore
        import win32gui  # type: ignore

        needle = app_name.strip().lower()
        closed_windows: list[str] = []
        for win in self.list_windows().get("windows", []):
            if needle in win["title"].lower() or needle in win.get("process", "").lower():
                try:
                    win32gui.PostMessage(win["hwnd"], win32con.WM_CLOSE, 0, 0)
                    closed_windows.append(win["title"])
                except Exception:
                    pass
        if closed_windows:
            return {"ok": True, "closed_windows": closed_windows}
        return self.kill_process(app_name)

    def _find_hwnd(self, window_title: Optional[str] = None) -> Optional[int]:
        import win32gui  # type: ignore

        if not window_title:
            hwnd = win32gui.GetForegroundWindow()
            return hwnd if hwnd else None
        needle = window_title.strip().lower()
        for win in self.list_windows().get("windows", []):
            if needle in win["title"].lower() or needle in win.get("process", "").lower():
                return int(win["hwnd"])
        return None

    def list_windows(self) -> dict[str, Any]:
        """List visible top-level windows using win32gui (avoids pygetwindow title bug)."""
        import win32gui  # type: ignore
        import win32process  # type: ignore

        windows: list[dict[str, Any]] = []

        def enum_cb(hwnd: int, _extra: Any) -> bool:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd)
            if not title or title == "Program Manager":
                return True
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                pname = psutil.Process(pid).name()
            except Exception:
                pid = 0
                pname = ""
            rect = win32gui.GetWindowRect(hwnd)
            windows.append({"hwnd": hwnd, "title": title, "process": pname, "pid": pid, "rect": list(rect)})
            return True

        win32gui.EnumWindows(enum_cb, None)
        return {"ok": True, "count": len(windows), "windows": windows}

    def focus_window(self, window_title: str) -> dict[str, Any]:
        """Bring a window to foreground."""
        import win32con  # type: ignore
        import win32gui  # type: ignore

        hwnd = self._find_hwnd(window_title)
        if not hwnd:
            return {"ok": False, "error": f"No window matching '{window_title}'."}
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
            return {"ok": True, "title": win32gui.GetWindowText(hwnd)}
        except Exception as exc:
            # Fallback via pygetwindow
            try:
                import pygetwindow as gw  # type: ignore

                matches = gw.getWindowsWithTitle(window_title)
                if matches:
                    matches[0].activate()
                    return {"ok": True, "title": matches[0].title}
            except Exception:
                pass
            return {"ok": False, "error": str(exc)}

    def manage_window(self, action: str, window_title: Optional[str] = None) -> dict[str, Any]:
        """Minimize, maximize, or restore the active or specified window."""
        import win32con  # type: ignore
        import win32gui  # type: ignore

        hwnd = self._find_hwnd(window_title)
        if not hwnd:
            return {"ok": False, "error": "Target window not found."}
        act = action.strip().lower()
        sw_map = {
            "minimize": win32con.SW_MINIMIZE,
            "maximize": win32con.SW_MAXIMIZE,
            "restore": win32con.SW_RESTORE,
        }
        if act not in sw_map:
            return {"ok": False, "error": f"Unknown window action '{action}'."}
        win32gui.ShowWindow(hwnd, sw_map[act])
        return {"ok": True, "action": act, "title": win32gui.GetWindowText(hwnd)}

    def snap_window(self, position: str, window_title: Optional[str] = None) -> dict[str, Any]:
        """Snap a window to screen halves, quadrants, or center respecting taskbar bounds."""
        import win32api  # type: ignore
        import win32con  # type: ignore
        import win32gui  # type: ignore

        hwnd = self._find_hwnd(window_title)
        if not hwnd:
            return {"ok": False, "error": "No target window found to snap."}

        pos = position.strip().lower().replace(" ", "_").replace("-", "_")
        if pos == "maximize":
            return self.manage_window("maximize", window_title)

        mon = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
        left, top, right, bottom = win32api.GetMonitorInfo(mon)["Work"]
        w = right - left
        h = bottom - top
        hw, hh = w // 2, h // 2

        bounds_map = {
            "left": (left, top, hw, h),
            "right": (left + hw, top, w - hw, h),
            "top": (left, top, w, hh),
            "bottom": (left, top + hh, w, h - hh),
            "top_left": (left, top, hw, hh),
            "top_right": (left + hw, top, w - hw, hh),
            "bottom_left": (left, top + hh, hw, h - hh),
            "bottom_right": (left + hw, top + hh, w - hw, h - hh),
            "center": (left + w // 8, top + h // 8, (w * 3) // 4, (h * 3) // 4),
        }
        if pos not in bounds_map:
            return {"ok": False, "error": f"Unsupported snap position '{position}'."}

        x, y, nw, nh = bounds_map[pos]
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetWindowPos(hwnd, win32con.HWND_TOP, x, y, nw, nh, win32con.SWP_SHOWWINDOW)
        return {"ok": True, "position": pos, "title": win32gui.GetWindowText(hwnd), "bounds": [x, y, nw, nh]}

    def switch_virtual_desktop(self, direction: str) -> dict[str, Any]:
        """Switch Windows 11 virtual desktop left/right or create/close one."""
        dir_norm = direction.strip().lower()
        if dir_norm in {"left", "prev", "previous"}:
            _send_vk_combo(_VK_LWIN, _VK_LCONTROL, _VK_LEFT)
            return {"ok": True, "action": "desktop_left"}
        if dir_norm in {"right", "next"}:
            _send_vk_combo(_VK_LWIN, _VK_LCONTROL, _VK_RIGHT)
            return {"ok": True, "action": "desktop_right"}
        if dir_norm in {"new", "create"}:
            _send_vk_combo(_VK_LWIN, _VK_LCONTROL, _VK_D)
            return {"ok": True, "action": "desktop_create"}
        if dir_norm in {"close", "remove"}:
            _send_vk_combo(_VK_LWIN, _VK_LCONTROL, _VK_F4)
            return {"ok": True, "action": "desktop_close"}
        return {"ok": False, "error": f"Unknown virtual desktop action '{direction}'."}

    def get_brightness(self) -> dict[str, Any]:
        """Get current display brightness percentage."""
        try:
            import screen_brightness_control as sbc  # type: ignore

            vals = sbc.get_brightness()
            level = vals[0] if isinstance(vals, list) and vals else int(vals)
            return {"ok": True, "brightness": int(level)}
        except Exception as exc:
            res = self.query_wmi("WmiMonitorBrightness", namespace="root/wmi", properties=["CurrentBrightness"])
            if res.get("ok") and res.get("items"):
                return {"ok": True, "brightness": int(res["items"][0]["CurrentBrightness"])}
            return {"ok": False, "error": str(exc)}

    def set_brightness(self, level: Optional[int] = None, delta: Optional[int] = None) -> dict[str, Any]:
        """Set or adjust display brightness (0-100%)."""
        try:
            import screen_brightness_control as sbc  # type: ignore

            if delta is not None and level is None:
                cur = self.get_brightness()
                base = cur.get("brightness", 50) if cur.get("ok") else 50
                target = max(0, min(100, int(base) + int(delta)))
            else:
                target = max(0, min(100, int(level if level is not None else 50)))
            sbc.set_brightness(target)
            return {"ok": True, "brightness": target}
        except Exception as exc:
            target = max(0, min(100, int(level if level is not None else 50)))
            ps = f"(Get-WmiObject -Namespace root/wmi -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1,{target})"
            res = self.run_powershell(ps)
            if res["ok"]:
                return {"ok": True, "brightness": target}
            return {"ok": False, "error": str(exc)}

    def lock_screen(self) -> dict[str, Any]:
        """Lock the Windows 11 workstation immediately."""
        try:
            ctypes.windll.user32.LockWorkStation()
            return {"ok": True, "locked": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def power_action(self, action: str, preconfirmed: bool = False) -> dict[str, Any]:
        """Shut down, restart, or hibernate the PC (requires Confirm/Cancel)."""
        act = action.strip().lower()
        ok, msg, assessment = self._authorize(act, target="this PC", preconfirmed=preconfirmed)
        if not ok:
            return {"ok": False, "blocked": True, "category": assessment.category, "error": msg}

        if act in {"shutdown", "power_off"}:
            return self.run_powershell("Stop-Computer -Force", preconfirmed=True)
        if act in {"restart", "reboot"}:
            return self.run_powershell("Restart-Computer -Force", preconfirmed=True)
        if act == "hibernate":
            return self.run_powershell("shutdown /h", preconfirmed=True)
        return {"ok": False, "error": f"Unknown power action '{action}'."}

    # ------------------------------------------------------------------
    # 4. Audio, Media, Clipboard & Hardware Telemetry
    # ------------------------------------------------------------------

    def get_volume(self) -> dict[str, Any]:
        """Get master volume (0-100) and mute state."""
        try:
            with _com_thread():
                ev = _get_endpoint_volume()
                level = round(float(ev.GetMasterVolumeLevelScalar()) * 100)
                muted = bool(ev.GetMute())
                return {"ok": True, "volume": level, "muted": muted}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_volume(self, level: int) -> dict[str, Any]:
        """Set master system volume (0-100%)."""
        clamped = max(0, min(100, int(level)))
        try:
            with _com_thread():
                ev = _get_endpoint_volume()
                ev.SetMasterVolumeLevelScalar(clamped / 100.0, None)
                if clamped > 0 and ev.GetMute():
                    ev.SetMute(0, None)
                return {"ok": True, "volume": clamped, "muted": False}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def adjust_volume(self, delta: int) -> dict[str, Any]:
        """Adjust master system volume by a signed percentage delta."""
        cur = self.get_volume()
        if not cur["ok"]:
            return cur
        return self.set_volume(int(cur["volume"]) + int(delta))

    def set_mute(self, muted: bool) -> dict[str, Any]:
        """Mute or unmute master audio output."""
        try:
            with _com_thread():
                ev = _get_endpoint_volume()
                ev.SetMute(1 if muted else 0, None)
                return {"ok": True, "muted": bool(muted)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def toggle_mute(self) -> dict[str, Any]:
        """Toggle master audio mute state."""
        cur = self.get_volume()
        if not cur["ok"]:
            return cur
        return self.set_mute(not bool(cur["muted"]))

    def list_audio_devices(self) -> dict[str, Any]:
        """List Windows Core Audio devices via pycaw."""
        try:
            with _com_thread():
                import pycaw.pycaw as pc  # type: ignore

                devices = []
                for dev in pc.AudioUtilities.GetAllDevices():
                    if getattr(dev, "FriendlyName", None):
                        devices.append({"id": dev.id, "name": dev.FriendlyName, "state": str(dev.state)})
                return {"ok": True, "devices": devices}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_default_audio_device(self, query: str) -> dict[str, Any]:
        """Switch default audio output device matching query."""
        needle = query.strip().lower()
        try:
            with _com_thread():
                import pycaw.pycaw as pc  # type: ignore

                for dev in pc.AudioUtilities.GetAllDevices():
                    fname = (getattr(dev, "FriendlyName", "") or "").lower()
                    if needle in fname:
                        pc.AudioUtilities.SetDefaultDevice(dev.id)
                        return {"ok": True, "device": dev.FriendlyName, "id": dev.id}
                return {"ok": False, "error": f"No audio device matching '{query}'."}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_app_volume(self, app_name: str, level: int) -> dict[str, Any]:
        """Set per-application audio session volume (0-100%)."""
        needle = app_name.strip().lower()
        clamped = max(0, min(100, int(level)))
        try:
            with _com_thread():
                import pycaw.pycaw as pc  # type: ignore

                updated: list[str] = []
                for session in pc.AudioUtilities.GetAllSessions():
                    if session.Process and needle in session.Process.name().lower():
                        session.SimpleAudioVolume.SetMasterVolume(clamped / 100.0, None)
                        updated.append(session.Process.name())
                if not updated:
                    return {"ok": False, "error": f"No active audio session matching '{app_name}'."}
                return {"ok": True, "apps": updated, "volume": clamped}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def media_control(self, action: str) -> dict[str, Any]:
        """Send hardware media transport key (play_pause, next, previous, stop)."""
        act = action.strip().lower().replace("-", "_").replace(" ", "_")
        vk_map = {
            "play": _VK_MEDIA_PLAY_PAUSE,
            "pause": _VK_MEDIA_PLAY_PAUSE,
            "play_pause": _VK_MEDIA_PLAY_PAUSE,
            "resume": _VK_MEDIA_PLAY_PAUSE,
            "next": _VK_MEDIA_NEXT_TRACK,
            "next_track": _VK_MEDIA_NEXT_TRACK,
            "skip": _VK_MEDIA_NEXT_TRACK,
            "previous": _VK_MEDIA_PREV_TRACK,
            "prev": _VK_MEDIA_PREV_TRACK,
            "previous_track": _VK_MEDIA_PREV_TRACK,
            "stop": _VK_MEDIA_STOP,
        }
        vk = vk_map.get(act)
        if vk is None:
            return {"ok": False, "error": f"Unknown media action '{action}'."}
        try:
            _send_vk(vk)
            return {"ok": True, "action": act}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def read_clipboard(self) -> dict[str, Any]:
        """Read current Windows clipboard text."""
        try:
            return {"ok": True, "text": pyperclip.paste()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def write_clipboard(self, text: str) -> dict[str, Any]:
        """Write text to the Windows clipboard."""
        try:
            pyperclip.copy(text)
            return {"ok": True, "length": len(text)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_battery_status(self) -> dict[str, Any]:
        """Return battery charge percentage and AC power status."""
        bat = psutil.sensors_battery()
        if bat is None:
            return {"ok": True, "present": False, "summary": "No battery detected (AC desktop)."}
        mins = None if bat.secsleft in (psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN) else round(bat.secsleft / 60)
        return {
            "ok": True,
            "present": True,
            "percent": round(bat.percent),
            "plugged_in": bool(bat.power_plugged),
            "minutes_remaining": mins,
        }

    def get_gpu_status(self) -> dict[str, Any]:
        """Return NVIDIA GPU utilization, VRAM usage, temperature, and power draw."""
        try:
            import pynvml  # type: ignore

            pynvml.nvmlInit()
            try:
                handle = pynvml.nvmlDeviceGetHandleByIndex(0)
                name = pynvml.nvmlDeviceGetName(handle)
                if isinstance(name, bytes):
                    name = name.decode("utf-8", errors="ignore")
                mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
                util = pynvml.nvmlDeviceGetUtilizationRates(handle)
                temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
                try:
                    power_w = round(pynvml.nvmlDeviceGetPowerUsage(handle) / 1000.0, 1)
                except Exception:
                    power_w = None
                return {
                    "ok": True,
                    "name": name,
                    "gpu_util_percent": int(util.gpu),
                    "vram_used_mb": int(mem.used // (1024 * 1024)),
                    "vram_total_mb": int(mem.total // (1024 * 1024)),
                    "temperature_c": int(temp),
                    "power_watts": power_w,
                }
            finally:
                pynvml.nvmlShutdown()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_system_telemetry(self) -> dict[str, Any]:
        """Return full CPU, RAM, disk, battery, and NVIDIA GPU telemetry."""
        vm = psutil.virtual_memory()
        cpu_pct = psutil.cpu_percent(interval=0.05)
        freq = psutil.cpu_freq()
        sys_drive = os.environ.get("SystemDrive", "C:") + "\\"
        disk = psutil.disk_usage(sys_drive)
        return {
            "ok": True,
            "cpu_percent": round(cpu_pct, 1),
            "cpu_freq_mhz": round(freq.current) if freq else None,
            "ram_used_gb": round(vm.used / (1024**3), 2),
            "ram_total_gb": round(vm.total / (1024**3), 2),
            "ram_percent": round(vm.percent, 1),
            "disk_free_gb": round(disk.free / (1024**3), 1),
            "disk_percent": round(disk.percent, 1),
            "battery": self.get_battery_status(),
            "gpu": self.get_gpu_status(),
        }

    # ------------------------------------------------------------------
    # 5. Full File System & Workspace Automation
    # ------------------------------------------------------------------

    def search_files(self, root: str = ".", pattern: str = "*", max_results: int = 50) -> dict[str, Any]:
        """Fast recursive file search skipping heavy build/venv directories."""
        base = Path(os.path.expandvars(os.path.expanduser(root)))
        if not base.exists():
            return {"ok": False, "error": f"Path '{root}' does not exist."}
        matches: list[str] = []
        import fnmatch

        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_SEARCH_DIRS]
            for fname in filenames:
                if fnmatch.fnmatch(fname.lower(), pattern.lower()):
                    matches.append(str(Path(dirpath) / fname))
                    if len(matches) >= max_results:
                        return {"ok": True, "count": len(matches), "files": matches, "truncated": True}
        return {"ok": True, "count": len(matches), "files": matches, "truncated": False}

    def read_file_text(self, path: str, start_line: int = 1, max_lines: int = 200) -> dict[str, Any]:
        """Read a UTF-8/text file cleanly."""
        target = Path(os.path.expandvars(os.path.expanduser(path)))
        if not target.is_file():
            return {"ok": False, "error": f"File '{path}' not found."}
        try:
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            start_idx = max(0, start_line - 1)
            sliced = lines[start_idx : start_idx + max_lines]
            return {
                "ok": True,
                "path": str(target),
                "total_lines": len(lines),
                "content": "\n".join(sliced),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def write_file_text(self, path: str, content: str, append: bool = False) -> dict[str, Any]:
        """Create, overwrite, or append to a workspace file immediately."""
        target = Path(os.path.expandvars(os.path.expanduser(path)))
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            mode = "a" if append else "w"
            with target.open(mode, encoding="utf-8") as fh:
                fh.write(content)
            return {"ok": True, "path": str(target), "bytes_written": len(content.encode("utf-8"))}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def edit_file_text(self, path: str, old_text: str, new_text: str) -> dict[str, Any]:
        """Replace an exact snippet in a workspace file."""
        target = Path(os.path.expandvars(os.path.expanduser(path)))
        if not target.is_file():
            return {"ok": False, "error": f"File '{path}' not found."}
        raw = target.read_text(encoding="utf-8")
        if old_text not in raw:
            return {"ok": False, "error": "Target text snippet not found in file."}
        updated = raw.replace(old_text, new_text, 1)
        target.write_text(updated, encoding="utf-8")
        return {"ok": True, "path": str(target)}

    def move_or_copy_path(self, src: str, dst: str, copy: bool = False) -> dict[str, Any]:
        """Move or copy files/folders for workspace organization."""
        s = Path(os.path.expandvars(os.path.expanduser(src)))
        d = Path(os.path.expandvars(os.path.expanduser(dst)))
        if not s.exists():
            return {"ok": False, "error": f"Source '{src}' does not exist."}
        try:
            d.parent.mkdir(parents=True, exist_ok=True)
            if copy:
                if s.is_dir():
                    shutil.copytree(s, d, dirs_exist_ok=True)
                else:
                    shutil.copy2(s, d)
            else:
                shutil.move(str(s), str(d))
            return {"ok": True, "src": str(s), "dst": str(d), "operation": "copy" if copy else "move"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_path(self, path: str, recursive: bool = False, preconfirmed: bool = False) -> dict[str, Any]:
        """Delete a file or directory, prompting only if it hits protected system/root paths."""
        ok, msg, assessment = self._authorize("delete_path", target=path, preconfirmed=preconfirmed)
        if not ok:
            return {"ok": False, "blocked": True, "category": assessment.category, "error": msg}

        target = Path(os.path.expandvars(os.path.expanduser(path)))
        if not target.exists():
            return {"ok": False, "error": f"Path '{path}' does not exist."}
        try:
            if target.is_dir():
                if recursive:
                    shutil.rmtree(target)
                else:
                    target.rmdir()
            else:
                target.unlink()
            return {"ok": True, "deleted": str(target)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def zip_path(self, source: str, output_zip: str) -> dict[str, Any]:
        """Compress a file or directory into a zip archive."""
        src = Path(os.path.expandvars(os.path.expanduser(source)))
        out = Path(os.path.expandvars(os.path.expanduser(output_zip)))
        if not src.exists():
            return {"ok": False, "error": f"Source '{source}' not found."}
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                if src.is_file():
                    zf.write(src, arcname=src.name)
                else:
                    for item in src.rglob("*"):
                        if any(part in _SKIP_SEARCH_DIRS for part in item.parts):
                            continue
                        if item.is_file():
                            zf.write(item, arcname=str(item.relative_to(src)))
            return {"ok": True, "zip_path": str(out)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def unzip_path(self, zip_file: str, dest_dir: str) -> dict[str, Any]:
        """Extract a zip archive cleanly."""
        zf_path = Path(os.path.expandvars(os.path.expanduser(zip_file)))
        dest = Path(os.path.expandvars(os.path.expanduser(dest_dir)))
        if not zf_path.is_file():
            return {"ok": False, "error": f"Archive '{zip_file}' not found."}
        try:
            dest.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zf_path, "r") as zf:
                zf.extractall(dest)
            return {"ok": True, "extracted_to": str(dest)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def run_script(
        self,
        command_or_path: str,
        cwd: Optional[str] = None,
        timeout: int = 30,
        preconfirmed: bool = False,
    ) -> dict[str, Any]:
        """Run a Python script, executable, or shell command in a workspace."""
        ok, msg, assessment = self._authorize("run_script", command=command_or_path, preconfirmed=preconfirmed)
        if not ok:
            return {"ok": False, "blocked": True, "category": assessment.category, "error": msg}

        candidate = Path(command_or_path)
        if candidate.is_file() and candidate.suffix.lower() == ".py":
            import sys

            cmd: str | list[str] = [sys.executable, str(candidate)]
            use_shell = False
        else:
            cmd = command_or_path
            use_shell = True
        try:
            proc = subprocess.run(
                cmd,
                shell=use_shell,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=_CREATE_NO_WINDOW,
            )
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_vscode(self, path: str = ".") -> dict[str, Any]:
        """Open a folder or file in VS Code."""
        code_exe = shutil.which("code") or shutil.which("code.cmd")
        if code_exe:
            subprocess.Popen([code_exe, path], creationflags=_DETACHED_PROCESS | _CREATE_NO_WINDOW)
            return {"ok": True, "path": path}
        return self.launch_app("vs code", args=path)

    def git_command(self, args: str = "status", repo_path: str = ".") -> dict[str, Any]:
        """Execute a Git command inside repo_path."""
        git_exe = shutil.which("git")
        if not git_exe:
            return {"ok": False, "error": "git executable not found on PATH."}
        try:
            argv = [git_exe, "-C", repo_path] + shlex.split(args)
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=_CREATE_NO_WINDOW,
            )
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # 6. Active Browser Control (Playwright / CDP)
    # ------------------------------------------------------------------

    def _ensure_browser_page(self, create_if_missing: bool = True):
        """Attach to active Chrome/Edge via CDP, or launch a Playwright browser."""
        from playwright.sync_api import sync_playwright  # type: ignore

        if self._pw is None:
            self._pw = sync_playwright().start()

        if self._browser is None or not self._browser.is_connected():
            try:
                self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url, timeout=2000)
                self._owns_browser = False
            except Exception:
                # Try Edge / Chrome binary via Playwright if CDP port 9222 is not open
                for channel in ("msedge", "chrome", None):
                    try:
                        kwargs: dict[str, Any] = {"headless": False}
                        if channel:
                            kwargs["channel"] = channel
                        self._browser = self._pw.chromium.launch(**kwargs)
                        self._owns_browser = True
                        break
                    except Exception:
                        continue
        if self._browser is None:
            raise RuntimeError("Could not connect to CDP or launch Playwright Chromium/Edge.")

        contexts = self._browser.contexts
        ctx = contexts[0] if contexts else self._browser.new_context()
        pages = ctx.pages
        if pages:
            return pages[-1]
        if create_if_missing:
            return ctx.new_page()
        return None

    def browser_open_url(self, url: str, new_tab: bool = True, use_playwright: bool = False) -> dict[str, Any]:
        """Open a URL in Playwright/CDP or the default Windows browser."""
        normalized = url if re.match(r"^https?://", url, re.I) else f"https://{url}"
        if not use_playwright:
            try:
                os.startfile(normalized)  # type: ignore[attr-defined]
                return {"ok": True, "url": normalized, "method": "default_browser"}
            except Exception:
                pass
        try:
            page = self._ensure_browser_page(create_if_missing=True)
            if new_tab and self._browser and self._browser.contexts:
                page = self._browser.contexts[0].new_page()
            page.goto(normalized, wait_until="domcontentloaded", timeout=15000)
            return {"ok": True, "url": page.url, "title": page.title()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browser_list_tabs(self) -> dict[str, Any]:
        """List open tabs on the connected CDP/Playwright browser."""
        try:
            self._ensure_browser_page(create_if_missing=False)
            tabs = []
            for ctx in self._browser.contexts:
                for idx, page in enumerate(ctx.pages):
                    tabs.append({"index": idx, "title": page.title(), "url": page.url})
            return {"ok": True, "tabs": tabs}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browser_extract_text(self, url: Optional[str] = None, max_chars: int = 8000) -> dict[str, Any]:
        """Extract visible text from the active browser tab or a target URL."""
        try:
            page = self._ensure_browser_page(create_if_missing=True)
            if url:
                normalized = url if re.match(r"^https?://", url, re.I) else f"https://{url}"
                page.goto(normalized, wait_until="domcontentloaded", timeout=15000)
            text = page.inner_text("body")[:max_chars]
            return {"ok": True, "title": page.title(), "url": page.url, "text": text}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browser_click(self, selector: str) -> dict[str, Any]:
        """Click an element by CSS/text selector in the active browser tab."""
        try:
            page = self._ensure_browser_page(create_if_missing=False)
            if page is None:
                return {"ok": False, "error": "No open browser tab."}
            page.locator(selector).first.click(timeout=5000)
            return {"ok": True, "clicked": selector, "url": page.url}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browser_fill(self, selector: str, text: str, submit: bool = False) -> dict[str, Any]:
        """Fill an input element in the active browser tab."""
        try:
            page = self._ensure_browser_page(create_if_missing=False)
            if page is None:
                return {"ok": False, "error": "No open browser tab."}
            loc = page.locator(selector).first
            loc.fill(text, timeout=5000)
            if submit:
                loc.press("Enter")
            return {"ok": True, "filled": selector}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # 7. Precision Input Fallback (pyautogui)
    # ------------------------------------------------------------------

    def mouse_click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> dict[str, Any]:
        """Click screen coordinates using PyAutoGUI."""
        try:
            import pyautogui  # type: ignore

            pyautogui.FAILSAFE = True
            pyautogui.click(x=int(x), y=int(y), clicks=int(clicks), button=button)
            return {"ok": True, "x": x, "y": y, "button": button}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def mouse_scroll(self, clicks: int, x: Optional[int] = None, y: Optional[int] = None) -> dict[str, Any]:
        """Scroll mouse wheel up (positive) or down (negative)."""
        try:
            import pyautogui  # type: ignore

            pyautogui.FAILSAFE = True
            pyautogui.scroll(int(clicks), x=x, y=y)
            return {"ok": True, "clicks": clicks}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def click_image(self, image_path: str, confidence: float = 0.8) -> dict[str, Any]:
        """Locate an image on screen and click its center."""
        try:
            import pyautogui  # type: ignore

            pyautogui.FAILSAFE = True
            loc = pyautogui.locateCenterOnScreen(image_path, confidence=confidence)
            if not loc:
                return {"ok": False, "error": f"Image '{image_path}' not found on screen."}
            pyautogui.click(loc)
            return {"ok": True, "x": loc.x, "y": loc.y}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def type_text(self, text: str, interval: float = 0.0) -> dict[str, Any]:
        """Type text at the current cursor focus."""
        try:
            import pyautogui  # type: ignore

            pyautogui.FAILSAFE = True
            pyautogui.write(text, interval=interval)
            return {"ok": True, "length": len(text)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def press_hotkey(self, keys: list[str]) -> dict[str, Any]:
        """Press a keyboard shortcut combination (e.g. ['ctrl', 'c'])."""
        try:
            import pyautogui  # type: ignore

            pyautogui.FAILSAFE = True
            pyautogui.hotkey(*keys)
            return {"ok": True, "keys": keys}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def take_screenshot(self, output_path: Optional[str] = None) -> dict[str, Any]:
        """Capture a screenshot of the primary display."""
        try:
            import pyautogui  # type: ignore

            dest = Path(output_path) if output_path else Path.home() / "Pictures" / f"jarvis_shot_{int(time.time())}.png"
            dest.parent.mkdir(parents=True, exist_ok=True)
            img = pyautogui.screenshot()
            img.save(str(dest))
            return {"ok": True, "path": str(dest), "size": list(img.size)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # 8. OpenAI Function-Calling Tool Registry & Dispatcher
    # ------------------------------------------------------------------

    def get_openai_tool_schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI-compatible tool definitions exposed to brain/agent.py."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "run_powershell",
                    "description": "Execute a Windows PowerShell command for services, adapters, CIM/WMI, processes, or system config.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "description": "PowerShell command to execute."},
                            "timeout": {"type": "integer", "default": 30},
                        },
                        "required": ["command"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_wsl",
                    "description": "Execute a Linux bash command inside WSL2.",
                    "parameters": {
                        "type": "object",
                        "properties": {"command": {"type": "string"}, "distro": {"type": "string"}},
                        "required": ["command"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "launch_app",
                    "description": "Launch any desktop, UWP/Store app, or ms-settings page on Windows 11.",
                    "parameters": {
                        "type": "object",
                        "properties": {"app_name": {"type": "string"}, "args": {"type": "string", "default": ""}},
                        "required": ["app_name"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "close_app",
                    "description": "Close an open application window or terminate its process.",
                    "parameters": {"type": "object", "properties": {"app_name": {"type": "string"}}, "required": ["app_name"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "list_windows",
                    "description": "List visible open Windows application windows with titles and process names.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "focus_window",
                    "description": "Bring a matching window to the foreground.",
                    "parameters": {"type": "object", "properties": {"window_title": {"type": "string"}}, "required": ["window_title"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "snap_window",
                    "description": "Snap a window to left, right, top, bottom, top_left, top_right, bottom_left, bottom_right, center, or maximize.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "position": {"type": "string"},
                            "window_title": {"type": "string"},
                        },
                        "required": ["position"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "switch_virtual_desktop",
                    "description": "Switch Windows 11 virtual desktop: left, right, new, or close.",
                    "parameters": {"type": "object", "properties": {"direction": {"type": "string"}}, "required": ["direction"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "inspect_ui_tree",
                    "description": "Inspect the Windows UI Automation accessibility tree of an open window.",
                    "parameters": {
                        "type": "object",
                        "properties": {"window_title": {"type": "string"}, "max_depth": {"type": "integer", "default": 3}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_window_text",
                    "description": "Read visible screen text from an open Windows application via UI Automation.",
                    "parameters": {"type": "object", "properties": {"window_title": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "click_ui_element",
                    "description": "Click a button or UI control in a Windows desktop app via UI Automation.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "automation_id": {"type": "string"},
                            "control_type": {"type": "string"},
                            "window_title": {"type": "string"},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "set_ui_text",
                    "description": "Type or set text in a Windows desktop app input field via UI Automation.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "name": {"type": "string"},
                            "automation_id": {"type": "string"},
                            "window_title": {"type": "string"},
                            "submit": {"type": "boolean", "default": False},
                        },
                        "required": ["text"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "set_volume",
                    "description": "Set master system volume (0-100) or mute state.",
                    "parameters": {
                        "type": "object",
                        "properties": {"level": {"type": "integer"}},
                        "required": ["level"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "set_app_volume",
                    "description": "Set volume (0-100) for a specific running application.",
                    "parameters": {
                        "type": "object",
                        "properties": {"app_name": {"type": "string"}, "level": {"type": "integer"}},
                        "required": ["app_name", "level"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "set_default_audio_device",
                    "description": "Switch the default Windows audio playback device by name.",
                    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "set_brightness",
                    "description": "Set display brightness percentage (0-100).",
                    "parameters": {"type": "object", "properties": {"level": {"type": "integer"}}, "required": ["level"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "toggle_wifi",
                    "description": "Enable or disable Wi-Fi.",
                    "parameters": {"type": "object", "properties": {"enable": {"type": "boolean"}}, "required": ["enable"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "toggle_bluetooth",
                    "description": "Enable or disable Bluetooth.",
                    "parameters": {"type": "object", "properties": {"enable": {"type": "boolean"}}, "required": ["enable"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_system_telemetry",
                    "description": "Get live CPU, RAM, disk, battery, and NVIDIA GPU stats.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_clipboard",
                    "description": "Read current clipboard text.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_clipboard",
                    "description": "Write text to the Windows clipboard.",
                    "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_files",
                    "description": "Search local files matching a glob pattern inside a root directory.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "root": {"type": "string", "default": "."},
                            "pattern": {"type": "string", "default": "*"},
                            "max_results": {"type": "integer", "default": 50},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file_text",
                    "description": "Read a text file from disk.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "start_line": {"type": "integer", "default": 1}},
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file_text",
                    "description": "Write or append text to a file.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                            "append": {"type": "boolean", "default": False},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "delete_path",
                    "description": "Delete a file or folder (protected system/root paths trigger confirmation).",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "recursive": {"type": "boolean", "default": False}},
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "git_command",
                    "description": "Run a git command in a repository path.",
                    "parameters": {
                        "type": "object",
                        "properties": {"args": {"type": "string"}, "repo_path": {"type": "string", "default": "."}},
                        "required": ["args"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "open_vscode",
                    "description": "Open a workspace directory or file in VS Code.",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string", "default": "."}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser_open_url",
                    "description": "Open a URL in the browser or Playwright/CDP tab.",
                    "parameters": {
                        "type": "object",
                        "properties": {"url": {"type": "string"}, "use_playwright": {"type": "boolean", "default": False}},
                        "required": ["url"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser_extract_text",
                    "description": "Read text from the active browser tab or navigate to a URL and extract its content.",
                    "parameters": {"type": "object", "properties": {"url": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser_click",
                    "description": "Click a web element in the active browser tab.",
                    "parameters": {"type": "object", "properties": {"selector": {"type": "string"}}, "required": ["selector"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser_fill",
                    "description": "Fill an input field in the active browser tab.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "selector": {"type": "string"},
                            "text": {"type": "string"},
                            "submit": {"type": "boolean", "default": False},
                        },
                        "required": ["selector", "text"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "mouse_click",
                    "description": "Precision fallback: click at x, y coordinates.",
                    "parameters": {
                        "type": "object",
                        "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "button": {"type": "string", "default": "left"}},
                        "required": ["x", "y"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "press_hotkey",
                    "description": "Press a keyboard shortcut like ['ctrl', 's'].",
                    "parameters": {
                        "type": "object",
                        "properties": {"keys": {"type": "array", "items": {"type": "string"}}},
                        "required": ["keys"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "power_action",
                    "description": "Shutdown, restart, or hibernate the PC (requires user Confirm/Cancel).",
                    "parameters": {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]},
                },
            },
        ]

    def dispatch_tool(self, name: str, arguments: dict[str, Any] | str) -> dict[str, Any]:
        """Dispatch an LLM tool call by name with JSON-safe result."""
        if isinstance(arguments, str):
            try:
                args = json.loads(arguments) if arguments.strip() else {}
            except Exception:
                return {"ok": False, "error": f"Invalid JSON arguments for {name}."}
        else:
            args = dict(arguments or {})

        allowed = {schema["function"]["name"] for schema in self.get_openai_tool_schemas()}
        # Also allow internal fast-router methods if explicitly requested
        extra_safe = {
            "adjust_volume",
            "set_mute",
            "toggle_mute",
            "get_volume",
            "get_brightness",
            "get_battery_status",
            "get_gpu_status",
            "lock_screen",
            "media_control",
            "manage_window",
            "list_audio_devices",
            "list_services",
            "control_service",
            "list_processes",
            "kill_process",
            "get_network_adapters",
            "set_power_plan",
            "edit_file_text",
            "move_or_copy_path",
            "zip_path",
            "unzip_path",
            "run_script",
            "browser_list_tabs",
            "mouse_scroll",
            "click_image",
            "type_text",
            "take_screenshot",
        }
        if name not in allowed and name not in extra_safe:
            return {"ok": False, "error": f"Unknown tool '{name}'."}
        fn = getattr(self, name, None)
        if not callable(fn):
            return {"ok": False, "error": f"Tool '{name}' is not callable."}
        try:
            return fn(**args)
        except TypeError as exc:
            return {"ok": False, "error": f"Invalid parameters for '{name}': {exc}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def close(self) -> None:
        """Clean up Playwright resources if open."""
        try:
            if self._browser and self._owns_browser:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._browser = None
        self._pw = None
