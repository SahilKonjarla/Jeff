# Development scripts

**Scope:** These development and proof helpers are not part of the installed Jeff runtime; production imports of `scripts`/`tests` are rejected by architecture checks.

## M07 built-in microphone check (operator only)

Select the MacBook’s built-in microphone in macOS Sound → Input. For the dedicated probe,
run `.venv/bin/python -m scripts.build_m07_mic_check` from the source root, then open the
printed `.app` path with `/usr/bin/open` or Finder. The builder signs and verifies the bundle
locally without launching it. The bundle uses the checkout's Python framework and sources;
it is not portable and not a production Jeff installer.

If permission is `not_determined`, click **Request microphone access**. Only allow access
if macOS names **Jeff M07 Mic Check**. Cancel if it names Terminal, Python, or another host.
Granting access does not arm capture. If denied, the probe does not prompt again. A grant
can be revoked separately in System Settings → Privacy & Security → Microphone.

The plain `.venv/bin/python -m scripts.m07_mic_check` entry point does not request access.
Don't grant Terminal broad microphone access as a workaround. Check that the displayed name
is the built-in microphone before clicking **Arm one microphone check**. The utility pins
that input for this run and does not switch to another device.

Keep the probe window in front. To test speech detection rather than the original level gate,
select **Use local Silero speech detector (16, 24, or 48 kHz)** before arming. This optional proof
reuses the retained local runtime and verifies the detector asset; it never installs or pulls
anything. It refuses unsupported input formats or an unavailable detector. The probe throws
away buffered PCM on teardown. The ordinary desktop continues to use its level gate.

With **Control+Shift+Space**:

1. Hold briefly, speak, and wait for **Owned Audio Queue readback: running**. Release and check
   for **released … owned queue disposed; capture OFF**.
2. Hold quietly for five seconds and keep holding briefly. Look for **no_speech** near five seconds,
   and confirm there is no second start while still held. Release and freshly press to confirm rearm.
3. During a noisy hold, note whether **Activity gate triggered** appears; the level check can mistake
   noise for speech. With Silero selected, note whether **Silero detected speech** appears
   instead; a person speaking nearby can still trigger it. In a separate hold, speak and
   keep holding through 30 seconds. Look for
   **hold_limit … capture OFF**, with no restart before release.
4. Use a separate session for stop while held. Before arming, select **Stop two seconds
   after capture is confirmed running**. Hold the chord through **Timed stop passed** and
   **Check ended**, then release. The probe should report confirmed queue disposal and
   shortcut removal. Releasing early is not a pass. This avoids clicking while holding the
   chord. Closing the window or switching apps also ends the check, but a Finder-launched
   app has no terminal transcript; don't count an unobserved close result as verified.

The single session ends at its two-minute deadline on the event loop; its clock-gap check disarms on
resume rather than handling a late press. It is not a hard-real-time watchdog. Running readback and
synchronous disposal describe Jeff's owned queue, not other apps' microphone use. Treat any
unconfirmed disposal or shortcut removal as a failed check. Report only the diagnostic lines and
observations; the probe writes no audio, performs no transcription, and starts no Jeff daemon,
database, Docker job, or provider call.

For a separately approved permission diagnosis, a freshly rebuilt Mic Check bundle supports
`open -g -n --stdout /absolute/private/status.log "…/Jeff M07 Mic Check.app" --args --permission-status`.
This fresh process reports only its own microphone authorization, with no Qt window, input-device
query, or permission prompt. The running probe reports changes in its own permission readback.
A successful system reset is not evidence that a running probe detected the change. Compare the
reports only within an explicitly approved live test; never reset other grants.

## Local Jeff desktop app (development install)

In the checkout's existing `.venv`, run
`.venv/bin/python -m scripts.build_m07_mic_check --jeff-desktop` to build and verify
`.agent-work/temporary/Jeff.app`. The build never launches the app. It will not replace an
existing bundle; quit and move the existing bundle aside before building a replacement.
Rebuild when the native launcher or permission description changes; macOS may ask for
permission again. Run `.venv/bin/jeff desktop` to pass the CLI's selected installation
paths to the app.
This local ad-hoc signed app is not a distributable installer. It uses a microphone permission
identity distinct from Desktop Proof and does not arm the microphone at launch.

## M07 isolated desktop proof (operator only)

With the existing M06 proof daemon already running against `jeff_cli_proof_testing`, build
with `.venv/bin/python -m scripts.build_m07_mic_check --desktop`. Launch the printed app
path from the same proof shell, passing the existing absolute, canonical installation paths:

