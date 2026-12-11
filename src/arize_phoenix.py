# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Functions for interacting with the Arize Phoenix workload.

The intention is that this module could be used outside the context of a charm.
"""

import logging
import urllib.request
from urllib.error import URLError

logger = logging.getLogger(__name__)

# Phoenix serves its version at GET /arize_phoenix_version (see
# src/phoenix/server/app.py in the upstream arize-phoenix repository).
VERSION_PATH = "/arize_phoenix_version"
VERSION_TIMEOUT_SECONDS = 5


def get_version(host: str = "localhost", port: int = 6006) -> str | None:
    """Get the running version of the Phoenix workload over HTTP.

    Returns the version string reported by the workload, or None when the
    endpoint cannot be reached (for example during startup).
    """
    url = f"http://{host}:{port}{VERSION_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=VERSION_TIMEOUT_SECONDS) as response:
            if response.status != 200:
                logger.warning("Phoenix version endpoint returned %s", response.status)
                return None
            version = response.read().decode("utf-8").strip()
    except (URLError, TimeoutError, OSError) as exc:
        logger.info("could not reach Phoenix version endpoint %s: %s", url, exc)
        return None
    if not version:
        return None
    return version
