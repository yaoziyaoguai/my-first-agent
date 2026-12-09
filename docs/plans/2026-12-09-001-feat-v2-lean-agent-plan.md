# 2026-12-09-001 feat: v2 lean everyday agent — 内核减负、一键会话信任、Seatbelt 只读免批与高带宽工具

## 背景与目标

`v1.0.0`（`main` @ `185c2f8`）已经建立了可靠的内核底线：唯一 `AgentRuntime.run_turn` 循环、CAS checkpoint、macOS Seatbelt 原生隔离、进程组确定性回收与基于原始持久化事实的 `ClosedEvidenceRegistry`。但在真实日常编码与本机任务中，上层交互协议存在严重摩擦：

1. **四连弹外发披露陷阱**：Turn 1 因隐藏全部工具（`exposed_tools = ()`）铸造空绑定 `s` 许可 → Turn 2 建立 Goal 暴露工具集立即触发 `grant_structure_drifted` 二次弹窗 → Turn 3 首次读文件触发三次弹窗（升 `r` 读许可）→ Turn 4 首次跑测试输出触发四次弹窗（升 `r` 命令许可），且 32 次发送上限在中等任务中途即耗尽。
2. **Turn 1 失明与先验盲填契约**：`intent_decision_pending` 在 Turn 1 屏蔽全部只读工具，一旦通过 `begin_answer` 读取工作区又永久关闭当轮 `goal_proposal` 窗口，迫使模型在未看一眼目录结构前盲猜 `targets` 与 `proposed_criteria`；同时 `DEFAULT_PRIVATE_ROOTS` 默认隐藏了 `config`、`pytest.ini`、`CLAUDE.md`、`workspace`、`skills` 等常规工程路径。
3. **Seatbelt 隔离红利未释放**：即使命令运行在 `mode="read-only"`、`network="off"` 的 macOS Seatbelt 强隔离沙箱下，仍要求逐次人工审批；工作区已存在 `.venv/bin` 时仍需每次手动 `/env-path .venv/bin`。
4. **低带宽工具与冗长提示词**：`write_file` 遇到不存在的子目录直接拒绝（迫使逐层 `make_directory` 逐层审批），`edit_file` 仅支持单处替换，`search_text` 上限仅 16 条，`EVERYDAY_SYSTEM_POLICY` 近 1,200 词的协议防呆规则挤占模型推理注意力。

本计划在 `feat/v2-lean-agent` 分支上实施四个正交深模块切片，**保持四大内核不变量与全部 4,362 条既有契约测试 100% 向后兼容**（保留 `--legacy-policy` 与 `--strict-private-roots` 开关），把一次典型编码修复任务的人工打断从 **7–9 次降至 1–2 次**，轮次压缩 50% 以上。

## 保留的内核不变量

- `AgentRuntime.run_turn` 仍是唯一模型/工具循环与状态变更入口（`test_single_loop_static.py`、`test_cutover_absence.py` 保持全绿）。
- 模块单向依赖 DAG 与显式 `execution_authority` 必填约束保持不变（`test_dependency_dag.py`、`test_explicit_execution_authority.py`、`test_017_sandbox_boundary.py` 保持全绿）。
- 所有写操作、可写/联网进程执行仍经过 exact approval、`EXECUTING` CAS checkpoint 与 unknown-outcome human recovery。
- 凭据只由环境变量在组合根注入内存，`.env*`、私钥、凭据文件与 `$HOME` 隐私根维持硬拒绝。

## Slice 1 — 一键工作区会话信任（`w`）与常规工程路径默认可见

### 1.1 静态工具集钉死与一键工作区会话许可（`w`）
- **修改点**：
  - `agent/runtime/context.py`：在 `open_discovery=True` 下，`_consent_scope` 绑定组合期静态注入的完整 `tools` 定义集合（反映本次会话真实挂载的能力边界），不再因 Turn 1 只读探索与 Turn 2 Goal 执行的阶段切换触发 `grant_structure_drifted` 假阳性重问；同时支持同一次 run 内从无 Goal 开放探索平滑过渡到 `Goal(revision=1)` 的 `ProviderFileSourceProofV1` 延续。
  - `agent/runtime/contracts.py`、`agent/runtime/provider_consent.py`、`agent/runtime/state.py`、`agent/cli/actions.py`、`agent/cli/app.py`、`agent/cli/render.py`：
    - 保持原有 `y` / `s` / `r` / `n` 键位与 32 次 / 60 分钟旧契约不变，新增显式工作区会话信任键位 `w`（`GrantProviderWorkspaceSessionConsent` → `CONSENT_PROFILE_WORKSPACE_SESSION = "workspace_session_v1"`，`WORKSPACE_SESSION_MAX_USES = 256`、`WORKSPACE_SESSION_TTL_SECONDS = 28_800`）。
    - 用户在 Turn 1 披露提示按一次 `w`，即授予绑定当前工作区身份、覆盖常规对话 + Runtime 铸造 `ProviderFileSourceProofV1` 的工作区读摘录与已验证命令输出的工作区会话许可；遇到无 proof 的外部不可复用新来源仍逐次如实披露。

### 1.2 默认开放常规项目工程路径
- **修改点**：
  - `agent/tools/path_safety.py`、`main.py`：保留 `DEFAULT_PRIVATE_ROOTS` 默认安全常量不变，新增 `DEFAULT_ORDINARY_PROJECT_PATHS = ("config", "workspace", "skills", "pytest.ini", "CLAUDE.md")` 与 `default_ordinary_project_paths(workspace, private_paths)`，在 CLI 启动期自动预准入与当前私有运行时路径无冲突的普通项目路径（可通过 `--strict-private-roots` 切回严格隐藏）。任何包含 `.env`、`secret`、`credential`、`token`、私钥后缀的子路径仍由 `is_intrinsically_sensitive_component` 逐级硬拦截。

