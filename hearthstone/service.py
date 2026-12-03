from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from hearthstone.apps import (
    configure_battlenet_game_arguments,
    configure_hdt_and_logs,
    configure_hearthstone_options,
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
from hearthstone.errors import SetupError
from hearthstone.io import OperationContext
from hearthstone.settings import InstallConfig, load_config, validate_config
from hearthstone.wine import (
    configure_scaling,
    desktop_environment,
    ensure_prefix,
    find_running_windows_programs,
    find_wine_session,
    install_dotnet,
    native_dotnet_installed,
    proton_environment,
    session_wine_binary,
    umu_command,
    windows_path,
)


def confirm_install(config: InstallConfig) -> None:
    if config.dry_run:
        return

    running = find_running_windows_programs()
    if running:
        raise SetupError(
            "close Hearthstone, Battle.net, and HDT before modifying the prefix; detected: "
            + ", ".join(running)
        )

    if config.yes:
        return

    print("This modifies a Wine prefix and desktop integration.")
    answer = input("Continue? [y/N] ").strip().lower()
    if answer not in {"y", "yes"}:
        raise SetupError("cancelled")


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
        raise SetupError(
            "close HDT and its updater before updating; detected: " + ", ".join(running)
        )

    if config.yes:
        return

    answer = input("Replace HDT with the requested release? [y/N] ").strip().lower()
    if answer not in {"y", "yes"}:
        raise SetupError("cancelled")


def rotate_log(path: Path) -> None:
    if path.is_file() and path.stat().st_size > 0:
        previous = path.with_suffix(".prev.log")
        try:
            path.replace(previous)
        except OSError:
            pass


def configure(config: InstallConfig, *, skip_kde: bool = False) -> int:
    validate_config(config)
    confirm_install(config)
    ctx = OperationContext(config)
    app_config = configure_hearthstone_options(ctx)
    configure_battlenet_game_arguments(ctx)
    configure_hdt_and_logs(ctx, app_config.hdt)
    write_launcher(ctx)
    configure_scaling(ctx, app_config)
    configure_desktop(ctx)
    if should_manage_kde(app_config.desktop.kde, skip_kde=skip_kde):
        configure_kde(ctx, app_config, reload_desktop=False)

    if ctx.backup_root:
        ctx.announce(f"backups: {ctx.backup_root}")

    return 0


def install(
    config: InstallConfig,
    *,
    battlenet_url: str,
    hdt_url: str | None,
    hdt_version: str,
    reload_desktop: bool,
    skip_battlenet: bool,
    skip_dotnet: bool,
    skip_hdt: bool,
    skip_kde: bool,
    skip_packages: bool,
    skip_proton: bool,
) -> int:
    validate_config(config)
    confirm_install(config)
    ctx = OperationContext(config)
    app_config = load_config(config.config_path)

    if not skip_packages:
        install_system_packages(ctx)

    if not skip_proton:
        install_proton(ctx)

    ensure_prefix(ctx, app_config)
    if not skip_dotnet:
        install_dotnet(ctx, app_config)

    if not skip_battlenet:
        install_battle_net(ctx, battlenet_url, app_config)

    if not skip_hdt:
        install_hdt(ctx, hdt_url, hdt_version, app_config)

    app_config = configure_hearthstone_options(ctx)
    configure_battlenet_game_arguments(ctx)
    configure_hdt_and_logs(ctx, app_config.hdt)
    write_launcher(ctx)
    configure_scaling(ctx, app_config)
    configure_desktop(ctx)
    if should_manage_kde(app_config.desktop.kde, skip_kde=skip_kde):
        configure_kde(ctx, app_config, reload_desktop=reload_desktop)

    if ctx.backup_root:
        ctx.announce(f"backups: {ctx.backup_root}")

    if config.dry_run:
        ctx.announce("dry run complete; no changes were made")
        return 0

    print("\nSetup complete. Install Hearthstone in Battle.net if it is not installed yet.")
    print(f"Verify with: hearthstone verify --prefix {config.prefix}")
    return 0


def update_hdt(
    config: InstallConfig,
    *,
    hdt_url: str | None,
    hdt_version: str,
) -> int:
    validate_config(config)
    if not (config.hdt_exe.is_file() or config.hdt_current_exe.is_file()):
        raise SetupError(f"HDT is not installed at {config.hdt_install_dir}; run install first")

    confirm_hdt_update(config)
    ctx = OperationContext(config)
    app_config = load_config(config.config_path)
    install_hdt(ctx, hdt_url, hdt_version, app_config)
    write_launcher(ctx)
    if ctx.backup_root:
        ctx.announce(f"backups: {ctx.backup_root}")

    if config.dry_run:
        ctx.announce("dry run complete; no changes were made")
        return 0

    print("\nHDT update complete.")
    return 0


def launch(config: InstallConfig, app: str = "all") -> int:
    validate_config(config)
    app_config = load_config(config.config_path)
    if app == "hdt":
        arguments = [str(config.hdt_exe)]
    elif app == "battlenet":
        arguments = [
            str(config.battle_net_exe),
            "--disable-gpu",
            "--disable-gpu-compositing",
            f"--force-device-scale-factor={config.scale:g}",
        ]
    else:
        arguments = [str(config.launcher)]
        if app == "hearthstone":
            arguments.append("hearthstone")

    session = find_wine_session(config)
    env = proton_environment(config, app_config)
    if session is None:
        if not env.get("DISPLAY"):
            for key, value in desktop_environment().items():
                if not env.get(key):
                    env[key] = value

        command = [*umu_command(), *arguments]
    else:
        nsenter = shutil.which("nsenter")
        if nsenter is None:
            raise SetupError("nsenter is required to join the running Hearthstone Wine sandbox")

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

    log_dir = config.prefix / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{app}.log"
    rotate_log(log_path)
    with log_path.open("w", encoding="utf-8") as output:
        subprocess.Popen(
            command,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    print(f"[hearthstone] launched {app}; log: {log_path}")
    return 0


def verify(config: InstallConfig, *, skip_kde: bool = False) -> int:
    validate_config(config)
    app_config = load_config(config.config_path)
    user = config.resolved_windows_user
    checks = {
        "Wine prefix": config.drive_c.is_dir(),
        "Battle.net": config.battle_net_exe.is_file(),
        "Hearthstone": (config.hearthstone_dir / "Hearthstone.exe").is_file(),
        "HDT": config.hdt_exe.is_file() or config.hdt_current_exe.is_file(),
        "native .NET 4.8": native_dotnet_installed(config.prefix),
        "Hearthstone logging": (
            config.drive_c / "users" / user / "AppData/Local/Blizzard/Hearthstone/log.config"
        ).is_file(),
        "combined launcher": config.launcher.is_file(),
        config.proton_version: (config.proton_dir / "proton").is_file(),
        "UMU runtime": find_umu_run() is not None,
        "HDT native updater": (config.hdt_install_dir / "Update.exe").is_file(),
    }
    if should_manage_kde(app_config.desktop.kde, skip_kde=skip_kde):
        checks["KWin overlay script"] = kwin_script_path().is_file()
        checks["Overlay input helper D-Bus service"] = dbus_service_path().is_file()

    for name, passed in checks.items():
        status = "ok" if passed else "missing"
        print(f"[{status}] {name}")

    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        print(f"\n{len(failed)} check(s) failed.", file=sys.stderr)
        return 1

    print("\nStatic checks passed.")
    return 0
