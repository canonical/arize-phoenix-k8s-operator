#!/usr/bin/env python3
# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Charm the Arize Phoenix workload."""

import logging
import time

import ops

# arize_phoenix is a standalone module for workload-specific logic (no charming
# concerns); config holds the charm configuration option names and defaults.
import arize_phoenix
from config import CONFIG_PORT_KEY, DEFAULT_PHOENIX_PORT

# The `oauth` relation serves an OpenID Connect identity provider (mirroring the
# Charmed Superset operator's Google authn/authz). An
# `oauth-external-idp-integrator` charm relates here and exchanges the client
# registration, publishing the OAuth2 client credentials and the issuer.
from relations.oauth import ClientConfigError, OAuthRelation

# The `postgresql` relation consumes the `postgresql_client` interface: the charm
# requests a database by name and rebuilds PHOENIX_SQL_DATABASE_URL from the
# connection data the provider publishes back.
from relations.postgresql import PostgreSQLRelation

# The charm-owned deployment secret supplies the PHOENIX_SECRET signing value and
# the generated default admin password. PEER_RELATION is the peer relation used
# to relay that secret's ID from the leader to non-leader units.
from runtime_secrets import PEER_RELATION, RuntimeSecrets

logger = logging.getLogger(__name__)

CONTAINER_NAME = "phoenix"  # Name of the workload container, matches charmcraft.yaml.
# The rock (rock/rockcraft.yaml) ships a Pebble layer that runs Phoenix. The
# fastapi-framework extension names that service "fastapi".
SERVICE_NAME = "fastapi"
CHECK_NAME = "phoenix-ready"  # Name of the Pebble readiness check we add.
# A layer owned by the charm (named distinctly from the rock's "runtime" layer
# added by the fastapi-framework extension). The service uses override=replace
# and the layer is re-applied with combine=True on every update, so the charm
# takes ownership of the whole environment: variables belonging to a departed
# relation (e.g. PHOENIX_SQL_DATABASE_URL) are dropped instead of being merged
# back in. The rock's command/startup and static environment are carried over
# from the current Pebble plan.
RUNTIME_LAYER_NAME = "phoenix"
# Fallback command/startup used before the rock's plan is visible (normally the
# plan is always available when we connect to Pebble).
DEFAULT_SERVICE_COMMAND = "/bin/python3 -m phoenix.server.main serve"
# The workload's release version, reported as the Juju workload version. Keep in
# sync with the ``arize-phoenix==...`` pin in rock/pyproject.toml (and the rock's
# ``version``). The charm runs in the operator container and cannot reach the
# workload's ``localhost`` HTTP endpoint, so the version is not fetched over HTTP.
WORKLOAD_VERSION = "22.1.0"


