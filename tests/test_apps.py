from __future__ import annotations

import tarfile
from pathlib import Path

import httpx2
import pytest

from hearthstone import apps, io, settings
from hearthstone.errors import HearthstoneError


def use_transport(monkeypatch: pytest.MonkeyPatch, transport: httpx2.BaseTransport) -> None:
    monkeypatch.setattr(
        apps,
        "create_http_client",
        lambda *, timeout=30.0: io.create_http_client(timeout=timeout, transport=transport),
    )


def test_install_hdt_runs_velopack_installer_and_enables_updates(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = install_config.hdt_profile_dir / "config.xml"
    profile.parent.mkdir(parents=True)
    profile.write_text("<Config><CheckForUpdates>false</CheckForUpdates></Config>")
    monkeypatch.setattr(apps, "umu_command", lambda: ["umu-run"])
    use_transport(
        monkeypatch, httpx2.MockTransport(lambda _request: httpx2.Response(200, content=b"x"))
    )

    def fake_run(self, command, *, env=None, check=True):
        del self, env, check
        assert command[0] == "umu-run"
        assert command[-1] == "--silent"
        install_config.hdt_current_exe.parent.mkdir(parents=True, exist_ok=True)
        install_config.hdt_current_exe.write_bytes(b"new-hdt")
        install_config.hdt_exe.write_bytes(b"stub")
        (install_config.hdt_install_dir / "Update.exe").write_bytes(b"velopack")

    monkeypatch.setattr(io.OperationContext, "run", fake_run)

    ctx = io.OperationContext(install_config)
    apps.install_hdt(ctx, "https://example.invalid/HDT-Installer.exe", settings.HearthstoneConfig())
    assert install_config.hdt_current_exe.read_bytes() == b"new-hdt"
    assert "<CheckForUpdates>true</CheckForUpdates>" in profile.read_text()
    assert ctx.backup_root is not None


def test_install_hdt_fails_when_velopack_payload_is_incomplete(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(apps, "umu_command", lambda: ["umu-run"])
    use_transport(
        monkeypatch, httpx2.MockTransport(lambda _request: httpx2.Response(200, content=b"x"))
    )
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)

    with pytest.raises(HearthstoneError, match="complete Velopack installation"):
        apps.install_hdt(
            io.OperationContext(install_config),
            "https://example.invalid/HDT-Installer.exe",
            settings.HearthstoneConfig(),
        )


def test_toml_config_roundtrip_and_options_preservation(
    tmp_path: Path, install_config: settings.InstallConfig
) -> None:
    install_config.config_path.parent.mkdir(parents=True)
    install_config.config_path.write_text(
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
    options = install_config.hearthstone_data_dir / "options.txt"
    options.parent.mkdir(parents=True)
    options.write_text("soundvolume=0.27\nmusicvolume=0.36\ntargetframerate=60\nwinposy=-120\n")

    loaded = apps.configure_hearthstone_options(
        io.OperationContext(install_config), settings.load_config(install_config.config_path)
    )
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
    assert (install_config.config_path.parent / "config.schema.json").is_file()

    reparsed_path = tmp_path / "roundtrip.toml"
    reparsed_path.write_text(loaded.to_toml(), encoding="utf-8")
    assert settings.load_config(reparsed_path) == loaded


def test_missing_config_is_seeded_from_options_txt(install_config: settings.InstallConfig) -> None:
    options = install_config.hearthstone_data_dir / "options.txt"
    options.parent.mkdir(parents=True)
    options.write_text("graphicsfullscreen=True\ntargetframerate=500\n")

    created = apps.configure_hearthstone_options(
        io.OperationContext(install_config), settings.HearthstoneConfig()
    )
    assert created.game.graphics_fullscreen is True
    assert created.game.target_frame_rate is None
    assert settings.load_config(install_config.config_path) == created


def test_configure_hdt_respects_hdt_settings(install_config: settings.InstallConfig) -> None:
    profile = install_config.hdt_profile_dir / "config.xml"
    profile.parent.mkdir(parents=True)
    profile.write_text(
        "<Config><HideInBackground>false</HideInBackground>"
        "<TrackerWindowLeft>2262</TrackerWindowLeft>"
        "<TrackerWindowTop>-313</TrackerWindowTop>"
        "<OverlayPlayerScaling>135</OverlayPlayerScaling></Config>"
    )
    apps.configure_hdt_and_logs(
        io.OperationContext(install_config),
        settings.HdtSettings(clamp_negative_top=150),
    )
    result = profile.read_text()
    assert "<HideInBackground>true</HideInBackground>" in result
    assert "<HideMenuOverlayInBackground>true</HideMenuOverlayInBackground>" in result
    assert "<OverlayCardAnimations>false</OverlayCardAnimations>" in result
    assert "<OverlayCardAnimationsOpacity>false</OverlayCardAnimationsOpacity>" in result
    assert "<TrackerWindowLeft>2262</TrackerWindowLeft>" in result
    assert "<TrackerWindowTop>150</TrackerWindowTop>" in result
    assert "<OverlayPlayerScaling>135</OverlayPlayerScaling>" in result


def test_write_launcher_scopes_clr_limits_to_hdt_with_hex_worker_count(
    install_config: settings.InstallConfig,
) -> None:
    apps.write_launcher(
        io.OperationContext(install_config),
        settings.HdtSettings(max_worker_threads=16),
    )
    lines = install_config.launcher.read_text().splitlines()
    hdt_line = next(i for i, line in enumerate(lines) if "HearthstoneDeckTracker.exe" in line)
    bnet_line = next(i for i, line in enumerate(lines) if "Battle.net.exe" in line)

    before_hdt = lines[:hdt_line]
    between = lines[hdt_line + 1 : bnet_line]
    assert 'set "COMPlus_SpinLimitConstant=0"' in before_hdt
    assert 'set "COMPlus_ThreadPool_UnfairSemaphoreSpinLimit=0"' in before_hdt
    assert 'set "COMPlus_ThreadPool_ForceMinWorkerThreads=2"' in before_hdt
    assert 'set "COMPlus_ThreadPool_ForceMaxWorkerThreads=10"' in before_hdt
    assert 'set "COMPlus_SpinLimitConstant="' in between
    assert 'set "COMPlus_ThreadPool_ForceMaxWorkerThreads="' in between


def test_write_launcher_omits_clr_limits_when_disabled(
    install_config: settings.InstallConfig,
) -> None:
    apps.write_launcher(
        io.OperationContext(install_config),
        settings.HdtSettings(max_worker_threads=None),
    )
    text = install_config.launcher.read_text()
    assert "COMPlus_" not in text


def test_proton_install_verifies_sha512_and_returns_native_dir(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    native_name = f"{install_config.proton_version}-{apps.os.uname().machine}"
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
            return httpx2.Response(200, json=release)

        if request.url.path.endswith(".tar.gz"):
            return httpx2.Response(200, content=archive_bytes)

        return httpx2.Response(200, content=checksum_bytes)

    use_transport(monkeypatch, httpx2.MockTransport(handler))

    proton_dir = apps.install_proton(io.OperationContext(install_config))
    assert proton_dir == install_config.compatibility_tools / native_name
    assert (proton_dir / "proton").read_text() == "native runner"


def test_battlenet_config_that_is_not_an_object_is_rejected(
    install_config: settings.InstallConfig,
) -> None:
    path = install_config.user_dir / "AppData/Roaming/Battle.net/Battle.net.config"
    path.parent.mkdir(parents=True)
    path.write_text('["unexpected"]')

    with pytest.raises(HearthstoneError, match="expected a JSON object"):
        apps.configure_battlenet_game_arguments(io.OperationContext(install_config))


def test_remove_forced_screen_arguments_quote_safe() -> None:
    fn = apps.remove_forced_screen_arguments
    assert fn("-force-d3d11 -screen-fullscreen 0") == "-force-d3d11"
    assert fn("-screen-width 1920 -screen-height 1080 -custom") == "-custom"
    assert (
        fn('-flag "keep -screen-width 100 inside quotes" -screen-fullscreen 0')
        == '-flag "keep -screen-width 100 inside quotes"'
    )
    assert fn("-screen-fullscreen 1") == "-screen-fullscreen 1"
