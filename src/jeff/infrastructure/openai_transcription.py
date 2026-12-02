"""Build and validate bounded OpenAI transcription requests over an injected transport.

The request contains released audio and a model ID, not project context. Only
Desktop Proof composes a real fallback route.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol
from uuid import uuid4

from jeff.application.speech_fallback import (
    SpeechFallbackPolicy,
    SpeechRequestCancelled,
    SpeechRoute,
)

from .ollama_speech import pcm_wav

_ENDPOINT = "https://api.openai.com/v1/audio/transcriptions"
_MODEL = "gpt-transcribe"
_MAX_RESPONSE_BYTES = 16_384
_MAX_TEXT = 256


class CloudTranscriptionUnavailable(OSError):
    """The cloud route was refused or could not return a valid transcript."""


@dataclass(frozen=True)
class TranscriptionRequest:
    """A bounded provider request whose audio is omitted from its repr."""

    content_type: str
    body: bytes = field(repr=False)
    endpoint: str = field(init=False, default=_ENDPOINT)
    response_limit: int = field(init=False, default=_MAX_RESPONSE_BYTES)
    timeout_seconds: float = field(init=False, default=20.0)


@dataclass(frozen=True)
class TranscriptionResponse:
    """Provider status and body; the body is omitted from repr to protect text."""

    status: int
    body: bytes = field(repr=False)


class TranscriptionTransport(Protocol):
    """One request to the pinned STT endpoint, authorized at send time."""

    def __call__(
        self, request: TranscriptionRequest, *, authorize_send: Callable[[], None]
    ) -> TranscriptionResponse:
        """Check authorization at send; respect limits and never redirect, retry, or log."""
        ...


class OpenAITranscription:
    """Use only as an injected cloud STT route after a classified local failure."""

    def __init__(
        self,
        transport: TranscriptionTransport,
        policy: Callable[[], SpeechFallbackPolicy],
        *,
        scope_current: Callable[[], bool],
    ) -> None:
        self._transport, self._policy = transport, policy
        self._scope_current = scope_current

    def transcribe(
        self, pcm: bytes, sample_rate: int, *, cancelled: Callable[[], bool] = lambda: False
    ) -> str:
        def authorize() -> None:
            if cancelled() or not self._scope_current():
                raise SpeechRequestCancelled("Speech request is no longer current")
            if not self._policy().allows(SpeechRoute.TRANSCRIPTION):
                raise CloudTranscriptionUnavailable("Cloud transcription is disabled")

        authorize()
        wav = pcm_wav(pcm, sample_rate)
        boundary = uuid4().hex
        header = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n'
            f'{_MODEL}\r\n--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            'filename="utterance.wav"\r\nContent-Type: audio/wav\r\n\r\n'
        ).encode("ascii")
        request = TranscriptionRequest(
            f"multipart/form-data; boundary={boundary}",
            header + wav + f"\r\n--{boundary}--\r\n".encode("ascii"),
        )
        authorize()
        response = self._transport(request, authorize_send=authorize)
        authorize()
        if response.status != 200 or len(response.body) > request.response_limit:
            raise CloudTranscriptionUnavailable("Cloud transcription request failed")
        try:
            result = json.loads(response.body)
        except (UnicodeError, ValueError):
            raise CloudTranscriptionUnavailable("Invalid cloud transcription response") from None
        text = result.get("text") if isinstance(result, dict) else None
        if not isinstance(text, str) or len(text) > _MAX_TEXT:
            raise CloudTranscriptionUnavailable("Invalid cloud transcription response")
        return text
