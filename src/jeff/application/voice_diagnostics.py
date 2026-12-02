"""Read-only voice device observations, not permission or playback readiness."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal


class MicrophonePermission(StrEnum):
    NOT_DETERMINED = "not_determined"
    RESTRICTED = "restricted"
    DENIED = "denied"
    AUTHORIZED = "authorized"
    UNAVAILABLE = "unavailable"


class AudioDeviceStatus(StrEnum):
    AVAILABLE = "available"
    NO_DEVICE = "no_device"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class AudioRoute:
    status: AudioDeviceStatus
    name: str | None = None

    @property
    def description(self) -> str:
        return self.name or self.status.value.replace("_", " ")


@dataclass(frozen=True)
class VoiceDeviceReport:
    """The current OS defaults; authorization applies only to the caller."""

    input: AudioRoute
    output: AudioRoute
    microphone_permission: MicrophonePermission
    permission_scope: Literal["calling_process"] = "calling_process"
