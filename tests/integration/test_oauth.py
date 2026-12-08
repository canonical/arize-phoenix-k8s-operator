# Copyright 2026 Canonical
# See LICENSE file for licensing details.
#
# Integration tests for the charm's single sign-on (Google OAuth2) wiring.
# pytest-jubilant gives this module its own Juju model, so the deployment here
# (charm + oauth-external-idp-integrator) does not overlap with test_charm.py.
#
# Following the Charmed Superset operator's OAuth tests: the charm registers
# itself as an OAuth2/OIDC client with a stub identity provider over the `oauth`
# relation, and the relation is refused until a public (HTTPS) URL exists. The
# precise workload environment mapping is covered in the unit tests; here we
# verify the charm/provreal handshake in a cluster.

import json
import logging
import pathlib

import jubilant
import pytest
import requests

logger = logging.getLogger(__name__)

APP_NAME = "arize-phoenix-k8s-operator"
OAUTH_APP = "oauth-external-idp-integrator"
OAUTH_CHANNEL = "latest/edge"
PHOENIX_PORT = 6006
PUBLIC_URL = "https://phoenix.example.com"
JUJU_WAIT_TIMEOUT = 1200

# Dummy Google-style OIDC endpoints (same shape the Superset tests use). The
# integrator passes them straight through; nothing here performs a real OAuth
# flow, we only exercise the charm's handling of the relation.
OAUTH_STUB_CONFIG = {
    "issuer_url": "https://accounts.google.com",
    "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
    "token_endpoint": "https://oauth2.googleapis.com/token",  # nosec B105
    "introspection_endpoint": "https://oauth2.googleapis.com/tokeninfo",
    "userinfo_endpoint": "https://openidconnect.googleapis.com/v1/userinfo",
    "jwks_endpoint": "https://www.googleapis.com/oauth2/v3/certs",
    "scope": "openid email profile",
    "client_id": "stub-google-client-id",
    "client_secret": "stub-google-client-secret",  # nosec B105
}

BLOCKED_SUBSTRING = "OAuth requires an HTTPS public URL"


def _phoenix_url(status: jubilant.Status) -> str | None:
    """Return the workload's HTTP URL, or None if the unit has no address yet."""
    app = status.apps.get(APP_NAME)
    if app is None:
        return None
    unit = app.units.get(f"{APP_NAME}/0")
    address = (unit.address if unit else None) or app.address
    if not address:
        return None
    return f"http://{address}:{PHOENIX_PORT}"


def _is_blocked(status: jubilant.Status) -> bool:
    """Whether the charm reports the OAuth block pending a public URL."""
    app = status.apps.get(APP_NAME)
    if app is None:
        return False
    info = app.app_status
    return info.current == "blocked" and BLOCKED_SUBSTRING in info.message


def _is_active_and_auth_on(status: jubilant.Status) -> bool:
    """Whether the charm is active and Phoenix is serving with auth enabled.

    With authentication on, Phoenix redirects unauthenticated visitors to a login
    flow instead of serving the dashboard, so the root returns a non-200 status.
    """
    if not jubilant.all_active(status, APP_NAME):
        return False
    url = _phoenix_url(status)
    if url is None:
        return False
    try:
        response = requests.get(url, allow_redirects=False, timeout=10)
        return response.status_code != 200
    except requests.ConnectionError:
        # Workload may be mid-restart; keep polling.
        return False


def _is_active_and_auth_off(status: jubilant.Status) -> bool:
    """Whether the charm is active and Phoenix serves the dashboard unauthenticated."""
    if not jubilant.all_active(status, APP_NAME):
        return False
    url = _phoenix_url(status)
    if url is None:
        return False
    try:
        response = requests.get(url, allow_redirects=False, timeout=10)
        return response.status_code == 200
    except requests.ConnectionError:
        return False


def _published_client_data(juju: jubilant.Juju) -> dict[str, str] | None:
    """Return the client registration the charm published to the provider.

    `juju show-unit` reports the REMOTE application's databag, so to read what
    the charm published the unit on the other end of the relation is the one to
    ask.
    """
    for relation in juju.show_unit(f"{OAUTH_APP}/0").relation_info:
        if relation.endpoint == "oauth" and "redirect_uri" in relation.app_data:
            return relation.app_data
    return None


@pytest.fixture(scope="module", name="app")
def app_fixture(
    request: pytest.FixtureRequest,
    juju: jubilant.Juju,
    charm_path: pathlib.Path,
    resource_images: dict[str, str],
):
    """Deploy the charm and an OAuth identity provider, and relate them.

    The `oauth` relation is created *before* a `phoenix-public-url` is configured so
    the blocked state is observable (see test_oauth_blocks_without_public_url).
    """
    juju.wait_timeout = JUJU_WAIT_TIMEOUT

    if request.config.getoption("--no-juju-setup"):
        # Reusing a model kept by a previous --keep-models run.
        logger.info("--no-juju-setup set; reusing the existing %s deployment", APP_NAME)
        yield APP_NAME
        return

    juju.deploy(charm_path, app=APP_NAME, resources=resource_images)
    juju.wait(
        lambda status: jubilant.all_active(status, APP_NAME),
        timeout=JUJU_WAIT_TIMEOUT,
    )

    juju.deploy(OAUTH_APP, channel=OAUTH_CHANNEL, config=OAUTH_STUB_CONFIG)
    juju.wait(
        lambda status: jubilant.all_active(status, OAUTH_APP),
        timeout=JUJU_WAIT_TIMEOUT,
    )

    # Relate without a public URL so the block path is exercised first.
    juju.integrate(f"{APP_NAME}:oauth", f"{OAUTH_APP}:oauth")

    yield APP_NAME


def test_oauth_blocks_without_public_url(app: str, juju: jubilant.Juju):
    """An oauth relation without a public URL leaves the charm blocked."""
    juju.wait(_is_blocked, timeout=JUJU_WAIT_TIMEOUT)
    assert _is_blocked(juju.status())


def test_oauth_becomes_active_and_registers_client(app: str, juju: jubilant.Juju):
    """Setting a public URL lets the charm register with the provider and start auth."""
    juju.config(app, {"phoenix-public-url": PUBLIC_URL})
    # Poll until Phoenix is actually serving behind authentication, not merely
    # "active", so we don't win a race before the provider answers.
    juju.wait(_is_active_and_auth_on, timeout=JUJU_WAIT_TIMEOUT)
    assert _is_active_and_auth_on(juju.status())

    # The charm publishes its callback and scopes to the provider (and only the
    # leader writes the databag, but every peer sees the same application data).
    data = _published_client_data(juju)
    assert data is not None, "the charm did not publish a client registration"
    assert data["redirect_uri"] == f"{PUBLIC_URL}/oauth-authorized/oidc"
    assert "openid email profile" in data["scope"]
    assert json.loads(data["grant_types"]) == ["authorization_code"]


def test_oauth_disable_returns_to_open(app: str, juju: jubilant.Juju):
    """Removing the oauth relation drops auth and serves the dashboard again."""
    juju.remove_relation(APP_NAME, OAUTH_APP)
    juju.wait(_is_active_and_auth_off, timeout=JUJU_WAIT_TIMEOUT)
    assert _is_active_and_auth_off(juju.status())
