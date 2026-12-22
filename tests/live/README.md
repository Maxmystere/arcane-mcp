# Live tests

They drive the real server against a real Arcane (v3.4.2 at the time of writing), on its local Docker
host and, when one is connected, through a remote agent. They create, change, remove and **prune**, so
use a server you can lose.

Every Docker host involved must carry this engine label, or the run stops before the first test:

```json
{ "labels": ["arcane-mcp.live-test=1"] }
```

(`/etc/docker/daemon.json`, then restart Docker.)

```bash
ARCANE_LIVE_URL=http://127.0.0.1:3552 ARCANE_LIVE_API_KEY=arc_... uv run pytest tests/live
```

`-k local` or `-k remote` runs one host. Without the two variables the tests are skipped. A static key
for a test server is Arcane's `ARCANE_ADMIN_STATIC_API_KEY`; it must start with `arc_`.
