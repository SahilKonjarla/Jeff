"""Typed terminal review, start, and attachment messages for authenticated IPC.

Review and start are separate exchanges. Attachment traffic goes only to the
original daemon, job, and session; it cannot start or recover a terminal.
"""

import time
from collections.abc import Callable
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from jeff.infrastructure.runtime_execution.pty_launch import PtyLaunchCall

from pydantic import Field, StrictInt, field_validator, model_validator

from jeff.application.execution._model import _Model
from jeff.application.execution.native_pty import NativePtyLaunchCall
from jeff.application.execution.pty_authority import PtyAuthorityOperation, PtyAuthorityRecord
from jeff.application.execution.pty_session import PtyRequest, PtySession
from jeff.application.execution.pty_terminal import TerminalAttachment, TerminalEnd, TerminalOutput
from jeff.application.runtime import ControlFault

from .connection import ControlConnection


class PtyReviewRequest(_Model):
    kind: Literal["pty_review_v1"] = "pty_review_v1"
    expected_instance_id: UUID
    call: PtyAuthorityOperation

    @model_validator(mode="after")
    def review_only(self) -> Self:
        if (
            self.call.operation == "claim"
            or self.call.owner_instance_id != self.expected_instance_id
        ):
            raise ValueError("Only scoped review operations are available.")
        return self


class PtyReviewReply(_Model):
    kind: Literal["pty_review_reply_v1"] = "pty_review_reply_v1"
    instance_id: UUID
    request_id: UUID
    outcome: Literal["recorded", "refused", "unknown"]
    record: PtyAuthorityRecord | None = None

    @model_validator(mode="after")
    def shape(self) -> Self:
        if (self.record is not None) != (self.outcome == "recorded"):
            raise ValueError("Only a confirmed review may return a record.")
        return self


class PtyStartRequest(_Model):
    kind: Literal["pty_start_v1"] = "pty_start_v1"
    expected_instance_id: UUID
    remaining_ms: Annotated[StrictInt, Field(ge=1, le=15000)]
    call: PtyLaunchCall | NativePtyLaunchCall


class PtyStartReply(_Model):
    kind: Literal["pty_start_reply_v1"] = "pty_start_reply_v1"
    outcome: Literal["ready", "refused", "unknown"]
    instance_id: UUID
    request_id: UUID
    job_id: UUID | None = None
    session_id: UUID | None = None

    @model_validator(mode="after")
    def shape(self) -> Self:
        if any(
            (value is not None) != (self.outcome == "ready")
            for value in (self.job_id, self.session_id)
        ):
            raise ValueError("Only ready launches return attachment identity.")
        return self


def exchange_reviewed_pty[Reply: PtyReviewReply | PtyStartReply](
    connect: Callable[[float], ControlConnection],
    exchange: Callable[[ControlConnection, PtyReviewRequest | PtyStartRequest, type[Reply]], Reply],
    request: PtyReviewRequest | PtyStartRequest,
    model: type[Reply],
    deadline: float,
) -> Reply:
    """Send a single review or start and verify its instance and request binding."""
    with connect(deadline) as connection:
        if connection.identity.instance_id != request.expected_instance_id:
            raise ControlFault("runtime_ownership_unconfirmed")
        reply = exchange(connection, request, model)
        if (reply.instance_id, reply.request_id) != (
            request.expected_instance_id,
            request.call.request_id,
        ):
            raise ControlFault("runtime_protocol_error")
        return reply


class PtySessionRequest(_Model):
    kind: Literal["pty_session_v1"] = "pty_session_v1"
    operation: Literal["describe", "receive", "submit"]
    expected_instance_id: UUID
    job_id: UUID
    session_id: UUID
    remaining_ms: Annotated[StrictInt, Field(ge=1, le=5000)]
    request: PtyRequest | None = None

    @field_validator("request", mode="before")
    @classmethod
    def decode_wire_input(cls, value: object) -> object:
        # Native RPC rejects ambiguous JSON before calling model_validate on a dict.
        # Only this boundary converts JSON text to the strict internal bytes type.
        if isinstance(value, dict):
            action = value.get("action")
            if isinstance(action, dict) and action.get("kind") == "input":
                text = action.get("data")
                if not isinstance(text, str) or not 1 <= len(text) <= 128 or not text.isascii():
                    raise ValueError("Invalid PTY wire input.")
                return value | {"action": action | {"data": text.encode("ascii")}}
        return value

    @model_validator(mode="after")
    def bound(self) -> Self:
        if (self.operation == "submit") != (self.request is not None) or (
            self.request is not None and self.request.session_id != self.session_id
        ):
            raise ValueError("PTY operation does not match the selected session.")
        return self


