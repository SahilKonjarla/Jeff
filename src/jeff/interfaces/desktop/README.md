# Desktop console (M06)

`jeff desktop` is an optional PySide6 client. [Install and use it](../../../../README.md#macos-desktop-m06) on macOS 14 or later. Bootstrap imports Qt only for the desktop command. The desktop uses the CLI's installation selection and typed clients; it does not access PostgreSQL or Docker directly or run Git locally.

| Files | Responsibility |
| --- | --- |
| `workspace.py`, `window.py`, `session.py`, `review.py`, `review_window.py` | Tabbed workspace, off-thread request translation, and exact approval display. An approval is not Start; a claim is not proof of a running container. |
| `log_follow.py`, `log_window.py` | Bounded read-only cursor and viewer. Close, disconnect, or daemon replacement does not cancel a job. |
| `inbox.py`, `inbox_window.py` | Project-scoped watches, pending reads, and explicit acknowledgement of the selected notification. |
| `notification_poll.py`, `notifications.py`, `native_alerts.py` | Poll the daemon inbox off the UI thread; suppress replay and quiet-mode delivery without changing durable state. Cocoa presentation is best effort. |
| `lifecycle.py` | The same explicit Start/Stop and settings in the window and tray. GUI Start passes a masked, unsaved credential to the existing launcher, not to a separate store. |
| `voice_shortcut_settings.py` | Session-local shortcut selection and an explicit 30-second registration test. No microphone access. |
| `voice_controls.py` | Explicit arm/disarm and capture status in the console. Requires pre-existing authorization and a connected selected project. Hide, disconnect, settings, and quit disarm; reconnect never re-arms. |
| `voice_pipeline.py` | Desktop Proof only: hand off a bounded released utterance, route deterministic questions and a proposal preview, and present scoped ephemeral replies. Inject speech adapters rather than importing native or network I/O. |
| `icons.py`, `jeff-app.svg`, `jeff-tray.svg` | Placeholder artwork: full-color workspace/app icon and a monochrome Cocoa template for the menu bar. |

[Bootstrap](../../bootstrap/desktop_voice.py) injects native registration and capture into the UI. Shared policies live in application ([capture](../../application/voice_capture.py), [shortcuts](../../application/voice_shortcut.py), [fallback](../../application/speech_fallback.py)); infrastructure owns the [macOS input queue](../../infrastructure/mac_audio_capture.py), [local Ollama](../../infrastructure/ollama_speech.py), and [OpenAI HTTPS](../../infrastructure/openai_transcription_https.py). See the [Desktop Proof walkthrough](../../../../scripts/README.md#m07-isolated-desktop-proof-operator-only) for permission attribution and verified scope.

On disconnect, the console marks existing facts stale and drops actionable reviews. Reconnect rechecks project scope before allowing new mutations, never replaying old ones. A retained job identity supports read-only inspection. Modal viewers may delay alert presentation. Without a tray the window still works; alerts are unavailable, but the inbox does not depend on them.

Focused client and Qt coverage lives in `tests/unit/test_desktop*.py` and `tests/unit/test_cli_registration.py`. Offscreen tests do not prove macOS banners. The recorded operator walkthroughs used one shared synthetic PostgreSQL installation. The ordinary desktop does not provide arbitrary execution, a backend settings editor, or speech recognition/playback. The opt-in capture control drops all audio. It never requests permissions; the separate diagnostic app's grant is not reused. In Settings, **Test shortcut** temporarily registers only the selected chord while the dialog is open; Jeff does not monitor other shortcuts. The default is **Control+Shift+Space**. To check it, switch to another app, press and release the chord, then return to Settings and look for **Release detected**. A conflict leaves the shortcut unavailable; apply a different chord or reset to default. Closing Settings or stopping the test releases the registration. Settings do not persist across desktop sessions in this slice.
