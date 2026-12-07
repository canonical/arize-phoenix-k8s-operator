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
    DATABASE_RELATION,
    SERVICE_NAME,
    ArizePhoenixK8SOperatorCharm,
)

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
        service_statuses={SERVICE_NAME: ops.pebble.ServiceStatus.INACTIVE},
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


def test_pebble_ready_service_not_ready():
    """Test that the charm raises an error if the workload isn't ready after Pebble starts it."""
    # Arrange:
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


def test_restart_action_service_not_ready():
    """Test that the charm raises an error if the workload isn't ready after the restart."""
    # Arrange:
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
    """Test that config-changed replans the layer with the configured port."""
    # Arrange:
    ctx = testing.Context(ArizePhoenixK8SOperatorCharm)
    container_in = make_container(ops.pebble.CheckStatus.UP)
    state_in = testing.State(
        containers={container_in},
        config={"phoenix-port": 7000},
    )

    # Act:
    state_out = ctx.run(ctx.on.config_changed(), state_in)

    # Assert:
    container_out = state_out.get_container(container_in.name)
    plan = container_out.plan
    service = plan.services[SERVICE_NAME]
    assert service.environment["PHOENIX_PORT"] == "7000"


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
