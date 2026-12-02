"""Provider-neutral fallback for streamed reply text in the isolated desktop proof."""

from collections.abc import Callable
from typing import Protocol

from jeff.application.speech_fallback import (
    LocalEngineFailure,
    SpeechFallbackPolicy,
    SpeechRequestCancelled,
    SpeechRoute,
)

_MAX_REPLY_CHARS = 512
_MAX_PCM_BYTES = 2_000_000
_MAX_CHUNK_BYTES = 8192


class CloudSpeechUnavailable(OSError):
    """Cloud synthesis was refused or returned an invalid stream."""


class CloudTextSpeech(Protocol):
    """A cloud adapter receives reply text only, never capture audio."""

    def __call__(
        self,
        text: str,
        emit: Callable[[bytes], None],
        *,
        authorize_send: Callable[[], None],
    ) -> None:
        """Speak only reply text; recheck authorization before transport sends it."""
        ...


class ProofSpeechOutput:
    """Try local playback first; never splice cloud audio into a started local reply."""

    def __init__(
        self,
        policy: Callable[[], SpeechFallbackPolicy],
        local: Callable[[str, Callable[[bytes], None]], None],
        cloud: CloudTextSpeech | None = None,
        *,
        on_cloud_attempt: Callable[[], None] = lambda: None,
    ) -> None:
        self._policy, self._local, self._cloud = policy, local, cloud
        self._on_cloud_attempt = on_cloud_attempt

    def speak(
        self,
        text: str,
        emit: Callable[[bytes], None],
        *,
        scope_current: Callable[[], bool],
        cancelled: Callable[[], bool],
    ) -> None:
        if not 0 < len(text) <= _MAX_REPLY_CHARS or any(not ch.isprintable() for ch in text):
            raise CloudSpeechUnavailable("Invalid reply text")

        total = 0
        initially_allowed = self._policy().allows(SpeechRoute.SYNTHESIS)

        def require_current() -> None:
            if cancelled() or not scope_current():
                raise SpeechRequestCancelled("Speech output is no longer current")

        def authorize_cloud() -> None:
            require_current()
            if not initially_allowed or not self._policy().allows(SpeechRoute.SYNTHESIS):
                raise CloudSpeechUnavailable("Cloud playback is disabled")

        def emit_bounded(chunk: bytes) -> None:
            nonlocal total
            require_current()
            if not chunk or len(chunk) > _MAX_CHUNK_BYTES or len(chunk) + total > _MAX_PCM_BYTES:
                raise CloudSpeechUnavailable("Invalid speech output chunk")
            total += len(chunk)
            emit(chunk)

        def emit_cloud(chunk: bytes) -> None:
            authorize_cloud()
            emit_bounded(chunk)

        require_current()
        try:
            self._local(text, emit_bounded)
        except LocalEngineFailure:
            require_current()
            if (
                self._cloud is None
                or total
                or not initially_allowed
                or not self._policy().allows(SpeechRoute.SYNTHESIS)
            ):
                raise
            self._on_cloud_attempt()
            authorize_cloud()
            self._cloud(text, emit_cloud, authorize_send=authorize_cloud)
            authorize_cloud()
        require_current()
        if not total or total % 2:
            raise CloudSpeechUnavailable("Invalid speech output stream")
