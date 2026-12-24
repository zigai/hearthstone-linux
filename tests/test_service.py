from __future__ import annotations

import re
from pathlib import Path

import pytest

from hearthstone import service, settings, wine
from hearthstone.service import HearthstoneService
from hearthstone.settings import LaunchApp


@pytest.mark.parametrize("app", ["hdt", "hearthstone"])
def test_launch_joins_existing_wine_sandbox_with_matching_proton_binary(
    tmp_path: Path,
    install_config: settings.InstallConfig,
    monkeypatch: pytest.MonkeyPatch,
    app: LaunchApp,
) -> None:
    other_proton = tmp_path / "compatibilitytools.d/GE-Proton11-6-x86_64"
    other_wine = other_proton / "files/bin/wine"
    other_wine.parent.mkdir(parents=True)
    other_wine.write_bytes(b"wine")
    env = {"WINEPREFIX": str(install_config.prefix), "PROTONPATH": str(other_proton)}
    monkeypatch.setattr(
        wine.WineSession, "discover", staticmethod(lambda _prefix: wine.WineSession(123, env))
    )
    monkeypatch.setattr(wine.shutil, "which", lambda _: "/usr/bin/nsenter")
    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(
        service.subprocess, "Popen", lambda command, **kwargs: calls.append((command, kwargs))
    )

    log_dir = install_config.prefix / "logs"
    log_dir.mkdir(parents=True)
    (log_dir / f"{app}.log").write_text("previous\n")

    HearthstoneService(install_config, settings.HearthstoneConfig()).launch(app)
    command, kwargs = calls[0]
    assert command[:7] == [
        "/usr/bin/nsenter",
        "--target",
        "123",
        "--user",
        "--mount",
        "--preserve-credentials",
        str(other_wine),
    ]
    assert (log_dir / f"{app}.prev.log").read_text() == "previous\n"
    if app == "hearthstone":
        assert kwargs["env"] == env
        assert command[7:] == [
            "cmd.exe",
            "/c",
            wine.windows_path(install_config.launcher_path),
            "hearthstone",
        ]
    else:
        assert kwargs["env"] == {
            **env,
            "COMPlus_SpinLimitConstant": "0",
            "COMPlus_SpinLimitProcFactor": "0",
            "COMPlus_SpinLimitProcCap": "0",
            "COMPlus_ThreadPool_UnfairSemaphoreSpinLimit": "0",
            "COMPlus_ThreadPool_ForceMinWorkerThreads": "2",
            "COMPlus_ThreadPool_ForceMaxWorkerThreads": "20",
        }
        assert command[7:] == [str(install_config.hdt_exe)]


def test_launch_bootstraps_umu_when_no_wine_session_exists(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wine.WineSession, "discover", staticmethod(lambda _prefix: None))
    monkeypatch.setattr(service, "umu_command", lambda: ["umu-run"])
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(service, "systemd_display_environment", lambda: {"DISPLAY": ":1"})
    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(
        service.subprocess, "Popen", lambda command, **kwargs: calls.append((command, kwargs))
    )

    HearthstoneService(install_config, settings.HearthstoneConfig()).launch("hearthstone")
    command, kwargs = calls[0]
    assert command == ["umu-run", str(install_config.launcher_path), "hearthstone"]
    env = kwargs["env"]
    assert isinstance(env, dict)
    assert env["DISPLAY"] == ":1"


