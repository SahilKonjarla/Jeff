"""Exact PTY stop ordering with a fake transport and journal; no Docker calls."""

from typing import cast

import pytest

from jeff.application.execution import DockerLifecycleBackend
from jeff.infrastructure.runtime_execution.cleanup import _stop_remove_exact_pty
from jeff.infrastructure.runtime_execution.policy import inspect_exact_owned


@pytest.mark.parametrize(
    ("fault", "tail"),
    [
        (None, ["remove", "engine", "absent", "engine", "confirmed"]),
        ("foreign", []),
        ("journal_ack", []),
        ("stop_ack", ["stop"]),
        ("remove_ack", ["remove"]),
        ("not_absent", ["remove", "engine", "absent"]),
        ("finish_ack", ["remove", "engine", "absent", "engine", "confirmed"]),
    ],
)
def test_stop_and_remove_original_only_after_durable_intent(
    fault: str | None,
    tail: list[str],
) -> None:
    endpoint, cid, created = "unix:///fixture/docker.sock", "a" * 64, "synthetic-birth"
    labels = {"jeff.job": "fixture-job"}
    calls = []
    running = True

    def check_engine() -> None:
        calls.append("engine")

    def inspect() -> dict[str, object]:
        calls.append("inspect")
        return {
            "Id": cid,
            "Created": "foreign-birth" if fault == "foreign" else created,
            "Config": {"Labels": labels},
            "State": {"Running": running, "Status": "running" if running else "exited"},
        }

    def inspect_owned() -> dict[str, object]:
        return inspect_exact_owned(cid, created, labels, check_engine=check_engine, inspect=inspect)

    def journal_intent() -> None:
        calls.append("intent")
        if fault == "journal_ack":
            raise OSError("synthetic lost commit acknowledgement")

    def journal_confirmation() -> None:
        calls.append("confirmed")
        if fault == "finish_ack":
            raise OSError("synthetic lost terminal acknowledgement")

    class Backend:
        def stop(self, target: str, identifier: str, *, deadline: float) -> None:
            nonlocal running
            assert (target, identifier, deadline) == (endpoint, cid, 10)
            calls.append("stop")
            running = False
            if fault == "stop_ack":
                raise OSError("synthetic lost stop acknowledgement")

        def remove(self, target: str, identifier: str, *, deadline: float) -> None:
            assert (target, identifier, deadline) == (endpoint, cid, 10) and not running
            calls.append("remove")
            if fault == "remove_ack":
                raise OSError("synthetic lost remove acknowledgement")

        def absent(self, target: str, identifier: str, *, deadline: float) -> bool:
            assert (target, identifier, deadline) == (endpoint, cid, 10)
            calls.append("absent")
            return fault != "not_absent"

    confirmed = _stop_remove_exact_pty(
        cast(DockerLifecycleBackend, Backend()),
        endpoint=endpoint,
        container_id=cid,
        deadline=10,
        inspect_owned=inspect_owned,
        check_engine=check_engine,
        record_stop_intent=journal_intent,
        record_cancelled=journal_confirmation,
    )
    assert confirmed is (fault is None)
    checked = ["engine", "inspect", "engine"]
    if fault == "foreign":
        assert calls == checked
    elif fault == "journal_ack":
        assert calls == checked + ["intent"]
    elif fault == "stop_ack":
        assert calls == checked + ["intent"] + checked + tail
    else:
        assert calls == checked + ["intent"] + checked + ["stop"] + checked + tail
