"""Capture ownership and activity tests with no macOS audio calls.

Fake queue callbacks exercise the stop boundary without claiming physical
capture closure or guaranteeing native callback timing.
"""

import ctypes as c
import sys
from collections.abc import Callable
from unittest.mock import Mock

import pytest

from jeff.application.voice_capture import CaptureEvent
from jeff.infrastructure import mac_audio, mac_audio_capture
from jeff.infrastructure.mac_audio_capture import (
    CaptureUnavailable,
    InputDevice,
    MicrophoneCapture,
    _status,
)


class FakeInspection:
    status = 3
    object_id = 28
    uid = "built-in"
    alive = True

    def permission_status(self) -> int:
        return self.status

    def default_input_id(self) -> int:
        return self.object_id

    def input_uid(self, object_id: int) -> str:
        assert object_id == self.object_id
        return self.uid

    def input_alive(self, object_id: int) -> bool:
        assert object_id == self.object_id
        return self.alive


class FakeQueue:
    device: InputDevice | None = None
    marks = -80.0
    level_reads = 0
    started = False
    close_calls = 0
    fail_start = False
    fail_close = False

    def __init__(self) -> None:
        self.on_prepare: Callable[[], object] = lambda: None
        self.on_close: Callable[[], object] = lambda: None

    def prepare(self, device: InputDevice) -> None:
        self.device = device
        self.on_prepare()

    def start(self) -> None:
        self.started = True
        if self.fail_start:
            raise OSError("Start acknowledgement lost")

    def level_db(self) -> float:
        self.level_reads += 1
        return self.marks

    def close(self) -> None:
        self.close_calls += 1
        self.on_close()
        if self.fail_close:
            raise OSError("Stop unconfirmed")
        self.started = False


class Rig:
    def __init__(self) -> None:
        self.now = 0.0
        self.inspection = FakeInspection()
        self.next_queue = FakeQueue()
        self.queues: list[FakeQueue] = []
        self.capture = MicrophoneCapture(self.inspection, self.allocate, lambda: self.now)

    def allocate(self) -> FakeQueue:
        queue = self.next_queue
        self.queues.append(queue)
        self.next_queue = FakeQueue()
        return queue


@pytest.mark.parametrize("rate", [44_100.0, 48_000.0, 0.0, -1.0, float("nan"), float("inf")])
def test_queue_creation_uses_selected_devices_nominal_rate(
    monkeypatch: pytest.MonkeyPatch, rate: float
) -> None:
    def read_property(object_id: int, selector: bytes, output: c.c_double) -> None:
        assert (object_id, selector) == (28, b"nsrt")
        output.value = rate

    monkeypatch.setattr(mac_audio, "_read_property", read_property)
    monkeypatch.setattr(sys, "platform", "darwin")
    api = Mock()
    api.AudioQueueNewInput.return_value = -50  # Stop at the call boundary; no native audio.
    monkeypatch.setattr(mac_audio_capture, "_audio_toolbox", lambda: api)
    queue = mac_audio_capture._AudioQueue()
    if rate in (44_100.0, 48_000.0):
        with pytest.raises(CaptureUnavailable, match="Create input queue"):
            queue.prepare(InputDevice(28, "built-in"))
        api.AudioQueueNewInput.assert_called_once()
        fmt = c.cast(
            api.AudioQueueNewInput.call_args.args[0], c.POINTER(mac_audio_capture._PCMFormat)
        ).contents
        assert fmt.rate == rate
    else:
        with pytest.raises(CaptureUnavailable, match="invalid nominal sample rate"):
            queue.prepare(InputDevice(28, "built-in"))
        api.AudioQueueNewInput.assert_not_called()


def test_native_callback_buffers_only_opted_in_pcm_and_ignores_stop_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    api = Mock()
    api.AudioQueueEnqueueBuffer.return_value = 0
    monkeypatch.setattr(mac_audio_capture, "_audio_toolbox", lambda: api)
    queue = mac_audio_capture._AudioQueue(retain_audio=True)
    queue._rate = 48_000
    queue._queue = c.c_void_p(1)
    queue._accepting = True
    sample = c.create_string_buffer(b"\x03\x00")
    packet = mac_audio_capture._Buffer(2, c.addressof(sample), 2)
    queue._consume(0, 1, c.addressof(packet), 0, 0, 0)
    assert queue.take_audio() is None

    def callback_during_stop(*args: object) -> int:
        queue._consume(0, 1, c.addressof(packet), 0, 0, 0)
        return 0

    api.AudioQueueStop.side_effect = callback_during_stop
    api.AudioQueueDispose.return_value = 0
    queue.close()
    api.AudioQueueEnqueueBuffer.assert_called_once()
    assert queue.take_audio() == (48_000, b"\x03\x00")
    queue.discard_audio()
    assert queue.take_audio() is None


def test_external_detector_replaces_level_gate_and_fails_closed() -> None:
    rig = Rig()
    detector = Mock(side_effect=[False, False, True, OSError("detector lost")])
    capture = MicrophoneCapture(
        rig.inspection, rig.allocate, lambda: rig.now, speech_activity=detector
    )
    assert capture.press() is CaptureEvent.OPENED
    rig.queues[-1].marks = -10.0
    assert capture.poll() is None
    assert capture.poll() is None
    assert capture.deadline == 5.0  # Loud levels no longer count as speech.
    assert capture.poll() is None
    assert capture.deadline == 30.0
    assert capture.poll() is CaptureEvent.OWNERSHIP_LOST
    assert not capture.capture_may_be_open and rig.queues[-1].close_calls == 1


