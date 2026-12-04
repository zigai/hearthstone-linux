from __future__ import annotations

import configparser
import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

import httpx2
from pydantic import BaseModel, ValidationError
from tqdm import tqdm

from hearthstone.errors import ExternalCommandError, HearthstoneError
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
            target.symlink_to(path.readlink())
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

        try:
            return subprocess.run(command, env=env, check=check, text=True)
        except FileNotFoundError:
            raise ExternalCommandError(command, None) from None
        except subprocess.CalledProcessError as e:
            raise ExternalCommandError(command, e.returncode) from None

    def write_json(self, path: Path, value: object) -> None:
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


def load_json_object(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise HearthstoneError(f"cannot parse JSON {path}: {e}") from e

    if not isinstance(value, dict):
        raise HearthstoneError(f"expected a JSON object in {path}")

    return value


class GithubAsset(BaseModel):
    name: str
    browser_download_url: str


class GithubRelease(BaseModel):
    assets: list[GithubAsset]

    def require_asset_url(self, predicate: Callable[[str], bool], description: str) -> str:
        for asset in self.assets:
            if predicate(asset.name):
                return asset.browser_download_url

        raise HearthstoneError(f"release does not contain {description}")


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


def borrow_http_client(
    client: httpx2.Client | None, *, timeout: float
) -> AbstractContextManager[httpx2.Client]:
    """Use the caller's client without closing it, or own a new one for the block."""
    if client is not None:
        return nullcontext(client)

    return create_http_client(timeout=timeout)


def fetch_json(url: str, *, client: httpx2.Client | None = None) -> object:
    try:
        with borrow_http_client(client, timeout=30.0) as active:
            response = active.get(url, headers={"Accept": "application/vnd.github+json"})
            response.raise_for_status()
            return response.json()
    except (httpx2.HTTPError, ValueError) as e:
        raise HearthstoneError(f"failed to fetch {url}: {e}") from e


def fetch_github_release(
    repository: str,
    tag: str | None = None,
    *,
    client: httpx2.Client | None = None,
) -> GithubRelease:
    suffix = "latest" if tag is None else f"tags/{tag}"
    url = f"https://api.github.com/repos/{repository}/releases/{suffix}"
    payload = fetch_json(url, client=client)
    try:
        return GithubRelease.model_validate(payload)
    except ValidationError:
        pass

    raise HearthstoneError(f"unexpected release metadata from {url}")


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
        with borrow_http_client(client, timeout=180.0) as active:
            _stream_download(active, url, destination, show_progress=show_progress)
    except (httpx2.HTTPError, OSError) as e:
        raise HearthstoneError(f"failed to download {url}: {e}") from e


def sha512(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha512").hexdigest()


def safe_extract_tar(archive: Path, destination: Path) -> None:
    with tarfile.open(archive, "r:gz") as bundle:
        try:
            bundle.extractall(destination, filter="data")
        except tarfile.FilterError as e:
            raise HearthstoneError(f"unsafe entry in tar archive {archive.name}: {e}") from e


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
        raise HearthstoneError(f"cannot parse INI file {path}: {e}") from e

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
