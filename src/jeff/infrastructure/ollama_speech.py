"""Bounded loopback speech requests for the locally proved Ollama model.

A missing pinned model is local unavailability; a different digest under the
requested tag is a policy refusal, not permission to send the clip to cloud.
"""

import http.client
import io
import json
import socket
import threading
import uuid
import wave
from collections.abc import Callable

from jeff.application.speech_fallback import LocalEngineFailure

MODEL = "lfm3-audio:2b-mlx-bf16"
MODEL_DIGEST = "d950f68bfdd86a242d0dfe323e0663648e4e60ee6e32f19d0f2e94f2c772c332"
_TIMEOUT = 20.0
_MAX_SPEECH = 2_000_000
SPEECH_VOICES = (
    ("Default", "default"),
    ("American English · Female", "female-american-english"),
    ("American English · Male", "male-american-english"),
    ("British English · Female", "female-british-english"),
    ("British English · Male", "male-british-english"),
)


class SpeechUnavailable(OSError):
    """Local speech could not be completed; do not fall back to another service."""


def pcm_wav(pcm: bytes, rate: int) -> bytes:
    """Wrap bounded mono PCM16 as WAV in memory, without a temporary file."""
    if not 8_000 <= rate <= 192_000 or not pcm or len(pcm) % 2 or len(pcm) > 60 * rate:
        raise SpeechUnavailable("Invalid PCM input")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return output.getvalue()


class OllamaSpeech:
    """One worker at a time. Cancellation aborts the client connection, not the server process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._socket: socket.socket | None = None

    def cancel(self) -> None:
        with self._lock:
            self._generation += 1
            if self._socket is not None:
                try:
                    self._socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _request(
        self,
        generation: int,
        path: str,
        body: bytes | None,
        content_type: str,
        cap: int,
        *,
        emit: Callable[[bytes], None] | None = None,
    ) -> bytes:
        connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=_TIMEOUT)
        try:
            with self._lock:
                if generation != self._generation:
                    raise SpeechUnavailable("Speech request cancelled")
            try:
                connection.connect()
            except (ConnectionRefusedError, TimeoutError):
                with self._lock:
                    if generation != self._generation:
                        raise SpeechUnavailable("Speech request cancelled") from None
                raise LocalEngineFailure("Local Ollama is unavailable") from None
            with self._lock:
                if generation != self._generation:
                    raise SpeechUnavailable("Speech request cancelled")
                self._socket = connection.sock
            headers = {"Content-Type": content_type} if body is not None else {}
            connection.request("POST" if body is not None else "GET", path, body, headers)
            with connection.getresponse() as response:
                if response.status in {500, 502, 503, 504}:
                    with self._lock:
                        if generation != self._generation:
                            raise SpeechUnavailable("Speech request cancelled")
                    raise LocalEngineFailure("Local Ollama engine failed")
                if response.status != 200:
                    raise SpeechUnavailable(f"Local Ollama returned HTTP {response.status}")
                if emit is not None:
                    self._deliver_pcm(response, generation, cap, emit)
                    return b""
                data = response.read(cap + 1)
            with self._lock:
                if generation != self._generation:
                    raise SpeechUnavailable("Speech request cancelled")
            if len(data) > cap:
                raise SpeechUnavailable("Local Ollama response exceeded its limit")
            return data
        finally:
            with self._lock:
                self._socket = None
            connection.close()

    def _deliver_pcm(
        self,
        response: http.client.HTTPResponse,
        generation: int,
        cap: int,
        emit: Callable[[bytes], None],
    ) -> None:
        total = 0
        while True:
            with self._lock:
                if generation != self._generation:
                    raise SpeechUnavailable("Speech request cancelled")
            chunk = response.read1(min(8192, cap - total + 1))
            if not chunk:
                if not total or total % 2:
                    raise SpeechUnavailable("Invalid local speech stream")
                return
            total += len(chunk)
            if total > cap:
                raise SpeechUnavailable("Local Ollama response exceeded its limit")
            emit(chunk)

    def _verified_model(self) -> int:
        with self._lock:
            generation = self._generation
        reply = json.loads(self._request(generation, "/api/tags", None, "", 262_144))
        matches = [row for row in reply["models"] if row.get("name") == MODEL]
        if not matches:
            raise LocalEngineFailure("The pinned speech model is not installed in local Ollama")
        if len(matches) != 1 or not (
            matches[0].get("digest") == MODEL_DIGEST
            and {"audio", "speech"}.issubset(matches[0].get("capabilities") or [])
        ):
            raise SpeechUnavailable("The pinned speech model is not installed in local Ollama")
        return generation

    def transcribe(self, pcm: bytes, rate: int) -> str:
        wav = pcm_wav(pcm, rate)
        generation = self._verified_model()
        boundary = uuid.uuid4().hex
        fields = {"model": MODEL, "language": "en", "response_format": "json"}
        form = b"".join(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
            ).encode()
            for key, value in fields.items()
        )
        header = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="clip.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode()
        reply = self._request(
            generation,
            "/v1/audio/transcriptions",
            form + header + wav + f"\r\n--{boundary}--\r\n".encode(),
            f"multipart/form-data; boundary={boundary}",
            8192,
        )
        text = json.loads(reply)["text"]
        if not isinstance(text, str) or len(text) > 256:
            raise SpeechUnavailable("Invalid local transcript")
        return text

    def stream_speech(self, text: str, voice: str, emit: Callable[[bytes], None]) -> None:
        if not 0 < len(text) <= 512 or voice not in {value for _, value in SPEECH_VOICES}:
            raise SpeechUnavailable("Invalid speech output text or voice")
        generation = self._verified_model()
        body = json.dumps(
            {"model": MODEL, "input": text, "voice": voice, "response_format": "pcm"}
        ).encode()
        self._request(
            generation, "/v1/audio/speech", body, "application/json", _MAX_SPEECH, emit=emit
        )

    def synthesize(self, text: str) -> bytes:
        if not 0 < len(text) <= 512:
            raise SpeechUnavailable("Invalid speech output text")
        generation = self._verified_model()
        body = json.dumps({"model": MODEL, "input": text, "response_format": "pcm"}).encode()
        pcm = self._request(generation, "/v1/audio/speech", body, "application/json", _MAX_SPEECH)
        return pcm_wav(pcm, 24_000)
