from __future__ import annotations

import os
import re
import shlex
import shutil
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeElementTree

from hearthstone.errors import HearthstoneError
from hearthstone.io import (
    HttpClient,
    OperationContext,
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


def install_proton(context: OperationContext, http: HttpClient) -> Path:
    """Install the configured GE-Proton release and return its directory."""
    config = context.config
    if (config.proton_dir / "proton").is_file():
        context.announce(f"{config.proton_version} already installed")
        return config.proton_dir

    if config.dry_run:
        context.announce(f"would install and verify {config.proton_version}")
        return config.proton_dir

    with tempfile.TemporaryDirectory(prefix="hearthstone-linux-proton-") as temp_name:
        release = http.fetch_github_release(PROTON_REPOSITORY, config.proton_version)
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
        temp_dir = Path(temp_name)
        archive = temp_dir / Path(archive_url).name
        checksum = temp_dir / Path(checksum_url).name
        context.announce(f"download {archive_url}")
        http.download(archive_url, archive)
        http.download(checksum_url, checksum)
        checksum_parts = checksum.read_text(encoding="utf-8").split()
        if not checksum_parts:
            raise HearthstoneError(f"empty SHA-512 checksum file: {checksum.name}")

        expected = checksum_parts[0].lower()
        actual = sha512(archive)
        if actual != expected:
            raise HearthstoneError("GE-Proton SHA-512 checksum mismatch")

        config.compatibility_tools.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".hearthstone-linux-proton-", dir=config.compatibility_tools
        ) as stage_name:
            stage_dir = Path(stage_name)
            safe_extract_tar(archive, stage_dir)
            extracted = resolve_proton_dir(stage_dir, config.proton_version)
            if not (extracted / "proton").is_file():
                raise HearthstoneError(f"archive did not create {config.proton_dir}")

            destination = config.compatibility_tools / extracted.name
            if destination.exists() or destination.is_symlink():
                if destination.is_dir() and not destination.is_symlink():
                    shutil.rmtree(destination)
                else:
                    destination.unlink()

            extracted.replace(destination)

    proton_dir = resolve_proton_dir(config.compatibility_tools, config.proton_version)
    if not (proton_dir / "proton").is_file():
        raise HearthstoneError(f"archive did not create {proton_dir}")

    return proton_dir


def install_battlenet(
    context: OperationContext, http: HttpClient, url: str, app_config: HearthstoneConfig
) -> None:
    if context.config.battlenet_exe.is_file():
        context.announce("Battle.net already installed")
        return

    if context.config.dry_run:
        context.announce(f"would download and run Battle.net installer from {url}")
        return

    with tempfile.TemporaryDirectory(prefix="hearthstone-linux-bnet-") as temp_name:
        installer = Path(temp_name) / "Battle.net-Setup.exe"
        http.download(url, installer)
        context.run(
            [*umu_command(), str(installer)],
            env=proton_environment(context.config, app_config),
        )

    if not context.config.battlenet_exe.is_file():
        raise HearthstoneError(
            "Battle.net was not installed; complete its interactive installer and retry"
        )


def _load_hdt_config_xml(path: Path) -> tuple[str, ET.Element]:
    try:
        text = path.read_text(encoding="utf-8-sig")
        parser = SafeElementTree.DefusedXMLParser(target=ET.TreeBuilder(insert_comments=True))
        parser.feed(text)
        root = parser.close()
    except (OSError, SafeElementTree.ParseError, DefusedXmlException) as e:
        raise HearthstoneError(f"cannot parse HDT configuration {path}: {e}") from e

    if root.tag != "Config":
        raise HearthstoneError(f"HDT configuration has no Config root element: {path}")

    return text, root


def update_hdt_config(
    context: OperationContext,
    path: Path,
    values: dict[str, str],
    *,
    tracker_top_floor: int | None = None,
) -> None:
    """Set top-level HDT config.xml elements, adding missing ones, and clamp a negative tracker top."""
    text, root = _load_hdt_config_xml(path)
    changed = False
    for name, value in values.items():
        child = root.find(name)
        if child is None:
            child = ET.SubElement(root, name)
            if len(root) > 1:
                previous = root[-2]
                child.tail = previous.tail
                if root.text and root.text.isspace():
                    previous.tail = root.text

        if child.text != value:
            child.text = value
            changed = True

    if tracker_top_floor is not None:
        top = root.find("TrackerWindowTop")
        if top is not None and top.text is not None and re.fullmatch(r"-\d+", top.text.strip()):
            top.text = str(tracker_top_floor)
            changed = True

    if not changed:
        return

    declaration = re.match(r"\s*<\?xml.*?\?>", text, re.DOTALL)
    xml_declaration = declaration.group(0).lstrip() + "\n" if declaration else ""
    context.write_text(path, xml_declaration + ET.tostring(root, encoding="unicode"))


