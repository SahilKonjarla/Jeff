# Desktop console (M06)

`jeff desktop` is an optional PySide6 client. [Install and use it](../../../../README.md#macos-desktop-m06) on macOS 14 or later. Bootstrap imports Qt only for the desktop command. The desktop uses the CLI's installation selection and typed clients; it does not access PostgreSQL or Docker directly or run Git locally.

| Files | Responsibility |
| --- | --- |
| `workspace.py`, `window.py`, `session.py`, `review.py`, `review_window.py` | Tabbed workspace, off-thread request translation, and exact approval display. An approval is not Start; a claim is not proof of a running container. |
| `log_follow.py`, `log_window.py` | Bounded read-only cursor and viewer. Close, disconnect, or daemon replacement does not cancel a job. |
| `inbox.py`, `inbox_window.py` | Project-scoped watches, pending reads, and explicit acknowledgement of the selected notification. |
| `notification_poll.py`, `notifications.py`, `native_alerts.py` | Poll the daemon inbox off the UI thread; suppress replay and quiet-mode delivery without changing durable state. Cocoa presentation is best effort. |
| `lifecycle.py` | The same explicit Start/Stop and settings in the window and tray. GUI Start passes a masked, unsaved credential to the existing launcher, not to a separate store. |
| `icons.py`, `jeff-app.svg`, `jeff-tray.svg` | Placeholder artwork: full-color workspace/app icon and a monochrome Cocoa template for the menu bar. |

On disconnect, the console marks existing facts stale and drops actionable reviews. Reconnect rechecks project scope before allowing new mutations, never replaying old ones. A retained job identity supports read-only inspection. Modal viewers may delay alert presentation. Without a tray the window still works; alerts are unavailable, but the inbox does not depend on them.

Focused client and Qt coverage lives in `tests/unit/test_desktop*.py` and `tests/unit/test_cli_registration.py`. Offscreen tests do not prove macOS banners. The recorded operator walkthroughs used one shared synthetic PostgreSQL installation. The current desktop does not provide arbitrary execution, a backend settings editor, or audio/global shortcuts. Hold-to-talk remains disabled until M07.
