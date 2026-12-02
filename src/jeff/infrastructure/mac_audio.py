"""Read-only macOS microphone diagnostics; never prompt or acquire input.

Permission applies to the calling process and does not prove capture readiness.
The default input snapshot can become stale before a later hold.
"""

import ctypes as c
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

_FRAMEWORKS = "/System/Library/Frameworks"
_SYSTEM_OBJECT = 1
_UNKNOWN_OBJECT = 0
_UTF8 = 0x08000100


class MicrophonePermission(Enum):
    NOT_DETERMINED = "not_determined"
    RESTRICTED = "restricted"
    DENIED = "denied"
    AUTHORIZED = "authorized"
    UNAVAILABLE = "unavailable"


class DefaultInputStatus(Enum):
    AVAILABLE = "available"
    NO_DEVICE = "no_device"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class MicrophoneDiagnostics:
    permission: MicrophonePermission
    input_status: DefaultInputStatus
    input_name: str | None = None


class AudioInspection(Protocol):
    def permission_status(self) -> int: ...

    def default_input_id(self) -> int: ...

    def input_name(self, object_id: int) -> str: ...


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

    try:
        object_id = inspection.default_input_id()
        if object_id == _UNKNOWN_OBJECT:
            return MicrophoneDiagnostics(permission, DefaultInputStatus.NO_DEVICE)
        name = inspection.input_name(object_id)
        # A route change during inspection can make the name stale. Do not retry or guess.
        if name.strip() and inspection.default_input_id() == object_id:
            return MicrophoneDiagnostics(permission, DefaultInputStatus.AVAILABLE, name)
    except (OSError, LookupError, UnicodeError):
        pass
    return MicrophoneDiagnostics(permission, DefaultInputStatus.UNAVAILABLE)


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

    def input_name(self, object_id: int) -> str:
        return self._input_string(object_id, b"lnam")

    def input_uid(self, object_id: int) -> str:
        return self._input_string(object_id, b"uid ")

    def input_alive(self, object_id: int) -> bool:
        value = c.c_uint32()
        _read_property(object_id, b"livn", value)
        return value.value == 1

    def nominal_sample_rate(self, object_id: int) -> float:
        value = c.c_double()
        _read_property(object_id, b"nsrt", value)
        return value.value

    @staticmethod
    def _input_string(object_id: int, selector: bytes) -> str:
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
            raise OSError("Core Audio returned no input string")
        try:
            buffer = c.create_string_buffer(4096)
            if not read(ref, buffer, len(buffer), _UTF8):
                raise OSError("Could not decode input device string")
            return buffer.value.decode("utf-8")
        finally:
            release(ref)
