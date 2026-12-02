"""Owned macOS input; never prompt for microphone permission.

Capture-only callers discard PCM. The speech proof can take bounded in-memory
PCM once, only after normal release and confirmed disposal of the owned queue.
"""

import ctypes as c
import math
import sys
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Protocol

from jeff.application.voice_capture import (
    MAX_HOLD_SECONDS,
    CaptureEvent,
    CaptureStartUnconfirmed,
    HoldToTalk,
)

from .mac_audio import _framework, _MacAudioInspection

_AUTHORIZED = 3  # AVAuthorizationStatusAuthorized
_ACTIVITY_DB = -40.0  # Provisional level gate, not a speech classifier.
_ACTIVITY_SAMPLES = 2


class CaptureUnavailable(OSError):
    """The selected input cannot be safely used."""


class _QueueStatusError(CaptureUnavailable):
    def __init__(self, operation: str, code: int) -> None:
        super().__init__(operation)
        self.operation = operation
        self.code = code


@dataclass(frozen=True)
class InputDevice:
    """Pin the route ID and stable UID for the lifetime of a hold."""

    object_id: int
    uid: str


class InputInspection(Protocol):
    """Read permission and ownership facts without opening a stream."""

    def permission_status(self) -> int: ...

    def default_input_id(self) -> int: ...

    def input_uid(self, object_id: int) -> str: ...

    def input_alive(self, object_id: int) -> bool: ...


class InputQueue(Protocol):
    """An input queue with explicit prepare, start and close operations."""

    def prepare(self, device: InputDevice) -> None: ...

    def start(self) -> None: ...

    def level_db(self) -> float: ...

    def close(self) -> None: ...


