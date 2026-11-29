"""Private interactive bootstrap framing; no Docker or launch wiring."""

import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from struct import Struct
from threading import get_ident
from typing import Protocol
from uuid import UUID

from jeff.application.execution.pty_frames import PtyFrameFault

from .pty_admission import (
    AuthenticatedPtyHandoff,
    PtyClaimHandoff,
    PtyHandoffIssuer,
    _authenticate,
)

_CHALLENGE = Struct("!4s32s")
_HANDOFF = Struct("!4s32s32s16s32s32s")
_CHALLENGE_MAGIC = b"JPQ1"
_HANDOFF_MAGIC = b"JPH1"


class PrivateBootstrapIO(Protocol):
    """One original, verified non-TTY attachment; never a terminal-client channel."""

    def read(self, limit: int, *, deadline_ms: int) -> bytes: ...

    def write(self, data: bytes, *, deadline_ms: int) -> int: ...


@dataclass(frozen=True)
class ReceivedPtyBootstrap:
    key: bytes = field(repr=False)
    handoff: AuthenticatedPtyHandoff


class _Exchange:
    def __init__(self, io: PrivateBootstrapIO, clock_ms: Callable[[], int]) -> None:
        self._io, self._clock = io, clock_ms
        self._worker = get_ident()
        self._used = False
        self._last = -1

    def _begin(self, deadline_ms: int) -> None:
        if get_ident() != self._worker or self._used:
            raise PtyFrameFault("Private bootstrap exchange is not available; do not replay.")
        self._used = True
        self._budget(deadline_ms)

    def _budget(self, deadline_ms: int) -> None:
        now = self._clock()
        if (
            type(now) is not int
            or type(deadline_ms) is not int
            or not max(0, self._last) <= now < deadline_ms
        ):
            raise PtyFrameFault("Private bootstrap deadline elapsed or clock is unconfirmed.")
        self._last = now

    def _read(self, size: int, deadline_ms: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            self._budget(deadline_ms)
            remaining = size - len(data)
            try:
                chunk = self._io.read(remaining, deadline_ms=deadline_ms)
            except OSError:
                raise PtyFrameFault("Private bootstrap read is unconfirmed.") from None
            self._budget(deadline_ms)
            if type(chunk) is not bytes or not 0 < len(chunk) <= remaining:
                raise PtyFrameFault("Private bootstrap frame was truncated or overlong.")
            data.extend(chunk)
        return bytes(data)

    def _write(self, data: bytes, deadline_ms: int) -> None:
        self._budget(deadline_ms)
        try:
            count = self._io.write(data, deadline_ms=deadline_ms)
        except OSError:
            raise PtyFrameFault("Private bootstrap write is unconfirmed.") from None
        self._budget(deadline_ms)
        if type(count) is not int or count != len(data):
            raise PtyFrameFault("Private bootstrap write is unconfirmed.")

    @staticmethod
    def _nonce(random_bytes: Callable[[int], bytes]) -> bytes:
        value = random_bytes(32)
        if type(value) is not bytes or len(value) != 32 or not any(value):
            raise PtyFrameFault("Private bootstrap randomness is unavailable.")
        return value


class ControllerPtyBootstrap(_Exchange):
    """Deliver the key once, after the owning controller has verified its attachment."""

    def send(
        self,
        issuer: PtyHandoffIssuer,
        *,
        deadline_ms: int,
        random_bytes: Callable[[int], bytes] = secrets.token_bytes,
    ) -> None:
        self._begin(deadline_ms)
        magic, challenge = _CHALLENGE.unpack(self._read(_CHALLENGE.size, deadline_ms))
        if magic != _CHALLENGE_MAGIC or not any(challenge):
            raise PtyFrameFault("Invalid interactive guard challenge.")
        key = self._nonce(random_bytes)
        message = issuer.issue(challenge.hex(), key=key)
        payload = message.payload
        self._write(
            _HANDOFF.pack(
                _HANDOFF_MAGIC,
                key,
                bytes.fromhex(payload.approval_digest),
                payload.claim_id.bytes,
                challenge,
                bytes.fromhex(message.authenticator),
            ),
            deadline_ms,
        )


class GuestPtyBootstrap(_Exchange):
    """Consume exactly one bounded handoff before any input frames are read."""

    def receive(
        self, *, deadline_ms: int, random_bytes: Callable[[int], bytes] = secrets.token_bytes
    ) -> ReceivedPtyBootstrap:
        self._begin(deadline_ms)
        challenge = self._nonce(random_bytes)
        self._write(_CHALLENGE.pack(_CHALLENGE_MAGIC, challenge), deadline_ms)
        magic, key, review, claim, echoed, tag = _HANDOFF.unpack(
            self._read(_HANDOFF.size, deadline_ms)
        )
        if magic != _HANDOFF_MAGIC or not any(key) or not hmac.compare_digest(echoed, challenge):
            raise PtyFrameFault("Private bootstrap challenge or header did not match.")
        payload = PtyClaimHandoff(
            kind="interactive_claim_v1",
            approval_digest=review.hex(),
            claim_id=UUID(bytes=claim),
            guest_challenge=echoed.hex(),
        )
        authenticator = tag.hex()
        if not hmac.compare_digest(authenticator, _authenticate(payload, key)):
            raise PtyFrameFault("Invalid private bootstrap authenticator.")
        return ReceivedPtyBootstrap(
            key, AuthenticatedPtyHandoff(payload=payload, authenticator=authenticator)
        )
