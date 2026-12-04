"""Orchestrate one released utterance and its ephemeral, scoped response.

Questions dispatch known read-only operations. A test utterance produces only a
preview; the desktop review controls separately own any submission or decision.
"""

import re
from collections.abc import Callable
from concurrent.futures import Executor, Future
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Protocol
from uuid import UUID, uuid4

from jeff.application.dispatch import ProjectCall, ProjectClient
from jeff.application.execution import FreshExecutionCall, FreshExecutionReply, FreshExecutionView
from jeff.application.questions import BranchAnswer, QuestionSuccess
from jeff.application.voice_capture import MAX_HOLD_SECONDS

_MAX_TRANSCRIPT = 256
_MAX_BRANCH = 256


@dataclass(frozen=True)
class VoiceScope:
    """Bind a held utterance and its reply to one project and daemon instance."""

    directory: Path
    project_id: UUID
    daemon_id: UUID
    summary_job_id: UUID | None = None


@dataclass(frozen=True)
class VoiceTestIntent:
    """An in-memory preview. It carries no approval or execution authority."""

    scope: VoiceScope
    heard: str


@dataclass(frozen=True)
class RecognitionRequest:
    """Per-utterance scope and flags, shared with the recognition worker."""

    scope: VoiceScope
    cancelled: Event = field(default_factory=Event)
    cloud_attempted: Event = field(default_factory=Event)
    cloud_completed: Event = field(default_factory=Event)


ScopedRecognizer = Callable[[RecognitionRequest, bytes, int], str]
FailureLookup = Callable[[VoiceScope], Callable[[], str | None] | None]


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


def spoken_test_failures(
    request: Callable[[FreshExecutionCall, UUID], FreshExecutionReply],
    scope: VoiceScope,
    view: FreshExecutionView,
) -> str | None:
    """Read one reviewed job; never speak report excerpts or infer results from exit codes."""
    if (scope.directory, scope.project_id) != (view.canonical_root, view.project_id):
        return None
    call = FreshExecutionCall(
        operation="tests.results",
        directory=view.canonical_root,
        job_id=view.job_id,
        request_id=uuid4(),
    )
    reply = request(call, scope.daemon_id)
    found = reply.view
    if (
        reply.request_id != call.request_id
        or reply.identity != scope.daemon_id
        or reply.operation != call.operation
        or reply.error is not None
        or found is None
        or (found.job_id, found.project_id, found.canonical_root, found.manifest_digest)
        != (view.job_id, scope.project_id, scope.directory, view.manifest_digest)
    ):
        return None
    saved = reply.pytest_result
    report = saved.report if saved is not None else None
    if report is None:
        return "There is no saved pytest report for this job."
    if not report.failed:
        return f"No tests failed. {report.passed} passed."
    names: list[str] = []
    for failure in report.failures:
        name = failure.node_id.rsplit("::", 1)[-1].split("[", 1)[0]
        if re.fullmatch(r"test_[a-zA-Z0-9_]{1,48}", name) and name not in names:
            names.append(name)
            if len(names) == 3:
                break
    count = f"{report.failed} failed and {report.passed} passed."
    if names:
        count += f" Failed tests include {', '.join(names)}."
    return count


class Playback(Protocol):
    """Owner-loop playback handle that reports completion and confirms stop."""

    def done(self) -> bool: ...

    def stop(self) -> None:
        """Stop immediately, or raise if shutdown cannot be confirmed."""
        ...


class StreamingPlayer(Playback, Protocol):
    """Separates synthesis in progress from started audio output."""

    @property
    def started(self) -> bool: ...


class VoiceState(Enum):
    """Pipeline state, separate from whether macOS capture is open."""

    OFF = "off"
    CAPTURING = "capturing"
    RECOGNIZING = "recognizing"
    ASKING = "asking"
    SYNTHESIZING = "synthesizing"
    SPEAKING = "speaking"
    TEST_INTENT = "test_intent"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"
    CLEANUP_UNCONFIRMED = "cleanup_unconfirmed"


