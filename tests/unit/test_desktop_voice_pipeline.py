"""Voice orchestration with fake engines and typed dispatcher replies.

Advance queued work by hand to test scope changes between stages and forbid
late output or mutation after cancellation.
"""

from collections.abc import Callable
from concurrent.futures import Executor, Future
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from jeff.application.dispatch import DispatchReply, ProjectCall, ProjectClient
from jeff.application.questions import BranchAnswer, BranchData, QuestionSuccess
from jeff.application.runtime import RuntimeIdentityData
from jeff.interfaces.desktop.voice_pipeline import (
    RecognitionRequest,
    VoicePipeline,
    VoiceScope,
    VoiceState,
    spoken_branch,
)


class Speaker:
    finished = False
    stopped = False

    def done(self) -> bool:
        return self.finished

    def stop(self) -> None:
        self.stopped = True


class Rig:
    def __init__(self) -> None:
        self.scope = VoiceScope(Path("/fixture"), uuid4(), uuid4())
        self.closed = False
        self.transcript = "What branch am I on?"
        self.requests: list[VoiceScope] = []
        self.spoken: list[str] = []
        self.player = Speaker()
        self.tasks: list[tuple[Future[str | bytes | None], Callable[[], str | bytes | None]]] = []
        self.cancelled = 0
        worker = Mock(spec=Executor)
        worker.submit.side_effect = self.submit
        self.pipeline = VoicePipeline(worker, self.recognize, self.ask, self.speak)

    def submit[**P](
        self, work: Callable[P, str | bytes | None], *args: P.args, **kwargs: P.kwargs
    ) -> Future[str | bytes | None]:
        future: Future[str | bytes | None] = Future()
        self.tasks.append((future, lambda: work(*args, **kwargs)))
        return future

    def run_next(self) -> None:
        future, run = self.tasks.pop(0)
        if future.running() or future.set_running_or_notify_cancel():
            future.set_result(run())

    def recognize(self, pcm: bytes, sample_rate: int) -> str:
        assert self.closed and pcm == b"\x01\x00" and sample_rate == 8_000
        return self.transcript

    def ask(self, scope: VoiceScope) -> str:
        self.requests.append(scope)
        return "The current branch is main."

    def speak(self, text: str) -> Speaker:
        self.spoken.append(text)
        return self.player

    def close(self) -> bool:
        self.closed = True
        return True

    def release_audio(self) -> None:
        assert self.pipeline.begin(self.scope, 8_000)
        assert self.pipeline.append(b"\x01\x00")
        assert self.tasks == []
        self.pipeline.release(self.close)


def test_stream_reports_speaking_only_after_output_starts() -> None:
    rig = Rig()
    worker = Mock(spec=Executor)
    worker.submit.side_effect = rig.submit
    stream = Mock(spec=["started", "done", "stop"])
    stream.started = False
    stream.done.return_value = False
    play = Mock(return_value=stream)
    rig.pipeline = VoicePipeline(worker, rig.recognize, rig.ask, stream_speak=play)
    rig.release_audio()
    for _ in range(2):
        rig.run_next()
        rig.pipeline.poll(rig.scope)
    play.assert_called_once_with("The current branch is main.")
    assert rig.pipeline.state is VoiceState.SYNTHESIZING
    rig.pipeline.poll(rig.scope)
    assert rig.pipeline.state is VoiceState.SYNTHESIZING
    stream.started = True
    rig.pipeline.poll(rig.scope)
    assert rig.pipeline.state.value == VoiceState.SPEAKING.value
    rig.pipeline.stop_speaking()
    stream.stop.assert_called_once()
    assert rig.pipeline.state.value == VoiceState.OFF.value
    assert rig.pipeline.answer_for(rig.scope) == "The current branch is main."


@pytest.mark.parametrize("scenario", ["selected", "missing", "changed_before_reply"])
def test_summary_voice_uses_only_the_final_utterance_and_selected_job(scenario: str) -> None:
    rig = Rig()
    rig.transcript = "Summarize these test failures."
    if scenario != "missing":
        rig.scope = replace(rig.scope, summary_job_id=uuid4())
    summary = Mock(return_value="One assertion failed.")
    lookup = Mock(return_value=None if scenario == "missing" else summary)
    rig.release_audio()
    lookup.assert_not_called()
    rig.run_next()
    rig.pipeline.poll(rig.scope, select_summary=lookup)
    lookup.assert_called_once_with(rig.scope)
    assert rig.closed and not rig.spoken and not rig.requests
    rig.run_next()
    if scenario == "changed_before_reply":
        changed = replace(rig.scope, summary_job_id=uuid4())
        rig.pipeline.poll(changed, select_summary=lookup)
        assert not rig.spoken and rig.pipeline.answer_for(changed) is None
    else:
        rig.pipeline.poll(rig.scope, select_summary=lookup)
        assert rig.spoken == [
            "Select a saved pytest job before asking for a summary."
            if scenario == "missing"
            else "One assertion failed."
        ]
    if scenario == "missing":
        summary.assert_not_called()
    else:
        summary.assert_called_once_with()


