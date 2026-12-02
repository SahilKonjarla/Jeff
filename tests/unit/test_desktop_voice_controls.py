"""Offscreen desktop voice wiring; all microphone and shortcut calls are fakes.

Explicitly advancing fake futures separates capture, transcription, playback,
and late results from Qt rendering without a live provider or audio device.
"""

from collections.abc import Callable, Iterator
from concurrent.futures import Executor, Future
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock
from uuid import uuid4

import pytest

from jeff.application.execution.watch import JobNotification, WatchInbox, notification_id_for
from jeff.application.voice_capture import CaptureEvent
from jeff.application.voice_shortcut import DEFAULT_SHORTCUT, HotkeyUnavailable, Shortcut
from jeff.interfaces.desktop.inbox import InboxResult
from jeff.interfaces.desktop.voice_pipeline import VoicePipeline, VoiceScope
from jeff.interfaces.desktop.voice_preview import VoiceLiveOptions, VoicePreview

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication, QWidget  # type: ignore[import-not-found,unused-ignore]


class FakeCapture:
    capture_may_be_open = False
    calls = 0
    fail_close = False
    released_audio: tuple[int, bytes] | None = None
    preview: tuple[int, bytes] | None = None

    def press(self) -> CaptureEvent:
        self.calls += 1
        self.capture_may_be_open = True
        return CaptureEvent.OPENED

    def release(self) -> CaptureEvent:
        if self.fail_close:
            return CaptureEvent.CLOSE_UNCONFIRMED
        self.capture_may_be_open = False
        return CaptureEvent.RELEASED

    def poll(self) -> CaptureEvent | None:
        return None

    def preview_audio(self) -> tuple[int, bytes] | None:
        return self.preview

    def take_audio(self) -> tuple[int, bytes] | None:
        audio, self.released_audio = self.released_audio, None
        return audio

    def shutdown(self) -> CaptureEvent | None:
        if self.fail_close:
            return CaptureEvent.CLOSE_UNCONFIRMED
        self.capture_may_be_open = False
        return CaptureEvent.SHUTDOWN


class Rig:
    def __init__(self, app: "QApplication", window: "QWidget", *, proof: bool = True) -> None:
        from jeff.interfaces.desktop.voice_controls import VoiceControls

        self.app, self.window = app, window
        self.capture = FakeCapture()
        self.scope = VoiceScope(Path("/fixture"), uuid4(), uuid4())
        self.propose = Mock(return_value=True)
        self.play = Mock()
        self.play.return_value.done.return_value = False
        self.worker = Mock(spec=Executor)
        self.worker.submit.return_value = Future[str]()
        self.scoped_recognize = Mock()
        self.preview_worker = Mock(spec=Executor)
        self.preview_worker.submit.return_value = Future[str]()
        self.cue = Mock()
        self.cue.return_value.done.return_value = False
        self.pipeline = VoicePipeline(
            self.worker,
            Mock(),
            Mock(),
            synthesize=Mock(),
            play=self.play,
            preview_test_intent=True,
            scoped_recognize=self.scoped_recognize,
        )
        self.edge: Callable[[bool], None] = lambda _: None
        self.registered: list[Shortcut] = []
        self.closed = 0
        self.problem: str | None = None
        self.conflict = False
        self.quiet = False
        self.now = 0.0
        self.voice: VoiceControls = VoiceControls(
            window,
            lambda: DEFAULT_SHORTCUT,
            capture=lambda: self.capture,
            register=self.register,
            input_problem=lambda: self.problem,
            clock=lambda: self.now,
            wall=lambda: self.now,
            pipeline=self.pipeline,
            scope=lambda: self.scope,
            propose=self.propose if proof else None,
            quiet=lambda: self.quiet,
            spoken_notifications=True,
            live=VoiceLiveOptions(VoicePreview(self.preview_worker, Mock(), Mock()), self.cue),
        )
        self.voice.cue_enabled.setChecked(False)

    def register(self, shortcut: Shortcut, edge: Callable[[bool], None]) -> "Rig":
        if self.conflict:
            raise HotkeyUnavailable("Shortcut unavailable.")
        self.registered.append(shortcut)
        self.edge = edge
        return self

    def close(self) -> None:
        self.closed += 1

    def start(self) -> None:
        self.voice.set_ready(True)
        self.voice.arm_button.click()
        self.edge(True)
        self.app.processEvents()
        assert self.capture.capture_may_be_open


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    app = widgets.QApplication.instance() or widgets.QApplication([])
    window = widgets.QWidget()
    current = Rig(app, window)
    window.show()
    app.processEvents()
    try:
        yield current
    finally:
        current.voice.dispose()
        window.close()
        app.processEvents()


