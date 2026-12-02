"""Read-only macOS audio defaults; never prompt, record, or play a sound.

Permission applies to the calling process. The routes may change after inspection.
"""

import ctypes as c
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from jeff.application.voice_diagnostics import AudioDeviceStatus, AudioRoute, VoiceDeviceReport
from jeff.application.voice_diagnostics import MicrophonePermission as MicrophonePermission

DefaultInputStatus = AudioDeviceStatus

_FRAMEWORKS = "/System/Library/Frameworks"
_SYSTEM_OBJECT = 1
_UNKNOWN_OBJECT = 0
_UTF8 = 0x08000100


@dataclass(frozen=True)
class MicrophoneDiagnostics:
    """Read-only microphone authorization and input-route snapshot."""

    permission: MicrophonePermission
    input_status: DefaultInputStatus
    input_name: str | None = None


class AudioInspection(Protocol):
    """Read only the calling process’s permission and the default input."""

    def permission_status(self) -> int: ...

    def default_input_id(self) -> int: ...

    def input_name(self, object_id: int) -> str: ...


class OutputInspection(Protocol):
    """Read the playback route without creating an output stream."""

    def default_output_id(self) -> int: ...

    def output_name(self, object_id: int) -> str: ...


_AUTHORIZATION_STATUSES = {
    0: MicrophonePermission.NOT_DETERMINED,
    1: MicrophonePermission.RESTRICTED,
    2: MicrophonePermission.DENIED,
    3: MicrophonePermission.AUTHORIZED,
}


def microphone_permission(read_status: Callable[[], int] | None = None) -> MicrophonePermission:
    """Check only the calling process’s authorization, without inspecting an input device."""
    if read_status is None:
        if sys.platform != "darwin":
            return MicrophonePermission.UNAVAILABLE
        read_status = _MacAudioInspection().permission_status
    try:
        return _AUTHORIZATION_STATUSES.get(read_status(), MicrophonePermission.UNAVAILABLE)
    except (LookupError, OSError):
        return MicrophonePermission.UNAVAILABLE


def diagnose_microphone(inspection: AudioInspection | None = None) -> MicrophoneDiagnostics:
    """Return a point-in-time snapshot, not capture readiness or a permission grant."""
    if inspection is None:
        if sys.platform != "darwin":
            return MicrophoneDiagnostics(
                MicrophonePermission.UNAVAILABLE, DefaultInputStatus.UNAVAILABLE
            )
        inspection = _MacAudioInspection()

    permission = microphone_permission(inspection.permission_status)
    route = _default_route(inspection.default_input_id, inspection.input_name)
    return MicrophoneDiagnostics(permission, route.status, route.name)


def diagnose_speaker(inspection: OutputInspection | None = None) -> AudioRoute:
    """Read the device used for normal playback, not the sound-effects route."""
    if inspection is None:
        if sys.platform != "darwin":
            return AudioRoute(AudioDeviceStatus.UNAVAILABLE)
        inspection = _MacAudioInspection()
    return _default_route(inspection.default_output_id, inspection.output_name)


def diagnose_voice_devices() -> VoiceDeviceReport:
    """Report defaults independently so an input failure does not hide output."""
    microphone = diagnose_microphone()
    return VoiceDeviceReport(
        AudioRoute(microphone.input_status, microphone.input_name),
        diagnose_speaker(),
        microphone.permission,
    )


def _default_route(read_id: Callable[[], int], read_name: Callable[[int], str]) -> AudioRoute:
    try:
        object_id = read_id()
        if object_id == _UNKNOWN_OBJECT:
            return AudioRoute(AudioDeviceStatus.NO_DEVICE)
        raw = read_name(object_id)
        name = "".join(ch if ch.isprintable() else " " for ch in raw[:256]).strip()
        # A route change during inspection can make the name stale. Do not retry or guess.
        if name and read_id() == object_id:
            return AudioRoute(AudioDeviceStatus.AVAILABLE, name)
    except (OSError, LookupError, UnicodeError):
        pass
    return AudioRoute(AudioDeviceStatus.UNAVAILABLE)


