"""Fresh execution exchange with optional expected-daemon admission before send."""

import time
from collections.abc import Callable
from uuid import UUID

from jeff.application.dispatch import FreshExecutionRequest, dispatch_failure
from jeff.application.execution import (
    FreshExecutionCall,
    FreshExecutionReply,
    fresh_execution_failure,
)
from jeff.application.execution.pytest_report import pytest_retry_token, pytest_run_token
from jeff.application.projects import Failure
from jeff.application.runtime import DEFAULT_RUNTIME_LIMITS, ControlFault, control_failure

from .. import runtime_ipc as ipc
from .connection import ControlConnection


def exchange_fresh(
    call: FreshExecutionCall,
    connect: Callable[[float], ControlConnection],
    exchange: Callable[
        [ControlConnection, FreshExecutionRequest, type[FreshExecutionReply]], FreshExecutionReply
    ],
    *,
    expected_instance_id: UUID | None = None,
) -> FreshExecutionReply:
    """Correlate the existing envelope and validate reply facts without replay."""
    deadline = time.monotonic() + DEFAULT_RUNTIME_LIMITS.request_seconds

    def refused(error: Failure, identity: UUID | None = None) -> FreshExecutionReply:
        return FreshExecutionReply(
            ok=False,
            request_id=call.request_id,
            operation=call.operation,
            identity=identity,
            error=error,
        )

    try:
        ipc.encode_message(
            FreshExecutionRequest(call=call, expected_instance_id=UUID(int=0)).model_dump(
                mode="json"
            ),
            DEFAULT_RUNTIME_LIMITS.request_bytes,
        )
    except ControlFault:
        return refused(fresh_execution_failure("execution_unconfirmed"))
    try:
        with connect(deadline) as connection:
            try:
                if (
                    expected_instance_id is not None
                    and connection.identity.instance_id != expected_instance_id
                ):
                    return refused(
                        control_failure("runtime_ownership_unconfirmed"),
                        connection.identity.instance_id,
                    )
                request = FreshExecutionRequest(
                    call=call,
                    expected_instance_id=connection.identity.instance_id,
                    remaining_ms=max(1, int(ipc._remaining(deadline) * 1000)),
                )
                reply = exchange(connection, request, FreshExecutionReply)
                _validate_reply(call, reply, connection.identity.instance_id)
                return reply
            except (OSError, ControlFault):
                return refused(
                    dispatch_failure("request_outcome_unknown"), connection.identity.instance_id
                )
    except ControlFault as error:
        return refused(control_failure(error.code))


def _validate_reply(call: FreshExecutionCall, reply: FreshExecutionReply, instance: UUID) -> None:
    if (
        reply.request_id != call.request_id
        or reply.identity != instance
        or reply.operation != call.operation
    ):
        raise ControlFault("runtime_ownership_unconfirmed")
    if reply.page is not None and not (
        reply.page.within(after=call.after, limit=call.limit)
        and reply.page.matches(call.claim_filter, call.kind_filter)
    ):
        raise ControlFault("runtime_ownership_unconfirmed")
    if (
        reply.log_page is not None
        and call.log_after is not None
        and (
            reply.log_page.offset < call.log_after
            or (reply.log_page.offset > call.log_after and not reply.log_page.dropped)
        )
    ):
        raise ControlFault("runtime_ownership_unconfirmed")
    if reply.watch is not None and (
        (call.operation == "watch.job" and reply.watch.watched_job_id != call.watch_target)
        or (call.operation == "watch.ack" and reply.watch.acknowledged_id != call.watch_target)
    ):
        raise ControlFault("runtime_ownership_unconfirmed")
    if reply.admission is not None and (
        reply.admission.approval_id != call.approval_id
        or reply.admission.manifest_digest != call.reviewed_manifest_digest
    ):
        raise ControlFault("runtime_ownership_unconfirmed")
    if reply.view is not None:
        _validate_view(call, reply)


def _validate_view(call: FreshExecutionCall, reply: FreshExecutionReply) -> None:
    view = reply.view
    assert view is not None
    if (call.approval_id is not None and view.approval_id != call.approval_id) or (
        call.operation in {"tests.results", "jobs.logs"} and view.job_id != call.job_id
    ):
        raise ControlFault("runtime_ownership_unconfirmed")
    if (
        call.reviewed_manifest_digest is not None
        and view.manifest_digest != call.reviewed_manifest_digest
    ):
        raise ControlFault("runtime_ownership_unconfirmed")
    if call.operation == "tests.retry-failed" and (
        call.job_id is None
        or view.job_id == call.job_id
        or pytest_run_token(view.manifest.argv) != pytest_retry_token(call.request_id, call.job_id)
    ):
        raise ControlFault("runtime_ownership_unconfirmed")
    if call.operation == "propose" and (
        view.manifest.profile.name != call.profile_name
        or view.manifest.argv != call.argv
        or tuple(item.path for item in view.manifest.inputs.files) != tuple(sorted(call.paths))
    ):
        raise ControlFault("runtime_ownership_unconfirmed")
