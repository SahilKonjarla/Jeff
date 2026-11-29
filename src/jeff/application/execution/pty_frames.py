"""Bounded interactive frames, separate from authorization and cancellation."""

from struct import Struct
from uuid import UUID

from pydantic import ValidationError

from .pty_session import PtyInput, PtyRequest, PtyResize, PtySession

# A distinct magic means JFG2 must reject these bytes as a control frame.
_MAGIC = b"JPT1"
_HEADER = Struct("!4sB16sIH")  # magic, kind, session, sequence, payload length
_SIZE = Struct("!HH")
_MAX_PAYLOAD = 128
MAX_PTY_FRAME_BYTES = _HEADER.size + _MAX_PAYLOAD


class PtyFrameFault(ValueError):
    """Fixed protocol failure without exposing the supplied bytes."""


def encode_pty_frame(request: PtyRequest) -> bytes:
    """Encode typed input or resize; cancel belongs to the job controller."""
    try:
        request = PtyRequest.model_validate(request.model_dump())
    except ValidationError:
        raise PtyFrameFault("Invalid PTY request.") from None
    action = request.action
    if isinstance(action, PtyInput):
        kind, payload = 1, action.data
    elif isinstance(action, PtyResize):
        kind, payload = 2, _SIZE.pack(action.rows, action.columns)
    else:
        raise PtyFrameFault("Cancellation is not a PTY frame.")
    return (
        _HEADER.pack(_MAGIC, kind, request.session_id.bytes, request.sequence, len(payload))
        + payload
    )


PTY_HEADER_BYTES = _HEADER.size


def pty_payload_length(header: bytes) -> int:
    """Validate the fixed header before a stream reader buffers the payload."""
    if not isinstance(header, bytes) or len(header) != PTY_HEADER_BYTES:
        raise PtyFrameFault("Invalid PTY header length.")
    magic, kind, _, sequence, length = _HEADER.unpack(header)
    if (
        magic != _MAGIC
        or not 1 <= sequence <= 8192
        or not ((kind == 1 and 1 <= length <= _MAX_PAYLOAD) or (kind == 2 and length == _SIZE.size))
    ):
        raise PtyFrameFault("Invalid PTY header.")
    return int(length)


def decode_pty_frame(frame: bytes) -> PtyRequest:
    """Decode exactly one frame; never accept trailing bytes or resynchronize."""
    if not isinstance(frame, bytes) or not _HEADER.size <= len(frame) <= MAX_PTY_FRAME_BYTES:
        raise PtyFrameFault("Invalid PTY frame length.")
    magic, kind, session, sequence, length = _HEADER.unpack_from(frame)
    if magic != _MAGIC or length != len(frame) - _HEADER.size:
        raise PtyFrameFault("Invalid PTY header.")
    payload = frame[_HEADER.size :]
    try:
        action: PtyInput | PtyResize
        if kind == 1:
            action = PtyInput(data=payload)
        elif kind == 2 and length == _SIZE.size:
            rows, columns = _SIZE.unpack(payload)
            action = PtyResize(rows=rows, columns=columns)
        else:
            raise PtyFrameFault("Unknown PTY frame kind or shape.")
        return PtyRequest(session_id=UUID(bytes=session), sequence=sequence, action=action)
    except ValidationError:
        raise PtyFrameFault("Invalid PTY frame payload.") from None


def accept_pty_frame(
    session: PtySession, frame: bytes, *, now_ms: int
) -> tuple[PtySession, PtyRequest]:
    """Check the admitted session and sequence before returning a dispatchable request."""
    request = decode_pty_frame(frame)
    try:
        updated = session.accept(request, now_ms=now_ms)
    except ValueError:
        raise PtyFrameFault("PTY session refused the frame; do not replay it.") from None
    return updated, request
