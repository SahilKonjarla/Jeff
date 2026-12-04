"""Desktop voice controls; the shared widget never requests permission.

Ordinary desktop can answer a local branch question. Desktop Proof can also
present a completion alert while disarmed, without owning the microphone.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic, time
from typing import Protocol

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.execution.watch import JobNotification
from jeff.application.voice_capture import CaptureEvent
from jeff.application.voice_shortcut import (
    HotkeyUnavailable,
    RegisterShortcut,
    Registration,
    Shortcut,
    unavailable_shortcut,
)

from .inbox import InboxResult
from .session import PYTEST_INPUTS, PYTEST_PROFILE
from .voice_pipeline import (
    FailureLookup,
    Playback,
    VoicePipeline,
    VoiceScope,
    VoiceState,
    VoiceTestIntent,
)
from .voice_preview import NO_LIVE_OPTIONS, VoiceLiveOptions

_EVENT_GAP_SECONDS = 2.0
_POLL_INTERVAL_MS = 100
_CUE_INTERVAL_MS = 15


class MicrophoneActivity(StrEnum):
    """Owned capture state, distinct from arming and from speech playback."""

    OFF = "Off"
    STARTING = "Starting"
    CAPTURING = "Capturing"
    CLEANUP_UNCONFIRMED = "Cleanup unconfirmed"


class Capture(Protocol):
    """Capture adapter for one arm, with fail-closed shutdown reporting."""

    @property
    def capture_may_be_open(self) -> bool: ...

    def press(self) -> CaptureEvent | None: ...

    def release(self) -> CaptureEvent | None: ...

    def poll(self) -> CaptureEvent | None: ...

    def shutdown(self) -> CaptureEvent | None: ...

    def take_audio(self) -> tuple[int, bytes] | None: ...

    def preview_audio(self) -> tuple[int, bytes] | None: ...


def unavailable_input() -> str:
    """Explain why an unconfigured microphone cannot be used."""
    return "Native microphone capture is unavailable."


def unavailable_capture() -> Capture:
    """Refuse capture when the host has no injected adapter."""
    raise RuntimeError(unavailable_input())


@dataclass(frozen=True)
class VoiceDevices:
    """Host services; defaults never register a shortcut or open an input."""

    register: RegisterShortcut = unavailable_shortcut
    capture: Callable[[], Capture] = unavailable_capture
    input_problem: Callable[[], str | None] = unavailable_input


UNAVAILABLE_VOICE_DEVICES = VoiceDevices()


class VoiceControls(QtWidgets.QWidget):  # type: ignore[misc,unused-ignore]
    """Own the registration, timers and one disposable capture controller per arm."""

    microphone_activity_changed = QtCore.Signal(object)

    def __init__(
        self,
        window: QtWidgets.QWidget,
        shortcut: Callable[[], Shortcut],
        *,
        register: RegisterShortcut = unavailable_shortcut,
        capture: Callable[[], Capture] = unavailable_capture,
        input_problem: Callable[[], str | None] = unavailable_input,
        clock: Callable[[], float] = monotonic,
        wall: Callable[[], float] = time,
        pipeline: VoicePipeline | None = None,
        scope: Callable[[], VoiceScope | None] = lambda: None,
        propose: Callable[[VoiceTestIntent], bool] | None = None,
        select_failures: FailureLookup | None = None,
        select_summary: FailureLookup | None = None,
        quiet: Callable[[], bool] = lambda: False,
        spoken_notifications: bool = False,
        live: VoiceLiveOptions = NO_LIVE_OPTIONS,
    ) -> None:
        super().__init__(window)
        self._window, self._shortcut, self._register = window, shortcut, register
        self._capture_factory, self._input_problem = capture, input_problem
        self._clock, self._wall = clock, wall
        self._pipeline, self._scope = pipeline, scope
        self._propose = propose
        self._select_failures = select_failures
        self._select_summary = select_summary
        self._quiet = quiet
        self._spoken_available = spoken_notifications
        self._live = live
        self._cue: Playback | None = None
        self._cue_deadline = 0.0
        self._proposal_available = False
        self._hold_scope: VoiceScope | None = None
        self._key_held = False
        self._last_poll = self._last_wall = 0.0
        self._capture: Capture | None = None
        self._registration: Registration | None = None
        self._ready = self._blocked = self._disposed = False
        self._generation = 0
        self._microphone_activity = MicrophoneActivity.OFF
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        group = QtWidgets.QGroupBox("Voice")
        outer.addWidget(group)
        layout = QtWidgets.QVBoxLayout(group)
        row = QtWidgets.QHBoxLayout()
        layout.addLayout(row)
        self.status = QtWidgets.QLabel("Mic OFF · Connect and select a project to arm.")
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.arm_button = QtWidgets.QPushButton("Arm hold to talk")
        self.disarm_button = QtWidgets.QPushButton("Disarm")
        row.addWidget(self.status, 1)
        row.addWidget(self.arm_button)
        row.addWidget(self.disarm_button)
        self.stop_speech = QtWidgets.QPushButton("Stop speaking")
        self.stop_speech.hide()
        self.stop_speech.clicked.connect(self._stop_speaking)
        row.addWidget(self.stop_speech)
        self.silent = QtWidgets.QCheckBox("No playback", self)
        self.silent.hide()
        self.preview_enabled = QtWidgets.QCheckBox(
            "Preview recognition locally while holding", self
        )
        self.preview_enabled.hide()
        self.cue_enabled = QtWidgets.QCheckBox("Play an activation tone", self)
        self.cue_enabled.hide()
        self.cue_enabled.setChecked(live.play_cue is not None)
        self.preview_line = QtWidgets.QLabel()
        self.preview_line.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.preview_line.setWordWrap(True)
        self.preview_line.hide()
        layout.addWidget(self.preview_line)
        self.source = QtWidgets.QLabel()
        self.source.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.source.setWordWrap(True)
        self.source.hide()
        layout.addWidget(self.source)
        self.answer = QtWidgets.QLabel()
        self.answer.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.answer.setWordWrap(True)
        self.answer.hide()
        layout.addWidget(self.answer)
        self.timing = QtWidgets.QLabel()
        self.timing.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.timing.setWordWrap(True)
        self.timing.hide()
        self.details = QtWidgets.QToolButton()
        self.details.setText("Show timings")
        self.details.setCheckable(True)
        self.details.hide()
        self.details.toggled.connect(self._toggle_details)
        layout.addWidget(self.details)
        layout.addWidget(self.timing)
        self.proposal_button = QtWidgets.QPushButton("Request proposal")
        self.proposal_button.hide()
        self.proposal_button.clicked.connect(self._request_proposal)
        layout.addWidget(self.proposal_button)
        self.spoken = QtWidgets.QCheckBox("Speak completion alerts while disarmed", self)
        self.spoken.hide()
        self.spoken.toggled.connect(self.mute_notification_if_needed)
        self.silent.toggled.connect(self.mute_notification_if_needed)
        self.arm_button.clicked.connect(self.arm)
        self.disarm_button.clicked.connect(self._operator_disarm)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(_POLL_INTERVAL_MS)
        self._timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self.poll)
        window.installEventFilter(self)
        app = QtWidgets.QApplication.instance()
        if isinstance(app, QtWidgets.QApplication):
            app.applicationStateChanged.connect(self._app_state)
            app.aboutToQuit.connect(self.dispose)
        self._sync()

    @property
    def microphone_activity(self) -> MicrophoneActivity:
        """Give the menu and console one source for capture indication."""
        return self._microphone_activity

    def _set_microphone_activity(self, activity: MicrophoneActivity) -> None:
        if activity is not self._microphone_activity:
            self._microphone_activity = activity
            self.microphone_activity_changed.emit(activity)

    def add_settings(self, layout: QtWidgets.QVBoxLayout) -> None:
        if self._pipeline is None:
            return
        options = QtWidgets.QGroupBox("Voice output and notifications")
        rows = QtWidgets.QVBoxLayout(options)
        for selection, available in (
            (self.silent, True),
            (self.spoken, self._spoken_available),
            (self.preview_enabled, self._live.preview is not None),
            (self.cue_enabled, self._live.play_cue is not None),
        ):
            if available:
                toggle = QtWidgets.QCheckBox(selection.text())
                toggle.setChecked(selection.isChecked())
                toggle.toggled.connect(selection.setChecked)
                rows.addWidget(toggle)
        layout.addWidget(options)

    def _toggle_details(self, expanded: bool) -> None:
        self.details.setText("Hide timings" if expanded else "Show timings")
        self.timing.setVisible(expanded and bool(self.timing.text()))

    def set_ready(self, ready: bool) -> None:
        if self._ready == ready:
            return
        self._ready = ready
        if not ready:
            self.disarm("Connect and select a project to arm.")
        elif self._registration is None and not self._blocked:
            self.status.setText(f"Mic OFF · Shortcut: {self._shortcut().label}.")
        self._sync()

    def _sync(self) -> None:
        armed = self._registration is not None
        self.arm_button.setEnabled(self._ready and not (armed or self._blocked or self._disposed))
        self.disarm_button.setEnabled(armed)

    def arm(self) -> None:
        if (
            not self.arm_button.isEnabled()
            or not self._window.isVisible()
            or QtWidgets.QApplication.activeModalWidget() is not None
        ):
            return
        self._stop_notification()
        if self._blocked:
            return
        problem = self._input_problem()
        if problem is not None:
            self.status.setText(f"Mic OFF · {problem}")
            return
        chord = self._shortcut()
        capture = self._capture_factory()
        self._generation += 1
        generation = self._generation

        def schedule(pressed: bool) -> None:
            QtCore.QTimer.singleShot(0, self, lambda: self._edge(generation, pressed))

        try:
            self._registration = self._register(chord, schedule)
        except HotkeyUnavailable as error:
            self.status.setText(f"Mic OFF · {error}")
            return
        self._capture = capture
        self._last_poll, self._last_wall = self._clock(), self._wall()
        route = "Local Ollama after release." if self._pipeline else "Audio is discarded."
        self.status.setText(f"Mic OFF · Armed: hold {chord.label}. {route}")
        self._timer.start()
        self._sync()

    def _check_loop(self) -> bool:
        now, wall = self._clock(), self._wall()
        if not (
            0 <= now - self._last_poll <= _EVENT_GAP_SECONDS
            and 0 <= wall - self._last_wall <= _EVENT_GAP_SECONDS
            and self._window.isVisible()
            and self._ready
            and QtWidgets.QApplication.activeModalWidget() is None
        ):
            self.disarm("Desktop capture context changed. Arm again to use the mic.")
            return False
        self._last_poll, self._last_wall = now, wall
        return True

    def _edge(self, generation: int, pressed: bool) -> None:
        capture = self._capture
        if generation != self._generation or capture is None or not self._check_loop():
            return
        if pressed == self._key_held:
            return
        self._key_held = pressed
        pipeline = self._pipeline
        if pressed and pipeline is not None:
            if pipeline.speech_pending:
                pipeline.stop_speaking()
                self._sync_stop_speaking()
                if pipeline.state is VoiceState.CLEANUP_UNCONFIRMED:
                    self._render_speech(pipeline.state)
                    return
            if not pipeline.can_start:
                return
            self._hold_scope = self._scope()
            if self._hold_scope is None:
                return
        if pressed and self._begin_cue():
            return
        if not pressed and self._cue is not None and not self._stop_cue():
            self.disarm()
            return
        self._drive(capture.press if pressed else capture.release)
        if not pressed:
            self._clear_preview()
            self._handoff(capture)

    def _begin_cue(self) -> bool:
        play = self._live.play_cue
        if play is None or not self.cue_enabled.isChecked() or self.silent.isChecked():
            return False
        try:
            self._cue = play()
        except Exception:
            self.disarm("Activation tone unavailable. No microphone opened.")
        else:
            self._cue_deadline = self._clock() + 0.5
            self._timer.setInterval(_CUE_INTERVAL_MS)
            self.status.setText("Mic OFF · Activation tone…")
        return True

    def _stop_cue(self) -> bool:
        self._timer.setInterval(_POLL_INTERVAL_MS)
        if self._cue is not None:
            try:
                self._cue.stop()
            except Exception:
                self._blocked = True
                return False
            self._cue = None
        return True

    def _poll_cue(self, capture: Capture) -> bool:
        cue = self._cue
        if cue is None:
            return False
        try:
            if self._clock() >= self._cue_deadline:
                self.disarm("Activation tone exceeded its deadline. No microphone opened.")
            elif cue.done():
                self._cue = None
                self._timer.setInterval(_POLL_INTERVAL_MS)
                if self._key_held and self._hold_scope == self._scope():
                    self._drive(capture.press)
        except Exception:
            self.disarm("Activation tone failed. No microphone opened.")
        return True

    def _clear_preview(self) -> None:
        preview = self._live.preview
        if preview is not None:
            preview.clear()
        self.preview_line.clear()
        self.preview_line.hide()

    def _poll_preview(self, capture: Capture) -> None:
        preview, scope = self._live.preview, self._scope()
        if (
            preview is None
            or not self.preview_enabled.isChecked()
            or not capture.capture_may_be_open
            or scope is None
            or scope != self._hold_scope
            or self._blocked
        ):
            self._clear_preview()
            return
        preview.poll(scope, capture.preview_audio())
        self.preview_line.setText(f"Local preview: {preview.text}" if preview.text else "")
        self.preview_line.setVisible(bool(preview.text))

    def _handoff(self, capture: Capture) -> None:
        pipeline = self._pipeline
        held, self._hold_scope = self._hold_scope, None
        if pipeline is None:
            return
        audio = capture.take_audio()
        if (
            audio is not None
            and held is not None
            and held == self._scope()
            and pipeline.begin(held, audio[0])
        ):
            pipeline.append(audio[1])
            pipeline.release(lambda: not capture.capture_may_be_open)
            self._render_speech(pipeline.state)

    def speak_completion(self, result: InboxResult, notice: JobNotification) -> None:
        pipeline, scope = self._pipeline, self._scope()
        if not self._may_speak_notification() or pipeline is None or scope is None:
            return
        if result.daemon_id != scope.daemon_id or (
            result.inbox is None or result.inbox.project_id != scope.project_id
        ):
            return
        outcome = notice.outcome.replace("_", " ")
        if pipeline.notify(scope, f"A watched job has finished. Result: {outcome}."):
            self._last_poll, self._last_wall = self._clock(), self._wall()
            self._timer.start()
            self._sync_stop_speaking()

    def _may_speak_notification(self) -> bool:
        return (
            self.spoken.isChecked()
            and not self.silent.isChecked()
            and not self._quiet()
            and self._registration is None
            and self._ready
            and not (self._blocked or self._disposed)
            and self._window.isVisible()
            and QtWidgets.QApplication.activeModalWidget() is None
        )

    def mute_notification_if_needed(self) -> None:
        if not self._may_speak_notification():
            self._stop_notification()

    def _stop_notification(self) -> None:
        pipeline = self._pipeline
        if pipeline is not None and pipeline.notification_active:
            pipeline.cancel()
            self._timer.stop()
            if pipeline.state is VoiceState.CLEANUP_UNCONFIRMED:
                self._render_speech(pipeline.state)
            self._sync_stop_speaking()

    def _sync_stop_speaking(self) -> None:
        self.stop_speech.setVisible(self._pipeline is not None and self._pipeline.speech_pending)

    def _stop_speaking(self) -> None:
        pipeline = self._pipeline
        if pipeline is not None and pipeline.speech_pending:
            was_alert = pipeline.notification_active
            pipeline.stop_speaking()
            if pipeline.state is VoiceState.CLEANUP_UNCONFIRMED:
                self._render_speech(pipeline.state)
            elif was_alert:
                self._timer.stop()
            else:
                self.status.setText("Mic OFF · Speech stopped.")
            self._sync_stop_speaking()

    def poll(self) -> None:
        pipeline = self._pipeline
        if pipeline is not None and pipeline.notification_active:
            if not self._may_speak_notification() or not self._check_loop():
                self._stop_notification()
            else:
                pipeline.poll(self._scope())
                if not pipeline.notification_active:
                    self._timer.stop()
                    if pipeline.state is VoiceState.CLEANUP_UNCONFIRMED:
                        self._render_speech(pipeline.state)
            self._sync_stop_speaking()
            return
        capture = self._capture
        if self._registration is not None and capture is not None and self._check_loop():
            if self._poll_cue(capture):
                return
            self._drive(capture.poll, checking_running=True)
            self._poll_preview(capture)
            pipeline = self._pipeline
            if self._registration is not None and pipeline is not None:
                before = pipeline.state
                pipeline.poll(
                    self._scope(),
                    silent=self.silent.isChecked(),
                    select_failures=self._select_failures,
                    select_summary=self._select_summary,
                )
                if pipeline.state is not before:
                    self._render_speech(pipeline.state)
                self._render_answer()
                self._sync_stop_speaking()

    def set_proposal_available(self, available: bool) -> None:
        self._proposal_available = available
        self._render_answer()

    def _request_proposal(self) -> None:
        pipeline = self._pipeline
        intent = pipeline.test_intent_for(self._scope()) if pipeline is not None else None
        if (
            intent is None
            or pipeline is None
            or self._propose is None
            or not self.proposal_button.isEnabled()
            or not self._proposal_available
        ):
            return
        pipeline.clear_answer()
        self._render_answer()
        if self._propose(intent):
            self.status.setText("Mic OFF · Proposal requested. See Jobs for the result.")
        else:
            self.status.setText("Mic OFF · Proposal not sent. Ask again after refreshing.")

    def _render_answer(self) -> None:
        scope = self._scope()
        pipeline = self._pipeline
        text = pipeline.answer_for(scope) if pipeline is not None else None
        intent = pipeline.test_intent_for(scope) if pipeline is not None else None
        display = f"Jeff: {text}" if text else ""
        if intent is not None:
            display = (
                f"Heard: {intent.heard}\n"
                f"Project: {intent.scope.directory}\n"
                f"Profile: {PYTEST_PROFILE} · Inputs: {', '.join(PYTEST_INPUTS)}\n"
                "Preview only. No proposal was sent, and nothing was approved or started."
            )
            if self._propose is not None:
                display += (
                    "\nRequest only after reviewing these inputs as non-secret public data. "
                    "Inputs and arguments may persist."
                )
            else:
                display += "\nTo continue, use Request pytest run in the Jobs tab."
        self.proposal_button.setVisible(intent is not None and self._propose is not None)
        self.proposal_button.setEnabled(intent is not None and self._proposal_available)
        self.answer.setText(display)
        self.answer.setVisible(bool(display))
        labels = {
            VoiceState.RECOGNIZING: "Transcription",
            VoiceState.ASKING: "Jeff lookup",
            VoiceState.SYNTHESIZING: "Synthesis",
        }
        timings = pipeline.timings_for(scope) if pipeline is not None else ()
        details = [f"{labels[state]} {seconds:.2f}s" for state, seconds in timings]
        self.timing.setText(" · ".join(details))
        self.details.setVisible(bool(details))
        self._toggle_details(self.details.isChecked())
        source = pipeline.transcription_source_for(scope) if pipeline is not None else None
        route_label = ""
        if source is not None:
            route_label = f"Transcribed by {source}"
        elif pipeline is not None and pipeline.cloud_attempted_for(scope):
            route_label = (
                "OpenAI transcription did not complete"
                if pipeline.state is not VoiceState.RECOGNIZING
                else "Trying OpenAI transcription…"
            )
        playback_label = pipeline.cloud_playback_label(scope) if pipeline is not None else ""
        route_label = "\n".join(label for label in (route_label, playback_label) if label)
        self.source.setText(route_label)
        self.source.setVisible(bool(route_label))

    def _render_speech(self, state: VoiceState) -> None:
        if state is VoiceState.CLEANUP_UNCONFIRMED:
            self._blocked = True
            self.disarm()
            return
        messages = {
            VoiceState.RECOGNIZING: "Processing speech locally…",
            VoiceState.ASKING: "Asking Jeff about the current branch…",
            VoiceState.SYNTHESIZING: "Generating the spoken reply locally…",
            VoiceState.SPEAKING: "Speaking · Press the shortcut to interrupt.",
            VoiceState.TEST_INTENT: "Review the interpreted test request below.",
            VoiceState.UNSUPPORTED: "That phrase isn’t supported by Jeff voice.",
            VoiceState.FAILED: "Local speech unavailable. Check the pinned Ollama model.",
        }
        self.status.setText(f"Mic OFF · {messages.get(state, 'Ready for a fresh press.')}")

    def _drive(
        self, action: Callable[[], CaptureEvent | None], *, checking_running: bool = False
    ) -> None:
        try:
            event = action()
        except Exception:
            self.disarm("Capture check failed. Arm again to retry.")
            return
        if event is CaptureEvent.OPENED and self._pipeline is not None:
            self._pipeline.clear_answer()
            self._render_answer()
        if event is CaptureEvent.CLOSE_UNCONFIRMED:
            self._set_microphone_activity(MicrophoneActivity.CLEANUP_UNCONFIRMED)
            self._blocked = True
            self.disarm()
        elif event is CaptureEvent.OPENED:
            self._set_microphone_activity(MicrophoneActivity.STARTING)
            self.status.setText("Mic STARTING · Release the shortcut to stop.")
        elif event is not None:
            self._set_microphone_activity(MicrophoneActivity.OFF)
            messages = {
                CaptureEvent.RELEASED: "Released. Ready for a fresh press.",
                CaptureEvent.NO_SPEECH: "No activity. Release before pressing again.",
                CaptureEvent.HOLD_LIMIT: "Hold limit reached. Release before pressing again.",
                CaptureEvent.OWNERSHIP_LOST: (
                    "Input or permission changed. Release before retrying."
                ),
                CaptureEvent.OPEN_FAILED: (
                    "Could not open System Default input. Release before retrying."
                ),
            }
            self.status.setText(f"Mic OFF · {messages.get(event, 'Capture stopped.')}")
        elif checking_running and self._microphone_activity is MicrophoneActivity.STARTING:
            self._set_microphone_activity(MicrophoneActivity.CAPTURING)
            self.status.setText("Mic CAPTURING · Release the shortcut to stop.")

    def _operator_disarm(self) -> None:
        pending = self._pipeline is not None and self._pipeline.state in (
            VoiceState.RECOGNIZING,
            VoiceState.ASKING,
            VoiceState.SYNTHESIZING,
            VoiceState.SPEAKING,
        )
        self.disarm("Speech request canceled. Disarmed." if pending else "Disarmed.")

    def disarm(self, reason: str = "Disarmed.") -> None:
        self._generation += 1
        self._hold_scope = None
        self._key_held = False
        self._stop_cue()
        self._clear_preview()
        if self._pipeline is not None:
            self._pipeline.cancel()
            self._render_answer()
            self._blocked |= self._pipeline.state is VoiceState.CLEANUP_UNCONFIRMED
        self._timer.stop()
        registration, self._registration = self._registration, None
        capture = self._capture
        closure_failed = False
        if capture is not None:
            try:
                capture.shutdown()
            except Exception:
                closure_failed = True
            closure_failed = closure_failed or capture.capture_may_be_open
            if not closure_failed:
                self._capture = None
        if registration is not None:
            try:
                registration.close()
            except HotkeyUnavailable:
                self._blocked = True
        if closure_failed:
            self._blocked = True
            self._set_microphone_activity(MicrophoneActivity.CLEANUP_UNCONFIRMED)
            self.status.setText("Microphone cleanup unconfirmed. Quit Jeff desktop.")
        else:
            self._set_microphone_activity(MicrophoneActivity.OFF)
            message = "Desktop cleanup unconfirmed. Quit Jeff desktop." if self._blocked else reason
            self.status.setText(f"Mic OFF · {message}")
        self._sync()
        self._sync_stop_speaking()

    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:
        if watched is self._window:
            if event.type() in (QtCore.QEvent.Type.Hide, QtCore.QEvent.Type.Close):
                self.disarm("Console closed or hidden.")
            elif event.type() == QtCore.QEvent.Type.WindowDeactivate:
                self._disarm_if_capturing()
        return False

    def _disarm_if_capturing(self) -> None:
        if self._cue is not None or (
            self._capture is not None and self._capture.capture_may_be_open
        ):
            self.disarm("Focus changed during capture. Arm again to use the mic.")

    def _app_state(self, state: QtCore.Qt.ApplicationState) -> None:
        if state == QtCore.Qt.ApplicationState.ApplicationSuspended:
            self.disarm("Desktop suspended.")
        elif state != QtCore.Qt.ApplicationState.ApplicationActive:
            self._disarm_if_capturing()

    def dispose(self) -> None:
        self._disposed = True
        self.disarm("Desktop quitting.")
        self._window.removeEventFilter(self)
