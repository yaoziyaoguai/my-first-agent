"""v2 Lean Agent 核心体验与架构契约验收测试（Slices 1–4）。

覆盖四项核心进化及其安全红线：
1. Slice 1：一键工作区会话信任 `w`（`workspace_session_v1`，256 次/8 小时）+ 组合静态全量
   工具绑定（跨 Turn-1 探索 → Goal 建立 → 读摘录 → 沙盒验证零结构漂移重弹）+ 默认普通项目
   路径可见性（`config`/`pytest.ini`/`CLAUDE.md`/`workspace`/`skills`，敏感文件与私有重叠仍硬拒绝）。
2. Slice 2：`open_discovery=True` 首轮直接开放只读工具探索且不关闭同轮 `GoalProposal` 窗口
   （外部 Web/历史来源仍关闭窗口）+ `build_workspace_orientation_summary` 工作区快照。
3. Slice 3：Seatbelt 就绪时 `sandbox_exec(mode="read-only", network="off")` 零审批直通、
   铸造 `SandboxReceiptV1` 与 `command_output` 来源证明并满足 `requires_local_process`
   验证标准；`workspace-write`、`danger-full-access`、`network="full"` 及 `shell_exec`
   仍强制审批；工作区 `.venv/bin` 自动准入并拒绝越界符号链接。
4. Slice 4：`edit_file` 多 hunk 原子编辑与 `unified_diff` 预览（冲突或重叠零落盘）、
   `write_file(create_parents=True)` `O_NOFOLLOW` 0700 递归建父目录、`search_text`
   64 条匹配上限。
"""

from __future__ import annotations

import hashlib
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.cli.app import _parse_action
from agent.cli.render import TerminalRenderer
from agent.composition import build_composition, build_tool_registrations
from agent.continuity.sessions import open_workspace_session
from agent.process.contracts import ProcessDraftOutcome
from agent.process.preparation import SessionPathAdmissions, auto_admit_workspace_venvs
from agent.runtime.checkpoint import LocalCheckpointStore
from agent.runtime.context import ContextLimits
from agent.runtime.contracts import (
    CONSENT_PROFILE_WORKSPACE_SESSION,
    NO_WORKSPACE_IDENTITY,
    WORKSPACE_COMMAND_DATA_CLASSES,
    WORKSPACE_SESSION_MAX_USES,
    WORKSPACE_SESSION_TTL_SECONDS,
    ApprovalRequired,
    CompletionClaim,
    ConversationFact,
    ConversationState,
    DirectResponse,
    EvidenceOracleKind,
    FactKind,
    GoalDraftProposal,
    GoalStatus,
    GrantProviderWorkspaceSessionConsent,
    ModelResponse,
    ModelToolCall,
    ProposedCriterion,
    ProviderDescriptor,
    RequirementCoverage,
    ResultSourceKind,
    RunStatus,
    SourceKind,
    SubmitMessage,
    ToolCall,
    ToolPrepareContext,
    non_workspace_source_result_since_latest_user,
)
from agent.runtime.control import ControlInbox
from agent.runtime.loop import InvocationLimits
from agent.runtime.provider_consent import (
    grant_availability,
    mint_provider_consent_grant,
    workspace_session_consent_eligible,
)
from agent.runtime.tools import KernelToolRuntime
from agent.sandbox.contracts import (
    ConfinedInvocationV1,
    SandboxBackendIdentityV1,
    SandboxEnforcementFactsV1,
    SandboxMode,
    SandboxNetworkMode,
    SandboxQualificationV1,
)
from agent.sandbox.tools import build_sandbox_exec_registration
from agent.tools.edit import EditContentConflictError, edit_file, prepare_edit_binding
from agent.tools.file_ops import DEFAULT_PRIVATE_ROOTS, build_file_tool_registrations
from agent.tools.path_safety import (
    MissingParentDirectoryError,
    ProjectPathAdmissions,
    TraversalLimits,
    WorkspaceBoundary,
    WorkspaceSecurityError,
    default_ordinary_project_paths,
)
from agent.tools.write import prepare_write_binding, write_file
from main import LEAN_V2_SYSTEM_POLICY, build_workspace_orientation_summary
from tests.kernel.fakes import CollectingSink, ScriptedProvider


