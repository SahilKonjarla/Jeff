"""Private settings/storage facts and validated registry use cases, not project RPC."""

from pathlib import Path
from typing import Literal, Protocol, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictBool,
    StrictInt,
    model_validator,
)

from jeff.application.compose_lifecycle import ServiceLifecycleSettings
from jeff.application.compose_status import ComposeStatusTarget
from jeff.application.execution import (
    DockerBackendConfiguration,
    ExecutionSettings,
    GuardedDockerBackendConfiguration,
)
from jeff.application.execution.native_pty import NativePtySettings
from jeff.application.history import (
    ActivityCode,
    ActivityEvent,
    ActivityMeta,
    ActivityPage,
    ActivityRecord,
    ActivityTrace,
    HistoryPage,
    HistoryRead,
    HistoryScope,
    ReplayScope,
    StreamPage,
    StreamRead,
)
from jeff.application.projects import ErrorData, Failure, ProjectService
from jeff.application.test_summary import LocalReasoningSettings
from jeff.domain.projects import Project

SETTINGS_SCHEMA = 3
DATABASE_SCHEMA = 12
RETIREMENT_BATCH_LIMIT = 100
RETIREMENT_INTERVAL_SECONDS = 60
DATABASE_APPLICATION_ID = int.from_bytes(b"JEFF", "big")
STORAGE_PENDING_LIMIT = 16
SETTINGS_LIMIT = 65536
StorageIssueCode = Literal[
    "settings_invalid",
    "storage_unsafe",
    "storage_unrecognized",
    "storage_schema_unsupported",
    "storage_recovery_required",
    "storage_failed",
    "storage_busy",
    "storage_closing",
    "storage_outcome_unconfirmed",
    "registry_conflict",
    "receipt_conflict",
    "request_retired",
    "receipt_scope_mismatch",
    "activity_invalid_cursor",
    "activity_budget_exceeded",
    "no_history",
]
_MESSAGES: dict[StorageIssueCode, str] = {
    "no_history": "No instrumented request history is available in this project scope.",
    "settings_invalid": "Private settings are invalid or unsafe; existing bytes were not replaced.",
    "storage_unsafe": "Private storage paths or observed ownership are unsafe.",
    "storage_unrecognized": "The database is not recognized as Jeff storage; it was not reset.",
    "storage_schema_unsupported": (
        "Database format/schema/ledger unsupported; no migration was applied."
    ),
    "storage_recovery_required": "Existing sidecars require explicit recovery; none were removed.",
    "storage_failed": "Storage failed; no automatic reset was attempted.",
    "storage_busy": "Storage is busy or its bounded queue is full; work was not replayed.",
    "storage_closing": "Storage is not accepting work.",
    "storage_outcome_unconfirmed": (
        "Storage operation/closure outcome unconfirmed; do not replay automatically."
    ),
    "registry_conflict": "The indexed project identity and root conflict; no rebind was performed.",
    "receipt_conflict": "The request identity, target or state conflicts; no work was replayed.",
    "request_retired": (
        "This request UUID is permanently retired; no new action was executed. "
        "Missing evidence is not permission to retry with a fresh UUID."
    ),
    "receipt_scope_mismatch": "No receipt is available in the validated project scope.",
    "activity_invalid_cursor": (
        "Activity cursor epoch or position is invalid; resynchronize explicitly."
    ),
    "activity_budget_exceeded": (
        "The bounded evidence budget is exhausted; no steps were silently dropped."
    ),
}


class StorageFault(Exception):
    def __init__(self, code: StorageIssueCode) -> None:
        self.code = code
        super().__init__(_MESSAGES[code])


def storage_failure(code: StorageIssueCode) -> Failure:
    return Failure(error=ErrorData(code=code, message=_MESSAGES[code]))


class _StorageModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class HistorySettings(_StorageModel):
    retention_days: StrictInt = Field(gt=0)


class RuntimeSettings(_StorageModel):
    """Legacy settings1/2 representation; never gains opt-in backend defaults."""

    schema_version: StrictInt = Field(ge=1, le=2)
    history: HistorySettings
    execution: ExecutionSettings = ExecutionSettings()

    @model_validator(mode="after")
    def versioned_execution(self) -> Self:
        if self.schema_version == 1 and "execution" in self.model_fields_set:
            raise ValueError("Execution profiles require settings schema2.")
        return self


class ConfiguredRuntimeSettings(_StorageModel):
    """Explicit settings3, cold and disabled when backend is absent or null."""

    schema_version: StrictInt = Field(ge=3, le=3)
    history: HistorySettings
    execution: ExecutionSettings = ExecutionSettings()
    backend: DockerBackendConfiguration | None = None

    @model_validator(mode="after")
    def bound_backend(self) -> Self:
        if self.backend is not None:
            profiles = {(p.project_id, p.name): p for p in self.execution.profiles}
            if any(
                profiles.get((d.profile.project_id, d.profile.name)) != d.profile
                for d in self.backend.declarations
            ):
                raise ValueError("Backend declarations require exact configured profile bindings.")
        return self