class MicrophoneCapture:
    """Drive one hold on a serialized loop with frequent polls and deadline ticks.

    The caller must wire key edges, ownership loss, and shutdown. Polls check
    the input and permission before using activity, and release rechecks them
    before reporting a normal handoff. Native callbacks never call the controller.
    """

    def __init__(
        self,
        inspection: InputInspection | None = None,
        queue_factory: Callable[[], InputQueue] | None = None,
        clock: Callable[[], float] = monotonic,
        *,
        retain_audio: bool = False,
        speech_activity: Callable[[], bool] | None = None,
    ) -> None:
        self._inspection = inspection if inspection is not None else _MacAudioInspection()
        if retain_audio and queue_factory is not None:
            raise ValueError("PCM handoff requires the owned macOS queue")
        self._queue_factory = queue_factory if queue_factory is not None else self._make_queue
        self._retain_audio = retain_audio
        self._speech_activity = speech_activity
        self._pcm_queue: _AudioQueue | None = None
        self._released_audio: tuple[int, bytes] | None = None
        self._capture_id = 0
        self._device: InputDevice | None = None
        self._queue: InputQueue | None = None
        self._active_levels = 0
        self.open_failure: str | None = None
        self._control = HoldToTalk(self._open, clock)

    @property
    def capture_may_be_open(self) -> bool:
        return self._control.capture_may_be_open

    @property
    def deadline(self) -> float | None:
        return self._control.deadline

    def press(self, *, repeated: bool = False) -> CaptureEvent | None:
        self._released_audio = None
        event = self._control.press(repeated=repeated)
        if event is not None and event is not CaptureEvent.OPENED:
            self._discard_pcm()
        return event

    def release(self) -> CaptureEvent | None:
        device = self._device
        released = self._control.release()
        self._released_audio = None
        if released is CaptureEvent.RELEASED and not self._still_selected(device):
            released = CaptureEvent.OWNERSHIP_LOST
        if released is CaptureEvent.RELEASED and self._pcm_queue is not None:
            self._released_audio = self._pcm_queue.take_audio()
        self._discard_pcm()
        return released

    def preview_audio(self) -> tuple[int, bytes] | None:
        queue = self._pcm_queue
        return queue.preview_audio() if queue is not None else None

    def take_audio(self) -> tuple[int, bytes] | None:
        """Take the buffered utterance once, after a confirmed normal release only."""
        result, self._released_audio = self._released_audio, None
        return result

    def _make_queue(self) -> InputQueue:
        queue = _AudioQueue(retain_audio=self._retain_audio)
        if self._retain_audio:
            self._pcm_queue = queue
        return queue

    def _discard_pcm(self) -> None:
        if self._pcm_queue is not None:
            self._pcm_queue.discard_audio()
            self._pcm_queue = None

    def ownership_lost(self) -> CaptureEvent | None:
        try:
            return self._control.ownership_lost()
        finally:
            self._discard_pcm()
            self._released_audio = None

    def ownership_restored(self) -> None:
        self._control.ownership_restored()

    def shutdown(self) -> CaptureEvent | None:
        try:
            return self._control.shutdown()
        finally:
            self._discard_pcm()
            self._released_audio = None

    def poll(self) -> CaptureEvent | None:
        queue = self._queue
        if queue is None:
            return None
        expired = self._control.tick()
        if expired is not None:
            self._discard_pcm()
            return expired
        if not self._still_selected(self._device):
            return self._input_lost()
        try:
            level = queue.level_db()
            if not math.isfinite(level):
                raise CaptureUnavailable("Invalid microphone level")
            if self._speech_activity is None:
                self._active_levels = self._active_levels + 1 if level >= _ACTIVITY_DB else 0
                detected = self._active_levels >= _ACTIVITY_SAMPLES
            else:
                detected = self._speech_activity()
        except OSError:
            return self._input_lost()
        if detected:
            event = self._control.speech_detected(self._capture_id)
        else:
            event = self._control.tick()
        if event is not None:
            self._discard_pcm()
        return event

    def _current_device(self) -> InputDevice:
        inspection = self._inspection
        if inspection.permission_status() != _AUTHORIZED:
            raise CaptureUnavailable("Microphone permission is not authorized")
        object_id = inspection.default_input_id()
        if not object_id or not inspection.input_alive(object_id):
            raise CaptureUnavailable("System Default microphone unavailable")
        uid = inspection.input_uid(object_id)
        if not uid or inspection.default_input_id() != object_id:
            raise CaptureUnavailable("System Default microphone changed")
        return InputDevice(object_id, uid)

    def _input_lost(self) -> CaptureEvent | None:
        event = self.ownership_lost()
        # A fresh press may resolve a different input, but restoration never clears the held latch.
        self._control.ownership_restored()
        return event

    def _still_selected(self, device: InputDevice | None) -> bool:
        try:
            return device is not None and self._current_device() == device
        except (OSError, LookupError, UnicodeError):
            return False

    def _open(self, capture_id: int) -> "_OwnedInput":
        self.open_failure = None
        stage = "check permission and default input"
        owned = None
        try:
            device = self._current_device()
            stage = "load input queue API"
            queue = self._queue_factory()
            owned = _OwnedInput(queue, self._detach)
            stage = "prepare input queue"
            queue.prepare(device)
            stage = "recheck permission and default input before start"
            if self._current_device() != device:
                raise CaptureUnavailable("System Default microphone changed before start")
            stage = "start input queue"
            queue.start()
            stage = "recheck permission and default input after start"
            if self._current_device() != device:
                raise CaptureUnavailable("System Default microphone changed during start")
        except Exception as error:
            detail = (
                f" — {error.operation} (OSStatus {error.code})"
                if isinstance(error, _QueueStatusError)
                else ""
            )
            self.open_failure = stage + detail
            if owned is not None:
                try:
                    owned.close()
                except Exception as cleanup_error:
                    raise CaptureStartUnconfirmed(owned) from cleanup_error
            raise
        self._capture_id = capture_id
        self._device, self._queue = device, queue
        self._active_levels = 0
        return owned

    def _detach(self) -> None:
        self._queue, self._device = None, None


class _OwnedInput:
    def __init__(self, queue: InputQueue, detach: Callable[[], None]) -> None:
        self._queue, self._detach = queue, detach

    def close(self) -> None:
        # Hide the stream from future polls before native stop can deliver callbacks.
        self._detach()
        self._queue.close()


_Pointer = c.c_void_p
_UInt = c.c_uint32
_InputCallback = c.CFUNCTYPE(None, _Pointer, _Pointer, _Pointer, _Pointer, _UInt, _Pointer)