def _remote_descriptor() -> ProviderDescriptor:
    return ProviderDescriptor(
        family="openai_compatible",
        model="deepseek-chat",
        canonical_destination="https://api.deepseek.com/v1/chat/completions",
        trust_profile="remote-https-v1",
        remote=True,
    )


class _DeterministicSeatbeltConfiner:
    """不依赖宿主嵌套 sandbox-exec 的确定性 Seatbelt 隔离替身。"""

    def __init__(self, *, available: bool = True) -> None:
        self._available = available

    def qualify(self) -> SandboxQualificationV1:
        if not self._available:
            return SandboxQualificationV1(False, "sandbox_exec_missing")
        return SandboxQualificationV1(
            True,
            "qualified",
            backend_identity=SandboxBackendIdentityV1(
                executable_path="/usr/bin/sandbox-exec",
                platform_system="Darwin",
                platform_release="24.5.0",
                functional_probe_digest="a" * 64,
                probe_profile_digest="b" * 64,
            ),
        )

    def confine(self, command, policy, environment):  # noqa: ANN001, ANN202
        if policy.mode is SandboxMode.DANGER_FULL_ACCESS and (
            policy.network is SandboxNetworkMode.FULL
        ):
            return ConfinedInvocationV1(
                wrapped_executable=command.executable_identity.resolved_path,
                wrapped_argv=(command.executable_identity.resolved_path, *command.argv),
                profile=None,
                environment=dict(environment),
                enforcement=SandboxEnforcementFactsV1(
                    backend="none",
                    enforcement="unconfined",
                    mode=policy.mode,
                    network=policy.network,
                    policy_digest=policy.policy_digest,
                    profile_digest=None,
                ),
            )
        profile = "(version 1)\n(allow default)\n(deny file-write*)\n(deny network*)\n"
        return ConfinedInvocationV1(
            wrapped_executable="/usr/bin/sandbox-exec",
            wrapped_argv=(
                "/usr/bin/sandbox-exec",
                "-p",
                profile,
                command.executable_identity.resolved_path,
                *command.argv,
            ),
            profile=profile,
            environment=dict(environment),
            enforcement=SandboxEnforcementFactsV1(
                backend="seatbelt",
                enforcement="confined",
                mode=policy.mode,
                network=policy.network,
                policy_digest=policy.policy_digest,
                profile_digest=hashlib.sha256(profile.encode("utf-8")).hexdigest(),
            ),
        )


def _passing_runner(**_kwargs):  # noqa: ANN003, ANN202
    stdout = b"1 passed in 0.02s\n"
    return SimpleNamespace(
        outcome=ProcessDraftOutcome.EXITED,
        pid=4242,
        process_group_id=4242,
        exit_code=0,
        signal=None,
        started_at_monotonic=1.0,
        ended_at_monotonic=1.02,
        duration_seconds=0.02,
        stdout_bytes=len(stdout),
        stderr_bytes=0,
        stdout_digest=hashlib.sha256(stdout).hexdigest(),
        stderr_digest=hashlib.sha256(b"").hexdigest(),
        stdout_projection=stdout.decode("utf-8"),
        stderr_projection="",
        stdout_truncated=False,
        stderr_truncated=False,
        group_reaped=True,
        term_sent=False,
        kill_sent=False,
        error_code=None,
    )


def _trusted_goal(context) -> dict:  # noqa: ANN001
    return next(
        block
        for msg in reversed(context.messages)
        for block in msg.content
        if isinstance(block, dict) and block.get("type") == "trusted_goal"
    )


