"""Read-only verification of one installation-owned macOS fixture bundle."""

import hashlib
import os
import plistlib
import re
import stat
import struct
import subprocess
import time
from pathlib import Path

from jeff.application.execution.native_pty import NativePtyArtifact


class NativePtyFault(ValueError):
    """Public-safe refusal. Never include signing output or arbitrary paths."""


def _budget(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if not 0 < remaining < float("inf"):
        raise NativePtyFault("Native terminal deadline unavailable.")
    return remaining


def _safe_directories(path: Path) -> None:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise NativePtyFault("Native terminal path is not canonical.")
    for parent in (*reversed(path.parents), path):
        facts = parent.lstat()
        sticky = parent in (Path("/private/tmp"), Path("/private/var/tmp")) and (
            facts.st_uid == 0 and facts.st_mode & stat.S_ISVTX
        )
        if (
            not stat.S_ISDIR(facts.st_mode)
            or facts.st_uid not in (0, os.geteuid())
            or (facts.st_mode & 0o022 and not sticky)
        ):
            raise NativePtyFault("Native terminal path is unsafe.")


def _identity(facts: os.stat_result) -> tuple[int, ...]:
    return (
        facts.st_dev,
        facts.st_ino,
        facts.st_mode,
        facts.st_uid,
        facts.st_nlink,
        facts.st_size,
        facts.st_mtime_ns,
        facts.st_ctime_ns,
    )


def _read_pinned(
    path: Path, limit: int, *, executable: bool = False
) -> tuple[bytes, tuple[int, ...]]:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as file:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid not in (0, os.geteuid())
            or before.st_nlink != 1
            or not 0 < before.st_size <= limit
            or before.st_mode & 0o7022
            or (executable and not before.st_mode & 0o100)
        ):
            raise NativePtyFault("Native terminal artifact is unsafe.")
        data = file.read(limit + 1)
        signature = _identity(before)
        if (
            len(data) != before.st_size
            or signature != _identity(os.fstat(fd))
            or signature != _identity(path.lstat())
        ):
            raise NativePtyFault("Native terminal artifact changed.")
        return data, signature


def _codesign(args: tuple[str, ...], *, deadline: float) -> tuple[bytes, bytes]:
    result = subprocess.run(
        ("/usr/bin/codesign", *args),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        timeout=min(3, _budget(deadline)),
        check=False,
    )
    if result.returncode or len(result.stdout) + len(result.stderr) > 16384:
        raise NativePtyFault("Native terminal signature unconfirmed.")
    return result.stdout, result.stderr


def verify_native_bundle(bundle: Path, pin: NativePtyArtifact, *, deadline: float) -> Path:
    """Check hashes, ARM64 executable type, strict bundle seal, and exact entitlements."""
    binary = bundle / "Contents" / "MacOS" / pin.executable
    info_path = bundle / "Contents" / "Info.plist"
    try:
        _budget(deadline)
        _safe_directories(binary.parent)
        if bundle.suffix != ".app":
            raise NativePtyFault("Native terminal bundle is not an app.")
        binary_bytes, executable_identity = _read_pinned(binary, 4 * 1024 * 1024, executable=True)
        info_bytes, info_identity = _read_pinned(info_path, 16384)
        if hashlib.sha256(binary_bytes).hexdigest() != pin.executable_sha256 or (
            hashlib.sha256(info_bytes).hexdigest() != pin.info_sha256
        ):
            raise NativePtyFault("Native terminal artifact pin mismatch.")
        if (
            len(binary_bytes) < 32
            or struct.unpack_from("<5I", binary_bytes)[:2]
            != (
                0xFEEDFACF,
                0x0100000C,
            )
            or struct.unpack_from("<I", binary_bytes, 12)[0] != 2
        ):
            raise NativePtyFault("Native terminal helper is not a thin ARM64 executable.")
        info = plistlib.loads(info_bytes)
        if (
            not isinstance(info, dict)
            or info.get("CFBundleIdentifier") != pin.bundle_id
            or info.get("CFBundleExecutable") != pin.executable
            or info.get("CFBundlePackageType") != "APPL"
        ):
            raise NativePtyFault("Native terminal bundle identity mismatch.")
        _codesign(("--verify", "--strict", str(bundle)), deadline=deadline)
        _, metadata = _codesign(("-d", "--verbose=4", str(binary)), deadline=deadline)
        identifier = re.findall(rb"(?m)^Identifier=([^\r\n]+)$", metadata)
        cdhash = re.findall(rb"(?m)^CDHash=([0-9a-f]{40})$", metadata)
        if identifier != [pin.bundle_id.encode("ascii")] or cdhash != [
            pin.code_directory_hash.encode("ascii")
        ]:
            raise NativePtyFault("Native terminal signing identity mismatch.")
        encoded, _ = _codesign(("-d", "--entitlements", ":-", str(binary)), deadline=deadline)
        entitlements = plistlib.loads(encoded)
        if (
            not isinstance(entitlements, dict)
            or set(entitlements) != {"com.apple.security.app-sandbox"}
            or entitlements["com.apple.security.app-sandbox"] is not True
        ):
            raise NativePtyFault("Native terminal entitlements are not sandbox-only.")
        _safe_directories(binary.parent)
        if executable_identity != _identity(binary.lstat()) or info_identity != _identity(
            info_path.lstat()
        ):
            raise NativePtyFault("Native terminal artifact changed during signing checks.")
        _budget(deadline)
    except (OSError, plistlib.InvalidFileException, subprocess.SubprocessError):
        raise NativePtyFault("Native terminal bundle verification unavailable.") from None
    return binary
