"""Play a bounded RIFF/WAV reply in memory using macOS AVAudioPlayer.

The player owns output only. Its stop confirmation guards the handoff back to
microphone capture when the operator interrupts speech.
"""

import ctypes as c
import math
import struct
import sys

from .mac_audio import _framework
from .ollama_speech import pcm_wav


def play_activation_tone() -> "MacSpeechPlayback":
    """Play a short soft cue entirely in memory, before the microphone opens."""
    rate, samples, edge = 24_000, 1_440, 144
    pcm = struct.pack(
        f"<{samples}h",
        *(
            int(
                2_000
                * math.sin(2 * math.pi * 620 * i / rate)
                * min(1.0, i / edge, (samples - 1 - i) / edge)
            )
            for i in range(samples)
        ),
    )
    return MacSpeechPlayback(pcm_wav(pcm, rate))


class MacSpeechPlayback:
    """Main-thread owned player. Does not open an input device or create a file."""

    def __init__(self, wav: bytes) -> None:
        if sys.platform != "darwin" or not wav or len(wav) > 2_000_044:
            raise OSError("In-memory speech playback unavailable")
        self._framework = _framework("AVFoundation")
        self._objc = c.CDLL("/usr/lib/libobjc.A.dylib")
        get_class = self._objc.objc_getClass
        get_class.argtypes, get_class.restype = [c.c_char_p], c.c_void_p
        self._selector = self._objc.sel_registerName
        self._selector.argtypes, self._selector.restype = [c.c_char_p], c.c_void_p
        pointer = c.c_void_p
        self._object = c.CFUNCTYPE(pointer, pointer, pointer)(("objc_msgSend", self._objc))
        self._bool = c.CFUNCTYPE(c.c_bool, pointer, pointer)(("objc_msgSend", self._objc))
        self._void = c.CFUNCTYPE(None, pointer, pointer)(("objc_msgSend", self._objc))
        data_type, player_type = get_class(b"NSData"), get_class(b"AVAudioPlayer")
        if not data_type or not player_type:
            raise OSError("macOS audio player unavailable")
        make_data = c.CFUNCTYPE(pointer, pointer, pointer, pointer, c.c_ulong)(
            ("objc_msgSend", self._objc)
        )
        init = c.CFUNCTYPE(pointer, pointer, pointer, pointer, pointer)(
            ("objc_msgSend", self._objc)
        )
        buffer = c.create_string_buffer(wav)
        data = make_data(data_type, self._selector(b"dataWithBytes:length:"), buffer, len(wav))
        if not data:
            raise OSError("Could not create speech data")
        player = self._object(player_type, self._selector(b"alloc"))
        self._player = init(player, self._selector(b"initWithData:error:"), data, None)
        if not self._player:
            raise OSError("Could not load speech audio")
        if not self._bool(self._player, self._selector(b"play")):
            self.stop()
            raise OSError("Could not start speech playback")

    def done(self) -> bool:
        if self._player and self._bool(self._player, self._selector(b"isPlaying")):
            return False
        self.stop()
        return True

    def stop(self) -> None:
        if self._player:
            self._void(self._player, self._selector(b"stop"))
            if self._bool(self._player, self._selector(b"isPlaying")):
                raise OSError("Speech stop unconfirmed")
            self._void(self._player, self._selector(b"release"))
            self._player = None
