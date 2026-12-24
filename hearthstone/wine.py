from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from hearthstone.distro import find_umu_run
from hearthstone.errors import HearthstoneError
from hearthstone.io import OperationContext
from hearthstone.settings import GameSettings, HearthstoneConfig, InstallConfig


def umu_command() -> list[str]:
    installed = find_umu_run()
    if installed:
        return [str(installed)]

    raise HearthstoneError("umu-run is missing; run 'hearthstone install' or install umu-launcher")


def windows_path(path: Path) -> str:
    return "Z:" + str(path.resolve()).replace("/", "\\")


def proton_environment(
    config: InstallConfig,
    app_config: HearthstoneConfig | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    # Desktop Vulkan ICD filters can hide 32-bit drivers that 32-bit Battle.net needs.
    for key in (
        "WINE_DISABLE_FULLSCREEN_HACK",
        "PROTON_REMOTE_DEBUG",
        "VK_DRIVER_FILES",
        "VK_ICD_FILENAMES",
    ):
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
        }
    )

    if app_config is not None:
        overrides = app_config.runtime.format_dll_overrides()
        if overrides:
            existing = env.get("WINEDLLOVERRIDES", "").strip(";")
            env["WINEDLLOVERRIDES"] = f"{existing};{overrides}" if existing else overrides

        for key, value in app_config.runtime.env.items():
            env[key] = value

    return env


def wine_environment(
    config: InstallConfig,
    app_config: HearthstoneConfig | None = None,
) -> dict[str, str]:
    env = proton_environment(config, app_config)
    proton_bin = config.proton_dir / "files/bin"
    env["WINE"] = str(proton_bin / "wine")
    env["WINESERVER"] = str(proton_bin / "wineserver")
    env["WINEPREFIX"] = str(config.prefix)
    env["WINEARCH"] = "win64"
    return env


def has_native_dotnet(prefix: Path) -> bool:
    registry = prefix / "system.reg"
    if not registry.is_file():
        return False

    try:
        text = registry.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    for section in re.finditer(
        r"^\[Software\\\\(?:Wow6432Node\\\\)?Microsoft\\\\NET Framework Setup\\\\NDP\\\\v4\\\\Full\][^\n]*\n(.*?)(?=^\[|\Z)",
        text,
        re.IGNORECASE | re.MULTILINE | re.DOTALL,
    ):
        match = re.search(
            r'^"Release"=dword:([0-9a-fA-F]+)\s*$',
            section.group(1),
            re.IGNORECASE | re.MULTILINE,
        )
        if match and int(match.group(1), 16) >= 528040:
            return True

    return False


def ensure_prefix(context: OperationContext, app_config: HearthstoneConfig) -> None:
    prefix = context.config.prefix
    if (prefix / "drive_c").is_dir():
        return

    verb = "would initialize" if context.config.dry_run else "initialize"
    context.announce(f"{verb} Wine prefix {prefix}")
    if context.config.dry_run:
        return

    prefix.mkdir(parents=True, exist_ok=True)
    context.run(
        [*umu_command(), "wineboot", "-u"], env=proton_environment(context.config, app_config)
    )
    pfx = prefix / "pfx"
    if not pfx.exists():
        pfx.symlink_to(".")


def install_dotnet(context: OperationContext, app_config: HearthstoneConfig) -> None:
    if has_native_dotnet(context.config.prefix):
        context.announce("native .NET Framework 4.8 already present")
        return

    context.announce("install native .NET Framework 4.8 and core fonts (this takes a while)")
    context.run(
        ["winetricks", "-q", "dotnet48", "corefonts"],
        env=wine_environment(context.config, app_config),
    )


def _expected_unity_display_dwords(game: GameSettings) -> dict[str, int]:
    dwords: dict[str, int] = {
        "Screenmanager Fullscreen mode_h3630240806": 1 if game.graphics_fullscreen else 3,
        "Screenmanager Resolution Use Native_h1405027254": 1 if game.graphics_fullscreen else 0,
    }
    if game.graphics_width is not None:
        dwords["Screenmanager Resolution Width_h182942802"] = game.graphics_width
        dwords["Screenmanager Resolution Window Width_h2524650974"] = game.graphics_width

    if game.graphics_height is not None:
        dwords["Screenmanager Resolution Height_h2627697771"] = game.graphics_height
        dwords["Screenmanager Resolution Window Height_h1684712807"] = game.graphics_height

    return dwords


