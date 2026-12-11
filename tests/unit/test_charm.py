# Copyright 2026 Canonical
# See LICENSE file for licensing details.
#
# To learn more about testing, see https://canonical.com/juju/docs/ops/latest/explanation/testing/

import dataclasses
import json

import ops
import pytest
from ops import testing

from charm import CHECK_NAME, CONTAINER_NAME, SERVICE_NAME, ArizePhoenixK8SOperatorCharm
from relations.postgresql import DATABASE_NAME, DATABASE_RELATION
from runtime_secrets import ADMIN_PASSWORD_ENV, PEER_RELATION, PEER_SECRET_ID_FIELD

PHOENIX_PORT = 6006

# A minimal Pebble layer for our testing.Container objects.
# The real container image is the phoenix rock, which ships a Pebble layer
# running `python3 -m phoenix.server.main serve`; the charm merges the runtime
# environment and a readiness check on top of that service.
MOCK_LAYER = ops.pebble.Layer(
    {
        "services": {
            SERVICE_NAME: {
                "override": "merge",
                "command": "python3 -m phoenix.server.main serve",
                "startup": "enabled",
            }
        },
        "checks": {
            CHECK_NAME: {
                "override": "replace",
                "level": "ready",
                "threshold": 3,
                "startup": "enabled",
                "http": {
                    "url": "http://localhost:6006/arize_phoenix_version",
                },
            }
        },
    }
)


def make_container(check_status: ops.pebble.CheckStatus) -> testing.Container:
    """Build a test container with the given check status."""
    check_in = testing.CheckInfo(
        CHECK_NAME,
        level=ops.pebble.CheckLevel.READY,
        status=check_status,
    )
    return testing.Container(
        CONTAINER_NAME,
        can_connect=True,
        layers={"base": MOCK_LAYER},
        # The service is already running so a subsequent reconcile (e.g. from a
        # config/database change) finds the workload ready and returns to active.
        service_statuses={SERVICE_NAME: ops.pebble.ServiceStatus.ACTIVE},
        check_infos={check_in},
    )


# The `oauth` interface (charmlibs.interfaces.oauth) requires the provider to
# publish its discovery endpoints up front and to deliver the client credentials
# later (client secret in a Juju Secret referenced by client_secret_id).
OAUTH_CLIENT_SECRET = "google-client-secret"
OAUTH_CLIENT_SECRET_ID = "secret:oauth-client-secret"
OAUTH_PROVIDER_ENDPOINTS = {
    "issuer_url": "https://accounts.google.com",
    "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
    "token_endpoint": "https://oauth2.googleapis.com/token",
    "introspection_endpoint": "https://oauth2.googleapis.com/tokeninfo",
    "userinfo_endpoint": "https://openidconnect.googleapis.com/v1/userinfo",
    "jwks_endpoint": "https://www.googleapis.com/oauth2/v3/certs",
    "scope": "openid email profile",
}


def make_oauth_relation(ready: bool = True) -> testing.Relation:
    """Build an `oauth` relation, populated like an identity provider would."""
    remote_app_data = dict(OAUTH_PROVIDER_ENDPOINTS)
    if ready:
        remote_app_data["client_id"] = "google-client-id"
        remote_app_data["client_secret_id"] = OAUTH_CLIENT_SECRET_ID
    return testing.Relation(
        endpoint="oauth",
        interface="oauth",
        remote_app_data=remote_app_data,
    )


def make_oauth_secret() -> testing.Secret:
    """Build the Juju Secret that carries the provider's client secret."""
    return testing.Secret(
        id=OAUTH_CLIENT_SECRET_ID,
        tracked_content={"secret": OAUTH_CLIENT_SECRET},
    )


def oauth_env_prefix() -> str:
    """Return the env-var prefix Phoenix uses for the configured OAuth2 provider."""
    return "PHOENIX_OAUTH2_SSO"


def test_pebble_ready():
    """Test that the charm has the correct state after handling the pebble-ready event."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    # The leader generates the deployment secret; a single-unit deployment is the leader.
    state_in = testing.State(containers={container_in}, leader=True)

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    assert container_out.service_statuses[SERVICE_NAME] == ops.pebble.ServiceStatus.ACTIVE
    assert state_out.workload_version == "22.1.0"
    assert state_out.unit_status == testing.ActiveStatus()
    assert testing.TCPPort(PHOENIX_PORT) in state_out.opened_ports


def test_pebble_ready_service_not_ready(monkeypatch: pytest.MonkeyPatch):
    """Test that the charm raises an error if the workload isn't ready after Pebble starts it."""
    # Arrange:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.DOWN)
    state_in = testing.State(containers={container_in}, leader=True)

    # Act & assert:
    with pytest.raises(testing.errors.UncaughtCharmError):
        ctx.run(ctx.on.pebble_ready(container_in), state_in)


