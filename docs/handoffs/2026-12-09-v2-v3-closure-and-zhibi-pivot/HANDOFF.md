# 2026-12-09 收尾与下一代独立新仓交接归档（v2 减负 / v3 探索 / Zhibi 执笔工作台定稿）

## 1. 本分支在 `my-first-agent` 的收尾定位

`main` 分支（`185c2f8`）继续保持 `v1.0.0` 冻结收官基线不变。本分支 `feat/v2-lean-agent` 作为 `my-first-agent` 演进探索的完整收官归档，沉淀了三部分成果：

1. **v2 向后兼容日用减负（`agent/`、`main.py`、`tests/kernel/test_v2_lean_agent.py`）**
   - 在不破坏 `AgentRuntime.run_turn` 单循环、模块依赖 DAG、写操作精确审批与 CAS checkpoint 四大内核不变量的前提下，落地一键工作区会话信任（`w`）、常规工程路径默认可见、Turn 1 开放只读探索（`open_discovery`）、`sandbox_exec(mode="read-only", network="off")` 免批直通、`.venv/bin` 自动探测，以及多处原子替换 `edit_file` 与 `write_file(create_parents=True)`。
   - 完整设计见 [`docs/plans/2026-12-09-001-feat-v2-lean-agent-plan.md`](../../plans/2026-12-09-001-feat-v2-lean-agent-plan.md)。
2. **v3 纯净微内核与长篇文学领域模型验证（`v3/`、`tests/v3/`）**
   - 以约 4,780 行零历史包袱 Python 原型验证了精简版执行引擎，以及面向长篇连载小说的**时间轴账本（`novel_ledger.py`）、一致性审校器（`novel_critic.py`）、叙事流水线（`novel_engine.py`）与稿件导出（`novel_export.py`）**核心领域闭环。
3. **下一代独立产品「执笔 Zhibi」高保真交互原型与架构定稿（[`docs/prototypes/zhibi-studio-prototype.html`](../../prototypes/zhibi-studio-prototype.html)）**
   - 完成 2026 国内外市场调研、技术路线审计与单文件零依赖可点击桌面工作台原型，确立**脱离本 Python 仓库、另开纯血 Rust + Tauri v2 独立新仓**的正式工程路线。

## 2. 下一代新仓（代号：`zhibi`）已拍板核心决策清单

新仓库初始化时直接承接以下已确认决策，无需重新发散讨论：

### 2.1 产品与创作工作流定位
- **拒绝纯手敲慢速 Copilot，也拒绝被网文平台严打封禁的“一键生 50 章 Autopilot”**。
- 采用 **Scene-Beat（场景节拍半自动驱动）+ 双模型异步解耦** 工作流：
  1. 作者在每章顶部输入 3–5 行**场景节拍卡（Scene Beats）**把控剧情方向盘（零前置填表即可开写，老作者支持拖入旧稿逆向建档）；
  2. Rust 内核毫秒级识别角色/道具别名并按**当前章节号切片折叠时间轴状态**，拼装透明可控的确定性上下文；
  3. **主力文笔模型（Writer）**专注流式起草高质量正文与 `Cmd+K` 原位精修（绝不强迫写正文的模型顺带输出 JSON 变更表）；
  4. 定稿封章时触发**防吃书硬门禁 + 防平台低质 AI 水文软门禁**（所有警告支持原位词级红绿 Diff 修复或一键忽略），并由**后台轻量快模型（Auditor）**异步提取本章状态变更补丁，经作者打勾确认后写入时间轴快照。

### 2.2 技术栈与深模块边界
- **桌面外壳与画布**：**Tauri v2 + React 19 + TypeScript + Tailwind CSS + CodeMirror 6**（定制为纯文本 UTF-8 字符偏移与 Rust 1:1 对齐的文学排版画布，承载实体微光胶囊、分级波浪线、流式续写与词级内联 Diff）。
- **Agent Harness 策略**：底层多模型协议与流式传输站在 Rust 社区 **`rig-core`** 肩膀上；上层叙事上下文组装与门禁状态机 **100% 自研薄内核**，不寄生于任何通用重型 Agent/Plugin Harness。
- **存储与检索**：单书对应一个便携目录（**`rusqlite` `bundled + fts5` WAL 主库** + 实时同步镜像的 `manuscript/vol-XX/ch-XXX.md` 文件，`blake3` 哈希检测外部编辑器改动并走 Diff 合并）；版本快照采用 `scene_revisions` 表 + 纯 Rust **`similar`** 字词级差分库，零 `libgit2` C 依赖。
- **后端 4 个深模块（Workspace 结构）**：
  - `crates/zhibi-core`：`Vault`（SQLite 事务、时间轴 `effective_chapter <= N - 1` 折叠切片、FTS5 全文检索、`.md` 镜像）+ `Scanner`（`aho-corasick` 别名与 AI 套话微秒级双自动机、`similar` 词级 Diff）。
  - `crates/zhibi-intel`：`ContextAssembler`（纯函数 Token 预算分层裁剪器）+ `Pipeline`（跨过唯一 `ModelGateway` Trait 接缝：生产挂 `RigGateway`，测试挂离线 `FakeGateway`）。
  - `apps/desktop`：`src/` 前端三栏工作台 + `src-tauri/` 薄 IPC 命令桥接与 macOS Keychain 密钥存储。

## 3. 新仓启动首个里程碑（Milestone 1）建议顺序

新仓库创建并接入后，按以下顺序自底向上交付可验证增量：
1. **M1 — `zhibi-core` 纯离线内核与全套 `cargo test`**：建好 SQLite Schema（`scenes`、`scene_revisions`、`codex_entries`、`codex_progressions`、`foreshadows`、`scenes_fts`）、时间轴章节折叠查询、`.md` 原子镜像与 `blake3` 外部变更检测、`aho-corasick` 扫描器与 `similar` 词级 Diff。
2. **M2 — `zhibi-intel` 确定性上下文组装与双模型流水线**：实现 `ContextAssembler` Token 账单裁剪、`ModelGateway`（`FakeGateway` 全链路离线集成测试 + `RigGateway` 真实 BYOK 流式接入）与封章状态补丁提取。
3. **M3 — `apps/desktop` Tauri v2 + CodeMirror 6 三栏工作台联调**：将 `docs/prototypes/zhibi-studio-prototype.html` 的完整交互 1:1 落地为真实桌面端应用并打包本地 `.app` / `.dmg` 验证。
