"""Fake network and output prove streamed delivery and stopped-voice boundaries."""

from __future__ import annotations

import ctypes as c
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest

from jeff.infrastructure import mac_pcm_output
from jeff.infrastructure.mac_audio_capture import _Buffer
from jeff.infrastructure.mac_pcm_output import CHUNK_BYTES
from jeff.infrastructure.streaming_speech import StreamingPlayback


class Output:
    def __init__(self) -> None:
        self.started = False
        self.busy = False
        self.draining = False
        self.blocks: list[bytes] = []
        self.closed = 0

    def offer(self, pcm: bytes) -> bool:
        self.started = self.busy = True
        self.blocks.append(pcm)
        return True

    def pending(self) -> bool:
        return self.busy

    def finish(self) -> None:
        self.draining = True

    def close(self) -> None:
        self.closed += 1
        self.busy = False


def test_playback_starts_before_provider_finishes_and_drains_final_audio() -> None:
    first_chunks, finish = Event(), Event()

    def generate(emit: Callable[[bytes], None]) -> None:
        emit(bytes(CHUNK_BYTES + 1))
        emit(bytes(CHUNK_BYTES - 1))
        first_chunks.set()
        assert finish.wait(3)
        emit(b"\x03\x00")

    output = Output()
    with ThreadPoolExecutor(max_workers=1) as worker:
        play = StreamingPlayback(worker, generate, finish.set, output)
        try:
            assert first_chunks.wait(2)
            assert not play.done() and play.started
            assert output.blocks == [bytes(CHUNK_BYTES)] * 2
            assert not output.draining and not play._future.done()
            finish.set()
            play._future.result(timeout=2)
            assert not play.done() and output.blocks[-1] == b"\x03\x00" and output.draining
            output.busy = False
            assert play.done() and output.closed == 1
        finally:
            finish.set()


def test_stop_cancels_producer_disposes_output_and_drops_late_pcm() -> None:
    first_chunks, finish = Event(), Event()

    def generate(emit: Callable[[bytes], None]) -> None:
        emit(bytes(CHUNK_BYTES * 2))
        first_chunks.set()
        assert finish.wait(3)
        emit(b"\x01\x00")

    output = Output()
    with ThreadPoolExecutor(max_workers=1) as worker:
        play = StreamingPlayback(worker, generate, finish.set, output)
        try:
            assert first_chunks.wait(2)
            assert not play.done() and play.started
            play.stop()
            with pytest.raises(OSError, match="canceled"):
                play._future.result(timeout=2)
            assert play.done() and output.closed == 1 and len(output.blocks) == 2
        finally:
            finish.set()


def test_native_output_queue_aligns_pcm_and_confirms_disposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = Mock()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(mac_pcm_output, "_api", lambda: api)
    data = [c.create_string_buffer(CHUNK_BYTES) for _ in range(4)]
    buffers = [_Buffer(CHUNK_BYTES, c.addressof(block), 0) for block in data]
    names = iter(c.addressof(buffer) for buffer in buffers)

    def new(
        _format: c._CArgObject,
        _callback: object,
        _context: None,
        _loop: None,
        _mode: None,
        _flags: int,
        queue: c._CArgObject,
    ) -> int:
        c.cast(queue, c.POINTER(c.c_void_p)).contents.value = 12
        return 0

    def allocate(_queue: c.c_void_p, _size: int, buffer: c._CArgObject) -> int:
        c.cast(buffer, c.POINTER(c.c_void_p)).contents.value = next(names)
        return 0

    api.AudioQueueNewOutput.side_effect = new
    api.AudioQueueAllocateBuffer.side_effect = allocate
    api.AudioQueueEnqueueBuffer.return_value = 0
    api.AudioQueueStart.return_value = 0
    api.AudioQueueStop.return_value = 0
    api.AudioQueueDispose.return_value = 0
    api.AudioQueueGetProperty.return_value = 0
    player = mac_pcm_output.MacPCMOutput()
    assert player.offer(b"\x07\x00") and player.started
    assert buffers[-1].size == 2 and data[-1].raw[:2] == b"\x07\x00"
    buffer_ref = api.AudioQueueEnqueueBuffer.call_args.args[1]
    player._played(0, 12, buffer_ref)
    player.finish()
    assert not player.pending()
    assert api.AudioQueueStop.call_args.args[1] is False
    player.close()
    assert api.AudioQueueStop.call_args.args[1] is True
    api.AudioQueueDispose.assert_called_once()
