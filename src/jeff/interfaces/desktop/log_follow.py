"""Follow one project's sanitized daemon log pages without mutating the job."""

from dataclasses import dataclass
from uuid import UUID, uuid4

from jeff.application.execution import (
    FreshExecutionCall,
    FreshExecutionClient,
    FreshExecutionReply,
    FreshExecutionView,
)
from jeff.application.execution.log_tail import LOG_TAIL_BYTES
from jeff.application.runtime import ControlFault


@dataclass
class LogFollow:
    """Keep a bounded presentation tail and one cursor for a single daemon lifetime."""

    target: FreshExecutionView
    daemon_id: UUID | None = None
    cursor: int | None = None
    text: str = ""
    dropped: bool = False
    clipped: bool = False
    finished: bool = False
    status: str = "Waiting for log output…"

    def request(self) -> FreshExecutionCall:
        return FreshExecutionCall(
            operation="jobs.logs",
            request_id=uuid4(),
            directory=self.target.canonical_root,
            job_id=self.target.job_id,
            log_after=self.cursor,
        )

    def stop(self, message: str) -> None:
        self.finished = True
        self.status = message

    def apply(self, call: FreshExecutionCall, reply: FreshExecutionReply | None) -> None:
        if reply is None:
            self.stop("Log connection unavailable. Reopen to inspect retained output.")
            return
        if self.daemon_id is not None and reply.identity not in {None, self.daemon_id}:
            self.stop("Daemon changed; output may have a gap. Reopen to inspect retained output.")
            return
        if not reply.ok or reply.identity is None:
            self.stop("Log connection unavailable or refused. Reopen to inspect retained output.")
            return
        view, page = reply.view, reply.log_page
        if (
            reply.operation != "jobs.logs"
            or reply.request_id != call.request_id
            or view is None
            or view.job_id != self.target.job_id
            or view.project_id != self.target.project_id
            or view.canonical_root != self.target.canonical_root
            or view.approval_id != self.target.approval_id
            or view.manifest_digest != self.target.manifest_digest
            or page is None
            or (self.cursor is not None and page.offset < self.cursor)
        ):
            self.stop("Log reply could not be confirmed. Reopen to inspect retained output.")
            return
        # Advance by daemon offsets, not by the local text length after clipping.
        self.daemon_id = reply.identity
        self.dropped |= page.dropped or page.offset > (self.cursor or 0)
        self.cursor = page.next_offset
        combined = self.text + "".join(chunk.text for chunk in page.chunks)
        self.clipped |= len(combined) > LOG_TAIL_BYTES
        self.text = combined[-LOG_TAIL_BYTES:]
        if page.closed:
            self.stop("Log stream closed. See job status for the execution outcome.")
        else:
            self.status = "Following logs…"


def read_log_page(
    client: FreshExecutionClient, call: FreshExecutionCall
) -> FreshExecutionReply | None:
    try:
        return client.fresh(call)
    except (ControlFault, OSError):
        return None
