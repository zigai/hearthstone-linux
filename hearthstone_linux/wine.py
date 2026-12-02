from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from hearthstone_linux.errors import SetupError
from hearthstone_linux.io import OperationContext
from hearthstone_linux.settings import HearthstoneSettings, InstallConfig


def umu_command() -> list[str]:
    installed = shutil.which("umu-run")
    if installed:
        return [installed]

    raise SetupError("umu-run is missing; install the umu-launcher package")


def windows_path(path: Path) -> str:
    return "Z:" + str(path.resolve()).replace("/", "\\")


def proton_environment(
    config: InstallConfig,
    game_settings: HearthstoneSettings | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("WINE_DISABLE_FULLSCREEN_HACK", "PROTON_REMOTE_DEBUG"):
        env.pop(key, None)

    env.update(
        {
            "WINEPREFIX": str(config.prefix),
            "PROTONPATH": str(config.proton_dir),
            "STEAM_COMPAT_INSTALL_PATH": str(
                config.prefix / "drive_c/Program Files (x86)/Battle.net"
            ),
            "GAMEID": "umu-default",
            "PROTON_USE_XALIA": "0",
            # Join the running Wine session instead of waiting for Battle.net Agent to exit.
            "PROTON_VERB": "run",
            "PROTON_ENABLE_WAYLAND": "0",
            # ntsync hangs wineboot/rundll32 during prefix updates on this setup.
            "PROTON_NO_NTSYNC": "1",
        }
    )

    if game_settings is not None:
        overrides = game_settings.format_dll_overrides()
        if overrides:
            existing = env.get("WINEDLLOVERRIDES", "").strip(";")
            env["WINEDLLOVERRIDES"] = f"{existing};{overrides}" if existing else overrides

        for key, value in game_settings.env.items():
            env[key] = value

    return env


def wine_environment(
    config: InstallConfig,
    game_settings: HearthstoneSettings | None = None,
) -> dict[str, str]:
    env = proton_environment(config, game_settings)
    proton_bin = config.proton_dir / "files/bin"
    env["WINE"] = str(proton_bin / "wine")
    env["WINESERVER"] = str(proton_bin / "wineserver")
    env["WINEPREFIX"] = str(config.prefix)
    env["WINEARCH"] = "win64"
    return env


def native_dotnet_installed(prefix: Path) -> bool:
    registry = prefix / "system.reg"
    if not registry.is_file():
        return False

    try:
        text = registry.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    match = re.search(
        r"\[Software\\\\(?:Wow6432Node\\\\)?Microsoft\\\\NET Framework Setup\\\\NDP\\\\v4\\\\Full\][^\[]*"
        r'"Release"=dword:([0-9a-fA-F]+)',
        text,
        re.IGNORECASE,
    )
    if not match:
        return False

    return int(match.group(1), 16) >= 528040


def ensure_prefix(ctx: OperationContext, game_settings: HearthstoneSettings) -> None:
    prefix = ctx.config.prefix
    if (prefix / "drive_c").is_dir():
        return

    verb = "would initialize" if ctx.config.dry_run else "initialize"
    ctx.announce(f"{verb} Wine prefix {prefix}")
    if ctx.config.dry_run:
        return

    prefix.mkdir(parents=True, exist_ok=True)
    ctx.run([*umu_command(), "wineboot", "-u"], env=proton_environment(ctx.config, game_settings))
    pfx = prefix / "pfx"
    if not pfx.exists():
        pfx.symlink_to(".")


def install_dotnet(ctx: OperationContext, game_settings: HearthstoneSettings) -> None:
    if native_dotnet_installed(ctx.config.prefix):
        ctx.announce("native .NET Framework 4.8 already present")
        return

    ctx.announce("install native .NET Framework 4.8 and core fonts (this takes a while)")
    ctx.run(
        ["winetricks", "-q", "dotnet48", "corefonts"],
        env=wine_environment(ctx.config, game_settings),
    )


def configure_scaling(ctx: OperationContext, game_settings: HearthstoneSettings) -> None:
    dpi = round(96 * ctx.config.scale)
    verb = "would set" if ctx.config.dry_run else "set"
    ctx.announce(f"{verb} Wine UI scaling to {dpi} DPI ({ctx.config.scale:g}x)")
    if ctx.config.dry_run:
        return

    fullscreen_mode = 1 if game_settings.graphics_fullscreen else 3
    use_native = 1 if game_settings.graphics_fullscreen else 0
    unity_lines = [
        "[HKEY_CURRENT_USER\\Software\\Blizzard Entertainment\\Hearthstone]",
        f'"Screenmanager Fullscreen mode_h3630240806"=dword:{fullscreen_mode:08x}',
        f'"Screenmanager Resolution Use Native_h1405027254"=dword:{use_native:08x}',
        f'"Screenmanager Window Position X_h4088080503"=dword:{game_settings.winposx:08x}',
        f'"Screenmanager Window Position Y_h4088080502"=dword:{game_settings.winposy:08x}',
    ]
    if game_settings.graphics_width is not None:
        unity_lines.append(
            f'"Screenmanager Resolution Width_h182942802"=dword:{game_settings.graphics_width:08x}'
        )
        unity_lines.append(
            f'"Screenmanager Resolution Window Width_h2524650974"=dword:{game_settings.graphics_width:08x}'
        )
    if game_settings.graphics_height is not None:
        unity_lines.append(
            f'"Screenmanager Resolution Height_h2627697771"=dword:{game_settings.graphics_height:08x}'
        )
        unity_lines.append(
            f'"Screenmanager Resolution Window Height_h1684712807"=dword:{game_settings.graphics_height:08x}'
        )
    unity_block = "\n".join(unity_lines)

    path = ctx.config.prefix / "display.reg"
    ctx.write_text(
        path,
        f"""Windows Registry Editor Version 5.00

[HKEY_CURRENT_USER\\Control Panel\\Desktop]
"LogPixels"=dword:{dpi:08x}
"Win8DpiScaling"=dword:00000001

[HKEY_CURRENT_USER\\Software\\Wine\\Fonts]
"LogPixels"=dword:{dpi:08x}

[HKEY_CURRENT_USER\\Control Panel\\Colors]
"Window"="0 0 0"
"AppWorkSpace"="0 0 0"
"Background"="0 0 0"

{unity_block}
""",
    )
    ctx.run(
        [*umu_command(), "regedit", "/S", str(path)],
        env=proton_environment(ctx.config, game_settings),
    )


def find_running_windows_programs(proc_root: Path = Path("/proc")) -> list[str]:
    needles = (
        "hearthstone.exe",
        "battle.net.exe",
        "hearthstone deck tracker.exe",
        "hearthstonedecktracker.exe",
        "hdtupdate.exe",
        "hdtupdate_new.exe",
        "hearthstonedecktracker/update.exe",
        "hdt-installer.exe",
    )
    matches: set[str] = set()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue

        try:
            command = (
                (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            )
        except OSError:
            continue

        lowered = command.lower().replace("\\", "/")
        for needle in needles:
            if needle in lowered:
                matches.add(needle)

    return sorted(matches)


def desktop_environment() -> dict[str, str]:
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return {}

    try:
        result = subprocess.run(
            [systemctl, "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {}

    if result.returncode:
        return {}

    keys = {"DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"}
    return {
        key: value
        for line in result.stdout.splitlines()
        for key, separator, value in [line.partition("=")]
        if separator and key in keys
    }


def find_wine_session(
    config: InstallConfig,
    proc_root: Path = Path("/proc"),
) -> tuple[int, dict[str, str]] | None:
    target_prefix = config.prefix.resolve()
    for process in proc_root.iterdir():
        if not process.name.isdigit():
            continue

        try:
            if process.stat().st_uid != os.getuid():
                continue

            if (process / "comm").read_text(encoding="utf-8").strip() != "wineserver":
                continue

            env = dict(
                entry.decode(errors="surrogateescape").split("=", 1)
                for entry in (process / "environ").read_bytes().split(b"\0")
                if b"=" in entry
            )
            prefix = env.get("WINEPREFIX")
            if prefix and Path(prefix).resolve() == target_prefix:
                return int(process.name), env
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            continue

    return None


def session_wine_binary(config: InstallConfig, pid: int, env: dict[str, str]) -> Path:
    proton_path = env.get("PROTONPATH")
    if proton_path:
        candidate = Path(proton_path) / "files/bin/wine"
        if candidate.is_file():
            return candidate

    try:
        server_exe = Path(os.readlink(f"/proc/{pid}/exe"))
        candidate = server_exe.with_name("wine")
        if candidate.is_file():
            return candidate
    except OSError:
        pass

    return config.proton_dir / "files/bin/wine"
