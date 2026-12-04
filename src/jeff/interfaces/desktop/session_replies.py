"""Desktop results: transient text and exact review or selection facts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from jeff.application.execution import FreshExecutionView

if TYPE_CHECKING:
    from .pytest_followup import SelectedPytest
    from .voice_pipeline import VoiceScope


@dataclass(frozen=True)
class PendingReview:
    """Exact daemon facts shown to the operator, tied to the issuing instance."""

    view: FreshExecutionView
    daemon_id: UUID


@dataclass(frozen=True)
class ProjectAnswer:
    """Plain-text presentation plus any exact review the window may offer next."""

    message: str
    refresh_needed: bool = False
    proposal_uncertain: bool = False
    review: PendingReview | None = None
    approved_run: PendingReview | None = None
    selection: SelectedPytest | None = None
    target_scope: VoiceScope | None = None
