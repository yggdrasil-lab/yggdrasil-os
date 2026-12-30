"""Declarative host manifest models and JSON loader."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse


class ManifestError(ValueError):
    """Raised when a host manifest is missing or malformed."""


@dataclass(frozen=True)
class ChownSpec:
    """Ownership assignment specification."""

    path: str
    owner: str
    if_exists: bool = False


@dataclass(frozen=True)
class RecursiveChmodSpec:
    """Recursive permission change specification."""

    path: str
    mode: str


@dataclass(frozen=True)
class PathModeSpec:
    """Single-path permission change specification."""

    path: str
    mode: int
    ignore_missing: bool = False


@dataclass(frozen=True)
class AssetInstallSpec:
    """File installation from repo asset to host destination."""

    src: str
    dest: str
    mode: int


@dataclass(frozen=True)
class CentralCliSpec:
    """Central CLI binary plus user ~/.local/bin symlink."""

    src: str
    bin_name: str


@dataclass(frozen=True)
class ReleaseBinarySpec:
    """Pinned release archive binary verified via SHA-256 and symlinked for user."""

    name: str
    version: str
    archive_url: str
    checksums_url: str
    archive_member: str
    dest: str
    link_name: str
    mode: int = 0o755


@dataclass(frozen=True)
class TurnkeySymlinkSpec:
    """Symlink installed inside USER_LOCAL_BIN."""

    target: str
    link_name: str


@dataclass(frozen=True)
class ConditionalSymlinkSpec:
    """Symlink created only when target already exists as a file."""

    target: str
    link: str


@dataclass(frozen=True)
class PostCommandSpec:
    """Command executed after files and directories are provisioned."""

    argv: tuple[str, ...]
    env: tuple[tuple[str, str], ...]
    map_first_arg: bool = False


@dataclass(frozen=True)
class SystemdSpec:
    """Systemd units to enable or disable on the target host."""

    enable: tuple[str, ...]
    enable_now: tuple[str, ...]
    disable_now: tuple[str, ...] = ()


@dataclass(frozen=True)
class HostManifest:
    """Complete declarative provisioning manifest for a cluster node."""

    host: str
    remove_paths: tuple[str, ...]
    pre_scripts: tuple[str, ...]
    directories: tuple[str, ...]
    recursive_chowns: tuple[ChownSpec, ...]
    non_recursive_chowns: tuple[ChownSpec, ...]
    recursive_chmods: tuple[RecursiveChmodSpec, ...]
    path_modes: tuple[PathModeSpec, ...]
    assets: tuple[AssetInstallSpec, ...]
    central_clis: tuple[CentralCliSpec, ...]
    turnkey_symlinks: tuple[TurnkeySymlinkSpec, ...]
    conditional_symlinks: tuple[ConditionalSymlinkSpec, ...]
    git_global_config: tuple[tuple[str, str], ...]
    post_commands: tuple[PostCommandSpec, ...]
    systemd: SystemdSpec
    install_cleanup_timer: bool
    vault_sweeps: bool
    release_binaries: tuple[ReleaseBinarySpec, ...] = ()


def load_manifest(host: str) -> HostManifest:
    """Load and validate the bundled JSON manifest for host."""
    if not host or "/" in host or "\\" in host or ".." in host:
        raise ManifestError(f"Invalid host manifest name: {host!r}")
    manifest_file = resources.files("yggdrasil_os.manifests").joinpath(f"{host}.json")
    if not manifest_file.is_file():
        raise ManifestError(f"Unknown host manifest: {host!r}")
    raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("host") != host:
        raise ManifestError(f"Malformed manifest payload for {host!r}")
    return _parse_manifest(raw)


def load_manifest_file(path: Path) -> HostManifest:
    """Load and validate a manifest directly from a filesystem path."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("host"), str):
        raise ManifestError(f"Malformed manifest file: {path}")
    return _parse_manifest(raw)


def _parse_manifest(raw: dict[str, Any]) -> HostManifest:
    systemd_raw = raw.get("systemd", {})
    git_raw = raw.get("git_global_config", {})
    return HostManifest(
        host=str(raw["host"]),
        remove_paths=tuple(raw.get("remove_paths", ())),
        pre_scripts=tuple(raw.get("pre_scripts", ())),
        directories=tuple(raw.get("directories", ())),
        recursive_chowns=_parse_chowns(raw.get("recursive_chowns", ())),
        non_recursive_chowns=_parse_chowns(raw.get("non_recursive_chowns", ())),
        recursive_chmods=_parse_recursive_chmods(raw.get("recursive_chmods", ())),
        path_modes=_parse_path_modes(raw.get("path_modes", ())),
        assets=_parse_assets(raw.get("assets", ())),
        central_clis=_parse_central_clis(raw.get("central_clis", ())),
        turnkey_symlinks=_parse_turnkey_symlinks(raw.get("turnkey_symlinks", ())),
        conditional_symlinks=_parse_conditional_symlinks(raw.get("conditional_symlinks", ())),
        git_global_config=tuple((str(k), str(v)) for k, v in git_raw.items()),
        post_commands=_parse_post_commands(raw.get("post_commands", ())),
        systemd=SystemdSpec(
            enable=tuple(systemd_raw.get("enable", ())),
            enable_now=tuple(systemd_raw.get("enable_now", ())),
            disable_now=tuple(systemd_raw.get("disable_now", ())),
        ),
        install_cleanup_timer=bool(raw.get("install_cleanup_timer", False)),
        vault_sweeps=bool(raw.get("vault_sweeps", False)),
        release_binaries=_parse_release_binaries(raw.get("release_binaries", ())),
    )


