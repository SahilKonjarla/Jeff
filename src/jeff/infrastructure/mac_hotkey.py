"""Carbon registration for one chord, without a keyboard event tap or input injection.

The callback belongs to that registration and must stay alive if native removal
cannot be confirmed. Refuse replacement registration in that state.
"""

import ctypes as c
import sys
from collections.abc import Callable
from itertools import count

from jeff.application.voice_shortcut import HotkeyUnavailable, Shortcut

_FRAMEWORKS = "/System/Library/Frameworks"
_KEYBOARD = int.from_bytes(b"keyb")
_SIGNATURE = int.from_bytes(b"JfHK")
_PRESSED, _RELEASED = 5, 6
_NOT_HANDLED = -9874
_IDS = count(1)


class _EventType(c.Structure):
    _fields_ = [("event_class", c.c_uint32), ("kind", c.c_uint32)]


class _HotKeyID(c.Structure):
    _fields_ = [("signature", c.c_uint32), ("identifier", c.c_uint32)]


_Handler = c.CFUNCTYPE(c.c_int32, c.c_void_p, c.c_void_p, c.c_void_p)
_stranded_handler: "MacHotkey | None" = None


def _carbon() -> c.CDLL:
    api = c.CDLL(f"{_FRAMEWORKS}/Carbon.framework/Carbon")
    pointer = c.c_void_p
    uint = c.c_uint32
    signatures: tuple[
        tuple[c._NamedFuncPointer, list[type[c._CDataType]], type[c._CDataType]], ...
    ] = (
        (api.GetApplicationEventTarget, [], pointer),
        (api.GetEventKind, [pointer], uint),
        (
            api.GetEventParameter,
            [pointer, uint, uint, pointer, c.c_ulong, pointer, pointer],
            c.c_int32,
        ),
        (
            api.InstallEventHandler,
            [pointer, _Handler, uint, c.POINTER(_EventType), pointer, c.POINTER(pointer)],
            c.c_int32,
        ),
        (api.RemoveEventHandler, [pointer], c.c_int32),
        (
            api.RegisterEventHotKey,
            [uint, uint, _HotKeyID, pointer, uint, c.POINTER(pointer)],
            c.c_int32,
        ),
        (api.UnregisterEventHotKey, [pointer], c.c_int32),
    )
    for function, arguments, result in signatures:
        function.argtypes = arguments
        function.restype = result
    return api


def _key_is_down(key_code: int) -> bool:
    api = c.CDLL(f"{_FRAMEWORKS}/CoreGraphics.framework/CoreGraphics")
    read_key = api.CGEventSourceKeyState
    read_key.argtypes = [c.c_int32, c.c_uint16]
    read_key.restype = c.c_bool
    # Combined session state, for the selected chord's exact base key only.
    return bool(read_key(0, key_code))


class MacHotkey:
    """Main-thread owned registration. Close before starting a replacement."""

    def __init__(self, shortcut: Shortcut, on_edge: Callable[[bool], None]) -> None:
        if sys.platform != "darwin":
            raise HotkeyUnavailable("Shortcut testing requires macOS.")
        if _stranded_handler is not None:
            raise HotkeyUnavailable("Previous shortcut removal was unconfirmed. Quit Jeff desktop.")
        try:
            self._api = _carbon()
            down = _key_is_down(shortcut.key_code)
        except (OSError, AttributeError) as error:
            raise HotkeyUnavailable("The macOS shortcut service is unavailable.") from error
        if down:
            raise HotkeyUnavailable("Release the shortcut keys before testing.")
        self._id = next(_IDS)
        self._on_edge: Callable[[bool], None] | None = None
        self._handler = c.c_void_p()
        self._hotkey = c.c_void_p()
        self._callback = _Handler(self._receive)
        events = (_EventType * 2)(_EventType(_KEYBOARD, _PRESSED), _EventType(_KEYBOARD, _RELEASED))
        target = self._api.GetApplicationEventTarget()
        if not target or self._api.InstallEventHandler(
            target, self._callback, len(events), events, None, c.byref(self._handler)
        ):
            self.close()
            raise HotkeyUnavailable("Could not listen for the selected shortcut.")
        if (
            self._api.RegisterEventHotKey(
                shortcut.key_code,
                shortcut.modifiers,
                _HotKeyID(_SIGNATURE, self._id),
                target,
                1,  # Exclusive registration; do not take over a chord.
                c.byref(self._hotkey),
            )
            or not self._hotkey.value
        ):
            self.close()
            raise HotkeyUnavailable("Shortcut unavailable. It may already be in use.")
        self._on_edge = on_edge

    def _receive(self, _next: int, event: int, _context: int) -> int:
        callback = self._on_edge
        if callback is None:
            return _NOT_HANDLED
        identity = _HotKeyID()
        if self._api.GetEventParameter(
            event,
            int.from_bytes(b"----"),
            int.from_bytes(b"hkid"),
            None,
            c.sizeof(identity),
            None,
            c.byref(identity),
        ) or (identity.signature, identity.identifier) != (_SIGNATURE, self._id):
            return _NOT_HANDLED
        kind = self._api.GetEventKind(event)
        if kind not in (_PRESSED, _RELEASED):
            return _NOT_HANDLED
        callback(kind == _PRESSED)
        return 0

    def close(self) -> None:
        global _stranded_handler
        self._on_edge = None
        if self._hotkey.value and self._api.UnregisterEventHotKey(self._hotkey) == 0:
            self._hotkey = c.c_void_p()
        if self._handler.value and self._api.RemoveEventHandler(self._handler) == 0:
            self._handler = c.c_void_p()
        if self._hotkey.value or self._handler.value:
            # Keep the C callback alive if the OS might still hold it, and refuse new registrations.
            _stranded_handler = self
            raise HotkeyUnavailable("Shortcut removal unconfirmed. Quit Jeff desktop.")
