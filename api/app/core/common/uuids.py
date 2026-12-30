"""UUID parsing for identifiers received from clients."""

import uuid

from app.core.common.exceptions import BadRequestError


def to_uuid(value: str | uuid.UUID) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(value)
    except ValueError:
        raise BadRequestError(f"Invalid UUID: {value}")