def test_bundled_permission_requires_explicit_click_and_never_arms(rig: Rig) -> None:
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from jeff.application.voice_diagnostics import AudioDeviceStatus, AudioRoute
    from jeff.bootstrap.desktop_voice import desktop_device_settings
    from jeff.infrastructure.mac_audio import (
        DefaultInputStatus,
        MicrophoneDiagnostics,
        MicrophonePermission,
    )

    request = Mock(return_value=True)
    read = Mock(
        return_value=MicrophoneDiagnostics(
            MicrophonePermission.NOT_DETERMINED, DefaultInputStatus.AVAILABLE, "Fixture mic"
        )
    )
    output = Mock(return_value=AudioRoute(AudioDeviceStatus.AVAILABLE, "Built-in speakers"))
    add_settings = desktop_device_settings(request, read, output)
    page = widgets.QWidget(rig.window)
    add_settings(widgets.QVBoxLayout(page))
    groups = {group.title(): group for group in page.findChildren(widgets.QGroupBox)}
    speakers = groups["Speaker diagnostics"]
    label = speakers.findChild(widgets.QLabel)
    assert label.text() == "System Default output: Built-in speakers"
    output.return_value = AudioRoute(AudioDeviceStatus.AVAILABLE, "Headphones")
    speakers.findChild(widgets.QPushButton).click()
    assert label.text() == "System Default output: Headphones"
    assert output.call_count == 2
    button = groups["Microphone diagnostics"].findChild(widgets.QPushButton)
    assert button.text() == "Request microphone access" and button.isEnabled()
    request.assert_not_called()
    button.click()
    button.click()
    request.assert_called_once_with()
    assert not button.isEnabled()
    assert not rig.registered and not rig.capture.calls

    reopened = widgets.QWidget(rig.window)
    read.return_value = MicrophoneDiagnostics(
        MicrophonePermission.DENIED, DefaultInputStatus.AVAILABLE, "Fixture mic"
    )
    add_settings(widgets.QVBoxLayout(reopened))
    assert not reopened.findChild(widgets.QPushButton).isEnabled()
    assert "System Settings" in reopened.findChild(widgets.QLabel).text()


def test_tone_finishes_before_capture_and_early_release_never_opens(rig: Rig) -> None:
    rig.voice.cue_enabled.setChecked(True)
    rig.voice.set_ready(True)
    rig.voice.arm_button.click()
    rig.edge(True)
    rig.app.processEvents()
    assert not rig.capture.capture_may_be_open
    rig.cue.assert_called_once()
    rig.edge(False)
    rig.app.processEvents()
    rig.cue.return_value.stop.assert_called_once()
    assert rig.capture.calls == 0
    rig.edge(True)
    rig.app.processEvents()
    rig.cue.return_value.done.return_value = True
    rig.voice.poll()
    assert rig.capture.capture_may_be_open and rig.capture.calls == 1


def test_no_playback_skips_activation_tone(rig: Rig) -> None:
    rig.voice.cue_enabled.setChecked(True)
    rig.voice.silent.setChecked(True)
    rig.start()
    rig.cue.assert_not_called()


def test_local_preview_while_held_never_dispatches_and_clears_on_release(rig: Rig) -> None:
    rig.voice.preview_enabled.setChecked(True)
    preview: Future[str] = Future()
    rig.preview_worker.submit.return_value = preview
    rig.start()
    rig.capture.preview = (24_000, bytes(48_000))
    rig.voice.poll()
    rig.preview_worker.submit.assert_called_once()
    rig.worker.submit.assert_not_called()
    preview.set_result("run the tests")
    rig.voice.poll()
    assert "Local preview: run the tests" == rig.voice.preview_line.text()
    assert not rig.voice.proposal_button.isVisible()
    rig.edge(False)
    rig.app.processEvents()
    assert not rig.voice.preview_line.text()
    rig.worker.submit.assert_not_called()


