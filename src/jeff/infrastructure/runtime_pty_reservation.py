"""One bounded mailbox served by the dispatcher worker that opened a PTY."""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from jeff.application.execution.pty_terminal import TerminalAttachment

if TYPE_CHECKING:
    from jeff.infrastructure.runtime_ipc.pty_session import PtySessionReply, PtySessionRequest


class PtyLaunchRefused(Exception):
    """The worker positively established that no interactive launch was dispatched."""


class OwnedPtyLifetime(Protocol):
    @property
    def attachment(self) -> TerminalAttachment: ...

    def close(self, *, deadline: float) -> bool:
        """Handle owned termination, returning false if safe drainage cannot be confirmed."""
        ...


@dataclass(frozen=True)
class _Message:
    call: PtySessionRequest
    deadline: float
    reply: Future[PtySessionReply]


class PtyReservation:
    def __init__(self, open_session: Callable[[float], OwnedPtyLifetime], ready_by: float) -> None:
        self.open_session, self.ready_by = open_session, ready_by
        self.ready: Future[tuple[UUID, UUID, UUID]] = Future()
        self.ready.set_running_or_notify_cancel()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._mailbox: queue.Queue[_Message] = queue.Queue(1)
        self._scope: tuple[UUID, UUID, UUID] | None = None
        self._inflight = False
        self._sealed = False
        self._close_deadline: float | None = None

    def seal(self, deadline: float) -> None:
        with self._lock:
            self._sealed = True
            self._close_deadline = min(self._close_deadline or deadline, deadline)
        self._wake.set()

    async def exchange(self, call: PtySessionRequest, *, deadline: float) -> PtySessionReply:
        from jeff.infrastructure.runtime_ipc.pty_session import PtySessionReply

        result: Future[PtySessionReply] = Future()
        with self._lock:
            if (
                self._sealed
                or self._inflight
                or time.monotonic() >= deadline
                or self._scope != (call.expected_instance_id, call.job_id, call.session_id)
            ):
                return PtySessionReply(outcome="refused")
            self._mailbox.put_nowait(_Message(call, deadline, result))
            self._inflight = True
        self._wake.set()
        return await asyncio.wrap_future(result)

    def run(self) -> bool:
        """Occupy one existing worker until the exact session is closed or uncertain."""
        from jeff.infrastructure.runtime_ipc.pty_session import PtySessionReply, exchange_on_worker

        lifetime = None
        confirmed = False
        try:
            with self._lock:
                if self._sealed or time.monotonic() >= self.ready_by:
                    self.ready.set_exception(TimeoutError("PTY reservation expired before launch."))
                    return True
            lifetime = self.open_session(self.ready_by)
            attachment = lifetime.attachment
            facts = attachment.session
            if facts.stage != "active" or facts.admitted_at_ms is None:
                raise ValueError("PTY worker did not produce a ready session.")
            end = (facts.admitted_at_ms + facts.grant.lifetime_ms) / 1000
            scope = (facts.owner_instance_id, facts.job_id, facts.session_id)
            with self._lock:
                if self._sealed or time.monotonic() >= min(self.ready_by, end):
                    raise TimeoutError("PTY readiness unconfirmed.")
                self._scope = scope
            self.ready.set_result(scope)
            while time.monotonic() < end:
                self._wake.clear()
                with self._lock:
                    if self._sealed:
                        break
                    try:
                        message = self._mailbox.get_nowait()
                    except queue.Empty:
                        message = None
                if message is None:
                    self._wake.wait(min(0.05, max(0, end - time.monotonic())))
                    continue
                if not message.reply.set_running_or_notify_cancel():
                    with self._lock:
                        self._inflight = False
                    continue
                try:
                    reply = exchange_on_worker(
                        attachment, message.call, deadline=min(message.deadline, end)
                    )
                except Exception:
                    reply = PtySessionReply(outcome="unknown")
                # A lost reply can follow an applied action. Seal instead of accepting replay.
                terminal = reply.outcome in ("exited", "cancelled", "unknown")
                if terminal:
                    self.seal(time.monotonic() + 5)
                with self._lock:
                    self._inflight = False
                message.reply.set_result(reply)
                if terminal:
                    break
        except PtyLaunchRefused as error:
            if lifetime is not None:
                raise  # A live attachment may never be reported as not started.
            self.ready.set_exception(error)
            return True
        except Exception as error:
            if not self.ready.done():
                self.ready.set_exception(error)
        finally:
            self.seal(time.monotonic() + 5)
            with self._lock:
                cleanup_deadline = self._close_deadline
                try:
                    message = self._mailbox.get_nowait()
                except queue.Empty:
                    message = None
            if message is not None and message.reply.set_running_or_notify_cancel():
                message.reply.set_result(PtySessionReply(outcome="refused"))
            if lifetime is not None and cleanup_deadline is not None:
                try:
                    confirmed = lifetime.close(deadline=cleanup_deadline) is True
                except Exception:
                    pass
        return confirmed
