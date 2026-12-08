# Copyright 2026 Canonical
# See LICENSE file for licensing details.
#
# The integration tests use the Jubilant library and the pytest-jubilant plugin.
# See https://canonical.com/juju/docs/ops/latest/howto/write-integration-tests-for-a-charm/
#
# pytest-jubilant provides a module-scoped `juju` fixture that creates a temporary Juju model.
# The `charm` fixture is defined in conftest.py.

import logging

import jubilant
import pytest
import requests

logger = logging.getLogger(__name__)

APP_NAME = "arize-phoenix-k8s-operator"
PHOENIX_PORT = 6006
JUJU_WAIT_TIMEOUT = 1200


@pytest.fixture(scope="module", name="app")
def app_fixture(
    request: pytest.FixtureRequest,
    juju: jubilant.Juju,
):
    """Deploy the Arize Phoenix charm with PostgreSQL and wait until active."""
    juju.wait_timeout = JUJU_WAIT_TIMEOUT

    if request.config.getoption("--no-juju-setup"):
        # Reusing a model kept by a previous --keep-models run: the applications
        # already exist, so do not deploy them again.
        logger.info("--no-juju-setup set; reusing the existing %s deployment", APP_NAME)
        yield APP_NAME
        return

    # Resolved here (not as fixture arguments) so the reuse path above does not
    # require build artifacts such as a local .charm file.
    charm_path = request.getfixturevalue("charm_path")
    resource_images = request.getfixturevalue("resource_images")

    juju.deploy(
        "postgresql-k8s",
        channel="16/stable",
        base="ubuntu@24.04",
        trust=True,
        config={"profile": "testing"},
    )
    juju.wait(
        lambda status: jubilant.all_active(status, "postgresql-k8s"),
        timeout=JUJU_WAIT_TIMEOUT,
    )

    juju.deploy(
        charm_path,
        app=APP_NAME,
        resources=resource_images,
    )
    # Wait for the standalone charm to become active before relating it. PostgreSQL
    # is optional, so the charm becomes active without a database relation; waiting
    # on a transient startup (waiting/maintenance) status could time out after the
    # workload has already come up.
    juju.wait(
        lambda status: jubilant.all_active(status, APP_NAME),
        timeout=JUJU_WAIT_TIMEOUT,
    )

    juju.integrate(APP_NAME, "postgresql-k8s:database")
    juju.wait(jubilant.all_active, timeout=JUJU_WAIT_TIMEOUT)

    yield APP_NAME


def test_workload_online(app: str, juju: jubilant.Juju):
    """Check that the Phoenix workload is serving HTTP requests on its port."""
    status = juju.status()
    address = status.apps[app].units[f"{app}/0"].address or status.apps[app].address
    phoenix_url = f"http://{address}:{PHOENIX_PORT}"

    def is_online(status):
        if not jubilant.all_active(status):
            return False
        try:
            return requests.get(phoenix_url, timeout=10).status_code == 200
        except (requests.ConnectionError, requests.Timeout):
            # A slow startup or a read timeout is "not online yet", so keep polling.
            return False

    juju.wait(is_online, timeout=JUJU_WAIT_TIMEOUT)
    response = requests.get(phoenix_url, timeout=10)
    assert response.status_code == 200


def test_restart(app: str, juju: jubilant.Juju):
    """Restart the workload with the restart action."""
    juju.run(f"{app}/0", "restart")
    juju.wait(jubilant.all_active, timeout=JUJU_WAIT_TIMEOUT)


def test_workload_version_is_set(app: str, juju: jubilant.Juju):
    """Check that the correct version of the workload is running."""
    version = juju.status().apps[app].version
    assert version == "22.1.0"  # Replace 22.1.0 by the expected version of the workload.
