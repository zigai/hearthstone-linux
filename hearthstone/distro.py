from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx2

from hearthstone.errors import HearthstoneError
from hearthstone.io import (
    OperationContext,
    borrow_http_client,
    download,
    fetch_github_release,
)
from hearthstone.settings import UMU_REPOSITORY, KdeMode

type DistroFamily = Literal["arch", "debian", "fedora", "opensuse"]

REQUIRED_BINARIES = ("winetricks", "cabextract", "unzip", "nsenter")
COMMON_PACKAGES = ("wine", "winetricks", "cabextract", "unzip", "icoutils", "util-linux")


@dataclass(frozen=True)
class PackageManagerSpec:
    family: DistroFamily
    binary: str
    distro_ids: frozenset[str]
    packages: tuple[str, ...]
    includes_umu: bool
    install_command: tuple[str, ...]
    assume_yes_flag: str
    query_command: tuple[str, ...]
    refresh_command: tuple[str, ...] | None = None
    installed_marker: str | None = None

    def is_package_installed(self, package: str) -> bool:
        result = subprocess.run(
            [*self.query_command, package],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return False

        return self.installed_marker is None or self.installed_marker in result.stdout


PACKAGE_MANAGERS: tuple[PackageManagerSpec, ...] = (
    PackageManagerSpec(
        family="arch",
        binary="pacman",
        distro_ids=frozenset({"arch", "archlinux", "cachyos", "endeavouros", "manjaro", "garuda"}),
        packages=(*COMMON_PACKAGES, "umu-launcher"),
        includes_umu=True,
        install_command=("sudo", "pacman", "-S", "--needed"),
        assume_yes_flag="--noconfirm",
        query_command=("pacman", "-Q"),
    ),
    PackageManagerSpec(
        family="debian",
        binary="apt-get",
        distro_ids=frozenset(
            {"debian", "ubuntu", "linuxmint", "pop", "elementary", "kali", "raspbian"}
        ),
        packages=COMMON_PACKAGES,
        includes_umu=False,
        install_command=("sudo", "apt-get", "install"),
        assume_yes_flag="-y",
        query_command=("dpkg-query", "-W", "-f=${Status}"),
        refresh_command=("sudo", "apt-get", "update"),
        installed_marker="install ok installed",
    ),
    PackageManagerSpec(
        family="fedora",
        binary="dnf",
        distro_ids=frozenset({"fedora", "rhel", "centos", "rocky", "almalinux", "nobara"}),
        packages=COMMON_PACKAGES,
        includes_umu=False,
        install_command=("sudo", "dnf", "install"),
        assume_yes_flag="-y",
        query_command=("rpm", "-q"),
    ),
    PackageManagerSpec(
        family="opensuse",
        binary="zypper",
        distro_ids=frozenset({"opensuse", "opensuse-tumbleweed", "opensuse-leap", "suse", "sles"}),
        packages=COMMON_PACKAGES,
        includes_umu=False,
        install_command=("sudo", "zypper", "install"),
        assume_yes_flag="--non-interactive",
        query_command=("rpm", "-q"),
    ),
)


def parse_os_release(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        result[key] = value.strip().strip("\"'")

    return result


def find_package_manager(
    os_release_path: Path = Path("/etc/os-release"),
) -> PackageManagerSpec | None:
    identifiers: set[str] = set()
    if os_release_path.is_file():
        try:
            values = parse_os_release(os_release_path.read_text(encoding="utf-8"))
        except OSError:
            values = {}

        for raw in (values.get("ID", ""), *values.get("ID_LIKE", "").split()):
            clean = raw.strip().lower()
            if clean:
                identifiers.add(clean)

    available = [spec for spec in PACKAGE_MANAGERS if shutil.which(spec.binary)]
    for spec in available:
        if identifiers & spec.distro_ids:
            return spec

    return available[0] if available else None


def local_umu_path() -> Path:
    return Path.home() / ".local/bin/umu-run"


def find_umu_run() -> Path | None:
    installed = shutil.which("umu-run")
    if installed:
        return Path(installed)

    candidate = local_umu_path()
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate

    return None


def install_umu_zipapp(
    ctx: OperationContext,
    *,
    destination: Path | None = None,
    client: httpx2.Client | None = None,
) -> Path:
    existing = find_umu_run()
    if existing is not None:
        ctx.announce(f"umu-run already installed ({existing})")
        return existing

    target = destination or local_umu_path()
    if ctx.config.dry_run:
        ctx.announce(f"would install official umu-launcher zipapp to {target}")
        return target

    with (
        borrow_http_client(client, timeout=180.0) as active,
        tempfile.TemporaryDirectory(prefix="hearthstone-linux-umu-") as temp_name,
    ):
        release = fetch_github_release(UMU_REPOSITORY, None, client=active)
        asset_url = release.require_asset_url(
            lambda name: name.endswith("-zipapp.tar"),
            "a umu-launcher zipapp archive (*-zipapp.tar)",
        )
        archive = Path(temp_name) / Path(asset_url).name
        ctx.announce(f"download {asset_url}")
        download(asset_url, archive, client=active)
        with tarfile.open(archive, "r:*") as bundle:
            member = next(
                (m for m in bundle.getmembers() if m.isfile() and Path(m.name).name == "umu-run"),
                None,
            )
            if member is None:
                raise HearthstoneError("umu-launcher zipapp archive does not contain umu-run")

            extracted = bundle.extractfile(member)
            if extracted is None:
                raise HearthstoneError("failed to read umu-run from zipapp archive")

            payload = extracted.read()

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_bytes(payload)
    temporary.chmod(0o755)
    temporary.replace(target)
    ctx.announce(f"installed umu-run zipapp to {target}")
    return target


def install_system_packages(
    ctx: OperationContext,
    *,
    os_release_path: Path = Path("/etc/os-release"),
) -> None:
    spec = find_package_manager(os_release_path)
    if spec is None:
        missing_binaries = [binary for binary in REQUIRED_BINARIES if shutil.which(binary) is None]
        if missing_binaries:
            raise HearthstoneError(
                "unsupported package manager and missing required tools: "
                + ", ".join(missing_binaries)
                + "; install them manually or pass --skip-packages"
            )

        ctx.announce("required system tools already installed")
        install_umu_zipapp(ctx)
        return

    missing = [package for package in spec.packages if not spec.is_package_installed(package)]
    if missing:
        if spec.refresh_command is not None:
            ctx.run(list(spec.refresh_command))

        assume_yes = [spec.assume_yes_flag] if ctx.config.yes else []
        ctx.run([*spec.install_command, *assume_yes, *missing])
    else:
        ctx.announce(f"{spec.family} prerequisites already installed")

    if not spec.includes_umu:
        install_umu_zipapp(ctx)


def is_kde_desktop(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    desktop_tokens = f"{source.get('XDG_CURRENT_DESKTOP', '')}:{source.get('DESKTOP_SESSION', '')}"
    if not any(token in desktop_tokens.lower() for token in ("kde", "plasma")):
        return False

    return shutil.which("qdbus6") is not None


def should_manage_kde(
    mode: KdeMode,
    *,
    skip_kde: bool = False,
    env: Mapping[str, str] | None = None,
) -> bool:
    if skip_kde or mode == "disabled":
        return False

    if mode == "enabled":
        return True

    return is_kde_desktop(env)
