from __future__ import annotations

import shutil
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from hearthstone_linux import apps, cli, desktop, io, service, settings, wine
from hearthstone_linux.errors import SetupError


def make_config(tmp_path: Path) -> settings.InstallConfig:
    return settings.InstallConfig(
        prefix=tmp_path / "prefix",
        compatibility_tools=tmp_path / "compatibilitytools.d",
        proton_version=settings.DEFAULT_PROTON_VERSION,
        scale=settings.DEFAULT_SCALE,
        windows_user=None,
        config_path=tmp_path / "config/settings.json",
        dry_run=False,
        yes=True,
        verbose=False,
    )


def test_wine_session_selects_matching_prefix_and_preserves_env(tmp_path: Path) -> None:
    current = make_config(tmp_path)
    current.prefix.mkdir()
    (current.prefix / "pfx").symlink_to(current.prefix, target_is_directory=True)
    proc = tmp_path / "proc"
    for pid, prefix in ((100, tmp_path / "other"), (200, current.prefix / "pfx")):
        process = proc / str(pid)
        process.mkdir(parents=True)
        (process / "comm").write_text("wineserver\n")
        (process / "environ").write_bytes(
            f"WINEPREFIX={prefix}\0LD_LIBRARY_PATH=/runtime/lib\0VALUE=a=b\0".encode()
        )

    session = wine.find_wine_session(current, proc)
    assert session is not None
    pid, env = session
    assert pid == 200
    assert env["LD_LIBRARY_PATH"] == "/runtime/lib"
    assert env["VALUE"] == "a=b"


def test_proton_environment_applies_custom_dll_overrides_and_env(tmp_path: Path) -> None:
    current = make_config(tmp_path)
    game_settings = settings.HearthstoneSettings(
        dll_overrides={"winhttp": "n,b"},
        env={"CUSTOM_FLAG": "1"},
    )
    env = wine.proton_environment(current, game_settings)
    assert env["WINEDLLOVERRIDES"].endswith("winhttp=n,b")
    assert env["CUSTOM_FLAG"] == "1"
    assert env["PROTON_NO_NTSYNC"] == "1"
    assert env["STEAM_COMPAT_INSTALL_PATH"].endswith("Battle.net")


def test_proton_environment_omits_dll_overrides_when_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WINEDLLOVERRIDES", raising=False)
    env = wine.proton_environment(make_config(tmp_path), settings.HearthstoneSettings())
    assert "WINEDLLOVERRIDES" not in env


@pytest.mark.parametrize("app", ["hdt", "hearthstone"])
def test_launch_joins_existing_wine_sandbox_with_matching_proton_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app: str
) -> None:
    current = make_config(tmp_path)
    other_proton = tmp_path / "compatibilitytools.d/GE-Proton11-6-x86_64"
    other_wine = other_proton / "files/bin/wine"
    other_wine.parent.mkdir(parents=True)
    other_wine.write_bytes(b"wine")
    env = {"WINEPREFIX": str(current.prefix), "PROTONPATH": str(other_proton)}
    monkeypatch.setattr(service, "find_wine_session", lambda _: (123, env))
    monkeypatch.setattr(service.shutil, "which", lambda _: "/usr/bin/nsenter")
    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(
        service.subprocess, "Popen", lambda command, **kwargs: calls.append((command, kwargs))
    )

    log_dir = current.prefix / "logs"
    log_dir.mkdir(parents=True)
    (log_dir / f"{app}.log").write_text("previous\n")

    assert service.launch(current, app) == 0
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
    assert kwargs["env"] == env
    assert (log_dir / f"{app}.prev.log").read_text() == "previous\n"
    if app == "hearthstone":
        assert command[7:] == ["cmd.exe", "/c", wine.windows_path(current.launcher), "hearthstone"]
    else:
        assert command[7:] == [str(current.hdt_exe)]


def test_launch_bootstraps_umu_when_no_wine_session_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    monkeypatch.setattr(service, "find_wine_session", lambda _: None)
    monkeypatch.setattr(service, "umu_command", lambda: ["umu-run"])
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(service, "desktop_environment", lambda: {"DISPLAY": ":1"})
    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(
        service.subprocess, "Popen", lambda command, **kwargs: calls.append((command, kwargs))
    )

    assert service.launch(current, "hearthstone") == 0
    command, kwargs = calls[0]
    assert command == ["umu-run", str(current.launcher), "hearthstone"]
    env = kwargs["env"]
    assert isinstance(env, dict)
    assert env["DISPLAY"] == ":1"


