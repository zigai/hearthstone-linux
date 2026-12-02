from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from platformdirs import user_config_path
from pydantic import BaseModel, Field, field_validator

from hearthstone_linux.errors import SetupError

APP_VERSION = "0.1.0"
DEFAULT_PREFIX = Path.home() / "Games/Hearthstone"
DEFAULT_PROTON_VERSION = "GE-Proton10-34"
DEFAULT_HDT_VERSION = "latest"
DEFAULT_SCALE = 1.75
DEFAULT_COMPAT_TOOLS = Path.home() / ".local/share/Steam/compatibilitytools.d"
DEFAULT_CONFIG_DIR = user_config_path("hearthstone")
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "settings.json"
HDT_REPOSITORY = "HearthSim/HDT-Releases"
PROTON_REPOSITORY = "GloriousEggroll/proton-ge-custom"
BATTLE_NET_INSTALLER_URL = (
    "https://downloader.battle.net/download/getInstallerForGame"
    "?os=win&gameProgram=BATTLENET_APP&version=Live"
)


class HearthstoneSettings(BaseModel):
    """Declarative settings for Hearthstone and Wine runtime hooks."""

    schema_: str | None = Field(
        "./settings.schema.json",
        alias="$schema",
        description="Path or URL to JSON schema for IDE autocompletion and validation.",
    )
    target_frame_rate: int = Field(
        default=160,
        ge=30,
        le=360,
        description="Target framerate limit.",
    )
    graphics_quality: int = Field(
        default=2,
        ge=0,
        le=2,
        description="Graphics quality level: 0 = Low, 1 = Medium, 2 = High.",
    )
    vsync: int = Field(
        default=0,
        ge=0,
        le=1,
        description="Vertical sync: 0 = Off, 1 = On.",
    )
    graphics_fullscreen: bool = Field(
        default=False,
        description="True for fullscreen, False for windowed mode.",
    )
    start_maximized: bool = Field(
        default=True,
        description="Maximize windowed Hearthstone on launch via KWin (ignored when graphics_fullscreen is true).",
    )
    graphics_width: int | None = Field(
        default=2560,
        ge=640,
        description="Initial render width in physical pixels (keep below full monitor size in windowed mode so Wine does not force fullscreen).",
    )
    graphics_height: int | None = Field(
        default=1440,
        ge=480,
        description="Initial render height in physical pixels (keep below full monitor size in windowed mode so Wine does not force fullscreen).",
    )
    sound: bool | None = Field(
        default=None,
        description="Optional override for game master sound.",
    )
    music: bool | None = Field(
        default=None,
        description="Optional override for background music.",
    )
    sound_volume: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Optional override for master sound volume (0.0 to 1.0).",
    )
    music_volume: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Optional override for music volume (0.0 to 1.0).",
    )
    winposx: int = Field(
        default=0,
        ge=0,
        description="Window horizontal position offset. Must be >= 0.",
    )
    winposy: int = Field(
        default=0,
        ge=0,
        description="Window vertical position offset. Must be >= 0.",
    )
    primary_display: str | None = Field(
        default=None,
        description="Optional KWin output connector name (for example DP-1) to route Hearthstone to.",
    )
    dll_overrides: dict[str, str] = Field(
        default_factory=dict,
        description="Optional Wine DLL overrides passed via WINEDLLOVERRIDES (for example {'winhttp': 'n,b'}).",
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Optional extra environment variables passed to Wine/UMU launches.",
    )

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }

    @field_validator("graphics_quality", mode="before")
    @classmethod
    def parse_graphics_quality(cls, v: Any) -> int:
        if isinstance(v, str):
            mapping = {"low": 0, "medium": 1, "high": 2, "max": 2, "maximum": 2}
            clean = v.strip().lower()
            if clean in mapping:
                return mapping[clean]

        return int(v)

    @field_validator("vsync", mode="before")
    @classmethod
    def parse_vsync(cls, v: Any) -> int:
        if isinstance(v, bool):
            return 1 if v else 0

        if isinstance(v, str):
            clean = v.strip().lower()
            if clean in ("true", "yes", "on", "1"):
                return 1
            if clean in ("false", "no", "off", "0"):
                return 0

        return int(v)

    def format_dll_overrides(self) -> str | None:
        parts = [
            f"{name.strip()}={mode.strip()}"
            for name, mode in self.dll_overrides.items()
            if name.strip() and mode.strip()
        ]
        if not parts:
            return None

        return ";".join(parts)

    def to_options_map(self) -> dict[str, str]:
        mapping = {
            "targetframerate": str(self.target_frame_rate),
            "graphicsquality": str(self.graphics_quality),
            "vsync": str(self.vsync),
            "graphicsfullscreen": "True" if self.graphics_fullscreen else "False",
            "winposx": str(self.winposx),
            "winposy": str(self.winposy),
        }
        if self.sound is not None:
            mapping["sound"] = "True" if self.sound else "False"

        if self.music is not None:
            mapping["music"] = "True" if self.music else "False"

        if self.sound_volume is not None:
            mapping["soundvolume"] = str(self.sound_volume)

        if self.music_volume is not None:
            mapping["musicvolume"] = str(self.music_volume)

        if self.graphics_width is not None:
            mapping["graphicswidth"] = str(self.graphics_width)

        if self.graphics_height is not None:
            mapping["graphicsheight"] = str(self.graphics_height)

        return mapping

    def apply_to_options_txt(self, current_text: str) -> str:
        parsed_lines = current_text.splitlines()
        existing_keys: dict[str, int] = {}

        for idx, line in enumerate(parsed_lines):
            if "=" in line:
                key, _ = line.split("=", 1)
                existing_keys[key.strip().lower()] = idx

        for key, val in self.to_options_map().items():
            line_str = f"{key}={val}"
            if key.lower() in existing_keys:
                parsed_lines[existing_keys[key.lower()]] = line_str
            else:
                parsed_lines.append(line_str)

        return "\n".join(parsed_lines) + "\n"

    @classmethod
    def from_options_txt(cls, text: str) -> HearthstoneSettings:
        data: dict[str, Any] = {}
        int_fields = {
            "targetframerate": "target_frame_rate",
            "graphicsquality": "graphics_quality",
            "vsync": "vsync",
            "graphicswidth": "graphics_width",
            "graphicsheight": "graphics_height",
        }
        for line in text.splitlines():
            if "=" not in line:
                continue

            raw_key, raw_val = line.split("=", 1)
            key = raw_key.strip().lower()
            val = raw_val.strip()

            if key in int_fields:
                try:
                    data[int_fields[key]] = int(val)
                except ValueError:
                    pass
            elif key == "graphicsfullscreen":
                data["graphics_fullscreen"] = val.lower() == "true"
            elif key in ("winposx", "winposy"):
                try:
                    data[key] = max(0, int(val))
                except ValueError:
                    pass

        return cls.model_validate(data)


