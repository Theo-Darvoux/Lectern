import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import quote

import jwt
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import BadRequestError, NotFoundError, UnauthorizedError
from app.core.database.database import get_db
from app.core.storage.facade import stream_object
from app.dependencies.auth import CurrentUser
from app.services.material import get_material_file_info, get_material_with_version

router = APIRouter(prefix="/api/eurooffice", tags=["eurooffice"])

# Maps file extensions to EuroOffice documentType
_EXT_TO_DOCTYPE: dict[str, str] = {
    "docx": "word",
    "doc": "word",
    "odt": "word",
    "xlsx": "cell",
    "xls": "cell",
    "ods": "cell",
    "pptx": "slide",
    "ppt": "slide",
    "odp": "slide",
    "pdf": "pdf",
}

# Editor UI language and theme, chosen by the browser but signed into the
# config here: EuroOffice validates the whole config against its token.
EditorLang = Literal["en", "fr"]
EditorTheme = Literal["light", "dark"]
_EDITOR_REGION: dict[str, str] = {"en": "en-GB", "fr": "fr-FR"}
_EDITOR_UI_THEME: dict[str, str] = {"light": "theme-light", "dark": "theme-dark"}

_ALGORITHM = "HS256"
_FILE_GRANT_ISSUER = "lectern-api"
_FILE_GRANT_AUDIENCE = "eurooffice-file"


def _create_file_grant(material_id: str, version_number: int) -> str:
    """Mint the API-only half of EuroOffice file authorization."""
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": material_id,
            "ver": version_number,
            "iat": now,
            "exp": now + timedelta(seconds=settings.eurooffice_file_token_ttl),
            "iss": _FILE_GRANT_ISSUER,
            "aud": _FILE_GRANT_AUDIENCE,
        },
        settings.eurooffice_file_token_secret,
        algorithm=_ALGORITHM,
    )


