#!/usr/bin/env python3
# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Manage the charm-owned deployment secret (signing key and admin password).

The deployment secret is created once by the leader and read by every unit. It
holds the ``PHOENIX_SECRET`` (JWT signing) value — which Phoenix uses for
saved-credential encryption and OAuth token signing — and a generated default
admin password, so the built-in ``admin@localhost`` account never keeps the
upstream ``admin`` password. The operator can override the signing value with the
``phoenix-secret`` config (a Juju secret).
"""

import logging
import secrets
from collections.abc import Mapping

import ops

from config import CONFIG_PHOENIX_SECRET

logger = logging.getLogger(__name__)

# A Juju secret owned by the charm (application-scoped) that holds the
# PHOENIX_SECRET (JWT signing) value and the generated default admin password.
DEPLOYMENT_SECRET_LABEL = "phoenix-secret"
# Peer relation used to coordinate units (see peers in charmcraft.yaml). The
# leader records the ID of the charm-owned deployment secret in its application
# databag so a non-leader that starts first can still read the shared key.
PEER_RELATION = "peer"
PEER_SECRET_ID_FIELD = "secret-id"
# Environment variables this concern contributes to the workload.
SIGNING_SECRET_ENV = "PHOENIX_SECRET"
ADMIN_PASSWORD_ENV = "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD"


def _secret_content_value(content: Mapping[str, str]) -> str | None:
    """Return the single meaningful value of a Juju secret content mapping.

    Operator-provided secrets may store their value under any key. Accept the
    conventional ``secret``/``value`` keys first, then fall back to a single-entry
    secret; refuse ambiguous multi-key content rather than guessing.
    """
    for key in ("secret", "value"):
        if key in content:
            return content[key]
    if len(content) == 1:
        return next(iter(content.values()))
    return None


class RuntimeSecrets:
    """Provide the charm-owned signing secret and default admin password.

    Attrs:
        charm: Arize Phoenix charm instance.
    """

    def __init__(self, charm):
        """Construct the runtime-secrets helper.

        Args:
            charm: Arize Phoenix charm instance.
        """
        self.charm = charm

    def apply_environment(self, environment: dict[str, str]) -> None:
        """Add or drop the signing secret and admin password from the environment.

        Both are dropped first so they are only present while a value is
        available; a removed or rotated secret never leaves a stale value behind
        (the layer is rebuilt with ``override: replace``).
        """
        environment.pop(SIGNING_SECRET_ENV, None)
        environment.pop(ADMIN_PASSWORD_ENV, None)
        secret = self.signing_value()
        if secret:
            environment[SIGNING_SECRET_ENV] = secret
        admin_password = self.admin_password()
        if admin_password:
            environment[ADMIN_PASSWORD_ENV] = admin_password

    def signing_value(self) -> str | None:
        """Return the PHOENIX_SECRET value.

        Prefers the operator-provided ``phoenix-secret`` config (a Juju secret).
        Otherwise falls back to the signing value generated and held in the
        charm-owned deployment secret.
        """
        configured = self._configured_signing_secret()
        if configured:
            return configured
        secret = self._deployment_secret()
        if secret is None:
            return None
        return secret.get_content().get("secret")

    def admin_password(self) -> str | None:
        """Return the generated default admin password, or None while unavailable."""
        secret = self._deployment_secret()
        if secret is None:
            return None
        return secret.get_content().get("admin-password")

    def wait_reason(self) -> str | None:
        """Return a waiting reason until the deployment secret is available.

        Non-leader units cannot create application secrets, so they wait for the
        leader to create the shared deployment secret and publish its ID. The peer
        relation-changed / secret-changed / update-status events re-reconcile the
        unit once it can read the secret, so no unit starts with a different
        signing/encryption key from its peers.
        """
        if self._deployment_secret() is None:
            return "waiting for the deployment secret from the leader"
        return None

    def _configured_signing_secret(self) -> str | None:
        """Resolve the operator-provided ``phoenix-secret`` config (a Juju secret).

        ``phoenix-secret`` is a secret-typed config option whose value is a secret
        ID; reading it here keeps the signing key out of plain ``juju config``
        output. The secret content may hold the key under any single entry, or
        under the conventional ``secret``/``value`` key.
        """
        secret_id = self.charm.config.get(CONFIG_PHOENIX_SECRET)
        if not secret_id:
            return None
        try:
            content = self.charm.model.get_secret(id=str(secret_id)).get_content(refresh=True)
        except ops.SecretNotFoundError:
            logger.error(
                "configured %s secret '%s' does not exist", CONFIG_PHOENIX_SECRET, secret_id
            )
            return None
        return _secret_content_value(content)

    def _deployment_secret(self) -> ops.Secret | None:
        """Return the charm-owned deployment secret, creating it on the leader.

        The secret holds the ``PHOENIX_SECRET`` (JWT signing) value and the
        generated ``PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD``. It is owned by the
        application, so every unit can read it once it exists; the leader records
        the secret ID in the peer databag so a non-leader that starts first can
        resolve it promptly. Returns None only for a non-leader before the leader
        has created it.
        """
        secret = self._lookup_deployment_secret()
        if secret is not None:
            return secret
        if not self.charm.unit.is_leader():
            return None
        secret = self.charm.app.add_secret(
            {
                "secret": secrets.token_urlsafe(48),
                "admin-password": secrets.token_urlsafe(32),
            },
            label=DEPLOYMENT_SECRET_LABEL,
            description="Phoenix signing secret and default admin password",
        )
        if secret.id is not None:
            self._relay_secret_id(secret.id)
        return secret

    def _lookup_deployment_secret(self) -> ops.Secret | None:
        """Resolve the deployment secret by label or by the peer-relayed ID."""
        try:
            return self.charm.model.get_secret(label=DEPLOYMENT_SECRET_LABEL)
        except ops.SecretNotFoundError:
            pass
        secret_id = self._peer_secret_id()
        if secret_id is not None:
            try:
                return self.charm.model.get_secret(id=secret_id)
            except ops.SecretNotFoundError:
                logger.warning("peer-referenced deployment secret '%s' is gone", secret_id)
        return None

    def _peer_secret_id(self) -> str | None:
        """Return the deployment secret ID the leader published to the peer databag."""
        for relation in self.charm.model.relations[PEER_RELATION]:
            if secret_id := relation.data[relation.app].get(PEER_SECRET_ID_FIELD):
                return secret_id
        return None

    def _relay_secret_id(self, secret_id: str) -> None:
        """Publish the deployment secret ID in the peer application databag."""
        for relation in self.charm.model.relations[PEER_RELATION]:
            if relation.data[relation.app].get(PEER_SECRET_ID_FIELD) != secret_id:
                relation.data[relation.app][PEER_SECRET_ID_FIELD] = secret_id