def _parse_recursive_chmods(items: list[dict[str, Any]] | tuple[Any, ...]) -> tuple[RecursiveChmodSpec, ...]:
    return tuple(RecursiveChmodSpec(path=item["path"], mode=item["mode"]) for item in items)


def _parse_path_modes(items: list[dict[str, Any]] | tuple[Any, ...]) -> tuple[PathModeSpec, ...]:
    return tuple(
        PathModeSpec(
            path=item["path"],
            mode=_parse_octal_mode(item["mode"]),
            ignore_missing=bool(item.get("ignore_missing", False)),
        )
        for item in items
    )


def _parse_assets(items: list[dict[str, Any]] | tuple[Any, ...]) -> tuple[AssetInstallSpec, ...]:
    return tuple(
        AssetInstallSpec(src=item["src"], dest=item["dest"], mode=_parse_octal_mode(item["mode"]))
        for item in items
    )


def _parse_central_clis(items: list[dict[str, Any]] | tuple[Any, ...]) -> tuple[CentralCliSpec, ...]:
    return tuple(CentralCliSpec(src=item["src"], bin_name=item["bin_name"]) for item in items)


def _parse_release_binaries(
    items: list[dict[str, Any]] | tuple[Any, ...],
) -> tuple[ReleaseBinarySpec, ...]:
    specs: list[ReleaseBinarySpec] = []
    seen_names: set[str] = set()
    seen_links: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ManifestError("Each release_binaries entry must be an object.")
        spec = _build_release_binary_spec(item)
        if spec.name in seen_names:
            raise ManifestError(f"Duplicate release binary name: {spec.name!r}")
        if spec.link_name in seen_links:
            raise ManifestError(f"Duplicate release binary link_name: {spec.link_name!r}")
        seen_names.add(spec.name)
        seen_links.add(spec.link_name)
        specs.append(spec)
    return tuple(specs)


def _build_release_binary_spec(item: dict[str, Any]) -> ReleaseBinarySpec:
    required = ("name", "version", "archive_url", "checksums_url", "archive_member", "dest", "link_name")
    values: dict[str, str] = {}
    for key in required:
        raw_val = item.get(key)
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise ManifestError(f"release_binaries entry missing non-empty string field {key!r}")
        values[key] = raw_val.strip()
    _validate_https_url(values["archive_url"], field="archive_url", require_filename=True)
    _validate_https_url(values["checksums_url"], field="checksums_url", require_filename=False)
    archive_member = _validate_safe_member_name(values["archive_member"])
    mode = _parse_octal_mode(item.get("mode", "0755"))
    return ReleaseBinarySpec(
        name=values["name"],
        version=values["version"],
        archive_url=values["archive_url"],
        checksums_url=values["checksums_url"],
        archive_member=archive_member,
        dest=values["dest"],
        link_name=values["link_name"],
        mode=mode,
    )


def _validate_https_url(url: str, *, field: str, require_filename: bool) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ManifestError(f"release_binaries {field} must be an https:// URL: {url!r}")
    if require_filename and not PurePosixPath(parsed.path).name:
        raise ManifestError(f"release_binaries {field} must include an archive filename: {url!r}")


def _validate_safe_member_name(name: str) -> str:
    if "\x00" in name or "\\" in name:
        raise ManifestError(f"Unsafe release archive_member: {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise ManifestError(f"Unsafe release archive_member: {name!r}")
    normalized = path.as_posix()
    if normalized in ("", "."):
        raise ManifestError(f"Unsafe release archive_member: {name!r}")
    return normalized


def _parse_turnkey_symlinks(items: list[dict[str, Any]] | tuple[Any, ...]) -> tuple[TurnkeySymlinkSpec, ...]:
    return tuple(TurnkeySymlinkSpec(target=item["target"], link_name=item["link_name"]) for item in items)


def _parse_conditional_symlinks(
    items: list[dict[str, Any]] | tuple[Any, ...],
) -> tuple[ConditionalSymlinkSpec, ...]:
    return tuple(ConditionalSymlinkSpec(target=item["target"], link=item["link"]) for item in items)


def _parse_post_commands(items: list[dict[str, Any]] | tuple[Any, ...]) -> tuple[PostCommandSpec, ...]:
    return tuple(
        PostCommandSpec(
            argv=tuple(item["argv"]),
            env=tuple((str(k), str(v)) for k, v in item.get("env", {}).items()),
            map_first_arg=bool(item.get("map_first_arg", False)),
        )
        for item in items
    )


def _parse_chowns(items: list[dict[str, Any]] | tuple[Any, ...]) -> tuple[ChownSpec, ...]:
    return tuple(
        ChownSpec(
            path=item["path"],
            owner=item["owner"],
            if_exists=bool(item.get("if_exists", False)),
        )
        for item in items
    )


def _parse_octal_mode(value: str | int) -> int:
    if isinstance(value, int):
        return value
    return int(value, 8)