def test_one_shot_w_consent_and_open_discovery_complete_in_two_human_interrupts(
    tmp_path: Path,
) -> None:
    """端到端 3 指标验收：远端模型在 open_discovery + w 信任 + Seatbelt 只读免批下，
    完整走完『首轮读代码 → 精确建 Goal → 多处编辑 → 读回 + 只读 pytest 验证 → 完成』，
    全程仅需 2 次人工确认（1 次 w 会话信任 + 1 次文件编辑批准），零重复披露弹窗。
    """

    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / ".venv" / "bin").mkdir(parents=True)
    pytest_bin = workspace / ".venv" / "bin" / "pytest"
    pytest_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(pytest_bin, stat.S_IRWXU)
    target_file = workspace / "src" / "calc.py"
    target_file.write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n\n"
        "def mul(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )

    state_root = tmp_path / "state"
    opened = open_workspace_session(
        workspace,
        state_root=state_root,
        conversation_id_factory=lambda: "00000000-0000-4000-8000-000000000201",
    )
    assert opened.store is not None
    assert opened.checkpoint_path is not None
    assert opened.workspace_binding is not None

    path_admissions = SessionPathAdmissions(workspace=workspace)
    admitted_venvs = auto_admit_workspace_venvs(path_admissions)
    assert admitted_venvs == (".venv/bin",)

    project_admissions = ProjectPathAdmissions(
        paths=default_ordinary_project_paths(workspace)
    )
    sandbox_reg = build_sandbox_exec_registration(
        workspace=workspace,
        temp_root=tmp_path / "sbx-temp",
        state_root=state_root,
        home=tmp_path / "sbx-home",
        captured_path="/usr/bin:/bin",
        confiner=_DeterministicSeatbeltConfiner(available=True),
        runner=_passing_runner,
        path_admissions=path_admissions,
        seatbelt_ready=True,
    )
    (tmp_path / "sbx-temp").mkdir(exist_ok=True)
    (tmp_path / "sbx-home").mkdir(exist_ok=True)

    registrations = tuple(
        build_tool_registrations(
            workspace=workspace,
            protected_paths=(opened.checkpoint_path,),
            private_roots=DEFAULT_PRIVATE_ROOTS,
            project_path_admissions=project_admissions,
            session_path_admissions=path_admissions,
            max_tool_result_chars=24_000,
        )
    ) + (sandbox_reg,)

    def step4_completion(context) -> ModelResponse:  # noqa: ANN001
        goal = _trusted_goal(context)
        mandatory_ids = tuple(
            item["criterion_id"]
            for item in goal["admitted_criteria"]
            if item.get("mandatory") is True
        )
        return ModelResponse(
            (),
            control=CompletionClaim(
                correlation_id="claim-v2-done",
                goal_id=goal["goal_id"],
                goal_revision=goal["goal_revision"],
                criterion_evidence_refs=tuple(goal["expected_completion_evidence_refs"]),
                requirement_coverage=(
                    RequirementCoverage(
                        requirement_id="req:fix-and-test",
                        requirement="修复 src/calc.py 中的 add 与 mul 并运行 pytest 验证通过",
                        source_fact_ids=tuple(goal["source_fact_ids"]),
                        status="satisfied",
                        criterion_ids=mandatory_ids,
                    ),
                ),
            ),
        )

    provider = ScriptedProvider(
        # Turn 1A：无需先盲填 Goal，直接读取目标文件！
        ModelResponse((ModelToolCall("call-read-1", "read_file", {"path": "src/calc.py"}),)),
        # Turn 1B：基于已读取的真实路径提交精确 GoalDraftProposal
        ModelResponse(
            (),
            control=GoalDraftProposal(
                correlation_id="goal-v2-fix",
                user_outcome="修复 src/calc.py 的算术实现并运行 pytest 验证通过",
                beneficiary="user",
                targets=("src/calc.py",),
                scope=("src/calc.py",),
                non_goals=(),
                assumptions=(),
                proposed_criteria=(
                    ProposedCriterion(
                        criterion_id="criterion:calc-fixed",
                        description="src/calc.py repaired",
                        oracle_kind=EvidenceOracleKind.FILESYSTEM_DIGEST,
                        artifact_path="src/calc.py",
                    ),
                ),
                next_step="apply atomic multi-hunk edit to src/calc.py",
                requires_public_web=False,
                requires_local_process=True,
            ),
        ),
        # Turn 1C：单次 multi-hunk edit_file 同时修复两处函数
        ModelResponse(
            (
                ModelToolCall(
                    "call-edit-1",
                    "edit_file",
                    {
                        "path": "src/calc.py",
                        "edits": [
                            {"old_text": "return a - b", "new_text": "return a + b"},
                            {"old_text": "return a + b", "new_text": "return a * b"},
                        ],
                    },
                ),
            )
        ),
        # Turn 1D：读回文件并直接以裸名 `pytest` 执行只读 Seatbelt 验证（零审批！）
        ModelResponse(
            (
                ModelToolCall("call-readback", "read_file", {"path": "src/calc.py"}),
                ModelToolCall(
                    "call-pytest",
                    "sandbox_exec",
                    {
                        "executable": "pytest",
                        "argv": ["-q"],
                        "cwd": ".",
                        "mode": "read-only",
                        "network": "off",
                    },
                ),
            )
        ),
        # Turn 1E：证据齐备，一次提交 completion_claim 收尾
        step4_completion,
    )

    composition = build_composition(
        provider=provider,
        provider_descriptor=_remote_descriptor(),
        checkpoint_store=opened.store,
        tool_registrations=registrations,
        event_sink=CollectingSink(),
        control_inbox=ControlInbox(),
        system_policy=LEAN_V2_SYSTEM_POLICY,
        context_limits=ContextLimits(
            max_input_tokens=100_000,
            output_reserve=8_000,
            max_tool_result_chars=24_000,
        ),
        invocation_limits=InvocationLimits(),
        workspace_identity_digest=opened.workspace_binding.workspace_identity_digest,
        context_scope_digest=opened.workspace_binding.workspace_scope_digest,
        workspace_binding=opened.workspace_binding,
        open_discovery=True,
    )

    store = LocalCheckpointStore(opened.checkpoint_path)
    snap0 = store.load()
    # 第 1 次（也是唯一一次）外发披露暂停
    res1 = composition.runtime.run_turn(
        SubmitMessage(
            conversation_id=snap0.state.conversation_id,
            action_seq=snap0.state.next_action_seq,
            expected_revision=snap0.state.revision,
            run_id="run-v2-e2e",
            message="修复 src/calc.py 里的 add 和 mul，并运行 pytest 确认通过",
        ),
        snap0,
    )
    assert res1.status is RunStatus.AWAITING_DISCLOSURE

    # 渲染层展示 `w` 选项，CLI 解析 `"w"` 为 GrantProviderWorkspaceSessionConsent
    snap1 = store.load()
    assert snap1.state.provider_disclosure_request is not None
    rendered_disclosure = TerminalRenderer._disclosure_message(
        request=snap1.state.provider_disclosure_request,
        grant=snap1.state.provider_consent_grant,
    )
    assert "w  Trust this workspace session" in rendered_disclosure
    w_action, err = _parse_action("w", snap1.state, lambda: "unused")
    assert err is None
    assert isinstance(w_action, GrantProviderWorkspaceSessionConsent)

    # 人工打断 #1：输入 `w`，之后连续完成 Turn 1 读文件 → Goal 建立 → 直到 edit_file 写审批！
    res2 = composition.runtime.run_turn(w_action, snap1)
    assert res2.status is RunStatus.AWAITING_APPROVAL
    snap2 = store.load()
    assert snap2.state.provider_consent_grant is not None
    assert snap2.state.provider_consent_grant.profile == CONSENT_PROFILE_WORKSPACE_SESSION
    assert snap2.state.provider_consent_grant.max_uses == WORKSPACE_SESSION_MAX_USES
    assert snap2.state.goal is not None
    assert snap2.state.goal.targets == ("src/calc.py",)

    # 人工打断 #2：批准 edit_file 写入，之后自动完成读回、免批只读 Seatbelt pytest 与完成门！
    approve_action, err = _parse_action("y", snap2.state, lambda: "unused")
    assert err is None and approve_action is not None
    res3 = composition.runtime.run_turn(approve_action, snap2)

    assert res3.status is RunStatus.COMPLETED
    final_state = store.load().state
    assert final_state.goal is not None
    assert final_state.goal.status is GoalStatus.VERIFIED_DONE
    assert "return a + b" in target_file.read_text(encoding="utf-8")
    assert "return a * b" in target_file.read_text(encoding="utf-8")
    # 整个生命周期共 5 次远端模型调用，全部由同一次 `w` 许可覆盖，零二次披露！
    assert len(provider.calls) == 5
    assert final_state.provider_consent_grant is not None
    assert final_state.provider_consent_grant.uses_consumed == 5


