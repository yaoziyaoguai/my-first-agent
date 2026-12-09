"""First Novel Studio — 长篇小说与连载创作终端工作台（`.venv/bin/python -m v3.novel`）。

内置作家专属交互命令：
- `python -m v3.novel init ./my-book --title "书名" --genre "类型"`：一键生成全套长篇手稿工程
- `/ledger`：可视化查看当前时间线、人物状态/秘密认知边界与未回收伏笔钩子
- `/chapters`：查看所有已写章节的字数、对白占比与标题总览
- `/check [chapters/ch0001.md] [POV角色名]`：对指定章节或最新章节运行『毒舌责编』去 AI 味与泄密体检
- `/epub`：15ms 一键编译生成标准中文排版 `.epub` 样书
- `/diff` 与 `/undo`：对比润色前后逐句差异，或 1ms 退回上一稿
"""

from __future__ import annotations

import argparse
import asyncio
import uuid
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from v3.cli import TerminalUI, _latest_wal_file, _print_telemetry, default_v3_state_dir
from v3.engine import EngineConfig
from v3.fs import SafeWorkspace
from v3.novel_critic import audit_chapter_text
from v3.novel_engine import NovelStudioEngine
from v3.novel_export import export_novel_epub
from v3.novel_ledger import StoryLedger, init_novel_workspace
from v3.provider import (
    AsyncLLMProvider,
    build_async_provider,
    resolve_provider_config,
)
from v3.snapshots import GitShadowSnapshots
from v3.types import Message
from v3.wal import LoadedSession, SessionWAL


def build_novel_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m v3.novel",
        description="First Novel Studio — 本地原生长篇小说与类型连载创作 Agent 工作台",
    )
    sub = parser.add_subparsers(dest="subcommand")

    init_p = sub.add_parser("init", help="Initialize a new long-form novel manuscript workspace")
    init_p.add_argument("directory", type=Path, help="Target novel project folder")
    init_p.add_argument("--title", required=True, help="Book title")
    init_p.add_argument("--genre", default="长篇悬疑奇幻", help="Book genre")
    init_p.add_argument("--pov", default="第三人称限知", help="Default narrative POV")

    parser.add_argument(
        "--workspace",
        "-C",
        type=Path,
        default=Path("."),
        help="Novel manuscript workspace directory",
    )
    parser.add_argument(
        "--prompt", "-p", type=str, default=None, help="Run one writing instruction"
    )
    parser.add_argument("--provider", choices=("openai_compatible", "anthropic_compatible"))
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--base-url", type=str, default=None)
    parser.add_argument("--api-key-env", type=str, default=None)
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--resume", action="store_true", help="Resume latest writing session")
    parser.add_argument("--max-steps", type=int, default=25)
    return parser


async def run_novel_cli(
    argv: list[str] | None = None,
    *,
    provider_override: AsyncLLMProvider | None = None,
    console: Console | None = None,
) -> int:
    args = build_novel_parser().parse_args(argv)
    ui = TerminalUI(console)

    if args.subcommand == "init":
        target_dir = args.directory.resolve(strict=False)
        created = init_novel_workspace(
            target_dir,
            title=args.title,
            genre=args.genre,
            default_pov=args.pov,
        )
        ui.console.print(
            Panel(
                f"[bold green]《{args.title}》手稿工程已就绪[/bold green]\n"
                f"路径：{target_dir}\n"
                f"初始化文件：{', '.join(created) or '（沿用既有文件）'}\n\n"
                f"下一步直接启动创作台：\n"
                f"  [bold cyan].venv/bin/python -m v3.novel -C {target_dir}[/bold cyan]",
                title="First Novel Studio",
                border_style="cyan",
            )
        )
        return 0

    workspace_path = args.workspace.resolve(strict=True)
    if not (workspace_path / "book.json").exists():
        init_novel_workspace(workspace_path, title=workspace_path.name)

    state_dir = (args.state_dir or default_v3_state_dir(workspace_path)).resolve(strict=False)
    sessions_dir = state_dir / "novel_sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    workspace = SafeWorkspace(workspace_path)
    ledger = StoryLedger(workspace)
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
            ui.console.print(f"[bold red]启动失败：[/bold red]{err}")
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

    engine = NovelStudioEngine(
        workspace=workspace,
        ledger=ledger,
        snapshots=snapshots,
        wal=wal,
        provider=provider,
        config=EngineConfig(max_steps=args.max_steps),
        messages=loaded.messages if loaded and loaded.messages else None,
    )

    try:
        if args.prompt is not None:
            res = await engine.run_turn(args.prompt, on_event=ui.on_event)
            ui.finish_turn_stream()
            _print_telemetry(ui.console, res)
            return 0

        _print_studio_banner(ui.console, workspace, ledger, provider)
        while True:
            try:
                raw = await asyncio.to_thread(lambda: input("\n🖋  novel ❯ ").strip())
            except (EOFError, KeyboardInterrupt):
                ui.console.print("\n[dim]手稿已安全保存在本地，下次见。[/dim]")
                return 0
            if not raw:
                continue
            if raw.startswith("/"):
                should_exit, engine, wal = _handle_novel_slash(
                    raw,
                    ui=ui,
                    engine=engine,
                    workspace=workspace,
                    ledger=ledger,
                    snapshots=snapshots,
                    provider=provider,
                    wal=wal,
                    sessions_dir=sessions_dir,
                    max_steps=args.max_steps,
                )
                if should_exit:
                    return 0
                continue

            res = await engine.run_turn(raw, on_event=ui.on_event)
            ui.finish_turn_stream()
            _print_telemetry(ui.console, res)
    finally:
        wal.close()
        await provider.aclose()


