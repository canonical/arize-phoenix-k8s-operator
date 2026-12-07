#!/usr/bin/env python3
# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Charm the Arize Phoenix workload."""

import logging
import time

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


class ArizePhoenixK8SOperatorCharm(ops.CharmBase):
    """Charm the Arize Phoenix workload."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        framework.observe(self.on[CONTAINER_NAME].pebble_ready, self._on_pebble_ready)
        framework.observe(self.on["restart"].action, self._on_restart_action)
        framework.observe(self.on.config_changed, self._on_config_changed)
        framework.observe(self.on[DATABASE_RELATION].relation_changed, self._on_database_changed)
        framework.observe(self.on[DATABASE_RELATION].relation_broken, self._on_database_changed)
        self.container = self.unit.get_container(CONTAINER_NAME)

    def _port(self) -> int:
        return int(self.config.get("phoenix-port") or 6006)

    def _pebble_layer(self) -> ops.pebble.LayerDict:
        """Return the Pebble layer that runs the Phoenix workload.

        The rock already provides the `fastapi` service command (python3 -m
        phoenix.server.main serve). We merge in the runtime environment and add
        a readiness check on the Phoenix HTTP port.
        """
        environment = {
            "PHOENIX_PORT": str(self._port()),
        }
        db_url = self._database_url()
        if db_url:
            environment["PHOENIX_SQL_DATABASE_URL"] = db_url
        return {
            "services": {
                SERVICE_NAME: {
                    "override": "merge",
                    "summary": "Arize Phoenix server",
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

    def _on_pebble_ready(self, event: ops.PebbleReadyEvent):
        """Handle pebble-ready event."""
        self.unit.status = ops.MaintenanceStatus("starting Phoenix workload")
        self.container.add_layer("base", self._pebble_layer(), combine=True)
        self.container.replan()  # Starts the service (startup is enabled in the rock layer).
        self.wait_for_ready()
        version = arize_phoenix.get_version(port=self._port())
        if version is not None:
            self.unit.set_workload_version(version)
        self.unit.status = ops.ActiveStatus()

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
        """Handle config-changed — the Phoenix HTTP port may have changed."""
        self._update_layer()

    def _on_database_changed(self, event: ops.RelationChangedEvent):
        """Handle database relation-changed — restart to pick up the new DB URL."""
        self._update_layer()

    def _update_layer(self) -> None:
        """Re-plan the Pebble layer when config or relations change."""
        if not self.container.can_connect():
            return
        self.container.add_layer("base", self._pebble_layer(), combine=True)
        self.container.replan()

    def _database_url(self) -> str | None:
        """Build a PostgreSQL connection string from the database relation.

        The database relation uses the `postgresql_client` interface from the
        data platform. The provider publishes `database`, `endpoints`
        (host:port), `username` and `password` in the application databag;
        build a URL Phoenix can consume via PHOENIX_SQL_DATABASE_URL.
        """
        relation = self.model.get_relation(DATABASE_RELATION)
        if relation is None:
            return None
        data = relation.data.get(relation.app) or {}
        database = data.get("database")
        # endpoints is a comma-separated list of host:port pairs.
        endpoints = (data.get("endpoints") or "").split(",")
        if not database or not endpoints:
            logger.info("database relation present but not ready yet")
            return None
        host, _, port = endpoints[0].partition(":")
        username = data.get("username")
        password = data.get("password")
        auth = f"{username}:{password}@" if username and password else ""
        return f"postgresql://{auth}{host}:{port}/{database}"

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
