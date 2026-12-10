from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
EXPECTED_IMAGES = {
    "mnemory": "ghcr.io/cognisrun/mnemory:latest",
    "intaris": "ghcr.io/cognisrun/intaris:latest",
}
RELEVANT_DOCS = (
    ROOT / "README.md",
    ROOT / "docs" / "guide",
    ROOT / "docs" / "specs",
)


def _markdown_files() -> list[Path]:
    files = [RELEVANT_DOCS[0]]
    for location in RELEVANT_DOCS[1:]:
        files.extend(location.rglob("*.md"))
    return files


def test_compose_and_example_use_published_companion_images() -> None:
    compose = yaml.safe_load((ROOT / "compose.local.yml").read_text(encoding="utf-8"))
    for service, image in EXPECTED_IMAGES.items():
        assert compose["services"][service]["image"] == f"${{{service.upper()}_IMAGE:-{image}}}"

    env = (ROOT / ".env.local.example").read_text(encoding="utf-8")
    for service, image in EXPECTED_IMAGES.items():
        assert f"{service.upper()}_IMAGE={image}" in env


def test_published_compose_uses_the_same_release_tag_and_native_platform() -> None:
    compose = yaml.safe_load((ROOT / "compose.published.yml").read_text(encoding="utf-8"))
    for service in ("cognis", "cognis-executor"):
        config = compose["services"][service]
        assert config["image"].startswith(f"ghcr.io/cognisrun/{service}:${{COGNIS_IMAGE_TAG:")
        assert "platform" not in config


def test_local_compose_docs_use_only_the_public_ghcr_image_references() -> None:
    documents = "\n".join(path.read_text(encoding="utf-8") for path in _markdown_files())
    for service, image in EXPECTED_IMAGES.items():
        assert image in documents
        assert f"ghcr.io/cognisrun/{service}:<tag>" in documents
        assert f"genunix/{service}" not in documents
        assert f"docker.io/{service}" not in documents

    for image_name in ("cognis", "cognis-executor"):
        assert f"genunix/{image_name}" not in documents
        assert f"docker.io/{image_name}" not in documents

    assert "ghcr.io/cognisrun/mnemory" in documents
    assert "ghcr.io/cognisrun/intaris" in documents
    assert "ghcr.io/cognisrun/cognis" in documents
    assert "ghcr.io/cognisrun/cognis-executor" in documents