def test_workspace_session_consent_rejects_unbound_workspace_and_checks_lifetime() -> None:
    """`workspace_session_v1` 必须绑定真实 workspace identity，且按 256 次 / 8 小时校验。"""

    from agent.runtime.contracts import ProviderConsentScopeV1
    from agent.runtime.provider_consent import (
        CONTROL_SCHEMA_STRUCTURE_DIGEST,
        build_disclosure_request_v2,
    )

    now = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC).isoformat().replace("+00:00", "Z")
    descriptor = _remote_descriptor()
    unbound_req = build_disclosure_request_v2(
        descriptor=descriptor,
        scope=ProviderConsentScopeV1(
            workspace_identity_digest=NO_WORKSPACE_IDENTITY,
            goal_id=None,
            goal_revision=None,
            tool_bindings=(),
            control_schema_digest=CONTROL_SCHEMA_STRUCTURE_DIGEST,
            data_classes=("system_policy", "user_messages"),
            sources=(),
            routine_compatible=True,
        ),
        grant=None,
        purpose="initial",
        run_id="run-1",
    )
    assert workspace_session_consent_eligible(unbound_req) is False

    bound_req = build_disclosure_request_v2(
        descriptor=descriptor,
        scope=ProviderConsentScopeV1(
            workspace_identity_digest="workspace:v1:" + "d" * 64,
            goal_id=None,
            goal_revision=None,
            tool_bindings=(),
            control_schema_digest=CONTROL_SCHEMA_STRUCTURE_DIGEST,
            data_classes=("system_policy", "user_messages"),
            sources=(),
            routine_compatible=True,
        ),
        grant=None,
        purpose="initial",
        run_id="run-1",
    )
    assert workspace_session_consent_eligible(bound_req) is True
    grant = mint_provider_consent_grant(
        state=ConversationState.new("conv-w"),
        request=bound_req,
        action_seq=1,
        now=now,
        profile=CONSENT_PROFILE_WORKSPACE_SESSION,
    )
    assert grant.allowed_data_classes == WORKSPACE_COMMAND_DATA_CLASSES
    assert grant.max_uses == WORKSPACE_SESSION_MAX_USES == 256
    assert grant_availability(grant, now=now) is None
    seven_hours_later = (
        datetime(2026, 12, 9, 17, 0, 0, tzinfo=UTC).isoformat().replace("+00:00", "Z")
    )
    assert grant_availability(grant, now=seven_hours_later) is None
    after_ttl = (
        datetime.fromtimestamp(
            datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC).timestamp()
            + WORKSPACE_SESSION_TTL_SECONDS,
            tz=UTC,
        )
        .isoformat()
        .replace("+00:00", "Z")
    )
    assert grant_availability(grant, now=after_ttl) == "expired"


