"""First Agent v3 交互式流式终端与单次命令入口（`.venv/bin/python -m v3`）。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import sys
import uuid
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.text import Text

from v3.engine import AgentEngine, EngineConfig
from v3.fs import SafeWorkspace
from v3.provider import (
    AsyncLLMProvider,
    build_async_provider,
    resolve_provider_config,
)
from v3.sandbox import SeatbeltSandbox
from v3.snapshots import GitShadowSnapshots
from v3.types import ApprovalRequest, Message, StreamEvent
from v3.wal import LoadedSession, SessionWAL


def default_v3_state_dir(workspace: Path, *, home: Path | None = None) -> Path:
    owner_home = Path.home() if home is None else Path(home)
    ws_hash = hashlib.sha256(str(workspace.resolve()).encode("utf-8")).hexdigest()[:16]
    return owner_home / ".local" / "state" / "my-first-agent" / "v3" / ws_hash


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m v3",
        description="First Agent v3 — Async streaming, Seatbelt-native, zero-friction coding agent",
    )
    parser.add_argument(
        "--workspace",
        "-C",
        type=Path,
        default=Path("."),
        help="Target workspace directory (default: current directory)",
    )
    parser.add_argument(
        "--prompt",
        "-p",
        type=str,
        default=None,
        help="Run a single task headlessly and exit",
    )
    parser.add_argument("--provider", choices=("openai_compatible", "anthropic_compatible"))
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--base-url", type=str, default=None)
    parser.add_argument("--api-key-env", type=str, default=None)
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume the latest session WAL for this workspace",
    )
    parser.add_argument("--max-steps", type=int, default=30)
    return parser


class TerminalUI:
    """高信噪比流式终端渲染器：实时展示思维链、流式文本、并发工具耗时与 diff 摘要。"""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()
        self._in_reasoning = False
        self._in_text = False

    def on_event(self, event: StreamEvent) -> None:
        if event.kind == "reasoning_delta":
            if not self._in_reasoning:
                self.console.print("\n[dim]💭 ", end="")
                self._in_reasoning = True
            self.console.print(event.text, style="dim italic", end="", highlight=False)
        elif event.kind == "text_delta":
            if self._in_reasoning:
                self.console.print("[/dim]")
                self._in_reasoning = False
            if not self._in_text:
                self.console.print()
                self._in_text = True
            self.console.print(event.text, end="", highlight=False)
        elif event.kind == "snapshot":
            self._close_streams()
            ms = event.metadata.get("elapsed_ms", 0.0)
            self.console.print(
                f"  [cyan]📸 shadow snapshot {event.text}[/cyan] "
                f"[dim]({ms:.0f}ms · /undo ready)[/dim]"
            )
        elif event.kind == "tool_start" and event.tool_call is not None:
            self._close_streams()
            tc = event.tool_call
            arg_hint = (
                tc.arguments.get("path")
                or tc.arguments.get("command")
                or tc.arguments.get("query")
                or tc.arguments.get("pattern")
                or ""
            )
            short_arg = str(arg_hint).replace("\n", " ")[:76]
            self.console.print(f"  [bold blue]▸ {tc.name}[/bold blue] [dim]{short_arg}[/dim]")
        elif event.kind == "tool_end" and event.tool_output is not None:
            out = event.tool_output
            icon = "[red]✗[/red]" if out.is_error else "[green]✓[/green]"
            self.console.print(
                f"    {icon} [dim]{out.name} ({out.duration_ms:.0f}ms)[/dim]"
            )
            if out.diff_preview:
                self.console.print(
                    Syntax(out.diff_preview, "diff", theme="ansi_dark", word_wrap=True)
                )

    def finish_turn_stream(self) -> None:
        self._close_streams()

    def _close_streams(self) -> None:
        if self._in_reasoning or self._in_text:
            self.console.print()
        self._in_reasoning = False
        self._in_text = False

    async def prompt_approval(self, req: ApprovalRequest) -> bool:
        self._close_streams()
        body = f"[bold yellow]{req.summary}[/bold yellow]\nReason: {req.reason}"
        if req.preview:
            body += f"\n[dim]{req.preview}[/dim]"
        self.console.print(Panel(body, title="Approval Required", border_style="yellow"))
        answer = await asyncio.to_thread(
            lambda: input("Allow this action? [y/N]: ").strip().casefold()
        )
        return answer in {"y", "yes", "是"}


def _latest_wal_file(sessions_dir: Path) -> Path | None:
    if not sessions_dir.is_dir():
        return None
    files = sorted(sessions_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    return files[0] if files else None


async def run_async_cli(
    argv: list[str] | None = None,
    *,
    provider_override: AsyncLLMProvider | None = None,
    console: Console | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    ui = TerminalUI(console)
    workspace_path = args.workspace.resolve(strict=True)
    state_dir = (args.state_dir or default_v3_state_dir(workspace_path)).resolve(strict=False)
    sessions_dir = state_dir / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    workspace = SafeWorkspace(workspace_path)
    sandbox = SeatbeltSandbox(workspace_path, state_dir=state_dir)
    snapshots = GitShadowSnapshots(workspace_path, state_dir=state_dir)

    if provider_override is not None:
        provider = provider_override
    else:
        try:
            p_cfg = resolve_provider_config(
                provider_type=args.provider,
                model=args.model,
                base_url=args.base_url,
                api_key_env=args.api_key_env,
            )
        except RuntimeError as err:
            ui.console.print(f"[bold red]Startup error:[/bold red] {err}")
            return 2
        provider = build_async_provider(p_cfg)

    loaded: LoadedSession | None = None
    if args.resume:
        latest = _latest_wal_file(sessions_dir)
        if latest is not None:
            loaded = SessionWAL.load(latest)
            snapshots.load_records(loaded.snapshots)
            wal = SessionWAL(latest, session_id=loaded.session_id)
        else:
            sid = uuid.uuid4().hex[:12]
            wal = SessionWAL(sessions_dir / f"{sid}.jsonl", session_id=sid)
    else:
        sid = uuid.uuid4().hex[:12]
        wal = SessionWAL(sessions_dir / f"{sid}.jsonl", session_id=sid)

    engine = AgentEngine(
        workspace=workspace,
        sandbox=sandbox,
        snapshots=snapshots,
        wal=wal,
        provider=provider,
        config=EngineConfig(max_steps=args.max_steps),
        messages=loaded.messages if loaded and loaded.messages else None,
    )

    try:
        if loaded and loaded.unfinished_intents:
            last_unfinished = loaded.unfinished_intents[-1]
            ui.console.print(
                Panel(
                    f"Detected interrupted tool call from prior run: "
                    f"[bold]{last_unfinished.tool_name}[/bold] "
                    f"(snapshot: {last_unfinished.snapshot_id or 'none'}).\n"
                    "It was NOT auto-replayed. Run [bold]/diff[/bold] or [bold]/undo[/bold] "
                    "to inspect/revert.",
                    title="Crash Recovery Guard",
                    border_style="yellow",
                )
            )

        if args.prompt is not None:
            result = await engine.run_turn(
                args.prompt,
                on_event=ui.on_event,
                approver=ui.prompt_approval if sys.stdin.isatty() else None,
            )
            ui.finish_turn_stream()
            _print_telemetry(ui.console, result)
            return 0

        _print_banner(ui.console, workspace, sandbox, provider, wal)
        while True:
            try:
                raw = await asyncio.to_thread(lambda: input("\nv3 ❯ ").strip())
            except (EOFError, KeyboardInterrupt):
                ui.console.print("\n[dim]Bye.[/dim]")
                return 0
            if not raw:
                continue
            if raw.startswith("/"):
                should_exit, engine, wal = _handle_slash_command(
                    raw,
                    ui=ui,
                    engine=engine,
                    workspace=workspace,
                    sandbox=sandbox,
                    snapshots=snapshots,
                    provider=provider,
                    wal=wal,
                    sessions_dir=sessions_dir,
                    max_steps=args.max_steps,
                )
                if should_exit:
                    return 0
                continue

            result = await engine.run_turn(
                raw,
                on_event=ui.on_event,
                approver=ui.prompt_approval,
            )
            ui.finish_turn_stream()
            _print_telemetry(ui.console, result)
    finally:
        wal.close()
        await provider.aclose()


def _handle_slash_command(
    raw: str,
    *,
    ui: TerminalUI,
    engine: AgentEngine,
    workspace: SafeWorkspace,
    sandbox: SeatbeltSandbox,
    snapshots: GitShadowSnapshots,
    provider: AsyncLLMProvider,
    wal: SessionWAL,
    sessions_dir: Path,
    max_steps: int,
) -> tuple[bool, AgentEngine, SessionWAL]:
    cmd, _, arg = raw.partition(" ")
    arg = arg.strip()
    if cmd in {"/exit", "/quit", "/q"}:
        return True, engine, wal
    if cmd == "/help":
        ui.console.print(
            "Commands: [bold]/undo[/bold] [snap-id] · [bold]/diff[/bold] [snap-id] · "
            "[bold]/snapshots[/bold] · [bold]/status[/bold] · [bold]/clear[/bold] · "
            "[bold]/exit[/bold]"
        )
        return False, engine, wal
    if cmd == "/snapshots":
        if not snapshots.records:
            ui.console.print("[dim]No shadow snapshots in this session yet.[/dim]")
        else:
            for rec in snapshots.records:
                ui.console.print(
                    f"  [cyan]{rec.snapshot_id}[/cyan] · {rec.tree_oid[:10]} · "
                    f"{rec.created_at} · [dim]{rec.label}[/dim]"
                )
        return False, engine, wal
    if cmd == "/diff":
        diff_text = snapshots.diff(arg or None)
        ui.console.print(Syntax(diff_text, "diff", theme="ansi_dark", word_wrap=True))
        return False, engine, wal
    if cmd == "/undo":
        try:
            restored, removed = snapshots.restore(arg or None)
        except ValueError as err:
            ui.console.print(f"[yellow]{err}[/yellow]")
            return False, engine, wal
        note = f"Reverted workspace to {restored.snapshot_id} ({restored.label})."
        if removed:
            note += f" Removed newly created files: {', '.join(removed)}."
        ui.console.print(f"[bold green]↺ {note}[/bold green]")
        undo_msg = Message(role="user", content=f"[System notice: user executed /undo. {note}]")
        engine.messages.append(undo_msg)
        wal.append_message(undo_msg)
        return False, engine, wal
    if cmd == "/status":
        _print_banner(ui.console, workspace, sandbox, provider, wal)
        return False, engine, wal
    if cmd == "/clear":
        wal.close()
        sid = uuid.uuid4().hex[:12]
        new_wal = SessionWAL(sessions_dir / f"{sid}.jsonl", session_id=sid)
        new_engine = AgentEngine(
            workspace=workspace,
            sandbox=sandbox,
            snapshots=snapshots,
            wal=new_wal,
            provider=provider,
            config=EngineConfig(max_steps=max_steps),
        )
        ui.console.print("[green]Started a fresh conversation ledger.[/green]")
        return False, new_engine, new_wal

    ui.console.print(f"[yellow]Unknown command {cmd!r}. Type /help for options.[/yellow]")
    return False, engine, wal


def _print_banner(
    console: Console,
    workspace: SafeWorkspace,
    sandbox: SeatbeltSandbox,
    provider: AsyncLLMProvider,
    wal: SessionWAL,
) -> None:
    sbx = "Seatbelt ON (network=off)" if sandbox.available else "Seatbelt OFF (approval-gated)"
    chains = ", ".join(Path(p).parent.name for p in sandbox.auto_toolchain_paths()) or "system PATH"
    header = Text.assemble(
        ("First Agent v3", "bold cyan"),
        " · ",
        (provider.model_label, "bold"),
        "\n",
        (f"workspace: {workspace.root}", "dim"),
        "\n",
        (f"sandbox: {sbx} · toolchain: {chains} · wal: {wal.path.name}", "dim"),
        "\n",
        ("slash: /undo · /diff · /snapshots · /status · /clear · /exit", "dim"),
    )
    console.print(Panel(header, border_style="cyan", padding=(0, 1)))


def _print_telemetry(console: Console, result) -> None:  # noqa: ANN001
    parts = [
        f"✓ {result.steps} step(s)",
        f"{result.tool_calls_count} tool(s)",
    ]
    if result.parallel_batches:
        parts.append(f"{result.parallel_batches} parallel")
    parts.append(f"TTFT {result.ttft_ms:.0f}ms")
    parts.append(f"{result.elapsed_ms / 1000.0:.2f}s")
    if result.input_tokens or result.output_tokens:
        parts.append(f"tok {result.input_tokens}→{result.output_tokens}")
    if result.snapshot_id:
        parts.append(f"{result.snapshot_id} (/undo)")
    console.print(f"\n[dim]{' · '.join(parts)}[/dim]")


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run_async_cli(argv))