class GuardedRuntimeSettings(ConfiguredRuntimeSettings):
    """Settings4 requires explicit guarded backend policy; schema1/2/3 stay unchanged."""

    schema_version: StrictInt = Field(ge=4, le=4)
    backend: GuardedDockerBackendConfiguration | None = None
    compose_status: ComposeStatusTarget | None = Field(default=None, exclude_if=lambda v: v is None)
    service_lifecycle: ServiceLifecycleSettings | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    local_reasoning: LocalReasoningSettings | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    native_pty: NativePtySettings | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def guarded_profiles(self) -> Self:
        if self.service_lifecycle is not None and self.compose_status is not None:
            service_home, inspection_home = self.service_lifecycle.home, self.compose_status.home
            if (
                service_home == inspection_home
                or service_home in inspection_home.parents
                or inspection_home in service_home.parents
            ):
                raise ValueError("Service lifecycle requires a separate private Docker HOME.")
        if self.backend is not None:
            profiles = {(p.project_id, p.name): p for p in self.execution.profiles}
            for declaration in self.backend.declarations:
                configured = profiles[(declaration.profile.project_id, declaration.profile.name)]
                if any(
                    "environment" not in p.model_fields_set or p.environment != "development"
                    for p in (configured, declaration.profile)
                ):
                    raise ValueError(
                        "Execution targets require explicit development classification."
                    )
                # Validate timing/platform against each original profile before any I/O.
                from jeff.application.execution import ExecutionManifest, PreparedInputs

                self.backend.guard.wrap(
                    ExecutionManifest(
                        profile=declaration.profile,
                        argv=(declaration.profile.executable,),
                        inputs=PreparedInputs(),
                    )
                )
        return self


LoadedRuntimeSettings = RuntimeSettings | ConfiguredRuntimeSettings | GuardedRuntimeSettings

# Absent installations remain opt-out and keep the exact settings2 defaults.
DEFAULT_SETTINGS = RuntimeSettings(schema_version=2, history=HistorySettings(retention_days=30))


