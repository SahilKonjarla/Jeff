"""CLI package extraction preserves lazy registration and operation bindings."""

import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Never
from unittest.mock import Mock
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from jeff.application.execution import (
    ExecutionCall,
    ExecutionReply,
    FreshExecutionCall,
    FreshExecutionReply,
    execution_failure,
    fresh_execution_failure,
)
from jeff.application.voice_diagnostics import (
    AudioDeviceStatus,
    AudioRoute,
    MicrophonePermission,
    VoiceDeviceReport,
)
from jeff.bootstrap import runtime as bootstrap_runtime
from jeff.bootstrap.runtime import create_project_client
from jeff.interfaces.cli import create_app

HELP_PATHS = [
    [],
    ["run"],
    ["doctor"],
    ["start"],
    ["stop"],
    ["init"],
    ["config"],
    ["status"],
    ["ask"],
    ["desktop"],
    ["voice"],
    ["voice", "devices"],
    ["voice", "diagnose"],
    ["voice", "configure"],
    ["voice", "voices"],
    ["listen"],
    ["history"],
    ["debug"],
    ["debug", "last"],
    ["approvals"],
    ["approvals", "list"],
    ["approvals", "show"],
    ["approvals", "approve"],
    ["approvals", "deny"],
    ["jobs"],
    ["jobs", "list"],
    ["jobs", "show"],
    ["execution"],
    ["execution", "cancel"],
    ["execution", "propose"],
    ["execution", "approve"],
    ["execution", "deny"],
    ["execution", "start"],
    ["execution", "show"],
    ["execution", "logs"],
]


def forbidden() -> Never:
    raise AssertionError("Help must not construct any client or select runtime state")


@pytest.mark.parametrize("path", HELP_PATHS)
def test_all_command_help_remains_lazy(path: list[str]) -> None:
    app = create_app(
        forbidden,
        forbidden,
        forbidden,
        forbidden,
        forbidden,
        forbidden,
        desktop=forbidden,
        voice_diagnostics=forbidden,
        configure_voice=forbidden,
        voice_catalog=forbidden,
    )
    result = CliRunner().invoke(app, [*path, "--help"])
    assert result.exit_code == 0, result.exception


def test_voice_reports_device_defaults_without_selecting_a_daemon() -> None:
    read = Mock(
        return_value=VoiceDeviceReport(
            AudioRoute(AudioDeviceStatus.NO_DEVICE),
            AudioRoute(AudioDeviceStatus.AVAILABLE, "Fixture speakers"),
            MicrophonePermission.NOT_DETERMINED,
        )
    )
    app = create_app(forbidden, forbidden, voice_diagnostics=read)
    runner = CliRunner()
    devices = runner.invoke(app, ["voice", "devices", "--json"])
    assert devices.exit_code == 0, devices.exception
    assert json.loads(devices.stdout) == {
        "input": {"status": "no_device", "name": None},
        "output": {"status": "available", "name": "Fixture speakers"},
        "microphone_permission": "not_determined",
        "permission_scope": "calling_process",
    }
    read.assert_called_once_with()
    diagnosis = runner.invoke(app, ["voice", "diagnose"])
    assert diagnosis.exit_code == 0, diagnosis.exception
    assert "System Default output: Fixture speakers" in diagnosis.stdout
    assert "permission for this CLI process: not determined" in diagnosis.stdout
    assert "For Jeff.app permission" in diagnosis.stdout
    assert read.call_count == 2


def test_voice_catalog_configure_and_listen_are_separate() -> None:
    desktop, configure = Mock(return_value=0), Mock(return_value=0)
    catalog = Mock(return_value=(("Default", "default"), ("Fixture voice", "fixture")))
    app = create_app(
        forbidden,
        forbidden,
        desktop=desktop,
        voice_diagnostics=forbidden,
        configure_voice=configure,
        voice_catalog=catalog,
    )
    runner = CliRunner()
    voices = runner.invoke(app, ["voice", "voices", "--json"])
    assert voices.exit_code == 0
    assert json.loads(voices.stdout) == [
        {"id": "default", "label": "Default"},
        {"id": "fixture", "label": "Fixture voice"},
    ]
    assert runner.invoke(app, ["listen"]).exit_code == 2
    desktop.assert_not_called()
    assert runner.invoke(app, ["voice", "configure"]).exit_code == 0
    configure.assert_called_once_with()
    desktop.assert_not_called()
    assert runner.invoke(app, ["listen", "--push-to-talk"]).exit_code == 0
    desktop.assert_called_once_with()
    catalog.assert_called_once_with()


