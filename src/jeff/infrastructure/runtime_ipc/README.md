# Authenticated native IPC

`connection.py`, `requests.py`, `project_client.py` and `activity.py` own bounded client exchanges/streams; server modules authenticate native peers, validate envelopes and bind operations to the current instance and registered project before dispatch.

Wire14 has no older-wire or local-execution fallback. Request identity, admission, committed result and delivered reply are distinct; lost ACKs never grant replay or restore consumed approval. Activity cursors represent delivery positions, not completed client processing.

M05 adds scoped service and terminal exchanges. `pty_session.py` keeps review, start, and attach distinct and binds each terminal operation to the current daemon instance, job, and session. `ready` requires the original worker to observe the fixture; the terminal exchange cannot start a second job or restore a historical capture. Pending job notifications and activity cursor replay are separate from processing ACKs.

M08 extends the project `ask` envelope with an optional job UUID and adds a
transient typed summary result. When unset, the field is absent from the wire;
existing deterministic asks and fresh execution keep their wire shapes.
A summary reply must match the requested job and any supplied project assertions.
Use matching client and daemon builds for the new route; old daemons cannot
interpret the new field.

Transport does not construct policy/executors or export private controller identities. See [dispatch contracts](../../application/dispatch/README.md), [installed RPC checks](../../../../tests/acceptance/test_installed_project_rpc/README.md) and [activity-stream checks](../../../../tests/acceptance/test_installed_activity_stream/README.md).