class ArizePhoenixK8SOperatorCharm(ops.CharmBase):
    """Charm the Arize Phoenix workload."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)

        self.framework.observe(self.on[CONTAINER_NAME].pebble_ready, self._on_pebble_ready)
        self.framework.observe(self.on["restart"].action, self._on_restart_action)
        self.framework.observe(self.on.config_changed, self._on_config_changed)
        self.framework.observe(self.on.secret_changed, self._on_secret_changed)
        self.framework.observe(self.on.update_status, self._on_update_status)
        self.framework.observe(
            self.on[PEER_RELATION].relation_changed, self._on_peer_relation_changed
        )
        # The PostgreSQL relation requests a database and reconciles through the
        # same _reconcile entry point when its connection data changes.
        self.postgresql = PostgreSQLRelation(self)
        # The OAuth relation registers the charm as an OAuth2/OIDC client with an
        # identity provider and reconciles through the same _reconcile entry point.
        self.oauth = OAuthRelation(self)
        # The charm-owned deployment secret (signing key + default admin password).
        self.runtime_secrets = RuntimeSecrets(self)
        self.container = self.unit.get_container(CONTAINER_NAME)

    def _port(self) -> int:
        return int(self.config.get(CONFIG_PORT_KEY) or DEFAULT_PHOENIX_PORT)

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
        db_url = self.postgresql.database_url()
        if db_url:
            environment["PHOENIX_SQL_DATABASE_URL"] = db_url
        elif not self.postgresql.is_related():
            # No database relation: drop any previously configured URL. A related
            # database whose credentials are not ready yet keeps the previous URL,
            # so Phoenix never silently switches back to SQLite (and later back to
            # PostgreSQL, losing the intervening writes) while the provider is
            # merely mid-scale-down or publishing credentials.
            environment.pop("PHOENIX_SQL_DATABASE_URL", None)
        # Signing secret and OAuth2 identity-provider settings. Applied after the
        # database URL so a ready relation owns these variables.
        self.runtime_secrets.apply_environment(environment)
        self.oauth.apply_environment(environment)
        service: ops.pebble.ServiceDict = {
            "override": "replace",
            "summary": "Arize Phoenix server",
            "command": current.command if current else DEFAULT_SERVICE_COMMAND,
            "startup": current.startup if current else "enabled",
            "environment": environment,
        }
        # override=replace redefines the whole service, so carry over the runtime
        # metadata the rock layer supplies (the FastAPI extension runs Phoenix as
        # `user: _daemon_` with `working-dir: /app`) or they would be dropped and
        # Phoenix would start as root.
        if current is not None:
            for attr, key in (
                ("user", "user"),
                ("user_id", "user-id"),
                ("group", "group"),
                ("group_id", "group-id"),
                ("working_dir", "working-dir"),
                ("requires", "requires"),
                ("after", "after"),
                ("before", "before"),
            ):
                if (value := getattr(current, attr)) not in (None, ""):
                    service[key] = value
        return {
            "services": {SERVICE_NAME: service},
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
        """Handle pebble-ready — apply the runtime layer and start the workload."""
        self._configure_workload(
            "starting Phoenix workload", set_version=True, recover_on_timeout=False
        )

    def _set_workload_version(self) -> None:
        """Report the Phoenix release version as the unit's workload version."""
        self.unit.set_workload_version(WORKLOAD_VERSION)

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

    def _on_secret_changed(self, event: ops.SecretChangedEvent) -> None:
        """Handle secret-changed — refresh settings when credentials rotate.

        PostgreSQL may rotate a password in the ``secret-user`` secret without
        triggering a relation-changed event, and the charm's own ``phoenix-secret``
        may be rotated by an operator. Re-plan so Phoenix picks up the new values.
        """
        self._reconcile()

    def _on_peer_relation_changed(self, event: ops.RelationChangedEvent) -> None:
        """Handle peer-relation-changed — the leader may have published the secret ID.

        A non-leader that started before the leader created the deployment secret
        waits for it; once the leader writes the secret ID into the peer databag
        (or the secret is otherwise granted), this event re-reconciles the unit.
        """
        self._reconcile()

    def _on_update_status(self, event: ops.UpdateStatusEvent) -> None:
        """Handle update-status — recover a unit stuck blocked or waiting.

        If a reconfiguration times out (e.g. Phoenix is still running database
        migrations past the readiness window), the unit is left blocked. A
        non-leader that starts before the deployment secret exists is left
        waiting. Once the workload has come up or the secret is available, an
        update-status re-reconciles and returns the unit to active without
        waiting for an unrelated event. Only an inactive unit is re-reconciled:
        a healthy unit needs no replanning here.
        """
        if self.container.can_connect() and isinstance(
            self.unit.status, (ops.BlockedStatus, ops.WaitingStatus)
        ):
            self._reconcile()

    def _publish_oauth_client_config(self) -> bool:
        """Publish the OAuth client registration; block on an invalid one.

        Returns:
            True when the registration published (or had nothing to publish),
            False when the client configuration was rejected and the unit was
            left blocked.
        """
        try:
            self.oauth.publish_client_config()
        except ClientConfigError as exc:
            logger.error("Invalid OAuth client configuration: %s", exc)
            self.unit.status = ops.BlockedStatus("invalid OAuth client configuration")
            return False
        return True

    def _configure_workload(
        self,
        maintenance_message: str,
        *,
        set_version: bool = False,
        recover_on_timeout: bool = True,
    ) -> None:
        """Re-plan the Pebble layer and wait for the workload to become ready.

        Publishes the OAuth client registration, resolves any blocking or waiting
        condition, then applies the runtime layer and waits for readiness. On a
        readiness timeout the unit is left blocked (so a later update-status can
        recover it) unless ``recover_on_timeout`` is False, in which case the
        timeout propagates — used by pebble-ready, where a hook error is retried
        by Juju.
        """
        self.unit.status = ops.MaintenanceStatus(maintenance_message)
        self._reconcile_ports()
        if not self._publish_oauth_client_config():
            return
        if reason := self.oauth.blocked_reason():
            self.unit.status = ops.BlockedStatus(reason)
            return
        if reason := self.runtime_secrets.wait_reason():
            self.unit.status = ops.WaitingStatus(reason)
            return
        self.container.add_layer(RUNTIME_LAYER_NAME, self._pebble_layer(), combine=True)
        self.container.replan()  # Starts the service (startup is enabled in the rock layer).
        try:
            self.wait_for_ready()
        except RuntimeError:
            if not recover_on_timeout:
                raise
            self.unit.status = ops.BlockedStatus(
                "Phoenix workload failed to become ready after reconfiguration"
            )
            return
        if set_version:
            self._set_workload_version()
        self.unit.status = ops.ActiveStatus()

    def _reconcile(self) -> None:
        """Re-plan the Pebble layer after config/relation/secret changes.

        Puts the unit in maintenance while the workload restarts and only
        returns to active once the readiness check passes again.
        """
        if not self.container.can_connect():
            return
        self._configure_workload("reconfiguring Phoenix workload")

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
