"""Rich-powered CLI for smoke-testing the library (the bot uses the Python API)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import rich_click as click

# Lazily populated in main(); declared at module level so tests can monkeypatch them.
configure: Any = None
fetch_media: Any = None
shutdown: Any = None

click.rich_click.SHOW_ARGUMENTS = True
click.rich_click.MAX_WIDTH = 100

HELP_CONFIG = click.RichHelpConfiguration(
    show_arguments=True,
    group_arguments_options=True,
    style_option="bold cyan",
    style_argument="bold green",
    style_command="bold magenta",
    style_metavar="bold yellow",
    style_usage="bold yellow",
    style_helptext_first_line="",
    style_helptext="dim",
    style_options_panel_border="dim",
)

def _render(result: Any) -> None:
    from rich.console import Console
    from rich.filesize import decimal
    from rich.panel import Panel
    from rich.table import Table

    console = Console()
    console.print(
        Panel.fit(
            f"[bold]{result.platform.value}[/]  via  [cyan]{result.via}[/]",
            title="[bold]sosmed result[/]",
            border_style="green",
        )
    )
    for warning in result.warnings:
        console.print(f"[yellow]warning:[/] {warning}")

    if result.urls and not result.items:
        table = Table(title="Media URLs", show_lines=False)
        table.add_column("#", style="dim", width=3)
        table.add_column("URL", overflow="fold")
        for index, url in enumerate(result.urls, 1):
            table.add_row(str(index), url)
        console.print(table)
        return

    if not result.items:
        if result.caption:
            console.print(Panel(result.caption, title="[bold]text[/]", border_style="blue"))
            return
        console.print("[yellow]no media found[/]")
        return

    table = Table(title="Downloaded media", show_lines=False)
    table.add_column("Kind", style="cyan")
    table.add_column("File", overflow="fold")
    table.add_column("Size", justify="right", style="magenta")
    for item in result.items:
        table.add_row(item.kind.value, str(item.path), decimal(item.size))
    console.print(table)


@click.command("sosmed", cls=click.RichCommand)
@click.argument("url", required=False)
@click.option("-o", "--out", type=click.Path(path_type=Path), help="Output directory.")
@click.option("--list", "dry_run", is_flag=True, help="Print media URLs without downloading.")
@click.option("--third-party", is_flag=True, help="Allow third-party fallback resolvers.")
@click.option("--quiet/--verbose", default=False, help="Log at INFO instead of DEBUG.")
@click.option("--lock-cookies", is_flag=True, help="Encrypt cookies/ into a password-protected vault.")
@click.option("--unlock-cookies", is_flag=True, help="Decrypt a cookie vault into cookies/.")
@click.option(
    "--vault",
    type=click.Path(path_type=Path),
    default=Path("cookies.enc"),
    show_default=True,
    help="Encrypted cookie vault path.",
)
@click.rich_config(help_config=HELP_CONFIG)
def main(
    url: str | None,
    out: Path | None,
    dry_run: bool,
    third_party: bool,
    quiet: bool,
    lock_cookies_flag: bool = False,
    unlock_cookies_flag: bool = False,
    vault: Path = Path("cookies.enc"),
    **extra: object,
) -> None:
    """Download media from Facebook, YouTube, TikTok, Instagram, Reddit and X."""
    from .env import load_env
    from .media.config import Settings

    load_env()
    settings = Settings.from_env()
    if lock_cookies_flag or extra.get("lock_cookies"):
        from rich.console import Console

        from .media.cookie_vault import lock_cookies

        password = click.prompt("Vault password", hide_input=True, confirmation_prompt=True)
        try:
            count = lock_cookies(settings.cookie_dir, vault, password)
        except (OSError, ValueError) as exc:
            Console(stderr=True).print(f"[bold red]lock failed:[/] {exc}")
            raise SystemExit(1) from exc
        Console().print(f"[green]Encrypted {count} cookie file(s) -> {vault}[/]")
        return

    if unlock_cookies_flag or extra.get("unlock_cookies"):
        from rich.console import Console

        from .media.cookie_vault import unlock_cookies

        password = click.prompt("Vault password", hide_input=True)
        try:
            count = unlock_cookies(vault, settings.cookie_dir, password)
        except (OSError, ValueError) as exc:
            Console(stderr=True).print(f"[bold red]unlock failed:[/] {exc}")
            raise SystemExit(1) from exc
        Console().print(f"[green]Decrypted {count} cookie file(s) -> {settings.cookie_dir}[/]")
        return

    if not url:
        raise click.UsageError("Missing argument 'URL'.")

    import asyncio

    from .media.errors import MediaError
    from .media.models import MediaRequest

    cfg_fn = configure
    fetch_fn = fetch_media
    shut_fn = shutdown
    if cfg_fn is None or fetch_fn is None or shut_fn is None:
        from .media import api as media_api

        cfg_fn = cfg_fn or media_api.configure
        fetch_fn = fetch_fn or media_api.fetch_media
        shut_fn = shut_fn or media_api.shutdown

    cfg_fn(Settings(verbose=not quiet))
    request = MediaRequest(
        url=url,
        out_dir=out,
        dry_run=dry_run,
        allow_third_party=third_party,
    )
    try:
        result = fetch_fn(request)
    except MediaError as exc:
        from rich.console import Console
        from rich.panel import Panel

        Console(stderr=True).print(
            Panel.fit(
                f"[bold red]{type(exc).__name__}[/]: {exc}",
                title="[bold red]download failed[/]",
                border_style="red",
            )
        )
        raise SystemExit(1) from exc
    _render(result)
    asyncio.run(shut_fn())


if __name__ == "__main__":  # pragma: no cover
    main()