def test_permission_denial_never_allocates_queue() -> None:
    rig = Rig()
    rig.inspection.status = 2
    assert rig.capture.press() is CaptureEvent.OPEN_FAILED
    assert rig.queues == []
    assert not rig.capture.capture_may_be_open
    assert rig.capture.open_failure == "check permission and default input"


def test_startup_status_reports_stage_and_code_not_raw_exception() -> None:
    rig = Rig()
    rig.next_queue.on_prepare = lambda: _status(-50, "Bind input device")
    assert rig.capture.press() is CaptureEvent.OPEN_FAILED
    assert rig.capture.open_failure == "prepare input queue — Bind input device (OSStatus -50)"
    assert rig.capture.release() is None
    assert rig.capture.press() is CaptureEvent.OPENED
    assert rig.capture.open_failure is None


def test_release_closes_pinned_queue_before_reporting_completion() -> None:
    rig = Rig()
    assert rig.capture.press() is CaptureEvent.OPENED
    queue = rig.queues[-1]
    assert queue.device == InputDevice(28, "built-in")
    results: list[CaptureEvent | None] = []
    queue.on_close = lambda: results.append(rig.capture.poll())
    assert rig.capture.release() is CaptureEvent.RELEASED
    assert results == [None] and queue.level_reads == 0
    assert not queue.started and queue.close_calls == 1


@pytest.mark.parametrize("loss", ["route", "uid", "removed", "permission"])
def test_loss_closes_without_switching_in_the_same_hold(loss: str) -> None:
    rig = Rig()
    assert rig.capture.press() is CaptureEvent.OPENED
    if loss == "route":
        rig.inspection.object_id = 31
    elif loss == "uid":
        rig.inspection.uid = "reused-object-id"
    elif loss == "removed":
        rig.inspection.alive = False
    else:
        rig.inspection.status = 2
    assert rig.capture.poll() is CaptureEvent.OWNERSHIP_LOST
    assert not rig.capture.capture_may_be_open
    assert rig.queues[-1].close_calls == 1 and rig.queues[-1].level_reads == 0
    assert rig.capture.press() is None
    assert len(rig.queues) == 1
    assert rig.capture.release() is None
    rig.inspection.alive = True
    rig.inspection.status = 3
    assert rig.capture.press() is CaptureEvent.OPENED
    assert rig.queues[-1].device == InputDevice(rig.inspection.object_id, rig.inspection.uid)


def test_route_change_detected_on_release_prevents_normal_handoff() -> None:
    rig = Rig()
    assert rig.capture.press() is CaptureEvent.OPENED
    rig.inspection.object_id = 31
    assert rig.capture.release() is CaptureEvent.OWNERSHIP_LOST
    assert rig.queues[-1].close_calls == 1


def test_route_change_before_start_closes_without_starting() -> None:
    rig = Rig()
    queue = rig.next_queue
    queue.on_prepare = lambda: setattr(rig.inspection, "object_id", 31)
    assert rig.capture.press() is CaptureEvent.OPEN_FAILED
    assert not queue.started and queue.close_calls == 1


def test_partial_start_is_closed_before_reporting_open_failure() -> None:
    rig = Rig()
    queue = rig.next_queue
    queue.fail_start = True
    assert rig.capture.press() is CaptureEvent.OPEN_FAILED
    assert not queue.started and queue.close_calls == 1
    assert not rig.capture.capture_may_be_open


def test_unconfirmed_start_cleanup_blocks_reopen_and_preserves_handle() -> None:
    rig = Rig()
    queue = rig.next_queue
    queue.fail_start = queue.fail_close = True
    assert rig.capture.press() is CaptureEvent.CLOSE_UNCONFIRMED
    assert queue.started and rig.capture.capture_may_be_open
    assert rig.capture.release() is None
    assert rig.capture.press() is None
    assert rig.queues == [queue]
    queue.fail_close = False
    assert rig.capture.shutdown() is CaptureEvent.SHUTDOWN
    assert not queue.started and queue.close_calls == 2


def test_two_consecutive_activity_samples_preserve_hard_limit() -> None:
    rig = Rig()
    assert rig.capture.press() is CaptureEvent.OPENED
    queue = rig.queues[-1]
    assert rig.capture.deadline == 5.0
    queue.marks = -10.0
    assert rig.capture.poll() is None
    assert rig.capture.deadline == 5.0
    queue.marks = -80.0
    assert rig.capture.poll() is None
    queue.marks = -10.0
    assert rig.capture.poll() is None
    assert rig.capture.deadline == 5.0
    assert rig.capture.poll() is None
    assert rig.capture.deadline == 30.0
    rig.now = 30.0
    assert rig.capture.poll() is CaptureEvent.HOLD_LIMIT
    assert not rig.capture.capture_may_be_open


def test_silence_times_out_without_using_a_late_level() -> None:
    rig = Rig()
    assert rig.capture.press() is CaptureEvent.OPENED
    rig.now = 5.0
    assert rig.capture.poll() is CaptureEvent.NO_SPEECH
    assert rig.queues[-1].level_reads == 0
    assert not rig.capture.capture_may_be_open
