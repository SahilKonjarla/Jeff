# Runtime composition

## PostgreSQL startup

PostgreSQL is the runtime default: database `jeff`, role `jeff_app`. A single-link
mode-`0600` `postgresql.json` can explicitly name that database or select an
isolated `jeff_cli_proof_<suffix>` database with a same-named role. The schema
must already exist. Normal startup refuses old SQLite state or sidecars; it
never rewrites them or falls back to SQLite. SQLite remains only for offline
imports and explicitly selected legacy test fixtures.

Psycopg and its binary wheel are pinned in `pyproject.toml` and the development lockfile.
Jeff connects to
`127.0.0.1:55432`; the operator supplies
`JEFF_POSTGRES_PASSWORD` for `jeff start`; the native launcher passes it through a
bounded inherited pipe, not child arguments or environment. Do not put passwords
in the marker, source, or shell history. If startup cannot connect, Jeff does not
open SQLite instead. Desktop Start prompts for the password and passes it to
that same launcher pipe without using the CLI environment variable or saving it.
The console and CLI select the same installation through `JEFF_DATA_DIR` and
`JEFF_RUNTIME_DIR`. Closing the console does not stop Jeff or PostgreSQL.

`jeff_cli_proof_testing` is the shared local PostgreSQL test database, not
normal Jeff state or a target for parallel CI and destructive storage tests.
Reuse it with scoped synthetic projects and keep credentials out of markers and
evidence. Without guarded execution settings, the proof advertises project operations and `execution.inspect.v1`: historical job and pytest results,
retained logs, and watch inbox registration/read/ACK.

A valid installation-private `settings.yaml` with a settings4 guarded development
backend connects this writer to the existing guarded controller and advertises
`execution.v1` and cancellation. An absent or unavailable guarded backend does not
enable guarded Docker launches. The fixed native PTY has its own opt-in below. The isolated native CLI proof covered prelaunch cancellation
and one real pytest job through live logs, report persistence and notification
ACK. Automatic retention runs on the existing PostgreSQL writer; it defers on
suspect wall/monotonic clocks and does not retry an uncertain write.

### M08 local pytest summaries

For an isolated PostgreSQL installation already using settings4, an installation
owner can add `local_reasoning: {port: 11435}` to its private `settings.yaml`
before explicit startup. This opt-in is cold, does not edit settings, and is not
available in legacy settings1–3 or the legacy SQLite path. The port must be a
non-default loopback port. Supply an independently managed, dedicated Ollama
0.40.19 listener with cloud features disabled, off-host access blocked, and the
pinned Granite 4.1 3B Q4 model staged. A loopback address does not prove a service
has no egress. Jeff does not create or contact the listener at startup, install
models, or manage its lifecycle. The configuration assumes the operator controls
the listener and its catalog; it does not trust arbitrary local HTTP servers.

Ask `jeff ask "summarize these test failures" --job <job-id> --json` from the
registered fixture project. The application uses the existing PostgreSQL
`tests.results` readback, not a second query path or job authority. CLI and daemon
should match installations when using the new optional request field. Installed
end-to-end evidence is pending; these are prerequisites, not a setup command.

### M05 service lifecycle composition

The optional settings4 `service_lifecycle` declaration selects one synthetic `sandbox-project/api` start manifest, pinned Docker executable, private Docker configuration and a separate mode-`0700` Docker HOME parent, and the reviewed non-secret fixture source. Bootstrap checks the binary identity and fixture configuration digest before composing the worker. This does not enable guarded command jobs, contact Docker at startup, or install the PostgreSQL service journal. Service proposals require the explicit two-table journal migration.

From the registered fixture, use `jeff docker service propose-start api --json`, review the returned manifest and digest, then use `jeff docker service approve <approval-id> --digest <digest>` and `jeff docker service apply <approval-id> --digest <digest>`. Use `propose-stop <start-job-id>` to review a separate stop tied to the original identities. Stop leaves the exact container and network in place. `propose-restart <start-job-id>` reviews an in-place restart of a still-running container; successful apply records the same running resources before creating a new daemon-local relay. It cannot resume an explicitly stopped service. An unknown apply result is not permission to retry.

`propose-remove <start-job-id>` requires a confirmed stop and a separate approval. It requires the v2, v3, or v4 service-attempt phase constraint. The explicit `SERVICE_REMOVAL_DDL` migration advances a v1 service journal to v2 (never at startup). Removal targets only the exact stopped container and its dedicated empty network. `container_removed` means container absence is confirmed but network removal is not; it exits nonzero and is not permission to retry.

`propose-pull api` additionally requires `pull_registry_digest` in `service_lifecycle` and the v3 or v4 journal constraint. Existing v1 journals need `SERVICE_REMOVAL_DDL` followed by `SERVICE_PULL_DDL`, applied explicitly. Pull uses only the configured Python repository, registry digest, and platform. The `acquired` result confirms the pinned local image ID; neither pull approval nor `acquired` authorizes start.

