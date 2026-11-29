"""CLI entry point.

Usage:
    python -m plaid_mcp                     # Run stdio MCP server (default)
    python -m plaid_mcp serve               # Run HTTP MCP server
    python -m plaid_mcp link                # One-shot CLI linking flow
    python -m plaid_mcp list                # Show linked institutions
"""

from __future__ import annotations

import sys
import webbrowser

import click

from .config import Config
from .link import complete_link, create_hosted_link
from .payments import build_gate
from .providers import Enrollment, build_provider
from .server import build_server
from .storage import Storage
from .teller_cli import _read_enrollment as _read_teller_enrollment
from .teller_cli import teller_group


@click.group(invoke_without_command=True)
@click.pass_context
def main(ctx: click.Context) -> None:
    """plaid-mcp — read-only MCP server for Plaid-connected accounts."""
    if ctx.invoked_subcommand is None:
        # Default: run stdio MCP server (what Claude Desktop expects)
        build_server().run()


@main.command()
@click.option("--host", default="127.0.0.1", help="Bind address")
@click.option("--port", default=8080, type=int, help="Port")
@click.option("--transport", default="http", help="http | sse | streamable-http")
@click.option(
    "--allow-no-auth",
    is_flag=True,
    help="Start without MCP_AUTH_TOKEN. Only permitted on a loopback host.",
)
@click.option(
    "--auth",
    "auth_mode",
    type=click.Choice(["path", "header"]),
    default="path",
    show_default=True,
    help="path: secret in the URL (/mcp/<token>), for Claude 'No authentication' "
    "connectors. header: Authorization: Bearer <token>.",
)
def serve(host: str, port: int, transport: str, allow_no_auth: bool, auth_mode: str) -> None:
    """Run the MCP server over HTTP for remote clients (Claude web, ChatGPT).

    Requires MCP_AUTH_TOKEN (>= 32 chars). Default ``--auth path``: the
    endpoint is ``/mcp/<token>`` and anything else is 404 (register in Claude
    as "No authentication"). ``--auth header``: every request must send
    ``Authorization: Bearer <token>`` (401 otherwise). ``GET /health`` is open
    in path mode. A payment gate, if enabled, sits inside the auth check.
    """
    import os

    import uvicorn

    from .auth import MIN_TOKEN_LENGTH, BearerAuthMiddleware, PathSecretMiddleware

    config = Config.from_env()
    token = (config.auth_token or os.getenv("MCP_PATH_SECRET") or "").strip()
    loopback = host in {"127.0.0.1", "localhost", "::1"}

    if not token:
        if not (allow_no_auth and loopback):
            raise click.UsageError(
                "MCP_AUTH_TOKEN is not set. Refusing to serve financial data over "
                "HTTP without authentication. Set MCP_AUTH_TOKEN (>= "
                f"{MIN_TOKEN_LENGTH} chars), or pass --allow-no-auth with a "
                "loopback --host for local testing only."
            )
        click.echo("WARNING: serving WITHOUT authentication (loopback only).", err=True)
    elif len(token) < MIN_TOKEN_LENGTH:
        raise click.UsageError(
            f"MCP_AUTH_TOKEN must be at least {MIN_TOKEN_LENGTH} characters."
        )

    server = build_server()
    gate = build_gate(config)

    # Extract FastMCP's Starlette app, wrap it with the gate, then put the
    # auth check outermost so unauthenticated requests never reach tools.
    app = server.http_app(transport=transport)
    wrapped = gate.asgi_middleware(app)
    if token and auth_mode == "header":
        wrapped = BearerAuthMiddleware(wrapped, token)
        click.echo("plaid-mcp auth: bearer header")
    elif token:
        wrapped = PathSecretMiddleware(wrapped, token)
        click.echo("plaid-mcp auth: URL path secret — endpoint is /mcp/<MCP_AUTH_TOKEN>")

    if gate.name != "noop":
        click.echo(f"plaid-mcp payment gate: {gate.name}")
    click.echo(f"plaid-mcp listening on {host}:{port} ({transport})")
    # Keep-alive slightly above a 300s load-balancer idle timeout so the LB
    # always closes first (avoids sporadic 502s).
    uvicorn.run(wrapped, host=host, port=port, log_level="info", timeout_keep_alive=305)


