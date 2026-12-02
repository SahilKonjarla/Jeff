"""A single configurable Mac shortcut, independent of Qt and Carbon.

Use physical ANSI positions and a non-Shift modifier so the shortcut does not
reserve an ordinary unmodified typing key.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

# Carbon virtual key codes name physical ANSI positions, not layout-dependent characters.
KEYS = dict(
    A=0x00,
    S=0x01,
    D=0x02,
    F=0x03,
    H=0x04,
    G=0x05,
    Z=0x06,
    X=0x07,
    C=0x08,
    V=0x09,
    B=0x0B,
    Q=0x0C,
    W=0x0D,
    E=0x0E,
    R=0x0F,
    Y=0x10,
    T=0x11,
    O=0x1F,
    U=0x20,
    I=0x22,
    P=0x23,
    L=0x25,
    J=0x26,
    K=0x28,
    N=0x2D,
    M=0x2E,
    Space=0x31,
)
MODIFIERS = {"Control": 1 << 12, "Option": 1 << 11, "Shift": 1 << 9, "Command": 1 << 8}


@dataclass(frozen=True)
class Shortcut:
    """A display label paired with one native chord, not a global key listener."""

    label: str
    key_code: int
    modifiers: int


class HotkeyUnavailable(Exception):
    """The selected shortcut cannot be safely registered or removed."""


class Registration(Protocol):
    """Owned registration that must be removed before trying another chord."""

    def close(self) -> None: ...


RegisterShortcut = Callable[[Shortcut, Callable[[bool], None]], Registration]


def unavailable_shortcut(_chord: Shortcut, _edge: Callable[[bool], None]) -> Registration:
    """Fail closed rather than substituting a different listening mode."""
    raise HotkeyUnavailable("Shortcut testing needs a native macOS desktop session.")


def parse_shortcut(text: str) -> Shortcut:
    """Validate and normalize the supported macOS chord syntax."""
    *modifiers, key = (part.strip().lower() for part in text.split("+"))
    names = {part.capitalize() for part in modifiers}
    key_name = "Space" if key == "space" else key.upper()
    if (
        not names.intersection({"Control", "Option", "Command"})
        or not names.issubset(MODIFIERS)
        or len(names) != len(modifiers)
        or key_name not in KEYS
    ):
        raise ValueError("Use Control, Option, or Command plus Space or an ANSI letter.")
    ordered = [name for name in MODIFIERS if name in names]
    return Shortcut(
        "+".join([*ordered, key_name]), KEYS[key_name], sum(MODIFIERS[n] for n in names)
    )


DEFAULT_SHORTCUT = parse_shortcut("Control+Shift+Space")
