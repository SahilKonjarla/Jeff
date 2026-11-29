"""Prototype Python child setup order, not the shipped Linux child artifact."""

from typing import Never, Protocol
from uuid import UUID

from jeff.application.execution.pty_session import FIXTURE_ARGV, PtyGrant, PtySession


class PtyChildSetupFault(RuntimeError):
    """Fixed failure; the guest guard must terminate the child, not resume setup."""


class _MasterBinding(Protocol):
    @property
    def binding(self) -> tuple[UUID, UUID, UUID]:
        """Original live master binding captured by the guard before child setup."""
        ...


class ChildPty(Protocol):
    @property
    def master(self) -> _MasterBinding: ...

    @property
    def slave_fd(self) -> int: ...


class PtyChildOps(Protocol):
    """Trusted child-only operations, not daemon or terminal-client operations."""

    def detach_session(self) -> None:
        """Leave the inherited session without taking over a host terminal."""
        ...

    def duplicate_to_standard(self, slave: int, standard: int) -> None: ...

    def close_from(self, first: int) -> None:
        """Close all inherited descriptors at or above first, including the master."""
        ...

    def enforce_policy(self, reviewed_backend_digest: str) -> None:
        """Require the exact reviewed interactive filter and execution environment."""
        ...

    def exec_fixture(self, argv: tuple[str, ...]) -> None:
        """Exec using the already-reviewed environment. Success never returns."""
        ...


def enter_pty_child(session: PtySession, pty: ChildPty, ops: PtyChildOps) -> Never:
    """Call only in the child of an admitted interactive guard, using its live PTY.

    Session facts are not launch authority. This code does not fork, install a
    filter, or exec on its own; no concrete guest implementation is enabled.
    """
    try:
        session = PtySession.model_validate(session.model_dump())
        if session.stage != "active" or pty.master.binding != (
            session.owner_instance_id,
            session.job_id,
            session.session_id,
        ):
            raise PtyChildSetupFault("Child PTY does not match the live admission.")
        grant = session.grant
        if not isinstance(grant, PtyGrant):
            raise PtyChildSetupFault("Child PTY requires a container grant.")
        slave = pty.slave_fd
        if type(slave) is not int or slave < 3:
            raise PtyChildSetupFault("Child PTY slave overlaps a standard descriptor.")
    except (OSError, ValueError):
        raise PtyChildSetupFault("Child PTY evidence is unconfirmed.") from None
    try:
        ops.detach_session()
        for standard in (0, 1, 2):
            ops.duplicate_to_standard(slave, standard)
        ops.close_from(3)
        ops.enforce_policy(grant.pty_backend_digest)
        ops.exec_fixture(FIXTURE_ARGV)
    except (OSError, ValueError):
        raise PtyChildSetupFault("Child PTY setup or handoff failed.") from None
    raise PtyChildSetupFault("Fixed fixture handoff unexpectedly returned.")
