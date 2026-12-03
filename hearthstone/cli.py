from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Literal

from interfacy import ExecutableFlag, Interfacy

from hearthstone import overlay_helper, service
from hearthstone.errors import SetupError
from hearthstone.settings import (
    APP_VERSION,
    BATTLE_NET_INSTALLER_URL,
    DEFAULT_CONFIG_PATH,
    InstallConfig,
    export_config_schema,
    load_config,
)

type LaunchApp = Literal["all", "battlenet", "hearthstone", "hdt"]


def build_install_config(
    *,
    prefix: Path | None = None,
    compatibility_tools: Path | None = None,
    proton_version: str | None = None,
    hdt_version: str | None = None,
    windows_user: str | None = None,
    scale: float | None = None,
    verbose: bool = False,
    config: Path = DEFAULT_CONFIG_PATH,
    dry_run: bool = False,
    yes: bool = False,
) -> InstallConfig:
    config_path = config.expanduser().resolve()
    app_config = load_config(config_path)
    runtime = app_config.runtime
    return InstallConfig(
        prefix=(prefix or runtime.prefix).expanduser().resolve(),
        compatibility_tools=(compatibility_tools or runtime.compatibility_tools)
        .expanduser()
        .resolve(),
        proton_version=proton_version or runtime.proton_version,
        hdt_version=hdt_version or runtime.hdt_version,
        scale=scale if scale is not None else runtime.scale,
        windows_user=windows_user or runtime.windows_user,
        config_path=config_path,
        dry_run=dry_run,
        yes=yes,
        verbose=verbose,
    )


