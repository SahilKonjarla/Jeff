"""Desktop log pages remain scoped, bounded, and read-only."""

from pathlib import Path
from uuid import UUID, uuid4

import pytest

from jeff.application.execution import (
    ExecutionManifest,
    ExecutionProfile,
    FreshExecutionCall,
    FreshExecutionReply,
    FreshExecutionView,
    PreparedInputs,
)
from jeff.application.execution.log_tail import LOG_TAIL_BYTES, LiveLogChunk, LiveLogPage
from jeff.domain.execution import AuthorityState
from jeff.interfaces.desktop.log_follow import LogFollow


@pytest.fixture
def follow(tmp_path: Path) -> LogFollow:
    manifest = ExecutionManifest(
        profile=ExecutionProfile(
            name="pytest",
            project_id=uuid4(),
            canonical_root=tmp_path,
            environment="development",
            engine_id="fixture",
            endpoint="unix:///private/tmp/fixture.sock",
            image_id="sha256:" + "a" * 64,
            platform="linux/arm64",
            toolchain="pytest",
            executable="/usr/local/bin/python",
        ),
        argv=("/usr/local/bin/python",),
        inputs=PreparedInputs(),
    )
    return LogFollow(
        FreshExecutionView(
            proposal_id=uuid4(),
            approval_id=uuid4(),
            job_id=uuid4(),
            project_id=manifest.profile.project_id,
            canonical_root=tmp_path,
            manifest=manifest,
            manifest_digest=manifest.fingerprint,
            state=AuthorityState.CONSUMED,
            claim_state="claimed",
            created_at_ms=1,
            expires_at_ms=2,
        )
    )


def page_reply(
    follow: LogFollow,
    call: FreshExecutionCall,
    *,
    daemon: UUID,
    offset: int,
    text: str,
    closed: bool = False,
    dropped: bool = False,
) -> FreshExecutionReply:
    return FreshExecutionReply(
        request_id=call.request_id,
        operation="jobs.logs",
        identity=daemon,
        ok=True,
        view=follow.target,
        completion_state="claim_only",
        log_page=LiveLogPage(
            offset=offset,
            next_offset=offset + len(text),
            dropped=dropped,
            closed=closed,
            chunks=(LiveLogChunk(stream="stdout", text=text),) if text else (),
        ),
    )


def test_log_reads_advance_cursor_show_gaps_and_bound_viewer(follow: LogFollow) -> None:
    daemon = uuid4()
    first = follow.request()
    assert first.operation == "jobs.logs" and first.log_after is None
    assert first.directory == follow.target.canonical_root and first.job_id == follow.target.job_id
    # A log cursor is read-only and carries no approval or launch authority.
    assert first.approval_id is None and first.reviewed_manifest_digest is None
    follow.apply(first, page_reply(follow, first, daemon=daemon, offset=2, text="first"))
    assert follow.dropped and not follow.finished and follow.text == "first"
    second = follow.request()
    assert second.log_after == 7
    follow.apply(
        second,
        page_reply(follow, second, daemon=daemon, offset=7, text="x" * LOG_TAIL_BYTES, closed=True),
    )
    assert follow.clipped and follow.finished and follow.dropped
    assert len(follow.text) == LOG_TAIL_BYTES
    assert follow.cursor == 7 + LOG_TAIL_BYTES


@pytest.mark.parametrize("replacement", [True, False])
def test_log_follow_stops_on_restart_or_disconnect(follow: LogFollow, replacement: bool) -> None:
    first = follow.request()
    follow.apply(first, page_reply(follow, first, daemon=uuid4(), offset=0, text="prior"))
    second = follow.request()
    reply = page_reply(follow, second, daemon=uuid4(), offset=5, text="unexpected")
    follow.apply(second, reply if replacement else None)
    assert follow.text == "prior" and follow.finished and follow.cursor == 5
    assert "Reopen to inspect retained output" in follow.status