def test_restart_action():
    """Test that the restart action starts the service and leaves the unit active."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    check_in = testing.CheckInfo(
        CHECK_NAME,
        level=ops.pebble.CheckLevel.READY,
        status=ops.pebble.CheckStatus.UP,  # Simulate the Pebble check passing.
    )
    container_in = testing.Container(
        CONTAINER_NAME,
        can_connect=True,
        layers={"base": MOCK_LAYER},
        service_statuses={SERVICE_NAME: ops.pebble.ServiceStatus.INACTIVE},
        check_infos={check_in},
    )
    state_in = testing.State(containers={container_in})

    # Act:
    state_out = ctx.run(ctx.on.action("restart"), state_in)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    assert container_out.service_statuses[SERVICE_NAME] == ops.pebble.ServiceStatus.ACTIVE
    assert state_out.unit_status == testing.ActiveStatus()


def test_restart_action_service_not_ready(monkeypatch: pytest.MonkeyPatch):
    """Test that the charm raises an error if the workload isn't ready after the restart."""
    # Arrange:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    check_in = testing.CheckInfo(
        CHECK_NAME,
        level=ops.pebble.CheckLevel.READY,
        status=ops.pebble.CheckStatus.DOWN,  # Simulate the Pebble check failing.
    )
    container_in = testing.Container(
        CONTAINER_NAME,
        can_connect=True,
        layers={"base": MOCK_LAYER},
        service_statuses={SERVICE_NAME: ops.pebble.ServiceStatus.INACTIVE},
        check_infos={check_in},
    )
    state_in = testing.State(containers={container_in})

    # Act & assert:
    with pytest.raises(testing.errors.UncaughtCharmError):
        ctx.run(ctx.on.action("restart"), state_in)


def test_restart_action_container_not_ready():
    """Test that the restart action fails when the container can't be reached."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = testing.Container(CONTAINER_NAME, can_connect=False)
    state_in = testing.State(containers={container_in})

    # Act & assert:
    with pytest.raises(testing.ActionFailed) as exc_info:
        ctx.run(ctx.on.action("restart"), state_in)
    assert exc_info.value.message == "cannot connect to workload container"
    # 'isinstance' rather than 'is not None': ops annotates 'state' with a fallback stub
    # that static type checkers can't see through, so narrowing it here keeps them happy.
    assert isinstance(exc_info.value.state, testing.State)
    assert exc_info.value.state.unit_status == testing.WaitingStatus(
        "waiting for workload container"
    )


def test_config_changed_updates_environment():
    """Test that config-changed replans the layer and opens the new port."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    state_in = testing.State(
        containers={container_in},
        config={"phoenix-port": 7000},
        opened_ports={testing.TCPPort(PHOENIX_PORT)},  # Simulate the default port being open.
        leader=True,
    )

    # Act:
    state_out = ctx.run(ctx.on.config_changed(), state_in)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    plan = container_out.plan
    service = plan.services[SERVICE_NAME]
    assert service.environment["PHOENIX_PORT"] == "7000"
    # The old port is closed and the new one is opened (set_ports replaces the set).
    assert testing.TCPPort(PHOENIX_PORT) not in state_out.opened_ports
    assert testing.TCPPort(7000) in state_out.opened_ports


def test_database_relation_sets_environment():
    """Test that a ready database relation sets PHOENIX_SQL_DATABASE_URL."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    app_relation_data = {
        "database": "phoenix",
        "endpoints": "postgresql:5432",
        "username": "phoenix-user",
        "password": "phoenix-password",
    }
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data=app_relation_data,
    )
    state_in = testing.State(containers={container_in}, relations={relation}, leader=True)

    # Act:
    state_out = ctx.run(ctx.on.relation_changed(relation), state_in)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    plan = container_out.plan
    service = plan.services[SERVICE_NAME]
    assert service.environment["PHOENIX_SQL_DATABASE_URL"] == (
        "postgresql://phoenix-user:phoenix-password@postgresql:5432/phoenix"
    )


def test_database_relation_not_ready_no_environment():
    """Test that an empty database relation does not set PHOENIX_SQL_DATABASE_URL."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data={},  # Relation exists but the backend has not populated data yet.
    )
    state_in = testing.State(containers={container_in}, relations={relation}, leader=True)

    # Act:
    state_out = ctx.run(ctx.on.relation_changed(relation), state_in)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    plan = container_out.plan
    service = plan.services[SERVICE_NAME]
    assert "PHOENIX_SQL_DATABASE_URL" not in service.environment


