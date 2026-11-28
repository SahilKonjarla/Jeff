"""Child descriptor mapping and failure order without fork, exec, or a real PTY."""

from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest

from jeff.application.execution.pty_session import FIXTURE_ARGV
from jeff.infrastructure.runtime_execution.pty_child import PtyChildSetupFault, enter_pty_child

from test_pty_session import _admit, _pending


@dataclass(frozen=True)
class Master:
    binding: tuple[UUID, UUID, UUID]


@dataclass(frozen=True)
class Pair:
    master: Master
    slave_fd: int


class ExecObserved(BaseException):
    """Synthetic exec never returns."""


@pytest.mark.parametrize(
    "fault", [None, "pending", "foreign", "stdio", "detach", "dup", "close", "policy", "exec", "return"]
)
def test_only_policy_confirmed_child_setup_reaches_fixed_fixture(fault: str | None) -> None:
    session = _pending() if fault == "pending" else _admit(_pending())
    binding = (
        session.owner_instance_id, session.job_id, uuid4() if fault == "foreign" else session.session_id
    )
    pair = Pair(Master(binding), 2 if fault == "stdio" else 9)
    calls: list[tuple[object, ...]] = []
    fds = {0: "guard in", 1: "guard out", 2: "guard control", 8: "master", 9: "slave", 15: "journal"}

    class Ops:
        def detach_session(self) -> None:
            calls.append(("detach",))
            if fault == "detach":
                raise OSError("synthetic failure")

        def duplicate_to_standard(self, slave: int, standard: int) -> None:
            calls.append(("dup", slave, standard))
            if fault == "dup" and standard == 1:
                raise OSError("synthetic failure")
            fds[standard] = fds[slave]

        def close_from(self, first: int) -> None:
            calls.append(("close", first))
            if fault == "close":
                raise OSError("synthetic failure")
            for fd in tuple(fds):
                if fd >= first:
                    del fds[fd]

        def enforce_policy(self, reviewed_backend_digest: str) -> None:
            calls.append(("policy", reviewed_backend_digest))
            assert fds == {0: "slave", 1: "slave", 2: "slave"}
            if fault == "policy":
                raise OSError("synthetic failure")

        def exec_fixture(self, argv: tuple[str, ...]) -> None:
            calls.append(("exec", argv))
            assert fds == {0: "slave", 1: "slave", 2: "slave"}
            if fault == "exec":
                raise OSError("synthetic failure")
            if fault != "return":
                raise ExecObserved

    expected = [
        ("detach",), ("dup", 9, 0), ("dup", 9, 1), ("dup", 9, 2), ("close", 3),
        ("policy", session.grant.pty_backend_digest), ("exec", FIXTURE_ARGV),
    ]
    failure_at = {"pending": 0, "foreign": 0, "stdio": 0, "detach": 1, "dup": 3, "close": 5, "policy": 6}
    with pytest.raises(ExecObserved if fault is None else PtyChildSetupFault):
        enter_pty_child(session, pair, Ops())
    assert calls == expected[:failure_at.get(fault, len(expected))]
