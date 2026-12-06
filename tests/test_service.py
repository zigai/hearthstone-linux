from __future__ import annotations

from pathlib import Path

import pytest

from hearthstone import service, settings, wine
from hearthstone.service import HearthstoneService, LaunchApp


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
    monkeypatch.setattr(service, "find_wine_session", lambda _: (123, env))
    monkeypatch.setattr(service.shutil, "which", lambda _: "/usr/bin/nsenter")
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
            wine.windows_path(install_config.launcher),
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
    monkeypatch.setattr(service, "find_wine_session", lambda _: None)
    monkeypatch.setattr(service, "umu_command", lambda: ["umu-run"])
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(service, "systemd_display_environment", lambda: {"DISPLAY": ":1"})
    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(
        service.subprocess, "Popen", lambda command, **kwargs: calls.append((command, kwargs))
    )

    HearthstoneService(install_config, settings.HearthstoneConfig()).launch("hearthstone")
    command, kwargs = calls[0]
    assert command == ["umu-run", str(install_config.launcher), "hearthstone"]
    env = kwargs["env"]
    assert isinstance(env, dict)
    assert env["DISPLAY"] == ":1"
