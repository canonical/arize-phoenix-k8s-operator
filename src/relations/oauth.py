#!/usr/bin/env python3
# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Manage the Phoenix OAuth (Google/OIDC single sign-on) relation.

Mirrors how the Charmed Superset operator consumes the `oauth` interface: the
charm registers itself as an OAuth2/OIDC client with an identity-provider charm
(typically `oauth-external-idp-integrator`) over the `oauth` relation, using the
`charmlibs.interfaces.oauth` package (the maintained replacement for the
deprecated `charms.hydra.v0.oauth` charm library). The requirer publishes the
redirect URI, scopes and grant types; the provider answers with its endpoints
and the client credentials (the client secret arrives in a Juju Secret, not the
databag).
"""

import logging
from typing import Optional

from charmlibs.interfaces.oauth import (
    ClientConfig,
    ClientConfigError,
    OauthProviderConfig,
    OAuthRequirer,
)
from ops import BlockedStatus, ModelError, SecretNotFoundError
from ops.framework import Object

logger = logging.getLogger(__name__)

OAUTH_RELATION_NAME = "oauth"
# Phoenix's OAuth2 callback. Phoenix registers the related identity provider
# under the identifier "sso" (the PHOENIX_OAUTH2_SSO_* environment variables) and
# serves the authorization-code callback at /oauth2/<idp>/tokens.
OAUTH_CALLBACK_PATH = "/oauth2/sso/tokens"
OAUTH_SCOPE = "openid email profile"
OAUTH_GRANT_TYPES = ["authorization_code"]


class OAuthRelation(Object):
    """Manage client registration and provider data for the OAuth relation.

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
        public_url = self.charm._public_url()
        if public_url is None:
            return None
        return ClientConfig(
            redirect_uri=f"{public_url}{OAUTH_CALLBACK_PATH}",
            scope=self.charm._oauth_scope(),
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
