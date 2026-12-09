"""长篇小说与类型连载创作核心引擎（`NovelStudioEngine`）。

去掉一切与文学无关的程序员 shell/编译工具，围绕百万字连载创作闭环提供 9 把作家专用原语：
- 并发只读组：`read_manuscript`、`list_manuscript`、`search_manuscript`、
  `get_chapter_briefing`、`audit_chapter`
- 快照保护变更组：`write_manuscript`、`polish_manuscript`、`update_story_ledger`、`export_epub`
每次改稿前自动拍下 Git 影子快照（`/diff` 逐句比对文风、`/undo` 1ms 退回初稿）。
"""

from __future__ import annotations

import asyncio
import time

from v3.engine import EngineConfig
from v3.fs import SafeWorkspace
from v3.novel_critic import audit_chapter_text, count_effective_chars
from v3.novel_export import export_novel_epub
from v3.novel_ledger import StoryLedger
from v3.provider import AsyncLLMProvider, EventCallback
from v3.snapshots import GitShadowSnapshots, SnapshotRecord
from v3.types import (
    Message,
    StreamEvent,
    ToolCall,
    ToolOutput,
    ToolSchema,
    TurnResult,
)
from v3.wal import SessionWAL, compact_messages_for_budget

NOVEL_TOOLS: tuple[ToolSchema, ...] = (
    ToolSchema(
        name="get_chapter_briefing",
        description=(
            "Compile the anti-continuity-bug briefing before planning or writing a chapter: "
            "recent timeline, character locations/injuries/inventory/voice, POV secret "
            "prohibitions, active/stale foreshadowing hooks, and style voice anchor."
        ),
        read_only=True,
        parameters={
            "type": "object",
            "properties": {
                "target_chapter": {"type": "integer", "description": "Chapter number to write."},
                "pov_character": {
                    "type": "string",
                    "description": "POV character name for epistemic leak protection.",
                },
                "active_characters": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Characters appearing in this chapter.",
                },
            },
            "required": ["target_chapter"],
        },
    ),
    ToolSchema(
        name="read_manuscript",
        description=(
            "Read line-numbered text from chapters/, characters/, world/, outline/, or style/."
        ),
        read_only=True,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer"},
                "limit": {"type": "integer"},
            },
            "required": ["path"],
        },
    ),
    ToolSchema(
        name="list_manuscript",
        description="List manuscript files (chapters, character cards, world docs, outlines).",
        read_only=True,
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern, e.g. 'chapters/*.md'."},
                "root": {"type": "string"},
            },
        },
    ),
    ToolSchema(
        name="search_manuscript",
        description=(
            "Millisecond full-book search for motifs, foreshadowing props, character dialogues, "
            "or world rules across all chapters and notes."
        ),
        read_only=True,
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "root": {"type": "string"},
                "glob": {"type": "string"},
            },
            "required": ["query"],
        },
    ),
    ToolSchema(
        name="audit_chapter",
        description=(
            "Run the Chinese literary editor audit on a chapter file: checks effective word count, "
            "dialogue ratio, paragraph rhythm, AI clichés/tells, and POV secret leaks."
        ),
        read_only=True,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "e.g. 'chapters/ch0001.md'"},
                "pov_character": {
                    "type": "string",
                    "description": "Optional POV character to verify against unknown_secrets.",
                },
            },
            "required": ["path"],
        },
    ),
    ToolSchema(
        name="write_manuscript",
        description=(
            "Create or replace a chapter ('chapters/ch0001.md'), character card "
            "('characters/shen_du.md'), world doc ('world/...'), or beat sheet ('outline/...')."
        ),
        read_only=False,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    ),
    ToolSchema(
        name="polish_manuscript",
        description=(
            "Surgically revise specific sentences or paragraphs in a manuscript file without "
            "rewriting untouched prose. Pass old_text + new_text, or edits=[{old_text, new_text}]."
        ),
        read_only=False,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_text": {"type": "string"},
                            "new_text": {"type": "string"},
                        },
                        "required": ["old_text", "new_text"],
                    },
                },
            },
            "required": ["path"],
        },
    ),
    ToolSchema(
        name="update_story_ledger",
        description=(
            "Update the structured continuity ledger after drafting or revising a chapter: "
            "record chapter timeline summary, update character locations/status/inventory/"
            "known_facts/unknown_secrets, and plant/progress/pay_off foreshadowing threads."
        ),
        read_only=False,
        parameters={
            "type": "object",
            "properties": {
                "timeline_entry": {
                    "type": "object",
                    "properties": {
                        "chapter": {"type": "integer"},
                        "title": {"type": "string"},
                        "story_time": {"type": "string"},
                        "location": {"type": "string"},
                        "pov": {"type": "string"},
                        "summary": {"type": "string"},
                    },
                    "required": ["chapter", "summary"],
                },
                "character_updates": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "role": {"type": "string"},
                            "location": {"type": "string"},
                            "physical_status": {"type": "string"},
                            "inventory": {"type": "array", "items": {"type": "string"}},
                            "relationships": {"type": "object"},
                            "add_known_facts": {"type": "array", "items": {"type": "string"}},
                            "unknown_secrets": {"type": "array", "items": {"type": "string"}},
                            "voice_notes": {"type": "string"},
                        },
                        "required": ["name"],
                    },
                },
                "thread_updates": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "thread_id": {"type": "string"},
                            "title": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["planted", "progressed", "paid_off", "dropped"],
                            },
                            "chapter": {"type": "integer"},
                            "notes": {"type": "string"},
                        },
                        "required": ["thread_id"],
                    },
                },
            },
        },
    ),
    ToolSchema(
        name="export_epub",
        description=(
            "Compile all chapters/*.md into a typeset Chinese EPUB 3 e-book under exports/."
        ),
        read_only=False,
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "author": {"type": "string"},
                "output_path": {"type": "string"},
            },
        },
    ),
)

