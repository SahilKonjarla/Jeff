"""Microphone diagnostics with no native framework or device calls.

Fake permission and device snapshots stay independent, including when the
system default changes between reads.
"""

import sys
from collections.abc import Iterator
from unittest.mock import Mock

import pytest

from jeff.application.voice_diagnostics import AudioDeviceStatus, AudioRoute
from jeff.infrastructure import mac_audio
from jeff.infrastructure.mac_audio import (
    DefaultInputStatus,
    MicrophoneDiagnostics,
    MicrophonePermission,
    diagnose_microphone,
    diagnose_speaker,
)


class FakeInspection:
    def __init__(self, status: int, default_ids: tuple[int, ...] = (28, 28)) -> None:
        self.status = status
        self.default_ids: Iterator[int] = iter(default_ids)
        self.name_queries: list[int] = []

    def permission_status(self) -> int:
        return self.status

    def default_input_id(self) -> int:
        return next(self.default_ids)

    def input_name(self, object_id: int) -> str:
        self.name_queries.append(object_id)
        return "MacBook Microphone"


@pytest.mark.parametrize(
    ("native", "permission"),
    [
        (0, MicrophonePermission.NOT_DETERMINED),
        (1, MicrophonePermission.RESTRICTED),
        (2, MicrophonePermission.DENIED),
        (3, MicrophonePermission.AUTHORIZED),
        (99, MicrophonePermission.UNAVAILABLE),
    ],
)
def test_permission_and_device_are_separate_observations(
    native: int, permission: MicrophonePermission
) -> None:
    inspection = FakeInspection(native)
    assert diagnose_microphone(inspection) == MicrophoneDiagnostics(
        permission, DefaultInputStatus.AVAILABLE, "MacBook Microphone"
    )
    assert inspection.name_queries == [28]


def test_no_default_does_not_try_another_device() -> None:
    inspection = FakeInspection(3, (0,))
    assert diagnose_microphone(inspection) == MicrophoneDiagnostics(
        MicrophonePermission.AUTHORIZED, DefaultInputStatus.NO_DEVICE
    )
    assert inspection.name_queries == []


def test_default_change_does_not_return_the_old_name_or_retry() -> None:
    inspection = FakeInspection(3, (28, 31))
    assert diagnose_microphone(inspection) == MicrophoneDiagnostics(
        MicrophonePermission.AUTHORIZED, DefaultInputStatus.UNAVAILABLE
    )
    assert inspection.name_queries == [28]


def test_device_failure_does_not_hide_permission() -> None:
    inspection = Mock(spec=FakeInspection)
    inspection.permission_status.return_value = 2
    inspection.default_input_id.return_value = 28
    inspection.input_name.side_effect = OSError("device disappeared")
    assert diagnose_microphone(inspection) == MicrophoneDiagnostics(
        MicrophonePermission.DENIED, DefaultInputStatus.UNAVAILABLE
    )
    inspection.default_input_id.assert_called_once_with()


def test_permission_lookup_failure_does_not_hide_device() -> None:
    inspection = Mock(spec=FakeInspection)
    inspection.permission_status.side_effect = OSError("framework unavailable")
    inspection.default_input_id.return_value = 28
    inspection.input_name.return_value = "Headset Microphone"
    assert diagnose_microphone(inspection) == MicrophoneDiagnostics(
        MicrophonePermission.UNAVAILABLE, DefaultInputStatus.AVAILABLE, "Headset Microphone"
    )


def test_non_macos_does_not_load_native_frameworks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    no_native = Mock(side_effect=AssertionError("must not use macOS APIs"))
    monkeypatch.setattr(mac_audio, "_MacAudioInspection", no_native)
    assert diagnose_microphone() == MicrophoneDiagnostics(
        MicrophonePermission.UNAVAILABLE, DefaultInputStatus.UNAVAILABLE
    )
    assert diagnose_speaker() == AudioRoute(AudioDeviceStatus.UNAVAILABLE)
    no_native.assert_not_called()


@pytest.mark.parametrize(
    ("ids", "expected"),
    [
        ((28, 28), AudioRoute(AudioDeviceStatus.AVAILABLE, "Speakers Test")),
        ((28, 29), AudioRoute(AudioDeviceStatus.UNAVAILABLE)),
        ((0,), AudioRoute(AudioDeviceStatus.NO_DEVICE)),
    ],
)
def test_speaker_route_is_read_only_and_rejects_stale_default(
    ids: tuple[int, ...], expected: AudioRoute
) -> None:
    output = Mock(spec=["default_output_id", "output_name"])
    output.default_output_id.side_effect = ids
    output.output_name.return_value = "Speakers\x1bTest"
    assert diagnose_speaker(output) == expected
    if ids[0]:
        output.output_name.assert_called_once_with(ids[0])
    else:
        output.output_name.assert_not_called()