@main.command("link")
@click.option("--no-open", is_flag=True, help="Don't auto-open the browser")
def link_cmd(no_open: bool) -> None:
    """Link a new bank account via Plaid Hosted Link."""
    config = Config.from_env()
    storage = Storage(config.db_path)

    session = create_hosted_link(storage, config)
    url = session["hosted_url"]
    click.echo(f"\nOpen this URL in your browser to connect an account:\n\n  {url}\n")
    if not no_open and url:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
    click.echo("Waiting for you to finish (press Ctrl-C to abort)...")

    try:
        result = complete_link(storage, session["link_token"], timeout_s=600)
    except KeyboardInterrupt:
        click.echo("\nAborted.")
        sys.exit(1)

    if result["status"] == "completed":
        click.echo(
            f"\n✓ Linked {result.get('institution_name') or 'institution'} "
            f"({result['accounts']} accounts). item_id={result['item_id']}"
        )
    else:
        click.echo(f"\n⚠ {result['message']}")
        sys.exit(2)


@main.command("list")
def list_cmd() -> None:
    """List linked institutions."""
    storage = Storage(Config.from_env().db_path)
    items = storage.list_items()
    if not items:
        click.echo("No institutions linked yet. Run:  python -m plaid_mcp link")
        return
    for i in items:
        click.echo(
            f"- {i.get('institution_name') or '(unknown)'}  "
            f"item_id={i['item_id']}  products={i['products']}"
        )


main.add_command(teller_group)


def _pick_tui_enrollment(cfg: Config, storage: Storage | None) -> Enrollment | None:
    """Pick which enrollment the TUI should open with.

    Teller: the single saved enrollment file (connect writes one).
    Plaid: the first linked item in storage — a multi-item picker is a
    later slice. Returns None when nothing is linked yet; the TUI then
    renders the empty-state screen with onboarding instructions.
    """
    if cfg.provider == "teller":
        return _read_teller_enrollment()
    if cfg.provider == "plaid" and storage is not None:
        items = storage.list_items()
        if not items:
            return None
        first = items[0]
        access_token = storage.get_access_token(first["item_id"])
        if not access_token:
            return None
        return Enrollment(
            id=first["item_id"],
            institution_id=first.get("institution_id"),
            institution_name=first.get("institution_name"),
            access_token=access_token,
            provider="plaid",
        )
    return None


@main.command("tui")
def tui_cmd() -> None:
    """Launch the Textual TUI to browse accounts and transactions.

    Works with whichever provider is selected in ``PROVIDER``. If no
    enrollment exists for that provider the TUI opens on an instructional
    empty screen — the user can press ``c`` in-app to link a bank.
    """
    from .providers import Provider
    from .tui import PlaidMcpTUI

    cfg = Config.from_env()
    storage = Storage(cfg.db_path) if cfg.provider == "plaid" else None
    enrollment = _pick_tui_enrollment(cfg, storage)

    provider = build_provider(cfg, storage) if enrollment is not None else None

    # Factory so the TUI can rebuild the provider after a fresh Connect.
    # The new enrollment is already persisted by run_connect_flow(); we
    # just need to hand back a provider wired to the same Config.
    def _factory(_new_enrollment: Enrollment) -> Provider:
        return build_provider(cfg, storage)

    try:
        app = PlaidMcpTUI(
            provider=provider,
            enrollment=enrollment,
            config=cfg,
            provider_factory=_factory,
        )
        app.run()
    finally:
        close = getattr(provider, "close", None)
        if callable(close):
            close()
        if storage is not None:
            storage.close()


if __name__ == "__main__":
    main()
