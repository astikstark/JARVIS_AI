"""Integration & unit tests for tools/win_full_control.py on Windows 11."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from tools.safety import SafetyGuard
from tools.win_full_control import WinFullControl


def test_live_windows_telemetry_and_read_apis() -> None:
    ctrl = WinFullControl(safety_guard=SafetyGuard())

    # 1. PowerShell bridge
    ps = ctrl.run_powershell("Write-Output 'jarvis_ps_ok'")
    assert ps["ok"] is True
    assert ps["stdout"] == "jarvis_ps_ok"

    # 2. System telemetry (psutil + pynvml)
    telem = ctrl.get_system_telemetry()
    assert telem["ok"] is True
    assert telem["ram_total_gb"] > 0
    assert "battery" in telem
    gpu = telem["gpu"]
    assert gpu["ok"] is True
    assert gpu["vram_total_mb"] > 0

    # 3. Audio read (pycaw)
    vol = ctrl.get_volume()
    assert vol["ok"] is True
    assert 0 <= vol["volume"] <= 100

    devs = ctrl.list_audio_devices()
    assert devs["ok"] is True
    assert len(devs["devices"]) >= 1

    # 4. Window listing (win32gui)
    wins = ctrl.list_windows()
    assert wins["ok"] is True
    assert isinstance(wins["windows"], list)

    # 5. Brightness read
    bright = ctrl.get_brightness()
    assert bright["ok"] is True
    assert 0 <= bright["brightness"] <= 100


def test_workspace_filesystem_and_git_operations(tmp_path: Path) -> None:
    ctrl = WinFullControl(safety_guard=SafetyGuard())

    target_file = tmp_path / "sub" / "hello.py"
    w_res = ctrl.write_file_text(str(target_file), "print('hello')\n")
    assert w_res["ok"] is True

    e_res = ctrl.edit_file_text(str(target_file), "hello", "jarvis")
    assert e_res["ok"] is True

    r_res = ctrl.read_file_text(str(target_file))
    assert r_res["ok"] is True
    assert "jarvis" in r_res["content"]

    s_res = ctrl.search_files(str(tmp_path), "*.py")
    assert s_res["ok"] is True
    assert len(s_res["files"]) == 1

    zip_file = tmp_path / "bundle.zip"
    z_res = ctrl.zip_path(str(tmp_path / "sub"), str(zip_file))
    assert z_res["ok"] is True and zip_file.exists()

    unzip_dir = tmp_path / "extracted"
    uz_res = ctrl.unzip_path(str(zip_file), str(unzip_dir))
    assert uz_res["ok"] is True and (unzip_dir / "hello.py").exists()

    # Non-system workspace file deletion executes immediately with zero confirmation
    d_res = ctrl.delete_path(str(target_file))
    assert d_res["ok"] is True
    assert not target_file.exists()

    # Git integration in temp repo
    repo = tmp_path / "repo"
    repo.mkdir()
    assert ctrl.git_command("init", repo_path=str(repo))["ok"] is True
    assert ctrl.git_command("status --short", repo_path=str(repo))["ok"] is True


def test_destructive_guardrails_block_without_confirm() -> None:
    ctrl = WinFullControl(safety_guard=SafetyGuard(), confirm_callback=lambda _a: False)

    res_del = ctrl.delete_path(r"C:\Windows\System32", recursive=True)
    assert res_del["ok"] is False
    assert res_del.get("blocked") is True
    assert res_del.get("category") == "system_or_root_delete"

    res_pwr = ctrl.power_action("shutdown")
    assert res_pwr["ok"] is False
    assert res_pwr.get("blocked") is True
    assert res_pwr.get("category") == "power_state"

    res_reg = ctrl.run_powershell('reg add "HKCU\\Software\\Test" /v A /d 1 /f')
    assert res_reg["ok"] is False
    assert res_reg.get("blocked") is True
    assert res_reg.get("category") == "registry_modification"


def test_openai_tool_schema_and_dispatcher() -> None:
    ctrl = WinFullControl(safety_guard=SafetyGuard())
    schemas = ctrl.get_openai_tool_schemas()
    names = {s["function"]["name"] for s in schemas}
    assert {"run_powershell", "launch_app", "snap_window", "inspect_ui_tree", "get_system_telemetry", "browser_extract_text"} <= names

    with patch.object(ctrl, "get_battery_status", return_value={"ok": True, "percent": 90}) as m:
        out = ctrl.dispatch_tool("get_battery_status", "{}")
        assert out["ok"] is True and out["percent"] == 90
        m.assert_called_once()

    unknown = ctrl.dispatch_tool("non_existent_tool", {})
    assert unknown["ok"] is False
