#!/usr/bin/env python3
# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Manage the Phoenix PostgreSQL relation.

Consumes the `postgresql_client` interface (see
https://charmhub.io/integrations/postgresql_client). The charm requests a
database by name; the provider creates it and publishes connection data (host,
port, username and password). Credentials arrive either directly in the
application databag or, when a side supports Juju Secrets, in a Juju Secret
referenced by the `secret-user` field.
"""

import logging
from collections.abc import Mapping
from urllib.parse import quote

from ops import ModelError, Relation
from ops.framework import Object

logger = logging.getLogger(__name__)

# Relation endpoint used to request a PostgreSQL database (see charmcraft.yaml).
DATABASE_RELATION = "postgresql"
# The PostgreSQL database we request over the `postgresql_client` interface (see
# https://charmhub.io/integrations/postgresql_client).
DATABASE_NAME = "phoenix"
# The provider publishes credentials either directly in the application databag
# (when a side doesn't support Juju Secrets) or in a Juju Secret referenced by
# the `secret-user` field.
SECRET_USER_FIELD = "secret-user"


class PostgreSQLRelation(Object):
    """Manage the Phoenix PostgreSQL relation and build the connection URL.

    Attrs:
        charm: Arize Phoenix charm instance.
    """

    def __init__(self, charm):
        """Construct the PostgreSQL relation handler.

        Args:
            charm: Arize Phoenix charm instance.
        """
        super().__init__(charm, DATABASE_RELATION)
        self.charm = charm
        self.framework.observe(
            charm.on[DATABASE_RELATION].relation_created,
            self._on_database_created,
        )
        self.framework.observe(
            charm.on[DATABASE_RELATION].relation_changed,
            self._on_database_changed,
        )
        self.framework.observe(
            charm.on[DATABASE_RELATION].relation_broken,
            self._on_database_broken,
        )

    def _on_database_created(self, event) -> None:
        """Request the Phoenix database when the relation is created."""
        self.request_database(event.relation)

    def _on_database_changed(self, event) -> None:
        """Re-request the database and re-plan the layer when data changes."""
        self.request_database(event.relation)
        self.charm._reconcile()

    def _on_database_broken(self, event) -> None:
        """Re-plan the layer to drop the database connection settings."""
        self.charm._reconcile()

    def request_database(self, relation: Relation) -> None:
        """Request a database by writing its name into the relation databag.

        The `postgresql_client` interface expects the requirer to publish the
        database name in its *application* databag; only the leader can write
        there, and the call is idempotent. The provider creates the database and
        replies with connection data.
        """
        if not self.charm.unit.is_leader():
            return
        relation.data[self.charm.app]["database"] = DATABASE_NAME

    def is_related(self) -> bool:
        """Return whether a PostgreSQL application relation is currently joined."""
        return any(
            relation.app is not None for relation in self.charm.model.relations[DATABASE_RELATION]
        )

    def database_url(self) -> str | None:
        """Build a PostgreSQL connection string from the database relation.

        Returns None until the provider has published the database name, a
        host:port endpoint and credentials, so partial relation data never
        produces an unusable URL. Username/password (and the database name) are
        percent-encoded so special characters cannot break URL parsing.
        """
        for relation in self.charm.model.relations[DATABASE_RELATION]:
            if relation.app is None:
                continue
            data = relation.data[relation.app]
            database = data.get("database")
            # endpoints is a comma-separated list of host:port pairs.
            endpoint = (data.get("endpoints") or "").partition(",")[0]
            host, _, port = endpoint.partition(":")
            username, password = self._consumer_credentials(data)
            if not (database and host and port and username and password):
                logger.info("database relation present but not ready yet")
                continue
            user = quote(username, safe="")
            pwd = quote(password, safe="")
            db = quote(database, safe="")
            return f"postgresql://{user}:{pwd}@{host}:{port}/{db}"
        return None

    def _consumer_credentials(self, data: Mapping[str, str]) -> tuple[str | None, str | None]:
        """Return the (username, password) the provider published for this relation.

        The provider stores credentials either directly in the application
        databag (when a side doesn't support Juju Secrets) or in a Juju Secret
        referenced by the ``secret-user`` field.
        """
        username = data.get("username")
        password = data.get("password")
        if username and password:
            return username, password
        secret_uri = data.get(SECRET_USER_FIELD)
        if not secret_uri:
            return username, password
        try:
            content = self.charm.model.get_secret(id=secret_uri).get_content(refresh=True)
        except ModelError:
            # The secret may not be readable yet (e.g. just after granting).
            return username, password
        return content.get("username") or username, content.get("password") or password


__all__ = ["DATABASE_NAME", "DATABASE_RELATION", "PostgreSQLRelation"]