def test_release_then_recognize_then_dispatch_then_speak() -> None:
    rig = Rig()
    rig.release_audio()
    assert rig.closed and rig.pipeline.state is VoiceState.RECOGNIZING
    rig.run_next()
    rig.pipeline.poll(rig.scope)
    assert rig.pipeline.state.value == VoiceState.ASKING.value and not rig.spoken
    rig.run_next()
    rig.pipeline.poll(rig.scope)
    assert rig.pipeline.state.value == VoiceState.SPEAKING.value
    assert rig.requests == [rig.scope] and rig.spoken == ["The current branch is main."]
    rig.pipeline.cancel()
    assert rig.player.stopped and rig.pipeline.state.value == VoiceState.OFF.value


@pytest.mark.parametrize("text", ["run the tests", "what branch am I on and run the tests", ""])
def test_other_transcripts_cannot_reach_dispatch(text: str) -> None:
    rig = Rig()
    rig.transcript = text
    rig.release_audio()
    rig.run_next()
    rig.pipeline.poll(rig.scope)
    assert rig.pipeline.state is VoiceState.UNSUPPORTED and rig.tasks == []


@pytest.mark.parametrize("text", ["Approve", "Start the run", "Run the tests and approve"])
def test_test_preview_rejects_spoken_authority_or_compound_requests(text: str) -> None:
    rig = Rig()
    rig.transcript = text
    worker = Mock(spec=Executor)
    worker.submit.side_effect = rig.submit
    rig.pipeline = VoicePipeline(
        worker, rig.recognize, rig.ask, rig.speak, preview_test_intent=True
    )
    rig.release_audio()
    rig.run_next()
    rig.pipeline.poll(rig.scope)
    assert rig.pipeline.state is VoiceState.UNSUPPORTED
    assert rig.pipeline.test_intent_for(rig.scope) is None
    assert not rig.tasks and not rig.requests and not rig.spoken


@pytest.mark.parametrize("from_window", [False, True])
def test_failure_followup_uses_the_selected_job_reader_without_proposal(from_window: bool) -> None:
    rig = Rig()
    rig.transcript = "Which ones failed?"
    worker = Mock(spec=Executor)
    worker.submit.side_effect = rig.submit
    lookup = Mock(return_value="1 failed and 1 passed.")
    select = Mock(return_value=lookup)
    rig.pipeline = VoicePipeline(
        worker, rig.recognize, rig.ask, rig.speak, select_failures=None if from_window else select
    )
    rig.release_audio()
    rig.run_next()
    rig.pipeline.poll(rig.scope, select_failures=select if from_window else None)
    select.assert_called_once_with(rig.scope)
    lookup.assert_not_called()
    rig.run_next()
    rig.pipeline.poll(rig.scope)
    assert rig.spoken == ["1 failed and 1 passed."]
    assert rig.requests == [] and rig.pipeline.test_intent_for(rig.scope) is None


def test_proof_timings_distinguish_stage_latency_and_clear_on_cancel() -> None:
    rig = Rig()
    worker = Mock(spec=Executor)
    worker.submit.side_effect = rig.submit
    ticks = iter([1.0, 1.8, 2.0, 2.125, 3.0, 5.5])
    rig.pipeline = VoicePipeline(
        worker,
        rig.recognize,
        rig.ask,
        synthesize=lambda _: b"WAV",
        play=lambda _: rig.player,
        measure=True,
        clock=lambda: next(ticks),
    )
    rig.release_audio()
    assert rig.pipeline.timings_for(rig.scope) == ()
    for _ in range(3):
        rig.run_next()
        rig.pipeline.poll(rig.scope)
    timings = rig.pipeline.timings_for(rig.scope)
    assert [state for state, _ in timings] == [
        VoiceState.RECOGNIZING,
        VoiceState.ASKING,
        VoiceState.SYNTHESIZING,
    ]
    assert [seconds for _, seconds in timings] == pytest.approx([0.8, 0.125, 2.5])
    assert rig.pipeline.timings_for(None) == ()
    rig.pipeline.cancel()
    assert rig.pipeline.timings_for(rig.scope) == ()


