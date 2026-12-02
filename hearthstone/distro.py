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

from hearthstone.errors import SetupError
from hearthstone.io import (
    OperationContext,
    create_http_client,
    download,
    github_release,
    release_asset,
)
from hearthstone.settings import UMU_REPOSITORY, KdeMode

type DistroFamily = Literal["arch", "debian", "fedora", "opensuse", "unknown"]

REQUIRED_BINARIES = ("winetricks", "cabextract", "unzip", "nsenter")
COMMON_PACKAGES = ("wine", "winetricks", "cabextract", "unzip", "icoutils", "util-linux")


@dataclass(frozen=True)
class PackageManagerSpec:
    family: DistroFamily
    binary: str
    packages: tuple[str, ...]
    includes_umu: bool


PACKAGE_MANAGERS: dict[DistroFamily, PackageManagerSpec] = {
    "arch": PackageManagerSpec(
        family="arch",
        binary="pacman",
        packages=(*COMMON_PACKAGES, "umu-launcher"),
        includes_umu=True,
    ),
    "debian": PackageManagerSpec(
        family="debian",
        binary="apt-get",
        packages=COMMON_PACKAGES,
        includes_umu=False,
    ),
    "fedora": PackageManagerSpec(
        family="fedora",
        binary="dnf",
        packages=COMMON_PACKAGES,
        includes_umu=False,
    ),
    "opensuse": PackageManagerSpec(
        family="opensuse",
        binary="zypper",
        packages=COMMON_PACKAGES,
        includes_umu=False,
    ),
}


def parse_os_release(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        result[key] = value.strip().strip("\"'")

    return result


def detect_distro_family(os_release_path: Path = Path("/etc/os-release")) -> DistroFamily:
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

    family_ids: tuple[tuple[DistroFamily, set[str]], ...] = (
        ("arch", {"arch", "archlinux", "cachyos", "endeavouros", "manjaro", "garuda"}),
        ("debian", {"debian", "ubuntu", "linuxmint", "pop", "elementary", "kali", "raspbian"}),
        ("fedora", {"fedora", "rhel", "centos", "rocky", "almalinux", "nobara"}),
        ("opensuse", {"opensuse", "opensuse-tumbleweed", "opensuse-leap", "suse", "sles"}),
    )
    for family, names in family_ids:
        if identifiers & names and shutil.which(PACKAGE_MANAGERS[family].binary):
            return family

    for family, spec in PACKAGE_MANAGERS.items():
        if shutil.which(spec.binary):
            return family

    return "unknown"


def package_is_installed(family: DistroFamily, package: str) -> bool:
    if family == "arch":
        command = ["pacman", "-Q", package]
    elif family == "debian":
        result = subprocess.run(
            ["dpkg-query", "-W", "-f=${Status}", package],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode == 0 and "install ok installed" in result.stdout
    elif family in {"fedora", "opensuse"}:
        command = ["rpm", "-q", package]
    else:
        return False

    return (
        subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )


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

    if client is not None:
        _download_and_extract_umu_zipapp(ctx, client, target)
    else:
        with create_http_client(timeout=180.0) as owned_client:
            _download_and_extract_umu_zipapp(ctx, owned_client, target)

    return target


def _download_and_extract_umu_zipapp(
    ctx: OperationContext,
    client: httpx2.Client,
    target: Path,
) -> None:
    release = github_release(UMU_REPOSITORY, None, client=client)
    asset_url = release_asset(
        release,
        lambda name: name.endswith("-zipapp.tar"),
        "a umu-launcher zipapp archive (*-zipapp.tar)",
    )
    with tempfile.TemporaryDirectory(prefix="hearthstone-linux-umu-") as temp_name:
        archive = Path(temp_name) / Path(asset_url).name
        ctx.announce(f"download {asset_url}")
        download(asset_url, archive, client=client)
        with tarfile.open(archive, "r:*") as bundle:
            member = next(
                (m for m in bundle.getmembers() if m.isfile() and Path(m.name).name == "umu-run"),
                None,
            )
            if member is None:
                raise SetupError("umu-launcher zipapp archive does not contain umu-run")

            extracted = bundle.extractfile(member)
            if extracted is None:
                raise SetupError("failed to read umu-run from zipapp archive")

            payload = extracted.read()

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_bytes(payload)
    temporary.chmod(0o755)
    temporary.replace(target)
    ctx.announce(f"installed umu-run zipapp to {target}")


def install_system_packages(
    ctx: OperationContext,
    *,
    os_release_path: Path = Path("/etc/os-release"),
) -> None:
    family = detect_distro_family(os_release_path)
    if family == "unknown":
        missing_bins = [binary for binary in REQUIRED_BINARIES if shutil.which(binary) is None]
        if missing_bins:
            raise SetupError(
                "unsupported package manager and missing required tools: "
                + ", ".join(missing_bins)
                + "; install them manually or pass --skip-packages"
            )

        ctx.announce("required system tools already installed")
        install_umu_zipapp(ctx)
        return

    spec = PACKAGE_MANAGERS[family]
    missing = [pkg for pkg in spec.packages if not package_is_installed(family, pkg)]
    if not missing:
        ctx.announce(f"{family} prerequisites already installed")
    elif family == "arch":
        command = ["sudo", "pacman", "-S", "--needed"]
        if ctx.config.yes:
            command.append("--noconfirm")

        ctx.run([*command, *missing])
    elif family == "debian":
        ctx.run(["sudo", "apt-get", "update"])
        command = ["sudo", "apt-get", "install"]
        if ctx.config.yes:
            command.append("-y")

        ctx.run([*command, *missing])
    elif family == "fedora":
        command = ["sudo", "dnf", "install"]
        if ctx.config.yes:
            command.append("-y")

        ctx.run([*command, *missing])
    elif family == "opensuse":
        command = ["sudo", "zypper", "install"]
        if ctx.config.yes:
            command.append("--non-interactive")

        ctx.run([*command, *missing])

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
