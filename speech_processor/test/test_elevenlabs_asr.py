#!/usr/bin/env python3

# Copyright (c) 2026, PawAI contributors
# SPDX-License-Identifier: BSD-3-Clause

"""Unit tests for ElevenLabs Scribe ASR provider and whisper_local fallback.

These tests mock HTTP and never call the real ElevenLabs API.
"""
from __future__ import annotations

import io
import sys
import types
import wave
from typing import Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest
import requests


def _ensure_module(name: str) -> types.ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


# Stub ROS so stt_intent_node can be imported outside a ROS overlay.
_rclpy = _ensure_module("rclpy")
_rclpy_node = _ensure_module("rclpy.node")
_rclpy_node.Node = type("Node", (), {})
_rclpy_qos = _ensure_module("rclpy.qos")
_rclpy_qos.QoSProfile = type("QoSProfile", (), {"__init__": lambda self, **kwargs: None})
_rclpy_qos.DurabilityPolicy = type("DurabilityPolicy", (), {"TRANSIENT_LOCAL": 1})
_std_msgs = _ensure_module("std_msgs")
_std_msgs_msg = _ensure_module("std_msgs.msg")
_std_msgs_msg.Bool = type("Bool", (), {})
_std_msgs_msg.String = type("String", (), {})

from speech_processor.stt_intent_node import (  # noqa: E402
    ASRProvider,
    ASRResult,
    ElevenLabsASRProvider,
    SttIntentNode,
)


FAKE_API_KEY = "test-elevenlabs-key-not-real"


def _minimal_wav_bytes(duration_ms: int = 200, sample_rate: int = 16000) -> bytes:
    n_frames = max(1, int(sample_rate * duration_ms / 1000.0))
    pcm = b"\x00\x00" * n_frames
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm)
    return buf.getvalue()


class _FakeLogger:
    def __init__(self) -> None:
        self.warnings: List[str] = []

    def warn(self, msg: str) -> None:
        self.warnings.append(str(msg))

    def info(self, msg: str) -> None:
        del msg


class _FakeWhisperProvider(ASRProvider):
    def __init__(self, text: str = "本機備援") -> None:
        super().__init__(provider_name="whisper_local", timeout_sec=4.0)
        self.text = text
        self.calls = 0

    def transcribe(
        self, audio_bytes: bytes, sample_rate: int, language: str
    ) -> ASRResult:
        del audio_bytes, sample_rate, language
        self.calls += 1
        return ASRResult(
            text=self.text,
            provider=self.provider_name,
            latency_ms=12.0,
            degraded=True,
        )


class _FallbackHarness:
    """Minimal stand-in so we can call SttIntentNode._transcribe_with_fallback."""

    def __init__(
        self,
        providers: Dict[str, ASRProvider],
        provider_order: List[str],
    ) -> None:
        self.providers = providers
        self.provider_order = provider_order
        self.sample_rate = 16000
        self.language = "zh"
        self._logger = _FakeLogger()

    def get_logger(self) -> _FakeLogger:
        return self._logger


def _run_fallback(
    providers: Dict[str, ASRProvider],
    provider_order: Optional[List[str]] = None,
) -> Tuple[Optional[ASRResult], List[str], _FallbackHarness]:
    order = provider_order or ["elevenlabs", "whisper_local"]
    harness = _FallbackHarness(providers, order)
    result, errors = SttIntentNode._transcribe_with_fallback(
        harness, _minimal_wav_bytes()
    )
    return result, errors, harness


def _ok_response(text: str = "你好") -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "language_code": "zh",
        "language_probability": 0.98,
        "text": text,
    }
    response.raise_for_status.return_value = None
    return response


def test_elevenlabs_success_sends_wav_model_and_api_key_header() -> None:
    audio = _minimal_wav_bytes()
    provider = ElevenLabsASRProvider(
        timeout_sec=5.0, model_id="scribe_v3", language_code="zh"
    )

    with patch.dict("os.environ", {"ELEVENLABS_API_KEY": FAKE_API_KEY}, clear=False):
        with patch(
            "speech_processor.stt_intent_node.requests.post",
            return_value=_ok_response("坐下"),
        ) as post:
            result = provider.transcribe(audio, 16000, "zh")

    assert result.text == "坐下"
    assert result.provider == "elevenlabs"
    assert post.call_count == 1

    kwargs = post.call_args.kwargs
    assert post.call_args.args[0] == ElevenLabsASRProvider.API_URL
    assert kwargs["headers"]["xi-api-key"] == FAKE_API_KEY
    assert kwargs["timeout"] == 5.0
    assert kwargs["data"]["model_id"] == "scribe_v3"
    assert kwargs["data"]["language_code"] == "zh"
    assert kwargs["data"]["tag_audio_events"] == "false"
    filename, payload, mime = kwargs["files"]["file"]
    assert filename == "speech.wav"
    assert payload == audio
    assert mime == "audio/wav"


