<!--
Avoid using this README file for information that is maintained or published elsewhere, e.g.:

* charmcraft.yaml > published on Charmhub
* documentation > published on (or linked to from) Charmhub
* detailed contribution guide > documentation or CONTRIBUTING.md

Use links instead.
-->

# arize-phoenix-k8s

Charmhub package name: arize-phoenix-k8s
More information: https://charmhub.io/arize-phoenix-k8s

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

## Build, test and deploy (quick start)

The [`Makefile`](./Makefile) wraps the common developer commands; run
`make help` for the full list. See [Contributing](CONTRIBUTING.md) for
step-by-step environment setup (LXD for building, and Juju + MicroK8s for local
deployment).

```shell
make install-build-deps  # charmcraft, rockcraft, skopeo, uv, tox
make build               # build the charm and the rock
make checks              # format + lint + static + unit tests
make integration         # integration tests (usually left to CI)

make deploy IMAGE=ghcr.io/your-org/arize-phoenix:22.1.0   # deploy to a registry-backed image
make deploy-local        # build, import the rock into MicroK8s registry, and deploy
```

The sections below show the underlying commands and the full configuration
reference.

## Continuous integration / release

The repository reuses Canonical's `operator-workflows` reusable workflows:

- `test.yaml` — lint, static analysis and unit tests on every pull request.
- `integration_test.yaml` — builds the rock and charm, uploads the rock image
  (to GHCR for pull requests from this repository, or as an action artifact for
  fork pull requests), deploys to Canonical Kubernetes, and runs the integration
  tests (which relate the charm to `postgresql-k8s`).
- `publish_charm.yaml` — on push to `main`, publishes the charm plus the
  `phoenix-image` OCI resource to Charmhub, reusing the artifacts from the
  matching integration run (located by git tree id). Requires a `CHARMHUB_TOKEN`
  secret.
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
juju deploy ./arize-phoenix-k8s.charm \
  --resource phoenix-image=ghcr.io/your-org/arize-phoenix:22.1.0
```

## Single sign-on with Google (OAuth2)

Phoenix can authenticate users through an OpenID Connect identity provider, so
Canonical users can log in with their Google accounts instead of local Phoenix
credentials. The charm consumes the `oauth` relation — the same interface the
[Charmed Superset operator](https://charmhub.io/superset-k8s) uses — and is
typically related to
[`oauth-external-idp-integrator`](https://charmhub.io/oauth-external-idp-integrator).

Prerequisites:

- Phoenix is served over HTTPS on a stable hostname (for example behind
  ingress), set as the `phoenix-public-url` config option. This is required, not
  advisory: the charm derives the OAuth2 callback URI, the CSRF trusted origin
  and the workload's `PHOENIX_ROOT_URL` from it, and blocks with `OAuth requires
  an HTTPS public URL` if an `oauth` relation is active without one.
- An OIDC provider (Google Workspace) on which you have registered a client
  application using the authorization code flow, with the redirect URI
  `https://<YOUR_HOSTNAME>/oauth2/sso/tokens`.

Enable single sign-on:

```shell
juju config arize-phoenix-k8s phoenix-public-url=https://your-hostname.example.com
# Write the integrator config to a file so the client secret is not exposed
# in your shell history. Set the issuer/endpoints to Google's, and note the
# client ID and secret from the client registered above.
juju deploy oauth-external-idp-integrator --channel latest/edge --config idp-config.yaml
juju integrate arize-phoenix-k8s:oauth oauth-external-idp-integrator:oauth
```

Once the provider publishes the client credentials, the charm enables Phoenix
authentication (`PHOENIX_ENABLE_AUTH`) and configures the OAuth2 identity
provider, and the workload restarts to pick it up.

By default, new users who sign in through the identity provider are granted
Phoenix's least-privileged **`VIEWER`** role (read-only), and sign-up is disabled
(`oauth2-allow-signup=false`) so only users the operator has provisioned can log
in. Restrict who can authenticate to your organization at the identity provider
(for example the hosted-domain of your Google Workspace) and, optionally, use the
`oauth2-allowed-groups` config to allow only members of specific groups.

The charm also replaces Phoenix's built-in default admin password: it generates a
strong, secret-backed `PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD` and applies it on
startup, so the `admin@localhost` account never keeps the upstream `admin`
password even when local password login remains available.

Configuration options controlling sign-in:

| Option | Effect |
| --- | --- |
| `phoenix-public-url` | External HTTPS origin, used for the callback URI and CSRF trusted origin. |
| `phoenix-secret` | JWT/API-key signing secret, referenced by **Juju-secret ID** (a secret-typed option, so the key itself is never shown in `juju config`). If unset, the charm generates one and keeps it in its own Juju secret. Rotating it invalidates all tokens and API keys. |
| `oauth2-idp-display-name` | Name shown on the Phoenix login page. |
| `oauth2-allow-signup` | Whether new users may self-register on first login (default `false`). |
| `oauth2-auto-login` | Skip the Phoenix login screen and go straight to the provider (default `true`). |
| `oauth2-allowed-groups` | Comma-separated identity-provider groups allowed to sign in (enables group-based access control). |
| `oauth2-role-attribute-path` / `oauth2-role-mapping` | Optional JMESPath/mapping to assign Phoenix `ADMIN`/`MEMBER`/`VIEWER` roles automatically. |

> **Note on data isolation.** Phoenix scopes access by **role**, not by user:
> every authenticated user can view all projects, traces and datasets. The charm
> applies least-privilege (new users default to `VIEWER`) and restricts who can
> log in, but it does not — and Phoenix does not natively — restrict a user to
> *only* the traces they emitted. Tenants that need hard data separation must run
> separate Phoenix instances.

To disable single sign-on, remove the relation:

```shell
juju remove-relation arize-phoenix-k8s:oauth oauth-external-idp-integrator:oauth
```

The charm drops the provider settings and restarts Phoenix with local
authentication. Accounts created through SSO remain in the database.

## Other resources

- [Arize Phoenix upstream](https://github.com/Arize-ai/phoenix)
- [Arize Phoenix self-hosting docs](https://arize.com/docs/phoenix/self-hosting)
- [Contributing](CONTRIBUTING.md) <!-- or link to other contribution documentation -->
- See the [Juju documentation](https://documentation.ubuntu.com/juju/3.6/howto/manage-charms/) for more information about developing and improving charms.
