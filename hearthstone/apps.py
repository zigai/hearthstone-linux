from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from hearthstone.errors import HearthstoneError
from hearthstone.io import (
    OperationContext,
    create_http_client,
    download,
    fetch_github_release,
    load_json_object,
    safe_extract_tar,
    sha512,
)
from hearthstone.settings import (
    HDT_REPOSITORY,
    PROTON_REPOSITORY,
    GameSettings,
    HdtSettings,
    HearthstoneConfig,
    export_config_schema,
    resolve_proton_dir,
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


def install_proton(ctx: OperationContext) -> Path:
    """Install the configured GE-Proton release and return its directory."""
    config = ctx.config
    if (config.proton_dir / "proton").is_file():
        ctx.announce(f"{config.proton_version} already installed")
        return config.proton_dir

    if config.dry_run:
        ctx.announce(f"would install and verify {config.proton_version}")
        return config.proton_dir

    with (
        create_http_client(timeout=180.0) as client,
        tempfile.TemporaryDirectory(prefix="hearthstone-linux-proton-") as temp_name,
    ):
        release = fetch_github_release(PROTON_REPOSITORY, config.proton_version, client=client)
        archive_names = {
            f"{config.proton_version}.tar.gz",
            f"{config.proton_version}-{os.uname().machine}.tar.gz",
        }
        archive_url = release.require_asset_url(
            lambda name: name in archive_names,
            "a native-architecture .tar.gz asset",
        )
        checksum_name = Path(archive_url).name.removesuffix(".tar.gz") + ".sha512sum"
        checksum_url = release.require_asset_url(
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
            raise HearthstoneError("GE-Proton SHA-512 checksum mismatch")

        config.compatibility_tools.mkdir(parents=True, exist_ok=True)
        safe_extract_tar(archive, config.compatibility_tools)

    proton_dir = resolve_proton_dir(config.compatibility_tools, config.proton_version)
    if not (proton_dir / "proton").is_file():
        raise HearthstoneError(f"archive did not create {proton_dir}")

    return proton_dir


def install_battle_net(ctx: OperationContext, url: str, app_config: HearthstoneConfig) -> None:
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
        raise HearthstoneError(
            "Battle.net was not installed; complete its interactive installer and retry"
        )


def update_hdt_config(
    ctx: OperationContext,
    path: Path,
    values: dict[str, str],
    *,
    tracker_top_floor: int | None = None,
) -> None:
    """Set top-level HDT config.xml elements, adding missing ones, and clamp a negative tracker top."""
    try:
        text = path.read_text(encoding="utf-8")
        ET.fromstring(text)
    except (OSError, ET.ParseError) as e:
        raise HearthstoneError(f"cannot parse HDT configuration {path}: {e}") from e

    updated = text
    for name, value in values.items():
        pattern = re.compile(rf"(<{re.escape(name)}>).*?(</{re.escape(name)}>)")
        updated, count = pattern.subn(rf"\g<1>{value}\g<2>", updated, count=1)
        if count == 0:
            closing = updated.rfind("</Config>")
            if closing < 0:
                raise HearthstoneError(f"HDT configuration has no closing Config element: {path}")

            updated = updated[:closing] + f"  <{name}>{value}</{name}>\n" + updated[closing:]

    if tracker_top_floor is not None:
        updated = re.sub(
            r"(<TrackerWindowTop>)-\d+(</TrackerWindowTop>)",
            rf"\g<1>{tracker_top_floor}\g<2>",
            updated,
            count=1,
        )

    ctx.write_text(path, updated)


def install_hdt(
    ctx: OperationContext,
    asset_url: str | None,
    app_config: HearthstoneConfig,
) -> None:
    version = ctx.config.hdt_version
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
            release = fetch_github_release(
                HDT_REPOSITORY,
                None if version == "latest" else version,
                client=client,
            )
            asset_url = release.require_asset_url(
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
        raise HearthstoneError("HDT installer did not create a complete Velopack installation")

    if not had_updater and (profile / "config.xml").is_file():
        update_hdt_config(ctx, profile / "config.xml", {"CheckForUpdates": "true"})


def configure_hdt_and_logs(ctx: OperationContext, hdt_settings: HdtSettings) -> None:
    ctx.write_text(ctx.config.hearthstone_data_dir / "log.config", LOG_CONFIG)
    config_path = ctx.config.hdt_profile_dir / "config.xml"
    hide_bg = str(hdt_settings.hide_in_background).lower()
    hide_menu = str(hdt_settings.hide_menu_overlay_in_background).lower()
    card_animations = str(hdt_settings.overlay_card_animations).lower()
    if config_path.exists():
        update_hdt_config(
            ctx,
            config_path,
            {
                "HideInBackground": hide_bg,
                "HideMenuOverlayInBackground": hide_menu,
                "OverlayCardAnimations": card_animations,
                "OverlayCardAnimationsOpacity": card_animations,
            },
            tracker_top_floor=hdt_settings.clamp_negative_top,
        )
    else:
        updates = str((ctx.config.hdt_install_dir / "Update.exe").is_file()).lower()
        minimal = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<Config xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
            f"  <CheckForUpdates>{updates}</CheckForUpdates>\n"
            "  <UseHardwareAcceleration>false</UseHardwareAcceleration>\n"
            f"  <HideInBackground>{hide_bg}</HideInBackground>\n"
            f"  <HideMenuOverlayInBackground>{hide_menu}</HideMenuOverlayInBackground>\n"
            f"  <OverlayCardAnimations>{card_animations}</OverlayCardAnimations>\n"
            f"  <OverlayCardAnimationsOpacity>{card_animations}</OverlayCardAnimationsOpacity>\n"
            "</Config>\n"
        )
        ctx.write_text(config_path, minimal)


def configure_hearthstone_options(
    ctx: OperationContext, app_config: HearthstoneConfig
) -> HearthstoneConfig:
    """Write config.toml when missing, seeding game settings from options.txt, then sync options.txt.

    Returns the configuration that is now in effect.
    """
    toml_path = ctx.config.config_path
    schema_path = toml_path.parent / "config.schema.json"
    ctx.write_text(schema_path, json.dumps(export_config_schema(), indent=2) + "\n", backup=False)

    options_path = ctx.config.hearthstone_data_dir / "options.txt"
    current_text = ""
    if options_path.is_file():
        try:
            current_text = options_path.read_text(encoding="utf-8")
        except OSError as e:
            raise HearthstoneError(f"cannot read Hearthstone options {options_path}: {e}") from e

    if not toml_path.is_file():
        game = GameSettings.from_options_txt(current_text) if current_text else GameSettings()
        app_config = app_config.model_copy(update={"game": game})
        ctx.write_text(toml_path, app_config.to_toml())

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
    path = ctx.config.user_dir / "AppData/Roaming/Battle.net/Battle.net.config"
    if not path.exists():
        ctx.announce("Battle.net config not found; skip Hearthstone launch arguments")
        return

    config = load_json_object(path)
    games = config.setdefault("Games", {})
    if not isinstance(games, dict):
        raise HearthstoneError(f"invalid Games object in {path}")

    hearthstone = games.setdefault("hs_beta", {})
    if not isinstance(hearthstone, dict):
        raise HearthstoneError(f"invalid Hearthstone object in {path}")

    arguments = str(hearthstone.get("AdditionalLaunchArguments", ""))
    hearthstone["AdditionalLaunchArguments"] = remove_forced_screen_arguments(arguments).strip()
    ctx.write_json(path, config)


def hdt_clr_environment(hdt_settings: HdtSettings) -> dict[str, str]:
    """Return .NET Framework COMPlus environment variables that limit HDT spin-waiting under Wine."""
    limit = hdt_settings.max_worker_threads
    if limit is None:
        return {}

    # .NET Framework parses COMPlus_ numeric settings as hexadecimal.
    return {
        "COMPlus_SpinLimitConstant": "0",
        "COMPlus_SpinLimitProcFactor": "0",
        "COMPlus_SpinLimitProcCap": "0",
        "COMPlus_ThreadPool_UnfairSemaphoreSpinLimit": "0",
        "COMPlus_ThreadPool_ForceMinWorkerThreads": format(min(2, limit), "x"),
        "COMPlus_ThreadPool_ForceMaxWorkerThreads": format(limit, "x"),
    }


def write_launcher(ctx: OperationContext, hdt_settings: HdtSettings | None = None) -> None:
    scale = format(ctx.config.scale, "g")
    clr_env = hdt_clr_environment(hdt_settings or HdtSettings())
    lines = [
        "@echo off",
        "rem Settings belong to the applications; launching must never rewrite them.",
        "rem Keep the exec value quoted inside the Windows command line.",
        'set "HS_GAME_ARG="',
        'if /I "%~1"=="hearthstone" set HS_GAME_ARG=--exec="launch WTCG"',
        *(f'set "{key}={value}"' for key, value in clr_env.items()),
        'tasklist | find "HearthstoneDeckTracker.exe" >NUL || start "" "%LOCALAPPDATA%\\HearthstoneDeckTracker\\HearthstoneDeckTracker.exe"',
        *(f'set "{key}="' for key in clr_env),
        f'start "" "C:\\Program Files (x86)\\Battle.net\\Battle.net.exe" --disable-gpu --disable-gpu-compositing --force-device-scale-factor={scale} %HS_GAME_ARG%',
    ]
    ctx.write_text(ctx.config.launcher, "\n".join(lines) + "\n")
