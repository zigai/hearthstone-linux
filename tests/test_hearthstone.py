from __future__ import annotations

import io as stdlib_io
import tarfile
from pathlib import Path

import httpx2
import pytest
from pydantic import ValidationError

from hearthstone import apps, cli, desktop, distro, io, overlay_helper, service, settings, wine
from hearthstone.errors import SetupError


def make_config(tmp_path: Path) -> settings.InstallConfig:
    return settings.InstallConfig(
        prefix=tmp_path / "prefix",
        compatibility_tools=tmp_path / "compatibilitytools.d",
        proton_version=settings.DEFAULT_PROTON_VERSION,
        hdt_version=settings.DEFAULT_HDT_VERSION,
        scale=settings.DEFAULT_SCALE,
        windows_user=None,
        config_path=tmp_path / "config/config.toml",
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


def test_proton_environment_applies_custom_dll_overrides_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PROTON_NO_NTSYNC", raising=False)
    current = make_config(tmp_path)
    app_config = settings.HearthstoneConfig(
        runtime=settings.RuntimeSettings(
            dll_overrides={"winhttp": "n,b"},
            env={"CUSTOM_FLAG": "1", "PROTON_NO_NTSYNC": "1"},
        )
    )
    env = wine.proton_environment(current, app_config)
    assert env["WINEDLLOVERRIDES"].endswith("winhttp=n,b")
    assert env["CUSTOM_FLAG"] == "1"
    assert env["PROTON_NO_NTSYNC"] == "1"
    assert env["STEAM_COMPAT_INSTALL_PATH"].endswith("Battle.net")


def test_proton_environment_omits_optional_overrides_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WINEDLLOVERRIDES", raising=False)
    monkeypatch.delenv("PROTON_NO_NTSYNC", raising=False)
    env = wine.proton_environment(make_config(tmp_path), settings.HearthstoneConfig())
    assert "WINEDLLOVERRIDES" not in env
    assert "PROTON_NO_NTSYNC" not in env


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
    transport = httpx2.MockTransport(lambda _request: httpx2.Response(200, content=b"installer"))
    monkeypatch.setattr(
        apps,
        "create_http_client",
        lambda *, timeout=30.0: io.create_http_client(timeout=timeout, transport=transport),
    )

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
        settings.HearthstoneConfig(),
    )
    assert current.hdt_current_exe.read_bytes() == b"new-hdt"
    assert "<CheckForUpdates>true</CheckForUpdates>" in profile.read_text()
    assert ctx.backup_root is not None


def test_install_hdt_fails_when_velopack_payload_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    monkeypatch.setattr(apps, "umu_command", lambda: ["umu-run"])
    transport = httpx2.MockTransport(lambda _request: httpx2.Response(200, content=b"installer"))
    monkeypatch.setattr(
        apps,
        "create_http_client",
        lambda *, timeout=30.0: io.create_http_client(timeout=timeout, transport=transport),
    )
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)

    with pytest.raises(SetupError, match="complete Velopack installation"):
        apps.install_hdt(
            io.OperationContext(current),
            "https://example.invalid/HDT-Installer.exe",
            "latest",
            settings.HearthstoneConfig(),
        )


def test_toml_config_roundtrip_and_options_preservation(tmp_path: Path) -> None:
    current = make_config(tmp_path)
    current.config_path.parent.mkdir(parents=True)
    current.config_path.write_text(
        """
[runtime]
scale = 1.75

[game]
target_frame_rate = 160
graphics_quality = "max"

[desktop]
primary_display = "DP-1"
dark_wine_colors = true
""".lstrip(),
        encoding="utf-8",
    )
    options = current.drive_c / "users/steamuser/AppData/Local/Blizzard/Hearthstone/options.txt"
    options.parent.mkdir(parents=True)
    options.write_text("soundvolume=0.27\nmusicvolume=0.36\ntargetframerate=60\nwinposy=-120\n")

    loaded = apps.configure_hearthstone_options(io.OperationContext(current))
    content = options.read_text()
    assert loaded.runtime.scale == 1.75
    assert loaded.desktop.primary_display == "DP-1"
    assert loaded.desktop.dark_wine_colors is True
    assert "soundvolume=0.27" in content
    assert "musicvolume=0.36" in content
    assert "targetframerate=160" in content
    assert "graphicsquality=2" in content
    assert "winposy=0" in content
    assert "graphicswidth=" not in content
    assert (current.config_path.parent / "config.schema.json").is_file()

    reparsed_path = tmp_path / "roundtrip.toml"
    reparsed_path.write_text(loaded.to_toml(), encoding="utf-8")
    assert settings.load_config(reparsed_path) == loaded

    with pytest.raises(ValidationError):
        settings.GameSettings(target_frame_rate=500)