def install_hdt(
    context: OperationContext,
    http: HttpClient,
    asset_url: str | None,
    app_config: HearthstoneConfig,
) -> None:
    version = context.config.hdt_version
    if context.config.dry_run:
        context.announce(f"would install HDT {version} with its native Velopack updater")
        return

    profile = context.config.hdt_profile_dir
    had_updater = (context.config.hdt_install_dir / "Update.exe").is_file()
    with tempfile.TemporaryDirectory(prefix="hearthstone-linux-hdt-") as temp_name:
        if asset_url is None:
            release = http.fetch_github_release(
                HDT_REPOSITORY, None if version == "latest" else version
            )
            asset_url = release.require_asset_url(
                lambda name: name == "HDT-Installer.exe",
                "HDT-Installer.exe",
            )

        context.backup(profile)
        context.backup(context.config.hdt_install_dir)
        installer = Path(temp_name) / "HDT-Installer.exe"
        http.download(asset_url, installer)
        context.run(
            [*umu_command(), str(installer), "--silent"],
            env=proton_environment(context.config, app_config),
        )

    if not (context.config.hdt_install_dir / "Update.exe").is_file() or not (
        context.config.hdt_current_exe.is_file() or context.config.hdt_exe.is_file()
    ):
        raise HearthstoneError("HDT installer did not create a complete Velopack installation")

    if not had_updater and (profile / "config.xml").is_file():
        update_hdt_config(context, profile / "config.xml", {"CheckForUpdates": "true"})


def configure_hdt_and_logs(context: OperationContext, hdt_settings: HdtSettings) -> None:
    context.write_text(context.config.hearthstone_data_dir / "log.config", LOG_CONFIG)
    config_path = context.config.hdt_profile_dir / "config.xml"
    hide_bg = str(hdt_settings.hide_in_background).lower()
    hide_menu = str(hdt_settings.hide_menu_overlay_in_background).lower()
    card_animations = str(hdt_settings.overlay_card_animations).lower()
    if config_path.exists():
        update_hdt_config(
            context,
            config_path,
            {
                "HideInBackground": hide_bg,
                "HideMenuOverlayInBackground": hide_menu,
                "OverlayCardAnimations": card_animations,
                "OverlayCardAnimationsOpacity": card_animations,
            },
            tracker_top_floor=hdt_settings.tracker_top_floor,
        )
    else:
        updates = str((context.config.hdt_install_dir / "Update.exe").is_file()).lower()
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
        context.write_text(config_path, minimal)


def configure_hearthstone_options(
    context: OperationContext, app_config: HearthstoneConfig
) -> HearthstoneConfig:
    """Write config.toml when missing, seeding game settings from options.txt, then sync options.txt.

    Returns the configuration that is now in effect.
    """
    toml_path = context.config.config_path
    options_path = context.config.hearthstone_data_dir / "options.txt"
    current_text = ""
    if options_path.is_file():
        try:
            current_text = options_path.read_text(encoding="utf-8")
        except OSError as e:
            raise HearthstoneError(f"cannot read Hearthstone options {options_path}: {e}") from e

    if not toml_path.is_file():
        game = GameSettings.from_options_txt(current_text) if current_text else GameSettings()
        app_config = app_config.model_copy(update={"game": game})
        context.write_text(toml_path, app_config.to_toml())

    updated_text = app_config.game.apply_to_options_txt(current_text)
    context.write_text(options_path, updated_text)
    return app_config


def remove_forced_screen_arguments(arguments: str) -> str:
    if not arguments or not arguments.strip():
        return ""

    try:
        parts = shlex.split(arguments, posix=False)
    except ValueError:
        return arguments

    remaining: list[str] = []
    index = 0
    while index < len(parts):
        part = parts[index]
        if part in ("-screen-width", "-screen-height") and index + 1 < len(parts):
            index += 2
            continue

        if part == "-screen-fullscreen" and index + 1 < len(parts) and parts[index + 1] == "0":
            index += 2
            continue

        remaining.append(part)
        index += 1

    return " ".join(remaining)


def configure_battlenet(context: OperationContext) -> bool:
    path = context.config.user_dir / "AppData/Roaming/Battle.net/Battle.net.config"
    if not path.exists():
        context.announce("Battle.net config not found; skip Battle.net settings")
        return False

    config = load_json_object(path)
    client = config.setdefault("Client", {})
    if not isinstance(client, dict):
        raise HearthstoneError(f"invalid Client object in {path}")

    games = config.setdefault("Games", {})
    if not isinstance(games, dict):
        raise HearthstoneError(f"invalid Games object in {path}")

    hearthstone = games.setdefault("hs_beta", {})
    if not isinstance(hearthstone, dict):
        raise HearthstoneError(f"invalid Hearthstone object in {path}")

    client["HardwareAcceleration"] = "false"
    arguments = str(hearthstone.get("AdditionalLaunchArguments", ""))
    hearthstone["AdditionalLaunchArguments"] = remove_forced_screen_arguments(arguments).strip()
    context.write_json(path, config)

    return True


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


def write_launcher(context: OperationContext, hdt_settings: HdtSettings | None = None) -> None:
    scale = format(context.config.scale, "g")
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
    context.write_text(context.config.launcher_path, "\n".join(lines) + "\n")
