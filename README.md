# <img src="assets/card.png" align="right" width="140" alt="Hearthstone Linux legendary Beast minion card featuring Tux"> Hearthstone Linux

[![release](https://img.shields.io/badge/release-v0.1.0-blue?logo=github&labelColor=30363d)](https://github.com/zigai/hearthstone-linux/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.12+-blue?logo=python&logoColor=white&labelColor=30363d)](pyproject.toml)
[![license](https://img.shields.io/badge/license-GPL--3.0-green?labelColor=30363d)](LICENSE)

A CLI for installing and running [Hearthstone](https://hearthstone.blizzard.com/) and [Hearthstone Deck Tracker](https://github.com/HearthSim/Hearthstone-Deck-Tracker) on Linux.

- **One-command setup:** Installs [Battle.net](https://www.blizzard.com/apps/battle.net/desktop), Hearthstone, and Deck Tracker with desktop shortcuts and icons.
- **[KDE Plasma](https://kde.org/plasma-desktop/) overlays:** Fits windowed Hearthstone to your screen and keeps Deck Tracker aligned and hidden in the background.
- **Declarative config:** Applies game, desktop, and Deck Tracker settings from `config.toml` on launch.
- **Hands-off updates:** Lets Battle.net, Hearthstone, and Deck Tracker update themselves in place.
- **Built-in diagnostics:** Includes commands to verify the setup, repair configuration, and inspect launch logs.

Supported distributions: Arch, Debian, Ubuntu, Fedora, and openSUSE.

## Installation

```sh
uv tool install git+https://github.com/zigai/hearthstone-linux
```

Requires Python 3.12 or newer and [`uv`](https://docs.astral.sh/uv/).

## Quick start

```sh
hearthstone install --yes
hearthstone launch --app hearthstone
```

After setup, use the desktop shortcut to play.

## How it works

- **Runtime:** Runs Battle.net, Hearthstone, and Deck Tracker in a shared [Wine](https://www.winehq.org/) prefix using [UMU Launcher](https://github.com/Open-Wine-Components/umu-launcher) and [GE-Proton](https://github.com/GloriousEggroll/proton-ge-custom) over X11/XWayland.
- **Windows dependencies:** Installs native [.NET Framework 4.8](https://dotnet.microsoft.com/en-us/download/dotnet-framework/net48) with [`winetricks`](https://github.com/Winetricks/winetricks) for Hearthstone Deck Tracker.
- **System packages:** Installs Wine tooling and [`icoutils`](https://www.nongnu.org/icoutils/) through `pacman`, `apt-get`, `dnf`, or `zypper`, and fetches `umu-launcher` from GitHub releases when not packaged natively.
- **KDE overlays:** Uses [KWin](https://invent.kde.org/plasma/kwin) rules, a KWin script, and a D-Bus X11 helper ([`python-xlib`](https://github.com/python-xlib/python-xlib), [`jeepney`](https://gitlab.com/takluyver/jeepney)) for click-through overlays.
- **Desktop integration:** Writes `.desktop` launchers and extracts app icons from the Windows executables with `wrestool` and `icotool`.

## Configuration

Settings live in `~/.config/hearthstone/config.toml` and apply automatically on the next launch.

```toml
[runtime]
prefix = "~/Games/Hearthstone"
compatibility_tools = "~/.local/share/Steam/compatibilitytools.d"
proton_version = "GE-Proton10-34"
hdt_version = "latest"
scale = 1.0
# windows_user = "steamuser"
# dll_overrides = { winhttp = "n,b" }
# env = {}

[game]
graphics_fullscreen = false
start_maximized = true
winposx = 0
winposy = 0
# target_frame_rate = 144
# graphics_quality = "high"   # "low", "medium", or "high"
# vsync = false
# graphics_width = 1920
# graphics_height = 1080
# sound = true
# music = true
# sound_volume = 0.5
# music_volume = 0.5

[desktop]
kde = "auto"                  # "auto", "enabled", or "disabled"
dark_wine_colors = false
# primary_display = "DP-1"

[hdt]
hide_in_background = true
hide_menu_overlay_in_background = true
overlay_card_animations = false
max_worker_threads = 32
clamp_negative_top = 0
```
Commented lines are optional overrides.

## License

[GPL-3.0](LICENSE)
