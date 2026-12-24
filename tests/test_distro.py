from __future__ import annotations

import io as stdlib_io
import tarfile
from pathlib import Path

import httpx2
import pytest

from hearthstone import distro, io, settings


@pytest.mark.parametrize(
    ("os_release", "available_binary", "expected_family"),
    [
        pytest.param("ID=endeavouros\nID_LIKE=arch\n", "pacman", "arch", id="arch derivative"),
        pytest.param("ID=ubuntu\nID_LIKE=debian\n", "apt-get", "debian", id="ubuntu"),
        pytest.param("ID=fedora\n", "dnf", "fedora", id="fedora"),
        pytest.param(
            "ID=opensuse-tumbleweed\nID_LIKE=suse\n", "zypper", "opensuse", id="tumbleweed"
        ),
        pytest.param("ID=nixos\n", None, None, id="unsupported"),
    ],
)
def test_find_package_manager(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    os_release: str,
    available_binary: str | None,
    expected_family: str | None,
) -> None:
    release_file = tmp_path / "os-release"
    release_file.write_text(os_release, encoding="utf-8")
    monkeypatch.setattr(
        distro.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name == available_binary else None,
    )
    spec = distro.find_package_manager(release_file)
    assert (spec.family if spec else None) == expected_family


def test_install_system_packages_debian_runs_apt_and_umu_zipapp(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    release_file = tmp_path / "os-release"
    release_file.write_text("ID=ubuntu\nID_LIKE=debian\n", encoding="utf-8")
    monkeypatch.setattr(
        distro.shutil,
        "which",
        lambda name: "/usr/bin/apt-get" if name == "apt-get" else None,
    )
    monkeypatch.setattr(
        distro.PackageManagerSpec,
        "is_package_installed",
        lambda _self, package: package == "unzip",
    )
    ran: list[list[str]] = []
    monkeypatch.setattr(io.OperationContext, "run", lambda _self, cmd, **_kw: ran.append(cmd))
    umu_calls: list[bool] = []
    monkeypatch.setattr(
        distro,
        "install_umu_zipapp",
        lambda _context, _http: umu_calls.append(True) or (tmp_path / "umu-run"),
    )

    with io.HttpClient() as http:
        distro.install_system_packages(
            io.OperationContext(install_config), http, os_release_path=release_file
        )
    assert ran[0] == ["sudo", "apt-get", "update"]
    assert ran[1][:4] == ["sudo", "apt-get", "install", "-y"]
    assert "wine" in ran[1]
    assert "unzip" not in ran[1]
    assert umu_calls == [True]


def umu_release_transport() -> httpx2.MockTransport:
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

    return httpx2.MockTransport(handler)


def test_install_umu_zipapp_extracts_executable(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(distro, "find_umu_run", lambda: None)

    destination = tmp_path / "bin/umu-run"
    with io.HttpClient(transport=umu_release_transport()) as http:
        installed = distro.install_umu_zipapp(
            io.OperationContext(install_config), http, destination=destination
        )

    assert installed == destination
    assert destination.read_bytes().startswith(b"#!/usr/bin/env python3")
    assert (destination.stat().st_mode & 0o111) == 0o111


def test_failed_umu_zipapp_install_leaves_original_and_no_temporary_file(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(distro, "find_umu_run", lambda: None)
    destination = tmp_path / "bin/umu-run"
    destination.parent.mkdir()
    destination.write_bytes(b"old")

    real_replace = Path.replace

    def fail_replace(self: Path, target: Path) -> Path:
        if target == destination:
            raise OSError("replace failed")

        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_replace)
    with (
        io.HttpClient(transport=umu_release_transport()) as http,
        pytest.raises(OSError, match="replace failed"),
    ):
        distro.install_umu_zipapp(
            io.OperationContext(install_config), http, destination=destination
        )

    assert destination.read_bytes() == b"old"
    assert [p.name for p in destination.parent.iterdir()] == ["umu-run"]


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