def _framework(name: str) -> c.CDLL:
    return c.CDLL(f"{_FRAMEWORKS}/{name}.framework/{name}")


class _PropertyAddress(c.Structure):
    _fields_ = [("selector", c.c_uint32), ("scope", c.c_uint32), ("element", c.c_uint32)]


def _read_property(
    object_id: int, selector: bytes, output: c.c_uint32 | c.c_void_p | c.c_double
) -> None:
    try:
        read = _framework("CoreAudio").AudioObjectGetPropertyData
    except AttributeError as error:
        raise OSError("Core Audio property inspection unavailable") from error
    read.argtypes = [
        c.c_uint32,
        c.POINTER(_PropertyAddress),
        c.c_uint32,
        c.c_void_p,
        c.POINTER(c.c_uint32),
        c.c_void_p,
    ]
    read.restype = c.c_int32
    address = _PropertyAddress(int.from_bytes(selector), int.from_bytes(b"glob"), 0)
    size = c.c_uint32(c.sizeof(output))
    result = read(object_id, c.byref(address), 0, None, c.byref(size), c.byref(output))
    if result != 0 or size.value != c.sizeof(output):
        raise OSError("Could not read Core Audio property")


class _MacAudioInspection:
    def permission_status(self) -> int:
        try:
            av = _framework("AVFoundation")
            media_type = c.c_void_p.in_dll(av, "AVMediaTypeAudio")
            objc = c.CDLL("/usr/lib/libobjc.A.dylib")
            get_class = objc.objc_getClass
            get_class.argtypes, get_class.restype = [c.c_char_p], c.c_void_p
            selector = objc.sel_registerName
            selector.argtypes, selector.restype = [c.c_char_p], c.c_void_p
            # On ARM64 the fixed Objective-C arguments must use the correct ABI.
            send = c.CFUNCTYPE(c.c_long, c.c_void_p, c.c_void_p, c.c_void_p)(("objc_msgSend", objc))
            device_class = get_class(b"AVCaptureDevice")
            status_method = selector(b"authorizationStatusForMediaType:")
        except (AttributeError, ValueError) as error:
            raise OSError("AVFoundation permission inspection unavailable") from error
        if not device_class or not status_method or not media_type.value:
            raise OSError("AVFoundation permission inspection unavailable")
        return int(send(device_class, status_method, media_type))

    def default_input_id(self) -> int:
        output = c.c_uint32()
        _read_property(_SYSTEM_OBJECT, b"dIn ", output)
        return output.value

    def default_output_id(self) -> int:
        output = c.c_uint32()
        _read_property(_SYSTEM_OBJECT, b"dOut", output)
        return output.value

    def input_name(self, object_id: int) -> str:
        return self._device_string(object_id, b"lnam")

    def output_name(self, object_id: int) -> str:
        return self._device_string(object_id, b"lnam")

    def input_uid(self, object_id: int) -> str:
        return self._device_string(object_id, b"uid ")

    def input_alive(self, object_id: int) -> bool:
        value = c.c_uint32()
        _read_property(object_id, b"livn", value)
        return value.value == 1

    def nominal_sample_rate(self, object_id: int) -> float:
        value = c.c_double()
        _read_property(object_id, b"nsrt", value)
        return value.value

    @staticmethod
    def _device_string(object_id: int, selector: bytes) -> str:
        try:
            cf = _framework("CoreFoundation")
            read = cf.CFStringGetCString
            read.argtypes = [c.c_void_p, c.POINTER(c.c_char), c.c_long, c.c_uint32]
            read.restype = c.c_bool
            release = cf.CFRelease
            release.argtypes, release.restype = [c.c_void_p], None
        except AttributeError as error:
            raise OSError("Core Foundation string inspection unavailable") from error
        ref = c.c_void_p()
        _read_property(object_id, selector, ref)
        if not ref.value:
            raise OSError("Core Audio returned no device string")
        try:
            buffer = c.create_string_buffer(4096)
            if not read(ref, buffer, len(buffer), _UTF8):
                raise OSError("Could not decode audio device string")
            return buffer.value.decode("utf-8")
        finally:
            release(ref)
