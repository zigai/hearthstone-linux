from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Literal

import tomlkit
from platformdirs import user_config_path, user_data_path
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator

from hearthstone.errors import HearthstoneError

APP_VERSION = package_version("hearthstone-linux")
DEFAULT_PREFIX = Path.home() / "Games/Hearthstone"
DEFAULT_PROTON_VERSION = "GE-Proton10-34"
DEFAULT_HDT_VERSION = "latest"
DEFAULT_SCALE = 1.0
DEFAULT_COMPAT_TOOLS = Path(user_data_path("Steam")) / "compatibilitytools.d"
DEFAULT_CONFIG_DIR = Path(user_config_path("hearthstone"))
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.toml"
HDT_REPOSITORY = "HearthSim/HDT-Releases"
PROTON_REPOSITORY = "GloriousEggroll/proton-ge-custom"
UMU_REPOSITORY = "Open-Wine-Components/umu-launcher"
BATTLE_NET_INSTALLER_URL = (
    "https://downloader.battle.net/download/getInstallerForGame"
    "?os=win&gameProgram=BATTLENET_APP&version=Live"
)
PROTON_VERSION_PATTERN = re.compile(r"GE-Proton[0-9A-Za-z._-]+")

type GraphicsQuality = Literal["low", "medium", "high"]
type KdeMode = Literal["auto", "enabled", "disabled"]
type LaunchApp = Literal["all", "battlenet", "hearthstone", "hdt"]

GRAPHICS_QUALITY_OPTIONS: dict[GraphicsQuality, str] = {
    "low": "0",
    "medium": "1",
    "high": "2",
}
OPTION_TO_GRAPHICS_QUALITY: dict[str, GraphicsQuality] = {
    option: quality for quality, option in GRAPHICS_QUALITY_OPTIONS.items()
}
OPTION_TO_VSYNC: dict[str, bool] = {"0": False, "1": True}

type OptionValue = int | bool | GraphicsQuality


def _parse_option_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _parse_option_position(value: str) -> int | None:
    parsed = _parse_option_int(value)
    return None if parsed is None else max(0, parsed)


OPTIONS_TXT_FIELDS: dict[str, tuple[str, Callable[[str], OptionValue | None]]] = {
    "targetframerate": ("target_frame_rate", _parse_option_int),
    "graphicswidth": ("graphics_width", _parse_option_int),
    "graphicsheight": ("graphics_height", _parse_option_int),
    "graphicsquality": ("graphics_quality", OPTION_TO_GRAPHICS_QUALITY.get),
    "vsync": ("vsync", OPTION_TO_VSYNC.get),
    "graphicsfullscreen": ("graphics_fullscreen", lambda value: value.lower() == "true"),
    "winposx": ("winposx", _parse_option_position),
    "winposy": ("winposy", _parse_option_position),
}