def test_stop_speaking_keeps_answer_and_does_not_open_mic(rig: Rig) -> None:
    recognize: Future[str] = Future()
    answer: Future[str] = Future()
    synthesize: Future[bytes] = Future()
    rig.worker.submit.side_effect = [recognize, answer, synthesize]
    rig.start()
    rig.capture.released_audio = (48_000, b"\x01\x00")
    rig.edge(False)
    rig.app.processEvents()
    recognize.set_result("What branch am I on?")
    rig.voice.poll()
    answer.set_result("The current branch is main.")
    rig.voice.poll()
    rig.voice.stop_speech.click()
    assert synthesize.cancelled()
    assert rig.voice.answer.text() == "Jeff: The current branch is main."
    assert "Speech stopped" in rig.voice.status.text()
    assert not rig.capture.capture_may_be_open and rig.capture.calls == 1


def test_arm_registers_without_opening_and_tracks_release(rig: Rig) -> None:
    from jeff.interfaces.desktop.voice_controls import MicrophoneActivity

    seen: list[MicrophoneActivity] = []
    rig.voice.microphone_activity_changed.connect(seen.append)
    assert rig.voice.microphone_activity is MicrophoneActivity.OFF
    rig.voice.arm_button.click()
    assert rig.registered == []
    rig.voice.set_ready(True)
    rig.voice.arm_button.click()
    assert rig.registered == [DEFAULT_SHORTCUT]
    assert rig.capture.calls == 0 and not seen
    rig.edge(True)
    rig.app.processEvents()
    assert "STARTING" in rig.voice.status.text()
    rig.voice.poll()
    assert "CAPTURING" in rig.voice.status.text()
    rig.edge(False)
    rig.app.processEvents()
    assert not rig.capture.capture_may_be_open
    assert "Mic OFF" in rig.voice.status.text()
    assert seen == [
        MicrophoneActivity.STARTING,
        MicrophoneActivity.CAPTURING,
        MicrophoneActivity.OFF,
    ]


