"""Validate Docker replies used to journal exact service resource identities."""

import re

from jeff.application.compose_lifecycle import ResourceIdentity
from jeff.application.execution import DockerBackendFault

from .metadata import _json


def _id(data: bytes) -> str:
    if re.fullmatch(rb"[0-9a-f]{64}\n?", data) is None:
        raise DockerBackendFault("docker_mutation_unconfirmed")
    return data.strip().decode("ascii")


def _row(data: bytes, length: int) -> list[object]:
    try:
        value = _json(data)
        if isinstance(value, list) and len(value) == length:
            return value
    except (ValueError, RecursionError):
        pass
    raise DockerBackendFault("docker_ownership_unconfirmed")


def _resource(fields: list[object], expected: str) -> ResourceIdentity:
    if fields[0] != expected:
        raise DockerBackendFault("docker_ownership_unconfirmed")
    try:
        return ResourceIdentity.model_validate({"id": expected, "created_at": fields[1]})
    except ValueError:
        raise DockerBackendFault("docker_ownership_unconfirmed") from None
