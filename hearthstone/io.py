from __future__ import annotations

import configparser
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
from tqdm import tqdm

from hearthstone.errors import SetupError
from hearthstone.settings import APP_VERSION, InstallConfig


@dataclass
class OperationContext:
    config: InstallConfig
    backed_up_paths: set[Path] = field(default_factory=set)
    backup_root: Path | None = None

    def announce(self, message: str) -> None:
        print(f"[hearthstone] {message}")

    def backup(self, path: Path) -> None:
        if not path.exists() and not path.is_symlink():
            return

        real_path = path.resolve()
        if real_path in self.backed_up_paths:
            return

        self.backed_up_paths.add(real_path)
        if self.config.dry_run:
            self.announce(f"would back up {path}")
            return

        if self.backup_root is None:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.backup_root = self.config.prefix / "backups" / stamp
            self.backup_root.mkdir(parents=True, exist_ok=True)

        digest = hashlib.sha256(str(real_path).encode()).hexdigest()[:10]
        target = self.backup_root / f"{path.name}.{digest}"
        if target.exists():
            return

        if path.is_dir() and not path.is_symlink():
            shutil.copytree(path, target, symlinks=True)
        elif path.is_symlink():
            target.symlink_to(os.readlink(path))
        else:
            shutil.copy2(path, target)

    def run(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str] | None:
        printable = " ".join(repr(part) if " " in part else part for part in command)
        prefix = "would run: " if self.config.dry_run else "run: "
        self.announce(prefix + printable)
        if self.config.dry_run:
            return None

        return subprocess.run(command, env=env, check=check, text=True)

    def write_json(self, path: Path, value: Any) -> None:
        self.write_text(path, json.dumps(value, indent=2) + "\n")

    def write_text(self, path: Path, text: str, *, backup: bool = True) -> None:
        if path.is_symlink():
            path = path.resolve()

        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            return

        original_mode = None
        if path.exists():
            try:
                original_mode = path.stat().st_mode & 0o7777
            except OSError:
                pass

        if backup:
            self.backup(path)

        verb = "would write" if self.config.dry_run else "write"
        self.announce(f"{verb}: {path}")
        if self.config.dry_run:
            return

        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        temporary.write_text(text, encoding="utf-8")
        if original_mode is not None:
            try:
                temporary.chmod(original_mode)
            except OSError:
                pass

        temporary.replace(path)


def read_json_or(path: Path, default: Any) -> Any:
    if not path.exists():
        return default

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise SetupError(f"cannot parse JSON {path}: {e}") from e


def create_http_client(
    *,
    timeout: float = 30.0,
    transport: httpx2.BaseTransport | None = None,
) -> httpx2.Client:
    return httpx2.Client(
        headers={"User-Agent": f"hearthstone-linux/{APP_VERSION}"},
        follow_redirects=True,
        timeout=timeout,
        transport=transport,
    )


def download_json(url: str, *, client: httpx2.Client | None = None) -> dict[str, Any]:
    headers = {"Accept": "application/vnd.github+json"}
    try:
        if client is not None:
            response = client.get(url, headers=headers)
            response.raise_for_status()
            value = response.json()
        else:
            with create_http_client(timeout=30.0) as owned_client:
                response = owned_client.get(url, headers=headers)
                response.raise_for_status()
                value = response.json()
    except (httpx2.HTTPError, ValueError) as e:
        raise SetupError(f"failed to fetch {url}: {e}") from e

    if not isinstance(value, dict):
        raise SetupError(f"unexpected response from {url}")

    return value


def github_release(
    repository: str,
    tag: str | None = None,
    *,
    client: httpx2.Client | None = None,
) -> dict[str, Any]:
    suffix = "latest" if tag is None else f"tags/{tag}"
    return download_json(
        f"https://api.github.com/repos/{repository}/releases/{suffix}",
        client=client,
    )


def release_asset(
    release: dict[str, Any],
    predicate: Callable[[str], bool],
    description: str,
) -> str:
    for asset in release.get("assets", []):
        name = str(asset.get("name", ""))
        if predicate(name):
            url = asset.get("browser_download_url")
            if isinstance(url, str):
                return url

    raise SetupError(f"release does not contain {description}")