def test_m07_job_id_and_pending_read_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    instance, project, job = uuid4(), uuid4(), uuid4()
    calls: list[FreshExecutionCall] = []

    class ProofClient:
        def fresh(self, call: FreshExecutionCall) -> FreshExecutionReply:
            calls.append(call)
            facts = dict(operation=call.operation, request_id=call.request_id, identity=instance)
            if call.operation == "jobs.list":
                return FreshExecutionReply.model_validate(
                    {
                        **facts,
                        "ok": True,
                        "page": {"project_id": project, "canonical_root": tmp_path},
                    }
                )
            if call.operation == "watch.pending":
                return FreshExecutionReply.model_validate(
                    {
                        **facts,
                        "ok": True,
                        "watch": {"project_id": project},
                    }
                )
            return FreshExecutionReply.model_validate(
                {
                    **facts,
                    "ok": False,
                    "error": fresh_execution_failure("execution_not_found"),
                }
            )

    app = create_app(forbidden, forbidden, fresh_execution=ProofClient)
    runner = CliRunner()
    for args, status in (
        (
            [
                "execution",
                "jobs",
                "list",
                "--kind",
                "pytest",
                "--state",
                "finished",
                "--limit",
                "10",
                "--json",
            ],
            0,
        ),
        (["tests", "results", str(job), "--json"], 1),
        (["watch", "pending", "--json"], 0),
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == status, result.exception
        assert json.loads(result.stdout)
    listing, result_call, inbox = calls
    assert (listing.operation, listing.kind_filter, listing.claim_filter, listing.limit) == (
        "jobs.list",
        "pytest",
        "finished",
        10,
    )
    assert result_call.operation == "tests.results" and result_call.job_id == job
    assert inbox.operation == "watch.pending" and inbox.watch_target is None
    assert all(call.directory == tmp_path for call in calls)


def test_desktop_invokes_only_the_desktop_factory() -> None:
    """Desktop command wiring must not eagerly construct unrelated CLI clients."""
    app = create_app(forbidden, forbidden, desktop=lambda: 17)
    result = CliRunner().invoke(app, ["desktop"])
    assert result.exit_code == 17


def test_desktop_launches_exact_built_bundle_with_only_selected_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jeff.bootstrap import main as bootstrap

    bundle = tmp_path / "Jeff.app"
    binary = bundle / "Contents" / "MacOS" / "jeff-desktop"
    binary.parent.mkdir(parents=True)
    binary.touch()
    layout = SimpleNamespace(data_dir=tmp_path / "selected data", runtime_dir=tmp_path / "run")
    launch = Mock()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(bootstrap, "find_spec", lambda _: object())
    monkeypatch.setattr(bootstrap, "_desktop_bundle", lambda: bundle)
    monkeypatch.setattr(bootstrap_runtime, "_selected_layout", lambda: layout)
    monkeypatch.setattr(subprocess, "run", launch)
    command = [
        "/usr/bin/open",
        "-n",
        str(bundle),
        "--args",
        str(layout.data_dir),
        str(layout.runtime_dir),
    ]
    assert bootstrap._open_desktop() == 0
    launch.assert_called_once_with(command, check=True, timeout=10)
    launch.reset_mock()
    assert bootstrap._open_desktop(configure_voice=True) == 0
    launch.assert_called_once_with([*command, "--voice-settings"], check=True, timeout=10)


def test_desktop_missing_bundle_never_selects_runtime_or_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from jeff.bootstrap import main as bootstrap

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(bootstrap, "find_spec", lambda _: object())
    monkeypatch.setattr(bootstrap, "_desktop_bundle", lambda: tmp_path / "Jeff.app")
    monkeypatch.setattr(bootstrap_runtime, "_selected_layout", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    assert bootstrap._open_desktop() == 1
    assert "--jeff-desktop" in capsys.readouterr().err


@pytest.mark.parametrize("configure", [False, True])
def test_bundled_desktop_enables_only_the_composed_local_voice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configure: bool
) -> None:
    pytest.importorskip("PySide6.QtWidgets")
    from jeff.bootstrap import desktop_voice
    from jeff.bootstrap import main as bootstrap
    from jeff.interfaces.desktop import window

    data, runtime = str(tmp_path / "data"), str(tmp_path / "run")
    monkeypatch.setenv("JEFF_DATA_DIR", "/previous/data")
    monkeypatch.setenv("JEFF_RUNTIME_DIR", "/previous/run")
    argv = ["Jeff", data, runtime, *(["--voice-settings"] if configure else [])]
    monkeypatch.setattr(sys, "argv", argv)
    request, settings, local_settings = Mock(), Mock(), Mock()
    pipeline, devices, live = object(), object(), object()
    speech = SimpleNamespace(pipeline=pipeline, settings=local_settings, live=live)
    local_voice = Mock(return_value=nullcontext(speech))
    voice_settings = Mock(return_value=settings)
    voice_devices = Mock(return_value=devices)
    open_console = Mock(return_value=17)
    monkeypatch.setattr(desktop_voice, "bundled_microphone_request", lambda: request)
    monkeypatch.setattr(desktop_voice, "desktop_local_speech", local_voice)
    monkeypatch.setattr(desktop_voice, "desktop_device_settings", voice_settings)
    monkeypatch.setattr(desktop_voice, "desktop_voice_devices", voice_devices)
    monkeypatch.setattr(window, "open_console", open_console)

    assert bootstrap.open_bundled_desktop() == 17
    assert (os.environ["JEFF_DATA_DIR"], os.environ["JEFF_RUNTIME_DIR"]) == (data, runtime)
    local_voice.assert_called_once_with(create_project_client)
    voice_settings.assert_called_once_with(request)
    voice_devices.assert_called_once_with(retain_audio=True)
    assert open_console.call_args.kwargs["voice_pipeline"] is pipeline
    assert open_console.call_args.kwargs["voice_devices"] is devices
    assert open_console.call_args.kwargs["voice_live"] is live
    assert open_console.call_args.kwargs["configure_voice"] is configure
    page = object()
    open_console.call_args.kwargs["voice_settings"](page)
    local_settings.assert_called_once_with(page)
    settings.assert_called_once_with(page)
    request.assert_not_called()


@pytest.mark.parametrize(
    ("group", "command", "expected"),
    [
        ("approvals", "list", "approval.list"),
        ("approvals", "show", "approval.show"),
        ("approvals", "approve", "approve"),
        ("approvals", "deny", "deny"),
        ("jobs", "list", "job.list"),
        ("jobs", "show", "job.show"),
    ],
)
def test_review_groups_keep_distinct_operation_bindings(
    group: str, command: str, expected: str
) -> None:
    calls: list[ExecutionCall] = []

    class Client:
        def review(self, call: ExecutionCall) -> ExecutionReply:
            calls.append(call)
            return ExecutionReply(
                request_id=call.request_id, result=execution_failure("execution_invalid")
            )

    app = create_app(forbidden, forbidden, execution=lambda: Client())
    object_id, request_id = uuid4(), uuid4()
    arguments = [group, command]
    if command != "list":
        arguments.append(str(object_id))
    if command in {"approve", "deny"}:
        arguments.extend(["--request-id", str(request_id)])
    result = CliRunner().invoke(app, [*arguments, "--json"])
    assert result.exit_code == 1, result.exception
    assert len(calls) == 1 and calls[0].operation == expected
    if command != "list":
        assert calls[0].object_id == object_id
    if command in {"approve", "deny"}:
        assert calls[0].request_id == request_id
    assert result.stderr == f"Request: {calls[0].request_id}\n"
    assert "execution_invalid" in result.stdout
