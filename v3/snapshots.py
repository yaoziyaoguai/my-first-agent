"""Git 影子快照引擎（Git Shadow Snapshots）— 毫秒级全工作区快照与零污染一键 `/undo`。

实现原理：
- 在会话状态目录下维护独立的 bare Git 对象库（`<state_dir>/shadow.git`），通过环境变量
  `GIT_DIR` + `GIT_WORK_TREE=<workspace>` + `GIT_INDEX_FILE` 驱动原生 `git` C 二进制：
  1. 绝不触碰用户真实的 `.git/index`、`HEAD`、staged 暂存区或分支历史；
  2. 即使目标目录还不是 Git 仓库，也同样能拍快照与毫秒级回滚；
  3. 自动排除 `.git`、`.venv`、`node_modules`、`__pycache__` 及 `.env*`/私钥，避免秘密入库。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_SHADOW_EXCLUDES = (
    ".git",
    ".git/**",
    ".venv",
    ".venv/**",
    "venv",
    "venv/**",
    "node_modules",
    "node_modules/**",
    "__pycache__",
    "**/__pycache__/**",
    ".pytest_cache",
    ".pytest_cache/**",
    ".ruff_cache",
    ".ruff_cache/**",
    ".mypy_cache",
    ".mypy_cache/**",
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
)


@dataclass(frozen=True, slots=True)
class SnapshotRecord:
    snapshot_id: str
    tree_oid: str
    label: str
    created_at: str
    elapsed_ms: float


class GitShadowSnapshots:
    """独立于用户 `.git` 索引的工作区影子树快照管理器。"""

    def __init__(self, workspace: Path, *, state_dir: Path) -> None:
        self.workspace = Path(workspace).resolve(strict=True)
        self.state_dir = Path(state_dir).resolve(strict=False)
        self.shadow_git_dir = self.state_dir / "shadow.git"
        self.index_path = self.state_dir / "shadow.index"
        self._git_bin = shutil.which("git")
        self._records: list[SnapshotRecord] = []
        self._initialized = False

    @property
    def available(self) -> bool:
        return self._git_bin is not None

    @property
    def records(self) -> tuple[SnapshotRecord, ...]:
        return tuple(self._records)

    def load_records(self, records: list[SnapshotRecord]) -> None:
        self._records = list(records)

    def _ensure_repo(self) -> bool:
        if self._git_bin is None:
            return False
        if self._initialized and self.shadow_git_dir.is_dir():
            return True
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not (self.shadow_git_dir / "HEAD").is_file():
            subprocess.run(
                [self._git_bin, "init", "--bare", "--quiet", str(self.shadow_git_dir)],
                check=True,
                capture_output=True,
            )
        info_dir = self.shadow_git_dir / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        (info_dir / "exclude").write_text("\n".join(_SHADOW_EXCLUDES) + "\n", encoding="utf-8")
        self._initialized = True
        return True

    def _git_env(self, *, index_file: Path | None = None) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.state_dir),
            "GIT_DIR": str(self.shadow_git_dir),
            "GIT_WORK_TREE": str(self.workspace),
            "GIT_INDEX_FILE": str(index_file or self.index_path),
            "GIT_CONFIG_NOSYSTEM": "1",
            "LC_ALL": "C",
        }

    def _run_git(
        self,
        args: list[str],
        *,
        index_file: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        assert self._git_bin is not None
        return subprocess.run(
            [self._git_bin, *args],
            cwd=str(self.workspace),
            env=self._git_env(index_file=index_file),
            text=True,
            capture_output=True,
            check=True,
        )

    def _write_current_tree(self, *, index_file: Path | None = None) -> str:
        self._run_git(["add", "-A", "--", "."], index_file=index_file)
        res = self._run_git(["write-tree"], index_file=index_file)
        return res.stdout.strip()

    def capture(self, label: str) -> SnapshotRecord | None:
        if not self._ensure_repo():
            return None
        started = time.perf_counter()
        tree_oid = self._write_current_tree()
        snap_id = f"snap-{len(self._records) + 1}"
        record = SnapshotRecord(
            snapshot_id=snap_id,
            tree_oid=tree_oid,
            label=label[:120],
            created_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )
        self._records.append(record)
        return record

    def diff(self, snapshot_id: str | None = None) -> str:
        if not self._records or not self._ensure_repo():
            return "No snapshots recorded in this session yet."
        target = self._resolve(snapshot_id)
        scratch_index = self.state_dir / "shadow-diff.index"
        if self.index_path.is_file():
            shutil.copy2(self.index_path, scratch_index)
        try:
            current_tree = self._write_current_tree(index_file=scratch_index)
            if current_tree == target.tree_oid:
                return f"Working tree matches {target.snapshot_id} ({target.label}) — no changes."
            proc = self._run_git(
                ["diff-tree", "-p", "--stat", "-r", target.tree_oid, current_tree],
                index_file=scratch_index,
            )
            return proc.stdout.strip()
        finally:
            scratch_index.unlink(missing_ok=True)

    def restore(self, snapshot_id: str | None = None) -> tuple[SnapshotRecord, list[str]]:
        """将工作区精确回滚到指定快照（默认回滚最近一次任务前快照），并清理快照后新增的文件。"""

        if not self._records or not self._ensure_repo():
            raise ValueError("no snapshot available to restore")
        target = self._resolve(snapshot_id)
        current_tree = self._write_current_tree()

        target_files = set(
            self._run_git(["ls-tree", "-r", "--name-only", target.tree_oid]).stdout.splitlines()
        )
        current_files = set(
            self._run_git(["ls-tree", "-r", "--name-only", current_tree]).stdout.splitlines()
        )
        added_since = sorted(current_files - target_files)

        # 先把目标快照树检出覆盖所有被修改或被删的文件
        self._run_git(["read-tree", target.tree_oid])
        self._run_git(["checkout-index", "-a", "-f"])

        # 再安全删除快照之后新创建的文件，并顺带清理变空的子目录
        removed: list[str] = []
        for rel in added_since:
            candidate = (self.workspace / rel).resolve(strict=False)
            if candidate.is_relative_to(self.workspace) and (
                candidate.is_file() or candidate.is_symlink()
            ):
                candidate.unlink(missing_ok=True)
                removed.append(rel)
                parent = candidate.parent
                while parent != self.workspace and parent.is_dir():
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent

        return target, removed

    def _resolve(self, snapshot_id: str | None) -> SnapshotRecord:
        if snapshot_id is None:
            return self._records[-1]
        for item in reversed(self._records):
            if item.snapshot_id == snapshot_id:
                return item
        raise ValueError(f"unknown snapshot_id: {snapshot_id!r}")
