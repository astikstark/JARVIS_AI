"""Unit tests for config.py environment parsing and `.env` loading."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import _env_bool, _env_device, _env_float, _env_int, load_config


class TestConfigParsing(unittest.TestCase):
    """Tests for typed environment helpers and `.env` config loading."""

    def test_env_helpers_parse_valid_and_default_values(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TEST_BOOL_TRUE": "yes",
                "TEST_BOOL_FALSE": "off",
                "TEST_INT": " 42 ",
                "TEST_INT_BLANK": "   ",
                "TEST_FLOAT": "0.75",
                "TEST_DEV_INT": "2",
                "TEST_DEV_NAME": "Microphone Array",
                "TEST_DEV_BLANK": "",
            },
            clear=False,
        ):
            self.assertTrue(_env_bool("TEST_BOOL_TRUE", False))
            self.assertFalse(_env_bool("TEST_BOOL_FALSE", True))
            self.assertTrue(_env_bool("TEST_BOOL_MISSING", True))

            self.assertEqual(_env_int("TEST_INT", 10), 42)
            self.assertEqual(_env_int("TEST_INT_BLANK", 10), 10)
            self.assertEqual(_env_float("TEST_FLOAT", 0.5), 0.75)

            self.assertEqual(_env_device("TEST_DEV_INT"), 2)
            self.assertEqual(_env_device("TEST_DEV_NAME"), "Microphone Array")
            self.assertIsNone(_env_device("TEST_DEV_BLANK"))
            self.assertIsNone(_env_device("TEST_DEV_MISSING"))

    def test_load_config_reads_custom_env_without_overriding_process_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "JARVIS_STT_MODEL=small.en\n"
                "JARVIS_HUD_PORT=9123\n"
                "JARVIS_HUD_ENABLED=true\n"
                "JARVIS_FALLBACK_PROVIDER=Gemini\n",
                encoding="utf-8",
            )
            env_keys = (
                "JARVIS_STT_MODEL",
                "JARVIS_HUD_PORT",
                "JARVIS_HUD_ENABLED",
                "JARVIS_FALLBACK_PROVIDER",
            )
            clean_env = {k: v for k, v in os.environ.items() if k not in env_keys}
            clean_env["JARVIS_HUD_PORT"] = "9999"
            with patch.dict(os.environ, clean_env, clear=True):
                cfg = load_config(env_path=env_file)
                self.assertEqual(cfg.stt_model, "small.en")
                self.assertEqual(cfg.hud_port, 9999)
                self.assertTrue(cfg.hud_enabled)
                self.assertEqual(cfg.fallback_provider, "gemini")


if __name__ == "__main__":
    unittest.main()
