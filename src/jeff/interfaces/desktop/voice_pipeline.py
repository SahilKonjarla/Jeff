"""Bounded local speech round trip for one deterministic, read-only question."""

import re
from collections.abc import Callable
from concurrent.futures import Executor, Future
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol
from uuid import UUID

from jeff.application.dispatch import ProjectCall, ProjectClient
from jeff.application.questions import BranchAnswer, QuestionSuccess

from .voice_capture import MAX_HOLD_SECONDS

_MAX_TRANSCRIPT = 256
_MAX_BRANCH = 256


@dataclass(frozen=True)
class VoiceScope:
    directory: Path
    project_id: UUID
    daemon_id: UUID


def spoken_branch(client: ProjectClient, scope: VoiceScope) -> str | None:
    """Use the existing typed dispatcher; speak only facts from the verified scope."""
    call = ProjectCall(operation="ask", directory=scope.directory, question="what branch am I on?")
    reply = client.execute(call)
    result = reply.result
    if (
        reply.identity.instance_id != scope.daemon_id
        or reply.request_id != call.request_id
        or not isinstance(result, QuestionSuccess)
        or not isinstance(result.data, BranchAnswer)
        or UUID(result.data.project_id) != scope.project_id
        or Path(result.data.root) != scope.directory
    ):
        return None
    branch = result.data.branch
    if branch.name and len(branch.name) <= _MAX_BRANCH:
        return f"The current branch is {branch.name}."
    if branch.detached:
        return "The repository is in detached HEAD state."
    return None


class Playback(Protocol):
    def done(self) -> bool: ...

    def stop(self) -> None:
        """Stop immediately, or raise if shutdown cannot be confirmed."""
        ...


class VoiceState(Enum):
    OFF = "off"
    CAPTURING = "capturing"
    RECOGNIZING = "recognizing"
    ASKING = "asking"
    SYNTHESIZING = "synthesizing"
    SPEAKING = "speaking"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"
    CLEANUP_UNCONFIRMED = "cleanup_unconfirmed"


