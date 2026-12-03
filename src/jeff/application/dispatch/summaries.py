"""Transient summary dispatch, scoped before report access and rechecked on reply."""

from typing import TYPE_CHECKING

from jeff.application.projects import Failure
from jeff.application.storage import StorageFault, storage_failure
from jeff.application.test_summary import TestSummarySuccess, summary_failure, summary_intent

from .failures import dispatch_failure
from .requests import ProjectCall

if TYPE_CHECKING:
    from .dispatcher import ProjectDispatcher


def summarize(
    dispatcher: "ProjectDispatcher", call: ProjectCall, deadline: float
) -> TestSummarySuccess | Failure:
    if not summary_intent(call.question or ""):
        return summary_failure("summary_invalid_question")
    if call.summary_job_id is None:
        return summary_failure("summary_job_required")
    if dispatcher.test_summaries is None:
        return summary_failure("summary_not_configured")
    project = dispatcher._bind(call, deadline)
    if isinstance(project, Failure):
        return project
    try:
        if dispatcher.store.lookup(project, deadline=deadline) != project:
            return summary_failure("summary_report_unavailable")
        result = dispatcher.test_summaries.execute(project, call.summary_job_id, deadline)
    except StorageFault as error:
        return storage_failure(error.code)
    if isinstance(result, Failure):
        return result
    rebound = dispatcher._bind(call, deadline)
    if isinstance(rebound, Failure):
        return rebound
    if rebound != project:
        return dispatch_failure("project_target_mismatch")
    return result
