from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from hearthstone_linux.errors import SetupError
from hearthstone_linux.io import (
    OperationContext,
    download,
    github_release,
    read_json_or,
    release_asset,
    safe_extract_tar,
    sha512,
)
from hearthstone_linux.settings import (
    HDT_REPOSITORY,
    PROTON_REPOSITORY,
    HearthstoneSettings,
    export_settings_schema,
)
from hearthstone_linux.wine import proton_environment, umu_command

ARCH_PACKAGES = (
    "wine",
    "winetricks",
    "cabextract",
    "unzip",
    "umu-launcher",
    "icoutils",
    "util-linux",
)

LOG_CONFIG = """[Achievements]
LogLevel=1
FilePrinting=True
ConsolePrinting=False
ScreenPrinting=False
Verbose=False
[Arena]
LogLevel=1
FilePrinting=True
ConsolePrinting=False
ScreenPrinting=False
Verbose=False
[FullScreenFX]
LogLevel=1
FilePrinting=True
ConsolePrinting=False
ScreenPrinting=False
Verbose=False
[LoadingScreen]
LogLevel=1
FilePrinting=True
ConsolePrinting=False
ScreenPrinting=False
Verbose=False
[Power]
LogLevel=1
FilePrinting=True
ConsolePrinting=False
ScreenPrinting=False
Verbose=True
[Zone]
LogLevel=1
FilePrinting=True
ConsolePrinting=False
ScreenPrinting=False
Verbose=True
"""