HearthstoneSettings.model_rebuild()


def detect_windows_user(drive_c: Path, configured_user: str | None = None) -> str:
    if configured_user:
        return configured_user

    users = drive_c / "users"
    if (users / "steamuser").is_dir():
        return "steamuser"

    ignored = {"public", "default", "default user", "all users"}
    if users.is_dir():
        candidates = sorted(
            entry.name
            for entry in users.iterdir()
            if entry.is_dir() and entry.name.lower() not in ignored
        )
        if candidates:
            return candidates[0]

    return "steamuser"


@dataclass(frozen=True)
class InstallConfig:
    compatibility_tools: Path
    config_path: Path
    dry_run: bool
    prefix: Path
    proton_version: str
    scale: float
    verbose: bool
    windows_user: str | None
    yes: bool

    @property
    def battle_net_exe(self) -> Path:
        return self.drive_c / "Program Files (x86)/Battle.net/Battle.net.exe"

    @property
    def drive_c(self) -> Path:
        return self.prefix / "drive_c"

    @property
    def hdt_current_exe(self) -> Path:
        return self.hdt_install_dir / "current/HearthstoneDeckTracker.exe"

    @property
    def hdt_exe(self) -> Path:
        return self.hdt_install_dir / "HearthstoneDeckTracker.exe"

    @property
    def hdt_install_dir(self) -> Path:
        return (
            self.drive_c
            / "users"
            / self.resolved_windows_user
            / "AppData/Local/HearthstoneDeckTracker"
        )

    @property
    def hdt_profile_dir(self) -> Path:
        return (
            self.drive_c
            / "users"
            / self.resolved_windows_user
            / "AppData/Roaming/HearthstoneDeckTracker"
        )

    @property
    def hearthstone_dir(self) -> Path:
        return self.drive_c / "Program Files (x86)/Hearthstone"

    @property
    def launcher(self) -> Path:
        return self.prefix / "launch-battlenet-and-hdt.bat"

    @property
    def proton_dir(self) -> Path:
        native = self.compatibility_tools / f"{self.proton_version}-{os.uname().machine}"
        if (native / "proton").is_file():
            return native

        return self.compatibility_tools / self.proton_version

    @property
    def resolved_windows_user(self) -> str:
        return detect_windows_user(self.drive_c, self.windows_user)

    @property
    def state_path(self) -> Path:
        return self.prefix / "hearthstone-linux.json"


def validate_config(config: InstallConfig) -> None:
    if not 0.5 <= config.scale <= 4.0:
        raise SetupError("--scale must be between 0.5 and 4.0")

    if not re.fullmatch(r"GE-Proton[0-9A-Za-z._-]+", config.proton_version):
        raise SetupError("--proton-version must look like GE-Proton10-34")


def load_game_settings(config_path: Path) -> HearthstoneSettings:
    if not config_path.is_file():
        return HearthstoneSettings()

    try:
        return HearthstoneSettings.model_validate_json(config_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise SetupError(f"invalid Hearthstone settings in {config_path}:\n{e}") from e


def export_settings_schema() -> dict[str, Any]:
    schema = HearthstoneSettings.model_json_schema()
    schema["title"] = "Hearthstone Linux Settings"
    schema["description"] = (
        "Declarative configuration for Hearthstone, Wine overrides, and KWin display routing."
    )
    return schema
