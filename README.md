# Jarvis — Windows 11 Voice Assistant

A local Windows 11 voice assistant daemon built for fast speech input/output, local system commands, barge-in interruption, and OS automation.

## Architecture

- **`jarvis_daemon.py`**: Persistent daemon that pre-loads Silero VAD, CUDA `faster-whisper`, Piper TTS (`en_GB-alan-medium`), and local Ollama (`keep_alive: -1`) into memory/VRAM at startup. Manages conversation turns, voice/hotkey confirmation, and the `Ctrl+Space` global hotkey.
- **`voice/audio_io.py`**: Windows WASAPI capture (`exclusive` with automatic `auto_convert` fallback), thread-safe `AudioRingBuffer`, `silero-vad` with a `350ms` end-of-speech silence threshold, WASAPI PCM output, and `<50ms` barge-in cancellation.
- **`voice/stt.py`**: CUDA `faster-whisper` (`distil-large-v3` or `small.en`, `compute_type="int8_float16"`, `beam_size=1`) running directly on in-memory float32 audio buffers.
- **`voice/tts.py`**: Streaming `piper-tts` (`en_GB-alan-medium`) piping raw PCM `int16` chunks to `AudioOutputPlayer` with queue drain on barge-in.
- **`brain/fast_router.py`**: Fast (`<50ms`) command router using compiled regexes and character n-gram cosine matching for app launch/close, volume, mute, brightness, lock screen, media keys, window snapping, virtual desktops, Wi-Fi/Bluetooth, clipboard, and battery/GPU/system stats before hitting the LLM.
- **`brain/agent.py`**: Streaming Ollama OpenAI-compatible client (`http://localhost:11434/v1`, `qwen2.5:7b` with `keep_alive: -1` plus optional Gemini/OpenAI fallback in `.env`), incremental `ClauseStreamChunker` feeding TTS mid-stream, and Windows tool calling.
- **`tools/win_full_control.py`**: Windows 11 system tools: PowerShell/WMI/CIM/WSL2 bridge, Windows UI Automation (`uiautomation` and `pywinauto`), `pywin32` window snapping and UWP/Store app launcher, `pycaw` audio control, `psutil` and `pynvml` hardware telemetry, workspace file and Git tools, Playwright/CDP browser control, and `pyautogui` fallback.
- **`tools/safety.py`**: Allows normal read, navigation, launch, UI, media, hardware, and workspace operations to run directly, and requires `Confirm` / `Cancel` voice or hotkey approval for destructive actions (deleting system/root directories, modifying Registry hives, formatting drives, or shutting down/restarting the PC).

## Setup (Windows 11)

Run the setup script from PowerShell in the project root:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1
```

Optional flags:
- `-RegisterStartup`: Registers a Windows logon Scheduled Task (`JarvisVoiceDaemon`) using `pythonw.exe`.
- `-OllamaModel qwen2.5:3b`: Use a smaller local model if sharing 6 GB VRAM with other GPU apps (or set `JARVIS_STT_MODEL=small.en` in `.env`).
- `-SkipOllamaPull`: Skip pulling the Ollama model during setup.

## Audio Device Calibration

Before running the daemon on a laptop (especially with built-in speakers and microphone arrays), calibrate your WASAPI devices and barge-in threshold:

1. **List available WASAPI devices:**
   ```powershell
   .\.venv\Scripts\python.exe jarvis_daemon.py --list-devices
   ```
2. **Measure ambient noise (stay quiet for 2 seconds):**
   ```powershell
   .\.venv\Scripts\python.exe jarvis_daemon.py --calibrate
   ```
3. **Update `.env`** with the printed values:
   ```ini
   JARVIS_INPUT_DEVICE=9
   JARVIS_OUTPUT_DEVICE=8
   JARVIS_BARGE_IN_RMS_THRESHOLD=0.025
   ```
   - If speaker bleed triggers barge-in during replies, raise `JARVIS_BARGE_IN_RMS_THRESHOLD` slightly (e.g., `0.035`–`0.05`) or use headphones / enable Windows echo cancellation in Sound Settings.
   - If your audio driver rejects WASAPI exclusive mode, set `JARVIS_WASAPI_EXCLUSIVE=false` (the daemon also falls back to shared WASAPI automatically).

## Running Jarvis

```powershell
# Full voice daemon (pre-loads VRAM, global hotkey Ctrl+Space)
.\.venv\Scripts\python.exe jarvis_daemon.py

# Full voice daemon + 3D HUD (opens a frameless browser window)
.\.venv\Scripts\python.exe jarvis_daemon.py --open-hud

# Standalone 3D HUD (live laptop stats and command bar)
.\.venv\Scripts\python.exe -m hud.server --open

# Interactive text mode (with spoken TTS replies)
.\.venv\Scripts\python.exe jarvis_daemon.py --text

# Single command check
.\.venv\Scripts\python.exe jarvis_daemon.py --once "check gpu" --no-tts
```

**3D HUD (`hud/server.py` + `hud/static/`):**
- WebGL2 3D core, 5 counter-rotating rings, wireframe containment cage, 3,200-particle sphere, and audio spectrum ring.
- `4K UHD` toggle scales the WebGL2 canvas up to `3840x2160` alongside per-core CPU metrics, NVIDIA GPU/VRAM/thermal/power gauges, network sparkline, volume/brightness sliders, and live voice oscilloscope.
- Say `"open hud"` or `"show 3d hud"` while the daemon is running to launch it.

**Global Hotkey (`Ctrl+Space`):**
- While Jarvis is speaking: stops playback and cancels the current generation.
- While idle: toggles microphone listening (`Listening.` / `Standing by.`).

> Note: Large model weights are not included in this repository due to file size limits.

## Running Tests

```powershell
.\.venv\Scripts\pytest.exe -v
```
