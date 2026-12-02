"""Bounded native playback of mono signed 16-bit PCM at Ollama's 24 kHz."""

import ctypes as c
import sys
from threading import Lock

from .mac_audio import _framework
from .mac_audio_capture import _Buffer, _PCMFormat

CHUNK_BYTES = 4096
_POOL = 4
_Ptr = c.c_void_p
_UInt = c.c_uint32
_Callback = c.CFUNCTYPE(None, _Ptr, _Ptr, _Ptr)
_unconfirmed_player: "MacPCMOutput | None" = None


def _api() -> c.CDLL:
    api = _framework("AudioToolbox")
    definitions: tuple[tuple[c._NamedFuncPointer, list[type[c._CDataType]]], ...] = (
        (
            api.AudioQueueNewOutput,
            [c.POINTER(_PCMFormat), _Callback, _Ptr, _Ptr, _Ptr, _UInt, c.POINTER(_Ptr)],
        ),
        (api.AudioQueueAllocateBuffer, [_Ptr, _UInt, c.POINTER(_Ptr)]),
        (api.AudioQueueEnqueueBuffer, [_Ptr, _Ptr, _UInt, _Ptr]),
        (api.AudioQueueGetProperty, [_Ptr, _UInt, _Ptr, c.POINTER(_UInt)]),
        (api.AudioQueueStart, [_Ptr, _Ptr]),
        (api.AudioQueueStop, [_Ptr, c.c_bool]),
        (api.AudioQueueDispose, [_Ptr, c.c_bool]),
    )
    for function, args in definitions:
        function.argtypes = args
        function.restype = c.c_int32
    return api


def _check(result: int) -> None:
    if result:
        raise OSError(f"Speech output queue failed (OSStatus {result})")


class MacPCMOutput:
    """Own a four-buffer output pool; the callback only marks completed buffers."""

    def __init__(self) -> None:
        if sys.platform != "darwin" or _unconfirmed_player is not None:
            raise OSError("Native speech output is unavailable")
        self._api = _api()
        self._queue = _Ptr()
        self._lock = Lock()
        self._free: list[int] = []
        self._inflight: set[int] = set()
        self._active = False
        self._draining = False
        self._callback = _Callback(self._played)

    def _open(self) -> None:
        fmt = _PCMFormat(24_000.0, int.from_bytes(b"lpcm"), 12, 2, 1, 2, 1, 16, 0)
        _check(
            self._api.AudioQueueNewOutput(
                c.byref(fmt), self._callback, None, None, None, 0, c.byref(self._queue)
            )
        )
        if not self._queue.value:
            raise OSError("No native speech output queue was returned")
        for _ in range(_POOL):
            ref = _Ptr()
            _check(self._api.AudioQueueAllocateBuffer(self._queue, CHUNK_BYTES, c.byref(ref)))
            if ref.value is None:
                raise OSError("No speech output buffer was returned")
            self._free.append(ref.value)

    @property
    def started(self) -> bool:
        return self._active

    def offer(self, pcm: bytes) -> bool:
        """Enqueue one aligned block without waiting for device callbacks."""
        if not pcm or len(pcm) > CHUNK_BYTES or len(pcm) % 2:
            raise OSError("Invalid speech output block")
        if not self._queue.value:
            self._open()
        with self._lock:
            if not self._free:
                return False
            ref = self._free.pop()
            self._inflight.add(ref)
        target = c.cast(ref, c.POINTER(_Buffer)).contents
        if not target.data or len(pcm) > target.capacity:
            raise OSError("Native speech output buffer is invalid")
        c.memmove(target.data, pcm, len(pcm))
        target.size = len(pcm)
        _check(self._api.AudioQueueEnqueueBuffer(self._queue, ref, 0, None))
        if not self._active:
            _check(self._api.AudioQueueStart(self._queue, None))
            self._active = True
        return True

    def finish(self) -> None:
        if self._queue.value and not self._draining:
            _check(self._api.AudioQueueStop(self._queue, False))
            self._draining = True

    def pending(self) -> bool:
        if self._draining:
            running = _UInt()
            size = _UInt(c.sizeof(running))
            _check(
                self._api.AudioQueueGetProperty(
                    self._queue, int.from_bytes(b"aqrn"), c.byref(running), c.byref(size)
                )
            )
            if size.value != c.sizeof(running) or running.value not in (0, 1):
                raise OSError("Speech output state unavailable")
            if running.value == 1:
                return True
        with self._lock:
            return bool(self._inflight)

    def _played(self, _context: int, _queue: int, buffer: int) -> None:
        with self._lock:
            if buffer in self._inflight:
                self._inflight.remove(buffer)
                self._free.append(buffer)

    def close(self) -> None:
        global _unconfirmed_player
        if self._queue.value:
            self._api.AudioQueueStop(self._queue, True)
            result = self._api.AudioQueueDispose(self._queue, True)
            if result:
                _unconfirmed_player = self
                _check(result)
            self._queue = _Ptr()
            self._free.clear()
            self._inflight.clear()
            if _unconfirmed_player is self:
                _unconfirmed_player = None
        self._active = False