def _stub_launch_sync_hooks(
    install_config: settings.InstallConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    applied: list[str] = []
    install_config.drive_c.mkdir(parents=True, exist_ok=True)
    install_config.config_path.parent.mkdir(parents=True, exist_ok=True)
    install_config.config_path.write_text("[runtime]\n", encoding="utf-8")

    monkeypatch.setattr(wine.WineSession, "discover", staticmethod(lambda _prefix: None))
    monkeypatch.setattr(service, "umu_command", lambda: ["umu-run"])
    monkeypatch.setattr(service, "systemd_display_environment", lambda: {"DISPLAY": ":1"})
    monkeypatch.setattr(service.subprocess, "Popen", lambda *_, **__: None)
    monkeypatch.setattr(
        service,
        "configure_battlenet",
        lambda _context: (applied.append("battlenet"), True)[1],
    )
    monkeypatch.setattr(
        service,
        "configure_hearthstone_options",
        lambda _context, config: (applied.append("game_options"), config)[1],
    )
    monkeypatch.setattr(
        service,
        "configure_hdt_and_logs",
        lambda _context, _hdt: applied.append("hdt"),
    )
    monkeypatch.setattr(
        service,
        "write_launcher",
        lambda _context, _hdt: applied.append("launcher"),
    )
    monkeypatch.setattr(
        service,
        "configure_scaling",
        lambda _context, _config: applied.append("scaling"),
    )
    monkeypatch.setattr(service, "should_manage_kde", lambda _mode, *, skip_kde: not skip_kde)
    monkeypatch.setattr(
        service,
        "configure_kde",
        lambda _context, _config, *, reload_desktop: applied.append("kde"),
    )
    return applied


def test_launch_auto_applies_only_changed_section(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    initial = settings.HearthstoneConfig()
    service.save_config_state(
        service.OperationContext(install_config),
        service.config_section_hashes(install_config, initial),
    )

    updated = settings.HearthstoneConfig(hdt=settings.HdtSettings(max_worker_threads=16))
    HearthstoneService(install_config, updated).launch("hearthstone")
    assert applied == ["hdt", "launcher"]

    applied.clear()
    HearthstoneService(install_config, updated).launch("hearthstone")
    assert applied == []


def test_launch_skips_auto_apply_when_wine_session_running(
    tmp_path: Path,
    install_config: settings.InstallConfig,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    other_wine = tmp_path / "proton/files/bin/wine"
    other_wine.parent.mkdir(parents=True)
    other_wine.write_bytes(b"wine")
    env = {"WINEPREFIX": str(install_config.prefix), "PROTONPATH": str(tmp_path / "proton")}
    monkeypatch.setattr(
        wine.WineSession, "discover", staticmethod(lambda _prefix: wine.WineSession(123, env))
    )
    monkeypatch.setattr(wine.shutil, "which", lambda _: "/usr/bin/nsenter")

    HearthstoneService(install_config, settings.HearthstoneConfig()).launch("hearthstone")
    assert applied == []
    assert "close running apps and relaunch to apply settings" in capsys.readouterr().out


def test_launch_records_only_succeeded_sections_on_partial_failure(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    initial = settings.HearthstoneConfig()
    service.save_config_state(
        service.OperationContext(install_config),
        service.config_section_hashes(install_config, initial),
    )

    def fail_scaling(
        _context: service.OperationContext, _config: settings.HearthstoneConfig
    ) -> None:
        raise RuntimeError("reg.exe failed")

    monkeypatch.setattr(service, "configure_scaling", fail_scaling)
    changed = settings.HearthstoneConfig(
        desktop=settings.DesktopSettings(dark_wine_colors=True),
        hdt=settings.HdtSettings(overlay_card_animations=True),
    )

    with pytest.raises(RuntimeError, match=re.escape("reg.exe failed")):
        HearthstoneService(install_config, changed).launch("hearthstone")

    saved = service.load_config_state(install_config.config_state_path)
    desired = service.config_section_hashes(install_config, changed)
    assert applied == ["hdt"]
    assert saved["hdt"] == desired["hdt"]
    assert saved["scaling"] != desired["scaling"]


def test_launch_recovers_from_corrupt_state_file(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    install_config.config_state_path.write_text("{not valid json", encoding="utf-8")

    config = settings.HearthstoneConfig()
    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == ["battlenet", "game_options", "hdt", "launcher", "scaling", "kde"]
    assert service.load_config_state(install_config.config_state_path) == (
        service.config_section_hashes(install_config, config)
    )


def test_launch_retries_battlenet_sync_until_config_file_exists(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    ready = False

    def fake_configure_battlenet(_context: service.OperationContext) -> bool:
        applied.append("battlenet")
        return ready

    monkeypatch.setattr(service, "configure_battlenet", fake_configure_battlenet)

    config = settings.HearthstoneConfig()
    HearthstoneService(install_config, config).launch("hearthstone")
    assert "battlenet" not in service.load_config_state(install_config.config_state_path)

    applied.clear()
    ready = True
    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == ["battlenet"]
    assert service.load_config_state(install_config.config_state_path) == (
        service.config_section_hashes(install_config, config)
    )

    applied.clear()
    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == []


def test_configure_writes_config_state_hashes(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    monkeypatch.setattr(service, "find_running_windows_programs", list)
    monkeypatch.setattr(service, "configure_desktop", lambda _context: None)

    config = settings.HearthstoneConfig()
    HearthstoneService(install_config, config).configure(skip_kde=False)
    assert applied == ["game_options", "battlenet", "hdt", "launcher", "scaling", "kde"]

    applied.clear()
    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == []


def test_configure_defers_battlenet_state_hash_when_config_missing(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_launch_sync_hooks(install_config, monkeypatch)
    monkeypatch.setattr(service, "find_running_windows_programs", list)
    monkeypatch.setattr(service, "configure_desktop", lambda _context: None)
    monkeypatch.setattr(service, "configure_battlenet", lambda _context: False)

    config = settings.HearthstoneConfig()
    HearthstoneService(install_config, config).configure(skip_kde=False)
    assert "battlenet" not in service.load_config_state(install_config.config_state_path)


def test_launch_reapplies_scaling_when_unity_registry_drifted(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    config = settings.HearthstoneConfig(
        game=settings.GameSettings(
            graphics_fullscreen=False,
            graphics_width=3840,
            graphics_height=2043,
        )
    )
    service.save_config_state(
        service.OperationContext(install_config),
        service.config_section_hashes(install_config, config),
    )
    (install_config.prefix / "user.reg").write_text(
        "[Software\\\\Blizzard Entertainment\\\\Hearthstone] 1797079466\n"
        '"Screenmanager Fullscreen mode_h3630240806"=dword:00000003\n'
        '"Screenmanager Resolution Use Native_h1405027254"=dword:00000000\n'
        '"Screenmanager Resolution Width_h182942802"=dword:00000f00\n'
        '"Screenmanager Resolution Window Width_h2524650974"=dword:00000870\n'
        '"Screenmanager Resolution Height_h2627697771"=dword:000007fb\n'
        '"Screenmanager Resolution Window Height_h1684712807"=dword:000007fb\n',
        encoding="utf-8",
    )

    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == ["scaling"]


def test_skipped_kde_setup_is_not_marked_applied_and_retries_on_launch(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    monkeypatch.setattr(service, "find_running_windows_programs", list)
    monkeypatch.setattr(service, "configure_desktop", lambda _context: None)
    monkeypatch.setattr(
        service,
        "should_manage_kde",
        lambda mode, *, skip_kde: not skip_kde and mode != "disabled",
    )

    config = settings.HearthstoneConfig()
    HearthstoneService(install_config, config).configure(skip_kde=True)
    assert "kde" not in applied
    assert "kde" not in service.load_config_state(install_config.config_state_path)

    applied.clear()
    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == ["kde"]
    assert service.load_config_state(install_config.config_state_path) == (
        service.config_section_hashes(install_config, config)
    )

    applied.clear()
    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == []


def test_undetected_kde_does_not_mark_applied_or_warn_when_running(
    tmp_path: Path,
    install_config: settings.InstallConfig,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    monkeypatch.setattr(service, "find_running_windows_programs", list)
    monkeypatch.setattr(service, "configure_desktop", lambda _context: None)
    kde_detected = False
    monkeypatch.setattr(
        service,
        "should_manage_kde",
        lambda mode, *, skip_kde: not skip_kde and mode != "disabled" and kde_detected,
    )

    config = settings.HearthstoneConfig()
    HearthstoneService(install_config, config).configure(skip_kde=False)
    assert "kde" not in applied
    assert "kde" not in service.load_config_state(install_config.config_state_path)

    applied.clear()
    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == []
    assert "kde" not in service.load_config_state(install_config.config_state_path)

    other_wine = tmp_path / "proton/files/bin/wine"
    other_wine.parent.mkdir(parents=True)
    other_wine.write_bytes(b"wine")
    env = {"WINEPREFIX": str(install_config.prefix), "PROTONPATH": str(tmp_path / "proton")}
    monkeypatch.setattr(
        wine.WineSession, "discover", staticmethod(lambda _prefix: wine.WineSession(123, env))
    )
    monkeypatch.setattr(wine.shutil, "which", lambda _: "/usr/bin/nsenter")

    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == []
    assert "config.toml changed" not in capsys.readouterr().out

    monkeypatch.setattr(wine.WineSession, "discover", staticmethod(lambda _prefix: None))
    kde_detected = True
    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == ["kde"]
    assert service.load_config_state(install_config.config_state_path) == (
        service.config_section_hashes(install_config, config)
    )


def test_disabled_kde_does_not_warn_as_stale_when_running(
    tmp_path: Path,
    install_config: settings.InstallConfig,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    applied = _stub_launch_sync_hooks(install_config, monkeypatch)
    monkeypatch.setattr(service, "find_running_windows_programs", list)
    monkeypatch.setattr(service, "configure_desktop", lambda _context: None)
    monkeypatch.setattr(
        service,
        "should_manage_kde",
        lambda mode, *, skip_kde: not skip_kde and mode != "disabled",
    )

    config = settings.HearthstoneConfig(desktop=settings.DesktopSettings(kde="disabled"))
    HearthstoneService(install_config, config).configure(skip_kde=False)
    assert "kde" not in applied
    assert service.load_config_state(install_config.config_state_path) == (
        service.config_section_hashes(install_config, config)
    )

    other_wine = tmp_path / "proton/files/bin/wine"
    other_wine.parent.mkdir(parents=True)
    other_wine.write_bytes(b"wine")
    env = {"WINEPREFIX": str(install_config.prefix), "PROTONPATH": str(tmp_path / "proton")}
    monkeypatch.setattr(
        wine.WineSession, "discover", staticmethod(lambda _prefix: wine.WineSession(123, env))
    )
    monkeypatch.setattr(wine.shutil, "which", lambda _: "/usr/bin/nsenter")

    applied.clear()
    HearthstoneService(install_config, config).launch("hearthstone")
    assert applied == []
    assert "config.toml changed" not in capsys.readouterr().out


def test_configure_partial_failure_saves_completed_sections_so_revert_repairs_disk(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_launch_sync_hooks(install_config, monkeypatch)
    monkeypatch.setattr(service, "find_running_windows_programs", list)
    monkeypatch.setattr(service, "configure_desktop", lambda _context: None)
    monkeypatch.setattr(service, "write_launcher", service.write_launcher)

    from hearthstone import apps

    monkeypatch.setattr(service, "write_launcher", apps.write_launcher)

    base = settings.HearthstoneConfig(runtime=settings.RuntimeSettings(scale=1.0))
    base_cfg = settings.resolve_install_config(
        base.runtime.model_copy(
            update={
                "prefix": install_config.prefix,
                "compatibility_tools": install_config.compatibility_tools,
            }
        ),
        config_path=install_config.config_path,
        yes=True,
    )
    HearthstoneService(base_cfg, base).configure(skip_kde=False)
    assert "--force-device-scale-factor=1 " in base_cfg.launcher_path.read_text(encoding="utf-8")

    def fail_scaling(
        _context: service.OperationContext, _config: settings.HearthstoneConfig
    ) -> None:
        raise RuntimeError("regedit failed")

    monkeypatch.setattr(service, "configure_scaling", fail_scaling)
    bumped = settings.HearthstoneConfig(runtime=settings.RuntimeSettings(scale=1.5))
    bumped_cfg = settings.resolve_install_config(
        bumped.runtime.model_copy(
            update={
                "prefix": install_config.prefix,
                "compatibility_tools": install_config.compatibility_tools,
            }
        ),
        config_path=install_config.config_path,
        yes=True,
    )
    with pytest.raises(RuntimeError, match="regedit failed"):
        HearthstoneService(bumped_cfg, bumped).configure(skip_kde=False)

    monkeypatch.setattr(service, "configure_scaling", lambda _context, _config: None)
    HearthstoneService(base_cfg, base).launch("hearthstone")
    assert "--force-device-scale-factor=1 " in base_cfg.launcher_path.read_text(encoding="utf-8")
