# Jeff

Local, human-supervised developer assistant for **macOS**. Accepted work covers authenticated daemon lifecycle, project/Git questions, durable history, approved Docker and pytest jobs, and the fixed M05 service and terminal fixtures. M05 includes owned service control, an offline image build, and bounded container and native macOS terminals. M06 adds an optional macOS desktop for the same daemon, accepted within the recorded macOS fixture scope. M07 adds local hold-to-talk speech and spoken completion alerts to ordinary Desktop. The isolated [Desktop Proof](scripts/README.md#m07-isolated-desktop-proof-operator-only) additionally exercises opt-in cloud speech. M08 adds an opt-in local pytest-summary route; Pi/MCP/SSH integration has not started.

Docker is the backend for explicitly declared application jobs, not a replacement for the native Jeff daemon or permission to containerize development checks. Linux Jeff client/runtime compatibility is out of scope. [Source map](src/README.md), [CLI contract and uncertainty guidance](src/jeff/interfaces/README.md), [test map](tests/README.md).

## Install

From this source checkout, use Python3.12+ and system Git. Recorded runtime evidence is macOS/CPython3.12 on Apple ARM64. Installation is an explicit operator action, not permission for an agent to upgrade normal state:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

For development, replace the final command with:

```bash
python -m pip install -r requirements-dev.lock -e '.[dev]'
```

Dependencies and tools are declared in `pyproject.toml`. The development lock is a tested Mac/Python snapshot, not a cross-platform hash lock. `requirements.txt` alone does not install the CLI. Reuse the existing environment when dependencies have not changed; deactivation does not stop Jeff.

M03 was accepted at **wire14 / DB10 / guarded opt-in settings4 / default settings2**. Accepted M04 used **wire14 / DB12** for pytest results and job watches. The later PostgreSQL-backend work keeps the application native and supports PostgreSQL schema 1; SQLite DB12 remains the legacy import format. Legacy settings1/2/3 remain parseable; settings3 alone cannot enable new configured guarded launches. Match client and daemon installations. Older binaries do not support DB12 or downgrade. Verification uses isolated fixtures, not a normal-installation migration or fresh-machine distribution test.

## PostgreSQL-backed Jeff

PostgreSQL is Jeff’s default storage backend; normal startup does not fall back
to SQLite. The local setup uses a `jeff-postgres` container on
`127.0.0.1:55432`, with a dedicated `jeff-postgres-data` volume. `jeff start` and
`jeff stop` control the native daemon only. To stop or start the database itself,
use `docker stop jeff-postgres` or `docker start jeff-postgres`. Docker’s
`unless-stopped` policy does not start Docker Desktop itself.

For a configured installation, supply `JEFF_POSTGRES_PASSWORD` privately for
`jeff start` and unset it afterward. If PostgreSQL is unavailable Jeff refuses to
start; it won’t create a replacement SQLite store. Use `jeff doctor --json` for
live backend and schema readiness. Stopped diagnostics do not connect to the
server or read its credentials. See the [startup and backup guide](src/jeff/bootstrap/runtime/README.md#postgresql-startup).

## macOS desktop (M06)

Install the optional desktop extra (`python -m pip install -e '.[desktop]'`) on
macOS 14 or later. In the local checkout, explicitly build the ad-hoc signed app with
`.venv/bin/python -m scripts.build_m07_mic_check --jeff-desktop` (requires Xcode Command
Line Tools). Then run `jeff desktop` to open that `Jeff.app` without starting the daemon.
The app is tied to this checkout and its Python framework; installed wheels do not include
it. The CLI does not compile it on launch. **Console**, **Jobs**, and **Inbox** are separate tabs; project and
connection controls stay visible. Choose the registered project folder, start Jeff explicitly from
the window or CLI if needed, and use **Refresh connection** and **What branch am I on?**. The result
shows the project and request IDs. The console uses the same installation
selection (`JEFF_DATA_DIR` and `JEFF_RUNTIME_DIR`) as the CLI; closing the console
leaves the daemon alone. With guarded execution enabled, **Request pytest run…**
previews the `pytest` profile and the two synthetic fixture inputs (`service.py`
and `test_service.py`). Confirm only after reviewing them as non-secret public
data. The console creates a pending proposal and shows its approval ID and
digest. Use **Review proposal…** to inspect the full Docker manifest, then
explicitly approve or deny that digest, or close without deciding. Neither
decision starts a job. After a confirmed approval, **Start approved run…**
submits a separate Start. Use **Refresh job status** to see durable state and
saved pytest results. If Start is unconfirmed, inspect the job rather than
retrying. **Follow job logs…** opens a pane beside the job results. It shows
bounded sanitized output, labels gaps and truncation, and never cancels a job
when closed. In **Inbox**, **Watch selected job** registers a durable watch;
the tab displays pending notifications for the selected project. Refreshing
or leaving the inbox does
not acknowledge anything; use **Acknowledge selected notification**. While the
console is open, newly observed completions for the selected project can show
native macOS alerts. **Quiet mode** suppresses alerts for the current window
without clearing the inbox. Old alerts are not replayed when opening the
console or leaving quiet mode. If native alerts are unavailable, use the inbox.
The console checks the daemon periodically. It labels old results stale and
revalidates the selected project before enabling actions after a disconnect or
restart. Pending review controls are not restored automatically. The window and
macOS menu bar provide explicit **Start Jeff…**, **Stop Jeff…**, project selection,
and quiet mode. Start prompts for the PostgreSQL password and passes it through
Jeff’s existing startup pipe without saving it. **Settings…** has session quiet
mode under **General** and a no-audio shortcut test under **Voice**. The default is **Control+Shift+Space**;
apply another chord or reset it in Settings. The test temporarily registers
only that chord without opening the mic. In **Console**, **Arm hold to talk** is
available after connecting to a selected project and granting microphone access to **Jeff**.
In **Settings → Voice → Microphone diagnostics**, click **Request microphone access** if
macOS has not decided yet. This does not arm the mic. To ask **“What branch am I on?”**,
arm it separately, hold the shortcut while speaking, and release. Jeff closes the mic before
sending the in-memory clip to local Ollama (`127.0.0.1:11434`, model `lfm3-audio:2b-mlx-bf16`).
The verified branch answer is displayed and spoken locally; **No playback** keeps it text-only.
**Stop speaking** or a fresh hold interrupts playback. Settings offers session-only voice choice,
optional local previews while held (off by default), and opt-in spoken completion alerts while
disarmed. Quiet mode suppresses those alerts. Alerts do not open the mic or acknowledge the inbox.
“Which ones failed?” reads only the selected reviewed job's saved result. “Run the tests” shows a
preview; go to **Jobs** to request a proposal, then review, approve, and start separately. Ordinary
Desktop does not use cloud speech or save the input clip or transcript.
Hiding the console, losing the daemon connection, or quitting disarms capture.
Under **Settings → Voice → Speaker diagnostics**, **Refresh output** shows the current macOS
speaker route. `jeff voice devices --json` and `jeff voice diagnose` report the default input
and output without starting Jeff, prompting, recording, or playing audio. CLI microphone
permission is for the CLI process, not Jeff.app; check the app’s own Settings for its grant.
A reported speaker does not guarantee volume or audible playback. `jeff voice configure` opens
Jeff.app on Voice settings; `jeff voice voices --json` lists the pinned model's supported voices
without contacting Ollama. `jeff listen --push-to-talk` opens Jeff.app disarmed, not a terminal
recorder. Launch commands open a new instance for the selected installation; close an existing
Jeff.app first if you want to reuse its shortcut.
Daemon and
execution configuration are managed outside the desktop. The menu bar uses Jeff’s speech-bubble
icon when the mic is off and a microphone icon while capture starts, runs, or remains unconfirmed.
Its read-only **Microphone** row shows **Off**, **Starting**, **Capturing**, or
**Cleanup unconfirmed**. It does not arm capture. If the tray is available, closing the window hides it;
reopen it from the tray. Without the tray, the window's controls remain
available and closing it exits only the desktop. Quitting the desktop never
stops the daemon. See the [desktop module map](src/jeff/interfaces/desktop/README.md).

### M07 verification and limits

M07 is accepted for ordinary local voice and Desktop Proof cloud fallback. The
scope limits below are accepted deferrals, not additional release gates for M07.

- **Ordinary Jeff.app:** On the isolated macOS installation, the operator confirmed the app’s
  own permission grant, mic-off startup, a visible and audible local branch reply, voice choice,
  recognition preview, the live menu-bar indicator, and a voice test preview that did not submit
  a job. Saved-result speech and spoken alerts have automated coverage in this path; those two
  ordinary-app flows were not repeated live.
- **Desktop Proof:** Separate live checks covered cloud STT and text-only TTS, stopping cloud
  playback, the disconnected local round trip, and speaking a saved job result and completion
  alert. The [proof walkthrough](scripts/README.md#m07-isolated-desktop-proof-operator-only)
  records the scope and limits of the local persistence check.
- **Not established:** Continuous microphone streaming to a recognizer, immediate closure on
  mid-hold macOS permission revocation, and an installed app distributed outside the checkout.
  Ordinary Jeff.app stays local-only. Its development bundle and the proof’s credential loader
  are not production distribution or cloud credential setup.
- **Closeout checks:** Ruff and strict mypy passed. All 1,335 unit and architecture tests passed,
  including native process inventory on macOS. Integration, acceptance, and CI were not rerun.

## Pytest jobs (M04)

With an explicitly configured guarded `pytest` profile whose pinned image contains
`/opt/jeff/pytest_job_runner.py`, run the following from the registered project.
The image must already contain compatible pytest dependencies and set `TMPDIR=/scratch`
for pytest’s file capture under the read-only filesystem policy.

```bash
jeff tests run --input service.py --input test_service.py
jeff execution approve <approval-id> --digest <manifest-sha256>
jeff execution start <approval-id> --digest <manifest-sha256>
jeff tests results <job-id> --json
```

`tests run` only proposes. List every reviewed input explicitly; Jeff does not
copy the whole checkout or prepare the image. The result uses the job ID, not
the approval ID. A missing or rejected report is not a substitute for the job’s
exit status. The report is separate from ordinary logs and expires with them.

`jeff ask "what failed?"` reads the latest pytest job in the current project,
including a job that has not finished yet. `jeff tests retry-failed <job-id>`
proposes a new job for the exact failed test IDs from a retained version 2 report.
Approve and start it separately. Retry requires the same pinned image, execution
profile and input bytes; to test changed source, propose a fresh `jeff tests run`.
Version 1 reports are still readable but cannot be used to propose retries.

The M08 local summary is a separate, read-only `ask` route:

```bash
jeff ask "summarize these test failures" --job <job-id> --json
```

It never infers the latest job. Jeff displays the saved counts and references
separately from the model's wording. Only counts and allowlisted exception types
are sent to the pinned local model, not logs, paths, or traceback text. This
slice requires an [explicit isolated Ollama configuration](src/jeff/bootstrap/runtime/README.md#m08-local-pytest-summaries)
and does not start Ollama or use cloud. Branch/change answers remain model-free.

In ordinary Jeff.app, **Select saved pytest job…** sets the exact job for the
current conversation. Use **Summarize these test failures** or say that phrase
with hold-to-talk. The selection clears on connection or project changes. For
an eligible failed report, **Request failed-test retry** creates a reviewable
proposal only; Approve and Start are still separate.

Use `jeff watch job <job-id>` to register a watch in the current project, then
`jeff watch pending` to read terminal notifications. `jeff watch ack <notification-id>`
acknowledges one notification. Reading does not acknowledge it: until acknowledged,
the same notification ID can appear again, including after a daemon restart.
A watched job whose outcome cannot be confirmed is reported as interrupted, not
as a test pass or failure.

## Development services and terminals (M05)

From a registered project, `jeff process list --json` and `jeff process ports --json` inspect native processes and listeners. With a declared Compose inspection target, `jeff docker status --json` reports container health and Docker-published port metadata. `jeff docker logs api --json` is an opt-in, sanitized one-shot tail; it does not support `--follow`. Docker-published ports and daemon-owned readiness relays are different facts.

The fixed `sandbox-project/api` fixture supports reviewed start, in-place restart, stop, removal, pinned image acquisition, and an offline build. `jeff project up` **proposes** a start. Use `jeff project approve APPROVAL_ID --digest REVIEWED_SHA256` and `jeff project apply APPROVAL_ID --digest REVIEWED_SHA256` as separate steps. An unconfirmed readiness check does not undo a confirmed start. `jeff project down START_JOB_ID` proposes stop; `--remove` proposes separate exact cleanup after stop. BuildKit requires the opt-in ARM64 VM bundle and v4 service journal. The build retains a verified untagged OCI archive; it does not import, tag, or start it.

`jeff terminal-review INSTANCE OPERATION.json`, `jeff terminal-start INSTANCE REQUEST.json`, and `jeff terminal-attach INSTANCE JOB SESSION` implement separate review, start, and visible attachment for the fixed fixtures. Native and container approvals are distinct. Native launch binds the signed sandboxed helper, private working directory, and fixed environment; it is not a general host shell. Ctrl-C requests cancellation of only the original owned session. An unconfirmed terminal result is not authority to replay a launch.

See the [runtime setup and journal prerequisites](src/jeff/bootstrap/runtime/README.md) and [CLI command map](src/jeff/interfaces/cli/README.md). Commands above are syntax examples, not authority to change the normal database or run a live proof.

## Start and use a project

```bash
jeff --help
jeff start --json
cd /path/to/your/project
jeff init --json
jeff config --json
jeff status --json
jeff ask "what branch am I on?"
jeff ask "what changed?" --json
jeff history --limit 50 --json
jeff debug last --json
jeff doctor --json
jeff stop --json
```

Choose the project deliberately; the path above is illustrative. Start/stop/doctor work outside Git. Help and syntax perform no project/runtime selection. There is no autostart or client-local action fallback. Stopped init/config/ask/history/debug fail instead of executing locally; status remains read-only.

Init preserves stable repository-root identity and private configuration. Registration is not branch-specific. Unsafe/tracked/moved configuration refuses; never delete state to repeat a test. YAML/ignore/SQL publication is not one atomic transaction. Private absolute `JEFF_DATA_DIR` and `JEFF_RUNTIME_DIR` overrides select locations, not credentials or authority; use them consistently. Agents need approved synthetic fixtures rather than default user state.

Git questions are deterministic and model-free. Change answers expose filtered metadata, not raw diff/file contents or complete-clean proof. Protected paths/submodules and filter-backed change reads refuse or are excluded; fixed Git argv does not permit arbitrary commands. [Git boundary](src/jeff/integrations/git/README.md).

History/debug reads are project-scoped, bounded and preserve unknown/retired distinctions. Debug selects accepted init/ask requests, not arbitrary latest completions. Event subscriptions are an installed-client API, not a follow/watch CLI. Doctor is read-only: no autostart, repair, migration, live SQL reader or secret dump. [Runtime contracts](src/jeff/application/runtime/README.md), [diagnostics](src/jeff/infrastructure/runtime_diagnostics/README.md).

## Approved execution — explicitly configured, default disabled

A trusted installation owner must supply private settings4 backend declarations, verified CLI/config/HOME resources, pinned installed JFG2 guard artifacts/timing policy, and explicitly classified **development** profiles. Startup does not discover/start Docker, pull images or run jobs. Readiness is not proof an engine/image is available. No permissive host or unguarded fallback exists.

These are syntax examples, not runnable acceptance handoffs. Replace IDs, profile, inputs and reviewed digest with actual inspected values:

```text
jeff execution propose --profile NAME --input source.py --request-id UUID --json -- EXECUTABLE ARG...
jeff execution approve APPROVAL_ID --digest REVIEWED_SHA256 --request-id UUID --json
jeff execution deny APPROVAL_ID --digest REVIEWED_SHA256 --request-id UUID --json
jeff execution start APPROVAL_ID --digest REVIEWED_SHA256 --request-id UUID --json
jeff execution cancel APPROVAL_ID --digest REVIEWED_SHA256 --request-id UUID --json
jeff execution show APPROVAL_ID --json
jeff execution logs APPROVAL_ID --json
jeff execution approvals list --limit 16 --json
jeff execution jobs list --limit 16 --after PREVIOUS_NEXT_AFTER --json
```

- Review the **full outer guarded manifest** and approve its exact digest. Old review-only/unguarded approvals never become guarded authority. Legacy `run`/`approvals`/`jobs` remain permanently review-only.
- Inputs are literal project-relative files, not globs/directories. The owner/operator must review argv and file contents as public/non-secret: snapshots and metadata can persist before approval. Names, hashes, read-only mounts and redaction do not certify arbitrary contents or destructive intent. Production/unclassified targets refuse.
- Start acknowledges a confirmed claim, not guest readiness/success. Cancel acknowledges intent, not termination. Retain request UUIDs and reconcile through scoped show/logs; missing replies never authorize retry.
- Fresh lists are project-scoped newest-first pages (default16/max32), not snapshots. Filter `jeff execution jobs list` with `--kind pytest|command` or `--state claimed|finished|unknown` (claim state). `jeff jobs list` remains review-only. A reserved job UUID is not a launched job; discovery never transfers mutation authority.
- For a fresh job, use `jeff jobs logs JOB_ID --follow` for up to 64 KiB of recent sanitized output followed by new output. Closing the viewer does not cancel the job. A reconnect shows the retained tail again; Jeff flags unavailable earlier output. Live history is in memory; after restart or replacement, only the bounded job archive is available. Pytest reports never appear in the log stream.
- Use `jeff jobs cancel JOB_ID --digest REVIEWED_SHA256` to resolve the job in the current project and submit the existing stop intent. The `jeff execution show/logs/cancel` commands still take approval IDs.
- Unavailable target verification before preparation/authority returns `execution_unavailable`, without download/fallback. The same raw fault after persistence/claim or uncertain helper cleanup remains unknown; do not infer nonexecution from an error code alone.
- Only the original captured worker/controller can stop/remove its verified owned job. Guard terminal, namespace exit, output EOF, removal and native daemon exit are separate facts. Incomplete output stays labelled incomplete.
- Unknown work stays quarantined/consumed across restart. No automatic retry, adoption, PID/CID/label-based control, DB reset or quarantine-clear API exists. Independent administrative removal does not rewrite Jeff's unknown outcome or refund authority. See [operator guidance](src/jeff/interfaces/README.md#m03-policy-and-uncertain-work-guidance).

`jeff stop` drains actual work. It may honestly return `runtime_stop_unconfirmed` even when the original daemon child subsequently exits: native exit alone is not confirmation of a job outcome/cleanup. Ctrl-C/disconnection/deactivating the venv is not cancellation.

## Verification scope

M05 was accepted for the fixed development fixtures and published on `m05-implementation` at `da9ff7b`, not merged. Live Apple ARM64 evidence covers service discovery/readiness, start/restart/stop/exact removal, cached acquisition, the offline VM build, both terminal flows, and collision/unhealthy/daemon-interruption closeout. It does not cover Compose log following, a cold pull, running the built OCI output, fixed-host-port collision, or a distributable signed native helper. PostgreSQL journal proofs used disposable databases, not an upgrade of the normal database.

M04 was accepted at `d7a9afc` after 83 focused source tests, a fresh noneditable
wheel, three real Docker jobs (failed, failed-only retry, repaired pass), and a
manual installed-CLI run covering logs, failure details and notification ACK.
Cancellation and active graceful restart were covered in separate real CLI checks;
unconfirmed restart was covered at the SQLite-owner test tier, not by a forced
native crash. This is Apple ARM64/macOS Docker Desktop evidence, not full-suite,
hosted CI, native macOS pytest compatibility, or live-database upgrade evidence.

M03 includes matched installed native success, typed nonzero exit versus guard timeout, owned cancel/cleanup, natural approval expiry and restart/no replay; real missing engine/image refusal; active shutdown; and operator-performed owner/provider interruption with honest unknown/log inspection and verified stopped-orphan administrative removal. Original failed scopes remain failed, not retrospectively passed.

The matched four-job proof uses wheel `cf202f…`. The availability correction's wheel `09fbcd…` has focused installed guard/availability regressions and actual native unavailable/interruption proof; no full four-job rerun on that newer wheel is claimed. Source/fake, installed, native, physical and human evidence are different tiers, not additive unique counts. Current overall accounting is36actual/53charged, not new execution capacity.

Limits remain explicit: no universal clock-floor/hostile-pressure guarantee, independent VM-wide task census, universal secret/destructive classifier, AMD64 runtime proof, complete engine privacy audit, fresh-machine upgrade or current full-suite/hosted-CI pass. Both Linux guard architectures are packaged; runtime evidence is selected ARM64 Docker Desktop. The GitHub workflow is published under explicit approval; its runs/output have not been audited here. No deployment or later-milestone result follows.

Detailed acceptance/history lives in local ignored `docs/specs/m03-acceptance-checklist.md`, `docs/jeff-progress.md` and `.agent-work/`; those may be absent from fresh clones. Component READMEs keep the operational contracts available without private receipts. Publication is not normal-state migration authority.

## Development and safety

From the source root in the existing development environment, these are repository check commands—not a report that they were run during documentation work:

```bash
.venv/bin/python -m pytest tests/unit tests/architecture tests/integration tests/acceptance -q
.venv/bin/python -m ruff check src tests scripts
.venv/bin/python -m ruff format --check src tests scripts
.venv/bin/python -m mypy src tests scripts
.venv/bin/python -m pip check
```

Select an approved finite test set and a **fresh private Git-negative arena outside every checkout** before execution. Ignored scratch inside Jeff is still inside Git ancestry. Pytest may clear `--basetemp`; never target existing arbitrary data. Native process/crash tests, provider operations and Docker jobs require their own finite authority; skips and historical grants are not permission or passes. Documentation edits do not justify replaying spent handoffs.

Python files stay within400 code-bearing lines; docstrings, comment-only/blank lines and multiline literal spans are excluded by the shared AST/token counter. Ruff's100-character line limit is separate. Domain is stdlib-only; application owns contracts, infrastructure/integrations own I/O, interfaces render and bootstrap composes. [Architecture](tests/architecture/README.md).

`.env` and other secret-bearing files need explicit approval. Ordinary Jeff does not load dotenv; isolated Desktop Proof can read only `OPENAI_API_KEY` on an authorized fallback, as documented in the [proof setup](scripts/README.md#m07-isolated-desktop-proof-operator-only). No project distribution/license route is inferred. [Agent guidance](AGENTS.md), where present, preserves separate approval gates for publication, dependencies, infrastructure and milestone transitions.

## Disposable examples

The existing generator creates independent ignored repositories with deterministic baselines, preserving recognized existing work and refusing unrelated targets:

```bash
.venv/bin/python scripts/create_demo_projects.py
```

It never starts Jeff/services or resets work. Its deliberate 1-pass/1-fail pytest fixture can be used with M04’s declared Docker profile; the Compose fixture does not imply M05 runtime delivery. [Examples](examples/README.md), [generator contract](scripts/README.md).