class StorageReadiness(_StorageModel):
    state: Literal["not_checked", "initializing", "ready", "failed", "closing"] = "not_checked"
    schema_version: StrictInt | None = Field(default=None, ge=1, le=DATABASE_SCHEMA)
    backend: Literal["postgresql"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    retention_days: StrictInt | None = Field(default=None, gt=0)
    settings_source: Literal["default_file", "existing_file"] | None = None
    error: StorageIssueCode | None = None

    @model_validator(mode="after")
    def coherent(self) -> Self:
        has_facts = (
            self.schema_version is not None
            and self.retention_days is not None
            and self.settings_source is not None
        )
        any_facts = any(
            value is not None
            for value in (self.schema_version, self.retention_days, self.settings_source)
        )
        if (self.state == "ready" and not has_facts) or (self.state != "ready" and any_facts):
            raise ValueError("Only validated ready storage has complete schema/settings facts.")
        if self.backend is not None and self.state != "ready":
            raise ValueError("Only ready storage identifies its verified backend.")
        if self.state == "ready" and self.schema_version != (
            1 if self.backend == "postgresql" else DATABASE_SCHEMA
        ):
            raise ValueError("Storage schema version must match its backend.")
        if (self.state == "failed") != (self.error is not None):
            raise ValueError("Only failed storage requires a bounded error code.")
        return self


ReceiptState = Literal["accepted", "running", "succeeded", "failed", "unknown"]
ReceiptCode = Literal[
    "ok", "operation_failed", "timeout", "interrupted", "partial", "target_mismatch"
]


class ReceiptClaim(_StorageModel):
    request_id: UUID
    owner_instance_id: UUID
    operation: Literal["init", "ask.branch", "ask.changes"]
    canonical_root: Path
    project_id: UUID | None

    @model_validator(mode="after")
    def scoped(self) -> Self:
        text = str(self.canonical_root)
        if (
            not self.canonical_root.is_absolute()
            or "\0" in text
            or ".." in self.canonical_root.parts
            or (self.project_id is None and self.operation != "init")
        ):
            raise ValueError("A receipt requires a validated target.")
        return self


class Receipt(ReceiptClaim):
    state: ReceiptState
    accepted_at_ms: StrictInt = Field(ge=0, le=9223372036854775807)
    finished_at_ms: StrictInt | None = Field(default=None, ge=0, le=9223372036854775807)
    outcome_code: ReceiptCode | None = None

    @model_validator(mode="after")
    def completion(self) -> Self:
        terminal = self.state in ("succeeded", "failed", "unknown")
        if terminal != (self.finished_at_ms is not None and self.outcome_code is not None):
            raise ValueError("A terminal receipt requires fixed completion facts.")
        if not terminal and (self.finished_at_ms is not None or self.outcome_code is not None):
            raise ValueError("Unfinished receipts cannot claim an outcome.")
        return self


# The sole identity association is a running init's null-to-known UUID transition;
# a terminal update cannot retarget the claim or fabricate a successful outcome.
class ReceiptTransition(_StorageModel):
    error_code: ActivityCode | None = None
    request_id: UUID
    owner_instance_id: UUID
    project_id: UUID | None = None
    state: Literal["running", "succeeded", "failed", "unknown"]
    outcome_code: ReceiptCode | None = None

    @model_validator(mode="after")
    def completion(self) -> Self:
        if (self.state == "running") != (self.outcome_code is None):
            raise ValueError("Only terminal transitions require an outcome.")
        if self.error_code is not None and self.state == "running":
            raise ValueError("Only a terminal transition carries an outcome code.")
        if self.project_id is not None and self.state != "running":
            raise ValueError("Identity association is a running-init transition only.")
        if self.state == "succeeded" and self.outcome_code != "ok":
            raise ValueError("Success requires a successful outcome.")
        return self


class ReceiptScope(_StorageModel):
    request_id: UUID
    canonical_root: Path
    project_id: UUID | None
    allow_unbound_init: StrictBool = False


class ReceiptClaimResult(_StorageModel):
    created: StrictBool
    receipt: Receipt


class RetirementBatch(ActivityMeta):
    """Bounded committed maintenance result, not a public tombstone lookup."""

    retired_count: StrictInt = Field(ge=0, le=RETIREMENT_BATCH_LIMIT)
    has_more: StrictBool


class RetentionProgress(_StorageModel):
    """Cached internal maintenance facts; never a tombstone enumeration or SQL read."""

    enabled: StrictBool = False
    paused: StrictBool = False
    active: StrictBool = False
    attempts: StrictInt = Field(default=0, ge=0)
    next_attempt_at: FiniteFloat | None = Field(default=None, ge=0)
    last_outcome: Literal["committed", "clock_deferred", "busy", "failed"] | None = None
    last_batch: RetirementBatch | None = None
    error: StorageIssueCode | None = None


class RequestLedger(Protocol):
    """Persist scoped request truth without exposing SQL or replaying stored answers.

    Absolute deadlines bound caller waits, not cancellation of admitted writes.
    Missing or expired details never establish that an action did not execute.
    """

    def stream_page(self, scope: StreamRead, *, deadline: float) -> StreamPage: ...
    def history(self, scope: HistoryRead, *, deadline: float) -> HistoryPage: ...
    def debug(self, scope: HistoryScope, *, deadline: float) -> tuple[Receipt, ActivityTrace]: ...
    def observe(self, record: ActivityRecord, *, deadline: float) -> ActivityEvent: ...
    def trace(
        self, scope: ReceiptScope, *, deadline: float
    ) -> tuple[Receipt | None, ActivityTrace | None]: ...
    def replay(self, scope: ReplayScope, *, deadline: float) -> ActivityPage: ...
    def claim(self, claim: ReceiptClaim, *, deadline: float) -> ReceiptClaimResult: ...
    def finish(self, transition: ReceiptTransition, *, deadline: float) -> Receipt: ...
    def inspect(self, scope: ReceiptScope, *, deadline: float) -> Receipt | None: ...


class ProjectRegistry(Protocol):
    """Index already validated identities; never discover or rebind projects implicitly."""

    def root_claimed(self, root: Path, *, deadline: float | None = None) -> bool:
        """Read-only existence check; never recover an identity from a missing YAML file."""
        ...

    def index(self, project: Project, *, deadline: float | None = None) -> tuple[Project, bool]:
        """Return immutable entry + created; identical claims are no-ops, conflicts fail."""
        ...

    def lookup(self, project: Project, *, deadline: float | None = None) -> Project | None:
        """Return immutable entry or no-index; never index/bless an unvalidated project."""
        ...


class RegistryData(_StorageModel):
    project_id: UUID
    root: Path
    indexed: StrictBool
    created: StrictBool = False


class RegistrySuccess(_StorageModel):
    ok: Literal[True] = True
    data: RegistryData
    error: None = None


class RegistryService:
    """Explicit callers outside the control loop; YAML remains identity authority."""

    def __init__(self, projects: ProjectService, registry: ProjectRegistry) -> None:
        self.projects = projects
        self.registry = registry

    def execute(
        self, operation: Literal["index", "lookup"], directory: Path
    ) -> RegistrySuccess | Failure:
        bound = self.projects.execute("config", directory)
        if isinstance(bound, Failure):
            return bound
        project = Project(UUID(bound.data.project_id), Path(bound.data.root))
        try:
            entry: Project | None
            if operation == "index":
                entry, created = self.registry.index(project)
            else:
                entry, created = self.registry.lookup(project), False
            if entry is not None and entry != project:
                return storage_failure("registry_conflict")
            indexed = entry is not None
            return RegistrySuccess(
                data=RegistryData(
                    project_id=project.project_id,
                    root=project.root,
                    indexed=indexed,
                    created=created,
                )
            )
        except StorageFault as error:
            return storage_failure(error.code)
