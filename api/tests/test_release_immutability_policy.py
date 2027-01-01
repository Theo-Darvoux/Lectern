from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _read(path: str) -> str:
    return (REPO_ROOT / path).read_text(encoding="utf-8")


def test_release_workflow_publishes_only_immutable_tags_and_a_sha_manifest() -> None:
    release = _read(".github/workflows/release.yml")
    # Immutable per-commit builds stay.
    assert "tags: ghcr.io/theo-darvoux/lectern/${{ matrix.image }}:sha-${{ github.sha }}" in release
    # No mutable retag: no imagetools copy, no latest or ref-name tag moved onto
    # the images. ":latest" cannot match "ubuntu-latest" (no colon before it).
    assert "imagetools" not in release
    assert ":latest" not in release
    assert "|| 'latest'" not in release
    # The retag job is replaced by a deployment manifest plus Release notes that
    # carry the same immutable tag.
    assert "$GITHUB_STEP_SUMMARY" in release
    assert "IMAGE_TAG=sha-${{ github.sha }}" in release
    assert "gh release create" in release
    assert "GH_TOKEN: ${{ github.token }}" in release
    assert "contents: write" in release
    assert "startsWith(github.ref_name, 'alpha-')" in release


def test_production_compose_requires_an_immutable_image_tag() -> None:
    prod = _read("compose.prod.yaml")
    assert "${IMAGE_TAG:-" not in prod
    assert ":latest" not in prod
    required = "${IMAGE_TAG:?IMAGE_TAG must be set to an immutable sha-<commit> tag}"
    for image in ("api", "worker", "web", "selfhost-worker"):
        assert f"ghcr.io/theo-darvoux/lectern/{image}:{required}" in prod
