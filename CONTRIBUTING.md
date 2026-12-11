# Contributing

To make contributions to this charm, you'll need a working
[development setup](https://documentation.ubuntu.com/juju/3.6/howto/manage-your-deployment/#set-up-your-deployment-local-testing-and-development).

Most of the commands you need are wrapped by the [`Makefile`](./Makefile); run
`make help` to see them all.

## Environment for coding

Install the tooling you need to build, test and deploy locally:

```shell
make install-deps     # installs build + deploy dependencies at once
```

`make install-build-deps` and `make install-deploy-deps` install each set on its
own, and `make check-deps` verifies everything is present.

If you run this from a sandboxed terminal (for example the VS Code snap's
integrated terminal), use an external terminal — the snap may mask `$PATH`.

You can create a virtual environment for development with:

```shell
make venv
source .venv/bin/activate
```

## Environment for building

`make install-build-deps` installs `charmcraft`, `rockcraft`, `skopeo` (as the
`rockcraft.skopeo` alias), `uv`, and `tox`. Charmcraft and Rockcraft both build
in LXD, so initialize it once:

```shell
sudo adduser "$USER" lxd
newgrp lxd
lxd init --auto
```

Verify the build environment with:

```shell
make check-build-deps
```

## Building

```shell
make build-charm   # builds the charm with charmcraft
make build-rock    # builds the OCI archive (rock) with rockcraft
make build         # both
```

The rock build sets `ROCKCRAFT_ENABLE_EXPERIMENTAL_EXTENSIONS=1`, which the
`fastapi-framework` extension requires on `ubuntu@26.04` (see `rock/README.md`).

## Testing

This project uses `tox` for its pre-configured environments. The Makefile wraps
the same environments:

```shell
make fmt              # or: tox run -e format
make lint             # or: tox run -e lint
make static           # or: tox run -e static
make unit             # or: tox run -e unit
make integration      # or: tox run -e integration
make test             # static + unit
make checks           # fmt + lint + static + unit
```

For a one-off virtual environment during development:

```shell
tox devenv -e integration
source venv/bin/activate
```

> Integration tests deploy to a real Kubernetes cloud with Juju. It's
> recommended to let CI run them (`.github/workflows/integration_test.yaml`)
> rather than run them locally; see `tests/integration/` for the Jubilant
> scenarios and the options they accept (for example `--keep-models`).

## Deploying locally

Install the deployment tooling:

```shell
make install-deploy-deps
```

This installs Juju and MicroK8s. Then set up the MicroK8s addons and
bootstrap Juju into it:

```shell
# Enable the addons the deployment needs (registry is used by `make import-rock`).
sudo microk8s enable hostpath-storage registry dns

# Add your user to the required group, then re-login or reboot.
sudo usermod -aG snap_microk8s "$USER"

# Juju's strictly-confined snap must be able to create its config directory
# (required when running from a snap-confined terminal such as VS Code).
mkdir -p ~/.local/share/juju

juju bootstrap microk8s
```

Build the artifacts, import the rock into the MicroK8s registry, and deploy:

```shell
make deploy-local
```

`make deploy-local` runs `import-rock` (which builds and pushes the rock to
`localhost:32000`) and then deploys the built charm with the local image. To
deploy an image from another registry instead, use `make deploy` with an
`IMAGE` override:

```shell
make build
make deploy IMAGE=ghcr.io/your-org/arize-phoenix:22.1.0
```

Traces are most useful with a database, so relate PostgreSQL (this is optional —
the charm falls back to SQLite when no database is related):

```shell
juju deploy postgresql-k8s --channel 16/stable --trust --config profile=testing
juju integrate arize-phoenix-k8s postgresql-k8s:database
```

See the [README](./README.md) for single sign-on (OAuth2) and the full
configuration reference.

## Cleanup

```shell
juju remove-application arize-phoenix-k8s --force
make clean            # remove built .charm and .rock files
make clean-dev        # remove caches and tool artifacts
```