## Slice 2 — Turn 1 开放探索、工作区自动快照与精简策略

### 2.1 先探索后建 Goal（`open_discovery`）
- **修改点**：
  - `agent/runtime/contracts.py`、`agent/runtime/context.py`、`agent/runtime/context_control.py`、`agent/runtime/state.py`：
    - `GoalBootstrap` 新增 `allow_workspace_discovery: bool = False`；`contracts.py` 新增 `non_workspace_source_result_since_latest_user(state)`。
    - `KernelContextManager(..., open_discovery=True)` 在 `intent_decision_pending` 阶段直接暴露全部非确认类 `SideEffectClass.READ_ONLY` 工具（以及只读 Seatbelt 已就绪时的 `sandbox_exec`），并在同轮上下文投影中保留当前 run 的 `TOOL_CALLS` / `TOOL_RESULT` 事实。
    - 工作区只读探索（`WORKSPACE_PATH` / `WORKSPACE_EXCERPT`）不再锁死当轮 `goal_proposal` 窗口，而外部 Web / 历史会话来源仍保持关闭窗口防提权。模型可先并行读代码定位真实路径，再直接 `direct_response` 回答，或以精确 `targets` 提交 `goal_proposal`。

### 2.2 自动注入有界工作区环境快照与 `LEAN_V2_SYSTEM_POLICY`
- **修改点**：
  - `main.py`：保留 `EVERYDAY_SYSTEM_POLICY` 供 `--legacy-policy` 与历史参考测试使用；默认启用精简高信噪比的 `LEAN_V2_SYSTEM_POLICY`，并通过 `build_workspace_orientation_summary(...)` 在 `system_policy` 尾部注入经 `WorkspaceBoundary` 过滤的轻量工作区快照（当前 git 分支、自动准入的 `.venv/bin`、Seatbelt 只读免批状态、顶层可见条目及有界根目录 `AGENTS.md` 摘要）。

## Slice 3 — Seatbelt 只读沙箱零审批直通与 `.venv` 自动就绪

### 3.1 `sandbox_exec(mode="read-only", network="off")` 免审批直通
- **修改点**：
  - `agent/sandbox/tools.py`、`agent/sandbox/shell.py`、`agent/runtime/tools.py`、`agent/runtime/loop.py`、`agent/runtime/state.py`、`agent/composition.py`：
    - `build_sandbox_resources(..., auto_allow_readonly=True)` 在宿主 `SeatbeltConfiner.qualify().available` 为真时为 `sandbox_exec` 挂载 `_ReadOnlySeatbeltSandboxPolicy(seatbelt_ready=True)`：仅当 `sandbox_mode == "read-only"` 且 `sandbox_network == "off"` 时返回 `PolicyDecision.ALLOW`。
    - `KernelToolRuntime.prepare` / `_sandbox_outcome` 与 `state.mark_executing` 支持为该策略放行的只读沙箱调用自动签发单次绑定命令指纹与策略摘要的瞬时租约（`sandbox-readonly-auto:<tool_call_id>`），完整保留 `EXECUTING` CAS checkpoint、Seatbelt 强隔离执行、`SandboxReceiptV1` 回执铸造、`admit_sandbox_receipt_criterion` 验证采信与 `ResultSourceKind.WORKSPACE_COMMAND` 来源证明铸造。
    - 任何 `workspace-write`、`danger-full-access`、`network="full"` 或 `shell_exec` 保持 `PolicyDecision.REQUIRE_APPROVAL` 逐笔审批；Seatbelt 不可用时保持 fail-closed。

### 3.2 工作区 `.venv/bin` 自动探测与沙箱 PATH 同步
- **修改点**：
  - `agent/process/preparation.py`、`agent/sandbox/tools.py`、`agent/sandbox/shell.py`、`main.py`：新增 `auto_admit_workspace_venvs(session_path_admissions)`，自动校验并准入工作区内不越界的 `.venv/bin` / `venv/bin`，并将 `session_path_admissions` 同步接入 `local_process`、`sandbox_exec` 与 `shell_exec`。

## Slice 4 — 高带宽文件编辑、递归落盘与搜索扩容

- **修改点**：
  - `agent/tools/edit.py`、`agent/tools/file_ops.py`：`edit_file` 同时兼容单处 `old_text` + `new_text`（保留原有预览格式）与多处不重叠 `edits: [{"old_text": ..., "new_text": ...}]`（一次性内存校验 + 逆序偏移替换 + `atomic_replace` 原子落盘 + `unified_diff` 紧凑审批预览，任一 hunk 失配或重叠零写入报错）。
  - `agent/tools/path_safety.py`、`agent/tools/write.py`、`agent/tools/file_ops.py`：`write_file` 新增可选 `create_parents: bool = False`，基于 `dir_fd` + `O_NOFOLLOW` 逐级校验祖先并创建 `0700` 父目录，拒绝任何中间 symlink、非目录冲突或受保护路径。
  - `agent/tools/path_safety.py`、`agent/tools/file_ops.py`、`main.py`：`TraversalLimits.max_matches` 与 `DEFAULT_SEARCH_MATCH_LIMIT` 从 `16` 提升至 `64`；默认 `ContextLimits.max_tool_result_chars` 从 `8,000` 提升至 `24,000`。

## 验证门禁

```bash
git diff --check
.venv/bin/ruff check .
.venv/bin/python -m pytest -q -rx
```
