"""Unit tests for tools/safety.py frictionless execution and smart guardrails."""

from __future__ import annotations

import os
from pathlib import Path

from tools.safety import RiskTier, SafetyGuard, parse_confirmation_utterance


def test_safe_operations_execute_with_zero_confirmation(tmp_path: Path) -> None:
    guard = SafetyGuard()

    safe_cases = [
        ("launch_app", "notepad", None),
        ("read_file", str(tmp_path / "notes.txt"), None),
        ("write_file", str(tmp_path / "notes.txt"), None),
        ("delete_path", str(tmp_path / "scratch_artifact.txt"), None),
        ("powershell", None, "Get-Process | Select-Object -First 5"),
        ("powershell", None, "reg query HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion"),
        ("powershell", None, "Get-Service | Format-Table Name, Status"),
        ("powershell", None, "shutdown /a"),
    ]
    for action_type, target, cmd in safe_cases:
        res = guard.assess_action(action_type, target=target, command=cmd)
        assert res.tier == RiskTier.SAFE, f"Unexpected confirmation for {action_type} / {target} / {cmd}"
        assert not res.requires_confirmation
        ok, _ = guard.authorize(res)
        assert ok is True


def test_protected_system_and_root_deletions_require_confirmation() -> None:
    guard = SafetyGuard()
    user_home = os.environ.get("USERPROFILE", r"C:\Users\TestUser")

    dangerous_targets = [
        r"C:\\",
        r"C:\Windows",
        r"C:\Windows\System32\drivers",
        r"C:\Program Files",
        r"C:\Users",
        r"C:\Users\*",
        user_home,
        str(Path(user_home) / "Desktop"),
        str(Path(user_home) / "Documents"),
    ]
    for path in dangerous_targets:
        res = guard.assess_action("delete_path", target=path)
        assert res.requires_confirmation, f"Expected confirmation for protected path: {path}"
        assert res.category == "system_or_root_delete"
        assert "Confirm" in res.confirmation_prompt


def test_powershell_destructive_commands_require_confirmation() -> None:
    guard = SafetyGuard()

    destructive_cmds = [
        ("Remove-Item -Path 'C:\\Windows\\System32' -Recurse -Force", "system_or_root_delete"),
        ("rmdir /s /q C:\\Users", "system_or_root_delete"),
        ('reg add "HKCU\\Software\\Demo" /v Test /d 1 /f', "registry_modification"),
        ("Set-ItemProperty -Path HKLM:\\SYSTEM\\Test -Name Flag -Value 1", "registry_modification"),
        ("format D: /q", "drive_format"),
        ("Format-Volume -DriveLetter E -FileSystem NTFS", "drive_format"),
        ("diskpart", "drive_format"),
        ("shutdown /s /t 0", "power_state"),
        ("Restart-Computer -Force", "power_state"),
    ]
    for cmd, expected_cat in destructive_cmds:
        res = guard.assess_action("powershell", command=cmd)
        assert res.requires_confirmation, f"Command should require confirmation: {cmd}"
        assert res.category == expected_cat

    # Fail closed when no confirmation handler is present
    res_power = guard.assess_action("shutdown")
    approved, _ = guard.authorize(res_power, confirm_callback=None)
    assert approved is False

    # Approved when callback returns True
    approved_cb, _ = guard.authorize(res_power, confirm_callback=lambda _a: True)
    assert approved_cb is True


def test_parse_confirmation_utterance() -> None:
    assert parse_confirmation_utterance("Confirm") is True
    assert parse_confirmation_utterance("Yes, proceed!") is True
    assert parse_confirmation_utterance("Cancel") is False
    assert parse_confirmation_utterance("No, abort now") is False
    assert parse_confirmation_utterance("hello world") is None
