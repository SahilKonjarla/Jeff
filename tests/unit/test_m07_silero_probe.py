"""Test the bounded native-callback handoff without loading models or opening audio."""

from unittest.mock import Mock

import pytest

from scripts.m07_silero_probe import BufferedSpeechActivity


@pytest.mark.parametrize("rate", [16_000, 24_000, 48_000])
def test_polls_drain_once_and_reset_for_next_hold(rate: int) -> None:
    model = Mock()
    model.accept.return_value = True
    activity = BufferedSpeechActivity(model)
    activity.push(b"\x01\x00", rate)
    activity.push(b"\x02\x00", rate)
    model.accept.assert_not_called()
    assert activity.poll()
    model.accept.assert_called_once_with(b"\x01\x00\x02\x00", rate)
    assert not activity.poll()
    activity.push(b"\x03\x00", rate)
    activity.reset()
    assert not activity.poll()
    model.reset.assert_called_once_with()


@pytest.mark.parametrize(
    "pcm, rate", [(bytes(48_002), 48_000), (b"\x00", 48_000), (b"\x00\x00", 44_100)]
)
def test_invalid_input_discards_pending_audio_without_classifying(pcm: bytes, rate: int) -> None:
    model = Mock()
    activity = BufferedSpeechActivity(model)
    activity.push(b"\x01\x00", 48_000)
    activity.push(pcm, rate)
    with pytest.raises(OSError, match="format or backlog"):
        activity.poll()
    model.accept.assert_not_called()
    activity.reset()
    assert not activity.poll()


def test_rate_switch_invalidates_hold() -> None:
    activity = BufferedSpeechActivity(Mock())
    activity.push(b"\x00\x00", 48_000)
    activity.push(b"\x00\x00", 16_000)
    with pytest.raises(OSError, match="format or backlog"):
        activity.poll()
