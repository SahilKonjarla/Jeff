"""Load only the OpenAI key on demand for Desktop Proof; never source shell files.

This deliberately accepts a single-line assignment, not shell expansion or a
production configuration profile. An unsafe first file must not fall through.
"""

import os
import re
import stat
from pathlib import Path

_MAX_FILE_BYTES = 65_536
_KEY = re.compile(r"(?:export\s+)?OPENAI_API_KEY(?=\s|=|$)")
_VALUE = re.compile(r"(?:'([A-Za-z0-9_.-]+)'|\"([A-Za-z0-9_.-]+)\"|([A-Za-z0-9_.-]+))(?:\s+#.*)?")


class CredentialFileError(OSError):
    """Report only a safe category, never the file contents or credential."""


def read_openai_key(root: Path) -> str | None:
    """Prefer a private .env.local; fall back to .env only when the key is absent."""
    for name in (".env.local", ".env"):
        value = _read_key(root / name)
        if value is not None:
            return value
    return None


def _read_key(path: Path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise CredentialFileError("Could not safely open the credential file") from None

    try:
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
                or info.st_size > _MAX_FILE_BYTES
            ):
                raise CredentialFileError("Credential file must be private and owner-only")
            contents = source.read(_MAX_FILE_BYTES + 1)
            if len(contents) != info.st_size:
                raise CredentialFileError("Credential file changed during read")
    except CredentialFileError:
        raise
    except OSError:
        raise CredentialFileError("Could not read the credential file") from None
    try:
        lines = contents.decode("utf-8").splitlines()
    except UnicodeError:
        raise CredentialFileError("Credential file must be UTF-8") from None

    value: str | None = None
    for raw in lines:
        line = raw.strip()
        key = _KEY.match(line)
        if key is None:
            continue
        assignment = line[key.end() :].lstrip()
        match = _VALUE.fullmatch(assignment[1:].strip()) if assignment.startswith("=") else None
        if match is None or value is not None:
            raise CredentialFileError("Invalid or duplicate OPENAI_API_KEY assignment")
        value = next(part for part in match.groups() if part is not None)
        if len(value) > 512:
            raise CredentialFileError("Invalid OPENAI_API_KEY assignment")
    return value
