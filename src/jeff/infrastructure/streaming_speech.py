"""Bridge a streaming local speech producer to bounded, cancellable native output."""

from collections.abc import Callable
from concurrent.futures import Executor
from queue import Empty, Full, Queue
from threading import Event
from time import monotonic
from typing import Protocol

from .mac_pcm_output import CHUNK_BYTES

_PLAYBACK_SECONDS = 45.0


class PCMOutput(Protocol):
    """Owner-loop sink for queued PCM; offer must not wait for the device."""

    @property
    def started(self) -> bool: ...

    def offer(self, pcm: bytes) -> bool: ...

    def finish(self) -> None: ...

    def pending(self) -> bool: ...

    def close(self) -> None: ...


class StreamingPlayback:
    """Download on a worker; only the owner loop can start or stop the speaker."""

    def __init__(
        self,
        worker: Executor,
        produce: Callable[[Callable[[bytes], None]], None],
        cancel: Callable[[], None],
        output: PCMOutput,
        *,
        cancelled: Event | None = None,
        cloud_attempted: Event | None = None,
    ) -> None:
        self._queue: Queue[bytes] = Queue(maxsize=8)
        self._cancel = cancel
        self._output = output
        self._deadline = monotonic() + _PLAYBACK_SECONDS
        self._stopped = cancelled if cancelled is not None else Event()
        self._cloud_attempted = cloud_attempted
        self._active_block: bytes | None = None
        self._future = worker.submit(self._run, produce)

    @property
    def started(self) -> bool:
        return self._output.started

    @property
    def cloud_attempted(self) -> bool:
        return self._cloud_attempted is not None and self._cloud_attempted.is_set()

    def _run(self, produce: Callable[[Callable[[bytes], None]], None]) -> None:
        pending = bytearray()

        def emit(chunk: bytes) -> None:
            if self._stopped.is_set():
                raise OSError("Speech playback canceled")
            if len(chunk) > 8192:
                raise OSError("Oversized speech output chunk")
            pending.extend(chunk)
            while len(pending) >= CHUNK_BYTES:
                self._put(bytes(pending[:CHUNK_BYTES]))
                del pending[:CHUNK_BYTES]

        if self._stopped.is_set():
            return
        produce(emit)
        if len(pending) % 2:
            raise OSError("Misaligned speech output stream")
        if pending:
            self._put(bytes(pending))

    def _put(self, block: bytes) -> None:
        while not self._stopped.is_set():
            try:
                self._queue.put(block, timeout=0.1)
                return
            except Full:
                continue
        raise OSError("Speech playback canceled")

    def done(self) -> bool:
        """Poll without waiting for the provider or output device."""
        if self._stopped.is_set():
            return True
        if monotonic() >= self._deadline:
            raise OSError("Local streamed playback deadline expired")
        complete = self._future.done()
        if complete:
            self._future.result()
        if not self.started and not complete and self._queue.qsize() < 2:
            return False  # Prime two blocks to cover the owner loop's poll interval.
        for _ in range(4):
            if self._active_block is None:
                try:
                    self._active_block = self._queue.get_nowait()
                except Empty:
                    break
            if not self._output.offer(self._active_block):
                break
            self._active_block = None
        if complete and self._active_block is None and self._queue.empty():
            self._output.finish()
            if not self._output.pending():
                self.stop()
                return True
        return False

    def stop(self) -> None:
        """Discard queued audio and synchronously close output before a future hold."""
        if not self._stopped.is_set():
            self._stopped.set()
            if not self._future.cancel() and not self._future.done():
                self._cancel()
        self._active_block = None
        while True:
            try:
                self._queue.get_nowait()
            except Empty:
                break
        self._output.close()