@dataclass
class _StageTimer:
    state: VoiceState
    seconds: float | None = None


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
        preview_test_intent: bool = False,
        select_failures: FailureLookup | None = None,
        measure: bool = False,
        scoped_recognize: ScopedRecognizer | None = None,
        stream_speak: Callable[[str], StreamingPlayer] | None = None,
        stream_scoped: Callable[[str, VoiceScope, bool], StreamingPlayer] | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._worker, self._recognize, self._ask, self._speak = worker, recognize, ask, speak
        self._synthesize, self._play, self._cancel_work = synthesize, play, cancel_work
        self._scope: VoiceScope | None = None
        self._answer: tuple[VoiceScope, str] | None = None
        self._preview_test_intent = preview_test_intent
        self._select_failures = select_failures
        self._measure, self._clock = measure, clock
        self._scoped_recognize = scoped_recognize
        self._stream_speak = stream_speak
        self._stream_scoped = stream_scoped
        self._stream: StreamingPlayer | None = None
        self._recognition_request: RecognitionRequest | None = None
        self._transcribed: tuple[VoiceScope, bool] | None = None
        self._stage_timer: _StageTimer | None = None
        self._timings: list[tuple[VoiceState, float]] = []
        self._timing_scope: VoiceScope | None = None
        self._test_intent: VoiceTestIntent | None = None
        self.notification_active = False
        self._rate = 0
        self._audio = bytearray()
        self._overflow = False
        self._future: Future[str | bytes | None] | None = None
        self._playback: Playback | None = None
        self.state = VoiceState.OFF

    @property
    def can_start(self) -> bool:
        return self.state in (
            VoiceState.OFF,
            VoiceState.FAILED,
            VoiceState.UNSUPPORTED,
            VoiceState.TEST_INTENT,
        ) and (self._future is None or self._future.done())

    def answer_for(self, scope: VoiceScope | None) -> str | None:
        answer = self._answer
        return answer[1] if answer is not None and answer[0] == scope else None

    def test_intent_for(self, scope: VoiceScope | None) -> VoiceTestIntent | None:
        intent = self._test_intent
        return intent if intent is not None and intent.scope == scope else None

    def timings_for(self, scope: VoiceScope | None) -> tuple[tuple[VoiceState, float], ...]:
        return tuple(self._timings) if scope is not None and scope == self._timing_scope else ()

    def cloud_attempted_for(self, scope: VoiceScope | None) -> bool:
        request = self._recognition_request
        return request is not None and request.scope == scope and request.cloud_attempted.is_set()

    def transcription_source_for(self, scope: VoiceScope | None) -> str | None:
        result = self._transcribed
        if result is not None and result[0] == scope:
            return "OpenAI" if result[1] else "Local Ollama"
        return None

    def clear_answer(self) -> None:
        self._transcribed = None
        if self._recognition_request is not None:
            self._recognition_request.cancelled.set()
            self._recognition_request = None
        self._timings.clear()
        self._timing_scope = None
        self._answer = None
        self._test_intent = None
        if self.state is VoiceState.TEST_INTENT:
            self.state = VoiceState.OFF

    def notify(self, scope: VoiceScope, message: str) -> bool:
        """Schedule only playback; no capture, intent routing, or command dispatch."""
        synthesize = self._synthesize
        if (
            self.state not in (VoiceState.OFF, VoiceState.FAILED)
            or not self.can_start
            or (synthesize is None and self._stream_speak is None and self._stream_scoped is None)
        ):
            return False
        self._future = None
        self._scope = scope
        self.notification_active = True
        if self._stream_speak is not None or self._stream_scoped is not None:
            self._start_stream(message)
        elif synthesize is not None:
            self._submit(VoiceState.SYNTHESIZING, synthesize, message)
        return self.notification_active

    def begin(self, scope: VoiceScope, sample_rate: int) -> bool:
        if not self.can_start or not 8_000 <= sample_rate <= 192_000:
            return False
        self._future = None
        self.clear_answer()
        self._scope, self._rate = scope, sample_rate
        self._timing_scope = scope if self._measure else None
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
            if self._scoped_recognize is not None and self._scope is not None:
                request = RecognitionRequest(self._scope)
                self._recognition_request = request
                self._submit(
                    VoiceState.RECOGNIZING, self._scoped_recognize, request, audio, self._rate
                )
            else:
                self._submit(VoiceState.RECOGNIZING, self._recognize, audio, self._rate)

    def poll(
        self,
        scope: VoiceScope | None,
        *,
        silent: bool = False,
        select_failures: FailureLookup | None = None,
        select_summary: FailureLookup | None = None,
    ) -> None:
        if (
            (self._answer is not None and self._answer[0] != scope)
            or (self._test_intent is not None and self._test_intent.scope != scope)
            or (self._timing_scope is not None and self._timing_scope != scope)
            or (self._recognition_request is not None and self._recognition_request.scope != scope)
            or (self._transcribed is not None and self._transcribed[0] != scope)
        ):
            self.clear_answer()
        if self._scope is not None and self._scope != scope:
            self.cancel()
            return
        if self._playback is not None and self.state in (
            VoiceState.SPEAKING,
            VoiceState.SYNTHESIZING,
        ):
            try:
                if silent:
                    self.stop_speaking()
                elif self._playback.done():
                    self._playback = self._stream = None
                    self._reset(VoiceState.OFF)
                elif self._stream is not None and self._stream.started:
                    self.state = VoiceState.SPEAKING
            except Exception:
                self.stop_speaking()
                if self.state is not VoiceState.CLEANUP_UNCONFIRMED:
                    self._reset(VoiceState.FAILED)
            return
        future = self._future
        if future is None or not future.done():
            return
        self._future = None
        timer, self._stage_timer = self._stage_timer, None
        if self.state not in (VoiceState.RECOGNIZING, VoiceState.ASKING, VoiceState.SYNTHESIZING):
            return
        if timer is not None and timer.state is self.state and timer.seconds is not None:
            self._timings.append((timer.state, timer.seconds))
        try:
            result = future.result()
        except Exception:
            self._reset(VoiceState.FAILED)
            return
        if self.state is VoiceState.RECOGNIZING:
            failures = select_failures or self._select_failures
            scope = self._scope
            if scope is not None and isinstance(result, str) and result.strip():
                request = self._recognition_request
                self._transcribed = (
                    scope,
                    request is not None and request.cloud_completed.is_set(),
                )
            if scope is not None and isinstance(result, str) and _is_branch_question(result):
                self._submit(VoiceState.ASKING, self._ask, scope)
            elif (
                select_summary is not None
                and scope is not None
                and isinstance(result, str)
                and _is_summary_question(result)
            ):
                lookup = select_summary(scope)
                self._submit(
                    VoiceState.ASKING,
                    lookup or (lambda: "Select a saved pytest job before asking for a summary."),
                )
            elif (
                failures is not None
                and scope is not None
                and isinstance(result, str)
                and _is_failures_question(result)
            ):
                lookup = failures(scope)
                self._submit(
                    VoiceState.ASKING, lookup or (lambda: "No reviewed test job is selected.")
                )
            elif (
                self._preview_test_intent
                and scope is not None
                and isinstance(result, str)
                and _is_test_request(result)
            ):
                self._test_intent = VoiceTestIntent(scope, " ".join(result.split()))
                self._reset(VoiceState.TEST_INTENT)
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
        elif isinstance(result, str) and (
            self._stream_speak is not None or self._stream_scoped is not None
        ):
            self._start_stream(result)
        elif isinstance(result, str) and self._synthesize is not None:
            self._submit(VoiceState.SYNTHESIZING, self._synthesize, result)
        elif isinstance(result, str) and self._speak is not None:
            self._start_playback(lambda: self._speak_text(result))
        else:
            self._reset(VoiceState.FAILED)

    def _start_stream(self, text: str) -> None:
        try:
            if self._stream_scoped is not None and self._scope is not None:
                self._stream = self._stream_scoped(text, self._scope, self.notification_active)
            elif self._stream_speak is not None:
                self._stream = self._stream_speak(text)
            else:
                raise ValueError("No scoped speech player")
            self._playback = self._stream
        except Exception:
            self._reset(VoiceState.FAILED)
        else:
            self.state = VoiceState.SYNTHESIZING

    def cloud_playback_label(self, scope: VoiceScope | None) -> str:
        stream = self._stream
        if stream is None or scope is None or scope != self._scope:
            return ""
        if not getattr(stream, "cloud_attempted", False):
            return ""
        return "AI-generated voice · OpenAI" if stream.started else "Trying OpenAI playback…"

    @property
    def speech_pending(self) -> bool:
        return self.state in (VoiceState.SPEAKING, VoiceState.SYNTHESIZING)

    def stop_speaking(self) -> None:
        """Stop output and pending synthesis, but keep the scoped text answer."""
        if not self.speech_pending:
            return
        self._finish_voice_work()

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
        self._finish_voice_work()

    def _finish_voice_work(self) -> None:
        self._stage_timer = None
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
            self._playback = self._stream = None
        if self.state is not VoiceState.CLEANUP_UNCONFIRMED:
            self._reset(VoiceState.OFF)

    def _reset(self, state: VoiceState) -> None:
        self.notification_active = False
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
            if self._measure:
                timer = _StageTimer(state)
                self._stage_timer = timer
                self._future = self._worker.submit(self._timed, timer, call, *args, **kwargs)
            else:
                self._future = self._worker.submit(call, *args, **kwargs)
            self.state = state
        except Exception:
            self._stage_timer = None
            self._reset(VoiceState.FAILED)

    def _timed[**P](
        self,
        timer: _StageTimer,
        call: Callable[P, str | bytes | None],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> str | bytes | None:
        started = self._clock()
        try:
            return call(*args, **kwargs)
        finally:
            # The owner reads the result only after the Future is done.
            timer.seconds = max(0.0, self._clock() - started)


def _is_branch_question(text: str | None) -> bool:
    if not text or len(text) > _MAX_TRANSCRIPT:
        return False
    return re.fullmatch(r"what\s+branch\s+am\s+i\s+on[?.!]?", text.strip().casefold()) is not None


def _is_failures_question(text: str) -> bool:
    return len(text) <= _MAX_TRANSCRIPT and (
        re.fullmatch(r"which\s+ones\s+failed[?.!]?$", text.strip().casefold()) is not None
    )


def _is_summary_question(text: str) -> bool:
    return (
        len(text) <= _MAX_TRANSCRIPT
        and re.fullmatch(r"summarize\s+these\s+test\s+failures[?.!]?$", text.strip().casefold())
        is not None
    )


def _is_test_request(text: str) -> bool:
    return len(text) <= _MAX_TRANSCRIPT and (
        re.fullmatch(r"run\s+the\s+tests[.!]?", text.strip().casefold()) is not None
    )
