#!/usr/bin/env python3
# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Charm the Arize Phoenix workload."""

import logging
import time
from collections.abc import Mapping
from urllib.parse import quote

import ops

# A standalone module for workload-specific logic (no charming concerns):
import arize_phoenix

logger = logging.getLogger(__name__)

CONTAINER_NAME = "phoenix"  # Name of the workload container, matches charmcraft.yaml.
# The rock (rock/rockcraft.yaml) ships a Pebble layer that runs Phoenix. The
# fastapi-framework extension names that service "fastapi".
SERVICE_NAME = "fastapi"
CHECK_NAME = "phoenix-ready"  # Name of the Pebble readiness check we add.
DATABASE_RELATION = "postgresql"
# The PostgreSQL database we request over the `postgresql_client` interface (see
# https://charmhub.io/integrations/postgresql_client).
DATABASE_NAME = "phoenix"
# The provider publishes credentials either directly in the application databag
# (when a side doesn't support Juju Secrets) or in a Juju Secret referenced by
# the `secret-user` field.
SECRET_USER_FIELD = "secret-user"
# A layer owned by the charm (named distinctly from the rock's "runtime" layer
# added by the fastapi-framework extension). The service uses override=replace
# and the layer is re-applied with combine=True on every update, so the charm
# takes ownership of the whole environment: variables belonging to a departed
# relation (e.g. PHOENIX_SQL_DATABASE_URL) are dropped instead of being merged
# back in. The rock's command/startup and static environment are carried over
# from the current Pebble plan.
RUNTIME_LAYER_NAME = "phoenix"

CONFIG_PORT_KEY = "phoenix-port"
# Fallback command/startup used before the rock's plan is visible (normally the
# plan is always available when we connect to Pebble).
DEFAULT_SERVICE_COMMAND = "/bin/python3 -m phoenix.server.main serve"


