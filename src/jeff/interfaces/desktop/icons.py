"""Placeholder artwork shared by the console and the macOS menu bar."""

from pathlib import Path
from typing import Literal

from PySide6 import QtGui  # type: ignore[import-not-found,unused-ignore]


def jeff_icon(variant: Literal["app", "tray", "tray-mic"]) -> QtGui.QIcon:
    icon = QtGui.QIcon(str(Path(__file__).with_name(f"jeff-{variant}.svg")))
    if variant != "app":
        # Cocoa treats a mask as a template and chooses its color for the current appearance.
        icon.setIsMask(True)
    return icon
