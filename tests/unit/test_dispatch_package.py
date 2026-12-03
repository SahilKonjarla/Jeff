"""Characterize dispatch wire contracts and interfaces across package extraction."""

import importlib
import inspect
import json
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any, get_type_hints
from uuid import UUID

from pydantic import BaseModel

from jeff.application import dispatch
from jeff.application import runtime as runtime_contracts
from jeff.application.runtime import RuntimeIdentityData

# Preserve the pre-M05 contract after removing the explicitly added M05 surface.
SCHEMA_DIGEST = "06b75cd32abeb3ffd583990fdebe75078e989cdf3d57432cea9ed39cba8fc6a9"
WIRE_DIGEST = "5125e7d99d993df0322d91827eba3f7ba60061f4d7f73d9b7976e202ccdd3f06"
SIGNATURE_DIGEST = "d41fdfa76930eaffa068fcd531d68c1191598d4556cc5cc54fa5feac32e70a19"


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _schemas() -> dict[str, dict[str, Any]]:
    return {
        name: value.model_json_schema()
        for name, value in vars(dispatch).items()
        if isinstance(value, type)
        and issubclass(value, BaseModel)
        and value.__module__.startswith("jeff.application.dispatch")
    }


def _wire() -> dict[str, str]:
    identity = RuntimeIdentityData(instance_id=UUID(int=1), pid=1)
    call = dispatch.ProjectCall(
        request_id=UUID(int=2), directory=Path("/synthetic/project"), operation="config"
    )
    receipt = dispatch.ReceiptQuery(
        query_id=UUID(int=3), directory=call.directory, request_id=call.request_id
    )
    history = dispatch.HistoryQuery(query_id=UUID(int=4), directory=call.directory)
    evidence = dispatch.EvidenceRequest(expected_instance_id=identity.instance_id, query=history)
    omitted_limit = evidence.model_dump(mode="json")
    del omitted_limit["query"]["limit"]
    subscription = dispatch.SubscriptionQuery(query_id=UUID(int=5), directory=call.directory)
    failure = dispatch.dispatch_failure("request_outcome_unknown")
    return {
        "project": dispatch.ProjectRequest(
            expected_instance_id=identity.instance_id, call=call
        ).model_dump_json(),
        "receipt": dispatch.ReceiptRequest(
            expected_instance_id=identity.instance_id, query=receipt
        ).model_dump_json(),
        "history": evidence.model_dump_json(),
        "history_default": dispatch.EvidenceRequest.model_validate(omitted_limit).model_dump_json(),
        "dispatch_reply": dispatch.DispatchReply(
            request_id=call.request_id, identity=identity, accepted=None, result=failure
        ).model_dump_json(),
        "evidence_reply": dispatch.EvidenceReply(
            request_id=history.query_id, identity=identity, operation="history", error=failure
        ).model_dump_json(),
        "receipt_reply": dispatch.ReceiptReply(
            request_id=receipt.query_id, identity=identity
        ).model_dump_json(),
        "subscription": dispatch.SubscriptionRequest(
            expected_instance_id=identity.instance_id, query=subscription
        ).model_dump_json(),
        "stream": dispatch.StreamFrame(
            kind="closed", request_id=subscription.query_id, identity=identity, error=failure
        ).model_dump_json(),
    }


def _signatures() -> dict[str, str]:
    result = {}
    for cls in (dispatch.ProjectDispatcher, dispatch.ProjectStatusService):
        for name, value in vars(cls).items():
            if inspect.isfunction(value) and (not name.startswith("_") or name == "__init__"):
                signature = str(inspect.signature(value))
                for alias, annotation in vars(dispatch).items():
                    if inspect.isclass(annotation) and annotation.__module__.startswith(
                        "jeff.application.dispatch"
                    ):
                        signature = signature.replace(
                            f"{annotation.__module__}.{annotation.__qualname__}",
                            f"jeff.application.dispatch.{alias}",
                        )
                for alias, annotation in vars(runtime_contracts).items():
                    if inspect.isclass(annotation) and annotation.__module__.startswith(
                        "jeff.application.runtime"
                    ):
                        signature = signature.replace(
                            f"{annotation.__module__}.{annotation.__qualname__}",
                            f"jeff.application.runtime.{alias}",
                        )
                result[f"{cls.__name__}.{name}"] = signature
                get_type_hints(value)
    return result


