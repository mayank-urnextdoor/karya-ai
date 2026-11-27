"""The ``karya`` command line.

karya packs list
karya init --pack clinic
karya simulate --pack clinic [--script english]
karya run [--config karya.yaml]
karya approvals list | approve ID [--input JSON] | reject ID
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from karya.bootstrap import MissingAPIKeyError, build_engine, default_registry, make_provider
from karya.clock import SystemClock
from karya.compliance import install_log_redaction, uvicorn_log_config
from karya.connectors.fakes import SentMessage
from karya.demo import DemoError, load_demo, run_demo
from karya.engine import ApprovalError, Engine
from karya.events import Contact, Event
from karya.llm.base import LLMProvider
from karya.llm.scripted import ScriptedProvider
from karya.models import Approval
from karya.pack import Pack, discover_packs, get_pack
from karya.profile import KaryaConfig, load_config
from karya.security import AdminTokenError, check_admin_token
from karya.storage import Database

app = typer.Typer(
    help="karya - agentic business automation with human approvals.",
    no_args_is_help=True,
    add_completion=False,
)
packs_app = typer.Typer(help="Inspect available packs.", no_args_is_help=True)
approvals_app = typer.Typer(help="Review owner approvals.", no_args_is_help=True)
app.add_typer(packs_app, name="packs")
app.add_typer(approvals_app, name="approvals")

console = Console()
ConfigOpt = Annotated[Path, typer.Option("--config", "-c", help="Path to karya.yaml")]


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    install_log_redaction()


def _pack_or_exit(name: str) -> Pack:
    try:
        return get_pack(name)
    except KeyError as exc:
        console.print(f"[red]{exc.args[0]}[/red]")
        raise typer.Exit(2) from exc


# ---------------------------------------------------------------------------- packs
@packs_app.command("list")
def packs_list() -> None:
    """List installed packs."""
    table = Table("name", "title", "workflows", "demos")
    for name, pack in sorted(discover_packs().items()):
        table.add_row(
            name,
            pack.title,
            ", ".join(pack.qualified(w) for w in pack.workflows),
            ", ".join(pack.demo_scripts()),
        )
    console.print(table)


# ----------------------------------------------------------------------------- init
@app.command()
def init(
    pack: Annotated[str, typer.Option(help="Pack to initialise, e.g. clinic")],
    directory: Annotated[Path, typer.Option("--dir", help="Target directory")] = Path(),
    force: Annotated[bool, typer.Option(help="Overwrite existing files")] = False,
) -> None:
    """Write karya.yaml and sample data for a pack into a directory."""
    chosen = _pack_or_exit(pack)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "karya.yaml"
    if target.exists() and not force:
        console.print(f"[yellow]{target} exists; use --force to overwrite[/yellow]")
        raise typer.Exit(1)
    shutil.copyfile(chosen.profile_template, target)
    written = [target]
    if chosen.data_dir.is_dir():
        data = directory / "data"
        data.mkdir(exist_ok=True)
        for source in sorted(chosen.data_dir.iterdir()):
            if source.is_file():
                dest = data / source.name
                if dest.exists() and not force:
                    continue
                shutil.copyfile(source, dest)
                written.append(dest)
    for path in written:
        console.print(f"wrote {path}")
    console.print(
        "\nNext: edit karya.yaml with your real business details, then run "
        f"[bold]karya simulate --pack {chosen.name}[/bold]"
    )


# ------------------------------------------------------------------------- simulate
@app.command()
def simulate(
    pack: Annotated[str, typer.Option(help="Pack to simulate")] = "clinic",
    script: Annotated[str | None, typer.Option(help="Replay a scripted demo offline")] = None,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    phone: Annotated[str, typer.Option(help="Your phone as the simulated customer")] = (
        "+919000000999"
    ),
    name: Annotated[str, typer.Option(help="Your name as the simulated customer")] = "Guest",
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Chat with a pack as a customer. Without an API key, replays a scripted demo."""
    _setup_logging(verbose)
    chosen = _pack_or_exit(pack)
    demos = chosen.demo_scripts()
    has_key = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    if script is None and not has_key:
        if not demos:
            console.print("[red]No ANTHROPIC_API_KEY and this pack has no demo scripts.[/red]")
            raise typer.Exit(2)
        script = next(iter(demos))
        console.print(
            f"[dim]No ANTHROPIC_API_KEY set: replaying the offline demo "
            f"'{script}' (scripted model turns, real engine). Available: "
            f"{', '.join(demos)}.[/dim]\n"
        )
    if script is not None:
        if script not in demos:
            console.print(f"[red]Unknown script {script!r}; available: {', '.join(demos)}[/red]")
            raise typer.Exit(2)
        try:
            asyncio.run(
                run_demo(
                    chosen,
                    load_demo(demos[script]),
                    echo=typer.echo,
                )
            )
        except DemoError as exc:
            console.print(f"[red]demo failed: {exc}[/red]")
            raise typer.Exit(1) from exc
        return
    cfg = load_config(config) if config else load_config(chosen.profile_template)
    asyncio.run(_interactive(chosen, cfg, Contact(phone=phone, name=name)))


