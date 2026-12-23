from __future__ import annotations

import json
import re
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

from platformdirs import user_config_path, user_data_path

from hearthstone.io import IniFile, OperationContext
from hearthstone.overlay_helper import OVERLAY_DBUS_SERVICE
from hearthstone.settings import HearthstoneConfig

KWIN_SCRIPT_ID = "hearthstone-hdt-overlay"

KWIN_METADATA: dict[str, object] = {
    "KPackageStructure": "KWin/Script",
    "KPlugin": {
        "Authors": [{"Name": "hearthstone-linux"}],
        "Description": "Manages Hearthstone Deck Tracker overlay visibility, stacking, and alignment",
        "EnabledByDefault": True,
        "Id": KWIN_SCRIPT_ID,
        "License": "GPL-3.0",
        "Name": "Hearthstone HDT Overlay Compatibility",
        "Version": "2.3",
    },
    "X-Plasma-API": "javascript",
}


def xdg_data_root() -> Path:
    return Path(user_data_path())


def xdg_config_root() -> Path:
    return Path(user_config_path())


def kwin_script_path() -> Path:
    return xdg_data_root() / "kwin/scripts" / KWIN_SCRIPT_ID / "contents/code/main.js"


def dbus_service_path() -> Path:
    return xdg_data_root() / "dbus-1/services" / f"{OVERLAY_DBUS_SERVICE}.service"


def render_dbus_service(executable: str) -> str:
    command = f'"{executable}"' if " " in executable else executable
    return f"[D-BUS Service]\nName={OVERLAY_DBUS_SERVICE}\nExec={command} overlay-helper\n"


def render_overlay_script(primary_display: str | None, *, start_maximized: bool = True) -> str:
    template = files("hearthstone.assets").joinpath("overlay.js").read_text(encoding="utf-8")
    target = (primary_display or "").strip()
    replacements = {
        '"__PRIMARY_DISPLAY__"': json.dumps(target),
        "__START_MAXIMIZED__": "true" if start_maximized else "false",
    }
    return re.sub("|".join(map(re.escape, replacements)), lambda m: replacements[m.group()], template)


def cli_executable() -> str:
    return shutil.which("hearthstone") or "hearthstone"


def configure_desktop(ctx: OperationContext) -> None:
    data_root = xdg_data_root()
    icons = data_root / "hearthstone/icons"
    hicolor = data_root / "icons/hicolor/256x256/apps"
    applications = data_root / "applications"
    entries = (
        ("battlenet", "Battle.net", "battlenet", ctx.config.battle_net_exe, "130"),
        (
            "hearthstone",
            "Hearthstone",
            "hearthstone",
            ctx.config.hearthstone_dir / "Hearthstone.exe",
            "103",
        ),
        (
            "hearthstone-deck-tracker",
            "Hearthstone Deck Tracker",
            "hdt",
            ctx.config.hdt_exe,
            "32512",
        ),
    )
    executable_cmd = cli_executable()
    wrestool = shutil.which("wrestool")
    icotool = shutil.which("icotool")
    for identifier, name, app, executable, resource in entries:
        ico_path = icons / f"{identifier}.ico"
        png_path = icons / f"{identifier}.png"
        hicolor_png = hicolor / f"{identifier}.png"

        if wrestool and executable.exists() and not ctx.config.dry_run:
            result = subprocess.run(
                [wrestool, "-x", "-t14", f"--name={resource}", str(executable)],
                capture_output=True,
                check=False,
            )
            if result.returncode == 0 and result.stdout:
                icons.mkdir(parents=True, exist_ok=True)
                ico_path.write_bytes(result.stdout)

        if ico_path.is_file() and not ctx.config.dry_run:
            if icotool:
                subprocess.run(
                    [icotool, "-x", "--width=256", "-o", str(png_path), str(ico_path)],
                    capture_output=True,
                    check=False,
                )

            if png_path.is_file():
                hicolor.mkdir(parents=True, exist_ok=True)
                shutil.copy2(png_path, hicolor_png)

        icon_target = png_path if png_path.exists() else (ico_path if ico_path.exists() else None)
        icon_value = str(icon_target) if icon_target else "applications-games"
        command = f'"{executable_cmd}" launch --app {app} --prefix "{ctx.config.prefix}"'
        ctx.write_text(
            applications / f"{identifier}.desktop",
            f"""[Desktop Entry]
Type=Application
Name={name}
Exec={command}
Icon={icon_value}
Terminal=false
Categories=Game;
StartupNotify=false
""",
        )

    if shutil.which("kbuildsycoca6"):
        ctx.run(["kbuildsycoca6", "--noincremental"], check=False)

    if shutil.which("update-desktop-database"):
        ctx.run(["update-desktop-database", str(applications)], check=False)

    if shutil.which("gtk-update-icon-cache") and (data_root / "icons/hicolor").is_dir():
        ctx.run(
            ["gtk-update-icon-cache", "-q", "-t", str(data_root / "icons/hicolor")], check=False
        )


