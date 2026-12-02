from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from hearthstone_linux.errors import SetupError
from hearthstone_linux.io import read_json_or
from hearthstone_linux.service import configure, install, launch, update_hdt, verify
from hearthstone_linux.settings import (
    APP_VERSION,
    BATTLE_NET_INSTALLER_URL,
    DEFAULT_COMPAT_TOOLS,
    DEFAULT_CONFIG_PATH,
    DEFAULT_HDT_VERSION,
    DEFAULT_PREFIX,
    DEFAULT_PROTON_VERSION,
    DEFAULT_SCALE,
    InstallConfig,
    export_settings_schema,
)


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prefix", type=Path, default=DEFAULT_PREFIX, help="Wine prefix")
    parser.add_argument(
        "--compatibility-tools",
        type=Path,
        help="GE-Proton installation directory (default: saved state)",
    )
    parser.add_argument("--proton-version", help="pinned GE-Proton tag (default: saved state)")
    parser.add_argument("--windows-user", help="Wine user directory (default: auto-detect)")
    parser.add_argument("--scale", type=float, help="UI scale factor (default: saved state)")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="declarative JSON settings file (default: %(default)s)",
    )


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hearthstone",
        description="Install, configure, and launch Hearthstone and HDT on Linux with UMU/Proton.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    install_parser = subparsers.add_parser("install", help="install or reconcile the setup")
    add_common_arguments(install_parser)
    install_parser.add_argument("--yes", action="store_true", help="assume yes for prompts")
    install_parser.add_argument("--dry-run", action="store_true", help="show planned changes")
    install_parser.add_argument("--skip-packages", action="store_true")
    install_parser.add_argument("--skip-proton", action="store_true")
    install_parser.add_argument("--skip-dotnet", action="store_true")
    install_parser.add_argument("--skip-battlenet", action="store_true")
    install_parser.add_argument("--skip-hdt", action="store_true")
    install_parser.add_argument("--skip-kde", action="store_true")
    install_parser.add_argument(
        "--reload-desktop",
        action="store_true",
        help="reload KWin and Plasma after editing KDE settings",
    )
    install_parser.add_argument("--hdt-url", help="override HDT installer URL")
    install_parser.add_argument(
        "--hdt-version",
        default=DEFAULT_HDT_VERSION,
        help="HDT release tag, or 'latest' (default: %(default)s)",
    )
    install_parser.add_argument(
        "--battlenet-url",
        default=BATTLE_NET_INSTALLER_URL,
        help="Battle.net installer URL",
    )

    configure_parser = subparsers.add_parser(
        "configure",
        help="repair settings, shortcuts, and KDE integration without reinstalling apps",
    )
    add_common_arguments(configure_parser)
    configure_parser.add_argument("--yes", action="store_true")
    configure_parser.add_argument("--dry-run", action="store_true")
    configure_parser.add_argument("--skip-kde", action="store_true")

    update_hdt_parser = subparsers.add_parser(
        "update-hdt",
        help="update Hearthstone Deck Tracker via its official Velopack installer",
    )
    add_common_arguments(update_hdt_parser)
    update_hdt_parser.add_argument("--yes", action="store_true", help="assume yes for prompts")
    update_hdt_parser.add_argument("--dry-run", action="store_true", help="show planned changes")
    update_hdt_parser.add_argument("--hdt-url", help="override HDT installer URL")
    update_hdt_parser.add_argument(
        "--hdt-version",
        default="latest",
        help="HDT release tag, or 'latest' (default: %(default)s)",
    )

    launch_parser = subparsers.add_parser("launch", help="launch apps directly through UMU/Proton")
    add_common_arguments(launch_parser)
    launch_parser.add_argument(
        "--app",
        choices=("all", "battlenet", "hearthstone", "hdt"),
        default="all",
    )

    verify_parser = subparsers.add_parser("verify", help="perform read-only installation checks")
    add_common_arguments(verify_parser)
    verify_parser.add_argument("--skip-kde", action="store_true")

    schema_parser = subparsers.add_parser("schema", help="export settings JSON schema")
    schema_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="write schema to file instead of stdout",
    )
    return parser


def config_from_args(args: argparse.Namespace) -> InstallConfig:
    prefix = args.prefix.expanduser().resolve()
    stored = read_json_or(prefix / "hearthstone-linux.json", {})
    if not isinstance(stored, dict):
        raise SetupError("hearthstone-linux.json must contain an object")

    compat_tools = (
        args.compatibility_tools or Path(stored.get("compatibility_tools", DEFAULT_COMPAT_TOOLS))
    ).expanduser().resolve()
    return InstallConfig(
        prefix=prefix,
        compatibility_tools=compat_tools,
        proton_version=args.proton_version
        or str(stored.get("proton_version", DEFAULT_PROTON_VERSION)),
        scale=args.scale if args.scale is not None else float(stored.get("scale", DEFAULT_SCALE)),
        windows_user=args.windows_user or stored.get("windows_user"),
        config_path=args.config.expanduser().resolve(),
        dry_run=bool(getattr(args, "dry_run", False)),
        yes=bool(getattr(args, "yes", False)),
        verbose=bool(args.verbose),
    )


def dispatch(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.command == "schema":
        output = json.dumps(export_settings_schema(), indent=2) + "\n"
        if args.output:
            args.output.write_text(output, encoding="utf-8")
            print(f"[hearthstone] wrote schema to {args.output}")
        else:
            sys.stdout.write(output)

        return 0

    config = config_from_args(args)
    if args.command == "install":
        return install(
            config,
            battlenet_url=args.battlenet_url,
            hdt_url=args.hdt_url,
            hdt_version=args.hdt_version,
            reload_desktop=args.reload_desktop,
            skip_battlenet=args.skip_battlenet,
            skip_dotnet=args.skip_dotnet,
            skip_hdt=args.skip_hdt,
            skip_kde=args.skip_kde,
            skip_packages=args.skip_packages,
            skip_proton=args.skip_proton,
        )

    if args.command == "configure":
        return configure(config, skip_kde=args.skip_kde)

    if args.command == "update-hdt":
        return update_hdt(config, hdt_url=args.hdt_url, hdt_version=args.hdt_version)

    if args.command == "launch":
        return launch(config, args.app)

    if args.command == "verify":
        return verify(config, kde=not args.skip_kde)

    parser.error(f"unknown command: {args.command}")
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)
    try:
        return dispatch(parser, args)
    except SetupError as e:
        print(f"hearthstone: error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
