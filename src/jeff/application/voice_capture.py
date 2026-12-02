"""Hold-to-talk lifecycle, independent of Qt and native input/audio APIs.

Timeouts close the stream but do not clear the held-key latch. Only release
followed by a fresh press can acquire another stream.
"""

from collections.abc import Callable
from enum import Enum
from time import monotonic
from typing import Protocol

NO_SPEECH_SECONDS = 5.0
MAX_HOLD_SECONDS = 30.0


class CaptureStream(Protocol):
    """One owned input stream with synchronous closure confirmation."""

    def close(self) -> None:
        """Return only when capture has stopped, or raise if closure is unconfirmed."""
        ...


class CaptureStartUnconfirmed(Exception):
    """A failed start left an owned stream whose closure could not be confirmed."""

    def __init__(self, stream: CaptureStream) -> None:
        super().__init__("Capture startup cleanup unconfirmed")
        self.stream = stream


class CaptureEvent(Enum):
    """Lifecycle signal; only RELEASED permits the normal audio handoff."""

    OPENED = "opened"
    RELEASED = "released"
    NO_SPEECH = "no_speech"
    HOLD_LIMIT = "hold_limit"
    OWNERSHIP_LOST = "ownership_lost"
    SHUTDOWN = "shutdown"
    OPEN_FAILED = "open_failed"
    CLOSE_UNCONFIRMED = "close_unconfirmed"


class HoldToTalk:
    """Own one stream on a serialized event loop; no audio is retained here.

    The adapter supplies trusted key edges, ticks at the next deadline, and reports
    ownership changes. Pass the supplied capture ID back with speech callbacks so
    an old callback cannot affect a new hold. An open that raises must roll back
    any partial acquisition or raise CaptureStartUnconfirmed with the owned
    handle; neither open nor close may reenter the controller.
    """

    def __init__(
        self,
        open_stream: Callable[[int], CaptureStream],
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._open_stream = open_stream
        self._clock = clock
        self._stream: CaptureStream | None = None
        self._generation = 0
        self._pressed_at = 0.0
        self._speech_seen = False
        self._held = False
        self._owned = True
        self._stopped = False
        self._close_unconfirmed = False

    @property
    def capture_may_be_open(self) -> bool:
        """True until the stream confirms closure, including on a close failure."""
        return self._stream is not None

    @property
    def deadline(self) -> float | None:
        """Next absolute monotonic deadline, or None when no timer is needed."""
        if self._stream is None or self._close_unconfirmed:
            return None
        return self._pressed_at + (MAX_HOLD_SECONDS if self._speech_seen else NO_SPEECH_SECONDS)

    def press(self, *, repeated: bool = False) -> CaptureEvent | None:
        expired = self.tick()
        if repeated or self._held or self._stopped or self._close_unconfirmed:
            return expired
        self._held = True
        if not self._owned:
            return expired
        self._pressed_at = self._clock()
        self._speech_seen = False
        self._generation += 1
        try:
            self._stream = self._open_stream(self._generation)
        except CaptureStartUnconfirmed as error:
            self._stream = error.stream
            self._close_unconfirmed = True
            return CaptureEvent.CLOSE_UNCONFIRMED
        except Exception:
            return CaptureEvent.OPEN_FAILED
        return self.tick() or CaptureEvent.OPENED

    def release(self) -> CaptureEvent | None:
        """Close synchronously; only RELEASED represents a normal handoff."""
        self._held = False
        expired = self.tick()
        if expired is not None or self._close_unconfirmed:
            return expired
        return self._close(CaptureEvent.RELEASED)

    def speech_detected(self, capture_id: int) -> CaptureEvent | None:
        expired = self.tick()
        if self.deadline is not None and capture_id == self._generation:
            self._speech_seen = True
        return expired

    def tick(self) -> CaptureEvent | None:
        deadline = self.deadline
        if deadline is None or self._clock() < deadline:
            return None
        return self._close(CaptureEvent.HOLD_LIMIT if self._speech_seen else CaptureEvent.NO_SPEECH)

    def ownership_lost(self) -> CaptureEvent | None:
        self._owned = False
        if self._close_unconfirmed:
            return None
        return self._close(CaptureEvent.OWNERSHIP_LOST)

    def ownership_restored(self) -> None:
        """Restore ownership without clearing a held-key latch or starting capture."""
        self._owned = True

    def shutdown(self) -> CaptureEvent | None:
        self._stopped = True
        return self._close(CaptureEvent.SHUTDOWN)

    def _close(self, reason: CaptureEvent) -> CaptureEvent | None:
        if self._stream is None:
            return None
        try:
            self._stream.close()
        except Exception:
            self._close_unconfirmed = True
            # Keep the handle so explicit shutdown can attempt teardown again.
            return CaptureEvent.CLOSE_UNCONFIRMED
        self._stream = None
        self._close_unconfirmed = False
        return reason
