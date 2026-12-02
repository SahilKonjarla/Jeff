"""Single-request HTTPS transport for OpenAI transcription, with no ambient credentials.

The runtime rechecks authorization after TLS and before the POST; it cannot
recall bytes the provider has already accepted.
"""

import http.client
from collections.abc import Callable
from time import monotonic

from .openai_transcription import (
    CloudTranscriptionUnavailable,
    TranscriptionRequest,
    TranscriptionResponse,
)

_HOST = "api.openai.com"
_PATH = "/v1/audio/transcriptions"
_MAX_CHUNK = 4096


class OpenAITranscriptionHTTPS:
    """Use an injected credential, verified TLS, and one fixed endpoint.

    Authorization is checked before credential lookup, before sending any HTTP
    bytes, and while reading the response. Cancellation during a blocking
    socket operation is bounded by its timeout, not an immediate socket abort.
    """

    def __init__(self, credential: Callable[[], str | None]) -> None:
        self._credential = credential

    def __call__(
        self, request: TranscriptionRequest, *, authorize_send: Callable[[], None]
    ) -> TranscriptionResponse:
        if request.endpoint != f"https://{_HOST}{_PATH}":
            raise CloudTranscriptionUnavailable("Unexpected transcription endpoint")
        authorize_send()
        try:
            key = self._credential()
        except (OSError, ValueError):
            raise CloudTranscriptionUnavailable(
                "Cloud transcription credential unavailable"
            ) from None
        if not key or len(key) > 4096 or any(not 33 <= ord(char) <= 126 for char in key):
            raise CloudTranscriptionUnavailable("Cloud transcription credential unavailable")
        deadline = monotonic() + request.timeout_seconds
        connection = http.client.HTTPSConnection(_HOST, timeout=request.timeout_seconds)
        try:
            # Connecting sends no credential or audio. Admission is checked again after TLS.
            try:
                connection.connect()
            except (OSError, http.client.HTTPException):
                raise CloudTranscriptionUnavailable(
                    "Cloud transcription connection failed"
                ) from None
            authorize_send()
            try:
                self._set_timeout(connection, deadline)
                connection.request(
                    "POST",
                    _PATH,
                    request.body,
                    {
                        "Authorization": f"Bearer {key}",
                        "Content-Type": request.content_type,
                        "Accept": "application/json",
                    },
                )
                self._set_timeout(connection, deadline)
                with connection.getresponse() as response:
                    if response.status != 200:
                        return TranscriptionResponse(response.status, b"")
                    body = bytearray()
                    while len(body) <= request.response_limit:
                        authorize_send()
                        self._set_timeout(connection, deadline)
                        size = min(_MAX_CHUNK, request.response_limit + 1 - len(body))
                        chunk = response.read1(size)
                        if not chunk:
                            return TranscriptionResponse(response.status, bytes(body))
                        body.extend(chunk)
                    raise CloudTranscriptionUnavailable(
                        "Cloud transcription response exceeded its limit"
                    )
            except CloudTranscriptionUnavailable:
                raise
            except (OSError, http.client.HTTPException):
                raise CloudTranscriptionUnavailable("Cloud transcription request failed") from None
        finally:
            connection.close()

    @staticmethod
    def _set_timeout(connection: http.client.HTTPSConnection, deadline: float) -> None:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise CloudTranscriptionUnavailable("Cloud transcription deadline expired")
        if connection.sock is not None:
            connection.sock.settimeout(remaining)
