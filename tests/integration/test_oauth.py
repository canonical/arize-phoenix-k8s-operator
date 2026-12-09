# Copyright 2026 Canonical
# See LICENSE file for licensing details.
#
# Integration tests for the charm's single sign-on (Google OAuth2) wiring.
# pytest-jubilant gives this module its own Juju model, so the deployment here
# (charm + oauth-external-idp-integrator) does not overlap with test_charm.py.
#
# Following the Charmed Superset operator's OAuth tests, the charm registers
# itself as an OAuth2/OIDC client with a stub identity provider over the `oauth`
# relation, and the relation is refused until an HTTPS public URL exists. The
# precise workload environment mapping is covered in the unit tests; here we
# verify the charm/provider handshake in a cluster.

import json
import logging
import re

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

# The charm registers the related identity provider under the identifier "sso" (the
# PHOENIX_OAUTH2_SSO_* environment variables). Phoenix renders the resolved auth
# config into the HTML shell's `window.Config` script: `authenticationEnabled` and
# `oAuth2Idps` are injected there. Parsing those is authoritative — probing an HTTP
# status is not, because the `/oauth2/{idp}/login` route redirects both when an IdP
# is configured (to the IdP) and when it is not but authentication is on (to the
# local login page, since the rock binds a non-loopback host).
OAUTH_IDP = "sso"
_AUTH_ENABLED_RE = re.compile(r'authenticationEnabled:\s*Boolean\("([^"]*)" == "True"\)')
_OAUTH2_IDPS_RE = re.compile(r"oAuth2Idps:\s*(\[.*?\])\s*,")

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
    """Whether the charm reports the OAuth block pending an HTTPS public URL."""
    app = status.apps.get(APP_NAME)
    if app is None:
        return False
    info = app.app_status
    return info.current == "blocked" and BLOCKED_SUBSTRING in info.message


def _root_config(status: jubilant.Status) -> tuple[bool, list[str]] | None:
    """Return (authentication_enabled, oauth2_idp_names) from the rendered shell."""
    url = _phoenix_url(status)
    if url is None:
        return None
    try:
        text = requests.get(url, timeout=10).text
    except (requests.ConnectionError, requests.Timeout):
        # Workload may be mid-restart or slow to respond; keep polling.
        return None
    idps_match = _OAUTH2_IDPS_RE.search(text)
    if idps_match is None:
        return None
    try:
        idps = json.loads(idps_match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(idps, list):
        return None
    auth_match = _AUTH_ENABLED_RE.search(text)
    auth_enabled = auth_match is not None and auth_match.group(1) == "True"
    return auth_enabled, [idp.get("name") for idp in idps]


def _is_active_and_auth_on(status: jubilant.Status) -> bool:
    """Whether the charm is active and Phoenix has the OAuth provider configured."""
    if not jubilant.all_active(status, APP_NAME):
        return False
    config = _root_config(status)
    return config is not None and config[0] and OAUTH_IDP in config[1]


def _is_active_and_auth_off(status: jubilant.Status) -> bool:
    """Whether the charm is active and Phoenix no longer has an OAuth provider."""
    if not jubilant.all_active(status, APP_NAME):
        return False
    config = _root_config(status)
    return config is not None and OAUTH_IDP not in config[1]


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
):
    """Deploy the charm and an OAuth identity provider, and relate them.

    The `oauth` relation is created *before* a `phoenix-public-url` is configured so
    the blocked state is observable (see test_oauth_blocks_without_public_url).

    The integrator stays `blocked` ("Missing client relation") until it is
    related, so it is not waited into active before relating.
    """
    juju.wait_timeout = JUJU_WAIT_TIMEOUT

    if request.config.getoption("--no-juju-setup"):
        # Reusing a model kept by a previous --keep-models run.
        logger.info("--no-juju-setup set; reusing the existing %s deployment", APP_NAME)
        yield APP_NAME
        return

    # Resolved here (not as fixture arguments) so the reuse path above does not
    # require build artifacts such as a local .charm file.
    charm_path = request.getfixturevalue("charm_path")
    resource_images = request.getfixturevalue("resource_images")

    juju.deploy(charm_path, app=APP_NAME, resources=resource_images)
    juju.wait(
        lambda status: jubilant.all_active(status, APP_NAME),
        timeout=JUJU_WAIT_TIMEOUT,
    )

    juju.deploy(OAUTH_APP, channel=OAUTH_CHANNEL, config=OAUTH_STUB_CONFIG)
    juju.integrate(f"{APP_NAME}:oauth", f"{OAUTH_APP}:oauth")

    yield APP_NAME


def test_oauth_blocks_without_public_url(app: str, juju: jubilant.Juju):
    """An oauth relation without an HTTPS public URL leaves the charm blocked."""
    juju.wait(_is_blocked, timeout=JUJU_WAIT_TIMEOUT)
    assert _is_blocked(juju.status())


def test_oauth_becomes_active_and_registers_client(app: str, juju: jubilant.Juju):
    """Setting a public URL lets the charm register with the provider and start auth."""
    juju.config(app, {"phoenix-public-url": PUBLIC_URL})
    # Poll until Phoenix is actually serving the OAuth2 login flow, not merely
    # "active", so we don't win a race before the provider answers.
    juju.wait(_is_active_and_auth_on, timeout=JUJU_WAIT_TIMEOUT)
    assert _is_active_and_auth_on(juju.status())

    # The charm publishes its callback and scopes to the provider. Only the
    # leader writes the databag, but every peer sees the same application data.
    data = _published_client_data(juju)
    assert data is not None, "the charm did not publish a client registration"
    assert data["redirect_uri"] == f"{PUBLIC_URL}/oauth2/sso/tokens"
    assert "openid email profile" in data["scope"]
    assert json.loads(data["grant_types"]) == ["authorization_code"]


def test_oauth_disable_returns_to_open(app: str, juju: jubilant.Juju):
    """Removing the oauth relation drops auth and its login flow again."""
    juju.remove_relation(APP_NAME, OAUTH_APP)
    juju.wait(_is_active_and_auth_off, timeout=JUJU_WAIT_TIMEOUT)
    assert _is_active_and_auth_off(juju.status())
    assert _published_client_data(juju) is None
