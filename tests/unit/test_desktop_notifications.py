"""Only newly observed durable inbox entries get native presentation."""

from uuid import UUID, uuid4

from jeff.application.execution.watch import JobNotification, WatchInbox, notification_id_for
from jeff.interfaces.desktop.inbox import InboxResult
from jeff.interfaces.desktop.notifications import NotificationBaseline


def snapshot(project: UUID, daemon: UUID, *jobs: UUID) -> InboxResult:
    return InboxResult(
        "Inbox read",
        WatchInbox(
            project_id=project,
            notifications=tuple(
                JobNotification(
                    notification_id=notification_id_for(project, job),
                    job_id=job,
                    outcome="failed",
                    exit_code=1,
                )
                for job in jobs
            ),
        ),
        daemon,
    )


def test_alert_once_only_for_new_job_and_keep_inbox_untouched() -> None:
    baseline = NotificationBaseline()
    project, daemon, old, fresh = uuid4(), uuid4(), uuid4(), uuid4()
    assert baseline.observe(snapshot(project, daemon, old), quiet=False) == ()
    current = snapshot(project, daemon, old, fresh)
    shown = baseline.observe(current, quiet=False)
    assert [notice.notification_id for notice in shown] == [notification_id_for(project, fresh)]
    assert baseline.observe(current, quiet=False) == ()
    assert current.inbox is not None and len(current.inbox.notifications) == 2


def test_quiet_does_not_deliver_or_catch_up_when_disabled() -> None:
    baseline = NotificationBaseline()
    project, daemon, quiet_job, next_job = uuid4(), uuid4(), uuid4(), uuid4()
    baseline.observe(snapshot(project, daemon), quiet=False)
    # Reuse the same durable snapshot on unmute; only presentation changes.
    current = snapshot(project, daemon, quiet_job)
    assert baseline.observe(current, quiet=True) == ()
    assert baseline.observe(current, quiet=False) == ()
    shown = baseline.observe(snapshot(project, daemon, quiet_job, next_job), quiet=False)
    assert [notice.job_id for notice in shown] == [next_job]
    assert current.inbox is not None and len(current.inbox.notifications) == 1


def test_replacement_project_and_transport_gap_rebaseline_without_replay() -> None:
    baseline = NotificationBaseline()
    project, daemon, job = uuid4(), uuid4(), uuid4()
    baseline.observe(snapshot(project, daemon), quiet=False)
    replacement = uuid4()
    assert baseline.observe(snapshot(project, replacement, job), quiet=False) == ()
    new_project = uuid4()
    assert baseline.observe(snapshot(new_project, replacement, job), quiet=False) == ()
    assert baseline.observe(InboxResult("Unavailable"), quiet=False) == ()
    assert baseline.observe(snapshot(new_project, replacement, job, uuid4()), quiet=False) == ()
