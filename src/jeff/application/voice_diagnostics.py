"""Read-only voice device observations, not permission or playback readiness."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal


class MicrophonePermission(StrEnum):
    """Authorization of the calling process, independent of device status."""

    NOT_DETERMINED = "not_determined"
    RESTRICTED = "restricted"
    DENIED = "denied"
    AUTHORIZED = "authorized"
    UNAVAILABLE = "unavailable"


class AudioDeviceStatus(StrEnum):
    """Distinguish an absent default route from an incomplete inspection."""

    AVAILABLE = "available"
    NO_DEVICE = "no_device"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class AudioRoute:
    """A point-in-time default route; availability does not prove working audio."""

    status: AudioDeviceStatus
    name: str | None = None

    @property
    def description(self) -> str:
        """Show a device name if known, otherwise a readable status."""
        return self.name or self.status.value.replace("_", " ")


@dataclass(frozen=True)
class VoiceDeviceReport:
    """The current OS defaults; authorization applies only to the caller."""

    input: AudioRoute
    output: AudioRoute
    microphone_permission: MicrophonePermission
    permission_scope: Literal["calling_process"] = "calling_process"