def configure_kde(
    ctx: OperationContext,
    app_config: HearthstoneConfig,
    *,
    reload_desktop: bool,
) -> None:
    data_root = xdg_data_root()
    config_root = xdg_config_root()
    script_root = data_root / "kwin/scripts" / KWIN_SCRIPT_ID
    ctx.write_json(script_root / "metadata.json", KWIN_METADATA)
    ctx.write_text(
        script_root / "contents/code/main.js",
        render_overlay_script(
            app_config.desktop.primary_display,
            start_maximized=app_config.game.start_maximized
            and not app_config.game.graphics_fullscreen,
        ),
    )
    ctx.write_text(dbus_service_path(), render_dbus_service(cli_executable()))
    kwinrc = IniFile.load(config_root / "kwinrc")
    kwinrc.update_section("Plugins", {f"{KWIN_SCRIPT_ID}Enabled": "true"})
    kwinrc.save(ctx)

    rules = IniFile.load(config_root / "kwinrulesrc")
    rule_names = [
        "hearthstone-launcher-console-hidden",
        "hearthstone-battlenet",
        "hearthstone-game",
        "hearthstone-tracker",
    ]
    existing_general = rules.section("General")
    raw_order = existing_general.get("Order") or existing_general.get("rules", "")
    names = [name for name in raw_order.split(",") if name]
    for name in rule_names:
        if name not in names:
            names.append(name)

    rules.update_section("General", {"Order": ",".join(names)})
    rules.update_section(
        rule_names[0],
        {
            "Description": "Hide the combined Hearthstone launcher console from taskbar and Alt-Tab",
            "Enabled": "true",
            "skipswitcher": "true",
            "skipswitcherrule": "2",
            "skiptaskbar": "true",
            "skiptaskbarrule": "2",
            "title": "launch-battlenet-and-hdt.bat",
            "titlematch": "2",
            "wmclass": "steam_app_default",
            "wmclasscomplete": "false",
            "wmclassmatch": "1",
        },
    )
    for rule, title, desktop in (
        ("hearthstone-battlenet", r"^Battle\\.net(?: Login)?$", "battlenet"),
        ("hearthstone-game", "^Hearthstone$", "hearthstone"),
        ("hearthstone-tracker", "^Hearthstone Deck Tracker.*$", "hearthstone-deck-tracker"),
    ):
        existing_rule = rules.section(rule)
        rule_values = {
            "wmclass": r"steam_app_.*|hearthstone.*|battle\\.net.*",
            "wmclassmatch": "3",
            "wmclasscomplete": "false",
            "title": title,
            "titlematch": "3",
            "desktopfile": desktop,
            "desktopfilerule": "2",
        }
        if "Description" not in existing_rule:
            rule_values["Description"] = f"Hearthstone stack: {desktop} taskbar identity"

        rules.update_section(rule, rule_values)

    rules.save(ctx)

    if shutil.which("qdbus6"):
        ctx.run(
            [
                "qdbus6",
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus.ReloadConfig",
            ],
            check=False,
        )
        ctx.run(["qdbus6", "org.kde.KWin", "/KWin", "reconfigure"], check=False)
        script_path = script_root / "contents/code/main.js"
        ctx.run(
            [
                "qdbus6",
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting.unloadScript",
                KWIN_SCRIPT_ID,
            ],
            check=False,
        )
        ctx.run(
            [
                "qdbus6",
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting.loadScript",
                str(script_path),
                KWIN_SCRIPT_ID,
            ],
            check=False,
        )
        ctx.run(
            ["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.start"],
            check=False,
        )

    if reload_desktop:
        if shutil.which("qdbus6"):
            ctx.run(["qdbus6", "org.kde.KWin", "/KWin", "reconfigure"], check=False)

        if shutil.which("systemctl"):
            ctx.run(["systemctl", "--user", "restart", "plasma-plasmashell.service"], check=False)
