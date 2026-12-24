from __future__ import annotations

from pathlib import Path

import pytest

from hearthstone import io, settings, wine


def test_wine_session_selects_matching_prefix_and_preserves_env(
    tmp_path: Path, install_config: settings.InstallConfig
) -> None:
    install_config.prefix.mkdir()
    (install_config.prefix / "pfx").symlink_to(install_config.prefix, target_is_directory=True)
    proc = tmp_path / "proc"
    for pid, prefix in ((100, tmp_path / "other"), (200, install_config.prefix / "pfx")):
        process = proc / str(pid)
        process.mkdir(parents=True)
        (process / "comm").write_text("wineserver\n")
        (process / "environ").write_bytes(
            f"WINEPREFIX={prefix}\0LD_LIBRARY_PATH=/runtime/lib\0VALUE=a=b\0".encode()
        )

    session = wine.WineSession.discover(install_config.prefix, proc)
    assert session is not None
    assert session.pid == 200
    assert session.env["LD_LIBRARY_PATH"] == "/runtime/lib"
    assert session.env["VALUE"] == "a=b"


def test_proton_environment_applies_custom_dll_overrides_and_env(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PROTON_NO_NTSYNC", raising=False)
    app_config = settings.HearthstoneConfig(
        runtime=settings.RuntimeSettings(
            dll_overrides={"winhttp": "n,b"},
            env={"CUSTOM_FLAG": "1", "PROTON_NO_NTSYNC": "1"},
        )
    )
    env = wine.proton_environment(install_config, app_config)
    assert env["WINEDLLOVERRIDES"].endswith("winhttp=n,b")
    assert env["CUSTOM_FLAG"] == "1"
    assert env["PROTON_NO_NTSYNC"] == "1"
    assert env["STEAM_COMPAT_INSTALL_PATH"].endswith("Battle.net")


def test_proton_environment_omits_optional_overrides_by_default(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WINEDLLOVERRIDES", raising=False)
    monkeypatch.delenv("PROTON_NO_NTSYNC", raising=False)
    env = wine.proton_environment(install_config, settings.HearthstoneConfig())
    assert "WINEDLLOVERRIDES" not in env
    assert "PROTON_NO_NTSYNC" not in env


def test_proton_environment_strips_inherited_vulkan_driver_filters_unless_configured(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VK_DRIVER_FILES", "/usr/share/vulkan/icd.d/nvidia_icd.json")
    monkeypatch.setenv("VK_ICD_FILENAMES", "/usr/share/vulkan/icd.d/nvidia_icd.json")

    default_env = wine.proton_environment(install_config, settings.HearthstoneConfig())
    assert "VK_DRIVER_FILES" not in default_env
    assert "VK_ICD_FILENAMES" not in default_env

    configured = settings.HearthstoneConfig(
        runtime=settings.RuntimeSettings(
            env={
                "VK_DRIVER_FILES": "/custom/icd.json",
                "VK_ICD_FILENAMES": "/custom/legacy.json",
            }
        )
    )
    configured_env = wine.proton_environment(install_config, configured)
    assert configured_env["VK_DRIVER_FILES"] == "/custom/icd.json"
    assert configured_env["VK_ICD_FILENAMES"] == "/custom/legacy.json"


def test_has_native_dotnet_scopes_to_ndp_v4_full(install_config: settings.InstallConfig) -> None:
    install_config.prefix.mkdir(parents=True)
    reg = install_config.prefix / "system.reg"
    reg.write_text('[Software\\\\Other]\n"Release"=dword:00080eb1\n')
    assert not wine.has_native_dotnet(install_config.prefix)

    reg.write_text(
        "[Software\\\\Microsoft\\\\NET Framework Setup\\\\NDP\\\\v4\\\\Full]\n"
        '"InstallPath"="C:\\\\Windows\\\\[x86]\\\\NET"\n'
        '"Release"=dword:00080eb1\n'
    )
    assert wine.has_native_dotnet(install_config.prefix)


def test_configure_scaling_syncs_unity_registry_and_optional_dark_colors(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_config.prefix.mkdir(parents=True)
    monkeypatch.setattr(wine, "umu_command", lambda: ["umu-run"])
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)

    app_config = settings.HearthstoneConfig(
        game=settings.GameSettings(
            graphics_fullscreen=False,
            graphics_width=3840,
            graphics_height=2043,
            winposx=0,
            winposy=0,
        ),
        desktop=settings.DesktopSettings(dark_wine_colors=False),
    )
    wine.configure_scaling(io.OperationContext(install_config), app_config)

    reg = (install_config.prefix / "display.reg").read_text(encoding="utf-8")
    assert "[HKEY_CURRENT_USER\\Control Panel\\Colors]" not in reg
    assert "[HKEY_CURRENT_USER\\Software\\Blizzard Entertainment\\Hearthstone]" in reg
    assert '"Screenmanager Fullscreen mode_h3630240806"=dword:00000003' in reg
    assert '"Screenmanager Resolution Width_h182942802"=dword:00000f00' in reg
    assert '"Screenmanager Resolution Height_h2627697771"=dword:000007fb' in reg
    assert '"Screenmanager Resolution Window Width_h2524650974"=dword:00000f00' in reg
    assert '"Screenmanager Resolution Window Height_h1684712807"=dword:000007fb' in reg
    assert '"Screenmanager Window Position X_h4088080503"=dword:00000000' in reg
    assert '"Screenmanager Window Position Y_h4088080502"=dword:00000000' in reg

    dark_config = app_config.model_copy(
        update={"desktop": settings.DesktopSettings(dark_wine_colors=True)}
    )
    wine.configure_scaling(io.OperationContext(install_config), dark_config)
    dark_reg = (install_config.prefix / "display.reg").read_text(encoding="utf-8")
    assert "[HKEY_CURRENT_USER\\Control Panel\\Colors]" in dark_reg


def test_unity_display_registry_drifted_detects_mode_and_resolution_changes(
    install_config: settings.InstallConfig,
) -> None:
    install_config.prefix.mkdir(parents=True)
    game = settings.GameSettings(
        graphics_fullscreen=False,
        graphics_width=3840,
        graphics_height=2043,
        winposx=0,
        winposy=0,
    )
    user_reg = install_config.prefix / "user.reg"
    assert not wine.has_unity_display_registry_drifted(install_config.prefix, game)

    user_reg.write_text("[Software\\\\Other]\n", encoding="utf-8")
    assert not wine.has_unity_display_registry_drifted(install_config.prefix, game)

    matching = (
        "[Software\\\\Blizzard Entertainment\\\\Hearthstone] 1797079466\n"
        '"Screenmanager Fullscreen mode_h3630240806"=dword:00000003\n'
        '"Screenmanager Resolution Use Native_h1405027254"=dword:00000000\n'
        '"Screenmanager Resolution Width_h182942802"=dword:00000f00\n'
        '"Screenmanager Resolution Window Width_h2524650974"=dword:00000f00\n'
        '"Screenmanager Resolution Height_h2627697771"=dword:000007fb\n'
        '"Screenmanager Resolution Window Height_h1684712807"=dword:000007fb\n'
        '"Screenmanager Window Position X_h4088080503"=dword:fffffffb\n'
        '"Screenmanager Window Position Y_h4088080502"=dword:fffffff9\n'
    )
    user_reg.write_text(matching, encoding="utf-8")
    assert not wine.has_unity_display_registry_drifted(install_config.prefix, game)

    clamped_width = matching.replace(
        '"Screenmanager Resolution Window Width_h2524650974"=dword:00000f00',
        '"Screenmanager Resolution Window Width_h2524650974"=dword:00000870',
    )
    user_reg.write_text(clamped_width, encoding="utf-8")
    assert wine.has_unity_display_registry_drifted(install_config.prefix, game)

    flipped_fullscreen = matching.replace(
        '"Screenmanager Fullscreen mode_h3630240806"=dword:00000003',
        '"Screenmanager Fullscreen mode_h3630240806"=dword:00000001',
    )
    user_reg.write_text(flipped_fullscreen, encoding="utf-8")
    assert wine.has_unity_display_registry_drifted(install_config.prefix, game)

    missing_key = matching.replace(
        '"Screenmanager Resolution Height_h2627697771"=dword:000007fb\n',
        "",
    )
    user_reg.write_text(missing_key, encoding="utf-8")
    assert wine.has_unity_display_registry_drifted(install_config.prefix, game)
