"""Build deterministic release archives for the account-import extension.

Chromium receives a ZIP for Edge/Chrome unpacked loading or store upload.
Firefox receives an XPI ZIP with ``browser_specific_settings.gecko`` metadata;
it is suitable for temporary loading or signing/distribution.
"""

from __future__ import annotations

import json
import os
import re
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXTENSION_DIR = ROOT / "extension"
DEFAULT_OUTPUT_DIR = ROOT / "dist"

PACKAGED_ROOT_FILES = ("manifest.json", "README.md")
PACKAGED_DIRECTORIES = ("lib", "popup", "runner")
REQUIRED_FILES = ("manifest.json", "popup/popup.html", "runner/runner.html")
IGNORED_NAMES = {".DS_Store", "Thumbs.db"}
IGNORED_SUFFIXES = (".pyc", ".pyo", ".map")
FIXED_ZIP_TIME = (2020, 1, 1, 0, 0, 0)
VERSION_PATTERN = re.compile(r"^\d+(?:\.\d+){1,3}$")
PACKAGE_PREFIX = "graph-knowledge-account-importer"


def load_manifest(extension_dir=DEFAULT_EXTENSION_DIR):
    """Read and minimally validate the extension manifest."""
    path = Path(extension_dir) / "manifest.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ValueError(f"Could not read {path}: {error}") from error
    except ValueError as error:
        raise ValueError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json must contain a JSON object")
    if manifest.get("manifest_version") != 3:
        raise ValueError("manifest.json must declare manifest_version 3")
    name = manifest.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("manifest.json must declare a name")
    version = manifest.get("version")
    if not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version):
        raise ValueError("manifest.json version must be 1-4 dot-separated numbers")
    return manifest


def _safe_relative(value, description):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{description} must be a relative path")
    candidate = Path(value)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"{description} must stay inside the extension folder")
    return candidate.as_posix()


def _validate_layout(extension_dir, manifest):
    for required in REQUIRED_FILES:
        if not (extension_dir / required).is_file():
            raise ValueError(f"Required extension file is missing: {required}")
    popup = (manifest.get("action") or {}).get("default_popup")
    if popup is not None:
        popup_path = _safe_relative(popup, "action.default_popup")
        if not (extension_dir / popup_path).is_file():
            raise ValueError(f"Manifest popup file is missing: {popup_path}")
    icons = manifest.get("icons")
    if isinstance(icons, dict):
        for size, icon_path in icons.items():
            relative = _safe_relative(icon_path, f"icons.{size}")
            if not (extension_dir / relative).is_file():
                raise ValueError(f"Manifest icon file is missing: {relative}")


def collect_extension_files(extension_dir=DEFAULT_EXTENSION_DIR):
    """Return ``(manifest, sorted [(archive_name, path), ...])`` for packaging."""
    extension_dir = Path(extension_dir).resolve()
    manifest = load_manifest(extension_dir)
    _validate_layout(extension_dir, manifest)

    files = []
    seen = set()

    def add(archive_name, path):
        if archive_name in seen:
            raise ValueError(f"Duplicate package entry: {archive_name}")
        seen.add(archive_name)
        files.append((archive_name, path))

    for name in PACKAGED_ROOT_FILES:
        path = extension_dir / name
        if path.is_file():
            add(name, path)
    license_path = extension_dir.parent / "LICENSE"
    if license_path.is_file() and "LICENSE" not in seen:
        add("LICENSE", license_path)

    for directory in PACKAGED_DIRECTORIES:
        base = extension_dir / directory
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(extension_dir)
            if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
                continue
            if path.name in IGNORED_NAMES or path.suffix.casefold() in IGNORED_SUFFIXES:
                continue
            add(relative.as_posix(), path)

    return manifest, sorted(files, key=lambda item: item[0])


def package_filename(manifest):
    """Return the Chromium release ZIP filename for a validated manifest."""
    return f"{PACKAGE_PREFIX}-{manifest['version']}.zip"


def firefox_package_filename(manifest):
    """Return the Firefox release XPI filename for a validated manifest."""
    return f"{PACKAGE_PREFIX}-{manifest['version']}-firefox.xpi"


def _write_archive(output_path, files):
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(output_path.name + ".tmp")
    try:
        with zipfile.ZipFile(
            temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9,
        ) as archive:
            for archive_name, path in files:
                info = zipfile.ZipInfo(archive_name, date_time=FIXED_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = (0o100644 & 0xFFFF) << 16
                archive.writestr(info, path.read_bytes())
        os.replace(temporary, output_path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return output_path


def build_extension_zip(
    extension_dir=DEFAULT_EXTENSION_DIR,
    output_dir=DEFAULT_OUTPUT_DIR,
    output_path=None,
):
    """Write the Chromium release ZIP and return its path.

    File order, timestamps and permissions are fixed so repeated builds of the
    same extension files produce byte-identical archives.
    """
    manifest, files = collect_extension_files(extension_dir)
    if output_path is None:
        output_path = Path(output_dir) / package_filename(manifest)
    return _write_archive(output_path, files)


def build_extension_xpi(
    extension_dir=DEFAULT_EXTENSION_DIR,
    output_dir=DEFAULT_OUTPUT_DIR,
    output_path=None,
):
    """Write the Firefox release XPI and return its path."""
    manifest, files = collect_extension_files(extension_dir)
    gecko = (manifest.get("browser_specific_settings") or {}).get("gecko")
    if not isinstance(gecko, dict):
        raise ValueError("Firefox packaging requires browser_specific_settings.gecko")
    gecko_id = gecko.get("id")
    if not isinstance(gecko_id, str) or not gecko_id.strip():
        raise ValueError("Firefox packaging requires browser_specific_settings.gecko.id")
    strict_min = gecko.get("strict_min_version")
    if not isinstance(strict_min, str) or not strict_min.strip():
        raise ValueError("Firefox packaging requires browser_specific_settings.gecko.strict_min_version")
    if output_path is None:
        output_path = Path(output_dir) / firefox_package_filename(manifest)
    return _write_archive(output_path, files)


def build_release_packages(
    extension_dir=DEFAULT_EXTENSION_DIR,
    output_dir=DEFAULT_OUTPUT_DIR,
    target="all",
    output_path=None,
):
    """Build the requested release archive(s) and return their paths."""
    if target not in ("chromium", "firefox", "all"):
        raise ValueError("target must be chromium, firefox or all")
    if output_path is not None and target == "all":
        raise ValueError("Use output_path only with a single package target")
    built = []
    if target in ("chromium", "all"):
        built.append(build_extension_zip(
            extension_dir=extension_dir, output_dir=output_dir, output_path=output_path,
        ))
    if target in ("firefox", "all"):
        built.append(build_extension_xpi(
            extension_dir=extension_dir, output_dir=output_dir, output_path=output_path,
        ))
    return built
