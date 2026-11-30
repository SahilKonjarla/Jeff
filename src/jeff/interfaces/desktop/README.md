# Desktop console (M06)

`jeff desktop` is an optional PySide6 client. [Install and use it](../../../../README.md#macos-desktop-m06) on macOS 14 or later. Bootstrap imports Qt only for the desktop command. The desktop uses the CLI's installation selection and typed clients; it does not access PostgreSQL or Docker directly or run Git locally.

| Files | Responsibility |
| --- | --- |
| `workspace.py`, `window.py`, `session.py`, `review.py`, `review_window.py` | Tabbed workspace, off-thread request translation, and exact approval display. An approval is not Start; a claim is not proof of a running container. |
| `log_follow.py`, `log_window.py` | Bounded read-only cursor and viewer. Close, disconnect, or daemon replacement does not cancel a job. |
| `inbox.py`, `inbox_window.py` | Project-scoped watches, pending reads, and explicit acknowledgement of the selected notification. |
| `notification_poll.py`, `notifications.py`, `native_alerts.py` | Poll the daemon inbox off the UI thread; suppress replay and quiet-mode delivery without changing durable state. Cocoa presentation is best effort. |
| `lifecycle.py` | The same explicit Start/Stop and settings in the window and tray. GUI Start passes a masked, unsaved credential to the existing launcher, not to a separate store. |
| `voice_shortcut.py`, `voice_shortcut_settings.py`, `mac_hotkey.py` | Session-local shortcut selection and an explicit 30-second macOS registration test. No microphone access. |
| `mac_audio.py` | Read-only snapshot of the macOS default input name and microphone permission for the calling process. No prompt or desktop/CLI entry point yet. |
| `mac_audio_capture.py`, `voice_capture.py` | Capture adapter and hold lifecycle. Bind each hold to the resolved System Default input, discard on detected route or permission loss, and discard all PCM. The level gate is provisional, not speech recognition. Tests use fake devices; native queue setup and teardown still need hardware verification. |
| `voice_controls.py` | Explicit arm/disarm and capture status in the console. Requires pre-existing authorization and a connected selected project. Hide, disconnect, settings, and quit disarm; reconnect never re-arms. |
| `icons.py`, `jeff-app.svg`, `jeff-tray.svg` | Placeholder artwork: full-color workspace/app icon and a monochrome Cocoa template for the menu bar. |

On disconnect, the console marks existing facts stale and drops actionable reviews. Reconnect rechecks project scope before allowing new mutations, never replaying old ones. A retained job identity supports read-only inspection. Modal viewers may delay alert presentation. Without a tray the window still works; alerts are unavailable, but the inbox does not depend on them.

Focused client and Qt coverage lives in `tests/unit/test_desktop*.py` and `tests/unit/test_cli_registration.py`. Offscreen tests do not prove macOS banners. The recorded operator walkthroughs used one shared synthetic PostgreSQL installation. The desktop does not provide arbitrary execution, a backend settings editor, or speech recognition/playback. The opt-in capture control drops all audio. It never requests permissions; the separate diagnostic app's grant is not reused. In Settings, **Test shortcut** temporarily registers only the selected chord while the dialog is open; Jeff does not monitor other shortcuts. The default is **Control+Shift+Space**. To check it, switch to another app, press and release the chord, then return to Settings and look for **Release detected**. A conflict leaves the shortcut unavailable; apply a different chord or reset to default. Closing Settings or stopping the test releases the registration. Settings do not persist across desktop sessions in this slice.