class HearthstoneCLI:
    """Install, configure, and launch Hearthstone and HDT on Linux with UMU/Proton."""

    def __init__(
        self,
        *,
        prefix: Path | None = None,
        compatibility_tools: Path | None = None,
        proton_version: str | None = None,
        windows_user: str | None = None,
        scale: float | None = None,
        verbose: bool = False,
        config: Path = DEFAULT_CONFIG_PATH,
    ) -> None:
        """Configure shared paths and runtime overrides (defaults come from config.toml).

        Args:
            prefix: Override Wine prefix path.
            compatibility_tools: Override GE-Proton directory.
            proton_version: Override GE-Proton release tag.
            windows_user: Override Wine user directory.
            scale: Override UI scale factor.
            verbose: Enable verbose output.
            config: Declarative TOML config file.
        """
        self._prefix = prefix
        self._compatibility_tools = compatibility_tools
        self._proton_version = proton_version
        self._windows_user = windows_user
        self._scale = scale
        self._verbose = verbose
        self._config = config

    def install(
        self,
        *,
        yes: bool = False,
        dry_run: bool = False,
        skip_packages: bool = False,
        skip_proton: bool = False,
        skip_dotnet: bool = False,
        skip_battlenet: bool = False,
        skip_hdt: bool = False,
        skip_kde: bool = False,
        reload_desktop: bool = False,
        hdt_url: str | None = None,
        hdt_version: str | None = None,
        battlenet_url: str = BATTLE_NET_INSTALLER_URL,
    ) -> None:
        """Install or reconcile the Hearthstone, Battle.net, and HDT setup.

        Args:
            yes: Assume yes for prompts.
            dry_run: Show planned changes without modifying files.
            skip_packages: Skip system package and UMU installation.
            skip_proton: Skip GE-Proton installation.
            skip_dotnet: Skip native .NET Framework 4.8 installation.
            skip_battlenet: Skip Battle.net installation.
            skip_hdt: Skip Hearthstone Deck Tracker installation.
            skip_kde: Skip KDE Plasma rules and KWin overlay script setup.
            reload_desktop: Reload KWin and Plasma after editing KDE settings.
            hdt_url: Override HDT installer URL.
            hdt_version: Override HDT release tag or 'latest'.
            battlenet_url: Battle.net installer URL.
        """
        install_config = self._build_config(
            dry_run=dry_run,
            yes=yes,
            hdt_version=hdt_version,
        )
        service.install(
            install_config,
            battlenet_url=battlenet_url,
            hdt_url=hdt_url,
            hdt_version=install_config.hdt_version,
            reload_desktop=reload_desktop,
            skip_battlenet=skip_battlenet,
            skip_dotnet=skip_dotnet,
            skip_hdt=skip_hdt,
            skip_kde=skip_kde,
            skip_packages=skip_packages,
            skip_proton=skip_proton,
        )

    def configure(
        self,
        *,
        yes: bool = False,
        dry_run: bool = False,
        skip_kde: bool = False,
    ) -> None:
        """Repair settings, shortcuts, and desktop integration without reinstalling apps.

        Args:
            yes: Assume yes for prompts.
            dry_run: Show planned changes without modifying files.
            skip_kde: Skip KDE Plasma rules and KWin overlay script setup.
        """
        service.configure(
            self._build_config(dry_run=dry_run, yes=yes),
            skip_kde=skip_kde,
        )

    def update_hdt(
        self,
        *,
        yes: bool = False,
        dry_run: bool = False,
        hdt_url: str | None = None,
        hdt_version: str | None = None,
    ) -> None:
        """Update Hearthstone Deck Tracker via its official Velopack installer.

        Args:
            yes: Assume yes for prompts.
            dry_run: Show planned changes without modifying files.
            hdt_url: Override HDT installer URL.
            hdt_version: Override HDT release tag or 'latest'.
        """
        install_config = self._build_config(
            dry_run=dry_run,
            yes=yes,
            hdt_version=hdt_version,
        )
        service.update_hdt(
            install_config,
            hdt_url=hdt_url,
            hdt_version=install_config.hdt_version,
        )

    def launch(self, *, app: LaunchApp = "all") -> None:
        """Launch apps directly through UMU/Proton.

        Args:
            app: Target application to launch.
        """
        service.launch(self._build_config(), app)

    def verify(self, *, skip_kde: bool = False) -> None:
        """Perform read-only installation checks.

        Args:
            skip_kde: Skip KWin overlay script check.
        """
        code = service.verify(self._build_config(), skip_kde=skip_kde)
        if code != 0:
            raise SystemExit(code)

    def schema(self, *, output: Path | None = None) -> None:
        """Export the declarative config JSON schema.

        Args:
            output: Write schema to this file instead of stdout.
        """
        rendered = json.dumps(export_config_schema(), indent=2) + "\n"
        if output is not None:
            output.write_text(rendered, encoding="utf-8")
            print(f"[hearthstone] wrote schema to {output}")
        else:
            sys.stdout.write(rendered)

    def overlay_helper(self, *, idle_timeout: float = 30.0) -> None:
        """Run the D-Bus X11 input-shape helper for unmanaged HDT overlays.

        Args:
            idle_timeout: Exit after this many idle seconds when no overlay window is present (0 disables).
        """
        overlay_helper.serve_overlay_helper(idle_timeout=idle_timeout)

    def _build_config(
        self,
        *,
        dry_run: bool = False,
        yes: bool = False,
        hdt_version: str | None = None,
    ) -> InstallConfig:
        return build_install_config(
            prefix=self._prefix,
            compatibility_tools=self._compatibility_tools,
            proton_version=self._proton_version,
            hdt_version=hdt_version,
            windows_user=self._windows_user,
            scale=self._scale,
            verbose=self._verbose,
            config=self._config,
            dry_run=dry_run,
            yes=yes,
        )


def make_cli(*, sys_exit_enabled: bool = True) -> Interfacy:
    return Interfacy(
        program_name="hearthstone",
        description="Install, configure, and launch Hearthstone and HDT on Linux with UMU/Proton.",
        sys_exit_enabled=sys_exit_enabled,
        executable_flags=[
            ExecutableFlag(
                flags=("--version", "-V"),
                handler=lambda: f"hearthstone {APP_VERSION}",
                help="Show version and exit.",
            ),
        ],
    )


def main(argv: list[str] | None = None) -> None:
    try:
        make_cli().run(HearthstoneCLI, args=argv)
    except SetupError as e:
        print(f"hearthstone: error: {e}", file=sys.stderr)
        raise SystemExit(2) from e


if __name__ == "__main__":
    main()
