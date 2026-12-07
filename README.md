<!--
Avoid using this README file for information that is maintained or published elsewhere, e.g.:

* charmcraft.yaml > published on Charmhub
* documentation > published on (or linked to from) Charmhub
* detailed contribution guide > documentation or CONTRIBUTING.md

Use links instead.
-->

# arize-phoenix-k8s-operator

Charmhub package name: arize-phoenix-k8s-operator
More information: https://charmhub.io/arize-phoenix-k8s-operator

A Juju charmed operator for [Arize Phoenix](https://github.com/Arize-ai/phoenix),
an open source AI observability platform for LLM application experimentation,
evaluation, and troubleshooting.

## Repository layout

- `rock/` — the Rockcraft project that builds the Phoenix workload OCI image
  from the published `arize-phoenix` wheel (`rock/rockcraft.yaml`).
- `charmcraft.yaml` — the Kubernetes charm. The workload container runs the
  image produced by the rock.
- `.github/workflows/` — CI/CD based on Canonical's
  [`operator-workflows`](https://github.com/canonical/operator-workflows)
  reusable workflows.

## Continuous integration / release

The repository reuses Canonical's `operator-workflows` reusable workflows:

- `test.yaml` — lint, static analysis and unit tests on every pull request.
- `integration_test.yaml` — builds the rock and charm, uploads the rock image
  (to GHCR for pull requests from this repository, or as an action artifact for
  fork pull requests), deploys to Canonical Kubernetes, and runs the integration
  tests (which relate the charm to `postgresql-k8s`).
- `publish_charm.yaml` — after a successful `Integration tests` run on `main`,
  publishes the charm plus the `phoenix-image` OCI resource built by that run to
  Charmhub. Requires a `CHARMHUB_TOKEN` secret.
- `promote_charm.yaml` — promote the charm between channels.
- `auto_update_charm_libs.yaml` — keep Charmhub charm libraries up to date.

The charm's `phoenix-image` resource intentionally declares no
`upstream-source`: the publish workflow builds the rock, pushes it to GHCR and
uploads it as the charm's OCI resource, so the released charm runs the image
this repository publishes.

## Build the rock

The rock installs the published `arize-phoenix[container,pg]==22.1.0` wheel
from PyPI using Rockcraft's `fastapi-framework` extension. The published wheel
already contains the compiled web UI, so no upstream source clone or frontend
build is required.

```shell
cd rock
ROCKCRAFT_ENABLE_EXPERIMENTAL_EXTENSIONS=1 rockcraft pack
```

The resulting OCI archive can be pushed to your registry, for example with the
`skopeo` binary shipped with Rockcraft (use `--insecure-policy` when the host
has no containers policy file):

```shell
/snap/rockcraft/current/bin/skopeo \
  --insecure-policy copy \
  oci-archive:phoenix_22.1.0_arm64.rock \
  docker://ghcr.io/your-org/arize-phoenix:22.1.0
```

Then point the charm's `phoenix-image` resource at that image (see
`charmcraft.yaml`).

## Build the charm

Build the charm in this git repository using:

```shell
charmcraft pack
```

## Deploy

```shell
juju deploy ./arize-phoenix-k8s-operator.charm \
  --resource phoenix-image=ghcr.io/your-org/arize-phoenix:22.1.0
```

## Other resources

- [Arize Phoenix upstream](https://github.com/Arize-ai/phoenix)
- [Arize Phoenix self-hosting docs](https://arize.com/docs/phoenix/self-hosting)
- [Contributing](CONTRIBUTING.md) <!-- or link to other contribution documentation -->
- See the [Juju documentation](https://documentation.ubuntu.com/juju/3.6/howto/manage-charms/) for more information about developing and improving charms.
