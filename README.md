# `hearthstone-linux`

CLI tool (`hearthstone`) to install, configure, update, and launch Hearthstone and Hearthstone Deck Tracker on Linux. It uses UMU, GE-Proton, and KDE Plasma Wayland overlay integration, with `~/Games/Hearthstone` as the default prefix.

## Installation

```sh
uv tool install --reinstall .
```

## Usage

```sh
# Fresh install on Arch Linux (downloads GE-Proton, .NET 4.8, Battle.net, and HDT)
hearthstone install --yes

# Repair settings, desktop shortcuts, and KWin overlay integration
hearthstone configure --yes

# Verify installation
hearthstone verify

# Update HDT via its official Velopack installer
hearthstone update-hdt --yes

# Launch apps into the shared Wine session
hearthstone launch --app hearthstone
hearthstone launch --app battlenet
hearthstone launch --app hdt
```

## Declarative settings

Settings live at `~/.config/hearthstone/settings.json` (validated against `settings.schema.json`). Optional `dll_overrides`, `env`, and `primary_display` keys let you plug in custom Wine DLL overrides, environment variables, or KDE display routing.
