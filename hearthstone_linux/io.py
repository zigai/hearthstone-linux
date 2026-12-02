from __future__ import annotations

import configparser
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import time
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hearthstone_linux.errors import SetupError
from hearthstone_linux.settings import InstallConfig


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


def download_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "hearthstone-linux/1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            value = json.load(response)
    except (OSError, json.JSONDecodeError) as e:
        raise SetupError(f"failed to fetch {url}: {e}") from e

    if not isinstance(value, dict):
        raise SetupError(f"unexpected response from {url}")

    return value


def github_release(repository: str, tag: str | None = None) -> dict[str, Any]:
    suffix = "latest" if tag is None else f"tags/{tag}"
    return download_json(f"https://api.github.com/repos/{repository}/releases/{suffix}")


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


def download(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "hearthstone-linux/1"})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("wb") as output:
                shutil.copyfileobj(response, output, length=1024 * 1024)
    except OSError as e:
        raise SetupError(f"failed to download {url}: {e}") from e


def sha512(path: Path) -> str:
    digest = hashlib.sha512()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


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
