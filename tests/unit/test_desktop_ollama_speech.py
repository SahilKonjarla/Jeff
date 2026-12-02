"""Speech adapter contracts; all loopback requests are mocked.

Pin model identity before audio upload and test client-side cancellation without
assuming that a local runner stopped its work.
"""

import io
import json
import socket
import wave
from unittest.mock import Mock

import pytest

from jeff.infrastructure.ollama_speech import (
    MODEL,
    MODEL_DIGEST,
    OllamaSpeech,
    SpeechUnavailable,
    pcm_wav,
)


def fixture_model(digest: str = MODEL_DIGEST) -> bytes:
    return json.dumps(
        {"models": [{"name": MODEL, "digest": digest, "capabilities": ["audio", "speech"]}]}
    ).encode()


def test_transcription_uses_only_pinned_local_model_and_in_memory_wav(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ollama = OllamaSpeech()
    request = Mock(side_effect=[fixture_model(), b'{"text":"What branch am I on?"}'])
    monkeypatch.setattr(ollama, "_request", request)
    assert ollama.transcribe(b"\x03\x00", 48_000) == "What branch am I on?"
    _, endpoint, body, content_type, cap = request.call_args.args
    assert endpoint == "/v1/audio/transcriptions" and cap == 8192
    assert content_type.startswith("multipart/form-data;")
    assert MODEL.encode() in body and b"RIFF" in body


def test_mismatched_model_prevents_audio_submission(monkeypatch: pytest.MonkeyPatch) -> None:
    ollama = OllamaSpeech()
    request = Mock(return_value=fixture_model("moved"))
    monkeypatch.setattr(ollama, "_request", request)
    with pytest.raises(SpeechUnavailable, match="pinned speech model"):
        ollama.transcribe(b"\x03\x00", 48_000)
    request.assert_called_once()
    assert request.call_args.args[1] == "/api/tags"


def test_requested_voice_and_pcm_stream_are_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    ollama = OllamaSpeech()
    verified = Mock(return_value=0)
    request = Mock(return_value=b"")
    monkeypatch.setattr(ollama, "_verified_model", verified)
    monkeypatch.setattr(ollama, "_request", request)
    emit = Mock()
    with pytest.raises(SpeechUnavailable, match="voice"):
        ollama.stream_speech("A reply.", "unreviewed-voice", emit)
    request.assert_not_called()
    ollama.stream_speech("A reply.", "female-british-english", emit)
    assert json.loads(request.call_args.args[2])["voice"] == "female-british-english"
    assert json.loads(request.call_args.args[2])["response_format"] == "pcm"
    assert request.call_args.kwargs["emit"] is emit


def test_stream_emits_incremental_parts_without_buffering_response() -> None:
    ollama = OllamaSpeech()
    response = Mock()
    emitted: list[bytes] = []

    def read(_size: int) -> bytes:
        if not emitted:
            return b"\x01"
        if len(emitted) == 1:
            return b"\x00"
        return b""

    response.read1.side_effect = read
    ollama._deliver_pcm(response, 0, 8, emitted.append)
    assert emitted == [b"\x01", b"\x00"]
    response.read.assert_not_called()


def test_speech_pcm_is_wrapped_without_a_file(monkeypatch: pytest.MonkeyPatch) -> None:
    ollama = OllamaSpeech()
    request = Mock(side_effect=[fixture_model(), b"\x04\x00\x03\x00"])
    monkeypatch.setattr(ollama, "_request", request)
    wav = ollama.synthesize("The current branch is main.")
    with wave.open(io.BytesIO(wav)) as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 24_000)
        assert audio.readframes(2) == b"\x04\x00\x03\x00"
    assert json.loads(request.call_args.args[2])["response_format"] == "pcm"


def test_cancel_closes_socket_direction_and_fences_the_old_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jeff.infrastructure import ollama_speech

    ollama = OllamaSpeech()
    connection = Mock()
    factory = Mock(return_value=connection)
    monkeypatch.setattr(ollama_speech.http.client, "HTTPConnection", factory)
    connection.getresponse.side_effect = lambda: cancel(ollama)
    with pytest.raises(OSError, match="aborted"):
        ollama.transcribe(b"\x03\x00", 48_000)
    factory.assert_called_once_with("127.0.0.1", 11434, timeout=20.0)
    connection.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    connection.close.assert_called_once()


def cancel(ollama: OllamaSpeech) -> None:
    ollama.cancel()
    raise OSError("aborted")


@pytest.mark.parametrize("pcm", [b"", b"\x00", bytes(480_002)])
def test_invalid_pcm_is_rejected(pcm: bytes) -> None:
    with pytest.raises(SpeechUnavailable, match="Invalid PCM"):
        pcm_wav(pcm, 8_000)
