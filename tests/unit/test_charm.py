# Copyright 2026 Canonical
# See LICENSE file for licensing details.
#
# To learn more about testing, see https://canonical.com/juju/docs/ops/latest/explanation/testing/

import ops
import pytest
from ops import testing

from charm import (
    CHECK_NAME,
    CONTAINER_NAME,
    DATABASE_NAME,
    DATABASE_RELATION,
    SERVICE_NAME,
    ArizePhoenixK8SOperatorCharm,
)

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


def mock_get_version(*args, **kwargs):
    """Get a mock version string without executing the workload code."""
    return "22.1.0"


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


def test_pebble_ready(monkeypatch: pytest.MonkeyPatch):
    """Test that the charm has the correct state after handling the pebble-ready event."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    state_in = testing.State(containers={container_in})
    monkeypatch.setattr("charm.arize_phoenix.get_version", mock_get_version)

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
    state_in = testing.State(containers={container_in})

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
    state_in = testing.State(containers={container_in}, relations={relation})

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
    state_in = testing.State(containers={container_in}, relations={relation})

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
    state_in = testing.State(containers={container_in}, relations={relation})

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
    state_in = testing.State(containers={container_in}, relations={relation})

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
    state_in = testing.State(containers={container_in}, relations={relation}, secrets={secret})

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
    state_in = testing.State(containers={container_in}, relations={relation})

    # Act — first make sure the URL is set while the relation is up:
    state_when_joined = ctx.run(ctx.on.relation_changed(relation), state_in)
    plan_when_joined = state_when_joined.get_container(container_in.name).plan
    assert plan_when_joined.services[SERVICE_NAME].environment["PHOENIX_SQL_DATABASE_URL"] == (
        "postgresql://phoenix-user:phoenix-password@postgresql:5432/phoenix"
    )

    # Act — then break the relation:
    state_out = ctx.run(ctx.on.relation_broken(relation), state_in)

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
    state_in = testing.State(containers={container_in})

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
    state_in = testing.State(containers={container_in}, relations={relation})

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
    state_in = testing.State(containers={container_in}, relations={relation}, secrets={secret})

    # Act:
    state_out = ctx.run(ctx.on.secret_changed(secret), state_in)

    # Assert:
    plan = state_out.get_container(container_in.name).plan
    assert plan.services[SERVICE_NAME].environment["PHOENIX_SQL_DATABASE_URL"] == (
        "postgresql://phoenix-user:new%40password@postgresql:5432/phoenix"
    )