def test_database_request_written_by_leader_on_relation_created():
    """Test that the leader requests the database when the relation is created."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
    )
    state_in = testing.State(containers={container_in}, relations={relation}, leader=True)

    # Act:
    state_out = ctx.run(ctx.on.relation_created(relation), state_in)

    # Assert:
    relation_out = state_out.get_relations(DATABASE_RELATION)[0]
    assert relation_out.local_app_data["database"] == DATABASE_NAME


def test_database_request_not_written_by_non_leader():
    """Test that a non-leader unit does not write the database request."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
    )
    state_in = testing.State(containers={container_in}, relations={relation}, leader=False)

    # Act:
    state_out = ctx.run(ctx.on.relation_created(relation), state_in)

    # Assert:
    relation_out = state_out.get_relations(DATABASE_RELATION)[0]
    assert "database" not in relation_out.local_app_data


def test_database_relation_incomplete_data_no_environment():
    """Test that a partially populated relation does not produce an invalid URL."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    # The relation names a database but has not provided endpoints or credentials yet.
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data={"database": "phoenix"},
    )
    state_in = testing.State(containers={container_in}, relations={relation}, leader=True)

    # Act:
    state_out = ctx.run(ctx.on.relation_changed(relation), state_in)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    plan = container_out.plan
    service = plan.services[SERVICE_NAME]
    assert "PHOENIX_SQL_DATABASE_URL" not in service.environment


def test_database_relation_missing_credentials_no_environment():
    """Test that endpoints without credentials do not produce an invalid URL."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    # An endpoint is present but the credentials have not been shared yet.
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data={"database": "phoenix", "endpoints": "postgresql:5432"},
    )
    state_in = testing.State(containers={container_in}, relations={relation}, leader=True)

    # Act:
    state_out = ctx.run(ctx.on.relation_changed(relation), state_in)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    plan = container_out.plan
    service = plan.services[SERVICE_NAME]
    assert "PHOENIX_SQL_DATABASE_URL" not in service.environment


def test_database_relation_secret_credentials_environment():
    """Test that a relation providing credentials in a Juju secret sets the DB URL."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    secret = testing.Secret(
        id="secret:postgresql-user",
        tracked_content={"username": "phoenix-user", "password": "phoenix-password"},
    )
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data={
            "database": "phoenix",
            "endpoints": "postgresql:5432",
            "secret-user": secret.id,
        },
    )
    state_in = testing.State(
        containers={container_in}, relations={relation}, secrets={secret}, leader=True
    )

    # Act:
    state_out = ctx.run(ctx.on.relation_changed(relation), state_in)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    plan = container_out.plan
    service = plan.services[SERVICE_NAME]
    assert service.environment["PHOENIX_SQL_DATABASE_URL"] == (
        "postgresql://phoenix-user:phoenix-password@postgresql:5432/phoenix"
    )


def test_database_relation_broken_removes_environment():
    """Test that removing the database relation drops PHOENIX_SQL_DATABASE_URL."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    app_relation_data = {
        "database": "phoenix",
        "endpoints": "postgresql:5432",
        "username": "phoenix-user",
        "password": "phoenix-password",
    }
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data=app_relation_data,
    )
    state_in = testing.State(containers={container_in}, relations={relation}, leader=True)

    # Act — first make sure the URL is set while the relation is up:
    state_when_joined = ctx.run(ctx.on.relation_changed(relation), state_in)
    plan_when_joined = state_when_joined.get_container(container_in.name).plan
    assert plan_when_joined.services[SERVICE_NAME].environment["PHOENIX_SQL_DATABASE_URL"] == (
        "postgresql://phoenix-user:phoenix-password@postgresql:5432/phoenix"
    )

    # Act — then break the relation:
    relation_joined = state_when_joined.get_relations(DATABASE_RELATION)[0]
    state_out = ctx.run(ctx.on.relation_broken(relation_joined), state_when_joined)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    plan = container_out.plan
    service = plan.services[SERVICE_NAME]
    assert service.environment["PHOENIX_PORT"] == str(PHOENIX_PORT)
    assert "PHOENIX_SQL_DATABASE_URL" not in service.environment