@pytest.mark.parametrize("event", [CaptureEvent.NO_SPEECH, CaptureEvent.OWNERSHIP_LOST])
def test_capture_stops_in_menu_status_while_key_is_still_held(
    rig: Rig, event: CaptureEvent, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jeff.interfaces.desktop.voice_controls import MicrophoneActivity

    rig.start()
    assert rig.voice.microphone_activity is MicrophoneActivity.STARTING
    rig.voice.poll()
    assert rig.voice.microphone_activity.value == MicrophoneActivity.CAPTURING.value

    def stop_capture() -> CaptureEvent:
        rig.capture.capture_may_be_open = False
        return event

    monkeypatch.setattr(rig.capture, "poll", stop_capture)
    rig.voice.poll()
    assert rig.voice.microphone_activity.value == MicrophoneActivity.OFF.value
    assert not rig.capture.capture_may_be_open


@pytest.mark.parametrize("cause", ["hide", "disconnect", "quit", "clock gap"])
def test_lifecycle_stops_capture_and_ignores_stale_edges(rig: Rig, cause: str) -> None:
    rig.start()
    old = rig.edge
    if cause == "hide":
        rig.window.hide()
    elif cause == "disconnect":
        rig.voice.set_ready(False)
        rig.voice.set_ready(True)
    elif cause == "quit":
        rig.voice.dispose()
    else:
        rig.now = 10.0
        rig.voice.poll()
    old(True)
    rig.app.processEvents()
    assert not rig.capture.capture_may_be_open
    assert rig.closed == rig.capture.calls == len(rig.registered) == 1
    assert "Mic OFF" in rig.voice.status.text()


@pytest.mark.parametrize("same_scope", [True, False])
def test_speech_handoff_waits_for_release_and_matches_held_scope(
    rig: Rig, same_scope: bool
) -> None:
    rig.start()
    rig.worker.submit.assert_not_called()
    rig.capture.released_audio = (48_000, b"\x02\x00")
    if not same_scope:
        rig.scope = VoiceScope(rig.scope.directory, uuid4(), rig.scope.daemon_id)
    rig.edge(False)
    rig.app.processEvents()
    assert not rig.capture.capture_may_be_open and rig.capture.released_audio is None
    if same_scope:
        rig.worker.submit.assert_called_once()
        assert "Processing speech locally" in rig.voice.status.text()
    else:
        rig.worker.submit.assert_not_called()


def test_no_playback_shows_scoped_answer_but_not_transcript(rig: Rig) -> None:
    recognized: Future[str] = Future()
    branch: Future[str] = Future()
    rig.worker.submit.side_effect = [recognized, branch]
    rig.voice.silent.setChecked(True)
    rig.start()
    rig.capture.released_audio = (48_000, b"\x01\x00")
    rig.edge(False)
    rig.app.processEvents()
    recognized.set_result("What branch am I on?")
    rig.voice.poll()
    assert rig.voice.answer.text() == ""
    branch.set_result("The current branch is main.")
    rig.voice.poll()
    assert rig.voice.answer.text() == "Jeff: The current branch is main."
    assert rig.voice.source.text() == "Transcribed by Local Ollama"
    assert "Mic OFF" in rig.voice.status.text()
    assert rig.worker.submit.call_count == 2
    rig.voice.set_ready(False)
    assert rig.voice.answer.text() == ""


@pytest.mark.parametrize("success", [True, False])
def test_cloud_provenance_distinguishes_attempt_from_completion(rig: Rig, success: bool) -> None:
    recognized: Future[str] = Future()
    rig.worker.submit.return_value = recognized
    rig.start()
    rig.capture.released_audio = (48_000, b"\x01\x00")
    rig.edge(False)
    rig.app.processEvents()
    token = rig.worker.submit.call_args.args[1]
    token.cloud_attempted.set()
    rig.voice.poll()
    assert rig.voice.source.text() == "Trying OpenAI transcription…"
    if success:
        token.cloud_completed.set()
        recognized.set_result("an unsupported phrase")
    else:
        recognized.set_exception(OSError("Cloud request failed"))
    rig.voice.poll()
    assert rig.voice.source.text() == (
        "Transcribed by OpenAI" if success else "OpenAI transcription did not complete"
    )
    rig.voice.disarm()
    assert rig.voice.source.text() == ""


def test_playback_preferences_live_in_voice_settings(rig: Rig) -> None:
    widgets = pytest.importorskip("PySide6.QtWidgets")
    dialog = widgets.QDialog(rig.window)
    layout = widgets.QVBoxLayout(dialog)
    rig.voice.add_settings(layout)
    assert rig.voice.silent.isHidden() and rig.voice.spoken.isHidden()
    for toggle in dialog.findChildren(widgets.QCheckBox):
        toggle.setChecked(True)
    assert rig.voice.silent.isChecked() and rig.voice.spoken.isChecked()


def test_voice_test_request_shows_preview_but_sends_no_proposal(rig: Rig) -> None:
    recognized: Future[str] = Future()
    rig.worker.submit.return_value = recognized
    rig.start()
    rig.capture.released_audio = (48_000, b"\x01\x00")
    rig.edge(False)
    rig.app.processEvents()
    recognized.set_result("Run the tests.")
    rig.voice.poll()
    assert "Heard: Run the tests." in rig.voice.answer.text()
    assert "Project: /fixture" in rig.voice.answer.text()
    assert "Profile: pytest" in rig.voice.answer.text()
    assert "No proposal was sent" in rig.voice.answer.text()
    assert not rig.voice.proposal_button.isEnabled()
    rig.propose.assert_not_called()
    rig.worker.submit.assert_called_once()
    rig.scope = VoiceScope(rig.scope.directory, rig.scope.project_id, uuid4())
    rig.voice.poll()
    assert rig.voice.answer.text() == ""
    rig.worker.submit.assert_called_once()


def test_ordinary_voice_test_preview_never_submits_a_proposal(rig: Rig) -> None:
    ordinary = Rig(rig.app, rig.window, proof=False)
    try:
        recognized: Future[str] = Future()
        ordinary.worker.submit.return_value = recognized
        ordinary.start()
        ordinary.capture.released_audio = (48_000, b"\x01\x00")
        ordinary.edge(False)
        ordinary.app.processEvents()
        recognized.set_result("Run the tests.")
        ordinary.voice.poll()
        ordinary.voice.set_proposal_available(True)
        assert "No proposal was sent" in ordinary.voice.answer.text()
        assert "Request pytest run in the Jobs tab" in ordinary.voice.answer.text()
        assert ordinary.voice.proposal_button.isHidden()
        ordinary.propose.assert_not_called()
        ordinary.worker.submit.assert_called_once()
    finally:
        ordinary.voice.dispose()


def test_request_button_consumes_current_voice_intent_once(rig: Rig) -> None:
    recognized: Future[str] = Future()
    rig.worker.submit.return_value = recognized
    rig.start()
    rig.capture.released_audio = (48_000, b"\x01\x00")
    rig.edge(False)
    rig.app.processEvents()
    recognized.set_result("Run the tests.")
    rig.voice.poll()
    rig.voice.set_proposal_available(True)
    rig.voice.proposal_button.click()
    rig.voice.proposal_button.click()
    rig.propose.assert_called_once()
    intent = rig.propose.call_args.args[0]
    assert intent.scope == rig.scope and intent.heard == "Run the tests."
    assert not rig.voice.proposal_button.isEnabled() and not rig.voice.answer.text()


def test_disarm_reports_cancellation_and_drops_late_reply(rig: Rig) -> None:
    recognized: Future[str] = Future()
    branch: Future[str] = Future()
    rig.worker.submit.side_effect = [recognized, branch]
    rig.start()
    rig.capture.released_audio = (48_000, b"\x01\x00")
    rig.edge(False)
    rig.app.processEvents()
    recognized.set_result("What branch am I on?")
    rig.voice.poll()
    assert branch.set_running_or_notify_cancel()
    rig.voice.disarm_button.click()
    branch.set_result("The current branch is main.")
    rig.voice.poll()
    assert "Speech request canceled" in rig.voice.status.text()
    assert rig.voice.answer.text() == ""


def notification(rig: Rig) -> tuple[InboxResult, JobNotification]:
    job = uuid4()
    notice = JobNotification(
        job_id=job,
        notification_id=notification_id_for(rig.scope.project_id, job),
        outcome="passed",
        exit_code=0,
    )
    inbox = WatchInbox(project_id=rig.scope.project_id, notifications=(notice,))
    return InboxResult("pending", inbox, rig.scope.daemon_id), notice


def test_spoken_notification_is_opt_in_and_never_arms_or_opens_mic(rig: Rig) -> None:
    result, notice = notification(rig)
    synthesis: Future[bytes] = Future()
    rig.worker.submit.return_value = synthesis
    rig.voice.set_ready(True)
    rig.voice.speak_completion(result, notice)
    rig.worker.submit.assert_not_called()
    rig.voice.spoken.setChecked(True)
    rig.voice.speak_completion(result, notice)
    assert rig.pipeline.notification_active
    rig.worker.submit.assert_called_once()
    synthesis.set_result(b"WAV")
    rig.voice.poll()
    rig.play.assert_called_once_with(b"WAV")
    assert not rig.registered and rig.capture.calls == 0
    rig.quiet = True
    rig.voice.mute_notification_if_needed()
    rig.play.return_value.stop.assert_called_once()
    assert not rig.pipeline.notification_active


@pytest.mark.parametrize("block", ["armed", "no playback", "quiet", "replacement daemon"])
def test_spoken_notification_drops_ineligible_delivery(rig: Rig, block: str) -> None:
    result, notice = notification(rig)
    rig.voice.set_ready(True)
    rig.voice.spoken.setChecked(True)
    if block == "armed":
        rig.start()
    elif block == "no playback":
        rig.voice.silent.setChecked(True)
    elif block == "quiet":
        rig.quiet = True
    else:
        result = InboxResult(result.message, result.inbox, uuid4())
    rig.voice.speak_completion(result, notice)
    rig.worker.submit.assert_not_called()
    rig.play.assert_not_called()


def test_unconfirmed_closure_is_not_off_and_blocks_rearm(rig: Rig) -> None:
    from jeff.interfaces.desktop.voice_controls import MicrophoneActivity

    rig.start()
    seen: list[MicrophoneActivity] = []
    rig.voice.microphone_activity_changed.connect(seen.append)
    rig.capture.fail_close = True
    rig.edge(False)
    rig.app.processEvents()
    assert "cleanup unconfirmed" in rig.voice.status.text()
    assert "Mic OFF" not in rig.voice.status.text()
    assert not rig.voice.arm_button.isEnabled()
    assert rig.closed == 1
    assert seen == [MicrophoneActivity.CLEANUP_UNCONFIRMED]
    assert rig.voice.microphone_activity is MicrophoneActivity.CLEANUP_UNCONFIRMED

    rig.capture.fail_close = False
    rig.voice.disarm()
    assert seen[-1] is MicrophoneActivity.OFF
    assert not rig.voice.arm_button.isEnabled()


def test_permission_and_shortcut_conflict_never_open_input(rig: Rig) -> None:
    rig.voice.set_ready(True)
    rig.problem = "Microphone permission: not_determined for this desktop process."
    rig.voice.arm_button.click()
    assert "not_determined" in rig.voice.status.text()
    assert not rig.registered
    rig.problem = None
    rig.conflict = True
    rig.voice.arm_button.click()
    assert "Shortcut unavailable" in rig.voice.status.text()
    assert not rig.registered and rig.capture.calls == 0
