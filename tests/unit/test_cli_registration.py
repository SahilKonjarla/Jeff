"""CLI package extraction preserves lazy registration and operation bindings."""

import json
from pathlib import Path
from typing import Never
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from jeff.application.execution import (
    ExecutionCall,
    ExecutionReply,
    FreshExecutionCall,
    FreshExecutionReply,
    execution_failure,
    fresh_execution_failure,
)
from jeff.interfaces.cli import create_app

HELP_PATHS = [
    [],
    ["run"],
    ["doctor"],
    ["start"],
    ["stop"],
    ["init"],
    ["config"],
    ["status"],
    ["ask"],
    ["desktop"],
    ["history"],
    ["debug"],
    ["debug", "last"],
    ["approvals"],
    ["approvals", "list"],
    ["approvals", "show"],
    ["approvals", "approve"],
    ["approvals", "deny"],
    ["jobs"],
    ["jobs", "list"],
    ["jobs", "show"],
    ["execution"],
    ["execution", "cancel"],
    ["execution", "propose"],
    ["execution", "approve"],
    ["execution", "deny"],
    ["execution", "start"],
    ["execution", "show"],
    ["execution", "logs"],
]


def forbidden() -> Never:
    raise AssertionError("Help must not construct any client or select runtime state")


@pytest.mark.parametrize("path", HELP_PATHS)
def test_all_command_help_remains_lazy(path: list[str]) -> None:
    app = create_app(
        forbidden, forbidden, forbidden, forbidden, forbidden, forbidden, desktop=forbidden
    )
    result = CliRunner().invoke(app, [*path, "--help"])
    assert result.exit_code == 0, result.exception


def test_m07_job_id_and_pending_read_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    instance, project, job = uuid4(), uuid4(), uuid4()
    calls: list[FreshExecutionCall] = []

    class ProofClient:
        def fresh(self, call: FreshExecutionCall) -> FreshExecutionReply:
            calls.append(call)
            facts = dict(operation=call.operation, request_id=call.request_id, identity=instance)
            if call.operation == "jobs.list":
                return FreshExecutionReply.model_validate(
                    {
                        **facts,
                        "ok": True,
                        "page": {"project_id": project, "canonical_root": tmp_path},
                    }
                )
            if call.operation == "watch.pending":
                return FreshExecutionReply.model_validate(
                    {
                        **facts,
                        "ok": True,
                        "watch": {"project_id": project},
                    }
                )
            return FreshExecutionReply.model_validate(
                {
                    **facts,
                    "ok": False,
                    "error": fresh_execution_failure("execution_not_found"),
                }
            )

    app = create_app(forbidden, forbidden, fresh_execution=ProofClient)
    runner = CliRunner()
    for args, status in (
        (
            [
                "execution",
                "jobs",
                "list",
                "--kind",
                "pytest",
                "--state",
                "finished",
                "--limit",
                "10",
                "--json",
            ],
            0,
        ),
        (["tests", "results", str(job), "--json"], 1),
        (["watch", "pending", "--json"], 0),
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == status, result.exception
        assert json.loads(result.stdout)
    listing, result_call, inbox = calls
    assert (listing.operation, listing.kind_filter, listing.claim_filter, listing.limit) == (
        "jobs.list",
        "pytest",
        "finished",
        10,
    )
    assert result_call.operation == "tests.results" and result_call.job_id == job
    assert inbox.operation == "watch.pending" and inbox.watch_target is None
    assert all(call.directory == tmp_path for call in calls)


def test_desktop_invokes_only_the_desktop_factory() -> None:
    """Desktop command wiring must not eagerly construct unrelated CLI clients."""
    app = create_app(forbidden, forbidden, desktop=lambda: 17)
    result = CliRunner().invoke(app, ["desktop"])
    assert result.exit_code == 17


@pytest.mark.parametrize(
    ("group", "command", "expected"),
    [
        ("approvals", "list", "approval.list"),
        ("approvals", "show", "approval.show"),
        ("approvals", "approve", "approve"),
        ("approvals", "deny", "deny"),
        ("jobs", "list", "job.list"),
        ("jobs", "show", "job.show"),
    ],
)
def test_review_groups_keep_distinct_operation_bindings(
    group: str, command: str, expected: str
) -> None:
    calls: list[ExecutionCall] = []

    class Client:
        def review(self, call: ExecutionCall) -> ExecutionReply:
            calls.append(call)
            return ExecutionReply(
                request_id=call.request_id, result=execution_failure("execution_invalid")
            )

    app = create_app(forbidden, forbidden, execution=lambda: Client())
    object_id, request_id = uuid4(), uuid4()
    arguments = [group, command]
    if command != "list":
        arguments.append(str(object_id))
    if command in {"approve", "deny"}:
        arguments.extend(["--request-id", str(request_id)])
    result = CliRunner().invoke(app, [*arguments, "--json"])
    assert result.exit_code == 1, result.exception
    assert len(calls) == 1 and calls[0].operation == expected
    if command != "list":
        assert calls[0].object_id == object_id
    if command in {"approve", "deny"}:
        assert calls[0].request_id == request_id
    assert result.stderr == f"Request: {calls[0].request_id}\n"
    assert "execution_invalid" in result.stdout
