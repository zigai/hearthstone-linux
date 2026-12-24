from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from hearthstone.apps import (
    configure_battlenet,
    configure_hdt_and_logs,
    configure_hearthstone_options,
    hdt_clr_environment,
    install_battlenet,
    install_hdt,
    install_proton,
    write_launcher,
)
from hearthstone.desktop import (
    configure_desktop,
    configure_kde,
    dbus_service_path,
    kwin_script_path,
    render_overlay_script,
)
from hearthstone.distro import find_umu_run, install_system_packages, should_manage_kde
from hearthstone.errors import ExternalCommandError, HearthstoneError
from hearthstone.io import HttpClient, OperationContext
from hearthstone.logs import LogStore
from hearthstone.settings import (
    HearthstoneConfig,
    InstallConfig,
    LaunchApp,
    resolve_windows_user,
)
from hearthstone.wine import (
    WineSession,
    configure_scaling,
    ensure_prefix,
    find_running_windows_programs,
    has_native_dotnet,
    has_unity_display_registry_drifted,
    install_dotnet,
    proton_environment,
    systemd_display_environment,
    umu_command,
    windows_path,
)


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


def _digest(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def config_section_hashes(config: InstallConfig, app_config: HearthstoneConfig) -> dict[str, str]:
    game = app_config.game
    desktop = app_config.desktop
    hdt = app_config.hdt
    return {
        "battlenet": _digest({"hardware_acceleration": False}),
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
                "overlay_script": render_overlay_script(
                    desktop.primary_display,
                    start_maximized=game.start_maximized and not game.graphics_fullscreen,
                ),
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
        key: value for key, value in raw.items() if isinstance(key, str) and isinstance(value, str)
    }


def save_config_state(context: OperationContext, state: dict[str, str]) -> None:
    if context.config.dry_run:
        return

    context.write_text(
        context.config.config_state_path,
        json.dumps(state, indent=2, sort_keys=True) + "\n",
        backup=False,
    )


class HearthstoneService:
    """Runs install, configure, update, launch, and verify workflows for one resolved setup."""

    def __init__(self, config: InstallConfig, app_config: HearthstoneConfig) -> None:
        self._context = OperationContext(config)
        self._app_config = app_config

    @property
    def config(self) -> InstallConfig:
        return self._context.config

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
        with HttpClient() as http:
            if not skip_packages:
                install_system_packages(self._context, http)

            if not skip_proton:
                proton_dir = install_proton(self._context, http)
                self._context.config = replace(self.config, proton_dir=proton_dir)

            ensure_prefix(self._context, self._app_config)
            self._context.config = replace(
                self.config,
                windows_user=resolve_windows_user(
                    self.config.drive_c, self._app_config.runtime.windows_user
                ),
            )
            if not skip_dotnet:
                install_dotnet(self._context, self._app_config)

            if not skip_battlenet:
                install_battlenet(self._context, http, battlenet_url, self._app_config)

            if not skip_hdt:
                install_hdt(self._context, http, hdt_url, self._app_config)

        self._apply_configuration(skip_kde=skip_kde, reload_desktop=reload_desktop)
        if self.config.dry_run:
            self._context.announce("dry run complete; no changes were made")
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
        with HttpClient() as http:
            install_hdt(self._context, http, hdt_url, self._app_config)

        write_launcher(self._context, self._app_config.hdt)
        self._announce_backups()
        if config.dry_run:
            self._context.announce("dry run complete; no changes were made")
            return

        print("\nHDT update complete.")

    def launch(self, app: LaunchApp) -> None:
        config = self.config
        arguments = self._launch_arguments(app)
        session = WineSession.discover(config.prefix)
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
            if app in {"all", "hearthstone"}:
                arguments = ["cmd.exe", "/c", windows_path(config.launcher_path), *arguments[1:]]

            command = session.join_command(config.proton_dir, arguments)
            env = session.env

        if app == "hdt":
            env = {**env, **hdt_clr_environment(self._app_config.hdt)}

        log_path = LogStore(config.log_dir).prepare_launch_log(app)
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
            "Battle.net": config.battlenet_exe.is_file(),
            "Hearthstone": (config.hearthstone_dir / "Hearthstone.exe").is_file(),
            "HDT": config.hdt_exe.is_file() or config.hdt_current_exe.is_file(),
            "native .NET 4.8": has_native_dotnet(config.prefix),
            "Hearthstone logging": (config.hearthstone_data_dir / "log.config").is_file(),
            "combined launcher": config.launcher_path.is_file(),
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
                    str(config.battlenet_exe),
                    "--disable-gpu",
                    "--disable-gpu-compositing",
                    f"--force-device-scale-factor={config.scale:g}",
                ]
            case "hearthstone":
                return [str(config.launcher_path), "hearthstone"]
            case "all":
                return [str(config.launcher_path)]

    def _apply_configuration(self, *, skip_kde: bool, reload_desktop: bool) -> None:
        applied = load_config_state(self.config.config_state_path)
        updated = dict(applied)
        try:
            self._app_config = configure_hearthstone_options(self._context, self._app_config)
            desired = config_section_hashes(self.config, self._app_config)
            updated["game_options"] = desired["game_options"]

            if configure_battlenet(self._context):
                updated["battlenet"] = desired["battlenet"]
            else:
                updated.pop("battlenet", None)

            configure_hdt_and_logs(self._context, self._app_config.hdt)
            updated["hdt"] = desired["hdt"]

            write_launcher(self._context, self._app_config.hdt)
            updated["launcher"] = desired["launcher"]

            configure_scaling(self._context, self._app_config)
            updated["scaling"] = desired["scaling"]

            configure_desktop(self._context)
            if self._apply_kde_section(skip_kde=skip_kde, reload_desktop=reload_desktop):
                updated["kde"] = desired["kde"]
            else:
                updated.pop("kde", None)
        finally:
            if updated != applied:
                save_config_state(self._context, updated)

            self._announce_backups()

    def _sync_changed_configuration(self) -> None:
        config = self.config
        if not (config.config_path.is_file() and config.drive_c.is_dir()):
            return

        desired = config_section_hashes(config, self._app_config)
        applied = load_config_state(config.config_state_path)
        changed = [key for key, digest in desired.items() if applied.get(key) != digest]
        if "scaling" not in changed and has_unity_display_registry_drifted(
            config.prefix, self._app_config.game
        ):
            changed.append("scaling")

        if not changed:
            return

        updated = dict(applied)
        try:
            for section in changed:
                if self._apply_config_section(section):
                    updated[section] = desired[section]
        finally:
            if updated != applied:
                save_config_state(self._context, updated)

    def _apply_config_section(self, section: str) -> bool:
        match section:
            case "battlenet":
                return configure_battlenet(self._context)
            case "game_options":
                self._app_config = configure_hearthstone_options(self._context, self._app_config)
            case "hdt":
                configure_hdt_and_logs(self._context, self._app_config.hdt)
            case "launcher":
                write_launcher(self._context, self._app_config.hdt)
            case "scaling":
                configure_scaling(self._context, self._app_config)
            case "kde":
                return self._apply_kde_section(skip_kde=False, reload_desktop=False)
            case _:
                return False

        return True

    def _apply_kde_section(self, *, skip_kde: bool, reload_desktop: bool) -> bool:
        if should_manage_kde(self._app_config.desktop.kde, skip_kde=skip_kde):
            configure_kde(self._context, self._app_config, reload_desktop=reload_desktop)
            return True

        return self._app_config.desktop.kde == "disabled"

    def _warn_if_configuration_stale(self) -> None:
        config = self.config
        if not (config.config_path.is_file() and config.drive_c.is_dir()):
            return

        desired = config_section_hashes(config, self._app_config)
        if (
            not should_manage_kde(self._app_config.desktop.kde, skip_kde=False)
            and self._app_config.desktop.kde != "disabled"
        ):
            desired.pop("kde", None)

        applied = load_config_state(config.config_state_path)
        if any(applied.get(key) != digest for key, digest in desired.items()):
            self._context.announce(
                "config.toml changed; close running apps and relaunch to apply settings"
            )

    def _announce_backups(self) -> None:
        if self._context.backup_root:
            self._context.announce(f"backups: {self._context.backup_root}")
