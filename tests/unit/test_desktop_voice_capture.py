"""Exercise capture ownership without native shortcuts or audio devices.

Use a fake clock and explicit key edges to test expiry, rearm, stale speech
callbacks, and uncertainty without waiting on wall time.
"""

import pytest

from jeff.application.voice_capture import CaptureEvent, HoldToTalk


class FakeMicrophone:
    def __init__(self) -> None:
        self.now = 0.0
        self.open_delay = 0.0
        self.active = False
        self.fail_open = False
        self.fail_close = False
        self.opens: list[int] = []
        self.closes = 0
        self.control = HoldToTalk(self.open, lambda: self.now)

    def open(self, capture_id: int) -> "FakeMicrophone":
        assert not self.active
        self.opens.append(capture_id)
        if self.fail_open:
            raise OSError("input unavailable")
        self.now += self.open_delay
        self.active = True
        return self

    def close(self) -> None:
        assert self.active
        self.closes += 1
        if self.fail_close:
            raise OSError("input state unknown")
        self.active = False


def test_only_a_fresh_press_opens_and_release_closes_before_handoff() -> None:
    mic = FakeMicrophone()
    control = mic.control
    assert not control.capture_may_be_open
    assert control.deadline is None
    assert control.press(repeated=True) is None
    assert control.release() is None
    assert mic.opens == []
    assert control.press() is CaptureEvent.OPENED
    assert mic.active and control.capture_may_be_open
    assert control.press() is None
    assert control.press(repeated=True) is None
    assert control.release() is CaptureEvent.RELEASED
    assert not mic.active and not control.capture_may_be_open
    assert control.deadline is None
    assert control.release() is None
    assert mic.closes == 1


def test_silence_closes_at_five_seconds_and_requires_release() -> None:
    mic = FakeMicrophone()
    control = mic.control
    mic.now = 10.0
    assert control.press() is CaptureEvent.OPENED
    assert control.deadline == 15.0
    mic.now = 14.999
    assert control.tick() is None and mic.active
    mic.now = 15.0
    assert control.tick() is CaptureEvent.NO_SPEECH
    assert not mic.active
    assert control.press() is None
    assert control.release() is None
    assert control.press(repeated=True) is None
    assert control.press() is CaptureEvent.OPENED
    assert len(mic.opens) == 2


def test_speech_never_extends_the_absolute_hold_limit() -> None:
    mic = FakeMicrophone()
    control = mic.control
    mic.now = 10.0
    assert control.press() is CaptureEvent.OPENED
    mic.now = 14.0
    assert control.speech_detected(mic.opens[-1]) is None
    assert control.deadline == 40.0
    mic.now = 39.999
    assert control.speech_detected(mic.opens[-1]) is None
    assert control.deadline == 40.0 and mic.active
    mic.now = 40.0
    assert control.tick() is CaptureEvent.HOLD_LIMIT
    assert not mic.active
    assert control.press() is None
    assert control.release() is None
    assert control.press() is CaptureEvent.OPENED


@pytest.mark.parametrize("event", ["speech", "release", "repeat"])
def test_late_events_cannot_bypass_an_expired_deadline(event: str) -> None:
    mic = FakeMicrophone()
    control = mic.control
    assert control.press() is CaptureEvent.OPENED
    mic.now = 5.0
    if event == "speech":
        result = control.speech_detected(mic.opens[-1])
    elif event == "release":
        result = control.release()
    else:
        result = control.press(repeated=True)
    assert result is CaptureEvent.NO_SPEECH
    assert not mic.active


def test_old_speech_callback_does_not_count_for_new_hold() -> None:
    mic = FakeMicrophone()
    control = mic.control
    assert control.press() is CaptureEvent.OPENED
    old_capture = mic.opens[-1]
    assert control.release() is CaptureEvent.RELEASED
    assert control.press() is CaptureEvent.OPENED
    assert mic.opens[-1] != old_capture
    assert control.speech_detected(old_capture) is None
    mic.now = 5.0
    assert control.tick() is CaptureEvent.NO_SPEECH


def test_ownership_loss_closes_and_restoration_never_reopens() -> None:
    mic = FakeMicrophone()
    control = mic.control
    assert control.press() is CaptureEvent.OPENED
    assert control.ownership_lost() is CaptureEvent.OWNERSHIP_LOST
    assert not mic.active
    control.ownership_restored()
    assert control.press() is None
    assert control.release() is None
    assert control.ownership_lost() is None
    assert control.press() is None
    control.ownership_restored()
    assert control.press() is None
    assert control.release() is None
    assert control.press() is CaptureEvent.OPENED


def test_shutdown_closes_and_permanently_prevents_reopening() -> None:
    mic = FakeMicrophone()
    control = mic.control
    assert control.press() is CaptureEvent.OPENED
    assert control.shutdown() is CaptureEvent.SHUTDOWN
    assert not mic.active
    assert control.shutdown() is None
    assert control.release() is None
    control.ownership_restored()
    assert control.press() is None
    assert len(mic.opens) == mic.closes == 1


def test_failed_open_does_not_retry_while_held() -> None:
    mic = FakeMicrophone()
    control = mic.control
    mic.fail_open = True
    assert control.press() is CaptureEvent.OPEN_FAILED
    assert not control.capture_may_be_open
    mic.fail_open = False
    assert control.press() is None
    assert control.release() is None
    assert control.press() is CaptureEvent.OPENED


def test_slow_open_does_not_restart_the_silence_clock() -> None:
    mic = FakeMicrophone()
    mic.open_delay = 5.0
    assert mic.control.press() is CaptureEvent.NO_SPEECH
    assert not mic.active
    assert mic.closes == 1


def test_close_failure_blocks_handoff_and_further_holds() -> None:
    mic = FakeMicrophone()
    control = mic.control
    assert control.press() is CaptureEvent.OPENED
    mic.fail_close = True
    assert control.release() is CaptureEvent.CLOSE_UNCONFIRMED
    assert control.capture_may_be_open and mic.active
    assert control.deadline is None
    assert control.press() is None
    assert control.release() is None
    control.ownership_restored()
    assert control.press() is None
    mic.fail_close = False
    assert control.shutdown() is CaptureEvent.SHUTDOWN
    assert not control.capture_may_be_open and not mic.active
    assert control.press() is None
    assert len(mic.opens) == 1
