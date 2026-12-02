"""OpenAI STT contract checks with an in-memory fake, never a network call.

The fake makes admission at send time observable and checks that only the
bounded WAV and model identifier are in the multipart payload.
"""

import io
import wave
from collections.abc import Callable
from email import policy
from email.parser import BytesParser
from unittest.mock import Mock

import pytest

from jeff.application.speech_fallback import (
    LocalEngineFailure,
    SpeechFallback,
    SpeechFallbackPolicy,
    SpeechMode,
    SpeechRequestCancelled,
    SpeechRoute,
)
from jeff.infrastructure.openai_transcription import (
    CloudTranscriptionUnavailable,
    OpenAITranscription,
    TranscriptionRequest,
    TranscriptionResponse,
)


class Rig:
    def __init__(self) -> None:
        self.policy = SpeechFallbackPolicy(cloud_stt=True)
        self.current = True
        self.cancelled = False
        self.before_send: Callable[[], None] = lambda: None
        self.after_send: Callable[[], None] = lambda: None
        self.sent: list[TranscriptionRequest] = []
        self.response = TranscriptionResponse(200, b'{"text":"What branch am I on?"}')
        self.adapter = OpenAITranscription(
            self.transport, lambda: self.policy, scope_current=lambda: self.current
        )

    def transport(
        self, request: TranscriptionRequest, *, authorize_send: Callable[[], None]
    ) -> TranscriptionResponse:
        self.before_send()
        authorize_send()
        self.sent.append(request)
        self.after_send()
        return self.response

    def transcribe(self) -> str:
        return self.adapter.transcribe(
            b"\x01\x00\x02\x00", 48_000, cancelled=lambda: self.cancelled
        )


def test_fallback_sends_only_released_wav_to_fixed_endpoint() -> None:
    rig = Rig()
    local = Mock(side_effect=LocalEngineFailure("Engine unavailable"))
    notice = Mock()
    fallback = SpeechFallback(
        lambda: rig.policy,
        local_stt=local,
        local_tts=Mock(),
        cloud_stt=rig.adapter.transcribe,
        on_cloud_attempt=notice,
    )
    assert fallback.transcribe(b"\x01\x00\x02\x00", 48_000) == "What branch am I on?"
    local.assert_called_once_with(b"\x01\x00\x02\x00", 48_000)
    notice.assert_called_once_with(SpeechRoute.TRANSCRIPTION)
    (request,) = rig.sent
    assert request.endpoint == "https://api.openai.com/v1/audio/transcriptions"
    assert request.response_limit == 16_384 and request.timeout_seconds == 20.0
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {request.content_type}\r\n\r\n".encode() + request.body
    )
    model, file = list(message.iter_parts())
    assert model.get_param("name", header="content-disposition") == "model"
    assert model.get_payload(decode=True) == b"gpt-transcribe"
    assert file.get_param("name", header="content-disposition") == "file"
    assert file.get_content_type() == "audio/wav"
    wav = file.get_payload(decode=True)
    assert isinstance(wav, bytes)
    with wave.open(io.BytesIO(wav)) as clip:
        assert (clip.getnchannels(), clip.getsampwidth(), clip.getframerate()) == (1, 2, 48_000)
        assert clip.readframes(2) == b"\x01\x00\x02\x00"


@pytest.mark.parametrize("mode", [SpeechMode.LOCAL_ONLY, SpeechMode.OFFLINE])
def test_mode_change_at_transport_boundary_stops_send(mode: SpeechMode) -> None:
    rig = Rig()
    rig.before_send = lambda: setattr(rig, "policy", SpeechFallbackPolicy(mode, cloud_stt=True))
    with pytest.raises(CloudTranscriptionUnavailable, match="disabled"):
        rig.transcribe()
    assert rig.sent == []


@pytest.mark.parametrize("field", ["cancelled", "current"])
def test_stale_or_cancelled_request_blocks_send(field: str) -> None:
    rig = Rig()
    rig.before_send = lambda: setattr(rig, field, field == "cancelled")
    with pytest.raises(SpeechRequestCancelled):
        rig.transcribe()
    assert rig.sent == []


def test_disabling_route_discards_late_response() -> None:
    rig = Rig()
    rig.after_send = lambda: setattr(rig, "policy", SpeechFallbackPolicy())
    with pytest.raises(CloudTranscriptionUnavailable, match="disabled"):
        rig.transcribe()
    assert len(rig.sent) == 1


@pytest.mark.parametrize(
    "response",
    [
        TranscriptionResponse(307, b"do not redirect"),
        TranscriptionResponse(429, b"do not retry"),
        TranscriptionResponse(200, bytes(16_385)),
        TranscriptionResponse(200, b'{"text":123}'),
        TranscriptionResponse(200, b"not json"),
    ],
)
def test_invalid_response_fails_once_without_exposing_payload(
    response: TranscriptionResponse,
) -> None:
    rig = Rig()
    rig.response = response
    with pytest.raises(CloudTranscriptionUnavailable) as error:
        rig.transcribe()
    assert len(rig.sent) == 1
    assert "not json" not in str(error.value) and "do not" not in str(error.value)


def test_tts_opt_in_does_not_authorize_adapter() -> None:
    rig = Rig()
    rig.policy = SpeechFallbackPolicy(cloud_tts=True)
    with pytest.raises(CloudTranscriptionUnavailable, match="disabled"):
        rig.transcribe()
    assert rig.sent == []
