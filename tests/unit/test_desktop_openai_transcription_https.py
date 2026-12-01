"""Exercise the fixed HTTPS wire contract without TLS, credentials, or network.

The fake connection distinguishes TLS setup from the POST, so a revoked route
can be proven to withhold both audio and the authorization header.
"""

from collections.abc import Iterator
from unittest.mock import MagicMock, Mock

import pytest

from jeff.application.speech_fallback import SpeechRequestCancelled
from jeff.infrastructure import openai_transcription_https
from jeff.infrastructure.openai_transcription import (
    CloudTranscriptionUnavailable,
    TranscriptionRequest,
    TranscriptionResponse,
)
from jeff.infrastructure.openai_transcription_https import OpenAITranscriptionHTTPS


class Rig:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.credential = Mock(return_value="synthetic-test-key")
        self.authorize = Mock()
        self.response = MagicMock(status=200)
        self.response.__enter__.return_value = self.response
        self.response.read1.side_effect = [b'{"text":"ok"}', b""]
        self.connection = Mock()
        self.connection.getresponse.return_value = self.response
        self.connect = Mock(return_value=self.connection)
        monkeypatch.setattr(openai_transcription_https.http.client, "HTTPSConnection", self.connect)
        self.transport = OpenAITranscriptionHTTPS(self.credential)
        self.request = TranscriptionRequest("multipart/form-data; boundary=test", b"synthetic")

    def send(self) -> TranscriptionResponse:
        return self.transport(self.request, authorize_send=self.authorize)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(monkeypatch)


def test_fixed_https_endpoint_sends_one_post_with_explicit_credential(rig: Rig) -> None:
    assert rig.send() == TranscriptionResponse(200, b'{"text":"ok"}')
    rig.connect.assert_called_once_with("api.openai.com", timeout=20.0)
    rig.connection.request.assert_called_once_with(
        "POST",
        "/v1/audio/transcriptions",
        b"synthetic",
        {
            "Authorization": "Bearer synthetic-test-key",
            "Content-Type": "multipart/form-data; boundary=test",
            "Accept": "application/json",
        },
    )
    rig.credential.assert_called_once_with()
    rig.connection.close.assert_called_once_with()


def test_blocked_request_does_not_lookup_credentials_or_connect(rig: Rig) -> None:
    rig.authorize.side_effect = SpeechRequestCancelled("canceled")
    with pytest.raises(SpeechRequestCancelled):
        rig.send()
    rig.credential.assert_not_called()
    rig.connect.assert_not_called()


def test_revocation_after_tls_sends_no_http_bytes(rig: Rig) -> None:
    rig.authorize.side_effect = [None, CloudTranscriptionUnavailable("offline")]
    with pytest.raises(CloudTranscriptionUnavailable, match="offline"):
        rig.send()
    rig.connection.connect.assert_called_once_with()
    rig.connection.request.assert_not_called()
    rig.connection.close.assert_called_once_with()


def test_missing_credential_never_connects(rig: Rig) -> None:
    rig.credential.return_value = None
    with pytest.raises(CloudTranscriptionUnavailable, match="credential unavailable"):
        rig.send()
    rig.connect.assert_not_called()


@pytest.mark.parametrize("status", [302, 307, 429, 503])
def test_redirect_or_failure_does_not_read_payload_retry_or_follow(rig: Rig, status: int) -> None:
    rig.response.status = status
    assert rig.send() == TranscriptionResponse(status, b"")
    rig.connection.request.assert_called_once()
    rig.response.read1.assert_not_called()
    rig.connection.close.assert_called_once_with()


def test_oversized_response_stops_at_cap_plus_one(rig: Rig) -> None:
    def read(size: int) -> bytes:
        return bytes(size)

    rig.response.read1.side_effect = read
    with pytest.raises(CloudTranscriptionUnavailable, match="exceeded"):
        rig.send()
    assert sum(call.args[0] for call in rig.response.read1.call_args_list) == 16_385
    rig.connection.close.assert_called_once_with()


def test_tls_error_is_sanitized(rig: Rig) -> None:
    rig.connection.connect.side_effect = OSError("sensitive diagnostics")
    with pytest.raises(CloudTranscriptionUnavailable, match="connection failed") as error:
        rig.send()
    assert "sensitive diagnostics" not in str(error.value) and error.value.__suppress_context__
    rig.connection.request.assert_not_called()


def test_expired_request_sends_nothing(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    ticks: Iterator[float] = iter((0.0, 21.0))
    monkeypatch.setattr(openai_transcription_https, "monotonic", lambda: next(ticks))
    with pytest.raises(CloudTranscriptionUnavailable, match="deadline"):
        rig.send()
    rig.connection.request.assert_not_called()