def _handle_novel_slash(
    raw: str,
    *,
    ui: TerminalUI,
    engine: NovelStudioEngine,
    workspace: SafeWorkspace,
    ledger: StoryLedger,
    snapshots: GitShadowSnapshots,
    provider: AsyncLLMProvider,
    wal: SessionWAL,
    sessions_dir: Path,
    max_steps: int,
) -> tuple[bool, NovelStudioEngine, SessionWAL]:
    parts = raw.split()
    cmd = parts[0]

    if cmd in {"/exit", "/quit", "/q"}:
        return True, engine, wal
    if cmd == "/help":
        ui.console.print(
            "创作台命令：[bold]/ledger[/bold]（账本） · [bold]/chapters[/bold]（章节） · "
            "[bold]/check[/bold] [章节] [POV]（审校） · [bold]/epub[/bold]（电子书） · "
            "[bold]/diff[/bold] · [bold]/undo[/bold]（回退） · [bold]/clear[/bold] · "
            "[bold]/exit[/bold]"
        )
        return False, engine, wal
    if cmd == "/ledger":
        _render_ledger_dashboard(ui.console, ledger)
        return False, engine, wal
    if cmd == "/chapters":
        _render_chapters_table(ui.console, workspace)
        return False, engine, wal
    if cmd == "/check":
        _run_manual_audit(ui.console, workspace, ledger, parts[1:])
        return False, engine, wal
    if cmd == "/epub":
        meta = ledger.load_book_meta()
        try:
            book = export_novel_epub(workspace, title=meta.title)
            ui.console.print(
                f"[bold green]📚 已生成电子书：[/bold green]`{book.output_path}` "
                f"（共 {book.chapter_count} 章，{book.total_chars:,} 字）"
            )
        except ValueError as err:
            ui.console.print(f"[yellow]无法导出 EPUB：{err}[/yellow]")
        return False, engine, wal
    if cmd == "/diff":
        snap_arg = parts[1] if len(parts) > 1 else None
        ui.console.print(
            Syntax(snapshots.diff(snap_arg), "diff", theme="ansi_dark", word_wrap=True)
        )
        return False, engine, wal
    if cmd == "/undo":
        snap_arg = parts[1] if len(parts) > 1 else None
        try:
            restored, removed = snapshots.restore(snap_arg)
        except ValueError as err:
            ui.console.print(f"[yellow]{err}[/yellow]")
            return False, engine, wal
        ledger._load_if_exists()
        msg_txt = f"已回退手稿至快照 {restored.snapshot_id}（{restored.label}）。"
        if removed:
            msg_txt += f" 清理新建文件：{', '.join(removed)}。"
        ui.console.print(f"[bold green]↺ {msg_txt}[/bold green]")
        notice = Message(role="user", content=f"[系统通知：作者执行了 /undo。{msg_txt}]")
        engine.messages.append(notice)
        wal.append_message(notice)
        return False, engine, wal
    if cmd == "/status":
        _print_studio_banner(ui.console, workspace, ledger, provider)
        return False, engine, wal
    if cmd == "/clear":
        wal.close()
        sid = uuid.uuid4().hex[:12]
        new_wal = SessionWAL(sessions_dir / f"{sid}.jsonl", session_id=sid)
        new_engine = NovelStudioEngine(
            workspace=workspace,
            ledger=ledger,
            snapshots=snapshots,
            wal=new_wal,
            provider=provider,
            config=EngineConfig(max_steps=max_steps),
        )
        ui.console.print("[green]已开启全新创作对话上下文（手稿与防吃书账本完整保留）。[/green]")
        return False, new_engine, new_wal

    ui.console.print(f"[yellow]未知命令 {cmd!r}，输入 /help 查看可用命令。[/yellow]")
    return False, engine, wal