def _stream_download(
    client: httpx2.Client,
    url: str,
    destination: Path,
    *,
    show_progress: bool | None,
) -> None:
    with client.stream("GET", url) as response:
        response.raise_for_status()
        raw_length = response.headers.get("content-length")
        total = int(raw_length) if raw_length and raw_length.isdigit() else None
        disable_progress = not sys.stderr.isatty() if show_progress is None else not show_progress
        destination.parent.mkdir(parents=True, exist_ok=True)
        with (
            destination.open("wb") as output,
            tqdm(
                total=total,
                unit="B",
                unit_scale=True,
                unit_divisor=1024,
                desc=destination.name,
                disable=disable_progress,
            ) as progress,
        ):
            for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                output.write(chunk)
                progress.update(len(chunk))


def download(
    url: str,
    destination: Path,
    *,
    client: httpx2.Client | None = None,
    show_progress: bool | None = None,
) -> None:
    try:
        if client is not None:
            _stream_download(client, url, destination, show_progress=show_progress)
        else:
            with create_http_client(timeout=180.0) as owned_client:
                _stream_download(owned_client, url, destination, show_progress=show_progress)
    except (httpx2.HTTPError, OSError) as e:
        raise SetupError(f"failed to download {url}: {e}") from e


def sha512(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha512").hexdigest()


def safe_extract_tar(archive: Path, destination: Path) -> None:
    destination_resolved = destination.resolve()
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle.getmembers():
            target = (destination / member.name).resolve()
            if not target.is_relative_to(destination_resolved):
                raise SetupError(f"unsafe path in tar archive: {member.name}")

            if member.issym() or member.islnk():
                link_target = (target.parent / member.linkname).resolve()
                if not link_target.is_relative_to(destination_resolved):
                    raise SetupError(f"unsafe link in tar archive: {member.name}")

        bundle.extractall(destination, filter="data")


class CasePreservingConfigParser(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def read_ini_section(path: Path, section: str) -> dict[str, str]:
    if not path.exists():
        return {}

    parser = CasePreservingConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
    except configparser.Error as e:
        raise SetupError(f"cannot parse INI file {path}: {e}") from e

    return dict(parser[section]) if parser.has_section(section) else {}


def replace_ini_section_values(text: str, section: str, values: dict[str, str]) -> str:
    lines = text.splitlines(keepends=True)
    header = f"[{section}]"
    start = next(
        (index for index, line in enumerate(lines) if line.rstrip("\r\n") == header),
        None,
    )
    if start is None:
        prefix = text
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"

        if prefix and not prefix.endswith("\n\n"):
            prefix += "\n"

        body = "".join(f"{key}={value}\n" for key, value in values.items())
        return f"{prefix}{header}\n{body}"

    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index].startswith("[") and lines[index].rstrip("\r\n").endswith("]")
        ),
        len(lines),
    )
    remaining = dict(values)
    for index in range(start + 1, end):
        raw = lines[index].rstrip("\r\n")
        if "=" not in raw:
            continue

        key = raw.split("=", 1)[0]
        if key in remaining:
            newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
            lines[index] = f"{key}={remaining.pop(key)}{newline}"

    insertion = end
    while insertion > start + 1 and not lines[insertion - 1].strip():
        insertion -= 1

    additions = [f"{key}={value}\n" for key, value in remaining.items()]
    lines[insertion:insertion] = additions
    return "".join(lines)


def update_ini_section(
    ctx: OperationContext, path: Path, section: str, values: dict[str, str]
) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    ctx.write_text(path, replace_ini_section_values(text, section, values))


def remove_ini_section(ctx: OperationContext, path: Path, section: str) -> None:
    if not path.exists():
        return

    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    header = f"[{section}]"
    start = next(
        (index for index, line in enumerate(lines) if line.rstrip("\r\n") == header),
        None,
    )
    if start is None:
        return

    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index].startswith("[") and lines[index].rstrip("\r\n").endswith("]")
        ),
        len(lines),
    )
    del lines[start:end]
    ctx.write_text(path, "".join(lines))
