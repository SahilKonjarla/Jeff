"""Compose local-first STT for Desktop Proof; tests inject the cloud transport.

Policy snapshots cross the UI/worker boundary. Any policy change invalidates
fallback for the original request, even if the operator immediately re-enables it.
"""

from collections.abc import Callable
from threading import Lock

from jeff.application.speech_fallback import (
    SpeechFallback,
    SpeechFallbackPolicy,
    SpeechMode,
)
from jeff.infrastructure.openai_transcription import OpenAITranscription, TranscriptionTransport
from jeff.interfaces.desktop.voice_pipeline import RecognitionRequest, VoiceScope


class ProofCloudSTT:
    """Share policy snapshots with the worker without consulting Qt from that worker."""

    def __init__(
        self,
        transport: TranscriptionTransport | None,
        recognize: Callable[[bytes, int], str],
        *,
        allowed_scope: Callable[[VoiceScope], bool] = lambda _: True,
    ) -> None:
        self._transport, self._recognize = transport, recognize
        self._allowed_scope = allowed_scope
        self._lock = Lock()
        self._policy = SpeechFallbackPolicy()

    @property
    def available(self) -> bool:
        return self._transport is not None

    def configure(self, mode: SpeechMode, *, opted_in: bool, playback: bool = False) -> None:
        policy = SpeechFallbackPolicy(
            mode, cloud_stt=opted_in and self.available, cloud_tts=playback
        )
        with self._lock:
            if self._policy != policy:
                self._policy = policy

    def policy(self) -> SpeechFallbackPolicy:
        with self._lock:
            return self._policy

    def recognize(self, request: RecognitionRequest, pcm: bytes, rate: int) -> str:
        if self._transport is None or not self._allowed_scope(request.scope):
            return self._recognize(pcm, rate)
        started_with = self.policy()
        cancelled = request.cancelled.is_set

        def request_policy() -> SpeechFallbackPolicy:
            current = self.policy()
            return (
                current if current is started_with else SpeechFallbackPolicy(SpeechMode.LOCAL_ONLY)
            )

        def cloud(audio: bytes, sample_rate: int) -> str:
            # The request token is invalidated when the owner cancels or leaves its scope.
            assert self._transport is not None
            adapter = OpenAITranscription(
                self._transport, request_policy, scope_current=lambda: not cancelled()
            )
            text = adapter.transcribe(audio, sample_rate, cancelled=cancelled)
            request.cloud_completed.set()
            return text

        fallback = SpeechFallback(
            request_policy,
            local_stt=self._recognize,
            local_tts=lambda _: b"",  # This composition exposes STT only.
            cloud_stt=cloud,
            on_cloud_attempt=lambda _: request.cloud_attempted.set(),
        )
        return fallback.transcribe(pcm, rate, cancelled=cancelled)