async def _interactive(pack: Pack, cfg: KaryaConfig, me: Contact) -> None:
    clock = SystemClock()
    owner_key = cfg.business.owner.key

    def show(sent: SentMessage) -> None:
        if sent.contact.key == owner_key:
            console.print(f"[magenta]  (to owner) {sent.message.text}[/magenta]", highlight=False)
        else:
            console.print(f"[green]karya >[/green] {sent.message.text}", highlight=False)

    engine = build_engine(
        cfg,
        base_dir=pack.root,
        clock=clock,
        db=Database(":memory:", clock=clock),
        connectors=default_registry(clock, on_send=show),
    )
    await engine.setup()
    await engine.start()
    console.print(
        f"[bold]{cfg.business.name}[/bold] - live simulation with "
        f"{cfg.llm.model}. Type /quit to exit, /approvals to review.\n"
    )
    while True:
        try:
            text = await asyncio.to_thread(console.input, "[cyan]you   >[/cyan] ")
        except (EOFError, KeyboardInterrupt):
            break
        text = text.strip()
        if not text:
            continue
        if text in ("/quit", "/exit"):
            break
        if text != "/approvals":
            result = await engine.handle_event(
                Event(channel="simulator", contact=me, text=text, received_at=clock.now())
            )
            if result.run_id is not None:
                run = engine.db.runs.get(result.run_id)
                if run is not None:
                    console.print(
                        f"[dim]  {result.workflow} ({result.route_reason}) "
                        f"{run.status}, {run.input_tokens}+{run.output_tokens} tokens, "
                        f"~${run.cost_usd:.4f}[/dim]"
                    )
        await _review_pending(engine)


async def _review_pending(engine: Engine) -> None:
    for approval in engine.pending_approvals():
        console.print(
            f"\n[yellow]Owner approval #{approval.id}[/yellow] ({approval.risk}) "
            f"{approval.summary}",
            highlight=False,
        )
        choice = await asyncio.to_thread(
            console.input, "[yellow][a]pprove / [e]dit / [r]eject / [s]kip > "
        )
        choice = choice.strip().lower()[:1]
        try:
            if choice == "a":
                await engine.approve(approval.id, actor="owner:cli")
            elif choice == "e":
                raw = await asyncio.to_thread(
                    console.input, 'JSON with fields to change, e.g. {"draft_reply": "..."} > '
                )
                edits = json.loads(raw or "{}")
                await engine.approve(
                    approval.id,
                    actor="owner:cli",
                    edited_input={**approval.proposed_input, **edits},
                )
            elif choice == "r":
                await engine.reject(approval.id, actor="owner:cli")
        except (ApprovalError, json.JSONDecodeError) as exc:
            console.print(f"[red]{exc}[/red]")


