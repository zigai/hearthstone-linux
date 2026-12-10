from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Literal

from hearthstone.apps import (
    configure_battlenet_game_arguments,
    configure_hdt_and_logs,
    configure_hearthstone_options,
    hdt_clr_environment,
    install_battle_net,
    install_hdt,
    install_proton,
    write_launcher,
)
from hearthstone.desktop import (
    configure_desktop,
    configure_kde,
    dbus_service_path,
    kwin_script_path,
)
from hearthstone.distro import find_umu_run, install_system_packages, should_manage_kde
from hearthstone.errors import ExternalCommandError, HearthstoneError
from hearthstone.io import OperationContext
from hearthstone.settings import (
    HearthstoneConfig,
    InstallConfig,
    resolve_windows_user,
)
from hearthstone.wine import (
    configure_scaling,
    ensure_prefix,
    find_running_windows_programs,
    find_wine_session,
    has_native_dotnet,
    install_dotnet,
    proton_environment,
    session_wine_binary,
    systemd_display_environment,
    umu_command,
    windows_path,
)

type LaunchApp = Literal["all", "battlenet", "hearthstone", "hdt"]


def confirm_install(config: InstallConfig) -> None:
    if config.dry_run:
        return

    running = find_running_windows_programs()
    if running:
        raise HearthstoneError(
            "close Hearthstone, Battle.net, and HDT before modifying the prefix; detected: "
            + ", ".join(running)
        )

    if config.yes:
        return

    print("This modifies a Wine prefix and desktop integration.")
    answer = input("Continue? [y/N] ").strip().lower()
    if answer not in {"y", "yes"}:
        raise HearthstoneError("cancelled")


def confirm_hdt_update(config: InstallConfig) -> None:
    if config.dry_run:
        return

    hdt_names = {
        "hearthstone deck tracker.exe",
        "hearthstonedecktracker.exe",
        "hdtupdate.exe",
        "hdtupdate_new.exe",
        "hearthstonedecktracker/update.exe",
        "hdt-installer.exe",
    }
    running = [name for name in find_running_windows_programs() if name in hdt_names]
    if running:
        raise HearthstoneError(
            "close HDT and its updater before updating; detected: " + ", ".join(running)
        )

    if config.yes:
        return

    answer = input("Replace HDT with the requested release? [y/N] ").strip().lower()
    if answer not in {"y", "yes"}:
        raise HearthstoneError("cancelled")


def previous_log_path(path: Path) -> Path:
    return path.with_suffix(".prev.log")


def rotate_log(path: Path) -> None:
    if path.is_file() and path.stat().st_size > 0:
        previous = previous_log_path(path)
        try:
            path.replace(previous)
        except OSError:
            pass


def _digest(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def config_section_hashes(
    config: InstallConfig, app_config: HearthstoneConfig
) -> dict[str, str]:
    game = app_config.game
    desktop = app_config.desktop
    hdt = app_config.hdt
    return {
        "game_options": _digest(game.model_dump(mode="json")),
        "hdt": _digest(hdt.model_dump(mode="json")),
        "launcher": _digest(
            {
                "max_worker_threads": hdt.max_worker_threads,
                "scale": config.scale,
            }
        ),
        "scaling": _digest(
            {
                "dark_wine_colors": desktop.dark_wine_colors,
                "graphics_fullscreen": game.graphics_fullscreen,
                "graphics_height": game.graphics_height,
                "graphics_width": game.graphics_width,
                "scale": config.scale,
                "winposx": game.winposx,
                "winposy": game.winposy,
            }
        ),
        "kde": _digest(
            {
                "graphics_fullscreen": game.graphics_fullscreen,
                "kde": desktop.kde,
                "primary_display": desktop.primary_display,
                "start_maximized": game.start_maximized,
            }
        ),
    }


def load_config_state(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}

    if not isinstance(raw, dict):
        return {}

    return {
        key: value
        for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, str)
    }


def save_config_state(ctx: OperationContext, state: dict[str, str]) -> None:
    if ctx.config.dry_run:
        return

    ctx.write_text(
        ctx.config.config_state_path,
        json.dumps(state, indent=2, sort_keys=True) + "\n",
        backup=False,
    )