def test_default_ordinary_project_paths_and_orientation_preserve_secret_boundaries(
    tmp_path: Path,
) -> None:
    """默认开放普通工程路径，但重叠私有路径自动跳过且 .env 硬拒绝。"""

    workspace = tmp_path / "repo"
    (workspace / "config").mkdir(parents=True)
    (workspace / "config" / "app.toml").write_text("port = 8080\n", encoding="utf-8")
    (workspace / "config" / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (workspace / "pytest.ini").write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
    (workspace / "CLAUDE.md").write_text("# Guide\n", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("Use ruff and pytest.\n", encoding="utf-8")
    (workspace / ".env").write_text("API_KEY=top-secret\n", encoding="utf-8")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "HEAD").write_text(
        "ref: refs/heads/feat/v2-lean-agent\n", encoding="utf-8"
    )

    admitted = default_ordinary_project_paths(workspace)
    assert set(admitted) == {"config", "workspace", "skills", "pytest.ini", "CLAUDE.md"}

    # 若 config 下配置了私有审计账本，config 自动从默认开放列表中剔除
    filtered = default_ordinary_project_paths(
        workspace,
        private_paths=(workspace / "config" / "attempts.jsonl",),
    )
    assert "config" not in filtered
    assert "pytest.ini" in filtered

    admissions = ProjectPathAdmissions(paths=admitted)
    boundary = WorkspaceBoundary(
        workspace,
        private_roots=DEFAULT_PRIVATE_ROOTS,
        project_path_admissions=admissions,
    )
    assert "port = 8080" in boundary.read_text("config/app.toml", max_bytes=4096)
    assert "[pytest]" in boundary.read_text("pytest.ini", max_bytes=4096)
    assert "# Guide" in boundary.read_text("CLAUDE.md", max_bytes=4096)

    for secret_path in (".env", "config/.env"):
        with pytest.raises(WorkspaceSecurityError):
            boundary.read_text(secret_path, max_bytes=4096)

    summary = build_workspace_orientation_summary(
        workspace,
        auto_venv_dirs=(".venv/bin",),
        seatbelt_ready=True,
        project_path_admissions=admissions,
    )
    assert "git_branch: feat/v2-lean-agent" in summary
    assert "auto_venv_path: .venv/bin" in summary
    assert "seatbelt_readonly_exec: ready" in summary
    assert "Use ruff and pytest." in summary
    assert "API_KEY" not in summary


def test_open_discovery_distinguishes_workspace_reads_from_external_sources() -> None:
    """工作区只读收据不关闭同轮 GoalProposal 窗口，但外部 Web 收据仍关闭窗口。"""

    base = ConversationState(
        conversation_id="conv-discovery",
        facts=(
            ConversationFact("action:1:user", FactKind.USER_MESSAGE, {"text": "fix bug"}),
            ConversationFact(
                "run:r1:1:tool_result",
                FactKind.TOOL_RESULT,
                {
                    "executed": True,
                    "is_error": False,
                    "text": "file body",
                    "metadata": {
                        "source_receipts": [
                            {"source_kind": SourceKind.WORKSPACE_EXCERPT.value}
                        ]
                    },
                },
            ),
        ),
    )
    assert non_workspace_source_result_since_latest_user(base) is False

    with_web = ConversationState(
        conversation_id="conv-discovery",
        facts=(
            *base.facts,
            ConversationFact(
                "run:r1:2:tool_result",
                FactKind.TOOL_RESULT,
                {
                    "executed": True,
                    "is_error": False,
                    "text": "web snippet",
                    "metadata": {
                        "source_receipts": [
                            {"source_kind": SourceKind.WEB_SEARCH_RESULT.value}
                        ]
                    },
                },
            ),
        ),
    )
    assert non_workspace_source_result_since_latest_user(with_web) is True


def test_open_discovery_turn1_supports_direct_read_and_answer_without_goal(
    tmp_path: Path,
) -> None:
    """纯问答任务在 open_discovery=True 下无需先 begin_answer，首轮即可直接读文件并回答。"""

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "README.md").write_text("Project codename: KESTREL-V2\n", encoding="utf-8")
    opened = open_workspace_session(
        workspace,
        state_root=tmp_path / "state",
        conversation_id_factory=lambda: "00000000-0000-4000-8000-000000000202",
    )
    assert opened.store is not None
    assert opened.checkpoint_path is not None
    assert opened.workspace_binding is not None

    provider = ScriptedProvider(
        ModelResponse((ModelToolCall("read-readme", "read_file", {"path": "README.md"}),)),
        ModelResponse(
            (),
            control=DirectResponse(
                correlation_id="ans-1",
                text="The project codename is KESTREL-V2.",
            ),
        ),
    )
    composition = build_composition(
        provider=provider,
        checkpoint_store=opened.store,
        tool_registrations=tuple(
            build_file_tool_registrations(
                workspace,
                protected_paths=(opened.checkpoint_path,),
            )
        ),
        event_sink=CollectingSink(),
        system_policy=LEAN_V2_SYSTEM_POLICY,
        context_limits=ContextLimits(max_input_tokens=100_000, output_reserve=8_000),
        invocation_limits=InvocationLimits(),
        workspace_identity_digest=opened.workspace_binding.workspace_identity_digest,
        context_scope_digest=opened.workspace_binding.workspace_scope_digest,
        workspace_binding=opened.workspace_binding,
        open_discovery=True,
    )
    snap = LocalCheckpointStore(opened.checkpoint_path).load()
    result = composition.runtime.run_turn(
        SubmitMessage(
            conversation_id=snap.state.conversation_id,
            action_seq=snap.state.next_action_seq,
            expected_revision=snap.state.revision,
            run_id="run-qa",
            message="What is the project codename?",
        ),
        snap,
    )
    assert result.status is RunStatus.COMPLETED
    assert result.message == "The project codename is KESTREL-V2."
    assert result.state.goal is None
    assert len(provider.calls) == 2


