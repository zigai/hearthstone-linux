from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from hearthstone.errors import SetupError
from hearthstone.io import (
    OperationContext,
    create_http_client,
    download,
    github_release,
    read_json_or,
    release_asset,
    safe_extract_tar,
    sha512,
)
from hearthstone.settings import (
    HDT_REPOSITORY,
    PROTON_REPOSITORY,
    GameSettings,
    HdtSettings,
    HearthstoneConfig,
    RuntimeSettings,
    export_config_schema,
    load_config,
)
from hearthstone.wine import proton_environment, umu_command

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


def install_proton(ctx: OperationContext) -> None:
    config = ctx.config
    if (config.proton_dir / "proton").is_file():
        ctx.announce(f"{config.proton_version} already installed")
        return

    if config.dry_run:
        ctx.announce(f"would install and verify {config.proton_version}")
        return

    with (
        create_http_client(timeout=180.0) as client,
        tempfile.TemporaryDirectory(prefix="hearthstone-linux-proton-") as temp_name,
    ):
        release = github_release(PROTON_REPOSITORY, config.proton_version, client=client)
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
        temp = Path(temp_name)
        archive = temp / Path(archive_url).name
        checksum = temp / Path(checksum_url).name
        ctx.announce(f"download {archive_url}")
        download(archive_url, archive, client=client)
        download(checksum_url, checksum, client=client)
        expected = checksum.read_text(encoding="utf-8").split()[0].lower()
        actual = sha512(archive)
        if actual != expected:
            raise SetupError("GE-Proton SHA-512 checksum mismatch")

        config.compatibility_tools.mkdir(parents=True, exist_ok=True)
        safe_extract_tar(archive, config.compatibility_tools)

    if not (config.proton_dir / "proton").is_file():
        raise SetupError(f"archive did not create {config.proton_dir}")


def install_battle_net(
    ctx: OperationContext, url: str, app_config: HearthstoneConfig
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
            env=proton_environment(ctx.config, app_config),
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


def update_hdt_overlay_settings(
    ctx: OperationContext,
    path: Path,
    hdt_settings: HdtSettings,
) -> None:
    try:
        text = path.read_text(encoding="utf-8")
        ET.fromstring(text)
    except (OSError, ET.ParseError):
        return

    updated = text
    tag_values = {
        "HideInBackground": "true" if hdt_settings.hide_in_background else "false",
        "HideMenuOverlayInBackground": (
            "true" if hdt_settings.hide_menu_overlay_in_background else "false"
        ),
    }
    for tag, value in tag_values.items():
        pattern = re.compile(rf"(<{tag}>).*?(</{tag}>)")
        updated, count = pattern.subn(rf"\g<1>{value}\g<2>", updated, count=1)
        if count == 0:
            closing = updated.rfind("</Config>")
            if closing >= 0:
                updated = updated[:closing] + f"  <{tag}>{value}</{tag}>\n" + updated[closing:]

    if hdt_settings.clamp_negative_top is not None:
        updated = re.sub(
            r"(<TrackerWindowTop>)-\d+(</TrackerWindowTop>)",
            rf"\g<1>{hdt_settings.clamp_negative_top}\g<2>",
            updated,
            count=1,
        )

    if updated != text:
        ctx.write_text(path, updated)


def install_hdt(
    ctx: OperationContext,
    asset_url: str | None,
    version: str,
    app_config: HearthstoneConfig,
) -> None:
    if ctx.config.dry_run:
        ctx.announce(f"would install HDT {version} with its native Velopack updater")
        return

    profile = ctx.config.hdt_profile_dir
    had_updater = (ctx.config.hdt_install_dir / "Update.exe").is_file()
    with (
        create_http_client(timeout=180.0) as client,
        tempfile.TemporaryDirectory(prefix="hearthstone-linux-hdt-") as temp_name,
    ):
        if asset_url is None:
            release = github_release(
                HDT_REPOSITORY,
                None if version == "latest" else version,
                client=client,
            )
            asset_url = release_asset(
                release,
                lambda name: name == "HDT-Installer.exe",
                "HDT-Installer.exe",
            )

        ctx.backup(profile)
        ctx.backup(ctx.config.hdt_install_dir)
        installer = Path(temp_name) / "HDT-Installer.exe"
        download(asset_url, installer, client=client)
        ctx.run(
            [*umu_command(), str(installer), "--silent"],
            env=proton_environment(ctx.config, app_config),
        )

    if not (ctx.config.hdt_install_dir / "Update.exe").is_file() or not (
        ctx.config.hdt_current_exe.is_file() or ctx.config.hdt_exe.is_file()
    ):
        raise SetupError("HDT installer did not create a complete Velopack installation")

    if not had_updater and (profile / "config.xml").is_file():
        update_hdt_xml(ctx, profile / "config.xml")


def configure_hdt_and_logs(ctx: OperationContext, hdt_settings: HdtSettings) -> None:
    user = ctx.config.resolved_windows_user
    log_path = (
        ctx.config.drive_c / "users" / user / "AppData/Local/Blizzard/Hearthstone/log.config"
    )
    ctx.write_text(log_path, LOG_CONFIG)
    config_path = ctx.config.hdt_profile_dir / "config.xml"
    if not config_path.exists():
        updates = "true" if (ctx.config.hdt_install_dir / "Update.exe").is_file() else "false"
        hide_bg = "true" if hdt_settings.hide_in_background else "false"
        hide_menu = "true" if hdt_settings.hide_menu_overlay_in_background else "false"
        minimal = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<Config xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
            f"  <CheckForUpdates>{updates}</CheckForUpdates>\n"
            "  <UseHardwareAcceleration>false</UseHardwareAcceleration>\n"
            f"  <HideInBackground>{hide_bg}</HideInBackground>\n"
            f"  <HideMenuOverlayInBackground>{hide_menu}</HideMenuOverlayInBackground>\n"
            "</Config>\n"
        )
        ctx.write_text(config_path, minimal)
    else:
        update_hdt_overlay_settings(ctx, config_path, hdt_settings)


def configure_hearthstone_options(ctx: OperationContext) -> HearthstoneConfig:
    toml_path = ctx.config.config_path
    schema_path = toml_path.parent / "config.schema.json"
    ctx.write_text(schema_path, json.dumps(export_config_schema(), indent=2) + "\n", backup=False)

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

    if not toml_path.is_file():
        app_config = HearthstoneConfig(
            runtime=RuntimeSettings(
                prefix=ctx.config.prefix,
                compatibility_tools=ctx.config.compatibility_tools,
                proton_version=ctx.config.proton_version,
                hdt_version=ctx.config.hdt_version,
                scale=ctx.config.scale,
                windows_user=ctx.config.windows_user,
            ),
            game=GameSettings.from_options_txt(current_text) if current_text else GameSettings(),
        )
        ctx.write_text(toml_path, app_config.to_toml())
    else:
        app_config = load_config(toml_path)

    updated_text = app_config.game.apply_to_options_txt(current_text)
    ctx.write_text(options_path, updated_text)
    return app_config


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
