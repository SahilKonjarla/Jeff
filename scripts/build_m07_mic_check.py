"""Build and verify a local Jeff app or a disposable proof bundle; never launch it.

The embedded interpreter and sources stay tied to this checkout. The local
signature verifies the bundle, not portability or macOS permission attribution.
"""

import argparse
import json
import plistlib
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

_ROOT = Path(__file__).resolve().parent.parent
_BUNDLE_ID = "local.jeff.m07-mic-check"
_APP_NAME = "Jeff M07 Mic Check"
_EXECUTABLE = "jeff-m07-mic-check"


def build(*, desktop: bool = False, jeff_desktop: bool = False) -> Path:
    """Build one bundle against the checkout’s Python; never replace Jeff.app or launch it."""
    if desktop and jeff_desktop:
        raise ValueError("Choose one desktop bundle type.")
    if sys.platform != "darwin":
        raise RuntimeError("This probe requires macOS.")
    python = Path(sys.executable)
    if sys.prefix == sys.base_prefix or python.parent != _ROOT / ".venv" / "bin":
        raise RuntimeError("Run with the Jeff checkout's .venv/bin/python.")
    library = Path(sys.base_prefix) / "Python"
    if not library.is_file():
        raise RuntimeError("The local CPython framework library was not found.")
    temporary = _ROOT / ".agent-work" / "temporary"
    if temporary.resolve() != temporary or not temporary.is_dir():
        raise RuntimeError("Expected the existing local .agent-work/temporary directory.")
    if jeff_desktop:
        app_name, bundle_id, executable = "Jeff", "local.jeff.desktop", "jeff-desktop"
    elif desktop:
        app_name, bundle_id, executable = (
            "Jeff Desktop Proof",
            "local.jeff.m07-desktop-proof",
            _EXECUTABLE,
        )
    else:
        app_name, bundle_id, executable = _APP_NAME, _BUNDLE_ID, _EXECUTABLE
    destination = temporary / "Jeff.app"
    if jeff_desktop and (destination.exists() or destination.is_symlink()):
        raise RuntimeError("Jeff.app already exists; move it aside before rebuilding.")
    bundle = Path(mkdtemp(prefix="m07-mic-", dir=temporary)) / f"{app_name}.app"
    contents = bundle / "Contents"
    binary = contents / "MacOS" / executable
    binary.parent.mkdir(parents=True)
    plist = contents / "Info.plist"
    metadata = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleName": app_name,
        "CFBundleDisplayName": app_name,
        "CFBundleExecutable": executable,
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1",
        "CFBundleShortVersionString": "1.0",
        "NSMicrophoneUsageDescription": (
            "Jeff uses the microphone only during an armed hold-to-talk shortcut. "
            "The released clip is processed by Ollama on this Mac. Jeff does not save it."
            if jeff_desktop
            else f"{app_name} uses the microphone only during a held shortcut "
            "in an explicitly armed test. It does not save or transmit audio."
        ),
    }
    plist.write_bytes(plistlib.dumps(metadata))
    module = "m07_desktop_proof" if desktop else "m07_mic_check"
    call = "main()" if desktop else "main(bundled=True)"
    entry = (
        f"import sys; sys.path[:0] = [{str(_ROOT)!r}, {str(_ROOT / 'src')!r}]; "
        f"from scripts.{module} import main; raise SystemExit({call})"
    )
    flags = []
    if jeff_desktop:
        entry = (
            f"import sys; sys.path.insert(0, {str(_ROOT / 'src')!r}); "
            "from jeff.bootstrap.main import open_bundled_desktop; "
            "raise SystemExit(open_bundled_desktop())"
        )
        flags = ["-DJEFF_DESKTOP_APP", "-DJEFF_MIC_REQUEST=JeffDesktopRequestMicrophone"]
    realtime = [str(_ROOT / "scripts/m07_realtime_transport.m")] if desktop else []
    subprocess.run(
        [
            "/usr/bin/clang",
            "-fobjc-arc",
            "-fblocks",
            "-Wl,-export_dynamic",
            *flags,
            f"-DJEFF_BUNDLE_ID={json.dumps(bundle_id)}",
            f"-DJEFF_PY_LIBRARY={json.dumps(str(library))}",
            f"-DJEFF_PY_EXECUTABLE={json.dumps(str(python))}",
            f"-DJEFF_PY_ENTRY={json.dumps(entry)}",
            "-framework",
            "Foundation",
            "-framework",
            "AVFoundation",
            str(_ROOT / "scripts/m07_mic_launcher.m"),
            *realtime,
            "-o",
            str(binary),
        ],
        check=True,
    )
    subprocess.run(["/usr/bin/plutil", "-lint", str(plist)], check=True)
    subprocess.run(["/usr/bin/codesign", "--sign", "-", str(bundle)], check=True)
    subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", "--verbose=2", str(bundle)], check=True
    )
    if plistlib.loads(plist.read_bytes()) != metadata:
        raise RuntimeError("Bundle metadata readback did not match.")
    if jeff_desktop:
        # Expose the CLI target only after the staged bundle passes verification.
        bundle.rename(destination)
        return destination
    return bundle


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    kind = parser.add_mutually_exclusive_group()
    kind.add_argument("--desktop", action="store_true", help="build the isolated desktop proof")
    kind.add_argument("--jeff-desktop", action="store_true", help="build the local Jeff.app")
    args = parser.parse_args()
    print(build(desktop=args.desktop, jeff_desktop=args.jeff_desktop))
