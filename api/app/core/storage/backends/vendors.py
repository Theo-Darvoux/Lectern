"""Vendor backends and the registry that maps ``STORAGE_BACKEND`` to a class."""

from __future__ import annotations

from app.core.storage.backends.s3 import S3Backend
from app.core.storage.contracts.object_storage import BackendQuirks


class R2Backend(S3Backend):
    """Cloudflare R2"""

    name = "r2"
    quirks = BackendQuirks()


class SeaweedFSBackend(S3Backend):
    """SeaweedFS, self-hosted S3 store."""

    name = "seaweedfs"
    quirks = BackendQuirks()


class GarageBackend(S3Backend):
    """Garage, self-hosted, geo-distributed S3 store. Plain S3 semantics."""

    name = "garage"
    quirks = BackendQuirks()


class RustFSBackend(S3Backend):
    """RustFS, self-hosted S3 store. Plain S3 semantics."""

    name = "rustfs"
    quirks = BackendQuirks()


BACKENDS: dict[str, type[S3Backend]] = {
    "r2": R2Backend,
    "seaweedfs": SeaweedFSBackend,
    "garage": GarageBackend,
    "rustfs": RustFSBackend,
}
