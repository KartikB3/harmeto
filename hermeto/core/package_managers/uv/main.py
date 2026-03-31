# SPDX-License-Identifier: GPL-3.0-only
"""UV package manager backend for Hermeto.

Parses uv.lock files and fetches registry dependencies as source distributions.
"""

import logging
import tomllib
from pathlib import Path
from typing import Any

from packageurl import PackageURL

from hermeto.core.checksum import ChecksumInfo, must_match_any_checksum
from hermeto.core.models.input import Request, UvPackageInput
from hermeto.core.models.output import Component, EnvironmentVariable, RequestOutput
from hermeto.core.package_managers.general import download_binary_file

log = logging.getLogger(__name__)


def fetch_uv_source(request: Request) -> RequestOutput:
    """Fetch dependencies for uv packages specified in the request.

    Parses the uv.lock file and downloads all registry-sourced dependencies
    as source distributions (sdists) into the output directory.
    """
    components: list[Component] = []
    environment_variables: list[EnvironmentVariable] = [
        EnvironmentVariable(name="PIP_FIND_LINKS", value="${output_dir}/deps/uv"),
        EnvironmentVariable(name="PIP_NO_INDEX", value="true"),
    ]

    for package in request.uv_packages:
        pkg_components = _resolve_uv(request, package)
        components.extend(pkg_components)

    return RequestOutput.from_obj_list(
        components=components,
        environment_variables=environment_variables,
    )


def _resolve_uv(request: Request, package: UvPackageInput) -> list[Component]:
    """Parse uv.lock and download dependencies for a single uv package."""
    source_dir = request.source_dir.join_within_root(package.path)
    lockfile_path = source_dir.join_within_root("uv.lock")

    if not lockfile_path.path.exists():
        raise FileNotFoundError(
            f"uv.lock not found at {lockfile_path.path}. "
            "Please run 'uv lock' to generate a lockfile first."
        )

    lock_data = _parse_lockfile(lockfile_path.path)
    output_dir = request.output_dir.join_within_root("deps", "uv")
    output_dir.path.mkdir(parents=True, exist_ok=True)

    components = []
    for pkg in lock_data:
        if pkg["source_type"] != "registry":
            if pkg["source_type"] == "virtual":
                log.debug("Skipping virtual (root) package: %s", pkg["name"])
            else:
                log.warning(
                    "Skipping non-registry package %s==%s (source: %s). "
                    "Only registry dependencies are supported at this time.",
                    pkg["name"],
                    pkg["version"],
                    pkg["source_type"],
                )
            continue

        # Prefer sdist over wheels for reproducibility
        sdist = pkg.get("sdist")
        if sdist:
            url = sdist["url"]
            expected_hash = sdist["hash"]
            filename = url.rsplit("/", 1)[-1]
            dest = output_dir.path / filename

            log.info("Downloading %s==%s", pkg["name"], pkg["version"])
            download_binary_file(url, dest)

            # Verify checksum
            algo, _, digest = expected_hash.partition(":")
            checksums = [ChecksumInfo(algorithm=algo, hexdigest=digest)]
            must_match_any_checksum(dest, checksums)
            log.info("Verified checksum for %s", filename)
        else:
            log.warning("No sdist available for %s==%s, skipping", pkg["name"], pkg["version"])
            continue

        purl = PackageURL(
            type="pypi",
            name=pkg["name"],
            version=pkg["version"],
        )
        components.append(
            Component(name=pkg["name"], version=pkg["version"], purl=purl.to_string())
        )

    return components


def _parse_lockfile(lockfile_path: Path) -> list[dict[str, Any]]:
    """Parse a uv.lock file and return structured package data."""
    content = lockfile_path.read_text()
    data = tomllib.loads(content)

    packages = []
    for pkg in data.get("package", []):
        source = pkg.get("source", {})
        entry: dict[str, Any] = {
            "name": pkg["name"],
            "version": pkg["version"],
            "source_type": _classify_source(source),
            "dependencies": [d["name"] for d in pkg.get("dependencies", [])],
        }

        if "registry" in source:
            entry["registry"] = source["registry"]
            sdist = pkg.get("sdist")
            if sdist:
                entry["sdist"] = {"url": sdist["url"], "hash": sdist["hash"]}
            entry["wheels"] = [
                {"url": w["url"], "hash": w["hash"]} for w in pkg.get("wheels", [])
            ]
        elif "git" in source:
            git_url = source["git"]
            if "#" in git_url:
                url, commit = git_url.rsplit("#", 1)
                entry["git_url"] = url
                entry["git_commit"] = commit
            else:
                entry["git_url"] = git_url

        packages.append(entry)

    return packages


def _classify_source(source: dict[str, Any]) -> str:
    """Classify the source type of a uv.lock package entry."""
    if "registry" in source:
        return "registry"
    if "git" in source:
        return "git"
    if "editable" in source:
        return "editable"
    if "directory" in source:
        return "directory"
    if "virtual" in source:
        return "virtual"
    return "unknown"
