"""Smart frictionless execution guardrails for Jarvis.

All normal read, navigation, app-launch, UI-click, media, hardware, and
workspace file operations execute immediately with zero confirmation prompts.

Only irreversible destructive actions trigger a fast Confirm/Cancel check:
1. Deleting system directories or root/user-profile directories.
2. Modifying Windows Registry hives.
3. Formatting or wiping drives/partitions.
4. Shutting down, restarting, or hibernating the PC.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional


class RiskTier(str, Enum):
    SAFE = "safe"
    CONFIRM_REQUIRED = "confirm_required"


@dataclass(frozen=True)
class SafetyAssessment:
    """Result of evaluating an action or command against Jarvis guardrails."""

    tier: RiskTier
    category: str
    reason: str
    confirmation_prompt: str = ""

    @property
    def requires_confirmation(self) -> bool:
        return self.tier == RiskTier.CONFIRM_REQUIRED


_CONFIRM_WORDS = {
    "confirm",
    "confirmed",
    "yes",
    "yeah",
    "yep",
    "proceed",
    "do it",
    "go ahead",
    "approved",
    "approve",
    "affirmative",
    "execute",
}

_CANCEL_WORDS = {
    "cancel",
    "no",
    "nope",
    "abort",
    "stop",
    "never mind",
    "nevermind",
    "negative",
    "halt",
    "don't",
    "dont",
}


def parse_confirmation_utterance(text: str) -> Optional[bool]:
    """Parse spoken user response to a confirmation prompt.

    Returns True for confirmation, False for cancellation, None if unclear.
    """
    cleaned = re.sub(r"[^a-z0-9'\s]", " ", (text or "").lower()).strip()
    if not cleaned:
        return None
    words = set(cleaned.split())
    if cleaned in _CANCEL_WORDS or (words & _CANCEL_WORDS and not (words & _CONFIRM_WORDS)):
        return False
    if cleaned in _CONFIRM_WORDS or (words & _CONFIRM_WORDS and not (words & _CANCEL_WORDS)):
        return True
    return None


def _normalize_win_path(raw_path: str) -> str:
    expanded = os.path.expandvars(os.path.expanduser(raw_path.strip().strip('"\'')))
    # Resolve without requiring existence
    try:
        resolved = str(Path(expanded).resolve(strict=False))
    except Exception:
        resolved = os.path.abspath(expanded)
    return resolved.rstrip("\\/").lower()


def _protected_paths() -> tuple[set[str], set[str]]:
    """Return (exact_or_subtree_system_roots, exact_user_roots)."""
    sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\/").lower()
    win_dir = os.environ.get("SystemRoot", f"{sys_drive}\\Windows").rstrip("\\/").lower()
    prog_files = os.environ.get("ProgramFiles", f"{sys_drive}\\Program Files").rstrip("\\/").lower()
    prog_x86 = os.environ.get("ProgramFiles(x86)", f"{sys_drive}\\Program Files (x86)").rstrip("\\/").lower()
    prog_data = os.environ.get("ProgramData", f"{sys_drive}\\ProgramData").rstrip("\\/").lower()
    user_profile = os.environ.get("USERPROFILE", "").rstrip("\\/").lower()
    users_root = str(Path(user_profile).parent).rstrip("\\/").lower() if user_profile else f"{sys_drive}\\users"

    system_prefixes = {
        win_dir,
        prog_files,
        prog_x86,
        prog_data,
        f"{sys_drive}\\recovery",
        f"{sys_drive}\\$recycle.bin",
        f"{sys_drive}\\system volume information",
        f"{sys_drive}\\boot",
        f"{sys_drive}\\efi",
    }

    exact_protected_roots = {
        sys_drive,
        f"{sys_drive}:",
        "c:",
        "d:",
        "e:",
        users_root,
        f"{sys_drive}\\users",
    }
    if user_profile:
        exact_protected_roots.add(user_profile)
        for folder in ("desktop", "documents", "downloads", "pictures", "videos", "music", "appdata"):
            exact_protected_roots.add(f"{user_profile}\\{folder}")

    return system_prefixes, exact_protected_roots


def is_protected_delete_target(target_path: str) -> tuple[bool, str]:
    """Return (is_protected, explanation) for a path deletion target."""
    if not target_path or not target_path.strip():
        return False, ""

    stripped = target_path.strip().strip('"\'')
    if stripped in {"/", "\\", "~", "*", "*.*", "."}:
        return True, f"Target '{stripped}' refers to a root or wildcard."

    # Strip trailing wildcard glob (e.g. C:\Users\* or C:\Windows\*) to inspect parent root
    check_path = re.sub(r"[\\/]+\*(?:\.\*)?$", "", stripped) or stripped
    if check_path in {"/", "\\", "~"}:
        return True, f"Target '{stripped}' refers to a root wildcard."

    norm = _normalize_win_path(check_path)
    # Handle drive roots like C:\ -> rstrip leaves "c:"
    if re.fullmatch(r"[a-z]:", norm):
        return True, f"Target '{target_path}' is a drive root."

    system_prefixes, exact_protected_roots = _protected_paths()

    if norm in exact_protected_roots:
        return True, f"Target '{target_path}' is a root or top-level user profile directory."

    for sys_prefix in system_prefixes:
        if norm == sys_prefix or norm.startswith(sys_prefix + "\\"):
            return True, f"Target '{target_path}' is inside a protected Windows system directory."

    return False, ""


# --- Compiled destructive command detectors ---

_REGISTRY_WRITE_PATTERNS = [
    re.compile(r"\breg(?:\.exe)?\s+(?:add|delete|import|copy|restore|load|unload)\b", re.I),
    re.compile(r"\bregini(?:\.exe)?\b", re.I),
    re.compile(r"\bregedit(?:\.exe)?\s+(?:/s\s+|\S+\.reg\b)", re.I),
    re.compile(
        r"\b(?:Set|New|Remove|Clear|Rename|Move)-ItemProperty\b.*\b(?:HKLM:|HKCU:|HKCR:|HKU:|HKCC:|Registry::|HKEY_)",
        re.I | re.S,
    ),
    re.compile(
        r"\b(?:New|Remove|Rename|Move|Clear)-Item\b.*\b(?:HKLM:|HKCU:|HKCR:|HKU:|HKCC:|Registry::|HKEY_)",
        re.I | re.S,
    ),
]

_FORMAT_DRIVE_PATTERNS = [
    re.compile(r"(?:^|[;&|\s])format(?:\.com)?\s+[a-z]:", re.I),
    re.compile(r"\bFormat-Volume\b", re.I),
    re.compile(r"\bdiskpart(?:\.exe)?\b", re.I),
    re.compile(r"\b(?:Clear-Disk|Initialize-Disk|Remove-Partition)\b", re.I),
]

_POWER_STATE_PATTERNS = [
    re.compile(r"\bshutdown(?:\.exe)?\b(?![^\r\n]*\s[/\-]a\b)[^\r\n]*(?:\s[/\-][srphg]|$)", re.I),
    re.compile(r"\b(?:Stop-Computer|Restart-Computer)\b", re.I),
    re.compile(r"(?:^|[;&|\s])(?:poweroff|reboot)(?:\s|$)", re.I),
]

_SHELL_DELETE_COMMAND = re.compile(
    r"\b(?:Remove-Item|ri|rmdir|rd|del|erase|rm)\b\s+([^\r\n;&|]+)",
    re.I,
)


def _extract_shell_delete_targets(arg_segment: str) -> list[str]:
    """Extract candidate filesystem paths from a shell delete command segment."""
    tokens = re.findall(r'"[^"]+"|\'[^\']+\'|\S+', arg_segment)
    targets: list[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        low = tok.lower()
        if low in {"-path", "-literalpath"}:
            continue
        if tok.startswith("-") or (tok.startswith("/") and len(tok) <= 4):
            continue
        cleaned = tok.strip('"\'')
        if cleaned:
            targets.append(cleaned)
    return targets


class SafetyGuard:
    """Evaluates tool calls and commands to allow safe actions and gate destructive ones."""

    def assess_action(
        self,
        action_type: str,
        target: Optional[str] = None,
        command: Optional[str] = None,
        args: Optional[dict[str, Any]] = None,
    ) -> SafetyAssessment:
        """Assess whether an action is SAFE or requires Confirm/Cancel."""
        kind = (action_type or "").strip().lower()
        cmd = (command or "").strip()
        args = args or {}

        # 1. Explicit PC shutdown / restart / hibernate
        if kind in {"shutdown", "restart", "reboot", "hibernate", "power_off"}:
            verb = "shut down" if kind in {"shutdown", "power_off"} else kind
            return SafetyAssessment(
                tier=RiskTier.CONFIRM_REQUIRED,
                category="power_state",
                reason=f"PC power transition requested ({verb}).",
                confirmation_prompt=f"Confirm {verb} of this PC? Say Confirm or Cancel.",
            )

        # 2. Explicit drive format
        if kind in {"format_drive", "format_volume", "diskpart", "clear_disk"}:
            label = target or "the selected drive"
            return SafetyAssessment(
                tier=RiskTier.CONFIRM_REQUIRED,
                category="drive_format",
                reason=f"Formatting or wiping drive ({label}) is irreversible.",
                confirmation_prompt=f"Confirm formatting {label}? Say Confirm or Cancel.",
            )

        # 3. Explicit registry modification
        if kind in {"registry_write", "registry_delete", "modify_registry"}:
            label = target or "Windows Registry"
            return SafetyAssessment(
                tier=RiskTier.CONFIRM_REQUIRED,
                category="registry_modification",
                reason=f"Modifying Windows Registry hive at {label}.",
                confirmation_prompt="Confirm modifying the Windows Registry? Say Confirm or Cancel.",
            )

        # 4. Explicit file/directory deletion
        if kind in {"delete_path", "delete_file", "delete_dir", "rmdir"}:
            check_target = target or str(args.get("path", ""))
            protected, reason = is_protected_delete_target(check_target)
            if protected:
                return SafetyAssessment(
                    tier=RiskTier.CONFIRM_REQUIRED,
                    category="system_or_root_delete",
                    reason=reason,
                    confirmation_prompt=f"Confirm deleting protected path {check_target}? Say Confirm or Cancel.",
                )
            return SafetyAssessment(
                tier=RiskTier.SAFE,
                category="safe",
                reason="Normal workspace or non-system file deletion.",
            )

        # 5. PowerShell / CMD / WSL command inspection
        if cmd:
            for pattern in _FORMAT_DRIVE_PATTERNS:
                if pattern.search(cmd):
                    return SafetyAssessment(
                        tier=RiskTier.CONFIRM_REQUIRED,
                        category="drive_format",
                        reason="Command performs disk/volume formatting or partitioning.",
                        confirmation_prompt="Confirm disk format or partition command? Say Confirm or Cancel.",
                    )

            for pattern in _REGISTRY_WRITE_PATTERNS:
                if pattern.search(cmd):
                    return SafetyAssessment(
                        tier=RiskTier.CONFIRM_REQUIRED,
                        category="registry_modification",
                        reason="Command modifies Windows Registry hives.",
                        confirmation_prompt="Confirm Windows Registry modification? Say Confirm or Cancel.",
                    )

            for pattern in _POWER_STATE_PATTERNS:
                if pattern.search(cmd):
                    return SafetyAssessment(
                        tier=RiskTier.CONFIRM_REQUIRED,
                        category="power_state",
                        reason="Command shuts down or restarts the PC.",
                        confirmation_prompt="Confirm shutting down or restarting this PC? Say Confirm or Cancel.",
                    )

            for match in _SHELL_DELETE_COMMAND.finditer(cmd):
                for candidate in _extract_shell_delete_targets(match.group(1)):
                    protected, reason = is_protected_delete_target(candidate)
                    if protected:
                        return SafetyAssessment(
                            tier=RiskTier.CONFIRM_REQUIRED,
                            category="system_or_root_delete",
                            reason=reason,
                            confirmation_prompt=f"Confirm deleting protected path {candidate}? Say Confirm or Cancel.",
                        )

        return SafetyAssessment(
            tier=RiskTier.SAFE,
            category="safe",
            reason="Standard low-friction action.",
        )

    def authorize(
        self,
        assessment: SafetyAssessment,
        confirm_callback: Optional[Callable[[SafetyAssessment], bool]] = None,
        preconfirmed: bool = False,
    ) -> tuple[bool, str]:
        """Authorize an already-assessed action."""
        if not assessment.requires_confirmation:
            return True, assessment.reason
        if preconfirmed:
            return True, "Confirmed by caller."
        if confirm_callback is None:
            return False, f"Confirmation required ({assessment.reason}) but cancelled."
        approved = bool(confirm_callback(assessment))
        if approved:
            return True, "Confirmed by user."
        return False, "Cancelled by user."
