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
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Self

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

        if self.config.dry_run:
            self.backed_up_paths.add(real_path)
            self.announce(f"would back up {path}")
            return

        if self.backup_root is None:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.backup_root = self.config.prefix / "backups" / stamp
            self.backup_root.mkdir(parents=True, exist_ok=True)

        digest = hashlib.sha256(str(real_path).encode()).hexdigest()[:10]
        target = self.backup_root / f"{path.name}.{digest}"
        if not target.exists() and not target.is_symlink():
            staging = self.backup_root / f".{target.name}.{uuid.uuid4().hex}.tmp"
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.copytree(path, staging, symlinks=True)
                elif path.is_symlink():
                    staging.symlink_to(path.readlink())
                else:
                    shutil.copy2(path, staging)

                staging.replace(target)
            except BaseException:
                if staging.is_dir() and not staging.is_symlink():
                    shutil.rmtree(staging, ignore_errors=True)
                else:
                    staging.unlink(missing_ok=True)

                raise

        self.backed_up_paths.add(real_path)

    def run(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str] | None:
        printable = " ".join(repr(part) if " " in part else part for part in command)
        label = "would run: " if self.config.dry_run else "run: "
        self.announce(label + printable)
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
        try:
            temporary.write_text(text, encoding="utf-8")
            if original_mode is not None:
                try:
                    temporary.chmod(original_mode)
                except OSError:
                    pass

            temporary.replace(path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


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


DOWNLOAD_TIMEOUT_S = 180.0


class HttpClient:
    """Pooled HTTP session for GitHub release metadata and file downloads."""

    def __init__(
        self,
        *,
        timeout_s: float = 30.0,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        self._client = httpx2.Client(
            headers={"User-Agent": f"hearthstone-linux/{APP_VERSION}"},
            follow_redirects=True,
            timeout=timeout_s,
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def download(self, url: str, destination: Path, *, show_progress: bool | None = None) -> None:
        try:
            self._stream_download(url, destination, show_progress=show_progress)
        except (httpx2.HTTPError, OSError) as e:
            raise HearthstoneError(f"failed to download {url}: {e}") from e

    def fetch_github_release(self, repository: str, tag: str | None = None) -> GithubRelease:
        suffix = "latest" if tag is None else f"tags/{tag}"
        url = f"https://api.github.com/repos/{repository}/releases/{suffix}"
        payload = self.fetch_json(url)
        try:
            return GithubRelease.model_validate(payload)
        except ValidationError:
            pass

        raise HearthstoneError(f"unexpected release metadata from {url}")

    def fetch_json(self, url: str) -> object:
        try:
            response = self._client.get(url, headers={"Accept": "application/vnd.github+json"})
            response.raise_for_status()
            return response.json()
        except (httpx2.HTTPError, ValueError) as e:
            raise HearthstoneError(f"failed to fetch {url}: {e}") from e

    def _stream_download(self, url: str, destination: Path, *, show_progress: bool | None) -> None:
        with self._client.stream("GET", url, timeout=DOWNLOAD_TIMEOUT_S) as response:
            response.raise_for_status()
            raw_length = response.headers.get("content-length")
            total = int(raw_length) if raw_length and raw_length.isdigit() else None
            disable_progress = (
                not sys.stderr.isatty() if show_progress is None else not show_progress
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
            try:
                with (
                    temporary.open("wb") as output,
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

                temporary.replace(destination)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise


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


def _ini_section_ranges(lines: list[str], header: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        if lines[index].rstrip("\r\n") != header:
            index += 1
            continue

        start = index
        end = next(
            (
                pos
                for pos in range(start + 1, len(lines))
                if lines[pos].startswith("[") and lines[pos].rstrip("\r\n").endswith("]")
            ),
            len(lines),
        )
        ranges.append((start, end))
        index = end

    return ranges


def _collect_section_key_positions(
    lines: list[str], section_ranges: list[tuple[int, int]], keys: set[str]
) -> dict[str, list[int]]:
    positions: dict[str, list[int]] = {}
    for start, end in section_ranges:
        for pos in range(start + 1, end):
            raw = lines[pos].rstrip("\r\n")
            if "=" not in raw:
                continue

            key = raw.split("=", 1)[0].strip()
            if key in keys:
                positions.setdefault(key, []).append(pos)

    return positions


def replace_ini_section_values(text: str, section: str, values: dict[str, str]) -> str:
    lines = text.splitlines(keepends=True)
    header = f"[{section}]"
    section_ranges = _ini_section_ranges(lines, header)
    if not section_ranges:
        prefix = text
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"

        if prefix and not prefix.endswith("\n\n"):
            prefix += "\n"

        body = "".join(f"{key}={value}\n" for key, value in values.items())
        return f"{prefix}{header}\n{body}"

    remaining = dict(values)
    removed_indices: set[int] = set()
    for key, positions in _collect_section_key_positions(
        lines, section_ranges, set(values)
    ).items():
        last_pos = positions[-1]
        newline = "\r\n" if lines[last_pos].endswith("\r\n") else "\n"
        lines[last_pos] = f"{key}={remaining.pop(key)}{newline}"
        removed_indices.update(positions[:-1])

    last_start, last_end = section_ranges[-1]
    insertion = last_end
    while insertion > last_start + 1 and (
        (insertion - 1) in removed_indices or not lines[insertion - 1].strip()
    ):
        insertion -= 1

    if remaining:
        newline = "\r\n" if "\r\n" in text else "\n"
        if not lines[insertion - 1].endswith("\n"):
            lines[insertion - 1] += newline

        lines[insertion:insertion] = [f"{key}={value}{newline}" for key, value in remaining.items()]
        removed_indices = {
            pos + len(remaining) if pos >= insertion else pos for pos in removed_indices
        }

    if removed_indices:
        lines = [line for pos, line in enumerate(lines) if pos not in removed_indices]

    return "".join(lines)


class IniFile:
    """Case-preserving INI document edited in memory and written back atomically."""

    def __init__(self, path: Path, text: str) -> None:
        self.path = path
        self._text = text

    @classmethod
    def load(cls, path: Path) -> IniFile:
        return cls(path, path.read_text(encoding="utf-8") if path.exists() else "")

    def save(self, context: OperationContext) -> None:
        context.write_text(self.path, self._text)

    def section(self, name: str) -> dict[str, str]:
        parser = CasePreservingConfigParser(interpolation=None, strict=False)
        try:
            parser.read_string(self._text, source=str(self.path))
        except configparser.Error as e:
            raise HearthstoneError(f"cannot parse INI file {self.path}: {e}") from e

        return dict(parser[name]) if parser.has_section(name) else {}

    def update_section(self, name: str, values: dict[str, str]) -> None:
        self._text = replace_ini_section_values(self._text, name, values)
