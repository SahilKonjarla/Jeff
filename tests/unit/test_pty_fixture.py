"""The synthetic PTY program needs no real terminal in these tests."""

import io
import os

import pytest

from scripts.pty_fixture import interact


def test_echo_size_and_exit_use_only_supplied_streams() -> None:
    source = io.BytesIO(b"hello\nsize\nsize\nquit\nignored\n")
    output = io.BytesIO()
    sizes = iter([os.terminal_size((80, 24)), os.terminal_size((120, 40))])
    assert interact(source, output, lambda: next(sizes)) == 0
    assert output.getvalue().splitlines() == [
        b"pty fixture ready",
        b"echo: hello",
        b"rows=24 columns=80",
        b"rows=40 columns=120",
        b"bye",
    ]
    assert source.read() == b"ignored\n"


@pytest.mark.parametrize("data", [b"\x1b[31m\n", b"x" * 129 + b"\n", b"\xff\n"])
def test_invalid_input_is_not_echoed(data: bytes) -> None:
    output = io.BytesIO()
    assert interact(io.BytesIO(data), output, lambda: os.terminal_size((80, 24))) == 2
    assert output.getvalue() == b"pty fixture ready\ninvalid fixture input\n"


def test_nonterminal_size_is_reported_as_unavailable() -> None:
    def unavailable() -> os.terminal_size:
        raise OSError("synthetic nonterminal")

    output = io.BytesIO()
    assert interact(io.BytesIO(b"size\n"), output, unavailable) == 2
    assert output.getvalue() == b"pty fixture ready\nterminal size unavailable\n"
