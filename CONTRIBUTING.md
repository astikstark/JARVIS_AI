# Contributing to JARVIS AI

Contributions are welcome! Please read the notes below before opening a pull request.

## Local Setup (Windows 11)

1. Copy `.env.example` to `.env` and fill in your local device/provider settings:
   ```powershell
   Copy-Item .env.example .env
   ```
   Never commit `.env` or personal API keys.
2. Create a virtual environment and install dependencies (or run `setup_windows.ps1`):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

## Running Tests

- **Headless / deterministic unit tests** (safe in CI without audio/GPU hardware):
  ```powershell
  pytest tests/test_config.py tests/test_safety.py tests/test_fast_router.py -v
  ```
- **Full Windows desktop & audio suite** (requires local audio devices and GPU/desktop session):
  ```powershell
  pytest -v
  ```

## Safety & PR Checklist

- Destructive Windows actions (`system_or_root_delete`, `registry_modification`, `drive_format`, `power_state`) must always route through `SafetyGuard` and require explicit confirmation.
- Keep `__pycache__/`, `.env`, and downloaded `models/` / `whisper/` caches out of git commits.
- Include unit tests for any new fast-router patterns, safety guardrails, or configuration flags.