def test_elevenlabs_model_id_is_configurable() -> None:
    provider = ElevenLabsASRProvider(model_id="scribe_v2", language_code="zh")
    with patch.dict("os.environ", {"ELEVENLABS_API_KEY": FAKE_API_KEY}, clear=False):
        with patch(
            "speech_processor.stt_intent_node.requests.post",
            return_value=_ok_response("好"),
        ) as post:
            provider.transcribe(_minimal_wav_bytes(), 16000, "zh")
    assert post.call_args.kwargs["data"]["model_id"] == "scribe_v2"


def test_missing_api_key_raises_without_http_call() -> None:
    provider = ElevenLabsASRProvider()
    env = {"ELEVENLABS_API_KEY": ""}
    with patch.dict("os.environ", env, clear=False):
        with patch("speech_processor.stt_intent_node.requests.post") as post:
            with pytest.raises(RuntimeError, match="ELEVENLABS_API_KEY"):
                provider.transcribe(_minimal_wav_bytes(), 16000, "zh")
    post.assert_not_called()


def test_missing_api_key_falls_back_to_whisper_local() -> None:
    whisper = _FakeWhisperProvider("過來")
    providers = {
        "elevenlabs": ElevenLabsASRProvider(),
        "whisper_local": whisper,
    }
    with patch.dict("os.environ", {"ELEVENLABS_API_KEY": ""}, clear=False):
        with patch("speech_processor.stt_intent_node.requests.post") as post:
            result, errors, harness = _run_fallback(providers)

    post.assert_not_called()
    assert result is not None
    assert result.provider == "whisper_local"
    assert result.text == "過來"
    assert result.degraded is True
    assert whisper.calls == 1
    assert any("elevenlabs" in err and "ELEVENLABS_API_KEY" in err for err in errors)
    joined_logs = " ".join(harness.get_logger().warnings)
    assert FAKE_API_KEY not in joined_logs
    assert FAKE_API_KEY not in " ".join(errors)


def test_timeout_falls_back_to_whisper_local() -> None:
    whisper = _FakeWhisperProvider("停止")
    providers = {
        "elevenlabs": ElevenLabsASRProvider(timeout_sec=5.0),
        "whisper_local": whisper,
    }
    with patch.dict("os.environ", {"ELEVENLABS_API_KEY": FAKE_API_KEY}, clear=False):
        with patch(
            "speech_processor.stt_intent_node.requests.post",
            side_effect=requests.Timeout("timed out"),
        ):
            result, errors, harness = _run_fallback(providers)

    assert result is not None
    assert result.provider == "whisper_local"
    assert result.text == "停止"
    assert whisper.calls == 1
    assert any("elevenlabs" in err for err in errors)
    assert FAKE_API_KEY not in " ".join(errors)
    assert FAKE_API_KEY not in " ".join(harness.get_logger().warnings)


def test_http_error_falls_back_to_whisper_local() -> None:
    whisper = _FakeWhisperProvider("站起來")
    providers = {
        "elevenlabs": ElevenLabsASRProvider(),
        "whisper_local": whisper,
    }
    bad = MagicMock()
    bad.status_code = 401
    bad.raise_for_status.side_effect = requests.HTTPError("401 Unauthorized")

    with patch.dict("os.environ", {"ELEVENLABS_API_KEY": FAKE_API_KEY}, clear=False):
        with patch(
            "speech_processor.stt_intent_node.requests.post",
            return_value=bad,
        ):
            result, errors, _harness = _run_fallback(providers)

    assert result is not None
    assert result.provider == "whisper_local"
    assert result.text == "站起來"
    assert whisper.calls == 1
    assert any("elevenlabs" in err for err in errors)
    assert FAKE_API_KEY not in " ".join(errors)


def test_empty_transcript_falls_back_to_whisper_local() -> None:
    whisper = _FakeWhisperProvider("你好")
    providers = {
        "elevenlabs": ElevenLabsASRProvider(),
        "whisper_local": whisper,
    }
    with patch.dict("os.environ", {"ELEVENLABS_API_KEY": FAKE_API_KEY}, clear=False):
        with patch(
            "speech_processor.stt_intent_node.requests.post",
            return_value=_ok_response("   "),
        ):
            result, errors, _harness = _run_fallback(providers)

    assert result is not None
    assert result.provider == "whisper_local"
    assert whisper.calls == 1
    assert any("elevenlabs" in err and "empty transcript" in err for err in errors)


def test_success_does_not_call_whisper() -> None:
    whisper = _FakeWhisperProvider("should-not-run")
    providers = {
        "elevenlabs": ElevenLabsASRProvider(),
        "whisper_local": whisper,
    }
    with patch.dict("os.environ", {"ELEVENLABS_API_KEY": FAKE_API_KEY}, clear=False):
        with patch(
            "speech_processor.stt_intent_node.requests.post",
            return_value=_ok_response("拍照"),
        ):
            result, errors, _harness = _run_fallback(providers)

    assert result is not None
    assert result.provider == "elevenlabs"
    assert result.text == "拍照"
    assert result.degraded is False
    assert whisper.calls == 0
    assert errors == []
