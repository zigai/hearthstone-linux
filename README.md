# `hearthstone-linux`

CLI tool (`hearthstone`) to install, configure, update, and launch Hearthstone and Hearthstone Deck Tracker on Linux using UMU, GE-Proton, and optional KDE Plasma Wayland overlay integration.

Supports Arch (`pacman`), Debian/Ubuntu (`apt-get`), Fedora (`dnf`), and openSUSE (`zypper`), installing the official `umu-launcher` zipapp to `~/.local/bin/umu-run` automatically when not packaged by the distro. Other/immutable distros work via `--skip-packages` once `winetricks`, `cabextract`, `unzip`, `nsenter`, and `umu-run` are available.

## Installation

```sh
uv tool install --reinstall .
```

## Usage

```sh
# Fresh install (downloads prerequisites, UMU, GE-Proton, .NET 4.8, Battle.net, and HDT)
hearthstone install --yes

# Repair settings, desktop shortcuts, and desktop integration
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

## Configuration

Settings live in `~/.config/hearthstone/config.toml` (validated against `config.schema.json`), with `[runtime]`, `[game]`, `[desktop]`, and `[hdt]` sections. CLI flags override `[runtime]` values. Run `hearthstone schema` to print the JSON schema.