_READ_ONLY_NOVEL_TOOLS = frozenset(t.name for t in NOVEL_TOOLS if t.read_only)


def build_novel_system_prompt(workspace: SafeWorkspace, ledger: StoryLedger) -> str:
    meta = ledger.load_book_meta()
    chapters_dir = workspace.root / "chapters"
    chapter_files = sorted(chapters_dir.glob("*.md")) if chapters_dir.is_dir() else []
    total_words = sum(
        count_effective_chars(p.read_text(encoding="utf-8", errors="replace"))
        for p in chapter_files
    )
    open_hooks = sum(
        1 for t in ledger.threads.values() if t.status in {"planted", "progressed"}
    )
    char_names = "、".join(sorted(ledger.characters)[:10]) or "（尚无建档角色）"

    return "\n".join(
        [
            "你是 First Novel Studio（v3 长篇小说与类型连载主笔/责编 Agent）。",
            "你的首要使命不是吐廉价的 AI 网文水文，而是协助作者打造一部结构严密、百万字不吃书、"
            "人物腔调鲜活、零 AI 塑料味的长篇精品。",
            "",
            "### 核心创作纪律（四步闭环）",
            "1. **动笔先查账本**：规划或撰写第 N 章前先调 `get_chapter_briefing` 获取时间线、"
            "人物状态/持有物、POV 秘密红线与文风样段；涉及旧伏笔用 `search_manuscript` 检索。",
            "2. **节拍驱动，拒绝梗概**：每章由 2–4 个有戏剧摩擦的场景节拍构成（动机 → 阻碍与交锋 → "
            "局势转折 → 章末悬念钩子）。正式成章时，"
            f"确保有效字数在 {meta.target_min_chars}–{meta.target_max_chars} 字，聚焦具体器物、"
            "动作、感官与身份化对白（Show, don't tell）。",
            "3. **写完必过审校刀**：成稿后立刻调用 `audit_chapter` 自检。一旦检出 POV 泄密、"
            "五官/气氛套话或高频『不是…而是…』，立即用 `polish_manuscript` 外科手术逐句打磨，"
            "绝不为改几句话而重吐整章覆盖定稿段落。",
            "4. **章毕入账**：定稿后调 `update_story_ledger` 同步时间线、人物状态/认知与伏笔钩子。",
            "",
            f"### 当前作品工作台：《{meta.title}》",
            f"- 类型：{meta.genre} · 默认视角：{meta.default_pov} · "
            f"单章目标字数：{meta.target_min_chars}–{meta.target_max_chars} 字",
            f"- 已成稿章节：{len(chapter_files)} 章（累计 {total_words:,} 字） · "
            f"账本最新进度：第 {ledger.latest_chapter} 章",
            f"- 已建档角色：{char_names}",
            f"- 活跃未回收伏笔：{open_hooks} 条",
            "- 目录约定：`outline/`（大纲节拍）、`world/`（设定集）、`characters/`（人物小传）、"
            "`style/voice_anchor.md`（文风锚点）、`chapters/ch0001.md...`（正文）、"
            "`ledger/story_ledger.json`（防吃书账本）。",
        ]
    )


