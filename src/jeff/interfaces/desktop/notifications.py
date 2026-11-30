"""Track native presentation without becoming a second durable inbox."""

from dataclasses import dataclass, field
from uuid import UUID

from jeff.application.execution.watch import JobNotification

from .inbox import InboxResult


@dataclass
class NotificationBaseline:
    """Remember only the last observed snapshot, not delivery or acknowledgement state."""

    daemon_id: UUID | None = None
    project_id: UUID | None = None
    previous: set[UUID] = field(default_factory=set)

    def reset(self) -> None:
        self.daemon_id = self.project_id = None
        self.previous.clear()

    def observe(self, result: InboxResult, *, quiet: bool) -> tuple[JobNotification, ...]:
        inbox = result.inbox
        if (
            inbox is None
            or result.daemon_id is None
            or inbox.watched_job_id is not None
            or inbox.acknowledged_id is not None
        ):
            self.reset()
            return ()
        same_source = (self.daemon_id, self.project_id) == (result.daemon_id, inbox.project_id)
        new = tuple(n for n in inbox.notifications if n.notification_id not in self.previous)
        self.daemon_id, self.project_id = result.daemon_id, inbox.project_id
        self.previous = {n.notification_id for n in inbox.notifications}
        # Quiet observations also advance the baseline, so unmuting cannot catch up old alerts.
        return new if same_source and not quiet else ()
