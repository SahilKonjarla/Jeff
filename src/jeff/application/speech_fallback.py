"""Provider-neutral speech fallback policy; no transport or credentials.

Only a classified local engine failure may fall back. Mode and consent govern
transcription and synthesis independently, regardless of provider choice.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum


class SpeechRoute(Enum):
    """Independent fallback routes with different input payloads."""

    TRANSCRIPTION = "transcription"
    SYNTHESIS = "synthesis"


class SpeechMode(Enum):
    """Only Standard can admit cloud speech, and only after explicit opt-in."""

    STANDARD = "standard"
    LOCAL_ONLY = "local_only"
    OFFLINE = "offline"


@dataclass(frozen=True)
class SpeechFallbackPolicy:
    """Immutable session snapshot; both cloud routes start disabled."""

    mode: SpeechMode = SpeechMode.STANDARD
    cloud_stt: bool = False
    cloud_tts: bool = False

    def allows(self, route: SpeechRoute) -> bool:
        if self.mode is not SpeechMode.STANDARD:
            return False
        return (route is SpeechRoute.TRANSCRIPTION and self.cloud_stt) or (
            route is SpeechRoute.SYNTHESIS and self.cloud_tts
        )


class LocalEngineFailure(OSError):
    """Adapter explicitly identified local engine failure or unavailability."""


class SpeechRequestCancelled(Exception):
    """The owning request was cancelled; never a reason to use cloud."""


class SpeechFallback:
    """Attempt local first; admit at most one configured cloud call per request.

    Only adapters that can distinguish eligible engine errors from input, policy,
    and cancellation failures may raise LocalEngineFailure. Cloud functions are
    separate to keep their payloads narrow. A future transport must also enforce
    the active mode and cancellation at send time, and cancel in-flight work;
    these synchronous admission checks cannot revoke data once transmitted.
    """

    def __init__(
        self,
        policy: Callable[[], SpeechFallbackPolicy],
        *,
        local_stt: Callable[[bytes, int], str],
        local_tts: Callable[[str], bytes],
        cloud_stt: Callable[[bytes, int], str] | None = None,
        cloud_tts: Callable[[str], bytes] | None = None,
        on_cloud_attempt: Callable[[SpeechRoute], None] = lambda _: None,
    ) -> None:
        self._policy = policy
        self._local_stt, self._local_tts = local_stt, local_tts
        self._cloud_stt, self._cloud_tts = cloud_stt, cloud_tts
        self._on_cloud_attempt = on_cloud_attempt

    def transcribe(
        self, pcm: bytes, sample_rate: int, *, cancelled: Callable[[], bool] = lambda: False
    ) -> str:
        cloud = self._cloud_stt
        return self._run(
            SpeechRoute.TRANSCRIPTION,
            lambda: self._local_stt(pcm, sample_rate),
            (lambda: cloud(pcm, sample_rate)) if cloud is not None else None,
            cancelled,
        )

    def synthesize(self, text: str, *, cancelled: Callable[[], bool] = lambda: False) -> bytes:
        cloud = self._cloud_tts
        return self._run(
            SpeechRoute.SYNTHESIS,
            lambda: self._local_tts(text),
            (lambda: cloud(text)) if cloud is not None else None,
            cancelled,
        )

    def _run[T](
        self,
        route: SpeechRoute,
        local: Callable[[], T],
        cloud: Callable[[], T] | None,
        cancelled: Callable[[], bool],
    ) -> T:
        self._check_cancelled(cancelled)
        initially_allowed = self._policy().allows(route)
        try:
            result = local()
        except LocalEngineFailure:
            self._check_cancelled(cancelled)
            if cloud is None or not initially_allowed or not self._policy().allows(route):
                raise
            # The UI notification carries only a route, never the payload or exception.
            self._on_cloud_attempt(route)
            self._check_cancelled(cancelled)
            if not self._policy().allows(route):
                raise
            result = cloud()
        self._check_cancelled(cancelled)
        return result

    @staticmethod
    def _check_cancelled(cancelled: Callable[[], bool]) -> None:
        if cancelled():
            raise SpeechRequestCancelled("Speech request canceled")