def _print_studio_banner(
    console: Console,
    workspace: SafeWorkspace,
    ledger: StoryLedger,
    provider: AsyncLLMProvider,
) -> None:
    meta = ledger.load_book_meta()
    ch_dir = workspace.root / "chapters"
    ch_count = len(list(ch_dir.glob("*.md"))) if ch_dir.is_dir() else 0
    open_hooks = sum(
        1 for t in ledger.threads.values() if t.status in {"planted", "progressed"}
    )
    header = Text.assemble(
        (f"🖋  First Novel Studio · 《{meta.title}》", "bold magenta"),
        f" ({meta.genre} · {meta.default_pov})\n",
        (f"主笔模型: {provider.model_label} · 手稿目录: {workspace.root}\n", "dim"),
        (
            f"当前进度: {ch_count} 章 · 角色 {len(ledger.characters)} 人 · "
            f"伏笔 {open_hooks} 条 · {meta.target_min_chars}–{meta.target_max_chars} 字/章\n",
            "dim",
        ),
        ("快捷命令: /ledger · /chapters · /check · /epub · /diff · /undo · /exit", "dim"),
    )
    console.print(Panel(header, border_style="magenta", padding=(0, 1)))


def _render_ledger_dashboard(console: Console, ledger: StoryLedger) -> None:
    if not ledger.timeline and not ledger.characters and not ledger.threads:
        console.print("[dim]防吃书账本当前为空，完成第一章或设定人物后将自动入账。[/dim]")
        return
    if ledger.characters:
        ctable = Table(title="出场人物实时状态与认知边界", show_lines=True)
        ctable.add_column("角色", style="bold cyan")
        ctable.add_column("位置 / 状态")
        ctable.add_column("持有物")
        ctable.add_column("未知秘密红线 (防 POV 泄密)", style="yellow")
        for c in ledger.characters.values():
            ctable.add_row(
                f"{c.name}\n[dim]{c.role}[/dim]",
                f"{c.location}\n({c.physical_status})",
                "、".join(c.inventory) or "-",
                "；".join(c.unknown_secrets) or "-",
            )
        console.print(ctable)

    if ledger.threads:
        ttable = Table(title="伏笔与悬念钩子账本")
        ttable.add_column("ID", style="bold")
        ttable.add_column("伏笔内容")
        ttable.add_column("状态")
        ttable.add_column("埋设 / 最近触及")
        stale_ids = {
            t.thread_id for t in ledger.stale_threads(current_chapter=ledger.latest_chapter + 1)
        }
        for t in sorted(ledger.threads.values(), key=lambda x: x.planted_chapter):
            st = f"[red]{t.status} (超期未推进)[/red]" if t.thread_id in stale_ids else t.status
            ttable.add_row(
                t.thread_id,
                f"{t.title}\n[dim]{t.notes}[/dim]",
                st,
                f"第{t.planted_chapter}章 / 第{t.last_touched_chapter}章",
            )
        console.print(ttable)


def _render_chapters_table(console: Console, workspace: SafeWorkspace) -> None:
    ch_dir = workspace.root / "chapters"
    files = sorted(ch_dir.glob("*.md")) if ch_dir.is_dir() else []
    if not files:
        console.print("[dim]chapters/ 下暂无章节手稿。[/dim]")
        return
    table = Table(title="章节手稿总览")
    table.add_column("文件", style="cyan")
    table.add_column("标题")
    table.add_column("有效字数", justify="right")
    table.add_column("对白占比", justify="right")
    table.add_column("待打磨提示", justify="right")
    for f in files:
        txt = f.read_text(encoding="utf-8", errors="replace")
        first_h = next(
            (ln.lstrip("#").strip() for ln in txt.splitlines() if ln.lstrip().startswith("#")),
            f.stem,
        )
        rep = audit_chapter_text(f"chapters/{f.name}", txt)
        table.add_row(
            f.name,
            first_h,
            f"{rep.char_count:,}",
            f"{rep.dialogue_ratio * 100:.1f}%",
            str(len(rep.issues)),
        )
    console.print(table)


def _run_manual_audit(
    console: Console,
    workspace: SafeWorkspace,
    ledger: StoryLedger,
    args: list[str],
) -> None:
    if args:
        rel = args[0]
        if not rel.startswith("chapters/") and (workspace.root / "chapters" / rel).is_file():
            rel = f"chapters/{rel}"
    else:
        ch_dir = workspace.root / "chapters"
        files = sorted(ch_dir.glob("*.md")) if ch_dir.is_dir() else []
        if not files:
            console.print("[yellow]chapters/ 下暂无可审校的章节文件。[/yellow]")
            return
        rel = f"chapters/{files[-1].name}"

    pov = args[1] if len(args) > 1 else None
    secrets = ledger.characters[pov].unknown_secrets if pov and pov in ledger.characters else None
    target = workspace.root.joinpath(*workspace.normalize_relative(rel))
    if not target.is_file():
        console.print(f"[red]未找到章节文件：{rel}[/red]")
        return
    meta = ledger.load_book_meta()
    report = audit_chapter_text(
        rel,
        target.read_text(encoding="utf-8"),
        pov_character=pov,
        unknown_secrets=secrets,
    )
    console.print(
        Panel(
            report.format_report(min_chars=meta.target_min_chars, max_chars=meta.target_max_chars),
            border_style="magenta",
        )
    )


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run_novel_cli(argv))