def parse_os_release(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        result[key] = value.strip().strip("\"'")

    return result


def require_arch() -> None:
    try:
        values = parse_os_release(Path("/etc/os-release").read_text(encoding="utf-8"))
    except OSError as e:
        raise SetupError(f"cannot read /etc/os-release: {e}") from e

    identifiers = {values.get("ID", ""), *values.get("ID_LIKE", "").split()}
    if "arch" not in identifiers:
        raise SetupError("this installer currently supports Arch-based systems only")


def package_is_installed(package: str) -> bool:
    return (
        subprocess.run(
            ["pacman", "-Q", package],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )


def install_arch_packages(ctx: OperationContext) -> None:
    missing = [package for package in ARCH_PACKAGES if not package_is_installed(package)]
    if not missing:
        ctx.announce("Arch prerequisites already installed")
        return

    command = ["sudo", "pacman", "-S", "--needed"]
    if ctx.config.yes:
        command.append("--noconfirm")

    ctx.run([*command, *missing])


def install_proton(ctx: OperationContext) -> None:
    config = ctx.config
    if (config.proton_dir / "proton").is_file():
        ctx.announce(f"{config.proton_version} already installed")
        return

    if config.dry_run:
        ctx.announce(f"would install and verify {config.proton_version}")
        return

    release = github_release(PROTON_REPOSITORY, config.proton_version)
    archive_names = {
        f"{config.proton_version}.tar.gz",
        f"{config.proton_version}-{os.uname().machine}.tar.gz",
    }
    archive_url = release_asset(
        release,
        lambda name: name in archive_names,
        "a native-architecture .tar.gz asset",
    )
    checksum_name = Path(archive_url).name.removesuffix(".tar.gz") + ".sha512sum"
    checksum_url = release_asset(
        release,
        lambda name: name == checksum_name,
        "the matching SHA-512 checksum",
    )
    with tempfile.TemporaryDirectory(prefix="hearthstone-linux-proton-") as temp_name:
        temp = Path(temp_name)
        archive = temp / Path(archive_url).name
        checksum = temp / Path(checksum_url).name
        ctx.announce(f"download {archive_url}")
        download(archive_url, archive)
        download(checksum_url, checksum)
        expected = checksum.read_text(encoding="utf-8").split()[0].lower()
        actual = sha512(archive)
        if actual != expected:
            raise SetupError("GE-Proton SHA-512 checksum mismatch")

        config.compatibility_tools.mkdir(parents=True, exist_ok=True)
        safe_extract_tar(archive, config.compatibility_tools)

    if not (config.proton_dir / "proton").is_file():
        raise SetupError(f"archive did not create {config.proton_dir}")


def install_battle_net(
    ctx: OperationContext, url: str, game_settings: HearthstoneSettings
) -> None:
    if ctx.config.battle_net_exe.is_file():
        ctx.announce("Battle.net already installed")
        return

    if ctx.config.dry_run:
        ctx.announce(f"would download and run Battle.net installer from {url}")
        return

    with tempfile.TemporaryDirectory(prefix="hearthstone-linux-bnet-") as temp_name:
        installer = Path(temp_name) / "Battle.net-Setup.exe"
        download(url, installer)
        ctx.run(
            [*umu_command(), str(installer)],
            env=proton_environment(ctx.config, game_settings),
        )

    if not ctx.config.battle_net_exe.is_file():
        raise SetupError(
            "Battle.net was not installed; complete its interactive installer and retry"
        )


def update_hdt_xml(ctx: OperationContext, path: Path) -> None:
    try:
        text = path.read_text(encoding="utf-8")
        ET.fromstring(text)
    except (OSError, ET.ParseError) as e:
        raise SetupError(f"cannot parse HDT configuration {path}: {e}") from e

    wanted = {
        "CheckForUpdates": "true"
        if (ctx.config.hdt_install_dir / "Update.exe").exists()
        else "false",
    }
    for name, value in wanted.items():
        pattern = re.compile(rf"(<{re.escape(name)}>).*?(</{re.escape(name)}>)")
        text, count = pattern.subn(rf"\g<1>{value}\g<2>", text, count=1)
        if count == 0:
            closing = text.rfind("</Config>")
            if closing < 0:
                raise SetupError(f"HDT configuration has no closing Config element: {path}")

            text = text[:closing] + f"  <{name}>{value}</{name}>\n" + text[closing:]

    ctx.write_text(path, text)


def update_hdt_overlay_background_hiding(ctx: OperationContext, path: Path) -> None:
    try:
        text = path.read_text(encoding="utf-8")
        ET.fromstring(text)
    except (OSError, ET.ParseError):
        return

    updated = text
    # Wine maps HDT's transparent popup overlay with override_redirect=1, so KWin
    # cannot minimize or lower it; HDT itself must hide/unmap it in the background.
    for tag in ("HideInBackground", "HideMenuOverlayInBackground"):
        pattern = re.compile(rf"(<{tag}>).*?(</{tag}>)")
        updated, count = pattern.subn(r"\g<1>true\g<2>", updated, count=1)
        if count == 0:
            closing = updated.rfind("</Config>")
            if closing >= 0:
                updated = updated[:closing] + f"  <{tag}>true</{tag}>\n" + updated[closing:]

    updated = re.sub(
        r"(<TrackerWindowTop>)-\d+(</TrackerWindowTop>)",
        r"\g<1>150\g<2>",
        updated,
        count=1,
    )
    if updated != text:
        ctx.write_text(path, updated)


def install_hdt(
    ctx: OperationContext,
    asset_url: str | None,
    version: str,
    game_settings: HearthstoneSettings,
) -> None:
    if ctx.config.dry_run:
        ctx.announce(f"would install HDT {version} with its native Velopack updater")
        return

    if asset_url is None:
        release = github_release(HDT_REPOSITORY, None if version == "latest" else version)
        asset_url = release_asset(
            release,
            lambda name: name == "HDT-Installer.exe",
            "HDT-Installer.exe",
        )

    profile = ctx.config.hdt_profile_dir
    had_updater = (ctx.config.hdt_install_dir / "Update.exe").is_file()
    ctx.backup(profile)
    ctx.backup(ctx.config.hdt_install_dir)
    with tempfile.TemporaryDirectory(prefix="hearthstone-linux-hdt-") as temp_name:
        installer = Path(temp_name) / "HDT-Installer.exe"
        download(asset_url, installer)
        ctx.run(
            [*umu_command(), str(installer), "--silent"],
            env=proton_environment(ctx.config, game_settings),
        )

    if not (ctx.config.hdt_install_dir / "Update.exe").is_file() or not (
        ctx.config.hdt_current_exe.is_file() or ctx.config.hdt_exe.is_file()
    ):
        raise SetupError("HDT installer did not create a complete Velopack installation")

    if not had_updater and (profile / "config.xml").is_file():
        update_hdt_xml(ctx, profile / "config.xml")


def configure_hdt_and_logs(ctx: OperationContext) -> None:
    user = ctx.config.resolved_windows_user
    log_path = (
        ctx.config.drive_c / "users" / user / "AppData/Local/Blizzard/Hearthstone/log.config"
    )
    ctx.write_text(log_path, LOG_CONFIG)
    config_path = ctx.config.hdt_profile_dir / "config.xml"
    if not config_path.exists():
        updates = "true" if (ctx.config.hdt_install_dir / "Update.exe").is_file() else "false"
        minimal = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<Config xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
            f"  <CheckForUpdates>{updates}</CheckForUpdates>\n"
            "  <UseHardwareAcceleration>false</UseHardwareAcceleration>\n"
            "  <HideInBackground>true</HideInBackground>\n"
            "  <HideMenuOverlayInBackground>true</HideMenuOverlayInBackground>\n"
            "</Config>\n"
        )
        ctx.write_text(config_path, minimal)
    else:
        update_hdt_overlay_background_hiding(ctx, config_path)


def configure_hearthstone_options(ctx: OperationContext) -> HearthstoneSettings:
    json_path = ctx.config.config_path
    schema_path = json_path.parent / "settings.schema.json"
    ctx.write_text(schema_path, json.dumps(export_settings_schema(), indent=2) + "\n", backup=False)

    user = ctx.config.resolved_windows_user
    options_path = (
        ctx.config.drive_c / "users" / user / "AppData/Local/Blizzard/Hearthstone/options.txt"
    )
    current_text = ""
    if options_path.is_file():
        try:
            current_text = options_path.read_text(encoding="utf-8")
        except OSError as e:
            raise SetupError(f"cannot read Hearthstone options {options_path}: {e}") from e

    if not json_path.is_file():
        game_settings = (
            HearthstoneSettings.from_options_txt(current_text)
            if current_text
            else HearthstoneSettings()
        )
        ctx.write_text(
            json_path,
            game_settings.model_dump_json(by_alias=True, exclude_none=True, indent=2) + "\n",
        )
    else:
        try:
            game_settings = HearthstoneSettings.model_validate_json(
                json_path.read_text(encoding="utf-8")
            )
        except Exception as e:
            raise SetupError(f"invalid Hearthstone settings in {json_path}:\n{e}") from e

    updated_text = game_settings.apply_to_options_txt(current_text)
    ctx.write_text(options_path, updated_text)
    return game_settings


def remove_forced_screen_arguments(arguments: str) -> str:
    if not arguments or not arguments.strip():
        return ""

    try:
        tokens = shlex.split(arguments, posix=False)
    except ValueError:
        return arguments

    result: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in ("-screen-width", "-screen-height") and index + 1 < len(tokens):
            index += 2
            continue

        if token == "-screen-fullscreen" and index + 1 < len(tokens) and tokens[index + 1] == "0":
            index += 2
            continue

        result.append(token)
        index += 1

    return " ".join(result)


def configure_battlenet_game_arguments(ctx: OperationContext) -> None:
    path = (
        ctx.config.drive_c
        / "users"
        / ctx.config.resolved_windows_user
        / "AppData/Roaming/Battle.net/Battle.net.config"
    )
    if not path.exists():
        ctx.announce("Battle.net config not found; skip Hearthstone launch arguments")
        return

    config = read_json_or(path, {})
    games = config.setdefault("Games", {})
    if not isinstance(games, dict):
        raise SetupError(f"invalid Games object in {path}")

    hearthstone = games.setdefault("hs_beta", {})
    if not isinstance(hearthstone, dict):
        raise SetupError(f"invalid Hearthstone object in {path}")

    arguments = str(hearthstone.get("AdditionalLaunchArguments", ""))
    hearthstone["AdditionalLaunchArguments"] = remove_forced_screen_arguments(arguments).strip()
    ctx.write_json(path, config)


def write_launcher(ctx: OperationContext) -> None:
    scale = format(ctx.config.scale, "g")
    text = f"""@echo off
rem Settings belong to the applications; launching must never rewrite them.
rem Keep the exec value quoted inside the Windows command line.
set "HS_GAME_ARG="
if /I "%~1"=="hearthstone" set HS_GAME_ARG=--exec="launch WTCG"
tasklist | find "HearthstoneDeckTracker.exe" >NUL || start "" "%LOCALAPPDATA%\\HearthstoneDeckTracker\\HearthstoneDeckTracker.exe"
start "" "C:\\Program Files (x86)\\Battle.net\\Battle.net.exe" --disable-gpu --disable-gpu-compositing --force-device-scale-factor={scale} %HS_GAME_ARG%
"""
    ctx.write_text(ctx.config.launcher, text)
