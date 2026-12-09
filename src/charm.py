#!/usr/bin/env python3
# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Charm the Arize Phoenix workload."""

import logging
import secrets
import time
from collections.abc import Mapping
from urllib.parse import quote, urlsplit

import ops

# A standalone module for workload-specific logic (no charming concerns):
import arize_phoenix

# The `oauth` relation serves an OpenID Connect identity provider (mirroring the
# Charmed Superset operator's Google authn/authz). An
# `oauth-external-idp-integrator` charm relates here and exchanges the client
# registration, publishing the OAuth2 client credentials and the issuer.
from relations.oauth import OAUTH_SCOPE, ClientConfigError, OAuthRelation

logger = logging.getLogger(__name__)

CONTAINER_NAME = "phoenix"  # Name of the workload container, matches charmcraft.yaml.
# The rock (rock/rockcraft.yaml) ships a Pebble layer that runs Phoenix. The
# fastapi-framework extension names that service "fastapi".
SERVICE_NAME = "fastapi"
CHECK_NAME = "phoenix-ready"  # Name of the Pebble readiness check we add.
DATABASE_RELATION = "postgresql"
# Peer relation used to coordinate units (see peers in charmcraft.yaml). The
# leader records the ID of the charm-owned deployment secret in its application
# databag so a non-leader that starts first can still read the shared key.
PEER_RELATION = "peer"
PEER_SECRET_ID_FIELD = "secret-id"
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
# OAuth2 / single sign-on configuration.
CONFIG_PHOENIX_SECRET = "phoenix-secret"
CONFIG_PUBLIC_URL = "phoenix-public-url"
CONFIG_IDP_DISPLAY = "oauth2-idp-display-name"
CONFIG_ALLOW_SIGNUP = "oauth2-allow-signup"
CONFIG_AUTO_LOGIN = "oauth2-auto-login"
CONFIG_ALLOWED_GROUPS = "oauth2-allowed-groups"
CONFIG_ROLE_ATTR = "oauth2-role-attribute-path"
CONFIG_ROLE_MAPPING = "oauth2-role-mapping"
# Phoenix keys all OAuth2 IDP settings by an arbitrary provider identifier: the
# workload reads `PHOENIX_OAUTH2_<IDP>_*`. We register the related provider under
# the identifier "sso" and give it a human-friendly display name via config.
OAUTH_IDP = "sso"
# A Juju secret owned by the charm (application-scoped) that holds the
# PHOENIX_SECRET (JWT signing) value and the generated default admin password
# (PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD). It is created once by the leader and
# read by every unit; see _deployment_secret.
DEPLOYMENT_SECRET_LABEL = "phoenix-secret"
# Phoenix applies this on the default `admin@localhost` account. We always set a
# strong generated value so the default `admin` password never survives startup.
ADMIN_PASSWORD_ENV = "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD"
# Environment variables the charm manages for Phoenix authentication. Dropped
# all at once so a departed or half-configured `oauth` relation never leaves a
# stale variable behind.
PHOENIX_OAUTH2_PREFIX = f"PHOENIX_OAUTH2_{OAUTH_IDP.upper()}"
AUTH_ENV_KEYS = (
    "PHOENIX_ENABLE_AUTH",
    "PHOENIX_SECRET",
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
# Fallback command/startup used before the rock's plan is visible (normally the
# plan is always available when we connect to Pebble).
DEFAULT_SERVICE_COMMAND = "/bin/python3 -m phoenix.server.main serve"
# The workload's release version, reported as the Juju workload version. Keep in
# sync with the ``arize-phoenix==...`` pin in rock/pyproject.toml (and the rock's
# ``version``). The charm runs in the operator container and cannot reach the
# workload's ``localhost`` HTTP endpoint, so the version is not fetched over HTTP.
WORKLOAD_VERSION = "22.1.0"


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
        self.framework.observe(self.on.update_status, self._on_update_status)
        self.framework.observe(
            self.on[PEER_RELATION].relation_changed, self._on_peer_relation_changed
        )
        # The OAuth relation registers the charm as an OAuth2/OIDC client with an
        # identity provider and reconciles through the same _reconcile entry point.
        self.oauth = OAuthRelation(self)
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
        elif not self._database_is_related():
            # No database relation: drop any previously configured URL. A related
            # database whose credentials are not ready yet keeps the previous URL,
            # so Phoenix never silently switches back to SQLite (and later back to
            # PostgreSQL, losing the intervening writes) while the provider is
            # merely mid-scale-down or publishing credentials.
            environment.pop("PHOENIX_SQL_DATABASE_URL", None)
        # Authentication and OAuth2 identity-provider settings. Applied after the
        # database URL so a ready relation owns these variables.
        self._apply_auth_environment(environment)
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
        """Handle pebble-ready event."""
        self.unit.status = ops.MaintenanceStatus("starting Phoenix workload")
        self._reconcile_ports()
        if not self._publish_oauth_client_config():
            return
        reason = self._oauth_blocked_reason()
        if reason:
            self.unit.status = ops.BlockedStatus(reason)
            return
        reason = self._deployment_secret_wait_reason()
        if reason:
            self.unit.status = ops.WaitingStatus(reason)
            return
        self.container.add_layer(RUNTIME_LAYER_NAME, self._pebble_layer(), combine=True)
        self.container.replan()  # Starts the service (startup is enabled in the rock layer).
        self.wait_for_ready()
        self._set_workload_version()
        self.unit.status = ops.ActiveStatus()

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

    def _oauth_scope(self) -> str:
        """Return the OAuth2 scopes requested from the identity provider."""
        scope = OAUTH_SCOPE
        if self.config.get(CONFIG_ALLOWED_GROUPS):
            # Phoenix needs the provider to surface a `groups` claim to enforce
            # group-based access control.
            scope += " groups"
        return scope

    def _oauth_blocked_reason(self) -> str | None:
        """Return a blocking status message, or None when OAuth can proceed.

        An active `oauth` relation requires an HTTPS public URL to build the
        redirect URI and the CSRF trusted origin (Phoenix needs those before it
        can serve OAuth logins). An HTTP origin is refused: an identity provider
        will not redirect a browser back to a callback over plain HTTP.
        """
        if not self.oauth.is_related():
            return None
        public_url = self._public_url()
        if not public_url:
            return "OAuth requires an HTTPS public URL (set phoenix-public-url)"
        if not self._is_https_origin(public_url):
            return "OAuth requires an HTTPS public URL (set phoenix-public-url)"
        return None

    def _public_url(self) -> str | None:
        """Return the configured external origin (trailing slash stripped)."""
        url = self.config.get(CONFIG_PUBLIC_URL)
        if not url:
            return None
        return str(url).rstrip("/")

    @staticmethod
    def _is_https_origin(url: str) -> bool:
        """Return whether ``url`` is an HTTPS origin with a non-empty host.

        An OAuth callback must travel back to the browser over TLS, so both the
        scheme (``https``) and a real hostname are required. A scheme check alone
        would accept ``https://`` (no host) or a bare ``https://userinfo``, which
        still leaks the callback over an unencrypted or unexpected origin.
        """
        parsed = urlsplit(url)
        return parsed.scheme == "https" and bool(parsed.hostname)

    def _apply_auth_environment(self, environment: dict[str, str]) -> None:
        """Add or drop the Phoenix authentication/OAuth2 environment variables.

        Auth-related variables are removed first, so a departed or half-configured
        `oauth` relation never leaves stale settings merged back in. Phoenix only
        runs with authentication enabled once the provider has published complete
        credentials.

        The ``PHOENIX_SECRET`` signing value is applied *regardless* of the OAuth
        relation: Phoenix consumes it for saved-credential encryption too, so
        removing an OAuth relation must not rotate the key by dropping it. The
        default admin password is likewise always applied, so the built-in
        ``admin@localhost`` account never keeps the upstream ``admin`` password.
        """
        for key in AUTH_ENV_KEYS:
            environment.pop(key, None)
        secret = self._phoenix_secret_value()
        if secret:
            environment["PHOENIX_SECRET"] = secret
        admin_password = self._admin_password_value()
        if admin_password:
            environment[ADMIN_PASSWORD_ENV] = admin_password
        provider = self.oauth.provider_info()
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
            self.config.get(CONFIG_IDP_DISPLAY) or "Single Sign-On"
        )
        environment[f"{p}_ALLOW_SIGN_UP"] = (
            "True" if self.config.get(CONFIG_ALLOW_SIGNUP) else "False"
        )
        environment[f"{p}_AUTO_LOGIN"] = "True" if self.config.get(CONFIG_AUTO_LOGIN) else "False"
        groups = self.config.get(CONFIG_ALLOWED_GROUPS)
        if groups:
            environment[f"{p}_SCOPES"] = "groups"
            environment[f"{p}_GROUPS_ATTRIBUTE_PATH"] = "groups"
            environment[f"{p}_ALLOWED_GROUPS"] = str(groups)
        role_path = self.config.get(CONFIG_ROLE_ATTR)
        if role_path:
            environment[f"{p}_ROLE_ATTRIBUTE_PATH"] = str(role_path)
            role_mapping = self.config.get(CONFIG_ROLE_MAPPING)
            if role_mapping:
                environment[f"{p}_ROLE_MAPPING"] = str(role_mapping)
        public_url = self._public_url()
        if public_url:
            environment["PHOENIX_CSRF_TRUSTED_ORIGINS"] = public_url
            # Phoenix builds the OAuth2 callback (redirect URI) from PHOENIX_ROOT_URL
            # when set, otherwise from the incoming request's pod address. Point it at
            # the public origin so the runtime callback matches the redirect URI we
            # registered with the identity provider.
            environment["PHOENIX_ROOT_URL"] = public_url

    def _phoenix_secret_value(self) -> str | None:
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

    def _admin_password_value(self) -> str | None:
        """Return the generated default admin password, or None while unavailable."""
        secret = self._deployment_secret()
        if secret is None:
            return None
        return secret.get_content().get("admin-password")

    def _deployment_secret_wait_reason(self) -> str | None:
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
        if not self.unit.is_leader():
            return None
        secret = self.app.add_secret(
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
            return self.model.get_secret(label=DEPLOYMENT_SECRET_LABEL)
        except ops.SecretNotFoundError:
            pass
        secret_id = self._peer_secret_id()
        if secret_id is not None:
            try:
                return self.model.get_secret(id=secret_id)
            except ops.SecretNotFoundError:
                logger.warning("peer-referenced deployment secret '%s' is gone", secret_id)
        return None

    def _peer_secret_id(self) -> str | None:
        """Return the deployment secret ID the leader published to the peer databag."""
        for relation in self.model.relations[PEER_RELATION]:
            if secret_id := relation.data[relation.app].get(PEER_SECRET_ID_FIELD):
                return secret_id
        return None

    def _relay_secret_id(self, secret_id: str) -> None:
        """Publish the deployment secret ID in the peer application databag."""
        for relation in self.model.relations[PEER_RELATION]:
            if relation.data[relation.app].get(PEER_SECRET_ID_FIELD) != secret_id:
                relation.data[relation.app][PEER_SECRET_ID_FIELD] = secret_id

    def _configured_signing_secret(self) -> str | None:
        """Resolve the operator-provided ``phoenix-secret`` config (a Juju secret).

        ``phoenix-secret`` is a secret-typed config option whose value is a secret
        ID; reading it here keeps the signing key out of plain ``juju config``
        output. The secret content may hold the key under any single entry, or
        under the conventional ``secret``/``value`` key.
        """
        secret_id = self.config.get(CONFIG_PHOENIX_SECRET)
        if not secret_id:
            return None
        try:
            content = self.model.get_secret(id=str(secret_id)).get_content(refresh=True)
        except ops.SecretNotFoundError:
            logger.error(
                "configured %s secret '%s' does not exist", CONFIG_PHOENIX_SECRET, secret_id
            )
            return None
        return _secret_content_value(content)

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
        if not self._publish_oauth_client_config():
            return
        reason = self._oauth_blocked_reason()
        if reason:
            self.unit.status = ops.BlockedStatus(reason)
            return
        reason = self._deployment_secret_wait_reason()
        if reason:
            self.unit.status = ops.WaitingStatus(reason)
            return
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

    def _database_is_related(self) -> bool:
        """Return whether a PostgreSQL application relation is currently joined."""
        return any(
            relation.app is not None for relation in self.model.relations[DATABASE_RELATION]
        )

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