class RuntimeSettings(BaseModel):
    """Wine prefix, Proton, HDT, and runtime environment settings."""

    prefix: Path = Field(
        default=DEFAULT_PREFIX,
        description="Wine prefix directory.",
    )
    compatibility_tools: Path = Field(
        default=DEFAULT_COMPAT_TOOLS,
        description="Directory containing GE-Proton compatibility tools.",
    )
    proton_version: str = Field(
        default=DEFAULT_PROTON_VERSION,
        description="Pinned GE-Proton release tag (for example GE-Proton10-34).",
    )
    hdt_version: str = Field(
        default=DEFAULT_HDT_VERSION,
        description="Hearthstone Deck Tracker release tag, or 'latest'.",
    )
    scale: float = Field(
        default=DEFAULT_SCALE,
        ge=0.5,
        le=4.0,
        description="Wine/Battle.net UI scale factor.",
    )
    windows_user: str | None = Field(
        default=None,
        description="Optional Wine user directory name inside drive_c/users (auto-detected when omitted).",
    )
    dll_overrides: dict[str, str] = Field(
        default_factory=dict,
        description="Optional Wine DLL overrides passed via WINEDLLOVERRIDES (for example {'winhttp': 'n,b'}).",
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Optional extra environment variables passed to Wine/UMU launches.",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("proton_version")
    @classmethod
    def validate_proton_version(cls, value: str) -> str:
        if not PROTON_VERSION_PATTERN.fullmatch(value):
            raise ValueError("proton_version must look like GE-Proton10-34")

        return value

    def format_dll_overrides(self) -> str | None:
        parts = [
            f"{name.strip()}={mode.strip()}"
            for name, mode in self.dll_overrides.items()
            if name.strip() and mode.strip()
        ]
        if not parts:
            return None

        return ";".join(parts)


class GameSettings(BaseModel):
    """Hearthstone display, audio, and window settings synced to options.txt and Unity registry."""

    graphics_fullscreen: bool = Field(
        default=False,
        description="True for fullscreen, False for windowed mode.",
    )
    start_maximized: bool = Field(
        default=True,
        description="Fit windowed Hearthstone to the usable monitor work area on launch via KWin.",
    )
    target_frame_rate: int | None = Field(
        default=None,
        ge=30,
        le=360,
        description="Optional target framerate limit (omitted leaves in-game setting untouched).",
    )
    graphics_quality: GraphicsQuality | None = Field(
        default=None,
        description='Optional graphics quality level: "low", "medium", or "high".',
    )
    vsync: StrictBool | None = Field(
        default=None,
        description="Optional override for vertical sync.",
    )
    graphics_width: int | None = Field(
        default=None,
        ge=640,
        description="Optional render width in physical pixels.",
    )
    graphics_height: int | None = Field(
        default=None,
        ge=480,
        description="Optional render height in physical pixels.",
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
        description="Win32 horizontal window origin offset. Must be >= 0.",
    )
    winposy: int = Field(
        default=0,
        ge=0,
        description="Win32 vertical window origin offset. Must be >= 0.",
    )

    model_config = ConfigDict(extra="forbid")

    def to_options_map(self) -> dict[str, str]:
        mapping: dict[str, str] = {
            "graphicsfullscreen": "True" if self.graphics_fullscreen else "False",
            "winposx": str(self.winposx),
            "winposy": str(self.winposy),
        }
        if self.target_frame_rate is not None:
            mapping["targetframerate"] = str(self.target_frame_rate)

        if self.graphics_quality is not None:
            mapping["graphicsquality"] = GRAPHICS_QUALITY_OPTIONS[self.graphics_quality]

        if self.vsync is not None:
            mapping["vsync"] = "1" if self.vsync else "0"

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
        parsed_lines = current_text.lstrip("\ufeff").splitlines()
        options_map = self.to_options_map()
        target_keys = {key.lower() for key in options_map}
        replaced: set[str] = set()
        updated_lines: list[str] = []

        for line in parsed_lines:
            if "=" in line:
                key, _ = line.split("=", 1)
                normalized = key.strip().lower()
                if normalized in target_keys:
                    if normalized in replaced:
                        continue

                    canonical_key = next(k for k in options_map if k.lower() == normalized)
                    updated_lines.append(f"{canonical_key}={options_map[canonical_key]}")
                    replaced.add(normalized)
                    continue

            updated_lines.append(line)

        for key, value in options_map.items():
            if key.lower() not in replaced:
                updated_lines.append(f"{key}={value}")

        return "\n".join(updated_lines) + "\n"

    @classmethod
    def from_options_txt(cls, text: str) -> GameSettings:
        """Import recognized options.txt values, dropping any this model would reject."""
        parsed_fields: dict[str, object] = {}
        for line in text.lstrip("\ufeff").splitlines():
            if "=" not in line:
                continue

            raw_key, raw_value = line.split("=", 1)
            entry = OPTIONS_TXT_FIELDS.get(raw_key.strip().lower())
            if entry is None:
                continue

            field_name, parse = entry
            value = parse(raw_value.strip())
            if value is not None:
                parsed_fields[field_name] = value

        try:
            return cls.model_validate(parsed_fields)
        except ValidationError as e:
            rejected = {error["loc"][0] for error in e.errors() if error["loc"]}

        return cls.model_validate(
            {key: value for key, value in parsed_fields.items() if key not in rejected}
        )


class DesktopSettings(BaseModel):
    """Desktop environment and Wine visual integration settings."""

    kde: KdeMode = Field(
        default="auto",
        description="KDE Plasma / KWin integration mode: 'auto', 'enabled', or 'disabled'.",
    )
    primary_display: str | None = Field(
        default=None,
        description="Optional KWin output connector name (for example DP-1) to route Hearthstone to.",
    )
    dark_wine_colors: bool = Field(
        default=False,
        description="Set Wine Control Panel\\Colors window/background colors to black (0 0 0).",
    )

    model_config = ConfigDict(extra="forbid")


class HdtSettings(BaseModel):
    """Hearthstone Deck Tracker overlay and window hygiene settings."""

    hide_in_background: bool = Field(
        default=True,
        description="Set HideInBackground in HDT config.xml so unfocused overlays stay click-through.",
    )
    hide_menu_overlay_in_background: bool = Field(
        default=True,
        description="Set HideMenuOverlayInBackground in HDT config.xml.",
    )
    overlay_card_animations: bool = Field(
        default=False,
        description="Enable OverlayCardAnimations and OverlayCardAnimationsOpacity in HDT config.xml.",
    )
    max_worker_threads: int | None = Field(
        default=32,
        ge=2,
        le=64,
        description="Cap HDT's .NET Framework ThreadPool worker threads and disable CLR spin-waiting under Wine (false disables).",
    )
    tracker_top_floor: int | None = Field(
        default=0,
        ge=0,
        description="Replace negative TrackerWindowTop values with this Y coordinate (false disables).",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("max_worker_threads", "tracker_top_floor", mode="before")
    @classmethod
    def parse_disabled_setting(cls, value: object) -> object:
        if value is False:
            return None

        if value is True:
            raise ValueError("expected an integer or false to disable")

        return value


def _to_toml_value(value: object) -> object:
    if isinstance(value, Path):
        return str(value)

    if isinstance(value, dict):
        return {str(k): _to_toml_value(v) for k, v in value.items() if v is not None}

    if isinstance(value, list):
        return [_to_toml_value(item) for item in value if item is not None]

    return value


class HearthstoneConfig(BaseModel):
    """Declarative TOML configuration for hearthstone-linux."""

    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)
    game: GameSettings = Field(default_factory=GameSettings)
    desktop: DesktopSettings = Field(default_factory=DesktopSettings)
    hdt: HdtSettings = Field(default_factory=HdtSettings)

    model_config = ConfigDict(extra="forbid")

    def to_toml(self) -> str:
        document = tomlkit.document()
        dumped = self.model_dump(mode="python", exclude_none=True)
        for section_name in ("runtime", "game", "desktop", "hdt"):
            section_values = dumped.get(section_name, {})
            table = tomlkit.table()
            for key, value in section_values.items():
                table[key] = _to_toml_value(value)

            if section_name == "hdt":
                if self.hdt.max_worker_threads is None:
                    table["max_worker_threads"] = False

                if self.hdt.tracker_top_floor is None:
                    table["tracker_top_floor"] = False

            document[section_name] = table

        return tomlkit.dumps(document)


def resolve_windows_user(drive_c: Path, configured_user: str | None = None) -> str:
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


def merge_runtime_overrides(
    runtime: RuntimeSettings, overrides: Mapping[str, object]
) -> RuntimeSettings:
    """Validate command-line overrides (None means not given) on top of configured runtime settings."""
    given = {key: value for key, value in overrides.items() if value is not None}
    try:
        return RuntimeSettings.model_validate({**runtime.model_dump(exclude_unset=True), **given})
    except ValidationError as e:
        detail = describe_validation_error(e)

    raise HearthstoneError(f"invalid runtime option: {detail}")


def resolve_proton_dir(compatibility_tools: Path, proton_version: str) -> Path:
    native = compatibility_tools / f"{proton_version}-{os.uname().machine}"
    if (native / "proton").is_file():
        return native

    return compatibility_tools / proton_version


@dataclass(frozen=True)
class InstallConfig:
    compatibility_tools: Path
    config_path: Path
    dry_run: bool
    hdt_version: str
    prefix: Path
    proton_dir: Path
    proton_version: str
    scale: float
    verbose: bool
    windows_user: str
    yes: bool

    @property
    def battlenet_exe(self) -> Path:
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
        return self.user_dir / "AppData/Local/HearthstoneDeckTracker"

    @property
    def hdt_profile_dir(self) -> Path:
        return self.user_dir / "AppData/Roaming/HearthstoneDeckTracker"

    @property
    def hearthstone_data_dir(self) -> Path:
        return self.user_dir / "AppData/Local/Blizzard/Hearthstone"

    @property
    def config_state_path(self) -> Path:
        return self.prefix / ".hearthstone-config-state.json"

    @property
    def hearthstone_dir(self) -> Path:
        return self.drive_c / "Program Files (x86)/Hearthstone"

    @property
    def launcher_path(self) -> Path:
        return self.prefix / "launch-battlenet-and-hdt.bat"

    @property
    def log_dir(self) -> Path:
        return self.prefix / "logs"

    @property
    def user_dir(self) -> Path:
        return self.drive_c / "users" / self.windows_user


def resolve_install_config(
    runtime: RuntimeSettings,
    *,
    config_path: Path,
    dry_run: bool = False,
    verbose: bool = False,
    yes: bool = False,
) -> InstallConfig:
    """Resolve validated runtime settings against the filesystem into concrete install paths."""
    prefix = runtime.prefix.expanduser().resolve()
    compatibility_tools = runtime.compatibility_tools.expanduser().resolve()
    return InstallConfig(
        compatibility_tools=compatibility_tools,
        config_path=config_path,
        dry_run=dry_run,
        hdt_version=runtime.hdt_version,
        prefix=prefix,
        proton_dir=resolve_proton_dir(compatibility_tools, runtime.proton_version),
        proton_version=runtime.proton_version,
        scale=runtime.scale,
        verbose=verbose,
        windows_user=resolve_windows_user(prefix / "drive_c", runtime.windows_user),
        yes=yes,
    )


def describe_validation_error(error: ValidationError) -> str:
    """Name each rejected field and the reason, without echoing rejected values."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error_detail['loc']) or 'config'}: {error_detail['msg']}"
        for error_detail in error.errors(include_input=False, include_url=False)
    )


def load_config(config_path: Path) -> HearthstoneConfig:
    if not config_path.is_file():
        return HearthstoneConfig()

    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise HearthstoneError(f"cannot read Hearthstone config {config_path}: {e}") from e

    try:
        return HearthstoneConfig.model_validate(raw)
    except ValidationError as e:
        detail = describe_validation_error(e)

    raise HearthstoneError(f"invalid Hearthstone config in {config_path}: {detail}")