```bash
/usr/bin/open "/absolute/path/to/Jeff Desktop Proof.app" --args \
  "$JEFF_DATA_DIR" "$JEFF_RUNTIME_DIR"
```

The app refuses missing paths or a data directory without the shared proof database marker.
It uses the actual desktop console without daemon Start or a general execution client. Select
`examples/sandbox-project`. If needed, open **Settings → Voice → Microphone diagnostics**
and request microphone access. Allow it only when the requester is **Jeff Desktop Proof**;
this grant is distinct from **Jeff M07 Mic Check**. Click
**Arm hold to talk** separately, then try a short hold/release and check that hiding and reopening the
console leaves capture disarmed. The ordinary desktop still never requests permission.

For the Phase 2 speech proof, rebuild this local bundle and append `--local-speech` after
both path arguments. Have the exact `lfm3-audio:2b-mlx-bf16` model installed and Ollama
running locally. Use a trusted local Ollama instance and disconnect off-host networking
for the offline walkthrough. With the console armed, ask **“What branch am I on?”** and
release. By default the proof sends the released utterance to Ollama on loopback. If
**Preview recognition locally while holding** is enabled, it may also send up to three
bounded, cumulative WAV previews to that local service. These previews are not a
continuous server-side audio stream and never reach the dispatcher or a cloud provider.
The proof streams bounded PCM for the verified branch reply as it arrives. In **Settings →
Voice**, choose an installed Ollama voice or turn off **Play an activation tone**. The tone
finishes before capture starts, and releasing during the cue leaves the mic off.
**No playback** under **Settings → Voice** still
shows Jeff’s answer in the console. It does not display the transcript. **Disarm** reports cancellation when it stops
pending speech or playback; **Stop speaking** cancels synthesis or output without disarming
or clearing the answer. A fresh hold can also interrupt playback. **“Run the tests”**
shows the interpreted request, selected project, and pytest profile in memory. If guarded
execution is ready for the synthetic fixture, **Request proposal** asks the same daemon for
one proposal, then **Jobs** shows the returned exact Docker manifest. With separate
operator approval for one fixture run, use **Review proposal** to approve or deny the exact
digest. Approval does not start a job: click **Start approved run** and confirm separately.
Once the job completes, hold again and ask **“Which ones failed?”** to hear the saved counts
and bounded test names for that selected job. The Console labels the transcription source.
**Show timings** expands the available transcription and lookup timings. The probe does
not write them to disk.
Voice never approves or starts anything, and
Jeff does not read tracebacks or report excerpts aloud. The app does not pull models or
retry in the cloud. **Allow OpenAI transcription fallback** in **Settings → Voice** is
off by default, limited to the synthetic project, and used only after an eligible local STT failure. Keep it off unless
you explicitly want OpenAI to receive the whole released clip, including background speech.
Speech local-only and offline modes block it. Ollama remains the default for playback.
A newly built Desktop Proof bundle also offers a separate, default-off **Allow OpenAI playback
fallback (AI-generated)** setting. It can send only reply text for the synthetic fixture through
`gpt-realtime-2.1-mini` over the macOS TLS WebSocket transport. It will not switch after
local audio has started; spoken alerts stay local. Realtime's published default
abuse-monitoring retention is 30 days.

The live native check reused the same key and returned 1.95 seconds of audio (first PCM
at 3.23 seconds); the provider transcript matched the fixed test sentence. The operator
also confirmed in-app fallback and **Stop speaking**. To reproduce that check, replace
`--local-speech` with `--synthetic-playback-check`. In the sandbox, enable playback
fallback in Standard mode and ask the branch question. Transcription stays local; one
eligible fallback can send only the fixed test reply. Quit and relaunch without the flag
to resume normal proof behavior. The separate standalone diagnostic saved a synthetic
WAV for verification; ordinary proof playback does not use that diagnostic.

The operator also confirmed a visible and audible reply with off-host links disconnected
and Speech routing set to Offline. A before/after scan of 930 files in the isolated proof
and Ollama locations found no new or removed files and no changes in proof storage. Only
Ollama's active server log changed; its new line contained no test-phrase or payload
marker. The log did not independently identify the speech requests. This check does not
cover temporary files removed between snapshots, memory or swap, OS-wide telemetry,
other Ollama configurations, or provider retention.

For this proof only, put a single `OPENAI_API_KEY` assignment in the checkout’s `.env.local`
(or `.env` if the local file lacks that key). The file must be owned by you and not readable
by other users (`chmod 600 .env.local` for the preferred file). Do not put the key in Git or
chat. The proof reads it only when an authorized fallback needs it; no environment variables,
other keys, or `.env.prod` are loaded. The operator confirmed one live OpenAI fallback
returned a branch answer. The UI polish did not rerun this cloud check.

