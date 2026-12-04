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
    with io.create_http_client(transport=transport) as client:
        with pytest.raises(HearthstoneError, match="failed to fetch"):
            io.fetch_json("https://example.invalid/missing", client=client)

        with pytest.raises(HearthstoneError, match="unexpected release metadata"):
            io.fetch_github_release("owner/repo", client=client)

        with pytest.raises(HearthstoneError, match="failed to download"):
            io.download("https://example.invalid/missing.bin", tmp_path / "out.bin", client=client)


def test_release_with_malformed_assets_is_rejected() -> None:
    transport = httpx2.MockTransport(
        lambda _request: httpx2.Response(200, json={"assets": ["not-an-asset"]})
    )
    with (
        io.create_http_client(transport=transport) as client,
        pytest.raises(HearthstoneError, match="unexpected release metadata"),
    ):
        io.fetch_github_release("owner/repo", "v1", client=client)


def test_run_reports_failed_and_missing_commands(install_config: settings.InstallConfig) -> None:
    ctx = io.OperationContext(install_config)
    with pytest.raises(ExternalCommandError, match="exited with status 1") as failed:
        ctx.run(["false"])

    assert failed.value.returncode == 1

    with pytest.raises(ExternalCommandError, match="command not found") as missing:
        ctx.run(["hearthstone-linux-test-missing-binary"])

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
