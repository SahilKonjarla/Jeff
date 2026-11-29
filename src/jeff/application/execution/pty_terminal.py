"""Typed client port for one already-admitted interactive session."""

from dataclasses import dataclass
from typing import Literal, Protocol

from .pty_session import PtyRequest, PtySession


@dataclass(frozen=True)
class TerminalOutput:
    text: str


@dataclass(frozen=True)
class TerminalEnd:
    outcome: Literal["exited", "cancelled", "unknown"]
    exit_code: int | None = None


class TerminalAttachment(Protocol):
    """Authenticated daemon session only; no proposal, launch, or Docker access."""

    @property
    def session(self) -> PtySession: ...

    def receive(self, *, deadline_ms: int) -> TerminalOutput | TerminalEnd | None:
        """Return an output event, confirmed terminal facts, or no event by deadline."""
        ...

    def submit(self, request: PtyRequest, *, deadline_ms: int) -> Literal["accepted", "unknown"]:
        """One synchronous submission. Cancel is separate from the input frame lane."""
        ...
