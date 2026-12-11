#!/usr/bin/env python3
# Copyright 2026 Canonical
# See LICENSE file for licensing details.

"""Configuration option names and defaults for the Arize Phoenix charm.

The option names here match the ``config`` section of charmcraft.yaml. They are
kept in one place so the charm-to-workload mapping is reviewable without hunting
through charm.py.
"""

# TCP port on which the Phoenix web UI and API are served.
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

# Default values used when the corresponding option is unset.
DEFAULT_PHOENIX_PORT = 6006
DEFAULT_IDP_DISPLAY = "Single Sign-On"
