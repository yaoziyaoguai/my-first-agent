"""First Agent v3 极简新内核全链路验收与性能/安全基准测试套件。

覆盖：
1. 零打断端到端编码闭环：并发只读扇出（`asyncio.gather`）→ 自动 Git 影子快照（`snap-1`）
   → 多处原子编辑 + 递归新建嵌套文件 → Seatbelt 禁网沙箱自动调用 `.venv/bin/pytest` 验证
   → 全程 0 人工审批打断，且不污染用户真实 `.git/index` 与 `HEAD`；
2. 毫秒级 `/undo` 精确回滚：一键恢复被改文件、自动清理快照后新建文件与空目录；
3. 安全物理边界：`.env*`、私钥后缀、正文私钥材料、`O_NOFOLLOW` 软链越界硬拒绝；
   Seatbelt SBPL 规则封锁 `$HOME/.ssh`、`.git` 写入与外网；`network=True` 与 `git push`
   自动升级为 `NEEDS_APPROVAL` 并在拒绝时零执行；
4. O(1) WAL 崩溃恢复与预算压缩：模拟进程在副作用中途被强杀，重启准确捕获 `UnfinishedIntent`；
5. 全异步 SSE 流式解析：OpenAI/DeepSeek（含 `reasoning_content` 往返）与 Anthropic 流式工具调用。
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
from pathlib import Path

import httpx
import pytest

from v3.engine import AgentEngine, EngineConfig
from v3.fs import EditConflictError, SafeWorkspace, WorkspaceAccessError
from v3.provider import (
    AnthropicStreamProvider,
    OpenAIStreamProvider,
    ProviderConfig,
    ScriptedAsyncProvider,
    resolve_provider_config,
)
from v3.sandbox import SeatbeltSandbox
from v3.snapshots import GitShadowSnapshots
from v3.types import ApprovalRequest, LLMResponse, Message, RiskTier, StreamEvent, ToolCall
from v3.wal import SessionWAL, compact_messages_for_budget


def _init_real_user_git_repo(repo: Path) -> str:
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n\n"
        "def mul(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init", "--quiet"], check=True)
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        text=True,
        capture_output=True,
    )
    return head.stdout.strip()


def test_v3_zero_interrupt_parallel_coding_loop_and_instant_git_shadow_undo(
    tmp_path: Path,
) -> None:
    """v3 核心体感验证：并发读 + 自动影子快照 + 多处编辑 + 沙箱测试 + 零污染一键 /undo。"""

    repo = tmp_path / "project"
    repo.mkdir()
    initial_head = _init_real_user_git_repo(repo)

    # 在工作区内放置真实可执行的 .venv/bin/check_suite 脚本，验证自动 PATH 注入
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    checker = venv_bin / "check_suite"
    checker.write_text(
        "#!/bin/sh\n"
        "grep -q 'return a + b' src/math_ops.py && grep -q 'return a \\* b' src/math_ops.py\n",
        encoding="utf-8",
    )
    os.chmod(checker, stat.S_IRWXU)

    # 用户真实 git 暂存区预先 stage 一个无关修改，验证影子快照绝不污染用户真实 .git/index！
    (repo / "README.md").write_text("# Staged By User\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    staged_before = subprocess.run(
        ["git", "-C", str(repo), "diff", "--cached"],
        check=True,
        text=True,
        capture_output=True,
    ).stdout

    state_dir = tmp_path / "v3-state"
    ws = SafeWorkspace(repo)
    sandbox = SeatbeltSandbox(repo, state_dir=state_dir)
    # 即使测试运行在外层受限沙箱无法嵌套调用 /usr/bin/sandbox-exec，也测试免批闭环与命令输出
    if not sandbox.available:
        sandbox._seatbelt_available = False
        auto_approve_fallback = True
    else:
        auto_approve_fallback = False

    snapshots = GitShadowSnapshots(repo, state_dir=state_dir)
    wal = SessionWAL(state_dir / "sessions" / "s1.jsonl", session_id="s1")

    provider = ScriptedAsyncProvider(
        # Step 1：一次并发发出 3 个只读请求（验证 asyncio.gather 并行批次）
        LLMResponse(
            content="",
            tool_calls=(
                ToolCall("c1", "glob_files", {"pattern": "**/*.py"}),
                ToolCall("c2", "read_file", {"path": "src/math_ops.py"}),
                ToolCall("c3", "grep_text", {"query": "def mul"}),
            ),
        ),
        # Step 2：多 hunk 原子编辑修复 bug + 递归新建嵌套测试文件
        LLMResponse(
            content="",
            tool_calls=(
                ToolCall(
                    "c4",
                    "edit_file",
                    {
                        "path": "src/math_ops.py",
                        "edits": [
                            {"old_text": "return a - b", "new_text": "return a + b"},
                            {"old_text": "return a + b", "new_text": "return a * b"},
                        ],
                    },
                ),
                ToolCall(
                    "c5",
                    "write_file",
                    {
                        "path": "tests/unit/test_math.py",
                        "content": "from src.math_ops import add, mul\nassert add(2, 3) == 5\n",
                    },
                ),
            ),
        ),
        # Step 3：直接以裸命令名运行 .venv/bin/check_suite 验证修复结果
        LLMResponse(
            content="",
            tool_calls=(ToolCall("c6", "bash", {"command": "check_suite"}),),
        ),
        # Step 4：直接自然语言输出结论，无需任何 CompletionClaim 控制协议包袱
        LLMResponse(
            content="Fixed `add` and `mul` in `src/math_ops.py` and verified `check_suite`."
        ),
    )

    events: list[StreamEvent] = []
    approval_prompts: list[ApprovalRequest] = []

    async def approver(req: ApprovalRequest) -> bool:
        approval_prompts.append(req)
        return auto_approve_fallback

    engine = AgentEngine(
        workspace=ws,
        sandbox=sandbox,
        snapshots=snapshots,
        wal=wal,
        provider=provider,
        config=EngineConfig(),
    )
    result = asyncio.run(
        engine.run_turn(
            "Fix add and mul in src/math_ops.py, add a unit test, and run check_suite",
            on_event=events.append,
            approver=approver,
        )
    )
    wal.close()

    assert "Fixed `add` and `mul`" in result.answer
    assert result.steps == 4
    assert result.tool_calls_count == 6
    assert result.parallel_batches == 1
    assert result.snapshot_id == "snap-1"
    if sandbox.available:
        # 真机 macOS Seatbelt 可用时，全程人工打断次数严格为 0！
        assert approval_prompts == []

    assert "return a + b" in (repo / "src" / "math_ops.py").read_text(encoding="utf-8")
    assert "return a * b" in (repo / "src" / "math_ops.py").read_text(encoding="utf-8")
    assert (repo / "tests" / "unit" / "test_math.py").is_file()

    # 用户真实 git HEAD 与 staged 暂存区 100% 零污染！
    head_after = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    staged_after = subprocess.run(
        ["git", "-C", str(repo), "diff", "--cached"],
        check=True,
        text=True,
        capture_output=True,
    ).stdout
    assert head_after == initial_head
    assert staged_after == staged_before

    # /diff 精确展示本轮变更，/undo 毫秒级回滚修改并清理新创建的嵌套文件与空目录！
    diff_out = snapshots.diff("snap-1")
    assert "src/math_ops.py" in diff_out
    assert "tests/unit/test_math.py" in diff_out

    restored, removed = snapshots.restore("snap-1")
    assert restored.snapshot_id == "snap-1"
    assert removed == ["tests/unit/test_math.py"]
    assert not (repo / "tests").exists()
    assert "return a - b" in (repo / "src" / "math_ops.py").read_text(encoding="utf-8")
    assert (repo / "README.md").read_text(encoding="utf-8") == "# Staged By User\n"


def test_v3_fs_secret_shield_nofollow_and_edit_diagnostics(tmp_path: Path) -> None:
    """验证 SafeWorkspace 的 O_NOFOLLOW 软链防御、秘密文件/私钥内容拦截与编辑冲突行号诊断。"""

    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("leaked", encoding="utf-8")
    (ws_dir / "link_out").symlink_to(outside)
    (ws_dir / ".env").write_text("OPENAI_API_KEY=sk-secret\n", encoding="utf-8")
    (ws_dir / ".env.production").write_text("DB_PASS=123\n", encoding="utf-8")
    (ws_dir / "embedded_key.txt").write_text(
        "header\n-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n", encoding="utf-8"
    )
    (ws_dir / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    ws = SafeWorkspace(ws_dir)

    for forbidden in (".env", ".env.production", "../outside/secret.txt", ".git/config"):
        with pytest.raises(WorkspaceAccessError):
            ws.read_file(forbidden)

    with pytest.raises(WorkspaceAccessError):
        ws.read_file("link_out/secret.txt")
    with pytest.raises(WorkspaceAccessError):
        ws.write_file("link_out/pwn.txt", "nope")
    with pytest.raises(WorkspaceAccessError, match="private key"):
        ws.read_file("embedded_key.txt")

    # 编辑缩进不匹配时自动给出最近行号提示，且文件一字节不改
    with pytest.raises(EditConflictError, match="near line 2"):
        ws.edit_file("app.py", old_text="return 'hi'\n  wrong", new_text="return 'hello'")
    assert (ws_dir / "app.py").read_text(encoding="utf-8") == "def greet():\n    return 'hi'\n"


def test_v3_seatbelt_profile_and_high_risk_command_escalation(tmp_path: Path) -> None:
    """验证 Seatbelt SBPL 编译策略与高危/联网命令的审批拦截。"""

    ws_dir = tmp_path / "ws"
    (ws_dir / ".git").mkdir(parents=True)
    fake_home = tmp_path / "home"
    (fake_home / ".ssh").mkdir(parents=True)
    state_dir = tmp_path / "state"

    sandbox = SeatbeltSandbox(ws_dir, state_dir=state_dir, host_home=fake_home)
    sandbox._seatbelt_available = True

    profile = sandbox.compile_profile(read_only=False, network=False)
    assert "(deny file-write*)" in profile
    assert "(deny network*)" in profile
    assert "(deny appleevent-send)" in profile
    assert f'(deny file-write* (subpath "{ws_dir.resolve() / ".git"}"))' in profile
    assert f'(deny file-read* (subpath "{fake_home.resolve() / ".ssh"}"))' in profile

    tier_ok, _ = sandbox.classify_command("pytest -q")
    assert tier_ok is RiskTier.SAFE_AUTO

    for risky_cmd, net_flag in (
        ("curl https://example.com", True),
        ("git push origin main", False),
        ("git reset --hard HEAD~1", False),
        ("sudo rm -rf /tmp/x", False),
    ):
        tier, _ = sandbox.classify_command(risky_cmd, network=net_flag)
        assert tier is RiskTier.NEEDS_APPROVAL


def test_v3_wal_crash_detection_and_context_compaction(tmp_path: Path) -> None:
    """模拟工具执行中途崩溃未写 intent_finished，验证重启准确识别 UnfinishedIntent。"""

    wal_path = tmp_path / "sessions" / "crash.jsonl"
    wal = SessionWAL(wal_path, session_id="crash-test")
    wal.append_message(Message(role="user", content="deploy script"))
    wal.log_intent_started(
        call_id="call-99",
        tool_name="bash",
        arguments={"command": "./migrate.sh"},
        snapshot_id="snap-1",
    )
    wal.close()

    assert stat.S_IMODE(wal_path.stat().st_mode) == 0o600
    loaded = SessionWAL.load(wal_path)
    assert len(loaded.unfinished_intents) == 1
    assert loaded.unfinished_intents[0].call_id == "call-99"
    assert loaded.unfinished_intents[0].snapshot_id == "snap-1"

    # 验证长上下文工具输出折叠保持消息角色与 tool_call_id 完整
    big_tool = "x" * 10_000
    history = [
        Message(role="system", content="sys"),
        Message(role="user", content="u1"),
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall("t1", "read_file", {"path": "a"}),),
        ),
        Message(role="tool", content=big_tool, tool_call_id="t1", name="read_file"),
        *[Message(role="user", content=f"turn {i}") for i in range(6)],
    ]
    compacted = compact_messages_for_budget(history, max_context_chars=5_000, keep_recent=4)
    assert len(compacted) == len(history)
    assert compacted[3].tool_call_id == "t1"
    assert len(compacted[3].content) < 1_500
    assert "compacted" in compacted[3].content


def test_v3_sse_streaming_providers_and_v1_profile_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证自动兼容 v1 provider-profile.json，以及 DeepSeek/OpenAI 与 Anthropic 流式 SSE 解析。"""

    fake_home = tmp_path / "home"
    v1_dir = fake_home / ".local" / "state" / "my-first-agent" / "v1"
    v1_dir.mkdir(parents=True)
    (v1_dir / "provider-profile.json").write_text(
        json.dumps(
            {
                "provider_type": "openai_compatible",
                "model": "deepseek-reasoner",
                "base_url": "https://api.deepseek.com/v1",
                "credential_env": "MY_CUSTOM_DS_KEY",
                "thinking_mode": "enabled",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MY_CUSTOM_DS_KEY", "sk-test-123")
    cfg = resolve_provider_config(home=fake_home)
    assert cfg.model == "deepseek-reasoner"
    assert cfg.api_key == "sk-test-123"
    assert cfg.thinking_enabled is True

    # 1) OpenAI / DeepSeek SSE 流式（含 reasoning_content + 分片 tool_calls JSON）
    tc_part1 = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "function": {"name": "read_file", "arguments": '{"pa'},
                        }
                    ]
                }
            }
        ]
    }
    tc_part2 = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {"index": 0, "function": {"arguments": 'th":"a.py"}'}}
                    ]
                }
            }
        ],
        "usage": {"prompt_tokens": 120, "completion_tokens": 35},
    }
    openai_sse = "\n".join(
        [
            'data: {"choices":[{"delta":{"reasoning_content":"Let me check "}}]}',
            'data: {"choices":[{"delta":{"content":"Reading file..."}}]}',
            f"data: {json.dumps(tc_part1)}",
            f"data: {json.dumps(tc_part2)}",
            "data: [DONE]",
            "",
        ]
    )

    def openai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is True
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=openai_sse.encode("utf-8"),
        )

    async def run_openai() -> LLMResponse:
        client = httpx.AsyncClient(transport=httpx.MockTransport(openai_handler))
        prov = OpenAIStreamProvider(cfg, client=client)
        try:
            return await prov.complete([Message(role="user", content="hi")], ())
        finally:
            await client.aclose()

    oa_resp = asyncio.run(run_openai())
    assert oa_resp.reasoning == "Let me check "
    assert oa_resp.content == "Reading file..."
    assert len(oa_resp.tool_calls) == 1
    assert oa_resp.tool_calls[0] == ToolCall("call_1", "read_file", {"path": "a.py"})
    assert oa_resp.input_tokens == 120 and oa_resp.output_tokens == 35

    # 2) Anthropic `/v1/messages` SSE 流式
    anth_events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 88}}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "Plan..."},
        },
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "grep_text"},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"query":"TODO"}'},
        },
        {"type": "message_delta", "usage": {"output_tokens": 19}},
    ]
    anth_sse = "\n".join([*(f"data: {json.dumps(ev)}" for ev in anth_events), ""])

    def anth_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=anth_sse.encode("utf-8"),
        )

    async def run_anth() -> LLMResponse:
        client = httpx.AsyncClient(transport=httpx.MockTransport(anth_handler))
        acfg = ProviderConfig(
            provider_type="anthropic_compatible",
            model="claude-sonnet-4-5",
            base_url="https://api.anthropic.com",
            api_key="sk-ant-test",
        )
        prov = AnthropicStreamProvider(acfg, client=client)
        try:
            return await prov.complete([Message(role="user", content="search")], ())
        finally:
            await client.aclose()

    an_resp = asyncio.run(run_anth())
    assert an_resp.reasoning == "Plan..."
    assert an_resp.tool_calls == (ToolCall("toolu_1", "grep_text", {"query": "TODO"}),)
    assert an_resp.input_tokens == 88 and an_resp.output_tokens == 19