def has_unity_display_registry_drifted(prefix: Path, game: GameSettings) -> bool:
    """Return whether user.reg's Unity Screenmanager mode or resolution differs from config."""
    registry = prefix / "user.reg"
    if not registry.is_file():
        return False

    try:
        text = registry.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    section = re.search(
        r"^\[Software\\\\Blizzard Entertainment\\\\Hearthstone\][^\n]*\n(.*?)(?=^\[|\Z)",
        text,
        re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    if not section:
        return False

    actual = {
        name.lower(): int(raw_value, 16)
        for name, raw_value in re.findall(
            r'^"([^"]+)"=dword:([0-9a-fA-F]+)\s*$',
            section.group(1),
            re.MULTILINE,
        )
    }
    return any(
        actual.get(name.lower()) != value
        for name, value in _expected_unity_display_dwords(game).items()
    )


def configure_scaling(context: OperationContext, app_config: HearthstoneConfig) -> None:
    dpi = round(96 * context.config.scale)
    verb = "would set" if context.config.dry_run else "set"
    context.announce(f"{verb} Wine UI scaling to {dpi} DPI ({context.config.scale:g}x)")
    if context.config.dry_run:
        return

    game = app_config.game
    unity_dwords = {
        **_expected_unity_display_dwords(game),
        "Screenmanager Window Position X_h4088080503": game.winposx,
        "Screenmanager Window Position Y_h4088080502": game.winposy,
    }
    unity_lines = [
        "[HKEY_CURRENT_USER\\Software\\Blizzard Entertainment\\Hearthstone]",
        *(f'"{name}"=dword:{value:08x}' for name, value in unity_dwords.items()),
    ]

    sections = [
        "Windows Registry Editor Version 5.00",
        f"""[HKEY_CURRENT_USER\\Control Panel\\Desktop]
"LogPixels"=dword:{dpi:08x}
"Win8DpiScaling"=dword:00000001""",
        f"""[HKEY_CURRENT_USER\\Software\\Wine\\Fonts]
"LogPixels"=dword:{dpi:08x}""",
    ]
    if app_config.desktop.dark_wine_colors:
        sections.append(
            """[HKEY_CURRENT_USER\\Control Panel\\Colors]
"Window"="0 0 0"
"AppWorkSpace"="0 0 0"
"Background"="0 0 0\""""
        )

    sections.append("\n".join(unity_lines))
    path = context.config.prefix / "display.reg"
    context.write_text(path, "\n\n".join(sections) + "\n")
    context.run(
        [*umu_command(), "regedit", "/S", str(path)],
        env=proton_environment(context.config, app_config),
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
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue

        lowered = command.lower().replace("\\", "/")
        for needle in needles:
            if needle in lowered:
                matches.add(needle)

    return sorted(matches)


def systemd_display_environment() -> dict[str, str]:
    """Return the display variables the systemd user manager holds for this session."""
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return {}

    try:
        process = subprocess.run(
            [systemctl, "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {}

    if process.returncode:
        return {}

    keys = {"DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"}
    return {
        key: value
        for line in process.stdout.splitlines()
        for key, separator, value in [line.partition("=")]
        if separator and key in keys
    }


@dataclass(frozen=True)
class WineSession:
    """A running wineserver sandbox for one prefix, joinable through nsenter."""

    pid: int
    env: dict[str, str]

    @classmethod
    def discover(cls, prefix: Path, proc_root: Path = Path("/proc")) -> WineSession | None:
        target_prefix = prefix.resolve()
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
                session_prefix = env.get("WINEPREFIX")
                if session_prefix and Path(session_prefix).resolve() == target_prefix:
                    return cls(int(process.name), env)
            except OSError:
                continue

        return None

    def join_command(self, fallback_proton_dir: Path, arguments: list[str]) -> list[str]:
        nsenter = shutil.which("nsenter")
        if nsenter is None:
            raise HearthstoneError(
                "nsenter is required to join the running Hearthstone Wine sandbox"
            )

        return [
            nsenter,
            "--target",
            str(self.pid),
            "--user",
            "--mount",
            "--preserve-credentials",
            str(self.wine_binary(fallback_proton_dir)),
            *arguments,
        ]

    def wine_binary(self, fallback_proton_dir: Path) -> Path:
        proton_path = self.env.get("PROTONPATH")
        if proton_path:
            candidate = Path(proton_path) / "files/bin/wine"
            if candidate.is_file():
                return candidate

        try:
            server_exe = Path(f"/proc/{self.pid}/exe").readlink()
            candidate = server_exe.with_name("wine")
            if candidate.is_file():
                return candidate
        except OSError:
            pass

        return fallback_proton_dir / "files/bin/wine"