class _PCMFormat(c.Structure):
    _fields_ = [("rate", c.c_double)] + [
        (field, _UInt)
        for field in (
            "format",
            "flags",
            "bytes_per_packet",
            "frames_per_packet",
            "bytes_per_frame",
            "channels",
            "bits_per_channel",
            "reserved",
        )
    ]


class _Buffer(c.Structure):
    _fields_ = [("capacity", _UInt), ("data", _Pointer), ("size", _UInt)]


class _Meter(c.Structure):
    _fields_ = [("average", c.c_float), ("peak", c.c_float)]


def _status(code: int, operation: str) -> None:
    if code:
        raise _QueueStatusError(operation, code)


def _audio_toolbox() -> c.CDLL:
    api = _framework("AudioToolbox")
    ptr, uint = _Pointer, _UInt
    signatures: tuple[tuple[c._NamedFuncPointer, list[type[c._CDataType]]], ...] = (
        (
            api.AudioQueueNewInput,
            [c.POINTER(_PCMFormat), _InputCallback, ptr, ptr, ptr, uint, c.POINTER(ptr)],
        ),
        (api.AudioQueueSetProperty, [ptr, uint, ptr, uint]),
        (api.AudioQueueGetProperty, [ptr, uint, ptr, c.POINTER(uint)]),
        (api.AudioQueueAllocateBuffer, [ptr, uint, c.POINTER(ptr)]),
        (api.AudioQueueEnqueueBuffer, [ptr, ptr, uint, ptr]),
        (api.AudioQueueStart, [ptr, ptr]),
        (api.AudioQueueStop, [ptr, c.c_bool]),
        (api.AudioQueueDispose, [ptr, c.c_bool]),
    )
    for function, arguments in signatures:
        function.argtypes = arguments
        function.restype = c.c_int32
    return api


_stranded_queue: "_AudioQueue | None" = None


