from __future__ import annotations

import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path
from typing import Any

from hearthstone_linux.io import (
    OperationContext,
    read_ini_section,
    remove_ini_section,
    update_ini_section,
)
from hearthstone_linux.settings import HearthstoneSettings

KWIN_SCRIPT_ID = "hearthstone-hdt-overlay"

KWIN_METADATA: dict[str, Any] = {
    "KPackageStructure": "KWin/Script",
    "KPlugin": {
        "Authors": [{"Name": "hearthstone-linux"}],
        "Description": "Manages Hearthstone Deck Tracker overlay visibility, stacking, and alignment",
        "EnabledByDefault": True,
        "Id": KWIN_SCRIPT_ID,
        "License": "MIT",
        "Name": "Hearthstone HDT Overlay Compatibility",
        "Version": "2.1",
    },
    "X-Plasma-API": "javascript",
}


def render_overlay_script(primary_display: str | None, *, start_maximized: bool = True) -> str:
    template = files("hearthstone_linux.assets").joinpath("overlay.js").read_text(encoding="utf-8")
    target = (primary_display or "").strip()
    rendered = template.replace('"__PRIMARY_DISPLAY__"', json.dumps(target), 1)
    return rendered.replace("__START_MAXIMIZED__", "true" if start_maximized else "false", 1)


def cli_executable() -> str:
    return shutil.which("hearthstone") or "hearthstone"


def configure_desktop(ctx: OperationContext) -> None:
    icons = Path.home() / ".local/share/hearthstone/icons"
    hicolor = Path.home() / ".local/share/icons/hicolor/256x256/apps"
    applications = Path.home() / ".local/share/applications"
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
    for identifier, name, app, executable, resource in entries:
        ico_path = icons / f"{identifier}.ico"
        png_path = icons / f"{identifier}.png"
        hicolor_png = hicolor / f"{identifier}.png"

        if shutil.which("wrestool") and executable.exists() and not ctx.config.dry_run:
            result = subprocess.run(
                ["wrestool", "-x", "-t14", f"--name={resource}", str(executable)],
                capture_output=True,
                check=False,
            )
            if result.returncode == 0 and result.stdout:
                icons.mkdir(parents=True, exist_ok=True)
                ico_path.write_bytes(result.stdout)

        if ico_path.is_file() and not ctx.config.dry_run:
            if shutil.which("icotool"):
                subprocess.run(
                    ["icotool", "-x", "--width=256", "-o", str(png_path), str(ico_path)],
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

    ctx.run(["kbuildsycoca6", "--noincremental"], check=False)


def configure_kde(
    ctx: OperationContext,
    game_settings: HearthstoneSettings,
    *,
    reload_desktop: bool,
) -> None:
    home = Path.home()
    script_root = home / ".local/share/kwin/scripts" / KWIN_SCRIPT_ID
    ctx.write_json(script_root / "metadata.json", KWIN_METADATA)
    ctx.write_text(
        script_root / "contents/code/main.js",
        render_overlay_script(
            game_settings.primary_display,
            start_maximized=game_settings.start_maximized and not game_settings.graphics_fullscreen,
        ),
    )
    kwinrc = home / ".config/kwinrc"
    update_ini_section(ctx, kwinrc, "Plugins", {f"{KWIN_SCRIPT_ID}Enabled": "true"})

    rules_path = home / ".config/kwinrulesrc"
    legacy_rules = {
        "hearthstone-overlay-compatible",
        "hshs-battlenet",
        "hshs-game",
        "hshs-tracker",
    }
    rule_names = [
        "hearthstone-launcher-console-hidden",
        "hearthstone-battlenet",
        "hearthstone-game",
        "hearthstone-tracker",
    ]
    existing_general = read_ini_section(rules_path, "General")
    raw_order = existing_general.get("Order") or existing_general.get("rules", "")
    names = [name for name in raw_order.split(",") if name and name not in legacy_rules]
    for name in rule_names:
        if name not in names:
            names.append(name)

    update_ini_section(ctx, rules_path, "General", {"Order": ",".join(names)})
    for legacy in legacy_rules:
        remove_ini_section(ctx, rules_path, legacy)

    update_ini_section(
        ctx,
        rules_path,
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
        existing_rule = read_ini_section(rules_path, rule)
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

        update_ini_section(ctx, rules_path, rule, rule_values)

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
        ctx.run(["qdbus6", "org.kde.KWin", "/KWin", "reconfigure"], check=False)
        ctx.run(["systemctl", "--user", "restart", "plasma-plasmashell.service"], check=False)