def test_install_hdt_runs_velopack_installer_and_enables_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    profile = current.hdt_profile_dir / "config.xml"
    profile.parent.mkdir(parents=True)
    profile.write_text("<Config><CheckForUpdates>false</CheckForUpdates></Config>")
    monkeypatch.setattr(apps, "umu_command", lambda: ["umu-run"])
    monkeypatch.setattr(apps, "download", lambda _url, dst: dst.write_bytes(b"installer"))

    def fake_run(self, command, *, env=None, check=True):
        del env, check
        assert command[0] == "umu-run"
        assert command[-1] == "--silent"
        current.hdt_current_exe.parent.mkdir(parents=True, exist_ok=True)
        current.hdt_current_exe.write_bytes(b"new-hdt")
        current.hdt_exe.write_bytes(b"stub")
        (current.hdt_install_dir / "Update.exe").write_bytes(b"velopack")

    monkeypatch.setattr(io.OperationContext, "run", fake_run)

    ctx = io.OperationContext(current)
    apps.install_hdt(
        ctx,
        "https://example.invalid/HDT-Installer.exe",
        "latest",
        settings.HearthstoneSettings(),
    )
    assert current.hdt_current_exe.read_bytes() == b"new-hdt"
    assert "<CheckForUpdates>true</CheckForUpdates>" in profile.read_text()
    assert ctx.backup_root is not None


def test_install_hdt_fails_when_velopack_payload_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    monkeypatch.setattr(apps, "umu_command", lambda: ["umu-run"])
    monkeypatch.setattr(apps, "download", lambda _url, dst: dst.write_bytes(b"installer"))
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)

    with pytest.raises(SetupError, match="complete Velopack installation"):
        apps.install_hdt(
            io.OperationContext(current),
            "https://example.invalid/HDT-Installer.exe",
            "latest",
            settings.HearthstoneSettings(),
        )


def test_configure_hearthstone_options_preserves_in_game_audio_when_omitted(tmp_path: Path) -> None:
    current = make_config(tmp_path)
    current.config_path.parent.mkdir(parents=True)
    current.config_path.write_text(
        '{"target_frame_rate": 160, "graphics_quality": "max", "primary_display": "DP-1"}'
    )
    options = current.drive_c / "users/steamuser/AppData/Local/Blizzard/Hearthstone/options.txt"
    options.parent.mkdir(parents=True)
    options.write_text("soundvolume=0.27\nmusicvolume=0.36\ntargetframerate=60\nwinposy=-120\n")

    loaded = apps.configure_hearthstone_options(io.OperationContext(current))
    content = options.read_text()
    assert loaded.primary_display == "DP-1"
    assert "soundvolume=0.27" in content
    assert "musicvolume=0.36" in content
    assert "targetframerate=160" in content
    assert "graphicsquality=2" in content
    assert "winposy=0" in content

    with pytest.raises(ValidationError):
        settings.HearthstoneSettings(target_frame_rate=500)


def test_configure_hdt_enables_background_hiding_and_sanitizes_window_top(tmp_path: Path) -> None:
    current = make_config(tmp_path)
    profile = current.hdt_profile_dir / "config.xml"
    profile.parent.mkdir(parents=True)
    profile.write_text(
        "<Config><HideInBackground>false</HideInBackground>"
        "<HideMenuOverlayInBackground>false</HideMenuOverlayInBackground>"
        "<TrackerWindowLeft>2262</TrackerWindowLeft>"
        "<TrackerWindowTop>-313</TrackerWindowTop>"
        "<OverlayPlayerScaling>135</OverlayPlayerScaling></Config>"
    )
    apps.configure_hdt_and_logs(io.OperationContext(current))
    result = profile.read_text()
    assert "<HideInBackground>true</HideInBackground>" in result
    assert "<HideMenuOverlayInBackground>true</HideMenuOverlayInBackground>" in result
    assert "<TrackerWindowLeft>2262</TrackerWindowLeft>" in result
    assert "<TrackerWindowTop>150</TrackerWindowTop>" in result
    assert "<OverlayPlayerScaling>135</OverlayPlayerScaling>" in result


def test_configure_kde_writes_plasma6_order_and_primary_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)
    rules = tmp_path / ".config/kwinrulesrc"
    rules.parent.mkdir(parents=True)
    rules.write_text(
        "[General]\nOrder=other-rule,hshs-tracker,hearthstone-tracker\n\n"
        "[hshs-tracker]\nEnabled=true\n\n"
        "[hearthstone-tracker]\nDescription=Custom tracker (Right Monitor)\n"
        "position=3600,150\nscreen=1\n"
    )

    desktop.configure_kde(
        io.OperationContext(current),
        settings.HearthstoneSettings(primary_display="DP-1"),
        reload_desktop=False,
    )

    text = rules.read_text()
    assert (
        "Order=other-rule,hearthstone-tracker,hearthstone-launcher-console-hidden,"
        "hearthstone-battlenet,hearthstone-game"
    ) in text
    assert "[hshs-tracker]" not in text
    assert "count=" not in text
    assert "Description=Custom tracker (Right Monitor)" in text
    assert "title=^Hearthstone Deck Tracker.*$" in text

    script_text = (
        tmp_path / ".local/share/kwin/scripts/hearthstone-hdt-overlay/contents/code/main.js"
    ).read_text()
    assert 'const PRIMARY_DISPLAY = "DP-1";' in script_text


