"""Bounded, process-local Silero detector for the M07 microphone probe only."""

import hashlib
import sys
from importlib import import_module
from pathlib import Path
from threading import Lock
from typing import Any, Protocol

_PROOF = Path(__file__).resolve().parent.parent / ".agent-work/temporary/m07-stt-ojua3pqa/venv"
_ASSET = "faster_whisper/assets/silero_vad_v6.onnx"
_HASH = "4cbf549b8326f60f80f2536d9eefeb450a9abe83365a098031c89719f1be17d2"
SUPPORTED_RATES = (16_000, 24_000, 48_000)
_MAX_BYTES = 48_000  # Half a second at 48 kHz; still finite at lower rates.


class FrameClassifier(Protocol):
    """Classify an in-memory input frame with state local to this probe."""

    def reset(self) -> None: ...

    def accept(self, pcm: bytes, rate: int) -> bool: ...


class BufferedSpeechActivity:
    """Copy only bounded PCM in the native callback; classify on the probe loop."""

    def __init__(self, classifier: FrameClassifier) -> None:
        self._classifier = classifier
        self._lock = Lock()
        self._pending = bytearray()
        self._rate = 0
        self._invalid = False

    def reset(self) -> None:
        with self._lock:
            self._pending.clear()
            self._rate = 0
            self._invalid = False
        self._classifier.reset()

    def push(self, pcm: bytes, rate: int) -> None:
        with self._lock:
            if self._invalid:
                return
            if (
                rate not in SUPPORTED_RATES
                or self._rate not in (0, rate)
                or len(pcm) % 2
                or len(self._pending) + len(pcm) > _MAX_BYTES
            ):
                self._pending.clear()
                self._invalid = True
                return
            self._rate = rate
            self._pending.extend(pcm)

    def poll(self) -> bool:
        with self._lock:
            if self._invalid:
                raise OSError("Silero PCM format or backlog exceeded the probe limit")
            rate, pcm = self._rate, bytes(self._pending)
            self._pending.clear()
        return bool(pcm) and self._classifier.accept(pcm, rate)


class _SileroFrames:
    """Preserve resampling and recurrent state across buffers of one hold only."""

    def __init__(self, np: Any, session: Any) -> None:
        self._np, self._session = np, session
        self.reset()

    def reset(self) -> None:
        np = self._np
        self._remainder = np.empty(0, dtype=np.float32)
        self._samples = np.empty(0, dtype=np.float32)
        self._context = np.zeros(64, dtype=np.float32)
        self._hidden = np.zeros((1, 1, 128), dtype=np.float32)
        self._cell = np.zeros((1, 1, 128), dtype=np.float32)
        self._consecutive = 0
        self._detected = False

    def accept(self, pcm: bytes, rate: int) -> bool:
        if self._detected:
            return True
        np = self._np
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        if rate in (24_000, 48_000):
            samples = np.concatenate((self._remainder, samples))
            stop = len(samples) // 3 * 3
            self._remainder = samples[stop:].copy()
            triples = samples[:stop].reshape(-1, 3)
            if rate == 48_000:
                samples = triples.mean(axis=1)
            else:
                # Average over two 1.5-sample intervals for each three input samples.
                scaled = np.empty((len(triples), 2), dtype=np.float32)
                scaled[:, 0] = (2 * triples[:, 0] + triples[:, 1]) / 3
                scaled[:, 1] = (triples[:, 1] + 2 * triples[:, 2]) / 3
                samples = scaled.reshape(-1)
        self._samples = np.concatenate((self._samples, samples))
        stop = len(self._samples) // 512 * 512
        if stop == 0:
            return False
        frames = self._samples[:stop].reshape(-1, 512)
        self._samples = self._samples[stop:].copy()
        for frame in frames:
            inputs = np.concatenate((self._context, frame))[None, :]
            try:
                score, self._hidden, self._cell = self._session.run(
                    None, {"input": inputs, "h": self._hidden, "c": self._cell}
                )
            except Exception:
                raise OSError("Silero classification failed") from None
            self._context = frame[-64:].copy()
            self._consecutive = self._consecutive + 1 if float(score.item()) >= 0.5 else 0
            if self._consecutive == 3:
                self._detected = True
                break
        return self._detected


def load_silero() -> BufferedSpeechActivity:
    """Reuse the exact isolated runtime and detector; never install or resolve a model."""
    site = _PROOF / "lib/python3.12/site-packages"
    asset = site / _ASSET
    try:
        if (
            asset.stat().st_size != 1_245_151
            or hashlib.sha256(asset.read_bytes()).hexdigest() != _HASH
        ):
            raise OSError("Unexpected Silero asset")
        sys.path.append(str(site))  # This path applies only to the disposable probe process.
        np = import_module("numpy")
        ort = import_module("onnxruntime")
        for module, version in ((np, "2.5.4"), (ort, "1.31.0")):
            module_path = module.__file__
            if (
                module.__version__ != version
                or module_path is None
                or not Path(module_path).resolve().is_relative_to(site.resolve())
            ):
                raise OSError("Unexpected retained Silero runtime")
        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        session = ort.InferenceSession(
            str(asset), sess_options=options, providers=["CPUExecutionProvider"]
        )
    except Exception:
        raise OSError(
            "Retained Silero runtime or asset unavailable; no capture attempted"
        ) from None
    return BufferedSpeechActivity(_SileroFrames(np, session))