def test_pebble_ready_then_config_changed_reapplies_layer(monkeypatch: pytest.MonkeyPatch):
    """Re-applying the charm layer on a later event must not collide with the existing one."""
    # Arrange:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    state_in = testing.State(containers={container_in}, leader=True)

    # Act:
    state_after_ready = ctx.run(ctx.on.pebble_ready(container_in), state_in)
    state_after_config = ctx.run(ctx.on.config_changed(), state_after_ready)

    # Assert:
    container_out = state_after_config.get_container(container_in.name)
    plan = container_out.plan
    assert plan.services[SERVICE_NAME].environment["PHOENIX_PORT"] == str(PHOENIX_PORT)
    assert container_out.service_statuses[SERVICE_NAME] == ops.pebble.ServiceStatus.ACTIVE


def test_database_url_percent_encodes_credentials():
    """Test that the connection URL percent-encodes username, password and database."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data={
            "database": "phoenix",
            "endpoints": "postgresql:5432",
            "username": "user@x",
            "password": "p@ss/w:rd",
        },
    )
    state_in = testing.State(containers={container_in}, relations={relation}, leader=True)

    # Act:
    state_out = ctx.run(ctx.on.relation_changed(relation), state_in)

    # Assert:
    plan = state_out.get_container(container_in.name).plan
    assert plan.services[SERVICE_NAME].environment["PHOENIX_SQL_DATABASE_URL"] == (
        "postgresql://user%40x:p%40ss%2Fw%3Ard@postgresql:5432/phoenix"
    )


def test_secret_changed_refreshes_database_credentials():
    """Test that rotating the provider secret re-plans with the new credentials."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    secret = testing.Secret(
        id="secret:postgresql-user",
        tracked_content={"username": "phoenix-user", "password": "new@password"},
    )
    relation = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data={
            "database": "phoenix",
            "endpoints": "postgresql:5432",
            "secret-user": secret.id,
        },
    )
    state_in = testing.State(
        containers={container_in}, relations={relation}, secrets={secret}, leader=True
    )

    # Act:
    state_out = ctx.run(ctx.on.secret_changed(secret), state_in)

    # Assert:
    plan = state_out.get_container(container_in.name).plan
    assert plan.services[SERVICE_NAME].environment["PHOENIX_SQL_DATABASE_URL"] == (
        "postgresql://phoenix-user:new%40password@postgresql:5432/phoenix"
    )


def test_oauth_relation_sets_auth_environment():
    """A ready oauth relation plus a public URL enables Phoenix auth with OAuth."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = make_oauth_relation()
    secret = make_oauth_secret()
    state_in = testing.State(
        containers={container_in},
        relations={relation},
        secrets={secret},
        leader=True,
        config={"phoenix-public-url": "https://phoenix.example.com"},
    )

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    plan = state_out.get_container(container_in.name).plan
    env = plan.services[SERVICE_NAME].environment
    p = oauth_env_prefix()
    assert env["PHOENIX_ENABLE_AUTH"] == "True"
    # A strong signing secret is generated and persisted for the deployment.
    assert len(env["PHOENIX_SECRET"]) >= 32
    assert env[f"{p}_CLIENT_ID"] == "google-client-id"
    assert env[f"{p}_CLIENT_SECRET"] == "google-client-secret"
    assert env[f"{p}_OIDC_CONFIG_URL"] == (
        "https://accounts.google.com/.well-known/openid-configuration"
    )
    assert env[f"{p}_DISPLAY_NAME"] == "Single Sign-On"
    assert env[f"{p}_ALLOW_SIGN_UP"] == "False"
    assert env[f"{p}_AUTO_LOGIN"] == "True"
    assert env["PHOENIX_CSRF_TRUSTED_ORIGINS"] == "https://phoenix.example.com"
    assert env["PHOENIX_ROOT_URL"] == "https://phoenix.example.com"
    assert state_out.unit_status == testing.ActiveStatus()


def test_oauth_relation_without_public_url_blocks():
    """An oauth relation without a public URL leaves the unit blocked."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = make_oauth_relation()
    state_in = testing.State(containers={container_in}, relations={relation})

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    assert state_out.unit_status == testing.BlockedStatus(
        "OAuth requires an HTTPS public URL (set phoenix-public-url)"
    )


