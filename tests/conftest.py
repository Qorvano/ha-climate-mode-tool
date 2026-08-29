"""Shared fixtures for the Climate Mode LLM Tool test suite."""

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let the HA test loader discover custom_components/ in every test."""
    return