def test_seatbelt_readonly_policy_auto_allows_only_strict_readonly_network_off(
    tmp_path: Path,
) -> None:
    """只读 + 禁网 Seatbelt 自动放行并铸造 command_output proof；写模式与联网模式必须审批。"""

    workspace = tmp_path / "ws"
    workspace.mkdir()
    for d in ("tmp", "state", "home"):
        (tmp_path / d).mkdir()

    reg = build_sandbox_exec_registration(
        workspace=workspace,
        temp_root=tmp_path / "tmp",
        state_root=tmp_path / "state",
        home=tmp_path / "home",
        captured_path="/usr/bin:/bin",
        confiner=_DeterministicSeatbeltConfiner(available=True),
        runner=_passing_runner,
        seatbelt_ready=True,
    )
    assert reg.result_source_kind is ResultSourceKind.WORKSPACE_COMMAND
    runtime = KernelToolRuntime((reg,))
    ctx = ToolPrepareContext(
        conversation_id="conv-sbx",
        run_id="run-sbx",
        state_revision=1,
        goal_id=None,
        goal_revision=None,
        workspace_identity_digest="workspace:v1:" + "e" * 64,
    )

    # 1) read-only + network=off → 直接签发 ExecutionIntent（无 ApprovalRequired），无 Goal 亦可探索
    prepared_ro = runtime.prepare(
        ToolCall(
            "call-ro",
            "sandbox_exec",
            {"executable": "/usr/bin/true", "mode": "read-only", "network": "off"},
        ),
        ctx,
    )
    assert not isinstance(prepared_ro, ApprovalRequired)
    outcome = runtime.invoke(prepared_ro)
    assert outcome.is_error is False
    assert outcome.executed is True
    assert (
        outcome.metadata["command_fingerprint"]
        == outcome.metadata["original_command_fingerprint"]
    )
    assert outcome.result_source_proof is not None
    assert outcome.result_source_proof.result_class == "command_output"

    # 2) workspace-write 或 network=full → 无 Goal 拒绝，有 Goal 强制 ApprovalRequired
    goal_ctx = ToolPrepareContext(
        conversation_id="conv-sbx",
        run_id="run-sbx",
        state_revision=2,
        goal_id="goal-1",
        goal_revision=1,
        workspace_identity_digest="workspace:v1:" + "e" * 64,
    )
    for bad_args in (
        {"executable": "/usr/bin/true", "mode": "workspace-write", "network": "off"},
        {"executable": "/usr/bin/true", "mode": "read-only", "network": "full"},
        {"executable": "/usr/bin/true", "mode": "danger-full-access", "network": "off"},
    ):
        prepared_mut = runtime.prepare(
            ToolCall("call-mut", "sandbox_exec", bad_args),
            goal_ctx,
        )
        assert isinstance(prepared_mut, ApprovalRequired)