def test_configure_hdt_respects_hdt_settings(tmp_path: Path) -> None:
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
    apps.configure_hdt_and_logs(
        io.OperationContext(current),
        settings.HdtSettings(clamp_negative_top=150),
    )
    result = profile.read_text()
    assert "<HideInBackground>true</HideInBackground>" in result
    assert "<HideMenuOverlayInBackground>true</HideMenuOverlayInBackground>" in result
    assert "<TrackerWindowLeft>2262</TrackerWindowLeft>" in result
    assert "<TrackerWindowTop>150</TrackerWindowTop>" in result
    assert "<OverlayPlayerScaling>135</OverlayPlayerScaling>" in result


def test_configure_kde_uses_xdg_dirs_and_writes_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)
    rules = tmp_path / "cfg/kwinrulesrc"
    rules.parent.mkdir(parents=True)
    rules.write_text(
        "[General]\nOrder=other-rule,hearthstone-tracker\n\n"
        "[hearthstone-tracker]\nDescription=Custom tracker\n"
        "position=3600,150\nscreen=1\n"
    )

    desktop.configure_kde(
        io.OperationContext(current),
        settings.HearthstoneConfig(desktop=settings.DesktopSettings(primary_display="DP-1")),
        reload_desktop=False,
    )

    text = rules.read_text()
    assert (
        "Order=other-rule,hearthstone-tracker,hearthstone-launcher-console-hidden,"
        "hearthstone-battlenet,hearthstone-game"
    ) in text
    assert (tmp_path / "data/kwin/scripts/hearthstone-hdt-overlay/contents/code/main.js").is_file()
    dbus_service = (
        tmp_path / f"data/dbus-1/services/{overlay_helper.OVERLAY_DBUS_SERVICE}.service"
    )
    assert dbus_service.is_file()
    dbus_text = dbus_service.read_text(encoding="utf-8")
    assert f"Name={overlay_helper.OVERLAY_DBUS_SERVICE}" in dbus_text
    assert "overlay-helper" in dbus_text


def test_configure_desktop_uses_xdg_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(desktop, "cli_executable", lambda: "/home/test/.local/bin/hearthstone")
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)

    desktop.configure_desktop(io.OperationContext(current))
    entry = (tmp_path / "data/applications/hearthstone.desktop").read_text()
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

    checksum_bytes = f"{io.sha512(archive)}  {archive.name}\n".encode()
    release = {
        "assets": [
            {"name": name, "browser_download_url": f"https://downloads.example/{name}"}
            for name in (archive.name, f"{native_name}.sha512sum")
        ]
    }
    archive_bytes = archive.read_bytes()

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "api.github.com":
            assert request.headers["accept"] == "application/vnd.github+json"
            return httpx2.Response(200, json=release)

        if request.url.path.endswith(".tar.gz"):
            return httpx2.Response(
                200,
                content=archive_bytes,
                headers={"content-length": str(len(archive_bytes))},
            )

        if request.url.path.endswith(".sha512sum"):
            return httpx2.Response(200, content=checksum_bytes)

        return httpx2.Response(404)

    transport = httpx2.MockTransport(handler)
    monkeypatch.setattr(
        apps,
        "create_http_client",
        lambda *, timeout=30.0: io.create_http_client(timeout=timeout, transport=transport),
    )

    apps.install_proton(io.OperationContext(current))
    assert (current.proton_dir / "proton").read_text() == "native runner"


