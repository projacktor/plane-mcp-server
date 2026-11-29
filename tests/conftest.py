"""Pytest configuration for Plane MCP Server tests."""

import os

# The fork-v1 catalogue is the production default (PLANE_API_PROFILE unset).
# The cloud suite here opts into the cloud catalogue explicitly, exactly as a
# deployment would; tests that pin the default behaviour delenv the variable.
os.environ["PLANE_API_PROFILE"] = "cloud"
