"""Build and verify a disposable local probe bundle; never launch it.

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


def build(*, desktop: bool = False) -> Path:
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
    app_name = "Jeff Desktop Proof" if desktop else _APP_NAME
    bundle_id = "local.jeff.m07-desktop-proof" if desktop else _BUNDLE_ID
    bundle = Path(mkdtemp(prefix="m07-mic-", dir=temporary)) / f"{app_name}.app"
    contents = bundle / "Contents"
    binary = contents / "MacOS" / _EXECUTABLE
    binary.parent.mkdir(parents=True)
    plist = contents / "Info.plist"
    metadata = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleName": app_name,
        "CFBundleDisplayName": app_name,
        "CFBundleExecutable": _EXECUTABLE,
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1",
        "CFBundleShortVersionString": "1.0",
        "NSMicrophoneUsageDescription": (
            f"{app_name} uses the microphone only during a held shortcut "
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
    realtime = [str(_ROOT / "scripts/m07_realtime_transport.m")] if desktop else []
    subprocess.run(
        [
            "/usr/bin/clang",
            "-fobjc-arc",
            "-fblocks",
            "-Wl,-export_dynamic",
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
    return bundle


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop", action="store_true", help="build the isolated desktop proof")
    print(build(desktop=parser.parse_args().desktop))