def test_http_errors_translate_to_setup_error(tmp_path: Path) -> None:
    transport = httpx2.MockTransport(
        lambda request: (
            httpx2.Response(200, json=["not", "a", "dict"])
            if request.url.path == "/list"
            else httpx2.Response(404)
        )
    )
    with io.create_http_client(transport=transport) as client:
        with pytest.raises(SetupError, match="failed to fetch"):
            io.download_json("https://example.invalid/missing", client=client)

        with pytest.raises(SetupError, match="unexpected response"):
            io.download_json("https://example.invalid/list", client=client)

        with pytest.raises(SetupError, match="failed to download"):
            io.download("https://example.invalid/missing.bin", tmp_path / "out.bin", client=client)


def test_cli_merges_toml_config_with_flag_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[runtime]
prefix = "{tmp_path / "from-toml"}"
compatibility_tools = "{tmp_path / "compat"}"
scale = 1.5
windows_user = "custom"
""".lstrip(),
        encoding="utf-8",
    )
    override_prefix = tmp_path / "from-flag"
    captured: list[tuple[settings.InstallConfig, str]] = []
    monkeypatch.setattr(
        service,
        "launch",
        lambda config, app="all": captured.append((config, app)) or 0,
    )

    cli.make_cli(sys_exit_enabled=False).run(
        cli.HearthstoneCLI,
        args=[
            "launch",
            "--app",
            "hdt",
            "--config",
            str(cfg_path),
            "--prefix",
            str(override_prefix),
        ],
    )
    assert len(captured) == 1
    restored, app = captured[0]
    assert app == "hdt"
    assert restored.prefix == override_prefix
    assert restored.scale == 1.5
    assert restored.windows_user == "custom"
    assert restored.compatibility_tools == tmp_path / "compat"


@pytest.mark.parametrize(
    ("os_release", "available_binary", "expected_family"),
    [
        ("ID=endeavouros\nID_LIKE=arch\n", "pacman", "arch"),
        ("ID=ubuntu\nID_LIKE=debian\n", "apt-get", "debian"),
        ("ID=fedora\n", "dnf", "fedora"),
        ("ID=opensuse-tumbleweed\nID_LIKE=suse\n", "zypper", "opensuse"),
        ("ID=nixos\n", None, "unknown"),
    ],
)
def test_detect_distro_family(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    os_release: str,
    available_binary: str | None,
    expected_family: str,
) -> None:
    release_file = tmp_path / "os-release"
    release_file.write_text(os_release, encoding="utf-8")
    monkeypatch.setattr(
        distro.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name == available_binary else None,
    )
    assert distro.detect_distro_family(release_file) == expected_family


def test_install_system_packages_debian_runs_apt_and_umu_zipapp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    release_file = tmp_path / "os-release"
    release_file.write_text("ID=ubuntu\nID_LIKE=debian\n", encoding="utf-8")
    monkeypatch.setattr(
        distro.shutil,
        "which",
        lambda name: "/usr/bin/apt-get" if name == "apt-get" else None,
    )
    monkeypatch.setattr(distro, "package_is_installed", lambda _fam, pkg: pkg == "unzip")
    ran: list[list[str]] = []
    monkeypatch.setattr(io.OperationContext, "run", lambda self, cmd, **kw: ran.append(cmd))
    umu_calls: list[bool] = []
    monkeypatch.setattr(
        distro,
        "install_umu_zipapp",
        lambda _ctx: umu_calls.append(True) or (tmp_path / "umu-run"),
    )

    distro.install_system_packages(io.OperationContext(current), os_release_path=release_file)
    assert ran[0] == ["sudo", "apt-get", "update"]
    assert ran[1][:4] == ["sudo", "apt-get", "install", "-y"]
    assert "wine" in ran[1]
    assert "unzip" not in ran[1]
    assert umu_calls == [True]


def test_install_umu_zipapp_extracts_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    monkeypatch.setattr(distro, "find_umu_run", lambda: None)

    tar_buffer = stdlib_io.BytesIO()
    with tarfile.open(fileobj=tar_buffer, mode="w") as bundle:
        payload = b"#!/usr/bin/env python3\nprint('umu')\n"
        info = tarfile.TarInfo("umu/umu-run")
        info.size = len(payload)
        info.mode = 0o744
        bundle.addfile(info, stdlib_io.BytesIO(payload))
    archive_bytes = tar_buffer.getvalue()

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "api.github.com":
            return httpx2.Response(
                200,
                json={
                    "assets": [
                        {
                            "name": "umu-launcher-1.4.4-zipapp.tar",
                            "browser_download_url": "https://downloads.example/umu-launcher-1.4.4-zipapp.tar",
                        }
                    ]
                },
            )

        return httpx2.Response(200, content=archive_bytes)

    destination = tmp_path / "bin/umu-run"
    with io.create_http_client(transport=httpx2.MockTransport(handler)) as client:
        installed = distro.install_umu_zipapp(
            io.OperationContext(current),
            destination=destination,
            client=client,
        )

    assert installed == destination
    assert destination.read_bytes().startswith(b"#!/usr/bin/env python3")
    assert (destination.stat().st_mode & 0o111) == 0o111


def test_should_manage_kde_auto_detects_desktop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        distro.shutil, "which", lambda name: "/usr/bin/qdbus6" if name == "qdbus6" else None
    )
    assert distro.should_manage_kde("auto", env={"XDG_CURRENT_DESKTOP": "KDE"}) is True
    assert distro.should_manage_kde("auto", env={"XDG_CURRENT_DESKTOP": "GNOME"}) is False
    assert distro.should_manage_kde("enabled", env={"XDG_CURRENT_DESKTOP": "GNOME"}) is True
    assert distro.should_manage_kde("disabled", env={"XDG_CURRENT_DESKTOP": "KDE"}) is False
    assert (
        distro.should_manage_kde("enabled", skip_kde=True, env={"XDG_CURRENT_DESKTOP": "KDE"})
        is False
    )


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


def test_configure_scaling_syncs_unity_registry_and_optional_dark_colors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_config(tmp_path)
    current.prefix.mkdir(parents=True)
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
    wine.configure_scaling(io.OperationContext(current), app_config)

    reg = (current.prefix / "display.reg").read_text(encoding="utf-8")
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
    wine.configure_scaling(io.OperationContext(current), dark_config)
    dark_reg = (current.prefix / "display.reg").read_text(encoding="utf-8")
    assert "[HKEY_CURRENT_USER\\Control Panel\\Colors]" in dark_reg


def test_overlay_helper_window_matching_and_pid_parsing() -> None:
    assert overlay_helper.parse_pid_argument("2590322") == 2590322
    assert overlay_helper.parse_pid_argument(42.0) == 42
    assert overlay_helper.parse_pid_argument("") is None
    assert overlay_helper.parse_pid_argument("0") is None
    assert overlay_helper.parse_pid_argument("-5") is None
    assert overlay_helper.parse_pid_argument("not-a-pid") is None
    assert overlay_helper.parse_pid_argument(True) is None

    base = {
        "override_redirect": True,
        "map_state": overlay_helper.IS_VIEWABLE,
        "width": 3838,
        "height": 2042,
        "wm_class": "steam_app_default steam_app_default",
        "window_pid": 2590322,
        "target_pid": 2590322,
    }
    assert overlay_helper.is_matching_overlay(**base) is True
    assert overlay_helper.is_matching_overlay(**{**base, "target_pid": None}) is True
    assert overlay_helper.is_matching_overlay(**{**base, "override_redirect": False}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "map_state": 0}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "width": 200}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "height": 100}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "wm_class": "xembedsniproxy"}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "wm_class": ""}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "target_pid": 9999}) is False