def test_configure_desktop_writes_installed_cli_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(desktop, "cli_executable", lambda: "/home/test/.local/bin/hearthstone")
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)

    desktop.configure_desktop(io.OperationContext(current))
    entry = (tmp_path / ".local/share/applications/hearthstone.desktop").read_text()
    assert 'Exec="/home/test/.local/bin/hearthstone" launch --app hearthstone' in entry


def test_proton_install_verifies_sha512(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    current = make_config(tmp_path)
    native_name = f"{current.proton_version}-{apps.os.uname().machine}"
    payload = tmp_path / "payload" / native_name
    payload.mkdir(parents=True)
    (payload / "proton").write_text("native runner")
    archive = tmp_path / f"{native_name}.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(payload, arcname=native_name)

    checksum = tmp_path / f"{native_name}.sha512sum"
    checksum.write_text(f"{io.sha512(archive)}  {archive.name}\n")
    release = {
        "assets": [
            {"name": name, "browser_download_url": f"https://example.invalid/{name}"}
            for name in (archive.name, checksum.name)
        ]
    }
    monkeypatch.setattr(apps, "github_release", lambda _repo, _tag: release)
    monkeypatch.setattr(
        apps, "download", lambda url, dst: shutil.copy2(tmp_path / Path(url).name, dst)
    )

    apps.install_proton(io.OperationContext(current))
    assert (current.proton_dir / "proton").read_text() == "native runner"


def test_state_persists_between_commands(tmp_path: Path) -> None:
    current = replace(make_config(tmp_path), scale=1.5, windows_user="custom")
    service.save_state(io.OperationContext(current))
    parser = cli.make_parser()
    args = parser.parse_args(["launch", "--app", "hdt", "--prefix", str(current.prefix)])
    restored = cli.config_from_args(args)
    assert restored.scale == 1.5
    assert restored.windows_user == "custom"
    assert restored.compatibility_tools == current.compatibility_tools


def test_atomic_write_preserves_symlink_and_permissions(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_text("old")
    source.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(source)

    io.OperationContext(make_config(tmp_path)).write_text(link, "new")
    assert link.is_symlink()
    assert source.read_text() == "new"
    assert (source.stat().st_mode & 0o777) == 0o600


def test_native_dotnet_installed_scopes_to_ndp_v4_full(tmp_path: Path) -> None:
    current = make_config(tmp_path)
    current.prefix.mkdir(parents=True)
    reg = current.prefix / "system.reg"
    reg.write_text('[Software\\\\Other]\n"Release"=dword:00080eb1\n')
    assert not wine.native_dotnet_installed(current.prefix)

    reg.write_text(
        "[Software\\\\Microsoft\\\\NET Framework Setup\\\\NDP\\\\v4\\\\Full]\n"
        '"Release"=dword:00080eb1\n'
    )
    assert wine.native_dotnet_installed(current.prefix)


def test_remove_forced_screen_arguments_quote_safe() -> None:
    fn = apps.remove_forced_screen_arguments
    assert fn("-force-d3d11 -screen-fullscreen 0") == "-force-d3d11"
    assert fn("-screen-width 1920 -screen-height 1080 -custom") == "-custom"
    assert (
        fn('-flag "keep -screen-width 100 inside quotes" -screen-fullscreen 0')
        == '-flag "keep -screen-width 100 inside quotes"'
    )
    assert fn("-screen-fullscreen 1") == "-screen-fullscreen 1"


def test_configure_scaling_syncs_unity_screenmanager_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    current.prefix.mkdir(parents=True)
    monkeypatch.setattr(wine, "umu_command", lambda: ["umu-run"])
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)

    game_settings = settings.HearthstoneSettings(
        graphics_fullscreen=False,
        graphics_width=3840,
        graphics_height=2043,
        winposx=0,
        winposy=0,
    )
    wine.configure_scaling(io.OperationContext(current), game_settings)

    reg = (current.prefix / "display.reg").read_text(encoding="utf-8")
    assert "[HKEY_CURRENT_USER\\Software\\Blizzard Entertainment\\Hearthstone]" in reg
    assert '"Screenmanager Fullscreen mode_h3630240806"=dword:00000003' in reg
    assert '"Screenmanager Resolution Width_h182942802"=dword:00000f00' in reg
    assert '"Screenmanager Resolution Height_h2627697771"=dword:000007fb' in reg
    assert '"Screenmanager Resolution Window Width_h2524650974"=dword:00000f00' in reg
    assert '"Screenmanager Resolution Window Height_h1684712807"=dword:000007fb' in reg
    assert '"Screenmanager Window Position X_h4088080503"=dword:00000000' in reg
    assert '"Screenmanager Window Position Y_h4088080502"=dword:00000000' in reg