class VoicePipeline:
    """Drive from one owner loop; recognition and dispatcher I/O use an injected worker.

    The capture owner forwards mono signed 16-bit PCM, cancels on invalidation,
    and calls release only through the stream's confirmed synchronous close.
    Playback start must be nonblocking and roll back on failure. Neither it nor
    the capture closer may reenter this object. No files or logs are written here.
    """

    def __init__(
        self,
        worker: Executor,
        recognize: Callable[[bytes, int], str],
        ask: Callable[[VoiceScope], str | None],
        speak: Callable[[str], Playback] | None = None,
        *,
        synthesize: Callable[[str], bytes] | None = None,
        play: Callable[[bytes], Playback] | None = None,
        cancel_work: Callable[[], None] = lambda: None,
    ) -> None:
        self._worker, self._recognize, self._ask, self._speak = worker, recognize, ask, speak
        self._synthesize, self._play, self._cancel_work = synthesize, play, cancel_work
        self._scope: VoiceScope | None = None
        self._answer: tuple[VoiceScope, str] | None = None
        self._rate = 0
        self._audio = bytearray()
        self._overflow = False
        self._future: Future[str | bytes | None] | None = None
        self._playback: Playback | None = None
        self.state = VoiceState.OFF

    @property
    def can_start(self) -> bool:
        return (
            self.state in (VoiceState.OFF, VoiceState.FAILED, VoiceState.UNSUPPORTED)
            and (self._future is None or self._future.done())
        )

    def answer_for(self, scope: VoiceScope | None) -> str | None:
        answer = self._answer
        return answer[1] if answer is not None and answer[0] == scope else None

    def clear_answer(self) -> None:
        self._answer = None

    def begin(self, scope: VoiceScope, sample_rate: int) -> bool:
        if not self.can_start or not 8_000 <= sample_rate <= 192_000:
            return False
        self._future = None
        self.clear_answer()
        self._scope, self._rate = scope, sample_rate
        self._overflow = False
        self.state = VoiceState.CAPTURING
        return True

    def append(self, pcm: bytes) -> bool:
        if self.state is not VoiceState.CAPTURING or self._overflow:
            return False
        limit = int(2 * self._rate * MAX_HOLD_SECONDS)
        if len(pcm) % 2 or len(self._audio) + len(pcm) > limit:
            self._audio.clear()
            self._overflow = True
            return False
        self._audio.extend(pcm)
        return True

    def release(self, close_capture: Callable[[], bool]) -> None:
        if self.state is not VoiceState.CAPTURING:
            return
        try:
            closed = close_capture()
        except Exception:
            closed = False
        if not closed:
            self._reset(VoiceState.CLEANUP_UNCONFIRMED)
        elif self._overflow:
            self._reset(VoiceState.FAILED)
        elif not self._audio:
            self._reset(VoiceState.OFF)
        else:
            audio = bytes(self._audio)
            self._audio.clear()
            self._submit(VoiceState.RECOGNIZING, self._recognize, audio, self._rate)

    def poll(self, scope: VoiceScope | None, *, silent: bool = False) -> None:
        if self._answer is not None and self._answer[0] != scope:
            self.clear_answer()
        if self._scope is not None and self._scope != scope:
            self.cancel()
            return
        if self._playback is not None and self.state is VoiceState.SPEAKING:
            try:
                if silent:
                    self._playback.stop()
                    self._playback = None
                    self._reset(VoiceState.OFF)
                elif self._playback.done():
                    self._playback = None
                    self._reset(VoiceState.OFF)
            except Exception:
                self.cancel()
            return
        future = self._future
        if future is None or not future.done():
            return
        self._future = None
        if self.state not in (VoiceState.RECOGNIZING, VoiceState.ASKING, VoiceState.SYNTHESIZING):
            return
        try:
            result = future.result()
        except Exception:
            self._reset(VoiceState.FAILED)
            return
        if self.state is VoiceState.RECOGNIZING:
            if self._scope is not None and isinstance(result, str) and _is_branch_question(result):
                self._submit(VoiceState.ASKING, self._ask, self._scope)
            else:
                self._reset(VoiceState.UNSUPPORTED)
            return
        if self.state is VoiceState.ASKING:
            if not isinstance(result, str) or self._scope is None:
                self._reset(VoiceState.FAILED)
                return
            self._answer = (self._scope, result)
        if silent:
            self._reset(VoiceState.OFF)
        elif self.state is VoiceState.SYNTHESIZING:
            if isinstance(result, bytes) and self._play is not None:
                self._start_playback(lambda: self._play_bytes(result))
            else:
                self._reset(VoiceState.FAILED)
        elif isinstance(result, str) and self._synthesize is not None:
            self._submit(VoiceState.SYNTHESIZING, self._synthesize, result)
        elif isinstance(result, str) and self._speak is not None:
            self._start_playback(lambda: self._speak_text(result))
        else:
            self._reset(VoiceState.FAILED)

    def _play_bytes(self, audio: bytes) -> Playback:
        assert self._play is not None
        return self._play(audio)

    def _speak_text(self, text: str) -> Playback:
        assert self._speak is not None
        return self._speak(text)

    def _start_playback(self, playback: Callable[[], Playback]) -> None:
        try:
            self._playback = playback()
        except Exception:
            self._reset(VoiceState.FAILED)
        else:
            self.state = VoiceState.SPEAKING

    def cancel(self) -> None:
        """Drop pending speech work; the caller owns stopping the microphone."""
        self.clear_answer()
        if self._future is not None:
            if self._future.cancel():
                self._future = None
            elif not self._future.done():
                self._cancel_work()
        if self._playback is not None:
            try:
                self._playback.stop()
            except Exception:
                self._reset(VoiceState.CLEANUP_UNCONFIRMED)
                return
            self._playback = None
        if self.state is not VoiceState.CLEANUP_UNCONFIRMED:
            self._reset(VoiceState.OFF)

    def _reset(self, state: VoiceState) -> None:
        self._scope = None
        self._audio.clear()
        self.state = state

    def _submit[**P](
        self,
        state: VoiceState,
        call: Callable[P, str | bytes | None],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> None:
        try:
            self._future = self._worker.submit(call, *args, **kwargs)
            self.state = state
        except Exception:
            self._reset(VoiceState.FAILED)


def _is_branch_question(text: str | None) -> bool:
    if not text or len(text) > _MAX_TRANSCRIPT:
        return False
    return re.fullmatch(r"what\s+branch\s+am\s+i\s+on[?.!]?", text.strip().casefold()) is not None