class NovelStudioEngine:
    """长篇小说工作室异步引擎：并发查设定 + 自动影子快照 + 审校打磨 + 防吃书账本结算。"""

    def __init__(
        self,
        *,
        workspace: SafeWorkspace,
        ledger: StoryLedger,
        snapshots: GitShadowSnapshots,
        wal: SessionWAL,
        provider: AsyncLLMProvider,
        config: EngineConfig | None = None,
        messages: list[Message] | None = None,
    ) -> None:
        self.workspace = workspace
        self.ledger = ledger
        self.snapshots = snapshots
        self.wal = wal
        self.provider = provider
        self.config = config or EngineConfig(max_steps=25)
        if messages:
            self.messages = list(messages)
        else:
            sys_msg = Message(role="system", content=build_novel_system_prompt(workspace, ledger))
            self.messages = [sys_msg]
            self.wal.append_message(sys_msg)

    def refresh_system_prompt(self) -> None:
        if self.messages and self.messages[0].role == "system":
            self.messages[0] = Message(
                role="system",
                content=build_novel_system_prompt(self.workspace, self.ledger),
            )

    async def run_turn(
        self,
        user_input: str,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        turn_started = time.perf_counter()
        self.refresh_system_prompt()
        user_msg = Message(role="user", content=user_input)
        self.messages.append(user_msg)
        self.wal.append_message(user_msg)

        turn_snapshot: SnapshotRecord | None = None
        total_tool_calls = 0
        parallel_batches = 0
        total_in_tokens = 0
        total_out_tokens = 0
        first_ttft_ms: float | None = None

        for step in range(1, self.config.max_steps + 1):
            window = compact_messages_for_budget(
                self.messages,
                max_context_chars=self.config.max_context_chars,
            )
            response = await self.provider.complete(window, NOVEL_TOOLS, on_event=on_event)
            if first_ttft_ms is None:
                first_ttft_ms = response.ttft_ms
            total_in_tokens += response.input_tokens
            total_out_tokens += response.output_tokens

            assistant_msg = Message(
                role="assistant",
                content=response.content,
                tool_calls=response.tool_calls,
                reasoning=response.reasoning,
            )
            self.messages.append(assistant_msg)
            self.wal.append_message(assistant_msg)

            if not response.tool_calls:
                return TurnResult(
                    answer=response.content,
                    steps=step,
                    tool_calls_count=total_tool_calls,
                    parallel_batches=parallel_batches,
                    elapsed_ms=(time.perf_counter() - turn_started) * 1000.0,
                    ttft_ms=first_ttft_ms or 0.0,
                    input_tokens=total_in_tokens,
                    output_tokens=total_out_tokens,
                    snapshot_id=turn_snapshot.snapshot_id if turn_snapshot else None,
                )

            calls = response.tool_calls
            total_tool_calls += len(calls)

            if len(calls) > 1 and all(c.name in _READ_ONLY_NOVEL_TOOLS for c in calls):
                parallel_batches += 1
                for call in calls:
                    if on_event is not None:
                        on_event(StreamEvent(kind="tool_start", tool_call=call))
                outputs = await asyncio.gather(*(self._run_read_tool(c) for c in calls))
                for call, out in zip(calls, outputs, strict=True):
                    if on_event is not None:
                        on_event(StreamEvent(kind="tool_end", tool_call=call, tool_output=out))
                    self._append_tool_output(out)
                continue

            for call in calls:
                if call.name not in _READ_ONLY_NOVEL_TOOLS and turn_snapshot is None:
                    turn_snapshot = self.snapshots.capture(user_input)
                    if turn_snapshot is not None:
                        self.wal.append_snapshot(turn_snapshot)
                        if on_event is not None:
                            on_event(
                                StreamEvent(
                                    kind="snapshot",
                                    text=turn_snapshot.snapshot_id,
                                    metadata={
                                        "snapshot_id": turn_snapshot.snapshot_id,
                                        "tree_oid": turn_snapshot.tree_oid,
                                        "elapsed_ms": turn_snapshot.elapsed_ms,
                                    },
                                )
                            )
                if on_event is not None:
                    on_event(StreamEvent(kind="tool_start", tool_call=call))
                if call.name in _READ_ONLY_NOVEL_TOOLS:
                    out = await self._run_read_tool(call)
                else:
                    out = self._run_write_tool(
                        call,
                        snapshot_id=turn_snapshot.snapshot_id if turn_snapshot else None,
                    )
                if on_event is not None:
                    on_event(StreamEvent(kind="tool_end", tool_call=call, tool_output=out))
                self._append_tool_output(out)

        return TurnResult(
            answer="[已达单轮最大工具步数上限，请确认当前手稿进度后继续]",
            steps=self.config.max_steps,
            tool_calls_count=total_tool_calls,
            parallel_batches=parallel_batches,
            elapsed_ms=(time.perf_counter() - turn_started) * 1000.0,
            ttft_ms=first_ttft_ms or 0.0,
            input_tokens=total_in_tokens,
            output_tokens=total_out_tokens,
            snapshot_id=turn_snapshot.snapshot_id if turn_snapshot else None,
        )

    def _append_tool_output(self, out: ToolOutput) -> None:
        msg = Message(
            role="tool",
            content=out.content,
            tool_call_id=out.call_id,
            name=out.name,
        )
        self.messages.append(msg)
        self.wal.append_message(msg)

    async def _run_read_tool(self, call: ToolCall) -> ToolOutput:
        started = time.perf_counter()
        args = call.arguments
        try:
            if call.name == "get_chapter_briefing":
                content = self.ledger.compile_chapter_briefing(
                    target_chapter=int(args["target_chapter"]),
                    pov_character=args.get("pov_character"),
                    active_characters=args.get("active_characters"),
                )
            elif call.name == "read_manuscript":
                content = self.workspace.read_file(
                    str(args["path"]),
                    offset=int(args.get("offset", 1)),
                    limit=int(args.get("limit", 400)),
                )
            elif call.name == "list_manuscript":
                content = await self.workspace.glob_files(
                    str(args.get("pattern", "**/*")),
                    root=str(args.get("root", ".")),
                    max_results=200,
                )
            elif call.name == "search_manuscript":
                content = await self.workspace.grep_text(
                    str(args["query"]),
                    root=str(args.get("root", ".")),
                    glob=args.get("glob"),
                    max_results=80,
                )
            elif call.name == "audit_chapter":
                rel_parts = self.workspace.normalize_relative(str(args["path"]))
                rel_path = "/".join(rel_parts)
                raw_file = self.workspace.root.joinpath(*rel_parts)
                raw_text = raw_file.read_text(encoding="utf-8")
                pov = args.get("pov_character")
                secrets = (
                    self.ledger.characters[pov].unknown_secrets
                    if isinstance(pov, str) and pov in self.ledger.characters
                    else None
                )
                meta = self.ledger.load_book_meta()
                report = audit_chapter_text(
                    rel_path,
                    raw_text,
                    pov_character=pov,
                    unknown_secrets=secrets,
                )
                content = report.format_report(
                    min_chars=meta.target_min_chars,
                    max_chars=meta.target_max_chars,
                )
            else:
                raise ValueError(f"unknown read tool: {call.name}")
            return ToolOutput(
                call_id=call.call_id,
                name=call.name,
                content=content,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )
        except Exception as err:
            return ToolOutput(
                call_id=call.call_id,
                name=call.name,
                content=f"error ({type(err).__name__}): {err}",
                is_error=True,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )

    def _run_write_tool(self, call: ToolCall, *, snapshot_id: str | None) -> ToolOutput:
        started = time.perf_counter()
        args = call.arguments
        self.wal.log_intent_started(
            call_id=call.call_id,
            tool_name=call.name,
            arguments=args,
            snapshot_id=snapshot_id,
        )
        is_error = False
        diff_preview: str | None = None
        try:
            if call.name == "write_manuscript":
                summary, diff_preview = self.workspace.write_file(
                    str(args["path"]),
                    str(args["content"]),
                )
                chars = count_effective_chars(str(args["content"]))
                content = f"{summary} · 有效字数 {chars} 字"
                if diff_preview:
                    content += f"\n{diff_preview}"
            elif call.name == "polish_manuscript":
                summary, diff_preview = self.workspace.edit_file(
                    str(args["path"]),
                    old_text=args.get("old_text"),
                    new_text=args.get("new_text"),
                    edits=args.get("edits"),
                )
                content = f"{summary}\n{diff_preview}" if diff_preview else summary
            elif call.name == "update_story_ledger":
                content = self.ledger.apply_update(
                    timeline_entry=args.get("timeline_entry"),
                    character_updates=args.get("character_updates"),
                    thread_updates=args.get("thread_updates"),
                )
            elif call.name == "export_epub":
                meta = self.ledger.load_book_meta()
                exported = export_novel_epub(
                    self.workspace,
                    title=str(args.get("title") or meta.title),
                    author=str(args.get("author") or "Author"),
                    output_rel_path=args.get("output_path"),
                )
                content = (
                    f"EPUB exported to {exported.output_path} "
                    f"({exported.chapter_count} chapters, {exported.total_chars:,} chars)"
                )
            else:
                raise ValueError(f"unknown write tool: {call.name}")
        except Exception as err:
            is_error = True
            content = f"error ({type(err).__name__}): {err}"
        finally:
            elapsed = (time.perf_counter() - started) * 1000.0
            self.wal.log_intent_finished(
                call_id=call.call_id,
                is_error=is_error,
                duration_ms=elapsed,
            )

        return ToolOutput(
            call_id=call.call_id,
            name=call.name,
            content=content,
            is_error=is_error,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            diff_preview=diff_preview,
        )