# ------------------------------------------------------------------------------ run
@app.command()
def run(
    config: ConfigOpt = Path("karya.yaml"),
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8000,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Serve webhooks, the owner API and dashboard, and run the scheduler."""
    import uvicorn

    from karya.app import create_app
    from karya.scheduler import Scheduler

    _setup_logging(verbose)
    token = os.environ.get("KARYA_ADMIN_TOKEN")
    try:
        check_admin_token(token)
    except AdminTokenError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2) from exc
    cfg = _load_or_exit(config)
    try:
        engine = build_engine(cfg, base_dir=config.parent.resolve())
    except MissingAPIKeyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2) from exc
    if not token:
        console.print(
            "[yellow]KARYA_ADMIN_TOKEN not set: admin routes and the dashboard are "
            "disabled.[/yellow]"
        )
    application = create_app(engine, scheduler=Scheduler(engine), admin_token=token)
    dashboard = getattr(application.state, "dashboard_path", None)
    if dashboard:
        console.print(f"Owner dashboard: http://{host}:{port}{dashboard}/")
    uvicorn.run(
        application,
        host=host,
        port=port,
        log_level="info" if verbose else "warning",
        log_config=uvicorn_log_config(),
    )


def _load_or_exit(config: Path) -> KaryaConfig:
    if not config.exists():
        console.print(f"[red]{config} not found. Create one with: karya init --pack clinic[/red]")
        raise typer.Exit(2)
    return load_config(config)


# ------------------------------------------------------------------------ approvals
def _engine_for_approvals(config: Path) -> Engine:
    cfg = _load_or_exit(config)
    provider: LLMProvider
    try:
        provider = make_provider(cfg.llm)
    except MissingAPIKeyError:
        provider = ScriptedProvider()  # decisions still execute; resuming a run is skipped
    return build_engine(cfg, base_dir=config.parent.resolve(), provider=provider)


def _print_approvals(items: list[Approval]) -> None:
    table = Table("id", "status", "workflow", "tool", "risk", "summary", "created")
    for a in items:
        table.add_row(
            str(a.id),
            a.status,
            a.workflow,
            a.tool,
            a.risk,
            a.summary,
            f"{a.created_at:%Y-%m-%d %H:%M}",
        )
    console.print(table)


@approvals_app.command("list")
def approvals_list(
    config: ConfigOpt = Path("karya.yaml"),
    all_: Annotated[bool, typer.Option("--all", help="Include decided approvals")] = False,
) -> None:
    """List pending (or all) approvals."""
    cfg = _load_or_exit(config)
    path = Path(cfg.storage.path)
    db = Database(path if path.is_absolute() else config.parent / path)
    _print_approvals(db.approvals.list_all(status=None if all_ else "pending"))


@approvals_app.command("approve")
def approvals_approve(
    approval_id: int,
    config: ConfigOpt = Path("karya.yaml"),
    input_json: Annotated[str | None, typer.Option("--input", help="Edited input (JSON)")] = None,
    note: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Approve and execute a pending tool call (optionally with edited input)."""
    engine = _engine_for_approvals(config)
    edited: dict[str, Any] | None = json.loads(input_json) if input_json else None
    try:
        decided = asyncio.run(_approve(engine, approval_id, edited, note))
    except ApprovalError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    console.print(f"approval #{decided.id}: {decided.status} -> {decided.result}")


async def _approve(
    engine: Engine, approval_id: int, edited: dict[str, Any] | None, note: str | None
) -> Approval:
    await engine.setup()
    return await engine.approve(approval_id, actor="owner:cli", edited_input=edited, note=note)


@approvals_app.command("reject")
def approvals_reject(
    approval_id: int,
    config: ConfigOpt = Path("karya.yaml"),
    note: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Reject a pending tool call."""
    engine = _engine_for_approvals(config)
    try:
        decided = asyncio.run(engine.reject(approval_id, actor="owner:cli", note=note))
    except ApprovalError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    console.print(f"approval #{decided.id}: {decided.status}")


def _utf8_streams() -> None:
    """Write stdout/stderr as UTF-8 so Hindi (Devanagari) text never crashes the CLI.

    Windows consoles and pipes often default to a legacy code page such as cp1252, which
    cannot encode Devanagari; printing a Hindi reply then raised ``UnicodeEncodeError``.
    ``errors="replace"`` keeps any remaining unencodable character from being fatal.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):  # pragma: no cover - detached or exotic streams
            continue


def main() -> None:
    _utf8_streams()
    app()


if __name__ == "__main__":
    main()