class HearthstoneService:
    """Runs install, configure, update, launch, and verify workflows for one resolved setup."""

    def __init__(self, config: InstallConfig, app_config: HearthstoneConfig) -> None:
        self._ctx = OperationContext(config)
        self._app_config = app_config

    @property
    def config(self) -> InstallConfig:
        return self._ctx.config

    def install(
        self,
        *,
        battlenet_url: str,
        hdt_url: str | None,
        reload_desktop: bool,
        skip_battlenet: bool,
        skip_dotnet: bool,
        skip_hdt: bool,
        skip_kde: bool,
        skip_packages: bool,
        skip_proton: bool,
    ) -> None:
        confirm_install(self.config)
        if not skip_packages:
            install_system_packages(self._ctx)

        if not skip_proton:
            proton_dir = install_proton(self._ctx)
            self._ctx.config = replace(self.config, proton_dir=proton_dir)

        ensure_prefix(self._ctx, self._app_config)
        self._ctx.config = replace(
            self.config,
            windows_user=resolve_windows_user(
                self.config.drive_c, self._app_config.runtime.windows_user
            ),
        )
        if not skip_dotnet:
            install_dotnet(self._ctx, self._app_config)

        if not skip_battlenet:
            install_battle_net(self._ctx, battlenet_url, self._app_config)

        if not skip_hdt:
            install_hdt(self._ctx, hdt_url, self._app_config)

        self._apply_configuration(skip_kde=skip_kde, reload_desktop=reload_desktop)
        if self.config.dry_run:
            self._ctx.announce("dry run complete; no changes were made")
            return

        print("\nSetup complete. Install Hearthstone in Battle.net if it is not installed yet.")
        print(f"Verify with: hearthstone verify --prefix {self.config.prefix}")

    def configure(self, *, skip_kde: bool) -> None:
        confirm_install(self.config)
        self._apply_configuration(skip_kde=skip_kde, reload_desktop=False)

    def update_hdt(self, *, hdt_url: str | None) -> None:
        config = self.config
        if not (config.hdt_exe.is_file() or config.hdt_current_exe.is_file()):
            raise HearthstoneError(
                f"HDT is not installed at {config.hdt_install_dir}; run install first"
            )

        confirm_hdt_update(config)
        install_hdt(self._ctx, hdt_url, self._app_config)
        write_launcher(self._ctx, self._app_config.hdt)
        self._announce_backups()
        if config.dry_run:
            self._ctx.announce("dry run complete; no changes were made")
            return

        print("\nHDT update complete.")

    def launch(self, app: LaunchApp) -> None:
        config = self.config
        arguments = self._launch_arguments(app)
        session = find_wine_session(config)
        if session is None:
            self._sync_changed_configuration()
            env = proton_environment(config, self._app_config)
            if not env.get("DISPLAY"):
                for key, value in systemd_display_environment().items():
                    if not env.get(key):
                        env[key] = value

            command = [*umu_command(), *arguments]
        else:
            self._warn_if_configuration_stale()
            nsenter = shutil.which("nsenter")
            if nsenter is None:
                raise HearthstoneError(
                    "nsenter is required to join the running Hearthstone Wine sandbox"
                )

            pid, env = session
            if app in {"all", "hearthstone"}:
                arguments = ["cmd.exe", "/c", windows_path(config.launcher), *arguments[1:]]

            command = [
                nsenter,
                "--target",
                str(pid),
                "--user",
                "--mount",
                "--preserve-credentials",
                str(session_wine_binary(config, pid, env)),
                *arguments,
            ]

        if app == "hdt":
            env = {**env, **hdt_clr_environment(self._app_config.hdt)}

        log_dir = config.log_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{app}.log"
        rotate_log(log_path)
        with log_path.open("w", encoding="utf-8") as output:
            try:
                subprocess.Popen(
                    command,
                    env=env,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except FileNotFoundError:
                raise ExternalCommandError(command, None) from None

        print(f"[hearthstone] launched {app}; log: {log_path}")

    def verify(self, *, skip_kde: bool) -> bool:
        """Print static installation checks and return whether all of them passed."""
        config = self.config
        checks = {
            "Wine prefix": config.drive_c.is_dir(),
            "Battle.net": config.battle_net_exe.is_file(),
            "Hearthstone": (config.hearthstone_dir / "Hearthstone.exe").is_file(),
            "HDT": config.hdt_exe.is_file() or config.hdt_current_exe.is_file(),
            "native .NET 4.8": has_native_dotnet(config.prefix),
            "Hearthstone logging": (config.hearthstone_data_dir / "log.config").is_file(),
            "combined launcher": config.launcher.is_file(),
            config.proton_version: (config.proton_dir / "proton").is_file(),
            "UMU runtime": find_umu_run() is not None,
            "HDT native updater": (config.hdt_install_dir / "Update.exe").is_file(),
        }
        if should_manage_kde(self._app_config.desktop.kde, skip_kde=skip_kde):
            checks["KWin overlay script"] = kwin_script_path().is_file()
            checks["Overlay input helper D-Bus service"] = dbus_service_path().is_file()

        for name, passed in checks.items():
            status = "ok" if passed else "missing"
            print(f"[{status}] {name}")

        failed = [name for name, passed in checks.items() if not passed]
        if failed:
            print(f"\n{len(failed)} check(s) failed.", file=sys.stderr)
            return False

        print("\nStatic checks passed.")
        return True

    def _launch_arguments(self, app: LaunchApp) -> list[str]:
        config = self.config
        match app:
            case "hdt":
                return [str(config.hdt_exe)]
            case "battlenet":
                return [
                    str(config.battle_net_exe),
                    "--disable-gpu",
                    "--disable-gpu-compositing",
                    f"--force-device-scale-factor={config.scale:g}",
                ]
            case "hearthstone":
                return [str(config.launcher), "hearthstone"]
            case "all":
                return [str(config.launcher)]

    def _apply_configuration(self, *, skip_kde: bool, reload_desktop: bool) -> None:
        self._app_config = configure_hearthstone_options(self._ctx, self._app_config)
        configure_battlenet_game_arguments(self._ctx)
        configure_hdt_and_logs(self._ctx, self._app_config.hdt)
        write_launcher(self._ctx, self._app_config.hdt)
        configure_scaling(self._ctx, self._app_config)
        configure_desktop(self._ctx)
        if should_manage_kde(self._app_config.desktop.kde, skip_kde=skip_kde):
            configure_kde(self._ctx, self._app_config, reload_desktop=reload_desktop)

        save_config_state(self._ctx, config_section_hashes(self.config, self._app_config))
        self._announce_backups()

    def _sync_changed_configuration(self) -> None:
        config = self.config
        if not (config.config_path.is_file() and config.drive_c.is_dir()):
            return

        desired = config_section_hashes(config, self._app_config)
        applied = load_config_state(config.config_state_path)
        changed = {key for key, digest in desired.items() if applied.get(key) != digest}
        if not changed:
            return

        updated = dict(applied)
        try:
            if "game_options" in changed:
                self._app_config = configure_hearthstone_options(self._ctx, self._app_config)
                updated["game_options"] = desired["game_options"]

            if "hdt" in changed:
                configure_hdt_and_logs(self._ctx, self._app_config.hdt)
                updated["hdt"] = desired["hdt"]

            if "launcher" in changed:
                write_launcher(self._ctx, self._app_config.hdt)
                updated["launcher"] = desired["launcher"]

            if "scaling" in changed:
                configure_scaling(self._ctx, self._app_config)
                updated["scaling"] = desired["scaling"]

            if "kde" in changed:
                if should_manage_kde(self._app_config.desktop.kde, skip_kde=False):
                    configure_kde(self._ctx, self._app_config, reload_desktop=False)

                updated["kde"] = desired["kde"]
        finally:
            if updated != applied:
                save_config_state(self._ctx, updated)

    def _warn_if_configuration_stale(self) -> None:
        config = self.config
        if not (config.config_path.is_file() and config.drive_c.is_dir()):
            return

        desired = config_section_hashes(config, self._app_config)
        applied = load_config_state(config.config_state_path)
        if any(applied.get(key) != digest for key, digest in desired.items()):
            self._ctx.announce(
                "config.toml changed; close running apps and relaunch to apply settings"
            )

    def _announce_backups(self) -> None:
        if self._ctx.backup_root:
            self._ctx.announce(f"backups: {self._ctx.backup_root}")
