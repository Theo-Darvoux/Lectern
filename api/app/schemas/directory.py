import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, BaseModel, Field, field_validator

from app.schemas.material import MaterialDetailResponse, project_material_detail


class DirectoryOut(BaseModel):
    id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    slug: str
    type: str
    description: str | None
    status: str = "current"
    metadata: dict[str, object] = Field(validation_alias=AliasChoices("metadata_", "metadata"))
    sort_order: int
    tags: list[str] = []
    full_path: str | None = None
    preview_material_ids: list[str] = []
    created_at: datetime

    @field_validator("tags", mode="before")
    @classmethod
    def extract_tag_names(cls, v: list[object] | None) -> list[str]:
        if not v:
            return []
        return [tag.name if hasattr(tag, "name") else str(tag) for tag in v]

    model_config = {"from_attributes": True}


class DirectoryBreadcrumb(BaseModel):
    id: uuid.UUID
    name: str
    slug: str

    model_config = {"from_attributes": True}


class DirectoryPreviewThumbnail(BaseModel):
    material_id: uuid.UUID
    # Signed WebP thumbnail; null when the material has no generated one.
    url: str | None


class BrowseDirectory(DirectoryOut):
    like_count: int = 0
    is_liked: bool = False
    is_favourited: bool = False
    child_directory_count: int | None = None
    child_material_count: int | None = None
    # Absent when signing failed: the client then asks /materials/{id}/thumbnail.
    preview_thumbnails: list[DirectoryPreviewThumbnail] | None = None


class BrowseListing(BaseModel):
    type: Literal["directory_listing"] = "directory_listing"
    directory: BrowseDirectory | None
    directories: list[BrowseDirectory]
    materials: list[MaterialDetailResponse]
    breadcrumbs: list[DirectoryBreadcrumb] = []


class BrowseMaterial(BaseModel):
    type: Literal["material"] = "material"
    material: MaterialDetailResponse
    breadcrumbs: list[DirectoryBreadcrumb] = []


BrowseResponse = Annotated[BrowseListing | BrowseMaterial, Field(discriminator="type")]


def project_browse_material_detail(material: object, *, public: bool) -> MaterialDetailResponse:
    """Apply the same guest/member field boundary to every browse transport."""
    return project_material_detail(material, public=public)


def project_browse_listing(
    directory: dict[str, Any] | None,
    result: dict[str, Any],
    breadcrumbs: list[dict[str, Any]],
    *,
    public: bool,
) -> BrowseListing:
    """Build a browse listing without exposing member-only fields to guests."""
    return BrowseListing(
        directory=BrowseDirectory.model_validate(directory) if directory else None,
        directories=[BrowseDirectory.model_validate(d) for d in result.get("directories", [])],
        materials=[
            project_browse_material_detail(material, public=public)
            for material in result.get("materials", [])
        ],
        breadcrumbs=[DirectoryBreadcrumb(**path) for path in breadcrumbs],
    )


class DirectoryChildren(BaseModel):
    directories: list[BrowseDirectory]
    materials: list[MaterialDetailResponse]


class TreeDirectory(BaseModel):
    id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    slug: str
    full_path: str
    child_directory_count: int
    child_material_count: int


class TreeMaterial(BaseModel):
    id: uuid.UUID
    title: str
    slug: str
    type: str
    file_name: str | None
    file_mime_type: str | None
    # Target of a link material, used to pick its icon.
    url: str | None


class TreeChildren(BaseModel):
    directories: list[TreeDirectory]
    materials: list[TreeMaterial]