class PtySessionReply(_Model):
    kind: Literal["pty_session_reply_v1"] = "pty_session_reply_v1"
    outcome: Literal[
        "refused", "unknown", "idle", "attached", "accepted", "output", "exited", "cancelled"
    ]
    session: PtySession | None = None
    text: str | None = Field(default=None, min_length=1, max_length=1024, pattern=r"^[ -~\n]+$")
    exit_code: StrictInt | None = Field(default=None, ge=0, le=255)

    @model_validator(mode="after")
    def shape(self) -> Self:
        if any(
            (value is not None) != (self.outcome == kind)
            for kind, value in (
                ("attached", self.session),
                ("output", self.text),
                ("exited", self.exit_code),
            )
        ):
            raise ValueError("Invalid PTY reply facts.")
        return self


class PtySessionRpc(Protocol):
    async def exchange(self, call: PtySessionRequest, *, deadline: float) -> PtySessionReply:
        """Serialize on the original worker and refuse any unregistered session or job."""
        ...


class TerminalExchange(Protocol):
    def __call__(self, request: PtySessionRequest, *, deadline: float) -> PtySessionReply: ...


class RpcTerminalAttachment:
    """Client-side terminal port; does not launch, reconstruct or retry a session."""

    def __init__(
        self,
        exchange: TerminalExchange,
        instance: UUID,
        job: UUID,
        session: UUID,
        *,
        deadline_ms: int,
    ) -> None:
        self._exchange = exchange
        self._scope = (instance, job, session)
        self._sealed = False
        reply = self._call("describe", deadline_ms=deadline_ms)
        facts = reply.session
        if (
            reply.outcome != "attached"
            or facts is None
            or facts.stage != "active"
            or (facts.owner_instance_id, facts.job_id, facts.session_id) != self._scope
        ):
            raise ValueError("The requested PTY session is not available.")
        self._session = facts

    @property
    def session(self) -> PtySession:
        return self._session

    def _call(
        self,
        operation: Literal["describe", "receive", "submit"],
        *,
        deadline_ms: int,
        request: PtyRequest | None = None,
    ) -> PtySessionReply:
        instance, job, session = self._scope
        left = deadline_ms - time.monotonic_ns() // 1_000_000
        if left < 1:
            raise TimeoutError
        return self._exchange(
            PtySessionRequest(
                operation=operation,
                expected_instance_id=instance,
                job_id=job,
                session_id=session,
                remaining_ms=min(left, 5000),
                request=request,
            ),
            deadline=deadline_ms / 1000,
        )

    def submit(self, request: PtyRequest, *, deadline_ms: int) -> Literal["accepted", "unknown"]:
        if not self._sealed:
            try:
                if (
                    self._call("submit", deadline_ms=deadline_ms, request=request).outcome
                    == "accepted"
                ):
                    return "accepted"
            except Exception:
                pass
        self._sealed = True
        return "unknown"

    def receive(self, *, deadline_ms: int) -> TerminalOutput | TerminalEnd | None:
        if not self._sealed:
            try:
                reply = self._call("receive", deadline_ms=deadline_ms)
                if reply.outcome == "idle":
                    return None
                if reply.outcome == "output" and reply.text is not None:
                    return TerminalOutput(reply.text)
                if reply.outcome in ("exited", "cancelled"):
                    self._sealed = True
                    return TerminalEnd(reply.outcome, reply.exit_code)
            except Exception:
                pass
        self._sealed = True
        return TerminalEnd("unknown")


def exchange_on_worker(
    attachment: TerminalAttachment,
    call: PtySessionRequest,
    *,
    deadline: float,
) -> PtySessionReply:
    """Call only on the worker that owns the live attachment."""
    facts = attachment.session
    if (call.expected_instance_id, call.job_id, call.session_id) != (
        facts.owner_instance_id,
        facts.job_id,
        facts.session_id,
    ) or time.monotonic() >= deadline:
        return PtySessionReply(outcome="refused")
    if call.operation == "describe":
        return (
            PtySessionReply(outcome="attached", session=facts)
            if facts.stage == "active"
            else PtySessionReply(outcome="refused")
        )
    end_ms = int(deadline * 1000)
    if call.operation == "submit":
        assert call.request is not None
        return PtySessionReply(outcome=attachment.submit(call.request, deadline_ms=end_ms))
    event = attachment.receive(deadline_ms=end_ms)
    if isinstance(event, TerminalOutput):
        return PtySessionReply(outcome="output", text=event.text)
    if isinstance(event, TerminalEnd):
        return PtySessionReply(outcome=event.outcome, exit_code=event.exit_code)
    return PtySessionReply(outcome="idle")