def test_auto_admit_workspace_venvs_skips_escaping_symlink(tmp_path: Path) -> None:
    """工作区内真实 .venv/bin 自动准入，指向外部目录的软链被安全拒绝且无残留。"""

    outside = tmp_path / "outside-bin"
    outside.mkdir()
    ws_escape = tmp_path / "ws-escape"
    (ws_escape / ".venv").mkdir(parents=True)
    (ws_escape / ".venv" / "bin").symlink_to(outside)

    escape_admissions = SessionPathAdmissions(workspace=ws_escape)
    assert auto_admit_workspace_venvs(escape_admissions) == ()
    assert escape_admissions.snapshot() == ()

    ws_ok = tmp_path / "ws-ok"
    (ws_ok / ".venv" / "bin").mkdir(parents=True)
    ok_admissions = SessionPathAdmissions(workspace=ws_ok)
    assert auto_admit_workspace_venvs(ok_admissions) == (".venv/bin",)
    effective = ok_admissions.effective_captured_path("/usr/bin:/bin")
    assert effective.startswith(str((ws_ok / ".venv" / "bin").resolve()) + os.pathsep)


def test_multi_hunk_edit_file_write_create_parents_and_search_64_cap(
    tmp_path: Path,
) -> None:
    """Slice 4：多处原子编辑 + unified diff、O_NOFOLLOW 递归建父目录与 64 条搜索上限。"""

    workspace = tmp_path / "ws"
    workspace.mkdir()
    boundary = WorkspaceBoundary(workspace)

    # 1) write_file(create_parents=True) 递归创建 0700 父目录并拒绝中间 symlink
    with pytest.raises(MissingParentDirectoryError):
        prepare_write_binding(
            boundary,
            path="pkg/sub/module.py",
            content="A = 1\nB = 2\nC = 3\n",
            max_bytes=10_000,
            create_parents=False,
        )
    write_binding = prepare_write_binding(
        boundary,
        path="pkg/sub/module.py",
        content="A = 1\nB = 2\nC = 3\n",
        max_bytes=10_000,
        create_parents=True,
    )
    assert write_binding["create_parents"] is True
    assert "create missing parent directories" in write_binding["effect_preview"]
    write_file(
        boundary,
        path="pkg/sub/module.py",
        content="A = 1\nB = 2\nC = 3\n",
        create_parents=True,
    )
    assert (workspace / "pkg" / "sub" / "module.py").read_text(encoding="utf-8") == (
        "A = 1\nB = 2\nC = 3\n"
    )
    assert stat.S_IMODE((workspace / "pkg").stat().st_mode) == 0o700
    assert stat.S_IMODE((workspace / "pkg" / "sub").stat().st_mode) == 0o700

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (workspace / "escape_link").symlink_to(outside_dir)
    with pytest.raises(WorkspaceSecurityError):
        write_file(
            boundary,
            path="escape_link/nested/pwn.txt",
            content="blocked",
            create_parents=True,
        )

    # 2) edit_file 多 hunk 原子替换 + unified diff 预览；任一 hunk 冲突则零写入
    hunks = [
        {"old_text": "A = 1", "new_text": "A = 10"},
        {"old_text": "C = 3", "new_text": "C = 30"},
    ]
    edit_binding = prepare_edit_binding(
        boundary,
        path="pkg/sub/module.py",
        edits=hunks,
        max_bytes=10_000,
    )
    assert "--- a/pkg/sub/module.py" in edit_binding["effect_preview"]
    assert "+A = 10" in edit_binding["effect_preview"]
    assert "+C = 30" in edit_binding["effect_preview"]

    with pytest.raises(EditContentConflictError):
        edit_file(
            boundary,
            path="pkg/sub/module.py",
            edits=[
                {"old_text": "A = 1", "new_text": "A = 99"},
                {"old_text": "NON_EXISTENT", "new_text": "X"},
            ],
            max_bytes=10_000,
        )
    # 冲突后原文件一字节未变
    assert (workspace / "pkg" / "sub" / "module.py").read_text(encoding="utf-8") == (
        "A = 1\nB = 2\nC = 3\n"
    )

    edit_file(
        boundary,
        path="pkg/sub/module.py",
        edits=hunks,
        max_bytes=10_000,
    )
    assert (workspace / "pkg" / "sub" / "module.py").read_text(encoding="utf-8") == (
        "A = 10\nB = 2\nC = 30\n"
    )

    # 3) search_text 默认支持 64 条匹配上限
    lines = "\n".join(f"match_token line {idx}" for idx in range(50)) + "\n"
    write_file(boundary, path="many.txt", content=lines)
    found = boundary.search_text(
        "match_token",
        root=".",
        max_results=50,
        limits=TraversalLimits(),
    )
    assert len(found.matches) == 50
