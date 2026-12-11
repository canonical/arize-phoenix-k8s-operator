#!/usr/bin/env python3
# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Manage the Phoenix OAuth (Google/OIDC single sign-on) relation and auth env.

Mirrors how the Charmed Superset operator consumes the `oauth` interface: the
charm registers itself as an OAuth2/OIDC client with an identity-provider charm
(typically `oauth-external-idp-integrator`) over the `oauth` relation, using the
`charmlibs.interfaces.oauth` package (the maintained replacement for the
deprecated `charms.hydra.v0.oauth` charm library). The requirer publishes the
redirect URI, scopes and grant types; the provider answers with its endpoints
and the client credentials (the client secret arrives in a Juju Secret, not the
databag).

This module also owns the mapping from that registration into the
``PHOENIX_OAUTH2_*`` environment variables the workload reads, and reports the
blocking condition that stops Phoenix from serving OAuth logins.
"""

import logging
from typing import Optional
from urllib.parse import urlsplit

from charmlibs.interfaces.oauth import (
    ClientConfig,
    ClientConfigError,
    OauthProviderConfig,
    OAuthRequirer,
)
from ops import BlockedStatus, ModelError, SecretNotFoundError
from ops.framework import Object

from config import (
    CONFIG_ALLOW_SIGNUP,
    CONFIG_ALLOWED_GROUPS,
    CONFIG_AUTO_LOGIN,
    CONFIG_IDP_DISPLAY,
    CONFIG_PUBLIC_URL,
    CONFIG_ROLE_ATTR,
    CONFIG_ROLE_MAPPING,
    DEFAULT_IDP_DISPLAY,
)

logger = logging.getLogger(__name__)

OAUTH_RELATION_NAME = "oauth"
# Phoenix's OAuth2 callback. Phoenix registers the related identity provider
# under the identifier "sso" (the PHOENIX_OAUTH2_SSO_* environment variables) and
# serves the authorization-code callback at /oauth2/<idp>/tokens.
OAUTH_CALLBACK_PATH = "/oauth2/sso/tokens"
OAUTH_SCOPE = "openid email profile"
OAUTH_GRANT_TYPES = ["authorization_code"]
# Phoenix keys all OAuth2 IDP settings by an arbitrary provider identifier: the
# workload reads `PHOENIX_OAUTH2_<IDP>_*`. We register the related provider under
# the identifier "sso" and give it a human-friendly display name via config.
OAUTH_IDP = "sso"
PHOENIX_OAUTH2_PREFIX = f"PHOENIX_OAUTH2_{OAUTH_IDP.upper()}"
# Environment variables the OAuth relation owns. Dropped all at once so a
# departed or half-configured `oauth` relation never leaves a stale variable
# behind.
OAUTH_ENV_KEYS = (
    "PHOENIX_ENABLE_AUTH",
    "PHOENIX_CSRF_TRUSTED_ORIGINS",
    "PHOENIX_ROOT_URL",
    f"{PHOENIX_OAUTH2_PREFIX}_CLIENT_ID",
    f"{PHOENIX_OAUTH2_PREFIX}_CLIENT_SECRET",
    f"{PHOENIX_OAUTH2_PREFIX}_OIDC_CONFIG_URL",
    f"{PHOENIX_OAUTH2_PREFIX}_DISPLAY_NAME",
    f"{PHOENIX_OAUTH2_PREFIX}_ALLOW_SIGN_UP",
    f"{PHOENIX_OAUTH2_PREFIX}_AUTO_LOGIN",
    f"{PHOENIX_OAUTH2_PREFIX}_SCOPES",
    f"{PHOENIX_OAUTH2_PREFIX}_GROUPS_ATTRIBUTE_PATH",
    f"{PHOENIX_OAUTH2_PREFIX}_ALLOWED_GROUPS",
    f"{PHOENIX_OAUTH2_PREFIX}_ROLE_ATTRIBUTE_PATH",
    f"{PHOENIX_OAUTH2_PREFIX}_ROLE_MAPPING",
)


def _is_https_origin(url: str) -> bool:
    """Return whether ``url`` is an HTTPS origin with a non-empty host.

    An OAuth callback must travel back to the browser over TLS, so both the
    scheme (``https``) and a real hostname are required. A scheme check alone
    would accept ``https://`` (no host) or a bare ``https://userinfo``, which
    still leaks the callback over an unencrypted or unexpected origin.
    """
    parsed = urlsplit(url)
    return parsed.scheme == "https" and bool(parsed.hostname)


class OAuthRelation(Object):
    """Manage client registration, provider data and the auth environment.

    Attrs:
        charm: Arize Phoenix charm instance.
        requirer: OAuth relation library instance.
    """

    def __init__(self, charm):
        """Construct the OAuth relation handler.

        Args:
            charm: Arize Phoenix charm instance.
        """
        super().__init__(charm, OAUTH_RELATION_NAME)
        self.charm = charm
        self.requirer = OAuthRequirer(
            charm,
            client_config=None,
            relation_name=OAUTH_RELATION_NAME,
        )
        self.framework.observe(
            charm.on[OAUTH_RELATION_NAME].relation_created,
            self._on_oauth_relation_created,
        )
        self.framework.observe(
            self.requirer.on.oauth_info_changed,
            self._on_reconcile,
        )
        self.framework.observe(
            self.requirer.on.oauth_info_removed,
            self._on_reconcile,
        )
        self.framework.observe(
            charm.on[OAUTH_RELATION_NAME].relation_broken,
            self._on_reconcile,
        )
        self.framework.observe(
            self.requirer.on.invalid_client_config,
            self._on_invalid_client_config,
        )

    @property
    def _client_config(self) -> Optional[ClientConfig]:
        """Build the client registration data from the public URL.

        The redirect URI is the callback a browser is sent back to, so it is
        only known once the operator has configured the external HTTPS URL (the
        address at which Phoenix is served, e.g. through ingress).
        """
        public_url = self.public_url()
        if public_url is None:
            return None
        return ClientConfig(
            redirect_uri=f"{public_url}{OAUTH_CALLBACK_PATH}",
            scope=self.scope(),
            grant_types=OAUTH_GRANT_TYPES,
        )

    def is_related(self) -> bool:
        """Return whether an OAuth provider is related.

        Returns:
            True when a provider relation exists.
        """
        return self.charm.model.get_relation(OAUTH_RELATION_NAME) is not None

    def provider_info(self) -> Optional[OauthProviderConfig]:
        """Return live provider details once registration is complete.

        Returns:
            The provider configuration, or None when the client registration
            is not complete or the relation is going away.
        """
        if not self.is_related() or not self.requirer.is_client_created():
            return None
        try:
            return self.requirer.get_provider_info()
        except (SecretNotFoundError, ModelError) as exc:
            # The client secret is delivered in a Juju Secret; it may not be
            # readable yet (e.g. just after it was granted).
            logger.info("OAuth client credentials are not ready: %s", exc)
            return None

    def publish_client_config(self) -> None:
        """Publish current client registration data on the relation."""
        if not self.is_related():
            return
        client_config = self._client_config
        if client_config is None:
            logger.info("OAuth client config not published: waiting for a public URL")
            return
        self.requirer.update_client_config(client_config)

    def scope(self) -> str:
        """Return the OAuth2 scopes requested from the identity provider."""
        scope = OAUTH_SCOPE
        if self.charm.config.get(CONFIG_ALLOWED_GROUPS):
            # Phoenix needs the provider to surface a `groups` claim to enforce
            # group-based access control.
            scope += " groups"
        return scope

    def public_url(self) -> str | None:
        """Return the configured external origin (trailing slash stripped)."""
        url = self.charm.config.get(CONFIG_PUBLIC_URL)
        if not url:
            return None
        return str(url).rstrip("/")

    def blocked_reason(self) -> str | None:
        """Return a blocking status message, or None when OAuth can proceed.

        An active `oauth` relation requires an HTTPS public URL to build the
        redirect URI and the CSRF trusted origin (Phoenix needs those before it
        can serve OAuth logins). An HTTP origin is refused: an identity provider
        will not redirect a browser back to a callback over plain HTTP.
        """
        if not self.is_related():
            return None
        public_url = self.public_url()
        if not public_url or not _is_https_origin(public_url):
            return "OAuth requires an HTTPS public URL (set phoenix-public-url)"
        return None

    def apply_environment(self, environment: dict[str, str]) -> None:
        """Add or drop the Phoenix identity-provider environment variables.

        OAuth-related variables are removed first, so a departed or half-configured
        `oauth` relation never leaves stale settings merged back in. Phoenix only
        runs with authentication enabled once the provider has published complete
        credentials (client id and secret); the ``PHOENIX_SECRET`` signing value
        and default admin password are applied separately alongside this.
        """
        for key in OAUTH_ENV_KEYS:
            environment.pop(key, None)
        provider = self.provider_info()
        if provider is None:
            return
        client_id = provider.client_id
        client_secret = provider.client_secret
        if not (client_id and client_secret):
            # The registration is not complete yet; Phoenix stays unauthenticated.
            return
        environment["PHOENIX_ENABLE_AUTH"] = "True"
        p = PHOENIX_OAUTH2_PREFIX
        environment[f"{p}_CLIENT_ID"] = client_id
        environment[f"{p}_CLIENT_SECRET"] = client_secret
        environment[f"{p}_OIDC_CONFIG_URL"] = (
            f"{provider.issuer_url}/.well-known/openid-configuration"
        )
        environment[f"{p}_DISPLAY_NAME"] = str(
            self.charm.config.get(CONFIG_IDP_DISPLAY) or DEFAULT_IDP_DISPLAY
        )
        environment[f"{p}_ALLOW_SIGN_UP"] = (
            "True" if self.charm.config.get(CONFIG_ALLOW_SIGNUP) else "False"
        )
        environment[f"{p}_AUTO_LOGIN"] = (
            "True" if self.charm.config.get(CONFIG_AUTO_LOGIN) else "False"
        )
        groups = self.charm.config.get(CONFIG_ALLOWED_GROUPS)
        if groups:
            environment[f"{p}_SCOPES"] = "groups"
            environment[f"{p}_GROUPS_ATTRIBUTE_PATH"] = "groups"
            environment[f"{p}_ALLOWED_GROUPS"] = str(groups)
        role_path = self.charm.config.get(CONFIG_ROLE_ATTR)
        if role_path:
            environment[f"{p}_ROLE_ATTRIBUTE_PATH"] = str(role_path)
            role_mapping = self.charm.config.get(CONFIG_ROLE_MAPPING)
            if role_mapping:
                environment[f"{p}_ROLE_MAPPING"] = str(role_mapping)
        public_url = self.public_url()
        if public_url:
            environment["PHOENIX_CSRF_TRUSTED_ORIGINS"] = public_url
            # Phoenix builds the OAuth2 callback (redirect URI) from PHOENIX_ROOT_URL
            # when set, otherwise from the incoming request's pod address. Point it at
            # the public origin so the runtime callback matches the redirect URI we
            # registered with the identity provider.
            environment["PHOENIX_ROOT_URL"] = public_url

    def _on_oauth_relation_created(self, event) -> None:
        """Publish client data when a provider relation is created, and reconcile.

        Args:
            event: OAuth relation-created event.
        """
        try:
            self.publish_client_config()
        except ClientConfigError as exc:
            logger.error("Invalid OAuth client configuration: %s", exc)
            self.charm.unit.status = BlockedStatus("invalid OAuth client configuration")
            return
        self.charm._reconcile()

    def _on_reconcile(self, event) -> None:
        """Reconfigure Phoenix when the provider relation changes.

        Covers both provider information changing and the relation going away,
        which drops the OAuth settings from the workload environment.

        Args:
            event: OAuth information changed/removed or relation-broken event.
        """
        self.charm._reconcile()

    def _on_invalid_client_config(self, event) -> None:
        """Log client configuration rejected by the relation library."""
        logger.error("Invalid OAuth client configuration: %s", event.error)
        self.charm.unit.status = BlockedStatus("invalid OAuth client configuration")


__all__ = ["ClientConfigError", "OAuthRelation"]
