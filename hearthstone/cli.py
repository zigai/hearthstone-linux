from __future__ import annotations

import sys
from pathlib import Path
from typing import Literal

from interfacy import ExecutableFlag, Interfacy, Param, params

from hearthstone import logs, overlay_helper
from hearthstone.service import HearthstoneService
from hearthstone.settings import (
    APP_VERSION,
    BATTLE_NET_INSTALLER_URL,
    DEFAULT_CONFIG_PATH,
    LaunchApp,
    load_config,
    merge_runtime_overrides,
    resolve_install_config,
)


def build_service(
    *,
    config: Path = DEFAULT_CONFIG_PATH,
    overrides: dict[str, object],
    dry_run: bool = False,
    verbose: bool = False,
    yes: bool = False,
) -> HearthstoneService:
    """Load config.toml once, apply CLI overrides through validation, and resolve install paths."""
    config_path = config.expanduser().resolve()
    app_config = load_config(config_path)
    runtime = merge_runtime_overrides(app_config.runtime, overrides)
    install_config = resolve_install_config(
        runtime,
        config_path=config_path,
        dry_run=dry_run,
        verbose=verbose,
        yes=yes,
    )
    return HearthstoneService(install_config, app_config.model_copy(update={"runtime": runtime}))


class HearthstoneCli:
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
        self._build_service(dry_run=dry_run, yes=yes, hdt_version=hdt_version).install(
            battlenet_url=battlenet_url,
            hdt_url=hdt_url,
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
        self._build_service(dry_run=dry_run, yes=yes).configure(skip_kde=skip_kde)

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
        self._build_service(dry_run=dry_run, yes=yes, hdt_version=hdt_version).update_hdt(
            hdt_url=hdt_url
        )

    def launch(self, *, app: LaunchApp = "all") -> None:
        """Launch apps directly through UMU/Proton.

        Args:
            app: Target application to launch.
        """
        self._build_service().launch(app)

    def verify(self, *, skip_kde: bool = False) -> None:
        """Perform read-only installation checks.

        Args:
            skip_kde: Skip KWin overlay script check.
        """
        if not self._build_service().verify(skip_kde=skip_kde):
            raise SystemExit(1)

    @params(
        action=Param(kind="positional", metavar="[path|clear]"),
        watch=Param(short="-w"),
        lines=Param(short="-n", metavar="count", default_text="50"),
        show_all=Param(long="--all", short="-a"),
        level=Param(short="-l"),
        components=Param(short="-c", metavar="name"),
        exclude_components=Param(short=False, metavar="name"),
        since=Param(short="-s", metavar="time"),
        until=Param(short=False, metavar="time"),
        grep=Param(short="-g", metavar="regex"),
        ignore_case=Param(long="--ignore-case", short="-i"),
        yes=Param(short="-y"),
        json_output=Param(long="--json", short=False),
        pretty=Param(short=False),
        relative=Param(short=False),
    )
    def logs(
        self,
        action: Literal["path", "clear"] | None = None,
        *,
        watch: bool = False,
        lines: int | None = None,
        show_all: bool = False,
        level: Literal["trace", "debug", "info", "warn", "warning", "error"] | None = None,
        components: list[str] | None = None,
        exclude_components: list[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        grep: str | None = None,
        ignore_case: bool = False,
        invert_match: bool = False,
        relative: bool = False,
        utc: bool = False,
        no_wrap: bool = False,
        json_output: bool = False,
        pretty: bool = False,
        yes: bool = False,
    ) -> None:
        """View, watch, locate (path), or clear (clear) the launch logs in <prefix>/logs.

        Args:
            action: Print log file paths (path) or truncate logs and rotated backups (clear).
            watch: Continue displaying new log records.
            lines: Most recent lines to display (0 for none, max 100000).
            show_all: Display all retained log lines without limit.
            level: Minimum log level.
            components: Include only these components (battlenet, hearthstone, hdt, all); space- or comma-separated.
            exclude_components: Exclude these components; space- or comma-separated.
            since: Records at or after a duration (15m, 2h, 1d, 1w2d3h), today, yesterday, or timestamp.
            until: Records at or before a duration, today, yesterday, or timestamp.
            grep: Match records against a regular expression.
            ignore_case: Ignore case when matching --grep.
            invert_match: Select records that do not match --grep.
            relative: Show relative timestamps.
            utc: Use UTC instead of local time.
            no_wrap: Do not wrap long lines to terminal width.
            json_output: Emit JSON Lines records (path and clear: one JSON object).
            pretty: Pretty-print --json output.
            yes: Skip the confirmation prompt for clear.
        """
        component_filter = ",".join(components) if components else None
        exclude_filter = ",".join(exclude_components) if exclude_components else None
        if action is None:
            options = logs.parse_view_options(
                watch=watch,
                lines=lines,
                show_all=show_all,
                level=level,
                component=component_filter,
                exclude_component=exclude_filter,
                since=since,
                until=until,
                grep=grep,
                ignore_case=ignore_case,
                invert_match=invert_match,
                relative=relative,
                utc=utc,
                no_wrap=no_wrap,
                json_output=json_output,
                pretty=pretty,
            )
            logs.reject_flags("logs", {"--yes": yes})
            store = logs.LogStore(self._build_service().config.log_dir)
            try:
                store.view(options, sys.stdout)
            except BrokenPipeError:
                logs.discard_stdout()
            return

        logs.validate_json_flags(json_output=json_output, pretty=pretty)
        shared = {
            "--watch": watch,
            "--lines": lines is not None,
            "--all": show_all,
            "--level": level is not None,
            "--exclude-components": bool(exclude_components),
            "--since": since is not None,
            "--until": until is not None,
            "--grep": grep is not None,
            "--ignore-case": ignore_case,
            "--invert-match": invert_match,
            "--relative": relative,
            "--utc": utc,
            "--no-wrap": no_wrap,
        }
        if action == "path":
            logs.reject_flags(
                "logs path", {**shared, "--components": bool(components), "--yes": yes}
            )
            store = logs.LogStore(self._build_service().config.log_dir)
            logs.print_log_paths(store, sys.stdout, json_output=json_output, pretty=pretty)
            return

        logs.reject_flags("logs clear", shared)
        selected = logs.parse_components(component_filter) or logs.LOG_COMPONENTS
        store = logs.LogStore(self._build_service().config.log_dir)
        if not logs.confirm_clear(
            selected,
            yes=yes,
            json_output=json_output,
            stdin=sys.stdin,
            stderr=sys.stderr,
        ):
            return

        store.clear(selected)
        logs.report_cleared(store, selected, sys.stdout, json_output=json_output, pretty=pretty)

    def overlay_helper(self, *, idle_timeout_s: float = 30.0) -> None:
        """Run the D-Bus X11 input-shape helper for unmanaged HDT overlays.

        Args:
            idle_timeout_s: Exit after this many idle seconds when no overlay window is present (0 disables).
        """
        overlay_helper.serve_overlay_helper(idle_timeout_s=idle_timeout_s)

    def _build_service(
        self,
        *,
        dry_run: bool = False,
        yes: bool = False,
        hdt_version: str | None = None,
    ) -> HearthstoneService:
        return build_service(
            config=self._config,
            overrides={
                "prefix": self._prefix,
                "compatibility_tools": self._compatibility_tools,
                "proton_version": self._proton_version,
                "hdt_version": hdt_version,
                "windows_user": self._windows_user,
                "scale": self._scale,
            },
            dry_run=dry_run,
            verbose=self._verbose,
            yes=yes,
        )


def build_cli(*, sys_exit_enabled: bool = True) -> Interfacy:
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
    build_cli().run(HearthstoneCli, args=argv)


if __name__ == "__main__":
    main()
