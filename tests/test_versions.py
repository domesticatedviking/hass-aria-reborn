"""The integration and both apps share one version number, in the docs too."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).parents[1]


def _yaml_version(path: Path) -> str:
    match = re.search(r'^version:\s*"?([^"\n]+)"?\s*$', path.read_text(), re.MULTILINE)
    assert match, path
    return match.group(1)


def _first_changelog_version(path: Path) -> str:
    match = re.search(r"^## (\d+\.\d+\.\d+)", path.read_text(), re.MULTILINE)
    assert match, path
    return match.group(1)


def test_one_version_everywhere() -> None:
    integration = json.loads((ROOT / "custom_components/aria_reborn/manifest.json").read_text())[
        "version"
    ]
    versions = {
        "integration manifest": integration,
        "pyproject.toml": tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
            "version"
        ],
        "Wi-Fi Bridge app": _yaml_version(ROOT / "aria_bridge/config.yaml"),
        "Redirect Proxy app": _yaml_version(ROOT / "aria_reborn_proxy/config.yaml"),
        "CHANGELOG.md": _first_changelog_version(ROOT / "CHANGELOG.md"),
        "Wi-Fi Bridge CHANGELOG": _first_changelog_version(ROOT / "aria_bridge/CHANGELOG.md"),
        "Redirect Proxy CHANGELOG": _first_changelog_version(
            ROOT / "aria_reborn_proxy/CHANGELOG.md"
        ),
    }
    readme = re.search(r"\*\*Version (\d+\.\d+\.\d+)\.\*\*", (ROOT / "README.md").read_text())
    assert readme, "README.md should say **Version X.Y.Z.**"
    versions["README.md"] = readme.group(1)
    assert set(versions.values()) == {integration}, versions
