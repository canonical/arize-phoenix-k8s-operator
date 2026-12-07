# Phoenix rock

This directory builds the OCI image for the Arize Phoenix workload using
Rockcraft's `fastapi-framework` extension.

## Approach: install the published wheel

Unlike typical framework rocks, this rock does **not** build the application
from its source repository. The upstream [`Arize-ai/phoenix`](https://github.com/Arize-ai/phoenix)
project publishes the `arize-phoenix` wheel to PyPI, and that wheel already
contains the compiled web UI (`src/phoenix/server/static` and
`templates/index.html`). The rock is therefore a minimal uv project
(`pyproject.toml` + `uv.lock`) whose only dependency is
`arize-phoenix[container,pg]==22.1.0`; `uv sync` installs the wheel directly.

This avoids cloning the upstream monorepo and compiling the pnpm/relay/vite
frontend inside the rock build, which is heavy and resource-hungry.

## What the rock does

- Installs `arize-phoenix[container,pg]==22.1.0` from PyPI via the uv plugin
  (the `container` and `pg` extras match the upstream production image).
- Runs `python3 -m phoenix.server.main serve` as the Pebble service (overrides
  the extension's default uvicorn command, since Phoenix is a console-style
  CLI).
- Relocates Phoenix's mutable state (SQLite DB, WASM sandbox cache) to the
  writable `/app-data` directory owned by the `_daemon_` runtime user.

## Build

```shell
ROCKCRAFT_ENABLE_EXPERIMENTAL_EXTENSIONS=1 rockcraft pack
```

The experimental extension env var is required for `fastapi-framework` on
paas-charm 2.x (`ubuntu@26.04`).

## Push

```shell
/snap/rockcraft/current/bin/skopeo \
  --insecure-policy \
  copy \
  oci-archive:phoenix_22.1.0_arm64.rock \
  docker://ghcr.io/your-org/arize-phoenix:22.1.0
```

`--insecure-policy` is only needed when the host has no containers policy file.