`jeff docker service propose-build api [--no-cache]` is available only with an explicit `build_vm_artifacts` directory in `service_lifecycle` and a v4 service journal. A fresh service journal is provisioned at v4; an existing v3 journal needs the separately applied `SERVICE_BUILD_DDL` in `postgres_service_lifecycle.py`. Startup never migrates it. The live build used a freshly provisioned disposable v4 journal, not an in-place v3→v4 upgrade. The worker pins the qualified ARM64 `vfkit`, kernel, initramfs, and BuildKit executables. It builds in a fresh VM with no NIC, socket forwarding, or host shares; the base comes from the exact cached image. `built` records the verified untagged OCI image and manifest IDs and retains the archive in the private service HOME. This never imports, tags, or starts the image. Do not replay an unconfirmed build.

`jeff project up` proposes the pinned fixture start. Review the manifest, then use `jeff project approve <approval-id> --digest <digest>` and `jeff project apply <approval-id> --digest <digest>`. Apply checks the daemon's own health relay after a confirmed start; an unconfirmed readiness result exits nonzero and leaves the service running. `jeff project down <start-job-id>` proposes stop. Once stop is confirmed, use `jeff project down <start-job-id> --remove` to propose removal under a separate approval. The workflow never implies a pull, build, or cleanup retry.

Each daemon startup allocates a fresh, empty Docker HOME under that parent. Old caches are left untouched; startup refuses allocation once the parent contains 32 entries. Keep the parent dedicated to this service.

Health relays are daemon-local. Shutdown closes their listeners and waits for active probes; it does not stop service containers. No relay address is restored from storage.

### M05 native terminal fixture

The optional settings4 `native_pty` declaration pins a signed ARM64 fixture app,
its binary and Info.plist hashes and code directory hash, and a private working
directory outside the project. The fixture source is `native_pty_fixture.c` in
`jeff.infrastructure.runtime_execution`; a signed distributable bundle is not
included. The verifier requires App Sandbox and no additional entitlements.

Use `terminal-review INSTANCE OPERATION.json` to propose and separately approve
an exact `native_pty_fixture_v1` manifest. Its launch context includes the working
directory and the complete fixed `HOME`, `PATH`, and `LC_ALL` environment. Use
`terminal-start INSTANCE REQUEST.json` with the approved digest, then
`terminal-attach INSTANCE JOB SESSION` in a local terminal. Only `hello`, `size`,
and `quit` are supported. Ctrl-C stops only the captured native child. There is no
shell, arbitrary argv, PID adoption, or unsandboxed fallback. Older proof records
without launch context are readable but cannot launch.

### Startup and backup

Run PostgreSQL independently of Jeff. From a zsh terminal, read the password
without echoing it or putting it in shell history:

```zsh
read -rs 'JEFF_POSTGRES_PASSWORD?PostgreSQL password: '; printf '\n'
JEFF_POSTGRES_PASSWORD="$JEFF_POSTGRES_PASSWORD" jeff start --json
unset JEFF_POSTGRES_PASSWORD
```

Use `jeff stop` to stop the native daemon. A Docker volume is not a backup. When
explicitly taking a backup, use PostgreSQL’s `pg_dump`, not a copy of live files
from the volume. For example, choose a new file outside the repository in a
private directory and write a custom-format dump:

```bash
(umask 077; set -C; docker exec --user postgres jeff-postgres \
  pg_dump --format=custom --dbname=jeff > "$JEFF_BACKUP_FILE")
```

Keep dumps private; they can contain project history and retained output. Check
that `pg_dump` succeeded, then rehearse `pg_restore --exit-on-error
--single-transaction --no-owner --role=jeff_app` into a **new database** with the
role provisioned. Compare the restored project and job facts before adopting the
database. Never restore over the running `jeff` database. This doc is not evidence
of a completed restore for any particular backup.

`clients.py` supplies lazy client/control factories; `child.py` and `serving.py` establish authenticated daemon ownership/storage/handlers; `execution.py` assembles optional execution ports. Entry points alone select concrete adapters; help/syntax performs no runtime discovery or connection.

Guarded launches require explicit private settings4 development profiles, matching pinned CLI/config/fresh managed HOMEs and installation-owned guard verification. Default settings2 has no backend; settings3 remains readable but cannot authorize a new guarded launch. Current M04 uses wire14/DB12; use matching client and daemon builds. Bootstrap injects pytest report capture, live log tail attachment and the watch store into the existing execution coordinator. No image acquisition or job launch occurs during startup.

Initialization uses existing bounded workers and actual readiness/drain, without Docker queries, pulls or jobs at startup. Expected backend faults disable only optional execution; owner/storage faults remain fatal. No new executor, host fallback or automatic resource adoption.

See [composition ownership](../README.md), [fresh coordinator](../../application/execution_coordinator/README.md) and [bootstrap/guard checks](../../../../tests/integration/test_execution_composition/README.md).