**Speak completion alerts while disarmed** under **Settings → Voice** is off by default. It reads already-watched jobs
from the existing inbox; use `jeff watch job <job-id>` on the same proof installation if
a watch is needed. Only new notices are eligible. Quiet mode, No playback, arming, an active
modal, or a scope change suppresses speech, with no backlog. Spoken delivery neither
acknowledges the inbox nor opens the mic. The operator verified this in Desktop Proof
by watching an already-finished fixture job and checking that its notification remained
pending after the alert, with the microphone off. No new job was needed.

## M04 pytest runner image

`pytest_job_runner.py` is copied into the declared Linux image at
`/opt/jeff/pytest_job_runner.py`, not installed into the native Jeff wheel.
The accepted ARM64 image used `python:3.12.10-slim` resolved to
`sha256:fd95fa221297a88e1cf49c55ec1828edd7c5a428187e67b5d1805692d11588db`,
with pytest 9.1.1, iniconfig 2.3.1, packaging 26.3, pluggy 1.7.0 and Pygments
2.21.0 installed during image preparation. The image sets `TMPDIR=/scratch` so
pytest capture can use M03’s writable scratch mount. The fixture itself needs
no additional packages.

Declare the built image by its actual immutable image ID in the guarded profile;
rebuilding can produce a different ID. Image preparation is separate from job
approval: Jeff won’t pull, install dependencies or fall back to the host at run
time. See the [pytest CLI workflow](../README.md#pytest-jobs-m04).

## Hosted CI guard build prerequisites

`scripts/ci_guard_toolchain.py` provisions build tools only on the declared hosted macOS ARM64 runner. It checks out immutable Homebrew/core commit `2c03794c90e4b4506ac0381072064840e5b2ccf6`, validates that commit and both tool formula SHA256s, and temporarily activates that core snapshot for tool/dependency resolution. Any original core tap is preserved and restored even on ordinary setup failure; no arbitrary formula-path allowance is enabled. Homebrew API lookup and automatic updates are disabled in child commands, so a moving or cached catalog cannot select a different LLVM release. LLVM/LLD23.1.6 revision0 and pinned `arm64_sequoia` bottle metadata/downloaded bytes are still checked before pour; existing installations are repoured. This source checkout and normal dependency setup occur only on the temporary hosted runner, not in the Jeff checkout or local Homebrew installation.

The setup step writes a fresh mode0600 schema2 manifest binding the immutable core commit and explicitly supplies `JEFF_GUARD_TEST_TOOLCHAIN` to the build tests. The manifest declares post-pour tool identities (Homebrew relocation can change bytes); tests hash those binaries before/after use. Provenance relies on the pinned bottle/manager setup, not independent signed attestation. Without an explicit manifest, only the original reference-Mac linker/compiler byte pins are accepted; missing/invalid explicit configuration fails, never silently falls back or skips.

LLD is a multicall driver: retain the `ld.lld` invocation alias even while hashing its resolved target. The tests compile Linux objects, link private non-executable candidates and inspect metadata/negative mutations; they never execute Linux helper code. Production guard resources/filter pins remain unchanged. Only an explicitly reviewed core/formula/bottle pin update can change the selected distribution; the mutable upstream default branch is never checked out. The script's hosted gate is an operational safeguard, not a security boundary against a caller forging environment values.

## Hosted CI historical compatibility fixtures

`scripts/ci_compatibility_fixtures.py` builds three noneditable historical installations only on the hosted macOS ARM64 runner, under a fresh private directory in `RUNNER_TEMP`. Source commits are v3 `8f1129023631aa8a0ac4041c70bfba2d33ef0297` (wire3/DB2), B `930d8a1419a502fc87841ff3f1bb33292628c229` and C `fd3a53aa985845d806653ed3599e98212c35df90` (both wire5/DB3). These are **new source-pinned rebuilds, not recovered original wheels or substitutes for historical acceptance evidence**.

The setup uses recorded hash-pinned setuptools/wheel/packaging build inputs and the current dependency-lock version constraints. It checks each checkout commit, compares all packaged Python modules with source, hashes the new wheel before/after installation, and verifies installed module hashes plus wire/DB identities from its isolated interpreter. A fresh `manifest.json` records the new identities; only after all three pass does the script publish `JEFF_TEST_V3_PYTHON`, `JEFF_TEST_B_PYTHON`, and `JEFF_TEST_C_PYTHON` through `GITHUB_ENV`. Failure never substitutes the current interpreter or skips a test. Setup imports package constants but starts no daemon, workload, or database migration. The existing ten-minute job limit and test selection remain unchanged. No local historical installation is needed for the mocked setup unit tests. Other pre-existing optional historical-fixture skips are unchanged, not newly established compatibility evidence.

## Current guard delivery boundary

M03 now packages two pinned JFG2 guard binaries under `src/jeff/infrastructure/runtime_execution/`, verified by the installation-owned adapter. No package compile/download/compiler-discovery hook exists. Current executable protocol is JFG2; JFG1 drafts below are historical and never gain authority. Builds, replacement binaries and runtime probes still need separately approved provenance/finite scope. See [current controller/artifact contract](../src/jeff/infrastructure/runtime_execution/README.md).

## Standalone Linux guard — build/artifact convention only

The following compile/link narrative is historical; its future-tense integration statements describe that checkpoint, not the current packaged JFG2 path.

M03's approved direction uses an independently pinned standalone Linux helper rather than assuming every job image contains Python or another trusted interpreter. The initial [application source contract](../src/jeff/application/README.md#standalone-guard--source-contract-only) now has a subsequent C-source/compile-only implementation in `src/jeff/infrastructure/runtime_execution/{guard_linux.c,guard_core.h,guard_abi.h}`. Existing local Clang compiles native Linux ARM64/AMD64 objects in fresh private test arenas using `-c -std=c11 -O2 -ffreestanding -nostdinc -fno-builtin -fno-stack-protector -fno-pic -fno-pie -fno-asynchronous-unwind-tables -Wall -Wextra -Werror`. These are **ET_REL objects, not executable or deployable guard artifacts**. That compile-only slice added no Linux build script/toolchain/linker, linked helper binary, package-data artifact or automatic setup/build hook; the subsequent separately approved tool/link checkpoint is recorded below.

`tests/unit/test_guard_object_build.py` performs the approved compile-only checks for both explicit targets (`aarch64-linux-gnu`, `x86_64-linux-gnu`) with `/usr/bin/clang` and no dependency download. It inspects object/ABI and emitted-filter data without running the helper or installing a filter. The control-FD gate adds one constant-expression C probe compilation per ABI, for4 compiler invocations in the final148-case selection; probes use startup's actual mode predicate and are not linked/executed. Compilation is not Linux/runtime conformance. At that earlier compile-only checkpoint the ELF linker was not found on PATH and no toolchain was installed. The later approved link-only checkpoint below supersedes that tooling status.

For a separately approved future link/build/distribution slice:

- Target names are `jeff-job-guard-linux-arm64` and `jeff-job-guard-linux-amd64`, selected explicitly by the reviewed platform; no host-macOS executable or architecture fallback.
- Artifact declarations bind exact SHA256, positive byte size (at most16MiB), platform, JFG1 protocol and workload-filter policy SHA256. These are declarations, not evidence of reproducibility, Linux/kernel compatibility or isolation.
- The reviewed guest executable location is `/jeff-runtime/jeff-job-guard`; eventual delivery must be immutable/read-only and separate from untrusted project/scratch content. This does not authorize a new mount or change current Docker policy.
- Require explicit compiler/source provenance, per-ABI build/test receipts, artifact hashes and separately reviewed wheel package-data inclusion. Builds/pulls/downloads, dependencies and runtime probes need their own approved finite scope. Existing verified artifacts must not be silently overwritten.
- Package installation must not compile/download a helper, query/start Docker or silently accept an unverified binary. No permissive fallback from an unavailable guard to raw execution may be introduced when guarded activation is later integrated.

## Guard link-only tool preparation checkpoint

User-approved Homebrew installation added LLD23.1.6, LLVM23.1.6 and z3 5.4.1, and upgraded transitive lz4 1.10.0→1.11.1 and xz 5.8.2→5.8.4; zstd 1.5.7_1 was already installed. `HOMEBREW_NO_AUTO_UPDATE=1`, `HOMEBREW_NO_INSTALL_CLEANUP=1` and `HOMEBREW_NO_ANALYTICS=1` were set, with private cache/log/temp locations and bottle-only installation. Required dependency upgrades still occurred; old lz4/xz versions remain present. These are shared `/opt/homebrew` changes, not project Python dependency changes or permission for further installs/uninstalls.

A private `.agent-work` driver invoked `/opt/homebrew/opt/lld/bin/ld.lld` exactly once per pinned object, using `-m aarch64elf`/`-m elf_x86_64`, `--static --no-dynamic-linker --no-undefined --fatal-warnings --entry=_start -z noexecstack -z relro -z now`. Output ELF metadata/hashes were checked without executing candidates, and outputs were set to0600. See the [artifact boundary](../src/jeff/infrastructure/README.md#standalone-guard--link-only-elf-candidates). This is not a published build script, reproducible-build certification, kernel validation or a normal-installation upgrade. No global PATH/profile edit, package-data hook, source build, Docker operation or repository Git action was performed. Further kernel probes require their own explicit scope/capacity.

## Generator interface

From the Jeff source root, with Python 3.12+ and system Git (supports initial-branch/SHA-1 object-format selection):

```bash
.venv/bin/python scripts/create_demo_projects.py
```

The default is anchored to the script's source checkout, not the caller's current directory. It creates two independent Git repositories under [examples](../examples/README.md). For a separate fresh location whose parent already exists:

```bash
.venv/bin/python scripts/create_demo_projects.py --output-dir /absolute/path/to/new-demos
```

Replace the example path deliberately; `..`, symlinks, special paths, unrelated existing targets, and invalid ownership markers are refused. Alternate destinations are not automatically added to a parent repository's ignore rules; choose a separate location or manage those ignores explicitly. `--help` lists the interface without generating anything. Exit 0 prints `Created`/`Preserved` paths; refusal/failure exits 1 with a safe message.

The importable development interface is `generate(output_dir: Path = DEFAULT_OUTPUT) -> tuple[DemoResult, ...]`. Results carry project, path, and created status; `DemoError` contains public-safe diagnostics. `scripts/__init__.py` supports tests only; the installed package still includes only `src/jeff`.

## Creation and preservation contract

1. Preflight both targets before creating either. Existing generated targets require a real local `.git` directory and bounded, no-follow regular `.jeff-demo.json` marker with matching generator/version/project/baseline hash.
2. For absent targets only, exclusively create template files, initialize `main`, stage the explicit baseline file list, and commit using synthetic identity and fixed dates. No remotes or copied project files. System/global Git config, templates, hooks, signing, user attributes, transports, and ambient Git targeting are disabled.
3. Record a private ignored recognition receipt and leave `demo-notes.txt` intentionally untracked. Baseline hashes reproduce for identical templates across locations.
4. Repeated runs perform no Git operations on existing recognized repositories and preserve all files, edits, branches, commits, and Jeff IDs/settings. There is no reset, deletion, repair, upgrade, force, service startup, Docker execution, or automatic Jeff registration.

Git add/commit requires the child's real `.git`; it cannot fall back to the parent repository if initialization is interrupted. Marker recognition is not authentication or integrity verification. Checks reduce unsafe path handling but are not a complete adversarial same-user filesystem-race sandbox. Failures may leave partial directories; they are never automatically removed or adopted on retry. Inspect manually or choose a new output location.

## Fixture contents and restoration

Template strings live in [`_demo_templates.py`](_demo_templates.py) and remain re-exported by `create_demo_projects.py`; no template package/dependency is added. The sandbox contains a loopback-first HTTP service, deterministic pytest mismatch, and narrow-mount Compose service. The second project is minimal. Generated READMEs explain exact behavior and deliberate single-file restoration using the recorded baseline; broad cleanup/reset is not a setup procedure.

Service/test/Compose details belong in [examples](../examples/README.md). No raw credentials or environment files are required. `.gitignore` already excludes both default generated roots, so generation does not modify the parent's ignore rules or index/history.

**Owning milestones:** M01 creates/validates fixtures; M04 extends test orchestration; M05 owns Jeff process/Docker integration. Fixture files alone do not implement later milestones.

## Validation

```bash
.venv/bin/python -m pytest tests/unit/test_demo_safety.py tests/integration/test_demo_generation.py tests/integration/test_demo_http.py tests/acceptance/test_demo_workflow.py -q
.venv/bin/python -m ruff check src tests scripts
.venv/bin/python -m ruff format --check src tests scripts
.venv/bin/python -m mypy src tests scripts
```

Checks cover refusal/preservation, independent/deterministic Git baselines, parent Git immutability, real loopback health/404/collision behavior with owned-process teardown, the **expected** 1-pass/1-fail nested pytest run, YAML structure, and installed Jeff commands against both demos. Local Compose syntax validation passed without pulls/services and with isolated empty Docker configuration. No Docker runtime or fresh-OS acceptance is claimed. Jeff targets macOS only. Clean local wheel/venv and manual CLI checks are recorded separately; no one-command CI runner, Docker validation environment or self-hosted runner is implemented by this generator. Test temp directories must satisfy the [outside-Git boundary](../tests/README.md), not merely an ignore rule. See [root setup](../README.md) and the local progress tracker for actual evidence. Extend only with bounded helpers that do not bypass application policy.
