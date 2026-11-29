"""Bounded post-admission interactive parent loop; transport and launch stay separate."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from jeff.application.execution.pty_session import PtyRequest
from jeff.infrastructure.runtime_output import _sensitive

from .pty_bridge import GuestPtyBridge

_OUTPUT_LIMIT = 16384
_OUTPUT_CHUNK = 1024
_OUTPUT_LINE = 256


@dataclass(frozen=True)
class InputFrame:
    frame: bytes


@dataclass(frozen=True)
class MasterOutput:
    data: bytes


@dataclass(frozen=True)
class OwnedCancel:
    request: PtyRequest


@dataclass(frozen=True)
class ChildEnd:
    outcome: Literal["exited", "cancelled", "unknown"]
    exit_code: int | None = None


@dataclass(frozen=True)
class ParentResult:
    outcome: Literal["exited", "cancelled", "unknown"]
    exit_code: int | None = None
    stop_requested: bool = False


class ParentIO(Protocol):
    """Only the original worker may produce these events or request owned stop."""

    def next_event(
        self, *, deadline_ms: int
    ) -> InputFrame | MasterOutput | OwnedCancel | ChildEnd | None:
        """Return one complete event or raise/return None at the absolute deadline."""
        ...

    def publish_output(self, text: str, *, deadline_ms: int) -> None:
        """One bounded sanitized output delivery; never carry lifecycle frames."""
        ...

    def request_owned_stop(self) -> None:
        """Record/dispatch one bounded stop request; not evidence of termination."""
        ...


def run_pty_parent(
    bridge: GuestPtyBridge, io: ParentIO, *, clock_ms: Callable[[], int]
) -> ParentResult:
    """Pump one live session without exposing raw controls or synthesizing child exit."""
    bridge._require_worker()
    initial = bridge.session
    anchor = initial.admitted_at_ms
    observed = initial.observed_at_ms
    if initial.stage != "active" or anchor is None or observed is None:
        raise ValueError("PTY parent requires an admitted session.")
    last: int = observed
    deadline = anchor + initial.grant.lifetime_ms
    line = bytearray()
    total = 0
    stop_requested = False

    def stop_once() -> None:
        nonlocal stop_requested
        if not stop_requested:
            stop_requested = True  # Even a lost acknowledgement does not permit another request.
            io.request_owned_stop()

    def unknown() -> ParentResult:
        bridge.seal_unknown()
        try:
            stop_once()
        except Exception:
            pass
        return ParentResult("unknown", stop_requested=stop_requested)

    def sample() -> int:
        nonlocal last
        now = clock_ms()
        if type(now) is not int or now < last:
            raise ValueError("PTY parent clock is unconfirmed.")
        last = now
        return now

    # Nonempty output or valid frames consume finite budgets. The independent
    # event cap also bounds a controller stalled on a bad/inert implementation.
    event_limit = _OUTPUT_LIMIT + initial.grant.input_budget + initial.grant.resize_budget + 2
    try:
        for _ in range(event_limit):
            if sample() >= deadline:
                return unknown()
            event = io.next_event(deadline_ms=deadline)
            if sample() >= deadline or event is None:
                return unknown()
            if isinstance(event, InputFrame):
                if bridge.dispatch(event.frame) != "accepted":
                    return unknown()
            elif isinstance(event, MasterOutput):
                chunk = event.data
                if not isinstance(chunk, bytes) or not 0 < len(chunk) <= _OUTPUT_CHUNK:
                    return unknown()
                total += len(chunk)
                if total > _OUTPUT_LIMIT:
                    return unknown()
                public: list[str] = []
                for byte in chunk:
                    if byte == 10:
                        if _sensitive(line):
                            return unknown()
                        public.append(line.decode("ascii") + "\n")
                        line.clear()
                    elif 32 <= byte <= 126 and len(line) < _OUTPUT_LINE:
                        line.append(byte)
                    else:
                        return unknown()
                if public:
                    if sample() >= deadline:
                        return unknown()
                    io.publish_output("".join(public), deadline_ms=deadline)
            elif isinstance(event, OwnedCancel):
                bridge.begin_cancel(event.request)
                stop_once()
            elif isinstance(event, ChildEnd):
                if event.outcome == "unknown" or line:
                    return unknown()
                bridge.finish(event.outcome, exit_code=event.exit_code)
                return ParentResult(event.outcome, event.exit_code, stop_requested)
            else:
                return unknown()
    except Exception:
        return unknown()
    return unknown()
