# Jarvis — Ultra-Low-Latency Windows 11 Voice Assistant

A persistent, GPU-accelerated Windows 11 voice assistant daemon built for sub-second conversational responsiveness, zero-latency local system commands, hardware barge-in, and full OS automation.

## Architecture

- **`jarvis_daemon.py`**: Persistent daemon that pre-warms Silero VAD, CUDA `faster-whisper`, Piper TTS (`en_GB-alan-medium`), and local Ollama (`keep_alive: -1`) into memory/VRAM at startup, manages turn orchestration, voice/hotkey confirmation, and global hotkey (`Ctrl+Space`).
- **`voice/audio_io.py`**: Windows WASAPI capture (`exclusive` with automatic `auto_convert` fallback), thread-safe pre-roll `AudioRingBuffer`, `silero-vad` tuned to a `350ms` end-of-speech silence threshold, low-latency WASAPI PCM output buffer, and `<50ms` hardware barge-in cancellation.
- **`voice/stt.py`**: CUDA-accelerated `faster-whisper` (`distil-large-v3` or `small.en`, `compute_type="int8_float16"`, `beam_size=1`) operating directly on RAM float32 audio buffers.
- **`voice/tts.py`**: Streaming `piper-tts` (`en_GB-alan-medium`) piping raw PCM `int16` chunks straight to `AudioOutputPlayer` with immediate queue drain on barge-in.
- **`brain/fast_router.py`**: Zero-latency (`<50ms`) deterministic command router (compiled regex + lightweight n-gram cosine similarity) handling app launch/close, volume, mute, brightness, lock screen, media keys, window snapping, virtual desktops, Wi-Fi/Bluetooth, clipboard, and battery/GPU/system telemetry before touching the LLM.
- **`brain/agent.py`**: Streaming Ollama OpenAI-compatible client (`http://localhost:11434/v1`, `qwen2.5:7b` with `keep_alive: -1` + optional Gemini/OpenAI fallback in `.env`), incremental `ClauseStreamChunker` feeding TTS before generation finishes, and autonomous Windows tool execution.
- **`tools/win_full_control.py`**: Full Windows 11 control suite: PowerShell/WMI/CIM/WSL2 bridge, Windows UI Automation (`uiautomation` & `pywinauto`), `pywin32` window snapping & UWP/Store app launcher, `pycaw` master/per-app/device audio, `psutil` & `pynvml` hardware telemetry, workspace file & Git tools, Playwright/CDP browser control, and `pyautogui` fallback.
- **`tools/safety.py`**: Zero-friction execution for all normal read, navigation, launch, UI, media, hardware, and workspace operations; fast `Confirm` / `Cancel` voice or hotkey guardrail strictly for irreversible destructive actions (deleting system/root user directories, modifying Registry hives, formatting drives, or shutting down/restarting the PC).

## Setup (Windows 11)

Run the automated setup script from PowerShell inside the project root:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1
```

Optional flags:
- `-RegisterStartup`: Registers a Windows logon Scheduled Task (`JarvisVoiceDaemon`) using `pythonw.exe`.
- `-OllamaModel qwen2.5:3b`: Choose a lighter local model if sharing 6 GB VRAM with heavy GPU apps (or `JARVIS_STT_MODEL=small.en` in `.env`).
- `-SkipOllamaPull`: Skip pulling the Ollama model during setup.

## Audio Device Calibration

Before running the daemon continuously on a laptop (especially with built-in speakers + microphone array), calibrate your WASAPI devices and barge-in noise floor:

1. **List available WASAPI devices:**
   ```powershell
   .\.venv\Scripts\python.exe jarvis_daemon.py --list-devices
   ```
2. **Run interactive ambient noise calibration (stay quiet for 2 seconds):**
   ```powershell
   .\.venv\Scripts\python.exe jarvis_daemon.py --calibrate
   ```
3. **Update `.env`** with the printed values:
   ```ini
   JARVIS_INPUT_DEVICE=9
   JARVIS_OUTPUT_DEVICE=8
   JARVIS_BARGE_IN_RMS_THRESHOLD=0.025
   ```
   - If speaker bleed accidentally triggers barge-in during Jarvis's replies, raise `JARVIS_BARGE_IN_RMS_THRESHOLD` slightly (e.g., `0.035`–`0.05`) or wear headphones / enable Windows echo cancellation in Sound Settings.
   - If your audio driver rejects WASAPI exclusive mode, set `JARVIS_WASAPI_EXCLUSIVE=false` (the daemon also falls back to shared low-latency WASAPI automatically).

## Running Jarvis

```powershell
# Full voice daemon (pre-warms VRAM, global hotkey Ctrl+Space)
.\.venv\Scripts\python.exe jarvis_daemon.py

# Full voice daemon + 4K 3D Iron Man HUD (auto-opens frameless window)
.\.venv\Scripts\python.exe jarvis_daemon.py --open-hud

# Standalone 4K 3D HUD (live laptop telemetry & fast command bar)
.\.venv\Scripts\python.exe -m hud.server --open

# Interactive text mode (with spoken British TTS replies)
.\.venv\Scripts\python.exe jarvis_daemon.py --text

# Single command check
.\.venv\Scripts\python.exe jarvis_daemon.py --once "check gpu" --no-tts
```

**4K 3D Holographic HUD (`hud/server.py` + `hud/static/`):**
- WebGL2 3D volumetric Arc Reactor core, 5 counter-rotating gyroscopic rings, geodesic containment cage, 3,200-particle spherical nebula, and reactive 3D audio spectrum halo.
- Interactive `4K UHD` toggle renders the WebGL2 buffer at up to `3840×2160` supersampled resolution alongside per-core CPU matrix, NVIDIA GPU/VRAM/thermal/wattage reactor gauges, network sparkline, volume/brightness sliders, and live voice oscilloscope.
- Say `"open hud"` or `"show 3d hud"` anytime when running the daemon to launch the HUD.

**Global Hotkey (`Ctrl+Space`):**
- While Jarvis is speaking: immediately interrupts playback and cancels active generation.
- While idle: toggles microphone listening (`Listening.` / `Standing by.`).

##NOTE: DUE TO HEAVY FILE SIZE THE MODELS CANNOT BE UPLOADED . 

## Running Tests

```powershell
.\.venv\Scripts\pytest.exe -v
```