class _AudioQueue:
    def __init__(self, *, retain_audio: bool = False) -> None:
        self._pcm = bytearray() if retain_audio else None
        self._rate = 0
        self.nominal_sample_rate = 0.0
        self._pcm_invalid = False
        if _stranded_queue is not None:
            raise CaptureUnavailable("Previous input queue disposal is unconfirmed")
        if sys.platform != "darwin":
            raise CaptureUnavailable("Microphone capture requires macOS")
        self._api = _audio_toolbox()
        self._queue = _Pointer()
        self._callback = _InputCallback(self._consume)
        self._lock = Lock()
        self._accepting = False
        self._enqueue_failed = False

    def prepare(self, device: InputDevice) -> None:
        rate = _MacAudioInspection().nominal_sample_rate(device.object_id)
        self.nominal_sample_rate = rate
        if not math.isfinite(rate) or rate <= 0:
            raise CaptureUnavailable("Selected input returned an invalid nominal sample rate")
        self._rate = int(rate) if rate.is_integer() else 0
        if self._pcm is not None and not 8_000 <= self._rate <= 192_000:
            raise CaptureUnavailable("Unsupported nominal sample rate for speech")
        # Mono signed packed 16-bit PCM at the selected input's nominal rate.
        fmt = _PCMFormat(rate, int.from_bytes(b"lpcm"), 12, 2, 1, 2, 1, 16, 0)
        _status(
            self._api.AudioQueueNewInput(
                c.byref(fmt), self._callback, None, None, None, 0, c.byref(self._queue)
            ),
            "Create input queue",
        )
        if not self._queue.value:
            raise CaptureUnavailable("Missing input queue")
        self._pin_device(device.uid)
        metering = _UInt(1)
        self._set_property(b"aqme", metering, "Enable input level metering")
        for _ in range(3):
            buffer = _Pointer()
            _status(
                self._api.AudioQueueAllocateBuffer(self._queue, 4096, c.byref(buffer)),
                "Allocate input buffer",
            )
            if not buffer.value:
                raise CaptureUnavailable("Missing input buffer")
            _status(
                self._api.AudioQueueEnqueueBuffer(self._queue, buffer, 0, None),
                "Enqueue input buffer",
            )

    def _pin_device(self, uid: str) -> None:
        cf = _framework("CoreFoundation")
        create = cf.CFStringCreateWithCString
        create.argtypes, create.restype = [_Pointer, c.c_char_p, _UInt], _Pointer
        release = cf.CFRelease
        release.argtypes, release.restype = [_Pointer], None
        uid_ref = _Pointer(create(None, uid.encode("utf-8"), 0x08000100))
        if not uid_ref.value:
            raise CaptureUnavailable("Could not encode input device UID")
        try:
            self._set_property(b"aqcd", uid_ref, "Bind input device")
        finally:
            release(uid_ref)

    def _set_property(self, selector: bytes, value: _Pointer | _UInt, operation: str) -> None:
        _status(
            self._api.AudioQueueSetProperty(
                self._queue, int.from_bytes(selector), c.byref(value), c.sizeof(value)
            ),
            operation,
        )

    def start(self) -> None:
        with self._lock:
            self._accepting = True
        _status(self._api.AudioQueueStart(self._queue, None), "Start input queue")

    def _consume(
        self,
        _context: int,
        queue: int,
        buffer: int,
        _timestamp: int,
        _packet_count: int,
        _packets: int,
    ) -> None:
        # No PCM leaves the OS-owned buffers. Stop first disables recycling, then
        # releases the lock before asking the OS to drain callback invocations.
        with self._lock:
            if not self._accepting:
                return
            if self._pcm is not None and not self._pcm_invalid:
                packet = c.cast(buffer, c.POINTER(_Buffer)).contents
                if (
                    not packet.data
                    or packet.size > packet.capacity
                    or packet.size % 2
                    or len(self._pcm) + packet.size > int(2 * self._rate * MAX_HOLD_SECONDS)
                ):
                    self._pcm.clear()
                    self._pcm_invalid = True
                else:
                    self._pcm.extend(c.string_at(packet.data, packet.size))
            if self._api.AudioQueueEnqueueBuffer(queue, buffer, 0, None):
                self._enqueue_failed = True
                self._accepting = False

    def preview_audio(self) -> tuple[int, bytes] | None:
        """Copy at most four seconds for a local preview while the stream is active."""
        with self._lock:
            if self._accepting and self._pcm and not (self._pcm_invalid or self._enqueue_failed):
                return self._rate, bytes(self._pcm[: 8 * self._rate])
            return None

    def take_audio(self) -> tuple[int, bytes] | None:
        with self._lock:
            if (
                not self._queue.value
                and self._pcm
                and not (self._pcm_invalid or self._enqueue_failed)
            ):
                return self._rate, bytes(self._pcm)
            return None

    def discard_audio(self) -> None:
        with self._lock:
            self._pcm = None

    def level_db(self) -> float:
        with self._lock:
            if self._enqueue_failed or not self._accepting:
                raise CaptureUnavailable("Input buffer recycling stopped")
        running = _UInt()
        self._get_property(b"aqrn", running)
        if running.value != 1:
            raise CaptureUnavailable("Input queue stopped unexpectedly")
        meter = _Meter()
        self._get_property(b"aqmd", meter)
        average: float = meter.average  # ctypes exposes the c_float field as a Python float.
        return average

    def _get_property(self, selector: bytes, output: _UInt | _Meter) -> None:
        size = _UInt(c.sizeof(output))
        _status(
            self._api.AudioQueueGetProperty(
                self._queue, int.from_bytes(selector), c.byref(output), c.byref(size)
            ),
            "Read input queue property",
        )
        if size.value != c.sizeof(output):
            raise CaptureUnavailable("Unexpected input queue property size")

    def close(self) -> None:
        global _stranded_queue
        with self._lock:
            self._accepting = False
        if self._queue.value:
            self._api.AudioQueueStop(self._queue, True)
            # A failed Stop is not conclusive, but successful synchronous Dispose
            # confirms the owned queue and its callbacks are gone.
            result = self._api.AudioQueueDispose(self._queue, True)
            if result:
                _stranded_queue = self  # Keep the native callback alive until confirmed disposal.
                _status(result, "Dispose input queue")
            self._queue = _Pointer()
            if _stranded_queue is self:
                _stranded_queue = None
