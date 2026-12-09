"""Central configuration for the Jarvis Windows 11 voice assistant daemon."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def _env_device(name: str) -> Optional[int | str]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    val = raw.strip()
    if val.lstrip("-").isdigit():
        return int(val)
    return val


@dataclass
class JarvisConfig:
    """Typed runtime configuration for Jarvis."""

    project_root: Path = PROJECT_ROOT
    models_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "models")
    piper_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "models" / "piper")
    whisper_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "models" / "whisper")

    # Audio & WASAPI / Silero VAD
    sample_rate: int = 16000
    vad_frame_samples: int = 512  # 32 ms at 16 kHz (required by silero-vad)
    vad_threshold: float = 0.55
    vad_neg_threshold: float = 0.35
    vad_silence_ms: int = 350
    vad_speech_pad_ms: int = 60
    pre_roll_ms: int = 400
    max_utterance_s: float = 20.0
    wasapi_exclusive: bool = True
    input_device: Optional[int | str] = None
    output_device: Optional[int | str] = None
    use_onnx_vad: bool = True

    # Hardware barge-in
    barge_in_enabled: bool = True
    barge_in_rms_threshold: float = 0.025
    barge_in_vad_threshold: float = 0.65
    barge_in_consecutive_frames: int = 1  # 1 frame = 32 ms (<50 ms target)

    # CUDA STT (faster-whisper)
    stt_model: str = "distil-large-v3"
    stt_device: str = "cuda"
    stt_compute_type: str = "int8_float16"
    stt_beam_size: int = 1
    stt_language: str = "en"

    # TTS (piper-tts)
    tts_voice: str = "en_GB-alan-medium"
    tts_use_cuda: bool = False
    tts_length_scale: float = 0.94
    tts_sentence_silence_ms: int = 30

    # Local Ollama + optional cloud fallback
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_model: str = "qwen2.5:7b"
    ollama_keep_alive: int = -1
    fallback_provider: str = ""  # "", "gemini", or "openai"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    llm_timeout_s: float = 30.0
    max_tool_iterations: int = 8
    max_history_turns: int = 10

    # Daemon / Automation / 4K 3D HUD
    hotkey: str = "ctrl+space"
    always_listening: bool = True
    cdp_url: str = "http://localhost:9222"
    confirmation_timeout_s: float = 8.0
    log_level: str = "INFO"
    hud_enabled: bool = False
    hud_host: str = "127.0.0.1"
    hud_port: int = 8765
    hud_open_browser: bool = False


def load_config(env_path: Optional[Path | str] = None) -> JarvisConfig:
    """Load configuration from `.env` and environment variables."""
    target_env = Path(env_path) if env_path else PROJECT_ROOT / ".env"
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=False)

    models_dir = Path(os.getenv("JARVIS_MODELS_DIR", str(PROJECT_ROOT / "models")))
    piper_dir = Path(os.getenv("JARVIS_PIPER_DIR", str(models_dir / "piper")))
    whisper_dir = Path(os.getenv("JARVIS_WHISPER_DIR", str(models_dir / "whisper")))

    return JarvisConfig(
        project_root=PROJECT_ROOT,
        models_dir=models_dir,
        piper_dir=piper_dir,
        whisper_dir=whisper_dir,
        sample_rate=_env_int("JARVIS_SAMPLE_RATE", 16000),
        vad_frame_samples=_env_int("JARVIS_VAD_FRAME_SAMPLES", 512),
        vad_threshold=_env_float("JARVIS_VAD_THRESHOLD", 0.55),
        vad_neg_threshold=_env_float("JARVIS_VAD_NEG_THRESHOLD", 0.35),
        vad_silence_ms=_env_int("JARVIS_VAD_SILENCE_MS", 350),
        vad_speech_pad_ms=_env_int("JARVIS_VAD_SPEECH_PAD_MS", 60),
        pre_roll_ms=_env_int("JARVIS_PRE_ROLL_MS", 400),
        max_utterance_s=_env_float("JARVIS_MAX_UTTERANCE_S", 20.0),
        wasapi_exclusive=_env_bool("JARVIS_WASAPI_EXCLUSIVE", True),
        input_device=_env_device("JARVIS_INPUT_DEVICE"),
        output_device=_env_device("JARVIS_OUTPUT_DEVICE"),
        use_onnx_vad=_env_bool("JARVIS_USE_ONNX_VAD", True),
        barge_in_enabled=_env_bool("JARVIS_BARGE_IN_ENABLED", True),
        barge_in_rms_threshold=_env_float("JARVIS_BARGE_IN_RMS_THRESHOLD", 0.025),
        barge_in_vad_threshold=_env_float("JARVIS_BARGE_IN_VAD_THRESHOLD", 0.65),
        barge_in_consecutive_frames=_env_int("JARVIS_BARGE_IN_CONSECUTIVE_FRAMES", 1),
        stt_model=os.getenv("JARVIS_STT_MODEL", "distil-large-v3").strip(),
        stt_device=os.getenv("JARVIS_STT_DEVICE", "cuda").strip(),
        stt_compute_type=os.getenv("JARVIS_STT_COMPUTE_TYPE", "int8_float16").strip(),
        stt_beam_size=_env_int("JARVIS_STT_BEAM_SIZE", 1),
        stt_language=os.getenv("JARVIS_STT_LANGUAGE", "en").strip(),
        tts_voice=os.getenv("JARVIS_TTS_VOICE", "en_GB-alan-medium").strip(),
        tts_use_cuda=_env_bool("JARVIS_TTS_CUDA", False),
        tts_length_scale=_env_float("JARVIS_TTS_LENGTH_SCALE", 0.94),
        tts_sentence_silence_ms=_env_int("JARVIS_TTS_SENTENCE_SILENCE_MS", 30),
        ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1").strip(),
        ollama_model=os.getenv("OLLAMA_MODEL", "qwen2.5:7b").strip(),
        ollama_keep_alive=_env_int("OLLAMA_KEEP_ALIVE", -1),
        fallback_provider=os.getenv("JARVIS_FALLBACK_PROVIDER", "").strip().lower(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip(),
        openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
        openai_model=os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip(),
        llm_timeout_s=_env_float("JARVIS_LLM_TIMEOUT_S", 30.0),
        max_tool_iterations=_env_int("JARVIS_MAX_TOOL_ITERATIONS", 8),
        max_history_turns=_env_int("JARVIS_MAX_HISTORY_TURNS", 10),
        hotkey=os.getenv("JARVIS_HOTKEY", "ctrl+space").strip().lower(),
        always_listening=_env_bool("JARVIS_ALWAYS_LISTENING", True),
        cdp_url=os.getenv("JARVIS_CDP_URL", "http://localhost:9222").strip(),
        confirmation_timeout_s=_env_float("JARVIS_CONFIRMATION_TIMEOUT_S", 8.0),
        log_level=os.getenv("JARVIS_LOG_LEVEL", "INFO").strip().upper(),
        hud_enabled=_env_bool("JARVIS_HUD_ENABLED", False),
        hud_host=os.getenv("JARVIS_HUD_HOST", "127.0.0.1").strip(),
        hud_port=_env_int("JARVIS_HUD_PORT", 8765),
        hud_open_browser=_env_bool("JARVIS_HUD_OPEN_BROWSER", False),
    )
