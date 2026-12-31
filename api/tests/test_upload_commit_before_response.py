"""An upload route must commit its row before the client can act on the response."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.dependencies.utils import get_dependant

from app.core.database.database import get_db
from app.routers.tus import tus_create
from app.routers.upload.direct import upload_file
from app.routers.upload.presigned import init_upload, presigned_multipart_init


@pytest.mark.parametrize("route", [upload_file, init_upload, presigned_multipart_init, tus_create])
def test_upload_session_closes_before_the_response(route: Callable[..., Any]) -> None:
    dependencies = get_dependant(path="/", call=route).dependencies
    scopes = [item.scope for item in dependencies if item.call is get_db]
    assert scopes == ["function"]
