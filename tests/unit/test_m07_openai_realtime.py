"""The native cloud playback contract is driven by fake WebSocket events only."""

import base64
import json
from collections import deque
from unittest.mock import Mock

import pytest

from jeff.application.speech_fallback import SpeechRequestCancelled
from scripts.m07_cloud_tts import CloudSpeechUnavailable
from scripts.m07_openai_realtime import OpenAIRealtimePlayback


class Session:
    def __init__(self, events: list[dict[str, object]]) -> None:
        self.events = deque(events)
        self.sent: list[dict[str, object]] = []
        self.closed = False

    def send(self, event: dict[str, object]) -> None:
        self.sent.append(event)

    def receive(self) -> bytes:
        return json.dumps(self.events.popleft()).encode()

    def close(self) -> None:
        self.closed = True


def audio_event(response_id: str = "resp_test") -> dict[str, object]:
    return {
        "type": "response.output_audio.delta",
        "response_id": response_id,
        "delta": base64.b64encode(b"\x01\x00\x04\x00").decode(),
    }


def base_events() -> list[dict[str, object]]:
    return [
        {"type": "session.created"},
        {"type": "session.updated"},
        {"type": "response.created", "response": {"id": "resp_test"}},
    ]


def test_text_only_realtime_uses_existing_credential_and_delivers_pinned_response() -> None:
    session = Session(
        [
            *base_events(),
            audio_event(),
            {
                "type": "response.output_audio_transcript.done",
                "response_id": "resp_test",
                "transcript": "The current branch is main.",
            },
            {"type": "response.done", "response": {"id": "resp_test", "status": "completed"}},
        ]
    )
    key = Mock(return_value="synthetic-openai-key")
    connect = Mock(return_value=session)
    transcripts: list[str] = []
    send = OpenAIRealtimePlayback(connect, key, on_transcript=transcripts.append)
    audio: list[bytes] = []
    send("The current branch is main.", audio.append, authorize_send=lambda: None)
    assert audio == [b"\x01\x00\x04\x00"] and session.closed
    assert transcripts == ["The current branch is main."]
    key.assert_called_once_with()
    connect.assert_called_once_with("synthetic-openai-key")
    settings, create = session.sent
    assert settings["type"] == "session.update" and create["type"] == "response.create"
    response = create["response"]
    assert isinstance(response, dict)
    assert response["conversation"] == "none" and response["tools"] == []
    assert response["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "The current branch is main."}],
        }
    ]
    assert "synthetic-openai-key" not in str(session.sent)


def test_revocation_after_session_setup_blocks_reply_text() -> None:
    session = Session(base_events())
    wall = Mock()

    def authorize() -> None:
        wall()
        if not session.events or len(session.events) == 1:
            raise SpeechRequestCancelled("mode changed")

    client = OpenAIRealtimePlayback(lambda _: session, lambda: "synthetic-key")
    with pytest.raises(SpeechRequestCancelled):
        client("A private branch name.", Mock(), authorize_send=authorize)
    assert session.closed and [event["type"] for event in session.sent] == ["session.update"]


@pytest.mark.parametrize(
    "body",
    [
        audio_event("wrong"),
        {"type": "response.function_call_arguments.delta", "delta": "anything"},
        {"type": "error", "error": {"message": "redact me"}},
    ],
)
def test_wrong_response_tools_and_provider_errors_do_not_play(body: dict[str, object]) -> None:
    session = Session([*base_events(), body])
    client = OpenAIRealtimePlayback(lambda _: session, lambda: "synthetic-key")
    emit = Mock()
    with pytest.raises(CloudSpeechUnavailable) as result:
        client("Synthetic reply.", emit, authorize_send=lambda: None)
    assert session.closed and "redact me" not in str(result.value)
    emit.assert_not_called()


def test_denied_route_does_not_read_key_or_connect() -> None:
    connect, key = Mock(), Mock()
    client = OpenAIRealtimePlayback(connect, key)
    authorize = Mock(side_effect=CloudSpeechUnavailable("blocked"))
    with pytest.raises(CloudSpeechUnavailable, match="blocked"):
        client("Synthetic reply.", Mock(), authorize_send=authorize)
    key.assert_not_called()
    connect.assert_not_called()