def test_oauth_blocks_on_http_public_url():
    """An oauth relation with an HTTP (not HTTPS) public URL leaves the unit blocked."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = make_oauth_relation()
    state_in = testing.State(
        containers={container_in},
        relations={relation},
        config={"phoenix-public-url": "http://phoenix.example.com"},
    )

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    assert state_out.unit_status == testing.BlockedStatus(
        "OAuth requires an HTTPS public URL (set phoenix-public-url)"
    )


def test_oauth_relation_not_ready_no_auth_environment():
    """A relation that has not yet published credentials does not enable auth."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = make_oauth_relation(ready=False)
    state_in = testing.State(
        containers={container_in},
        relations={relation},
        leader=True,
        config={"phoenix-public-url": "https://phoenix.example.com"},
    )

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    plan = state_out.get_container(container_in.name).plan
    env = plan.services[SERVICE_NAME].environment
    assert "PHOENIX_ENABLE_AUTH" not in env
    p = oauth_env_prefix()
    assert f"{p}_CLIENT_ID" not in env
    # The signing secret is applied independently of OAuth readiness.
    assert "PHOENIX_SECRET" in env


def test_oauth_relation_publishes_redirect_uri():
    """The charm publishes its OAuth request once a public URL is configured."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = make_oauth_relation()
    secret = make_oauth_secret()
    state_in = testing.State(
        containers={container_in},
        relations={relation},
        secrets={secret},
        leader=True,
        config={"phoenix-public-url": "https://phoenix.example.com"},
    )

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    relation_out = state_out.get_relations("oauth")[0]
    assert relation_out.local_app_data["redirect_uri"] == (
        "https://phoenix.example.com/oauth2/sso/tokens"
    )
    assert json.loads(relation_out.local_app_data["grant_types"]) == ["authorization_code"]
    assert "openid email profile" in relation_out.local_app_data["scope"]
    # The requirer schema also demands these fields.
    assert json.loads(relation_out.local_app_data["audience"]) == []
    assert relation_out.local_app_data["token_endpoint_auth_method"] == "client_secret_basic"


def test_oauth_broken_removes_auth_environment():
    """Breaking the oauth relation drops the auth environment variables."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = make_oauth_relation()
    secret = make_oauth_secret()
    state_in = testing.State(
        containers={container_in},
        relations={relation},
        secrets={secret},
        leader=True,
        config={"phoenix-public-url": "https://phoenix.example.com"},
    )
    state_ready = ctx.run(ctx.on.pebble_ready(container_in), state_in)
    relation_ready = state_ready.get_relations("oauth")[0]

    # Act:
    state_out = ctx.run(ctx.on.relation_broken(relation_ready), state_ready)

    # Assert:
    plan = state_out.get_container(container_in.name).plan
    env = plan.services[SERVICE_NAME].environment
    assert "PHOENIX_ENABLE_AUTH" not in env
    p = oauth_env_prefix()
    assert f"{p}_CLIENT_ID" not in env
    assert "PHOENIX_CSRF_TRUSTED_ORIGINS" not in env
    assert "PHOENIX_ROOT_URL" not in env
    # Non-auth settings are untouched, and the signing secret is retained when
    # OAuth is removed (Phoenix uses it for saved-credential encryption too).
    assert "PHOENIX_SECRET" in env
    assert env["PHOENIX_PORT"] == str(PHOENIX_PORT)