def _decode_file_grant(token: str, expected_material_id: str) -> int | None:
    try:
        claims = jwt.decode(
            token,
            settings.eurooffice_file_token_secret,
            algorithms=[_ALGORITHM],
            audience=_FILE_GRANT_AUDIENCE,
            issuer=_FILE_GRANT_ISSUER,
            options={"require": ["sub", "ver", "iat", "exp", "iss", "aud"]},
        )
        version_number = int(claims["ver"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        return None
    if claims.get("sub") != expected_material_id or version_number <= 0:
        return None
    return version_number


def _verify_document_server_token(token: str, expected_url: str) -> bool:
    """Validate the JWT EuroOffice adds to its outgoing file-download GET."""
    try:
        claims = jwt.decode(
            token,
            settings.eurooffice_jwt_secret,
            algorithms=[_ALGORITHM],
        )
    except jwt.PyJWTError:
        return False
    payload = claims.get("payload")
    return isinstance(payload, dict) and payload.get("url") == expected_url


@router.get("/config/{material_id}")
async def get_eurooffice_config(
    material_id: uuid.UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    lang: Annotated[EditorLang, Query()] = "en",
    theme: Annotated[EditorTheme, Query()] = "light",
) -> dict[str, Any]:
    """
    Return a signed EuroOffice editor configuration for the given material.
    Called by the frontend (authenticated with user JWT). ``lang`` and
    ``theme`` follow the viewer's UI so the editor matches the app.
    """
    material_id_str = str(material_id)
    data = await get_material_with_version(db, material_id_str)
    version = data.get("current_version_info")
    if version is None or version.get("file_key") is None:
        raise NotFoundError("No file available for preview")

    file_name: str = version.get("file_name") or ""
    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
    doc_type = _EXT_TO_DOCTYPE.get(ext)
    if doc_type is None:
        # Guessing a type makes the editor fail later with an opaque error.
        raise BadRequestError("This file type cannot be opened in the document viewer")

    # This URL is returned to browser code as part of the signed editor config,
    # so it must not contain a replayable file credential. EuroOffice signs its
    # outgoing GET with Authorization: Bearer <JWT>; the file route validates
    # that server token against this exact URL.
    version_number = int(version["version_number"])
    file_grant = _create_file_grant(material_id_str, version_number)
    file_url = (
        f"{settings.eurooffice_internal_api_base_url}/api/eurooffice/file/{material_id_str}"
        f"?grant={quote(file_grant, safe='')}"
    )

    # EuroOffice caches the converted document under this key. A version number can be
    # reused after a revert, the row id cannot.
    doc_key = str(version["id"])
    config: dict[str, Any] = {
        "documentType": doc_type,
        "document": {
            "fileType": ext,
            "key": doc_key,
            "title": file_name,
            "url": file_url,
            "permissions": {
                "edit": False,
                "download": True,  # Needed internally for some editor features
                "print": True,
                "comment": False,
                "review": False,
                "fillForms": True,
                "modifyContentControl": True,
                "modifyFilter": True,
                "chat": False,
                "copy": True,
            },
        },
        "editorConfig": {
            "mode": "view",
            "lang": lang,
            "region": _EDITOR_REGION[lang],
            "user": {
                "id": str(user.id),
                "name": user.display_name or user.email,
                # Remove relative image URL to avoid cross-origin permission warnings
            },
            "customization": {
                "compactHeader": True,
                "compactToolbar": True,
                "hideRightMenu": True,
                "help": False,
                "plugins": False,
                "toolbarHideFileName": True,
                "uiTheme": _EDITOR_UI_THEME[theme],
                "anonymous": {"request": False},
                "logo": {
                    "image": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=",
                    "imageEmbedded": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=",
                },
                "features": {
                    "tabStyle": "compact",
                },
                "layout": {
                    "toolbar": {
                        "file": False,
                        "collaboration": False,
                    }
                },
            },
        },
    }

    # Sign the entire config — EuroOffice validates this token before rendering
    config["token"] = jwt.encode(config, settings.eurooffice_jwt_secret, algorithm=_ALGORITHM)

    return config


# GET and HEAD are registered separately with distinct operation_ids: a single
# multi-method route makes FastAPI emit the same operationId for both methods,
# which produces duplicate identifiers in the generated TS client (openapi-typescript).
@router.get("/file/{material_id}", operation_id="serve_file_to_eurooffice")
@router.head("/file/{material_id}", operation_id="serve_file_to_eurooffice_head")
async def serve_file_to_eurooffice(
    request: Request,
    material_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    """
    Serve the raw file bytes to EuroOffice Document Server.
    Called internally by EuroOffice (not the browser).
    Authorization requires two independent factors: the JWT EuroOffice adds
    to its outgoing Authorization header proves document-server identity, while
    the URL carries a short-lived material/version grant signed with an API-only
    secret that the document server cannot mint. HEAD/GET retries may reuse the
    grant only until its mandatory expiry.
    """
    material_id_str = str(material_id)
    file_grant = request.query_params.get("grant")
    if not file_grant:
        raise UnauthorizedError()
    granted_version = _decode_file_grant(file_grant, material_id_str)
    if granted_version is None:
        raise UnauthorizedError()

    scheme, token = get_authorization_scheme_param(request.headers.get("Authorization"))
    if scheme.lower() != "bearer" or not token:
        raise UnauthorizedError()

    expected_url = (
        f"{settings.eurooffice_internal_api_base_url}/api/eurooffice/file/{material_id_str}"
        f"?grant={quote(file_grant, safe='')}"
    )
    if not _verify_document_server_token(token, expected_url):
        raise UnauthorizedError()

    version = await get_material_file_info(db, material_id)
    if version.version_number != granted_version:
        raise UnauthorizedError()
    if version.file_key is None:
        raise NotFoundError("No file available")

    file_name: str = version.file_name or "document"
    mime_type: str = version.file_mime_type or "application/octet-stream"

    ascii_safe = (
        file_name.encode("ascii", errors="replace")
        .decode("ascii")
        .replace('"', "_")
        .replace("\r", "")
        .replace("\n", "")
    )
    encoded = quote(file_name, safe="")

    if request.method == "HEAD":
        return Response(media_type=mime_type)

    headers = {
        "Content-Disposition": f"attachment; filename=\"{ascii_safe}\"; filename*=UTF-8''{encoded}",
    }

    async def _iter_file(key: str) -> AsyncIterator[bytes]:
        async with stream_object(key) as body:
            chunk = await body.read(65536)
            while chunk:
                yield chunk
                chunk = await body.read(65536)

    return StreamingResponse(_iter_file(version.file_key), media_type=mime_type, headers=headers)
