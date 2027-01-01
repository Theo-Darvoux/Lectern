"""Wiring tests for routes using the function-scoped, pre-response database commit."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.dependencies.utils import get_dependant

from app.core.database.database import get_db
from app.routers.materials import save_material_text_content
from app.routers.qcm import stage_qcm
from app.routers.tus import tus_create
from app.routers.upload.direct import upload_file
from app.routers.upload.presigned import presigned_multipart_init


@pytest.mark.parametrize(
    "route",
    [stage_qcm, save_material_text_content, upload_file, presigned_multipart_init, tus_create],
)
def test_routes_use_function_scoped_db(route: Callable[..., Any]) -> None:
    dependencies = get_dependant(path="/", call=route).dependencies
    scopes = [item.scope for item in dependencies if item.call is get_db]
    assert scopes == ["function"]
