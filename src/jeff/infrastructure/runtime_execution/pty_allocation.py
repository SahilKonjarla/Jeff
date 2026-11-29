"""Allocate an owned Linux guest PTY pair; no child launch or authorization."""

import os
import sys
import termios
import tty
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from threading import get_ident

from jeff.application.execution.pty_frames import PtyFrameFault
from jeff.application.execution.pty_session import PtySession
from jeff.infrastructure.runtime_execution.pty_bridge import GuestPtyMaster


class GuestPtyPair:
    """Master capability and worker-owned slave borrowed by the future child launcher."""

    def __init__(self, master: GuestPtyMaster, slave: int) -> None:
        self.master = master
        self._slave: int | None = slave
        self._worker = get_ident()

    def _require_worker(self) -> None:
        if get_ident() != self._worker:
            raise PtyFrameFault("Guest PTY pair requires its original worker.")

    @property
    def slave_fd(self) -> int:
        """Borrow the non-inheritable slave in the original worker; never publish it."""
        self._require_worker()
        if self._slave is None:
            raise PtyFrameFault("Guest PTY slave is closed.")
        return self._slave

    def close_slave(self) -> None:
        """Release the parent's copy, without touching the master or signaling anyone."""
        self._require_worker()
        if self._slave is not None:
            slave, self._slave = self._slave, None
            os.close(slave)


@contextmanager
def allocate_guest_pty(session: PtySession) -> Iterator[GuestPtyPair]:
    """Internal only: caller must hold the confirmed live admission for this session."""
    if sys.platform != "linux" or session.stage != "active":
        raise PtyFrameFault("Guest PTY allocation requires an admitted Linux session.")
    with ExitStack() as owned:
        raw_master, slave = os.openpty()
        pair: GuestPtyPair | None = None

        def release_slave() -> None:
            if pair is None:
                os.close(slave)
            else:
                pair.close_slave()

        owned.callback(release_slave)
        # os.openpty owns two distinct fds; refuse low fds so stdio stays reserved.
        with ExitStack() as original_master:
            original_master.callback(os.close, raw_master)
            if min(raw_master, slave) < 3:
                raise PtyFrameFault("Guest PTY descriptors overlap standard streams.")
            os.set_inheritable(raw_master, False)
            os.set_inheritable(slave, False)
            # Disable line discipline echo and signal generation. The fixed
            # fixture parses LF itself; cancel remains a job-control operation.
            tty.setraw(slave, termios.TCSANOW)
            termios.tcsetwinsize(slave, (session.grant.rows, session.grant.columns))
            os.set_blocking(raw_master, False)
            master = GuestPtyMaster(
                raw_master, (session.owner_instance_id, session.job_id, session.session_id)
            )
            owned.callback(master.close)
        pair = GuestPtyPair(master, slave)
        yield pair
