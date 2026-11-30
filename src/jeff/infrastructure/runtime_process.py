"""Bounded installed-process control. No presentation, PID/name kill or action replay."""

import os
import select
import struct
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from jeff.application.projects import Failure
from jeff.application.runtime import (
    DEFAULT_RUNTIME_LIMITS,
    ControlFault,
    ControlObservation,
    ControlOperation,
    ControlSuccess,
    RuntimeIdentityData,
    RuntimeLayout,
    StartupResult,
    control_failure,
)
from jeff.domain.runtime import RuntimeState
from jeff.infrastructure.runtime_ipc import ControlClient, _PeerDisconnected, decode_message
from jeff.infrastructure.runtime_state import Ownership, RuntimeStateStore


def _legacy_fixture(layout: RuntimeLayout) -> bool:
    return (
        os.environ.get("JEFF_TEST_SQLITE_FIXTURE") == "1"
        and layout.data_dir != Path.home() / "Library/Application Support/Jeff"
    )


def child_environment(layout: RuntimeLayout) -> dict[str, str]:
    """Deliberate environment: no inherited credentials, Python paths or Git verbosity."""
    environment = {
        "PATH": os.defpath,
        "HOME": str(layout.data_dir),
        "TMPDIR": str(layout.runtime_dir),
        "JEFF_DATA_DIR": str(layout.data_dir),
        "JEFF_RUNTIME_DIR": str(layout.runtime_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "LC_ALL": "C",
        "NO_COLOR": "1",
    }
    if _legacy_fixture(layout):
        environment["JEFF_TEST_SQLITE_FIXTURE"] = "1"
    return environment


@contextmanager
def _startup_stdin(password: str | None) -> Iterator[int]:
    """Send an operator-supplied password through a bounded inherited pipe, not argv/env."""
    if password is None:
        yield subprocess.DEVNULL
        return
    encoded = password.encode("utf-8")
    if not 1 <= len(encoded) <= 512 or b"\0" in encoded:
        raise ControlFault("settings_invalid")
    read_fd, write_fd = os.pipe()
    try:
        try:
            if os.write(write_fd, encoded) != len(encoded):
                raise ControlFault("runtime_start_failed")
        finally:
            os.close(write_fd)
        yield read_fd
    finally:
        os.close(read_fd)


class _ReadinessEnded(ControlFault):
    """Authenticated peer is stopping, or its valid lifetime anchor became free."""

    def __init__(self, identity: RuntimeIdentityData | None) -> None:
        super().__init__("runtime_ownership_unconfirmed")
        self.identity = identity


def _read_startup_result(
    descriptor: int, buffered: bytearray, expected: UUID | None
) -> StartupResult | None:
    """One nonblocking bounded read; diagnostic only, never readiness authority."""
    try:
        buffered.extend(os.read(descriptor, 517))
    except BlockingIOError:
        pass
    if len(buffered) < 4:
        return None
    size = struct.unpack("!I", buffered[:4])[0]
    if not 0 < size <= 512 or len(buffered) > size + 4:
        raise ControlFault("runtime_protocol_error")
    if len(buffered) != size + 4:
        return None
    result = decode_message(bytes(buffered[4:]), StartupResult)
    if result.instance_id != expected:
        raise ControlFault("runtime_ownership_unconfirmed")
    return result


def _stop_store(layout: RuntimeLayout, deadline: float) -> RuntimeStateStore:
    """Retry only transient metadata snapshots before any stop connection/action."""
    while time.monotonic() < deadline:
        try:
            return RuntimeStateStore(layout)
        except ControlFault as error:
            remaining = deadline - time.monotonic()
            if error.code != "runtime_inspection_failed" or remaining <= 0:
                raise
            time.sleep(min(0.02, remaining))
    raise ControlFault("runtime_stop_unconfirmed")


def _stopped() -> ControlSuccess:
    return ControlSuccess(data=ControlObservation(state=RuntimeState.STOPPED))


class RuntimeController:
    """Control one installation using authenticated peers and captured launch handles."""

    def __init__(self, layout: RuntimeLayout) -> None:
        self.layout = layout
        self._child: subprocess.Popen[bytes] | None = None

    def _reap(self) -> None:
        if self._child is not None:
            self._child.poll()

    def _ready(
        self,
        store: RuntimeStateStore,
        deadline: float,
        operation: ControlOperation = "hello",
    ) -> ControlObservation:
        observation = ControlClient(self.layout, store.read_credential()).request(
            operation, deadline=deadline
        )
        if observation.state != RuntimeState.RUNNING or not observation.control_ready:
            if observation.state == RuntimeState.STOPPING:
                raise _ReadinessEnded(observation.identity)
            raise ControlFault("runtime_ownership_unconfirmed")
        probe = store.acquire(create=False)
        if probe is not None:
            probe.close()
            raise _ReadinessEnded(observation.identity)
        return observation

    def start(self) -> ControlSuccess | Failure:
        """CLI entry point; preserve the existing startup environment contract."""
        return self.start_with_password(os.environ.get("JEFF_POSTGRES_PASSWORD"))

    def start_with_password(self, password: str | None) -> ControlSuccess | Failure:
        """Converge on full readiness; only our newly spawned child is cleanup authority.

        Exclusive lifetime ownership permits supported residue checks, not generic
        repair. The startup pipe cannot substitute for authenticated readiness.
        """
        deadline = time.monotonic() + DEFAULT_RUNTIME_LIMITS.start_seconds
        ready_deadline = deadline - 1  # reserve bounded cleanup time for our own failed child
        owner: Ownership | None = None
        spawned: subprocess.Popen[bytes] | None = None
        expected: UUID | None = None
        result_read = result_write = -1
        result_bytes = bytearray()
        result: StartupResult | None = None
        try:
            self._reap()
            # Concurrent legitimate preparation can invalidate a read-only snapshot
            # (e.g. ancestor link counts). Retry observation, never bypass validation.
            while True:
                try:
                    store = RuntimeStateStore(self.layout)
                    break
                except ControlFault as error:
                    if (
                        error.code != "runtime_inspection_failed"
                        or time.monotonic() >= ready_deadline
                    ):
                        raise
                    time.sleep(0.02)
            while time.monotonic() < ready_deadline:
                owner = store.acquire(create=True)
                if owner is not None:
                    break
                try:
                    observed = self._ready(store, ready_deadline)
                    if observed.storage.error is not None:
                        raise ControlFault(observed.storage.error)
                    if observed.application_ready:
                        if observed.storage.backend != "postgresql" and not _legacy_fixture(
                            self.layout
                        ):
                            raise ControlFault("storage_schema_unsupported")
                        if "activity.subscribe" not in observed.available_operations:
                            raise ControlFault("runtime_capability_unavailable")
                        return ControlSuccess(data=observed)
                except ControlFault as error:
                    if error.code not in (
                        "runtime_unreachable",
                        "runtime_credentials_invalid",
                        "runtime_absent",
                        "runtime_inspection_failed",
                    ):
                        raise
                time.sleep(min(0.02, max(0, ready_deadline - time.monotonic())))
            if owner is None:
                raise ControlFault("runtime_start_timeout")
            if owner is not None:
                owner.prepare_endpoint(ready_deadline)
                owner.require_no_endpoint()
                store.credential(owner)
                expected = uuid4()
                result_read, result_write = os.pipe()
                os.set_blocking(result_read, False)
                # Both entry points keep the password out of child arguments and environment.
                with _startup_stdin(password) as startup_stdin:
                    spawned = subprocess.Popen(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            "-m",
                            "jeff.bootstrap.runtime",
                            "--lock-fd",
                            str(owner.fd),
                            "--instance-id",
                            str(expected),
                            "--startup-fd",
                            str(result_write),
                        ],
                        pass_fds=(owner.fd, result_write),
                        start_new_session=True,
                        close_fds=True,
                        stdin=startup_stdin,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        cwd="/",
                        env=child_environment(self.layout),
                    )
                self._child = spawned
                os.close(result_write)
                result_write = -1
                # close only; LOCK_UN would also unlock the child's inherited description.
                owner.close()
                owner = None
            while time.monotonic() < ready_deadline:
                if result_read >= 0 and result is None:
                    result = _read_startup_result(result_read, result_bytes, expected)
                    if result is not None and result.error is not None:
                        raise ControlFault(result.error)
                if spawned is not None and spawned.poll() is not None:
                    raise ControlFault("runtime_start_failed")
                try:
                    observation = self._ready(store, ready_deadline)
                    if expected is not None and (
                        observation.identity is None
                        or observation.identity.instance_id != expected
                        or spawned is None
                        or observation.identity.pid != spawned.pid
                    ):
                        raise ControlFault("runtime_ownership_unconfirmed")
                    if observation.storage.error is not None:
                        raise ControlFault(observation.storage.error)
                    if observation.application_ready:
                        if observation.storage.backend != "postgresql" and not _legacy_fixture(
                            self.layout
                        ):
                            raise ControlFault("storage_schema_unsupported")
                        if "activity.subscribe" not in observation.available_operations:
                            raise ControlFault("runtime_capability_unavailable")
                        return ControlSuccess(data=observation)
                    time.sleep(min(0.02, max(0, ready_deadline - time.monotonic())))
                except ControlFault as error:
                    # Only idempotent readiness reads are retried, never an action.
                    if error.code not in (
                        "runtime_unreachable",
                        "runtime_credentials_invalid",
                        "runtime_absent",
                    ) and not (
                        spawned is not None
                        and error.code
                        in (
                            "runtime_handshake_unconfirmed",
                            "runtime_inspection_failed",
                        )
                    ):
                        raise
                    time.sleep(min(0.02, max(0, ready_deadline - time.monotonic())))
            raise ControlFault("runtime_start_timeout")
        except (ControlFault, OSError) as error:
            # Genuine Popen ownership, NOT a stored/native-peer PID used as kill authority.
            if spawned is not None and spawned.poll() is None:
                try:
                    try:
                        spawned.wait(timeout=min(0.3, max(0, deadline - time.monotonic())))
                    except subprocess.TimeoutExpired:
                        spawned.terminate()
                        try:
                            spawned.wait(timeout=max(0, deadline - time.monotonic()))
                        except subprocess.TimeoutExpired:
                            spawned.kill()
                            spawned.wait(timeout=max(0, deadline - time.monotonic()))
                except (OSError, subprocess.TimeoutExpired):
                    # Keep the genuine handle for later poll/reconciliation. A deadline
                    # cannot justify claiming exit or silently launching a replacement.
                    return control_failure("runtime_ownership_unconfirmed")
            if (
                spawned is not None
                and spawned.poll() is not None
                and (
                    isinstance(error, _PeerDisconnected)
                    or (
                        isinstance(error, _ReadinessEnded)
                        and error.identity is not None
                        and error.identity.instance_id == expected
                        and error.identity.pid == spawned.pid
                    )
                )
                and result_read >= 0
                and result is None
            ):
                # Reconcile only our exited launch, never an unknown/mismatched peer.
                # Fresh namespace proof must exclude another owner or any endpoint.
                diagnostic = None
                try:
                    terminal_store = RuntimeStateStore(self.layout)
                    terminal_owner = terminal_store.acquire(create=False)
                    if terminal_owner is not None:
                        with terminal_owner:
                            terminal_owner.require_no_endpoint()
                            diagnostic = _read_startup_result(result_read, result_bytes, expected)
                except (ControlFault, OSError):
                    pass
                if diagnostic is not None and diagnostic.error is not None:
                    return control_failure(diagnostic.error)
            return control_failure(
                error.code if isinstance(error, ControlFault) else "runtime_start_failed"
            )
        finally:
            for descriptor in (result_read, result_write):
                if descriptor >= 0:
                    os.close(descriptor)
            if owner is not None:
                owner.close()

    def status(self) -> ControlSuccess | Failure:
        """Observe a verified owner or safe stopped state without starting or repairing."""
        try:
            self._reap()
            store = RuntimeStateStore(self.layout)
            try:
                owner = store.acquire(create=False)
            except ControlFault as error:
                if error.code == "runtime_absent":
                    return _stopped()
                raise
            if owner is not None:
                with owner:
                    owner.require_no_endpoint()
                return _stopped()
            return ControlSuccess(
                data=self._ready(
                    store,
                    time.monotonic() + DEFAULT_RUNTIME_LIMITS.request_seconds,
                    operation="status",
                )
            )
        except ControlFault as error:
            return control_failure(error.code)

    def stop(self) -> ControlSuccess | Failure:
        """Send stop once, then require native exit and released endpoint/ownership.

        Acknowledgement or socket disappearance alone is insufficient. Failure to
        confirm exit never grants permission to signal the remembered peer PID.
        """
        deadline = time.monotonic() + DEFAULT_RUNTIME_LIMITS.stop_seconds
        current = self.status()
        if isinstance(current, Failure) or current.data.state == RuntimeState.STOPPED:
            return current
        identity = current.data.identity
        job_confirmation_required = current.data.execution_control_ready
        job_confirmation_received = False
        if identity is None:
            return control_failure("runtime_stop_unconfirmed")
        try:
            store = _stop_store(self.layout, deadline)
            client = ControlClient(self.layout, store.read_credential())
            with client.connect(deadline) as connection:
                if connection.peer_pid != identity.pid:
                    raise ControlFault("runtime_ownership_unconfirmed")
                # Native exit event, registered against an authenticated current peer before
                # shutdown; never signal a PID or confuse a recycled identifier with exit.
                with closing(select.kqueue()) as queue:
                    queue.control(
                        [
                            select.kevent(
                                connection.peer_pid,
                                filter=select.KQ_FILTER_PROC,
                                flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_ONESHOT,
                                fflags=select.KQ_NOTE_EXIT,
                            )
                        ],
                        0,
                        0,
                    )
                    try:
                        connection.request("stop", identity.instance_id)
                        job_confirmation_received = True
                    except ControlFault:
                        pass  # do not resend; reconcile only through native exit + ownership
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not queue.control([], 1, remaining):
                        raise ControlFault("runtime_stop_unconfirmed")
            remaining = deadline - time.monotonic()
            if self._child is not None and self._child.pid == identity.pid:
                self._child.wait(timeout=max(0.01, remaining))
            owner = store.acquire(create=False)
            if owner is None:
                raise ControlFault("runtime_stop_unconfirmed")
            with owner:
                owner.require_no_endpoint()
            if job_confirmation_required and not job_confirmation_received:
                return control_failure("runtime_stop_unconfirmed")
            return _stopped()
        except (ControlFault, OSError, subprocess.TimeoutExpired):
            return control_failure("runtime_stop_unconfirmed")
