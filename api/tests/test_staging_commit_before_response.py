"""Staging routes must commit their rows before the client can act on the response.

The default request-scoped get_db commits after the response body has gone out;
CommittedDb (scope="function") commits before RESPONSE_START.
"""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.dependencies.utils import get_dependant

from app.core.database.database import get_db
from app.routers.materials import save_material_text_content
from app.routers.qcm import stage_qcm


@pytest.mark.parametrize("route", [stage_qcm, save_material_text_content])
def test_staging_session_closes_before_the_response(route: Callable[..., Any]) -> None:
    dependencies = get_dependant(path="/", call=route).dependencies
    scopes = [item.scope for item in dependencies if item.call is get_db]
    assert scopes == ["function"]