class ArizePhoenixK8SOperatorCharm(ops.CharmBase):
    """Charm the Arize Phoenix workload."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)

        self.framework.observe(self.on[CONTAINER_NAME].pebble_ready, self._on_pebble_ready)
        self.framework.observe(self.on["restart"].action, self._on_restart_action)
        self.framework.observe(self.on.config_changed, self._on_config_changed)
        self.framework.observe(
            self.on[DATABASE_RELATION].relation_created, self._on_database_created
        )
        self.framework.observe(
            self.on[DATABASE_RELATION].relation_changed, self._on_database_changed
        )
        self.framework.observe(
            self.on[DATABASE_RELATION].relation_broken, self._on_database_broken
        )
        self.framework.observe(self.on.secret_changed, self._on_secret_changed)
        self.container = self.unit.get_container(CONTAINER_NAME)

    def _port(self) -> int:
        return int(self.config.get(CONFIG_PORT_KEY) or 6006)

    def _pebble_layer(self) -> ops.pebble.LayerDict:
        """Return the Pebble layer that runs the Phoenix workload.

        The layer fully (re)defines the `fastapi` service with ``override:
        replace``, carrying the rock's command/startup and existing environment
        over from the current plan, and adding the runtime environment we own.
        It is re-applied (combine=True) on every config/relation change, so an
        environment variable that no longer applies (e.g. the database URL for a
        removed relation) is dropped rather than retained by a merge.
        """
        current = self.container.get_plan().services.get(SERVICE_NAME)
        environment = dict(current.environment) if current else {}
        environment["PHOENIX_PORT"] = str(self._port())
        db_url = self._database_url()
        if db_url:
            environment["PHOENIX_SQL_DATABASE_URL"] = db_url
        else:
            environment.pop("PHOENIX_SQL_DATABASE_URL", None)
        return {
            "services": {
                SERVICE_NAME: {
                    "override": "replace",
                    "summary": "Arize Phoenix server",
                    "command": current.command if current else DEFAULT_SERVICE_COMMAND,
                    "startup": current.startup if current else "enabled",
                    "environment": environment,
                }
            },
            "checks": {
                CHECK_NAME: {
                    "override": "replace",
                    "level": "ready",
                    "http": {
                        "url": f"http://localhost:{self._port()}{arize_phoenix.VERSION_PATH}",
                    },
                }
            },
        }

    def _reconcile_ports(self) -> None:
        """Expose the configured Phoenix port on the Kubernetes Service.

        ``set_ports`` replaces the unit's open ports, closing any previously
        configured port (e.g. after a ``phoenix-port`` change).
        """
        self.unit.set_ports(self._port())

    def _on_pebble_ready(self, event: ops.PebbleReadyEvent):
        """Handle pebble-ready event."""
        self.unit.status = ops.MaintenanceStatus("starting Phoenix workload")
        self._reconcile_ports()
        self.container.add_layer(RUNTIME_LAYER_NAME, self._pebble_layer(), combine=True)
        self.container.replan()  # Starts the service (startup is enabled in the rock layer).
        self.wait_for_ready()
        self._set_workload_version()
        self.unit.status = ops.ActiveStatus()

    def _set_workload_version(self) -> None:
        """Report the Phoenix version Juju exposes as the unit's workload version.

        The version endpoint may not respond for a moment after the workload
        reports ready, so retry before giving up.
        """
        for _ in range(10):
            version = arize_phoenix.get_version(port=self._port())
            if version is not None:
                logger.info("setting workload version to %s", version)
                self.unit.set_workload_version(version)
                return
            time.sleep(1)

    def _on_restart_action(self, event: ops.ActionEvent):
        """Handle the restart action."""
        self.unit.status = ops.MaintenanceStatus("restarting Phoenix workload")
        try:
            self.container.restart(SERVICE_NAME)
            self.wait_for_ready()
        except ops.pebble.ConnectionError:
            # Pebble isn't running yet, or the container is going away.
            self.unit.status = ops.WaitingStatus("waiting for workload container")
            event.fail("cannot connect to workload container")
            return
        self.unit.status = ops.ActiveStatus()

    def _on_config_changed(self, event: ops.ConfigChangedEvent):
        """Handle config-changed — the Phoenix HTTP port may have changed.

        Set maintenance status before re-planning and only go active once the
        workload is verified ready again, so a failed restart is not reported
        as active.
        """
        self._reconcile()

    def _on_database_created(self, event: ops.RelationCreatedEvent) -> None:
        """Handle relation-created — ask (as leader) for the Phoenix database."""
        self._request_database(event.relation)

    def _on_database_changed(self, event: ops.RelationChangedEvent) -> None:
        """Handle relation-changed — re-request the database and re-plan the layer."""
        self._request_database(event.relation)
        self._reconcile()

    def _on_database_broken(self, event: ops.RelationBrokenEvent) -> None:
        """Handle relation-broken — remove the database connection settings."""
        self._reconcile()

    def _on_secret_changed(self, event: ops.SecretChangedEvent) -> None:
        """Handle secret-changed — refresh the DB connection when credentials rotate.

        PostgreSQL may rotate a password in the ``secret-user`` secret without
        triggering a relation-changed event. Re-plan so Phoenix picks up the new
        credentials.
        """
        for relation in self.model.relations[DATABASE_RELATION]:
            if relation.app is None:
                continue
            if relation.data[relation.app].get(SECRET_USER_FIELD) == event.secret.id:
                self._reconcile()
                return

    def _request_database(self, relation: ops.Relation) -> None:
        """Request a database by writing its name into the relation databag.

        The `postgresql_client` interface expects the requirer to publish the
        database name in its *application* databag; only the leader can write
        there, and the call is idempotent. The provider creates the database and
        replies with connection data.
        """
        if not self.unit.is_leader():
            return
        relation.data[self.app]["database"] = DATABASE_NAME

    def _reconcile(self) -> None:
        """Re-plan the Pebble layer after config/relation/secret changes.

        Puts the unit in maintenance while the workload restarts and only
        returns to active once the readiness check passes again.
        """
        if not self.container.can_connect():
            return
        self.unit.status = ops.MaintenanceStatus("reconfiguring Phoenix workload")
        self._reconcile_ports()
        self.container.add_layer(
            RUNTIME_LAYER_NAME,
            self._pebble_layer(),
            combine=True,
        )
        self.container.replan()
        try:
            self.wait_for_ready()
        except RuntimeError:
            self.unit.status = ops.BlockedStatus(
                "Phoenix workload failed to become ready after reconfiguration"
            )
            return
        self.unit.status = ops.ActiveStatus()

    def _database_url(self) -> str | None:
        """Build a PostgreSQL connection string from the database relation.

        Returns None until the provider has published the database name, a
        host:port endpoint and credentials, so partial relation data never
        produces an unusable URL. Username/password (and the database name) are
        percent-encoded so special characters cannot break URL parsing.
        """
        for relation in self.model.relations[DATABASE_RELATION]:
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
            content = self.model.get_secret(id=secret_uri).get_content(refresh=True)
        except ops.ModelError:
            # The secret may not be readable yet (e.g. just after granting).
            return username, password
        return content.get("username") or username, content.get("password") or password

    def is_ready(self) -> bool:
        """Check whether the workload is ready to use."""
        for name, service_info in self.container.get_services().items():
            if not service_info.is_running():
                logger.info("the workload is not ready (service '%s' is not running)", name)
                return False
        checks = self.container.get_checks(level=ops.pebble.CheckLevel.READY)
        for check_info in checks.values():
            if check_info.status != ops.pebble.CheckStatus.UP:
                return False
        return True

    def wait_for_ready(self) -> None:
        """Wait for the workload to be ready to use."""
        # Phoenix runs DB migrations on startup; give it a generous window.
        for _ in range(60):
            if self.is_ready():
                return
            time.sleep(1)
        logger.error("the workload was not ready within the expected time")
        raise RuntimeError("workload is not ready")


if __name__ == "__main__":  # pragma: nocover
    ops.main(ArizePhoenixK8SOperatorCharm)
