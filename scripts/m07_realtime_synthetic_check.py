"""One explicitly requested native OpenAI playback check, with no input-device access."""

import json
import os
import re
import stat
from pathlib import Path
from time import monotonic

from jeff.infrastructure.ollama_speech import pcm_wav
from scripts.m07_cloud_tts import CloudSpeechUnavailable
from scripts.m07_openai_credential import read_openai_key
from scripts.m07_openai_realtime import NativeRealtimeSocket, OpenAIRealtimePlayback

_TEXT = "The current branch is main."


def run(root: Path, directory: Path, connection: NativeRealtimeSocket) -> int:
    """Send one fixed reply; keep only the synthetic WAV and a redacted receipt."""
    if not directory.is_absolute() or directory.resolve(strict=True) != directory:
        raise ValueError("Synthetic check needs an absolute, private arena")
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Synthetic check needs an owner-only arena")
    with (directory / "request.started").open("x", encoding="ascii") as mark:
        mark.write("One synthetic reply authorized. No replay.\n")

    audio = bytearray()
    transcripts: list[str] = []
    start = monotonic()
    first_pcm: float | None = None

    def emit(chunk: bytes) -> None:
        nonlocal first_pcm
        if len(audio) + len(chunk) > 2_000_000:
            raise CloudSpeechUnavailable("Synthetic playback exceeded the audio budget")
        if first_pcm is None:
            first_pcm = monotonic() - start
        audio.extend(chunk)

    try:
        adapter = OpenAIRealtimePlayback(
            connection.connect, lambda: read_openai_key(root), on_transcript=transcripts.append
        )
        adapter(_TEXT, emit, authorize_send=lambda: None)
    except (OSError, AttributeError) as error:
        result = {
            "passed": False,
            "reason": str(error)
            if isinstance(error, CloudSpeechUnavailable)
            else "Native synthetic check unavailable",
        }
        _report(directory, result)
        return 1

    matches = len(transcripts) == 1 and _words(transcripts[0]) == _words(_TEXT)
    result = {
        "passed": matches and bool(audio),
        "provider_transcript_matches": matches,
        "first_pcm_seconds": round(first_pcm, 3) if first_pcm is not None else None,
        "elapsed_seconds": round(monotonic() - start, 3),
        "pcm_bytes": len(audio),
    }
    if result["passed"]:
        with (directory / "synthetic-reply.wav").open("xb") as output:
            output.write(pcm_wav(bytes(audio), 24_000))
    _report(directory, result)
    return 0 if result["passed"] else 1


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z]+", text.casefold())


def _report(directory: Path, result: dict[str, object]) -> None:
    content = json.dumps(result, indent=2) + "\n"
    with (directory / "result.json").open("x", encoding="utf-8") as receipt:
        receipt.write(content)
    print(content, end="", flush=True)
