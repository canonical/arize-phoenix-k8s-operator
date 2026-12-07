# Copyright 2026 Canonical
# See LICENSE file for licensing details.
#
# The integration tests use the Jubilant library and the pytest-jubilant plugin.
# See https://canonical.com/juju/docs/ops/latest/howto/write-integration-tests-for-a-charm/
#
# pytest-jubilant provides a module-scoped `juju` fixture that creates a temporary Juju model.
# The `charm` fixture is defined in conftest.py.

import pathlib

import pytest


def _addoption_if_absent(parser: pytest.Parser, *args, **kwargs) -> None:
    """Register a CLI option unless another plugin already registered it.

    Registering an option a second time is a hard error, so options whose names
    are commonly owned by other plugins go through here.
    """
    try:
        parser.addoption(*args, **kwargs)
    except ValueError:
        pass


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the charm file and OCI image options passed by operator-workflows."""
    parser.addoption("--charm-file", action="append", default=[], help="Path to the built charm.")
    parser.addoption(
        "--phoenix-image",
        action="append",
        default=[],
        help="Reference to the Phoenix OCI image built by the rock.",
    )
    # operator-workflows always passes the options below to `tox -e integration`.
    # pytest-jubilant spells some of them differently, so accept the workflow's
    # spellings and translate them to the pytest-jubilant options in
    # pytest_configure.
    _addoption_if_absent(
        parser,
        "--model",
        action="store",
        default=None,
        help="Prefix for the Juju model used by the tests (maps to --juju-model).",
    )
    _addoption_if_absent(
        parser,
        "--keep-models",
        action="store_true",
        default=False,
        help="Keep the models created by the tests (maps to --no-juju-teardown).",
    )
    _addoption_if_absent(
        parser,
        "--series",
        action="store",
        default=None,
        help="Series to deploy (accepted for operator-workflows compatibility).",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Translate operator-workflows options to the pytest-jubilant equivalents."""
    if config.getoption("--keep-models"):
        # operator-workflows always passes --keep-models. pytest-jubilant spells the
        # same intent --no-juju-teardown.
        config.option.no_juju_teardown = True
    if model := config.getoption("--model"):
        # pytest-jubilant names its fixed model-name prefix --juju-model.
        config.option.juju_model = model


@pytest.fixture(scope="session")
def charm_path(pytestconfig: pytest.Config) -> pathlib.Path:
    """Return the absolute path of the charm under test.

    The integration test workflow passes the built charm via ``--charm-file``.
    When running locally, fall back to a ``.charm`` file in the repo root.
    """
    charm_files = pytestconfig.getoption("--charm-file")
    if charm_files:
        path = pathlib.Path(charm_files[0]).resolve()
        assert path.is_file(), f"{path} is not a file"
        return path
    charm_dir = pathlib.Path()  # Assume the current working directory is the charm root.
    charms = list(charm_dir.glob("*.charm"))
    assert charms, f"No charms were found in {charm_dir.absolute()}"
    assert len(charms) == 1, f"Found more than one charm {charms}"
    path = pathlib.Path(charms[0]).resolve()
    assert path.is_file(), f"{path} is not a file"
    return path


@pytest.fixture(scope="session")
def resource_images(pytestconfig: pytest.Config) -> dict[str, str]:
    """Return the OCI image to deploy for the phoenix-image resource.

    The integration test workflow passes the rock image built in CI via
    ``--phoenix-image``. When running locally, default to the image referenced
    by the phoenix-image resource in charmcraft.yaml (falling back to a
    published upstream image when that is empty).
    """
    images = pytestconfig.getoption("--phoenix-image")
    if images:
        return {"phoenix-image": images[0]}

    import yaml

    metadata = yaml.safe_load(pathlib.Path("charmcraft.yaml").read_text())
    upstream = metadata["resources"]["phoenix-image"].get("upstream-source")
    if upstream:
        return {"phoenix-image": upstream}
    return {"phoenix-image": "ghcr.io/canonical/phoenix:22.1.0"}
