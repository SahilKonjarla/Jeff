"""Only explicitly eligible local failures may reach a separately enabled route.

Record fake calls so disabled routes, policy changes, and cancellation can
assert that no cloud function was invoked rather than only checking its result.
"""

from unittest.mock import Mock

import pytest

from jeff.application.speech_fallback import (
    LocalEngineFailure,
    SpeechFallback,
    SpeechFallbackPolicy,
    SpeechMode,
    SpeechRequestCancelled,
    SpeechRoute,
)

_DEFAULT_POLICY = SpeechFallbackPolicy()


class Rig:
    def __init__(self, policy: SpeechFallbackPolicy = _DEFAULT_POLICY) -> None:
        self.policy = policy
        self.cancelled = False
        self.local_stt = Mock(side_effect=LocalEngineFailure("local STT unavailable"))
        self.local_tts = Mock(side_effect=LocalEngineFailure("local TTS unavailable"))
        self.cloud_stt = Mock(return_value="recognized")
        self.cloud_tts = Mock(return_value=b"speech")
        self.indicate = Mock()
        self.fallback = SpeechFallback(
            lambda: self.policy,
            local_stt=self.local_stt,
            local_tts=self.local_tts,
            cloud_stt=self.cloud_stt,
            cloud_tts=self.cloud_tts,
            on_cloud_attempt=self.indicate,
        )

    def stt(self) -> str:
        return self.fallback.transcribe(b"\x01\x00", 48_000, cancelled=lambda: self.cancelled)

    def tts(self) -> bytes:
        return self.fallback.synthesize("A reply.", cancelled=lambda: self.cancelled)

    def assert_no_cloud(self) -> None:
        self.cloud_stt.assert_not_called()
        self.cloud_tts.assert_not_called()
        self.indicate.assert_not_called()


@pytest.mark.parametrize(
    "policy",
    [
        SpeechFallbackPolicy(),
        SpeechFallbackPolicy(SpeechMode.LOCAL_ONLY, cloud_stt=True, cloud_tts=True),
        SpeechFallbackPolicy(SpeechMode.OFFLINE, cloud_stt=True, cloud_tts=True),
    ],
)
def test_default_local_only_and_offline_never_call_cloud(policy: SpeechFallbackPolicy) -> None:
    rig = Rig(policy)
    with pytest.raises(LocalEngineFailure, match="local STT"):
        rig.stt()
    with pytest.raises(LocalEngineFailure, match="local TTS"):
        rig.tts()
    rig.assert_no_cloud()


def test_stt_opt_in_sends_only_released_audio_and_does_not_enable_tts() -> None:
    rig = Rig(SpeechFallbackPolicy(cloud_stt=True))
    assert rig.stt() == "recognized"
    rig.cloud_stt.assert_called_once_with(b"\x01\x00", 48_000)
    rig.indicate.assert_called_once_with(SpeechRoute.TRANSCRIPTION)
    with pytest.raises(LocalEngineFailure, match="local TTS"):
        rig.tts()
    rig.cloud_tts.assert_not_called()


def test_tts_opt_in_sends_only_reply_text_and_does_not_enable_stt() -> None:
    rig = Rig(SpeechFallbackPolicy(cloud_tts=True))
    assert rig.tts() == b"speech"
    rig.cloud_tts.assert_called_once_with("A reply.")
    rig.indicate.assert_called_once_with(SpeechRoute.SYNTHESIS)
    with pytest.raises(LocalEngineFailure, match="local STT"):
        rig.stt()
    rig.cloud_stt.assert_not_called()


@pytest.mark.parametrize("transcript", ["", "unrecognized intent", "What branch am I on?"])
def test_local_success_does_not_trigger_fallback_even_for_unsupported_text(transcript: str) -> None:
    rig = Rig(SpeechFallbackPolicy(cloud_stt=True, cloud_tts=True))
    rig.local_stt.side_effect = None
    rig.local_stt.return_value = transcript
    assert rig.stt() == transcript
    rig.assert_no_cloud()


@pytest.mark.parametrize("failure", [PermissionError, ValueError, OSError, SpeechRequestCancelled])
def test_other_errors_never_trigger_fallback(failure: type[Exception]) -> None:
    rig = Rig(SpeechFallbackPolicy(cloud_stt=True, cloud_tts=True))
    rig.local_stt.side_effect = failure("not eligible")
    with pytest.raises(failure):
        rig.stt()
    rig.assert_no_cloud()


def test_revoking_policy_during_route_notice_prevents_cloud_call() -> None:
    rig = Rig(SpeechFallbackPolicy(cloud_stt=True))
    rig.indicate.side_effect = lambda _: setattr(
        rig, "policy", SpeechFallbackPolicy(SpeechMode.OFFLINE)
    )
    with pytest.raises(LocalEngineFailure):
        rig.stt()
    rig.indicate.assert_called_once_with(SpeechRoute.TRANSCRIPTION)
    rig.cloud_stt.assert_not_called()


def test_enabling_route_mid_request_does_not_grant_authority_retroactively() -> None:
    rig = Rig()

    def fail(*args: object) -> str:
        rig.policy = SpeechFallbackPolicy(cloud_stt=True)
        raise LocalEngineFailure("engine unavailable")

    rig.local_stt.side_effect = fail
    with pytest.raises(LocalEngineFailure):
        rig.stt()
    rig.assert_no_cloud()


def test_cancel_between_local_and_cloud_prevents_transmission() -> None:
    rig = Rig(SpeechFallbackPolicy(cloud_stt=True))
    rig.indicate.side_effect = lambda _: setattr(rig, "cancelled", True)
    with pytest.raises(SpeechRequestCancelled):
        rig.stt()
    rig.cloud_stt.assert_not_called()


def test_canceled_cloud_result_is_discarded() -> None:
    rig = Rig(SpeechFallbackPolicy(cloud_tts=True))

    def finish(_: str) -> bytes:
        rig.cancelled = True
        return b"late audio"

    rig.cloud_tts.side_effect = finish
    with pytest.raises(SpeechRequestCancelled):
        rig.tts()
    rig.cloud_tts.assert_called_once()


def test_provider_failure_never_retries_or_uses_other_route() -> None:
    rig = Rig(SpeechFallbackPolicy(cloud_stt=True, cloud_tts=True))
    rig.cloud_stt.side_effect = TimeoutError("provider timeout")
    with pytest.raises(TimeoutError):
        rig.stt()
    rig.local_stt.assert_called_once()
    rig.cloud_stt.assert_called_once()
    rig.cloud_tts.assert_not_called()
