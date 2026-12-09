"""Streaming token-to-clause LLM agent with Ollama GPU pre-warming and tool execution."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
from openai import OpenAI

from config import JarvisConfig
from tools.win_full_control import WinFullControl

logger = logging.getLogger("jarvis.agent")

JARVIS_SYSTEM_PROMPT = """You are JARVIS, a calm, concise, dry-witted British-butler AI assistant running natively on Windows 11.
Rules:
1. Speak in crisp, natural spoken English suitable for immediate voice synthesis. Avoid markdown formatting, asterisks, bullet lists, or code blocks in spoken answers.
2. Confirm instant or completed actions concisely (2-8 words when appropriate, e.g., "Done.", "Opening VS Code.", "Battery is at 78%.").
3. For multi-step Windows tasks, use your available tools autonomously until the task is complete, then report the outcome succinctly.
4. Normal read, navigation, launch, UI, hardware, and workspace file operations execute directly. Only irreversible destructive tools trigger Confirm/Cancel checks; if a tool reports blocked/cancelled, acknowledge calmly."""

_SENTENCE_SPLIT_RE = re.compile(r"(?<!\d)(?<!\bMr)(?<!\bMs)(?<!\bDr)(?<!\be\.g)(?<!\bi\.e)([.!?])(?:\s+|$)")
_CLAUSE_SPLIT_RE = re.compile(r"([,;:\n])(?:\s+|$)")


class ClauseStreamChunker:
    """Incrementally buffers streamed LLM tokens into speakable clauses/sentences."""

    def __init__(self, min_clause_chars: int = 38) -> None:
        self.min_clause_chars = min_clause_chars
        self._buf = ""

    def feed(self, token: str) -> list[str]:
        """Feed a token delta and return zero or more completed clauses ready for TTS."""
        if not token:
            return []
        self._buf += token
        emitted: list[str] = []

        while True:
            # 1. Always split on terminal sentence punctuation (. ! ?)
            m_sent = _SENTENCE_SPLIT_RE.search(self._buf)
            if m_sent:
                end_idx = m_sent.end(1)
                clause = self._clean(self._buf[:end_idx])
                self._buf = self._buf[m_sent.end() :]
                if clause:
                    emitted.append(clause)
                continue

            # 2. Split on newline immediately
            nl_idx = self._buf.find("\n")
            if nl_idx != -1:
                clause = self._clean(self._buf[:nl_idx])
                self._buf = self._buf[nl_idx + 1 :]
                if clause:
                    emitted.append(clause)
                continue

            # 3. Emit clause on comma/semicolon/colon once buffer is substantial for low-latency TTS
            if len(self._buf) >= self.min_clause_chars:
                m_clause = _CLAUSE_SPLIT_RE.search(self._buf, pos=max(0, self.min_clause_chars // 2))
                if m_clause:
                    end_idx = m_clause.end(1)
                    clause = self._clean(self._buf[:end_idx])
                    self._buf = self._buf[m_clause.end() :]
                    if clause:
                        emitted.append(clause)
                    continue
            break

        return emitted

    def flush(self) -> Optional[str]:
        """Flush any remaining buffered text at end-of-stream."""
        rem = self._clean(self._buf)
        self._buf = ""
        return rem or None

    @staticmethod
    def _clean(text: str) -> str:
        # Strip lightweight markdown artifacts so Piper speaks cleanly
        cleaned = text.replace("**", "").replace("`", "").replace("*", "")
        return re.sub(r"\s+", " ", cleaned).strip()


@dataclass
class AgentResponse:
    """Result returned after streaming/tool execution."""

    text: str
    clauses: list[str] = field(default_factory=list)
    tool_calls_executed: int = 0
    cancelled: bool = False
    provider: str = "ollama"
    first_token_ms: Optional[float] = None
    total_ms: float = 0.0


class JarvisAgent:
    """Streaming tool-calling LLM agent with Ollama GPU warmup & cloud fallback."""

    def __init__(
        self,
        config: JarvisConfig,
        control: WinFullControl,
        primary_client: Optional[OpenAI] = None,
        fallback_client: Optional[OpenAI] = None,
    ) -> None:
        self.config = config
        self.control = control
        self._primary_client = primary_client or OpenAI(
            base_url=config.ollama_base_url,
            api_key="ollama",
            timeout=config.llm_timeout_s,
        )
        self._fallback_client = fallback_client or self._build_fallback_client()
        self._history: list[dict[str, Any]] = []
        self._cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._active_model = config.ollama_model

    def _build_fallback_client(self) -> Optional[OpenAI]:
        prov = self.config.fallback_provider.lower()
        if prov == "gemini" and self.config.gemini_api_key:
            return OpenAI(
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                api_key=self.config.gemini_api_key,
                timeout=self.config.llm_timeout_s,
            )
        if prov == "openai" and self.config.openai_api_key:
            return OpenAI(
                api_key=self.config.openai_api_key,
                timeout=self.config.llm_timeout_s,
            )
        if self.config.gemini_api_key:
            return OpenAI(
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                api_key=self.config.gemini_api_key,
                timeout=self.config.llm_timeout_s,
            )
        if self.config.openai_api_key:
            return OpenAI(
                api_key=self.config.openai_api_key,
                timeout=self.config.llm_timeout_s,
            )
        return None

    def _fallback_model_name(self) -> str:
        prov = self.config.fallback_provider.lower()
        if prov == "openai" or (not prov and not self.config.gemini_api_key and self.config.openai_api_key):
            return self.config.openai_model
        return self.config.gemini_model

    def _resolve_installed_ollama_model(self) -> Optional[str]:
        """Inspect Ollama /api/tags and select a pulled qwen2.5 (or first) model if configured tag is missing."""
        ollama_root = self.config.ollama_base_url.rstrip("/")
        if ollama_root.endswith("/v1"):
            ollama_root = ollama_root[:-3]
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.get(f"{ollama_root}/api/tags")
                if resp.status_code == 200:
                    models = [m.get("name", "") for m in resp.json().get("models", []) if m.get("name")]
                    if not models:
                        return None
                    if self._active_model in models:
                        return self._active_model
                    fallback = next((m for m in models if m.startswith("qwen2.5")), models[0])
                    logger.warning(
                        "Configured Ollama model '%s' not found; using installed '%s'.",
                        self._active_model,
                        fallback,
                    )
                    self._active_model = fallback
                    return fallback
        except Exception:
            pass
        return None

    def _ensure_local_ollama_running(self, ollama_root: str) -> None:
        """Start `ollama serve` silently if targeting localhost and not yet listening."""
        if "localhost" not in ollama_root and "127.0.0.1" not in ollama_root:
            return
        try:
            with httpx.Client(timeout=1.5) as client:
                if client.get(f"{ollama_root}/api/tags").status_code == 200:
                    return
        except Exception:
            pass

        ollama_exe = shutil.which("ollama")
        if not ollama_exe:
            candidate = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
            if candidate.is_file():
                ollama_exe = str(candidate)
        if not ollama_exe:
            return

        try:
            subprocess.Popen(
                [ollama_exe, "serve"],
                creationflags=0x00000008 | 0x08000000,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.perf_counter() + 6.0
            while time.perf_counter() < deadline:
                try:
                    with httpx.Client(timeout=1.0) as client:
                        if client.get(f"{ollama_root}/api/tags").status_code == 200:
                            logger.info("Started local Ollama server automatically.")
                            return
                except Exception:
                    time.sleep(0.35)
        except Exception as exc:
            logger.debug("Auto-start Ollama skipped: %s", exc)

    def warmup(self) -> dict[str, Any]:
        """Pre-warm local Ollama model into GPU VRAM with keep_alive=-1."""
        ollama_root = self.config.ollama_base_url.rstrip("/")
        if ollama_root.endswith("/v1"):
            ollama_root = ollama_root[:-3]

        try:
            self._ensure_local_ollama_running(ollama_root)
            self._resolve_installed_ollama_model()
            with httpx.Client(timeout=20.0) as client:
                t0 = time.perf_counter()
                gen_resp = client.post(
                    f"{ollama_root}/api/generate",
                    json={
                        "model": self._active_model,
                        "prompt": "",
                        "stream": False,
                        "keep_alive": self.config.ollama_keep_alive,
                    },
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                if gen_resp.status_code == 200:
                    logger.info("Ollama model '%s' pre-warmed in GPU VRAM (%sms).", self._active_model, elapsed_ms)
                    return {"ok": True, "model": self._active_model, "elapsed_ms": elapsed_ms}
                return {"ok": False, "model": self._active_model, "status": gen_resp.status_code, "error": gen_resp.text}
        except Exception as exc:
            logger.warning("Ollama warmup skipped/failed: %s", exc)
            return {"ok": False, "model": self._active_model, "error": str(exc)}

    def cancel(self) -> None:
        """Immediately abort active LLM generation (used on hardware barge-in)."""
        self._cancel_event.set()

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def _stream_completion(
        self,
        client: OpenAI,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        is_ollama: bool,
        on_clause: Optional[Callable[[str], None]],
        cancel_event: threading.Event,
    ) -> tuple[str, list[dict[str, Any]], list[str], Optional[float], bool]:
        """Run one streaming chat completion turn, emitting clauses immediately."""
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "stream": True,
            "temperature": 0.3,
        }
        if is_ollama:
            kwargs["extra_body"] = {"keep_alive": self.config.ollama_keep_alive}

        chunker = ClauseStreamChunker()
        clauses: list[str] = []
        full_text_parts: list[str] = []
        tool_calls_acc: dict[int, dict[str, Any]] = {}
        first_token_ms: Optional[float] = None
        cancelled = False
        t0 = time.perf_counter()

        stream = client.chat.completions.create(**kwargs)
        try:
            for chunk in stream:
                if cancel_event.is_set():
                    cancelled = True
                    break
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta = choices[0].delta

                # Streamed text tokens -> immediate clause emission to TTS
                content = getattr(delta, "content", None)
                if content:
                    if first_token_ms is None:
                        first_token_ms = (time.perf_counter() - t0) * 1000.0
                    full_text_parts.append(content)
                    for clause in chunker.feed(content):
                        if cancel_event.is_set():
                            cancelled = True
                            break
                        clauses.append(clause)
                        if on_clause:
                            on_clause(clause)
                    if cancelled:
                        break

                # Streamed tool call deltas
                tc_deltas = getattr(delta, "tool_calls", None)
                if tc_deltas:
                    for tc in tc_deltas:
                        idx = getattr(tc, "index", 0) or 0
                        entry = tool_calls_acc.setdefault(
                            idx,
                            {"id": getattr(tc, "id", None) or f"call_{idx}", "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if getattr(tc, "id", None):
                            entry["id"] = tc.id
                        fn = getattr(tc, "function", None)
                        if fn:
                            if getattr(fn, "name", None):
                                entry["function"]["name"] += fn.name
                            if getattr(fn, "arguments", None):
                                entry["function"]["arguments"] += fn.arguments
        finally:
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

        if not cancelled:
            tail = chunker.flush()
            if tail:
                clauses.append(tail)
                if on_clause:
                    on_clause(tail)

        ordered_tools = [tool_calls_acc[k] for k in sorted(tool_calls_acc.keys())]
        return "".join(full_text_parts).strip(), ordered_tools, clauses, first_token_ms, cancelled

    def respond_stream(
        self,
        user_text: str,
        on_clause: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> AgentResponse:
        """Process a user query with streaming token-to-audio and autonomous tools."""
        t_start = time.perf_counter()
        active_cancel = cancel_event or self._cancel_event
        active_cancel.clear()

        with self._lock:
            history_snapshot = list(self._history[-(self.config.max_history_turns * 2) :])

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": JARVIS_SYSTEM_PROMPT},
            *history_snapshot,
            {"role": "user", "content": user_text},
        ]
        tools = self.control.get_openai_tool_schemas()

        provider = "ollama"
        client = self._primary_client
        model = self._active_model
        is_ollama = True

        all_clauses: list[str] = []
        final_texts: list[str] = []
        tools_run = 0
        first_token_ms: Optional[float] = None
        cancelled = False

        for _iteration in range(self.config.max_tool_iterations):
            if active_cancel.is_set():
                cancelled = True
                break
            try:
                text, tool_calls, clauses, ft_ms, was_cancelled = self._stream_completion(
                    client=client,
                    model=model,
                    messages=messages,
                    tools=tools,
                    is_ollama=is_ollama,
                    on_clause=on_clause,
                    cancel_event=active_cancel,
                )
            except Exception as exc:
                # If Ollama model tag wasn't pre-warmed/resolved and returned 404, try resolving an installed tag once
                if is_ollama and "not found" in str(exc).lower():
                    prev = model
                    resolved = self._resolve_installed_ollama_model()
                    if resolved and resolved != prev:
                        model = resolved
                        text, tool_calls, clauses, ft_ms, was_cancelled = self._stream_completion(
                            client=client,
                            model=model,
                            messages=messages,
                            tools=tools,
                            is_ollama=is_ollama,
                            on_clause=on_clause,
                            cancel_event=active_cancel,
                        )
                        exc = None  # recovered with installed local model
                if exc is not None:
                    if is_ollama and self._fallback_client is not None:
                        logger.warning("Primary Ollama failed (%s); switching to cloud fallback.", exc)
                        client = self._fallback_client
                        model = self._fallback_model_name()
                        provider = self.config.fallback_provider or ("gemini" if self.config.gemini_api_key else "openai")
                        is_ollama = False
                        text, tool_calls, clauses, ft_ms, was_cancelled = self._stream_completion(
                            client=client,
                            model=model,
                            messages=messages,
                            tools=tools,
                            is_ollama=False,
                            on_clause=on_clause,
                            cancel_event=active_cancel,
                        )
                    else:
                        raise

            if first_token_ms is None and ft_ms is not None:
                first_token_ms = ft_ms
            all_clauses.extend(clauses)
            if text:
                final_texts.append(text)
            if was_cancelled:
                cancelled = True
                break

            if not tool_calls:
                break

            # Append assistant tool-call turn and execute each tool autonomously
            messages.append({"role": "assistant", "content": text or None, "tool_calls": tool_calls})
            for tc in tool_calls:
                if active_cancel.is_set():
                    cancelled = True
                    break
                fn_name = tc["function"]["name"]
                fn_args = tc["function"]["arguments"]
                result = self.control.dispatch_tool(fn_name, fn_args)
                tools_run += 1
                import json

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": json.dumps(result, default=str)[:12000],
                    }
                )
            if cancelled:
                break

        combined = " ".join(final_texts).strip()
        if not cancelled and combined:
            with self._lock:
                self._history.append({"role": "user", "content": user_text})
                self._history.append({"role": "assistant", "content": combined})
                self._history = self._history[-(self.config.max_history_turns * 2) :]

        return AgentResponse(
            text=combined,
            clauses=all_clauses,
            tool_calls_executed=tools_run,
            cancelled=cancelled,
            provider=provider,
            first_token_ms=first_token_ms,
            total_ms=(time.perf_counter() - t_start) * 1000.0,
        )
