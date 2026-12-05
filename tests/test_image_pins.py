"""Guardrails for the runner image pins that Dependabot upgrades.

Dependabot cannot bump a Dockerfile ``ARG``, so pdf-vdiff and PDFium are
declared in package manifests it does understand, which the Dockerfile reads.
Breaking any link below fails silently: no upgrade PRs, or a bump that is
merged without ever rebuilding the image.
"""

import re
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent
CARGO_MANIFEST = ROOT / "docker/pdf-vdiff/Cargo.toml"
PDFIUM_PROJECT = ROOT / "docker/pdfium/pdfium.csproj"


def test_pdf_vdiff_is_pinned_exactly() -> None:
    manifest = tomllib.loads(CARGO_MANIFEST.read_text(encoding="utf-8"))
    assert re.fullmatch(r"=\d+\.\d+\.\d+", manifest["dependencies"]["pdf-vdiff"])


def test_pdfium_is_pinned_exactly() -> None:
    references = ET.parse(PDFIUM_PROJECT).getroot().findall(".//PackageReference")
    assert [r.get("Include") for r in references] == ["bblanchon.PDFium.Linux"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", references[0].get("Version", ""))


@pytest.mark.parametrize(
    ("ecosystem", "manifest"),
    [("cargo", CARGO_MANIFEST), ("nuget", PDFIUM_PROJECT)],
)
def test_dependabot_watches_the_pin(ecosystem: str, manifest: Path) -> None:
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text("utf-8"))
    watched = {(u["package-ecosystem"], u["directory"]) for u in config["updates"]}
    assert (ecosystem, f"/{manifest.parent.relative_to(ROOT)}") in watched


def test_dockerfile_reads_the_pins() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for manifest in (CARGO_MANIFEST, PDFIUM_PROJECT):
        assert f"COPY {manifest.relative_to(ROOT)} " in dockerfile
    assert "PDF_VDIFF_TAG" not in dockerfile
    assert "PDFIUM_VERSION=" not in dockerfile


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_pin_bumps_rebuild_the_image(event: str) -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/build-runner.yml").read_text("utf-8")
    )
    # PyYAML reads the bare ``on`` key as the boolean True.
    assert "docker/**" in workflow[True][event]["paths"]
