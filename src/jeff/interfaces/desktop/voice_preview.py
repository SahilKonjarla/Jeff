"""Ephemeral local-only recognition previews while an owned hold is active."""

from collections.abc import Callable
from concurrent.futures import Executor, Future
from dataclasses import dataclass

from .voice_pipeline import Playback, VoiceScope

PREVIEW_SECONDS = 4
_MAX_PREVIEWS = 3


@dataclass(frozen=True)
class VoiceLiveOptions:
    """Optional local preview and activation cue; neither grants capture."""

    preview: "VoicePreview | None" = None
    play_cue: Callable[[], Playback] | None = None


NO_LIVE_OPTIONS = VoiceLiveOptions()


class VoicePreview:
    """At most one local WAV request in flight. Preview text has no dispatcher path."""

    def __init__(
        self,
        worker: Executor,
        recognize: Callable[[bytes, int], str],
        cancel: Callable[[], None],
    ) -> None:
        self._worker, self._recognize, self._cancel = worker, recognize, cancel
        self._scope: VoiceScope | None = None
        self._future: Future[str] | None = None
        self._accept_future = False
        self._attempts = self._last_size = 0
        self.text = ""

    def poll(self, scope: VoiceScope, audio: tuple[int, bytes] | None) -> None:
        if scope != self._scope:
            self.clear()
            self._scope = scope
        if self._future is not None:
            if not self._future.done():
                return
            future, self._future = self._future, None
            if self._accept_future:
                try:
                    self.text = " ".join(future.result()[:256].split())
                except Exception:
                    self._attempts = _MAX_PREVIEWS
            self._accept_future = False
        if audio is None or self._attempts >= _MAX_PREVIEWS:
            return
        rate, pcm = audio
        if not 8_000 <= rate <= 192_000 or len(pcm) % 2:
            return
        pcm = pcm[: 2 * rate * PREVIEW_SECONDS]
        if len(pcm) - self._last_size < 2 * rate:
            return
        self._attempts += 1
        self._last_size = len(pcm)
        try:
            self._future = self._worker.submit(self._recognize, pcm, rate)
            self._accept_future = True
        except RuntimeError:
            self._attempts = _MAX_PREVIEWS

    def clear(self) -> None:
        self.text = ""
        self._scope = None
        self._attempts = self._last_size = 0
        if self._future is not None and self._accept_future:
            if self._future.cancel():
                self._future = None
            elif not self._future.done():
                self._cancel()
        self._accept_future = False
