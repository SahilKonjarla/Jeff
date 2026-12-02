"""Proof composition checks; no real credentials, traffic, or audio devices.

A fake send boundary exercises policy changes after fallback was chosen, so an
opt-out followed by opt-in cannot revive the previous utterance.
"""

from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from jeff.application.speech_fallback import (
    LocalEngineFailure,
    SpeechMode,
    SpeechRequestCancelled,
)
from jeff.infrastructure.openai_transcription import (
    CloudTranscriptionUnavailable,
    TranscriptionRequest,
    TranscriptionResponse,
)
from jeff.interfaces.desktop.voice_pipeline import RecognitionRequest, VoiceScope
from scripts.m07_cloud_stt import ProofCloudSTT


class Rig:
    def __init__(self) -> None:
        self.request = RecognitionRequest(VoiceScope(Path("/fixture"), uuid4(), uuid4()))
        self.local = Mock(side_effect=LocalEngineFailure("unavailable"))
        self.before_send: Callable[[], None] = lambda: None
        self.sent: list[TranscriptionRequest] = []
        self.proof = ProofCloudSTT(self.transport, self.local)

    def transport(
        self, request: TranscriptionRequest, *, authorize_send: Callable[[], None]
    ) -> TranscriptionResponse:
        self.before_send()
        authorize_send()
        self.sent.append(request)
        return TranscriptionResponse(200, b'{"text":"what branch am I on?"}')

    def recognize(self) -> str:
        return self.proof.recognize(self.request, b"\x01\x00", 48_000)


def test_default_off_and_explicit_opt_in_only_after_local_failure() -> None:
    rig = Rig()
    with pytest.raises(LocalEngineFailure):
        rig.recognize()
    assert rig.sent == [] and not rig.request.cloud_attempted.is_set()
    rig.proof.configure(SpeechMode.STANDARD, opted_in=True)
    assert rig.recognize() == "what branch am I on?"
    assert len(rig.sent) == 1 and rig.request.cloud_attempted.is_set()
    assert rig.request.cloud_completed.is_set()


def test_bundle_without_transport_cannot_enable_cloud() -> None:
    rig = Rig()
    rig.proof = ProofCloudSTT(None, rig.local)
    rig.proof.configure(SpeechMode.STANDARD, opted_in=True)
    assert not rig.proof.available and not rig.proof.policy().cloud_stt
    with pytest.raises(LocalEngineFailure):
        rig.recognize()
    assert rig.sent == [] and not rig.request.cloud_attempted.is_set()


@pytest.mark.parametrize("mode", [SpeechMode.OFFLINE, SpeechMode.LOCAL_ONLY])
def test_blocked_modes_win_even_with_opt_in(mode: SpeechMode) -> None:
    rig = Rig()
    rig.proof.configure(mode, opted_in=True)
    with pytest.raises(LocalEngineFailure):
        rig.recognize()
    assert rig.sent == [] and not rig.request.cloud_attempted.is_set()


def test_other_project_cannot_enter_cloud_path() -> None:
    rig = Rig()
    rig.proof = ProofCloudSTT(rig.transport, rig.local, allowed_scope=lambda _: False)
    rig.proof.configure(SpeechMode.STANDARD, opted_in=True)
    with pytest.raises(LocalEngineFailure):
        rig.recognize()
    assert rig.sent == [] and not rig.request.cloud_attempted.is_set()


def test_owner_cancellation_invalidates_send() -> None:
    rig = Rig()
    rig.proof.configure(SpeechMode.STANDARD, opted_in=True)
    rig.before_send = rig.request.cancelled.set
    with pytest.raises(SpeechRequestCancelled):
        rig.recognize()
    assert rig.sent == []


def test_reenable_does_not_revive_a_request_revoked_before_send() -> None:
    rig = Rig()
    rig.proof.configure(SpeechMode.STANDARD, opted_in=True)

    def revoke_and_reenable() -> None:
        rig.proof.configure(SpeechMode.OFFLINE, opted_in=True)
        rig.proof.configure(SpeechMode.STANDARD, opted_in=True)

    rig.before_send = revoke_and_reenable
    with pytest.raises(CloudTranscriptionUnavailable, match="disabled"):
        rig.recognize()
    assert rig.sent == [] and not rig.request.cloud_completed.is_set()
