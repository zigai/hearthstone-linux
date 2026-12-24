from __future__ import annotations

from pathlib import Path

import httpx2
import pytest

from hearthstone import io, settings
from hearthstone.errors import ExternalCommandError, HearthstoneError


def test_http_errors_translate_to_hearthstone_error(tmp_path: Path) -> None:
    transport = httpx2.MockTransport(
        lambda request: (
            httpx2.Response(200, json=["not", "a", "release"])
            if request.url.path.endswith("/latest")
            else httpx2.Response(404)
        )
    )
    with io.HttpClient(transport=transport) as http:
        with pytest.raises(HearthstoneError, match="failed to fetch"):
            http.fetch_json("https://example.invalid/missing")

        with pytest.raises(HearthstoneError, match="unexpected release metadata"):
            http.fetch_github_release("owner/repo")

        with pytest.raises(HearthstoneError, match="failed to download"):
            http.download("https://example.invalid/missing.bin", tmp_path / "out.bin")


def test_release_with_malformed_assets_is_rejected() -> None:
    transport = httpx2.MockTransport(
        lambda _request: httpx2.Response(200, json={"assets": ["not-an-asset"]})
    )
    with (
        io.HttpClient(transport=transport) as http,
        pytest.raises(HearthstoneError, match="unexpected release metadata"),
    ):
        http.fetch_github_release("owner/repo", "v1")


def test_run_reports_failed_and_missing_commands(install_config: settings.InstallConfig) -> None:
    context = io.OperationContext(install_config)
    with pytest.raises(ExternalCommandError, match="exited with status 1") as failed:
        context.run(["false"])

    assert failed.value.returncode == 1

    with pytest.raises(ExternalCommandError, match="command not found") as missing:
        context.run(["hearthstone-linux-test-missing-binary"])

    assert missing.value.returncode is None


def test_atomic_write_preserves_symlink_and_permissions(
    tmp_path: Path, install_config: settings.InstallConfig
) -> None:
    source = tmp_path / "source"
    source.write_text("old")
    source.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(source)

    io.OperationContext(install_config).write_text(link, "new")
    assert link.is_symlink()
    assert source.read_text() == "new"
    assert (source.stat().st_mode & 0o777) == 0o600


def test_failed_atomic_write_leaves_original_and_no_temporary_file(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "settings.txt"
    target.write_text("old")

    def fail_replace(_self: Path, _target: Path) -> Path:
        raise OSError("replace failed")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        io.OperationContext(install_config).write_text(target, "new", backup=False)

    assert target.read_text() == "old"
    assert [path.name for path in tmp_path.iterdir()] == ["settings.txt"]


def test_backup_is_retried_after_failed_copy(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "game.cfg"
    source.write_text("original")
    context = io.OperationContext(install_config)
    real_copy2 = io.shutil.copy2

    def fail_copy(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(io.shutil, "copy2", fail_copy)
    with pytest.raises(OSError, match="disk full"):
        context.backup(source)

    monkeypatch.setattr(io.shutil, "copy2", real_copy2)
    context.backup(source)

    assert context.backup_root is not None
    assert [path.read_text() for path in context.backup_root.iterdir()] == ["original"]


def test_update_section_terminates_last_line_before_appending() -> None:
    text = "[Plugins]\nFoo=bar"

    updated = io.replace_ini_section_values(text, "Plugins", {"Baz": "1"})

    assert updated == "[Plugins]\nFoo=bar\nBaz=1\n"


def test_update_section_terminates_header_without_newline() -> None:
    updated = io.replace_ini_section_values("[Plugins]", "Plugins", {"Baz": "1"})

    assert updated == "[Plugins]\nBaz=1\n"


def test_update_section_appends_with_crlf_when_file_uses_crlf() -> None:
    text = "[Plugins]\r\nFoo=bar"

    updated = io.replace_ini_section_values(text, "Plugins", {"Baz": "1"})

    assert updated == "[Plugins]\r\nFoo=bar\r\nBaz=1\r\n"


def test_update_section_replaces_key_with_spaces_around_equals() -> None:
    text = "[Plugins]\nFoo = bar\nOther=1\n"

    updated = io.replace_ini_section_values(text, "Plugins", {"Foo": "baz"})

    assert updated == "[Plugins]\nFoo=baz\nOther=1\n"


def test_update_section_overrides_duplicate_sections_and_keys() -> None:
    ini = io.IniFile(Path("kwinrc"), "[Plugins]\nA=old\n[Plugins]\nA=0\n")

    ini.update_section("Plugins", {"A": "1"})

    assert ini.section("Plugins") == {"A": "1"}


def test_backup_directory_partial_failure_retry_produces_complete_backup(
    tmp_path: Path, install_config: settings.InstallConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "profile"
    source.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    (source / "b.txt").write_text("beta", encoding="utf-8")
    context = io.OperationContext(install_config)
    real_copytree = io.shutil.copytree

    def partial_copytree(_src: Path, dst: Path, **_kwargs: object) -> Path:
        Path(dst).mkdir(parents=True, exist_ok=True)
        (Path(dst) / "a.txt").write_text("alpha", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(io.shutil, "copytree", partial_copytree)
    with pytest.raises(OSError, match="disk full"):
        context.backup(source)

    monkeypatch.setattr(io.shutil, "copytree", real_copytree)
    context.backup(source)

    assert context.backup_root is not None
    entries = list(context.backup_root.iterdir())
    assert len(entries) == 1
    assert (entries[0] / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert (entries[0] / "b.txt").read_text(encoding="utf-8") == "beta"


def test_http_download_failure_preserves_existing_destination(tmp_path: Path) -> None:
    class FailingStream(httpx2.SyncByteStream):
        def __iter__(self):
            yield b"partial"
            raise httpx2.ReadError("connection reset")

    transport = httpx2.MockTransport(lambda _request: httpx2.Response(200, stream=FailingStream()))
    destination = tmp_path / "artifact.bin"
    destination.write_bytes(b"existing")

    with (
        io.HttpClient(transport=transport) as http,
        pytest.raises(HearthstoneError, match="failed to download"),
    ):
        http.download("https://example.invalid/artifact.bin", destination, show_progress=False)

    assert destination.read_bytes() == b"existing"
    assert [path.name for path in tmp_path.iterdir()] == ["artifact.bin"]
