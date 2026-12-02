"""Cloud playback admission with fake producers; no credentials or playback devices."""

from collections.abc import Callable
from unittest.mock import Mock

import pytest

from jeff.application.speech_fallback import (
    LocalEngineFailure,
    SpeechFallbackPolicy,
    SpeechMode,
    SpeechRequestCancelled,
)
from scripts.m07_cloud_tts import CloudSpeechUnavailable, ProofSpeechOutput


class Rig:
    def __init__(self) -> None:
        self.policy = SpeechFallbackPolicy(cloud_tts=True)
        self.active = True
        self.cancelled = False
        self.local = Mock(side_effect=LocalEngineFailure("Local output failed"))
        self.before_send: Callable[[], None] = lambda: None
        self.sent: list[str] = []
        self.audio: list[bytes] = []
        self.attempt = Mock()
        self.reply = ProofSpeechOutput(
            lambda: self.policy, self.local, self.cloud, on_cloud_attempt=self.attempt
        )

    def cloud(
        self, text: str, emit: Callable[[bytes], None], *, authorize_send: Callable[[], None]
    ) -> None:
        self.before_send()
        authorize_send()
        self.sent.append(text)
        emit(b"\x02\x00")

    def speak(self) -> None:
        self.reply.speak(
            "The current branch is main.",
            self.audio.append,
            scope_current=lambda: self.active,
            cancelled=lambda: self.cancelled,
        )


@pytest.mark.parametrize("mode", list(SpeechMode))
def test_tts_opt_in_works_only_in_standard_mode(mode: SpeechMode) -> None:
    rig = Rig()
    rig.policy = SpeechFallbackPolicy(mode, cloud_tts=True)
    if mode is SpeechMode.STANDARD:
        rig.speak()
        assert rig.sent == ["The current branch is main."] and rig.audio == [b"\x02\x00"]
        rig.attempt.assert_called_once_with()
    else:
        with pytest.raises(LocalEngineFailure):
            rig.speak()
        assert rig.sent == [] and rig.audio == []
        rig.attempt.assert_not_called()


def test_stt_opt_in_does_not_enable_playback() -> None:
    rig = Rig()
    rig.policy = SpeechFallbackPolicy(cloud_stt=True)
    with pytest.raises(LocalEngineFailure):
        rig.speak()
    assert rig.sent == []


def test_successful_local_playback_prevents_any_cloud_call() -> None:
    rig = Rig()
    rig.local.side_effect = lambda _text, emit: emit(b"\x01\x00")
    rig.speak()
    assert not rig.sent and rig.audio == [b"\x01\x00"]
    rig.attempt.assert_not_called()


def test_never_switches_provider_after_local_output() -> None:
    rig = Rig()

    def speak_locally(_text: str, emit: Callable[[bytes], None]) -> None:
        emit(b"\x01\x00")
        raise LocalEngineFailure("Local stream failed")

    rig.local.side_effect = speak_locally
    with pytest.raises(LocalEngineFailure):
        rig.speak()
    assert rig.sent == [] and rig.audio == [b"\x01\x00"]
    rig.attempt.assert_not_called()


@pytest.mark.parametrize("field", ["active", "cancelled"])
def test_cancellation_or_stale_scope_blocks_cloud_at_the_send_boundary(field: str) -> None:
    rig = Rig()
    rig.before_send = lambda: setattr(rig, field, field == "cancelled")
    with pytest.raises(SpeechRequestCancelled):
        rig.speak()
    assert not rig.sent and not rig.audio


def test_policy_change_before_send_blocks_reply_text() -> None:
    rig = Rig()
    rig.before_send = lambda: setattr(rig, "policy", SpeechFallbackPolicy(SpeechMode.OFFLINE))
    with pytest.raises(CloudSpeechUnavailable, match="disabled"):
        rig.speak()
    assert not rig.sent and not rig.audio
