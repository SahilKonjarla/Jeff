"""Read-only summaries of one exact saved pytest report."""

import re
import time
from datetime import UTC, datetime
from typing import Final, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from jeff.application.execution import FreshExecutionCall
from jeff.application.execution.ports import FreshExecutionService
from jeff.application.projects import ErrorData, Failure
from jeff.application.questions import AnswerContext
from jeff.domain.projects import Project
from jeff.domain.repository import escape_metadata

MODEL: Final = "granite4.1:3b-q4_K_M"
MODEL_DIGEST = "6fd349357287c7ffc9e38189a93b48ea175d24fc566b38f09cfc564fb7f303eb"
_SUMMARY_INTENT = "summarize these test failures"
_MAX_REFERENCES = 16
_Category = Literal["assertion", "key", "type", "value", "timeout", "runtime", "other"]
_CATEGORIES: dict[str, _Category] = {
    "AssertionError": "assertion",
    "KeyError": "key",
    "TypeError": "type",
    "ValueError": "value",
    "TimeoutError": "timeout",
    "RuntimeError": "runtime",
}


def summary_intent(question: str) -> bool:
    return " ".join(question.casefold().split()).removesuffix("?").rstrip() == _SUMMARY_INTENT


class LocalReasoningSettings(BaseModel):
    """Explicit installation-owned isolated loopback listener; not the normal Ollama port."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    port: StrictInt = Field(ge=1024, le=65535)

    @field_validator("port")
    @classmethod
    def dedicated_port(cls, value: int) -> int:
        if value == 11434:
            raise ValueError("Use a dedicated local Ollama listener.")
        return value


class SummaryReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    node_id: str
    path: str
    line: int


class TestSummaryAnswer(AnswerContext):
    kind: Literal["test_summary"] = "test_summary"
    job_id: UUID
    passed: int
    failed: int
    references: tuple[SummaryReference, ...] = Field(max_length=_MAX_REFERENCES)
    omitted_failures: int
    model: Literal["granite4.1:3b-q4_K_M"] = MODEL
    summary: str = Field(min_length=1, max_length=600)


class TestSummarySuccess(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    ok: Literal[True] = True
    data: TestSummaryAnswer
    error: None = None


class SummaryFacts(BaseModel):
    """Allowlisted data only: no free text, file names, identities, or paths."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    passed: StrictInt = Field(ge=0, le=1000000)
    failed: StrictInt = Field(ge=1, le=128)
    categories: tuple[_Category, ...] = Field(max_length=_MAX_REFERENCES)
    omitted_failures: StrictInt = Field(ge=0, le=128)


ProviderCode = Literal[
    "summary_provider_unavailable",
    "summary_provider_busy",
    "summary_timeout",
    "summary_invalid_output",
]
_MESSAGES = {
    "summary_job_required": "Choose one saved pytest job with --job JOB_ID.",
    "summary_invalid_question": "--job is only supported with 'summarize these test failures'.",
    "summary_not_configured": "Local test summaries are not configured for this daemon.",
    "summary_report_unavailable": "No available saved pytest report for this job in this project.",
    "summary_no_failures": "The saved pytest report has no failures to summarize.",
    "summary_provider_unavailable": (
        "The pinned local model is unavailable. No fallback was attempted."
    ),
    "summary_provider_busy": "Local reasoning is busy. No fallback was attempted.",
    "summary_timeout": "Local reasoning exceeded its deadline. No fallback was attempted.",
    "summary_invalid_output": "The local model returned an invalid summary.",
}


def summary_failure(code: str) -> Failure:
    return Failure(error=ErrorData(code=code, message=_MESSAGES[code]))


class SummaryFault(Exception):
    def __init__(self, code: ProviderCode) -> None:
        self.code = code
        super().__init__(_MESSAGES[code])


class SummaryProvider(Protocol):
    def summarize(self, facts: SummaryFacts, deadline: float) -> str: ...


def _category(excerpt: str) -> _Category:
    # Extract a finite type label; never relay the rest of any traceback line.
    for line in reversed(excerpt.splitlines()):
        match = re.match(r"^\s*(?:E\s+)?([A-Za-z]+Error)\s*:", line)
        if match is not None and match[1] in _CATEGORIES:
            return _CATEGORIES[match[1]]
        if re.match(r"^E\s+assert\b", line):
            return "assertion"
    return "other"


class TestSummaries:
    def __init__(self, reader: FreshExecutionService, provider: SummaryProvider, instance: UUID):
        self._reader, self._provider, self._instance = reader, provider, instance

    def execute(
        self, project: Project, job_id: UUID, deadline: float
    ) -> TestSummarySuccess | Failure:
        call = FreshExecutionCall(
            operation="tests.results", request_id=uuid4(), directory=project.root, job_id=job_id
        )
        reply = self._reader.execute(call, deadline)
        view, saved = reply.view, reply.pytest_result
        if (
            not reply.ok
            or reply.request_id != call.request_id
            or reply.identity != self._instance
            or reply.operation != call.operation
            or view is None
            or view.job_id != job_id
            or view.project_id != project.project_id
            or view.canonical_root != project.root
            or saved is None
            or saved.status != "available"
            or saved.report is None
        ):
            return summary_failure("summary_report_unavailable")
        report = saved.report
        if report.failed != len(report.failures):
            return summary_failure("summary_report_unavailable")
        if report.failed == 0:
            return summary_failure("summary_no_failures")
        selected = report.failures[:_MAX_REFERENCES]
        omitted = report.failed - len(selected)
        facts = SummaryFacts(
            passed=report.passed,
            failed=report.failed,
            categories=tuple(_category(row.excerpt) for row in selected),
            omitted_failures=omitted,
        )
        if time.monotonic() >= deadline:
            return summary_failure("summary_timeout")
        try:
            summary = self._provider.summarize(facts, deadline)
        except SummaryFault as error:
            return summary_failure(error.code)
        if time.monotonic() >= deadline:
            return summary_failure("summary_timeout")
        if not summary.strip() or len(summary) > 600 or not summary.isprintable():
            return summary_failure("summary_invalid_output")
        return TestSummarySuccess(
            data=TestSummaryAnswer(
                project_id=str(project.project_id),
                root=str(project.root),
                observed_at=datetime.now(UTC),
                job_id=job_id,
                passed=report.passed,
                failed=report.failed,
                omitted_failures=omitted,
                summary=summary.strip(),
                references=tuple(
                    SummaryReference(
                        node_id=escape_metadata(row.node_id),
                        path=escape_metadata(row.path),
                        line=row.line,
                    )
                    for row in selected
                ),
            )
        )
