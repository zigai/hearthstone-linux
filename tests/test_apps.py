from __future__ import annotations

import json
import tarfile
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx2
import pytest

from hearthstone import apps, io, settings
from hearthstone.errors import HearthstoneError


def installer_http() -> io.HttpClient:
    return io.HttpClient(
        transport=httpx2.MockTransport(lambda _request: httpx2.Response(200, content=b"x"))
    )


def test_install_hdt_runs_velopack_installer_and_enables_updates(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = install_config.hdt_profile_dir / "config.xml"
    profile.parent.mkdir(parents=True)
    profile.write_text("<Config><CheckForUpdates>false</CheckForUpdates></Config>")
    monkeypatch.setattr(apps, "umu_command", lambda: ["umu-run"])

    def fake_run(self, command, *, env=None, check=True):
        del self, env, check
        assert command[0] == "umu-run"
        assert command[-1] == "--silent"
        install_config.hdt_current_exe.parent.mkdir(parents=True, exist_ok=True)
        install_config.hdt_current_exe.write_bytes(b"new-hdt")
        install_config.hdt_exe.write_bytes(b"stub")
        (install_config.hdt_install_dir / "Update.exe").write_bytes(b"velopack")

    monkeypatch.setattr(io.OperationContext, "run", fake_run)

    context = io.OperationContext(install_config)
    with installer_http() as http:
        apps.install_hdt(
            context, http, "https://example.invalid/HDT-Installer.exe", settings.HearthstoneConfig()
        )

    assert install_config.hdt_current_exe.read_bytes() == b"new-hdt"
    assert "<CheckForUpdates>true</CheckForUpdates>" in profile.read_text()
    assert context.backup_root is not None


def test_install_hdt_fails_when_velopack_payload_is_incomplete(
    install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(apps, "umu_command", lambda: ["umu-run"])
    monkeypatch.setattr(io.OperationContext, "run", lambda *args, **kwargs: None)

    with (
        installer_http() as http,
        pytest.raises(HearthstoneError, match="complete Velopack installation"),
    ):
        apps.install_hdt(
            io.OperationContext(install_config),
            http,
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
graphics_quality = "high"
vsync = false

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
    assert "vsync=0" in content
    assert "winposy=0" in content
    assert "graphicswidth=" not in content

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
        settings.HdtSettings(tracker_top_floor=150),
    )
    result = profile.read_text()
    assert "<HideInBackground>true</HideInBackground>" in result
    assert "<HideMenuOverlayInBackground>true</HideMenuOverlayInBackground>" in result
    assert "<OverlayCardAnimations>false</OverlayCardAnimations>" in result
    assert "<OverlayCardAnimationsOpacity>false</OverlayCardAnimationsOpacity>" in result
    assert "<TrackerWindowLeft>2262</TrackerWindowLeft>" in result
    assert "<TrackerWindowTop>150</TrackerWindowTop>" in result
    assert "<OverlayPlayerScaling>135</OverlayPlayerScaling>" in result


def test_update_hdt_config_edits_real_top_level_elements_only(
    tmp_path: Path, install_config: settings.InstallConfig
) -> None:
    path = tmp_path / "config.xml"
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<Config>\n"
        "  <!-- <HideInBackground>false</HideInBackground> -->\n"
        "  <Nested><HideInBackground>nested</HideInBackground></Nested>\n"
        "  <HideInBackground>\n    false\n  </HideInBackground>\n"
        "  <Empty />\n"
        "</Config>\n",
        encoding="utf-8",
    )

    apps.update_hdt_config(
        io.OperationContext(install_config),
        path,
        {"HideInBackground": "a&b <\\1> \\g<1>", "Empty": "x", "Added": "1"},
    )

    result = path.read_text(encoding="utf-8")
    root = ET.fromstring(result)
    assert result.startswith('<?xml version="1.0" encoding="utf-8"?>\n<Config>')
    assert "<!-- <HideInBackground>false</HideInBackground> -->" in result
    assert [child.tag for child in root] == ["Nested", "HideInBackground", "Empty", "Added"]
    assert root.findtext("HideInBackground") == "a&b <\\1> \\g<1>"
    assert root.findtext("Nested/HideInBackground") == "nested"
    assert root.findtext("Empty") == "x"
    assert root.findtext("Added") == "1"
    assert "  <Added>1</Added>\n</Config>" in result


def test_update_hdt_config_populates_self_closing_root(
    tmp_path: Path, install_config: settings.InstallConfig
) -> None:
    path = tmp_path / "config.xml"
    path.write_text("<Config />", encoding="utf-8")

    apps.update_hdt_config(io.OperationContext(install_config), path, {"CheckForUpdates": "true"})

    assert ET.fromstring(path.read_text(encoding="utf-8")).findtext("CheckForUpdates") == ("true")


def test_update_hdt_config_rejects_foreign_root_and_leaves_matching_file_untouched(
    tmp_path: Path, install_config: settings.InstallConfig
) -> None:
    path = tmp_path / "config.xml"
    context = io.OperationContext(install_config)
    path.write_text("<Other />", encoding="utf-8")
    with pytest.raises(HearthstoneError, match="no Config root element"):
        apps.update_hdt_config(context, path, {"A": "1"})

    original = "<Config><A>1</A><TrackerWindowTop>5</TrackerWindowTop></Config>"
    path.write_text(original, encoding="utf-8")
    apps.update_hdt_config(context, path, {"A": "1"}, tracker_top_floor=100)
    assert path.read_text(encoding="utf-8") == original
    assert context.backup_root is None


def test_write_launcher_scopes_clr_limits_to_hdt_with_hex_worker_count(
    install_config: settings.InstallConfig,
) -> None:
    apps.write_launcher(
        io.OperationContext(install_config),
        settings.HdtSettings(max_worker_threads=16),
    )
    lines = install_config.launcher_path.read_text().splitlines()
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
    text = install_config.launcher_path.read_text()
    assert "COMPlus_" not in text


def test_proton_install_verifies_sha512_and_returns_native_dir(
    tmp_path: Path, install_config: settings.InstallConfig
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

    with io.HttpClient(transport=httpx2.MockTransport(handler)) as http:
        proton_dir = apps.install_proton(io.OperationContext(install_config), http)

    assert proton_dir == install_config.compatibility_tools / native_name
    assert (proton_dir / "proton").read_text() == "native runner"


def test_configure_battlenet_disables_hardware_acceleration_and_preserves_settings(
    install_config: settings.InstallConfig,
) -> None:
    path = install_config.user_dir / "AppData/Roaming/Battle.net/Battle.net.config"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "Client": {"AutoLogin": "true", "HardwareAcceleration": "true"},
                "Games": {
                    "hs_beta": {
                        "AdditionalLaunchArguments": "-force-d3d11 -screen-width 1920 -screen-fullscreen 0",
                        "ServerUid": "hs_beta",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    applied = apps.configure_battlenet(io.OperationContext(install_config))

    assert applied is True
    updated = json.loads(path.read_text(encoding="utf-8"))
    assert updated["Client"] == {"AutoLogin": "true", "HardwareAcceleration": "false"}
    assert updated["Games"]["hs_beta"] == {
        "AdditionalLaunchArguments": "-force-d3d11",
        "ServerUid": "hs_beta",
    }


def test_configure_battlenet_skips_when_config_is_missing(
    install_config: settings.InstallConfig,
) -> None:
    path = install_config.user_dir / "AppData/Roaming/Battle.net/Battle.net.config"

    applied = apps.configure_battlenet(io.OperationContext(install_config))

    assert applied is False
    assert not path.exists()


@pytest.mark.parametrize(
    ("raw", "error_pattern"),
    [
        ('["unexpected"]', "expected a JSON object"),
        ('{"Client": []}', "invalid Client object"),
        ('{"Games": []}', "invalid Games object"),
        ('{"Games": {"hs_beta": []}}', "invalid Hearthstone object"),
    ],
)
def test_configure_battlenet_rejects_malformed_config(
    install_config: settings.InstallConfig,
    raw: str,
    error_pattern: str,
) -> None:
    path = install_config.user_dir / "AppData/Roaming/Battle.net/Battle.net.config"
    path.parent.mkdir(parents=True)
    path.write_text(raw, encoding="utf-8")

    with pytest.raises(HearthstoneError, match=error_pattern):
        apps.configure_battlenet(io.OperationContext(install_config))

    assert path.read_text(encoding="utf-8") == raw


def test_remove_forced_screen_arguments_quote_safe() -> None:
    fn = apps.remove_forced_screen_arguments
    assert fn("-force-d3d11 -screen-fullscreen 0") == "-force-d3d11"
    assert fn("-screen-width 1920 -screen-height 1080 -custom") == "-custom"
    assert (
        fn('-flag "keep -screen-width 100 inside quotes" -screen-fullscreen 0')
        == '-flag "keep -screen-width 100 inside quotes"'
    )
    assert fn("-screen-fullscreen 1") == "-screen-fullscreen 1"


def test_update_hdt_config_preserves_xml_declaration_with_utf8_bom(
    tmp_path: Path, install_config: settings.InstallConfig
) -> None:
    path = tmp_path / "config.xml"
    path.write_bytes(
        '\ufeff<?xml version="1.0" encoding="utf-8"?>\n'
        "<Config><HideInBackground>false</HideInBackground></Config>\n".encode()
    )

    apps.update_hdt_config(io.OperationContext(install_config), path, {"HideInBackground": "true"})

    result = path.read_text(encoding="utf-8")
    assert result.startswith('<?xml version="1.0" encoding="utf-8"?>\n<Config>')
    assert ET.fromstring(result).findtext("HideInBackground") == "true"


def test_proton_install_stages_extraction_and_rejects_empty_checksum(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    native_name = f"{install_config.proton_version}-{apps.os.uname().machine}"
    release = {
        "assets": [
            {
                "name": f"{native_name}.tar.gz",
                "browser_download_url": f"https://dl.example/{native_name}.tar.gz",
            },
            {
                "name": f"{native_name}.sha512sum",
                "browser_download_url": f"https://dl.example/{native_name}.sha512sum",
            },
        ]
    }
    checksum_body = b"  \n"
    archive_body = b"archive"

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "api.github.com":
            return httpx2.Response(200, json=release)

        if request.url.path.endswith(".sha512sum"):
            return httpx2.Response(200, content=checksum_body)

        return httpx2.Response(200, content=archive_body)

    with (
        io.HttpClient(transport=httpx2.MockTransport(handler)) as http,
        pytest.raises(HearthstoneError, match="empty SHA-512 checksum"),
    ):
        apps.install_proton(io.OperationContext(install_config), http)

    archive_file = tmp_path / f"{native_name}.tar.gz"
    archive_file.write_bytes(archive_body)
    checksum_body = f"{io.sha512(archive_file)}  {archive_file.name}\n".encode()

    def half_extract(_archive: Path, destination: Path) -> None:
        (destination / native_name).mkdir(parents=True, exist_ok=True)
        (destination / native_name / "proton").write_text("partial", encoding="utf-8")
        raise OSError("ENOSPC")

    monkeypatch.setattr(apps, "safe_extract_tar", half_extract)
    with (
        io.HttpClient(transport=httpx2.MockTransport(handler)) as http,
        pytest.raises(OSError, match="ENOSPC"),
    ):
        apps.install_proton(io.OperationContext(install_config), http)

    assert not (install_config.compatibility_tools / native_name).exists()