def test_dispatch_model_schemas_match_current_runtime_contract() -> None:
    schemas = _schemas()
    for name, schema in schemas.items():
        if name == "ProjectCall" or "ProjectCall" in schema.get("$defs", {}):
            call = schema if name == "ProjectCall" else schema["$defs"]["ProjectCall"]
            props = call["properties"]
            for operation in ("process.ports", "process.list", "docker.logs", "service.lifecycle"):
                props["operation"]["enum"].remove(operation)
            del (
                props["compose_service"],
                props["service_command"],
                props["summary_job_id"],
                schema["$defs"]["ServiceCommand"],
            )
            if not schema["$defs"]:
                del schema["$defs"]
        if name == "DispatchReply":
            status_props = schema["$defs"]["ComposeStatusData"]["properties"]
            del status_props["health"], status_props["published_ports"]
            del schema["$defs"]["PublishedPort"]
            schema["properties"]["result"]["anyOf"].remove({"$ref": "#/$defs/ProcessPortsSuccess"})
            schema["properties"]["result"]["anyOf"].remove({"$ref": "#/$defs/ProcessListSuccess"})
            schema["properties"]["result"]["anyOf"].remove({"$ref": "#/$defs/ComposeLogsSuccess"})
            schema["properties"]["result"]["anyOf"].remove(
                {"$ref": "#/$defs/ServiceCommandSuccess"}
            )
            schema["properties"]["result"]["anyOf"].remove({"$ref": "#/$defs/TestSummarySuccess"})
            for added in (
                "SummaryReference",
                "TestSummaryAnswer",
                "TestSummarySuccess",
                "NativeListener",
                "ProcessPortsData",
                "ProcessPortsSuccess",
                "ProcessListData",
                "ProcessListSuccess",
                "ComposeLogsData",
                "ComposeLogsSuccess",
                "ServiceCommandSuccess",
                "ServiceReview",
                "ServiceWorkResult",
                "ServiceStart",
                "ServiceStop",
                "ServiceRestart",
                "ServiceRemove",
                "ServiceImagePull",
                "ServiceBuild",
                "BuiltServiceImage",
                "ServiceTarget",
                "ServiceResources",
                "ResourceIdentity",
                "HealthRelayEndpoint",
                "HealthRelayGrant",
                "AuthorityState",
            ):
                del schema["$defs"][added]
    assert _digest(schemas) == SCHEMA_DIGEST


def test_wire_serialization_and_history_union_defaults_remain_identical() -> None:
    assert _digest(_wire()) == WIRE_DIGEST


def test_public_service_signatures_remain_identical() -> None:
    signatures = _signatures()
    key = "ProjectDispatcher.__init__"
    for addition in (
        ", process_ports: jeff.application.process_ports.ProcessPortsReader | None = None",
        ", process_list: jeff.application.process_ports.ProcessListReader | None = None",
        ", compose_logs: jeff.application.compose_status.ComposeLogsReader | None = None",
        ", service_commands: jeff.application.compose_service_commands.ServiceCommands"
        " | None = None",
        ", test_summaries: jeff.application.test_summary.TestSummaries | None = None",
    ):
        assert addition in signatures[key]
        signatures[key] = signatures[key].replace(addition, "")
    assert _digest(signatures) == SIGNATURE_DIGEST


def test_facade_exports_alias_definitions_without_wrappers() -> None:
    for name in [*dispatch.__all__, "_DispatchModel", "_RequestObserver"]:
        value = getattr(dispatch, name)
        if inspect.isclass(value) or inspect.isfunction(value):
            assert getattr(importlib.import_module(value.__module__), name) is value


def test_package_files_stay_within_size_limit(code_line_count: Callable[[str], int]) -> None:
    for path in Path(dispatch.__file__).parent.glob("*.py"):
        assert code_line_count(path.read_text()) <= 400, path.name