def test_scoped_recognition_reports_cloud_and_fences_token_on_cancel() -> None:
    rig = Rig()
    worker = Mock(spec=Executor)
    worker.submit.side_effect = rig.submit
    seen: list[RecognitionRequest] = []

    def recognize(request: RecognitionRequest, audio: bytes, rate: int) -> str:
        assert request.scope == rig.scope and rig.closed
        assert (audio, rate) == (b"\x01\x00", 8_000)
        seen.append(request)
        request.cloud_attempted.set()
        return "What branch am I on?"

    rig.pipeline = VoicePipeline(
        worker, rig.recognize, rig.ask, rig.speak, scoped_recognize=recognize
    )
    rig.release_audio()
    rig.run_next()
    assert rig.pipeline.cloud_attempted_for(rig.scope)
    assert not rig.pipeline.cloud_attempted_for(None)
    rig.pipeline.cancel()
    assert seen[0].cancelled.is_set()
    assert not rig.pipeline.cloud_attempted_for(rig.scope)
    rig.pipeline.poll(rig.scope)
    assert not rig.requests and not rig.spoken


def test_replaced_scope_drops_completed_recognition_without_dispatching() -> None:
    rig = Rig()
    rig.release_audio()
    rig.run_next()
    replaced = VoiceScope(rig.scope.directory, rig.scope.project_id, uuid4())
    rig.pipeline.poll(replaced)
    assert rig.pipeline.state is VoiceState.OFF
    assert not rig.tasks and not rig.requests and not rig.spoken


def test_cancellation_drops_inflight_reply_and_does_not_queue_more_work() -> None:
    rig = Rig()
    rig.release_audio()
    rig.run_next()
    rig.pipeline.poll(rig.scope)
    future, _ = rig.tasks[0]
    assert future.set_running_or_notify_cancel()
    rig.pipeline.cancel()
    assert not rig.pipeline.begin(rig.scope, 8_000)
    rig.run_next()
    rig.pipeline.poll(rig.scope)
    assert not rig.spoken
    assert rig.pipeline.begin(rig.scope, 8_000)


def test_unconfirmed_capture_closure_blocks_recognition_and_rearm() -> None:
    rig = Rig()
    assert rig.pipeline.begin(rig.scope, 8_000)
    assert rig.pipeline.append(b"\x01\x00")
    rig.pipeline.release(lambda: False)
    assert rig.pipeline.state is VoiceState.CLEANUP_UNCONFIRMED
    assert not rig.tasks and not rig.pipeline.begin(rig.scope, 8_000)


def test_audio_overflow_discards_utterance_after_confirmed_close() -> None:
    rig = Rig()
    assert rig.pipeline.begin(rig.scope, 8_000)
    assert rig.pipeline.append(bytes(480_000))
    assert not rig.pipeline.append(b"\x01\x00")
    rig.pipeline.release(rig.close)
    assert rig.closed and not rig.tasks and rig.pipeline.state is VoiceState.FAILED


@pytest.mark.parametrize("cancel", [False, True])
def test_synthesis_is_off_loop_and_cancelled_audio_never_plays(cancel: bool) -> None:
    rig = Rig()
    worker = Mock(spec=Executor)
    worker.submit.side_effect = rig.submit
    synthesize = Mock(return_value=b"WAV")
    play = Mock(return_value=rig.player)
    abort = Mock()
    rig.pipeline = VoicePipeline(
        worker, rig.recognize, rig.ask, synthesize=synthesize, play=play, cancel_work=abort
    )
    rig.release_audio()
    for _ in range(2):
        rig.run_next()
        rig.pipeline.poll(rig.scope)
    assert rig.pipeline.state is VoiceState.SYNTHESIZING
    synthesize.assert_not_called()
    if cancel:
        assert rig.tasks[0][0].set_running_or_notify_cancel()
        rig.pipeline.cancel()
        abort.assert_called_once()
    rig.run_next()
    rig.pipeline.poll(rig.scope)
    if cancel:
        play.assert_not_called()
    else:
        play.assert_called_once_with(b"WAV")
        assert rig.pipeline.state.value == VoiceState.SPEAKING.value


def test_branch_adapter_uses_typed_dispatch_and_refuses_mismatched_reply() -> None:
    rig = Rig()
    client = Mock(spec=ProjectClient)

    def reply(call: ProjectCall) -> DispatchReply:
        assert call.directory == rig.scope.directory
        assert call.operation == "ask" and call.question == "what branch am I on?"
        return DispatchReply(
            request_id=call.request_id,
            identity=RuntimeIdentityData(instance_id=rig.scope.daemon_id, pid=44),
            result=QuestionSuccess(
                data=BranchAnswer(
                    project_id=str(rig.scope.project_id),
                    root=str(rig.scope.directory),
                    observed_at=datetime.now(UTC),
                    branch=BranchData(name="main", commit="1" * 40, detached=False, unborn=False),
                )
            ),
        )

    client.execute.side_effect = reply
    assert spoken_branch(client, rig.scope) == "The current branch is main."
    replaced = VoiceScope(rig.scope.directory, rig.scope.project_id, uuid4())
    assert spoken_branch(client, replaced) is None
