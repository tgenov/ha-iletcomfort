"""Shared fixtures for iLetComfort tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(request: pytest.FixtureRequest) -> None:
    """Enable loading of the iletcomfort custom_component in every test that uses ``hass``.

    ``enable_custom_integrations`` depends on ``hass``, so requesting it for every
    test started a full Home Assistant instance even for pure decoder tests.
    """
    if "hass" in request.fixturenames:
        request.getfixturevalue("enable_custom_integrations")