def test_oauth_allowed_groups_sets_group_env():
    """Configuring allowed groups adds the group-scoping environment variables."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    relation = make_oauth_relation()
    secret = make_oauth_secret()
    state_in = testing.State(
        containers={container_in},
        relations={relation},
        secrets={secret},
        leader=True,
        config={
            "phoenix-public-url": "https://phoenix.example.com",
            "oauth2-allowed-groups": "engineering,platform-team",
        },
    )

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    plan = state_out.get_container(container_in.name).plan
    env = plan.services[SERVICE_NAME].environment
    p = oauth_env_prefix()
    assert env[f"{p}_ALLOWED_GROUPS"] == "engineering,platform-team"
    assert env[f"{p}_GROUPS_ATTRIBUTE_PATH"] == "groups"
    assert env[f"{p}_SCOPES"] == "groups"
    # The group scope is part of the published OAuth request.
    relation_out = state_out.get_relations("oauth")[0]
    assert "groups" in relation_out.local_app_data["scope"]


def test_layer_preserves_rock_service_metadata():
    """The charm keeps the rock's user and working-dir when it redefines the service.

    The fastapi-framework extension runs Phoenix as ``user: _daemon_`` with
    ``working-dir: /app``. Because the charm's layer uses ``override: replace``,
    those must be carried over or the workload would start as root in the wrong
    directory (see the runtime-metadata carry-over in ``_pebble_layer``).
    """
    # Arrange — a rock-like layer carrying the non-root runtime identity:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    layer = ops.pebble.Layer(
        {
            "services": {
                SERVICE_NAME: {
                    "override": "replace",
                    "command": "python3 -m phoenix.server.main serve",
                    "startup": "enabled",
                    "user": "_daemon_",
                    "user-id": 584792,
                    "group": "_daemon_",
                    "group-id": 584792,
                    "working-dir": "/app",
                }
            },
            "checks": {
                CHECK_NAME: {
                    "override": "replace",
                    "level": "ready",
                    "threshold": 3,
                    "startup": "enabled",
                    "http": {
                        "url": "http://localhost:6006/arize_phoenix_version",
                    },
                }
            },
        }
    )
    check_in = testing.CheckInfo(
        CHECK_NAME,
        level=ops.pebble.CheckLevel.READY,
        status=ops.pebble.CheckStatus.UP,
    )
    container_in = testing.Container(
        CONTAINER_NAME,
        can_connect=True,
        layers={"base": layer},
        service_statuses={SERVICE_NAME: ops.pebble.ServiceStatus.ACTIVE},
        check_infos={check_in},
    )
    state_in = testing.State(containers={container_in}, leader=True)

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    plan = state_out.get_container(container_in.name).plan
    service = plan.services[SERVICE_NAME]
    assert service.user == "_daemon_"
    assert service.user_id == 584792
    assert service.group == "_daemon_"
    assert service.group_id == 584792
    assert service.working_dir == "/app"


def test_update_status_recovers_blocked_unit(monkeypatch: pytest.MonkeyPatch):
    """update-status brings a unit left blocked by a slow reconfiguration back to active."""
    # Arrange — a workload that is not ready yet leaves the unit blocked:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_down = make_container(ops.pebble.CheckStatus.DOWN)
    state_blocked = ctx.run(
        ctx.on.config_changed(),
        testing.State(containers={container_down}, leader=True),
    )
    assert state_blocked.unit_status == testing.BlockedStatus(
        "Phoenix workload failed to become ready after reconfiguration"
    )

    # Act — the workload comes up, and the next update-status re-reconciles:
    container_up = make_container(ops.pebble.CheckStatus.UP)
    state_out = ctx.run(
        ctx.on.update_status(),
        testing.State(
            containers={container_up},
            unit_status=testing.BlockedStatus(
                "Phoenix workload failed to become ready after reconfiguration"
            ),
            leader=True,
        ),
    )

    # Assert:
    assert state_out.unit_status == testing.ActiveStatus()


def test_update_status_ignores_healthy_unit(monkeypatch: pytest.MonkeyPatch):
    """update-status does not replan a unit that is already active."""
    # Arrange:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    state_in = testing.State(
        containers={container_in},
        unit_status=testing.ActiveStatus(),
    )

    # Act:
    state_out = ctx.run(ctx.on.update_status(), state_in)

    # Assert — status is unchanged (no maintenance/active transition):
    assert state_out.unit_status == testing.ActiveStatus()


def test_non_leader_waits_for_deployment_secret(monkeypatch: pytest.MonkeyPatch):
    """A non-leader without the shared deployment secret waits instead of starting."""
    # Arrange:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    state_in = testing.State(containers={container_in}, leader=False)

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert — no secret yet, so the unit waits for the leader rather than starting
    # with a different (missing) signing key from its peers.
    assert state_out.unit_status == testing.WaitingStatus(
        "waiting for the deployment secret from the leader"
    )


def test_non_leader_resolves_deployment_secret_from_peer(monkeypatch: pytest.MonkeyPatch):
    """A non-leader reads the shared secret via the peer-relayed ID and becomes active."""
    # Arrange:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    secret = testing.Secret(
        id="secret:deployment",
        tracked_content={"secret": "s" * 48, "admin-password": "p" * 32},
    )
    peer = testing.PeerRelation(
        endpoint=PEER_RELATION,
        interface="phoenix-peer",
        local_app_data={PEER_SECRET_ID_FIELD: secret.id},
    )
    state_in = testing.State(
        containers={container_in},
        relations={peer},
        secrets={secret},
        leader=False,
    )

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    assert state_out.unit_status == testing.ActiveStatus()
    env = state_out.get_container(container_in.name).plan.services[SERVICE_NAME].environment
    assert env["PHOENIX_SECRET"] == "s" * 48
    assert env[ADMIN_PASSWORD_ENV] == "p" * 32


def test_leader_relays_deployment_secret_id(monkeypatch: pytest.MonkeyPatch):
    """The leader creates the deployment secret, applies it, and relays its ID to peers."""
    # Arrange:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    peer = testing.PeerRelation(endpoint=PEER_RELATION, interface="phoenix-peer")
    state_in = testing.State(containers={container_in}, relations={peer}, leader=True)

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    assert state_out.unit_status == testing.ActiveStatus()
    peer_out = state_out.get_relations(PEER_RELATION)[0]
    assert peer_out.local_app_data[PEER_SECRET_ID_FIELD].startswith("secret:")
    env = state_out.get_container(container_in.name).plan.services[SERVICE_NAME].environment
    assert len(env["PHOENIX_SECRET"]) >= 32
    assert len(env[ADMIN_PASSWORD_ENV]) >= 32


def test_config_signing_secret_overrides_generated(monkeypatch: pytest.MonkeyPatch):
    """An operator-provided phoenix-secret (Juju secret) replaces the generated key."""
    # Arrange:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    # Secret-typed config values reference a secret ID of the form secret:<20 hex chars>.
    operator_secret_id = "secret:" + "a" * 20
    operator_secret = testing.Secret(
        id=operator_secret_id,
        tracked_content={"secret": "operator-chosen-signing-key"},
    )
    state_in = testing.State(
        containers={container_in},
        config={"phoenix-secret": operator_secret_id},
        secrets={operator_secret},
        leader=True,
    )

    # Act:
    state_out = ctx.run(ctx.on.pebble_ready(container_in), state_in)

    # Assert:
    env = state_out.get_container(container_in.name).plan.services[SERVICE_NAME].environment
    assert env["PHOENIX_SECRET"] == "operator-chosen-signing-key"
    # The default admin password is still generated and applied regardless.
    assert len(env[ADMIN_PASSWORD_ENV]) >= 32


def test_database_relation_partial_update_keeps_previous_url(monkeypatch: pytest.MonkeyPatch):
    """An unready (but still joined) database relation keeps the previous URL."""
    # Arrange:
    monkeypatch.setattr("charm.time.sleep", lambda _: None)  # Do not actually sleep.
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    ready = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data={
            "database": "phoenix",
            "endpoints": "postgresql:5432",
            "username": "phoenix-user",
            "password": "phoenix-password",
        },
        id=1,
    )
    state_ready = ctx.run(
        ctx.on.relation_changed(ready),
        testing.State(containers={container_in}, relations={ready}, leader=True),
    )
    env = state_ready.get_container(container_in.name).plan.services[SERVICE_NAME].environment
    assert env["PHOENIX_SQL_DATABASE_URL"] == (
        "postgresql://phoenix-user:phoenix-password@postgresql:5432/phoenix"
    )

    # Act — the provider's credentials become temporarily unavailable, but the
    # relation is still joined, so the previous URL must be kept (never dropped
    # back to SQLite, which would strand the intervening writes).
    partial = testing.Relation(
        endpoint=DATABASE_RELATION,
        interface="postgresql_client",
        remote_app_data={"database": "phoenix"},
        id=1,
    )
    state_out = ctx.run(
        ctx.on.relation_changed(partial),
        dataclasses.replace(state_ready, relations=frozenset({partial})),
    )

    # Assert:
    env = state_out.get_container(container_in.name).plan.services[SERVICE_NAME].environment
    assert env["PHOENIX_SQL_DATABASE_URL"] == (
        "postgresql://phoenix-user:phoenix-password@postgresql:5432/phoenix"
    )
