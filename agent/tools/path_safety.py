"""Descriptor-relative workspace boundary for the Kernel file tools."""

from __future__ import annotations

import hashlib
import heapq
import os
import stat
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


class WorkspaceSecurityError(RuntimeError):
    pass


class MissingParentDirectoryError(WorkspaceSecurityError):
    """目标的某一级父目录不存在；与 symlink/权限拒绝保持不同分类。"""


# P7（2026-10-24）：敏感名单与判定上移到 contracts 的唯一权威源；
# 此处保留私有别名，模块内既有调用点不变。
from agent.runtime.contracts import (  # noqa: E402
    is_intrinsically_sensitive_component as _is_intrinsically_sensitive_component,
)

PROJECT_PATH_EXCEPTION_ROOTS = frozenset(
    {"config", "workspace", "memory", "skills", "pytest.ini", "claude.md"}
)

# v2 默认向编码/任务工具开放的普通项目路径（排除承载持久化记忆库的 memory，且若与
# 实际配置的 private runtime 路径重叠则自动跳过）。
DEFAULT_ORDINARY_PROJECT_PATHS = (
    "config",
    "workspace",
    "skills",
    "pytest.ini",
    "CLAUDE.md",
)


def default_ordinary_project_paths(
    workspace: Path,
    private_paths: Iterable[Path | str | None] = (),
) -> tuple[str, ...]:
    """计算与当前 private runtime 路径无冲突的默认可见普通项目路径。"""

    resolved_workspace = Path(workspace).resolve(strict=False)
    admitted: list[str] = []
    for raw in DEFAULT_ORDINARY_PROJECT_PATHS:
        normalized = validate_project_paths((raw,))
        try:
            reject_project_path_overlap(normalized, private_paths, resolved_workspace)
        except ValueError:
            continue
        admitted.append(raw)
    return tuple(admitted)


def validate_project_paths(project_paths: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    """校验 operator 提供的普通保留路径例外，并返回大小写无关的组件。"""

    return tuple(_normalize_project_path(path) for path in project_paths)


def _normalize_project_path(raw_path: str) -> tuple[str, ...]:
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or any(not character.isprintable() for character in raw_path)
        or any(character in raw_path for character in "*?[]")
    ):
        raise WorkspaceSecurityError("project path exception is malformed")
    path = PurePosixPath(raw_path)
    parts = tuple(part for part in path.parts if part)
    if (
        path.is_absolute()
        or parts in {(), (".",)}
        or any(part in {".", ".."} for part in parts)
        or parts[0].casefold() not in PROJECT_PATH_EXCEPTION_ROOTS
        or any(_is_intrinsically_sensitive_component(part.casefold()) for part in parts)
    ):
        raise WorkspaceSecurityError("project path exception is not admitted")
    return tuple(part.casefold() for part in parts)


def reject_project_path_overlap(
    admitted: tuple[tuple[str, ...], ...],
    private_paths: Iterable[Path | str | None],
    workspace: Path,
) -> None:
    """拒绝与 private runtime 路径双向前缀重叠的 project-path 准入。

    启动期旗标校验（main）与会话内 /project-path 准入共用同一规则：private
    输入相对 workspace 解析后按 casefold 组件做双向前缀判定，任一方向重叠即
    抛 ValueError；workspace 外的 private 路径不触发。
    """

    for private_input in private_paths:
        if private_input is None:
            continue
        candidate = Path(private_input).resolve(strict=False)
        try:
            relative = candidate.relative_to(workspace)
        except ValueError:
            continue
        parts = tuple(part.casefold() for part in relative.parts)
        if any(
            parts[: len(project_path)] == project_path
            or project_path[: len(parts)] == parts
            for project_path in admitted
        ):
            raise ValueError(
                "--project-path overlaps a configured private runtime path."
            )


class ProjectPathAdmissions:
    """会话内 operator 授权的保留路径准入表（/project-path 的单一变更点）。

    只放宽文件工具的读可见性，与启动期 --project-path 旗标完全同边界：不改
    sandbox/local_process/managed web 边界，不写 checkpoint 或 durable state。
    单一 REPL 线程访问假设；不持久化（与旗标的 for-this-start 语义对称，
    重启即回启动期集合）。
    """

    def __init__(
        self,
        paths: tuple[str, ...] = (),
        *,
        reject_overlap: Callable[[tuple[tuple[str, ...], ...]], None] | None = None,
    ) -> None:
        self._admitted = validate_project_paths(paths)
        self._reject_overlap = reject_overlap

    def admit(self, raw_path: str) -> None:
        parts = validate_project_paths((raw_path,))[0]
        if any(parts == admitted for admitted in self._admitted):
            return
        updated = self._admitted + (parts,)
        if self._reject_overlap is not None:
            # 拒绝抛出时 updated 尚未提交：准入表不得留下被拒绝的路径。
            self._reject_overlap(updated)
        self._admitted = updated

    def snapshot(self) -> tuple[tuple[str, ...], ...]:
        return self._admitted


@dataclass(frozen=True, slots=True)
class TraversalLimits:
    max_scan_entries: int = 5_000
    max_opened_files: int = 200
    max_total_bytes: int = 2_000_000
    max_single_file_bytes: int = 200_000
    max_depth: int = 12
    max_matches: int = 64
    max_snippet_chars: int = 600
    deadline_seconds: float = 5.0

    def __post_init__(self) -> None:
        integer_limits = (
            self.max_scan_entries,
            self.max_opened_files,
            self.max_total_bytes,
            self.max_single_file_bytes,
            self.max_depth,
            self.max_matches,
            self.max_snippet_chars,
        )
        if any(
            not isinstance(value, int) or isinstance(value, bool) or value < 1
            for value in integer_limits
        ) or self.deadline_seconds <= 0:
            raise ValueError("workspace traversal limits must be positive")


@dataclass(frozen=True, slots=True)
class WorkspaceDocument:
    path: str
    content: str
    encoding: str
    content_digest: str
    snapshot_digest: str
    observed_at: str


@dataclass(frozen=True, slots=True)
class DirectoryListing:
    path: str
    entries: tuple[str, ...]
    truncated: bool
    truncation_reason: str | None
    snapshot_digest: str


@dataclass(frozen=True, slots=True)
class PathMatch:
    path: str
    kind: str
    snapshot_digest: str
    observed_at: str


@dataclass(frozen=True, slots=True)
class TextMatch:
    path: str
    line: int
    snippet: str
    encoding: str
    content_digest: str
    snapshot_digest: str
    observed_at: str
    truncated: bool


@dataclass(frozen=True, slots=True)
class WorkspaceSearchResult:
    matches: tuple[PathMatch | TextMatch, ...]
    truncated: bool
    truncation_reason: str | None
    scanned_entries: int
    opened_files: int
    total_bytes: int
    snapshot_digest: str


@dataclass(frozen=True, slots=True)
class FileChunk:
    path: str
    start_line: int
    end_line: int
    content: str
    encoding: str
    truncated: bool
    content_digest: str
    original_content_digest: str
    snapshot_digest: str
    observed_at: str


@dataclass(slots=True)
class _TraversalBudget:
    limits: TraversalLimits
    deadline: float
    scanned_entries: int = 0
    opened_files: int = 0
    total_bytes: int = 0
    reason: str | None = None

    def stop(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason


class WorkspaceBoundary:
    def __init__(
        self,
        root: Path,
        *,
        protected_paths: tuple[Path, ...] = (),
        private_roots: tuple[str, ...] = (),
        project_paths: tuple[str, ...] = (),
        project_path_admissions: ProjectPathAdmissions | None = None,
    ) -> None:
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise WorkspaceSecurityError("required POSIX no-follow flags are unavailable")
        self.root = Path(root).absolute()
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise WorkspaceSecurityError("workspace root must be a real directory")
        self._root_identity = (info.st_dev, info.st_ino)
        self._protected_identities: set[tuple[int, int]] = set()
        self._private_roots = frozenset(private_roots)
        self._private_roots_folded = frozenset(name.casefold() for name in private_roots)
        self._project_paths = validate_project_paths(project_paths)
        # 注入准入表时逐次查询 snapshot()（会话内 /project-path 可加宽）；
        # 未注入则维持静态 _project_paths，既有调用方/测试零扰动。
        self._project_path_admissions = project_path_admissions
        for path in protected_paths:
            protected = Path(path).absolute()
            if protected == self.root or protected.is_relative_to(self.root):
                raise WorkspaceSecurityError("protected state must remain outside the workspace")
            try:
                protected_info = protected.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(protected_info.st_mode):
                raise WorkspaceSecurityError("protected state path must not be a symlink")
            self._protected_identities.add((protected_info.st_dev, protected_info.st_ino))

    def validate_relative(
        self,
        raw_path: str,
        *,
        allow_root: bool = False,
        allow_project_ancestor: bool = False,
    ) -> tuple[str, ...]:
        if not isinstance(raw_path, str) or any(
            not character.isprintable() for character in raw_path
        ):
            raise WorkspaceSecurityError("path must be a plain relative string")
        path = PurePosixPath(raw_path)
        if path.is_absolute():
            raise WorkspaceSecurityError("absolute paths are outside the workspace grant")
        parts = tuple(part for part in path.parts if part not in {""})
        if parts in {(), (".",)}:
            if allow_root:
                return ()
            raise WorkspaceSecurityError("path must name a workspace entry")
        if any(part in {".", ".."} for part in parts):
            raise WorkspaceSecurityError("path traversal is not allowed")
        if self._is_sensitive(parts, allow_project_ancestor=allow_project_ancestor):
            raise WorkspaceSecurityError("sensitive path class is denied")
        return parts

    def inspect_readable(self, raw_path: str) -> None:
        parts = self.validate_relative(raw_path)
        with self._open_parent(parts) as (parent_fd, name):
            fd = self._open_regular(parent_fd, name)
            os.close(fd)

    def inspect_directory(self, raw_path: str) -> None:
        parts = self.validate_relative(
            raw_path,
            allow_root=True,
            allow_project_ancestor=True,
        )
        fd = self._open_directory_parts(parts)
        os.close(fd)

    def read_source_identity(
        self,
        raw_path: str,
        *,
        allow_root: bool = False,
        allow_project_ancestor: bool = False,
    ) -> dict[str, str]:
        """读/列/搜结果的稳定来源身份：规范化相对路径及其 digest。

        digest 公式与 inspect_mutation 的 target_digest 一致（路径身份，非
        内容），供 KernelToolRuntime 铸造 ProviderFileSourceProofV1；根目录以
        "." 表示（proof 的 normalized_target 不得为空）。
        """

        parts = self.validate_relative(
            raw_path,
            allow_root=allow_root,
            allow_project_ancestor=allow_project_ancestor,
        )
        target = "/".join(parts) or "."
        return {"consent_target": target, "target_digest": _sha256(target.encode())}

    def resolve_directory(self, raw_path: str) -> tuple[Path, str]:
        """返回经统一 boundary 验证的目录路径与 descriptor identity。"""

        parts = self.validate_relative(
            raw_path,
            allow_root=True,
            allow_project_ancestor=True,
        )
        fd = self._open_directory_parts(parts)
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
        return self.root.joinpath(*parts), f"{info.st_dev}:{info.st_ino}"

    def read_text(self, raw_path: str, *, max_bytes: int) -> str:
        return self.read_document(raw_path, max_bytes=max_bytes).content

    def read_document(self, raw_path: str, *, max_bytes: int) -> WorkspaceDocument:
        parts = self.validate_relative(raw_path)
        with self._open_parent(parts) as (parent_fd, name):
            fd = self._open_regular(parent_fd, name)
            try:
                info = os.fstat(fd)
                data = self._read_bounded(fd, max_bytes)
            finally:
                os.close(fd)
        content, encoding = _decode_text(data)
        path = "/".join(parts)
        digest = _sha256(data)
        return WorkspaceDocument(
            path=path,
            content=content,
            encoding=encoding,
            content_digest=digest,
            snapshot_digest=_file_snapshot_digest(path, info, digest),
            observed_at=f"mtime_ns:{info.st_mtime_ns}",
        )

    def list_entries(
        self,
        raw_path: str,
        *,
        max_entries: int,
    ) -> tuple[str, ...]:
        return self.list_entries_bounded(
            raw_path,
            max_entries=max_entries,
            max_scan_entries=max(max_entries, 5_000),
        ).entries

    def list_entries_bounded(
        self,
        raw_path: str,
        *,
        max_entries: int,
        max_scan_entries: int,
        max_output_chars: int = 50_000,
    ) -> DirectoryListing:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        if max_scan_entries < 1 or max_output_chars < 1:
            raise ValueError("listing limits must be positive")
        parts = self.validate_relative(
            raw_path,
            allow_root=True,
            allow_project_ancestor=True,
        )
        directory_fd = self._open_directory_parts(parts)
        try:
            visible: list[str] = []
            scanned = 0
            scan_truncated = False
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    if scanned >= max_scan_entries:
                        scan_truncated = True
                        break
                    scanned += 1
                    projected = self._visible_entry(parts, entry)
                    if projected is not None:
                        visible.append(projected[0])
        finally:
            os.close(directory_fd)
        selected = heapq.nsmallest(max_entries, visible)
        reason = "scan_entries" if scan_truncated else None
        if len(visible) > len(selected) and reason is None:
            reason = "matches"
        bounded: list[str] = []
        output_chars = 0
        for entry in selected:
            added = len(entry) + (1 if bounded else 0)
            if output_chars + added > max_output_chars:
                reason = reason or "output_chars"
                break
            bounded.append(entry)
            output_chars += added
        path = "/".join(parts) or "."
        values = {
            "path": path,
            "entries": bounded,
            "truncated": reason is not None,
            "truncation_reason": reason,
        }
        return DirectoryListing(
            path=path,
            entries=tuple(bounded),
            truncated=reason is not None,
            truncation_reason=reason,
            snapshot_digest=_digest_values(values),
        )

    def search_paths(
        self,
        query: str,
        *,
        root: str,
        max_results: int,
        limits: TraversalLimits,
    ) -> WorkspaceSearchResult:
        normalized_query = _validate_search_query(query)
        if not 1 <= max_results <= limits.max_matches:
            raise ValueError("max_results exceeds the workspace search cap")
        root_parts = self.validate_relative(
            root,
            allow_root=True,
            allow_project_ancestor=True,
        )
        budget = _TraversalBudget(limits, time.monotonic() + limits.deadline_seconds)
        matches: list[PathMatch] = []

        def visit(parts: tuple[str, ...], directory_fd: int, depth: int) -> None:
            if budget.reason is not None:
                return
            entries = self._scan_directory(parts, directory_fd, budget)
            for name, info, kind in entries:
                if budget.reason not in {None, "scan_entries"}:
                    return
                locator_parts = (*parts, name)
                locator = "/".join(locator_parts)
                if normalized_query in locator.casefold():
                    matches.append(
                        PathMatch(
                            path=locator,
                            kind=kind,
                            snapshot_digest=_entry_snapshot_digest(locator, info),
                            observed_at=f"mtime_ns:{info.st_mtime_ns}",
                        )
                    )
                    if len(matches) >= max_results:
                        budget.stop("matches")
                        return
                if kind == "directory":
                    if budget.reason is not None:
                        continue
                    if depth >= limits.max_depth:
                        budget.stop("depth")
                        return
                    child_fd = self._open_directory_entry(directory_fd, name, info)
                    try:
                        visit(locator_parts, child_fd, depth + 1)
                    finally:
                        os.close(child_fd)

        root_fd = self._open_directory_parts(root_parts)
        try:
            visit(root_parts, root_fd, 0)
        finally:
            os.close(root_fd)
        matches.sort(key=lambda item: item.path)
        return _search_result(matches, budget)

    def search_text(
        self,
        query: str,
        *,
        root: str,
        max_results: int,
        limits: TraversalLimits,
    ) -> WorkspaceSearchResult:
        normalized_query = _validate_search_query(query)
        if not 1 <= max_results <= limits.max_matches:
            raise ValueError("max_results exceeds the workspace search cap")
        root_parts = self.validate_relative(
            root,
            allow_root=True,
            allow_project_ancestor=True,
        )
        budget = _TraversalBudget(limits, time.monotonic() + limits.deadline_seconds)
        matches: list[TextMatch] = []

        def visit(parts: tuple[str, ...], directory_fd: int, depth: int) -> None:
            if budget.reason is not None:
                return
            entries = self._scan_directory(parts, directory_fd, budget)
            for name, info, kind in entries:
                if budget.reason not in {None, "scan_entries"}:
                    return
                locator_parts = (*parts, name)
                if kind == "directory":
                    if budget.reason is not None:
                        continue
                    if depth >= limits.max_depth:
                        budget.stop("depth")
                        return
                    child_fd = self._open_directory_entry(directory_fd, name, info)
                    try:
                        visit(locator_parts, child_fd, depth + 1)
                    finally:
                        os.close(child_fd)
                    continue
                if budget.opened_files >= limits.max_opened_files:
                    budget.stop("opened_files")
                    return
                fd = self._open_regular(directory_fd, name, expected=info)
                budget.opened_files += 1
                try:
                    data, bounded_reason = self._read_search_bytes(fd, budget)
                finally:
                    os.close(fd)
                locator = "/".join(locator_parts)
                if _is_binary(data):
                    if bounded_reason is not None:
                        budget.stop(bounded_reason)
                    continue
                content, encoding = _decode_text(data)
                file_digest = _sha256(data)
                snapshot_digest = _file_snapshot_digest(locator, info, file_digest)
                for line_number, line in enumerate(content.splitlines(), start=1):
                    if normalized_query not in line.casefold():
                        continue
                    snippet = line
                    snippet_truncated = len(snippet) > limits.max_snippet_chars
                    if snippet_truncated:
                        snippet = snippet[: limits.max_snippet_chars]
                    matches.append(
                        TextMatch(
                            path=locator,
                            line=line_number,
                            snippet=snippet,
                            encoding=encoding,
                            content_digest=_sha256(snippet.encode("utf-8")),
                            snapshot_digest=snapshot_digest,
                            observed_at=f"mtime_ns:{info.st_mtime_ns}",
                            truncated=snippet_truncated or bounded_reason is not None,
                        )
                    )
                    if len(matches) >= max_results:
                        budget.stop("matches")
                        return
                if bounded_reason is not None:
                    budget.stop(bounded_reason)
                    return

        root_fd = self._open_directory_parts(root_parts)
        try:
            visit(root_parts, root_fd, 0)
        finally:
            os.close(root_fd)
        matches.sort(key=lambda item: (item.path, item.line, item.snippet))
        return _search_result(matches, budget)

    def read_file_chunk(
        self,
        raw_path: str,
        *,
        start_line: int,
        max_lines: int,
        max_bytes: int,
        max_line_cap: int,
    ) -> FileChunk:
        if (
            not isinstance(start_line, int)
            or isinstance(start_line, bool)
            or start_line < 1
            or not isinstance(max_lines, int)
            or isinstance(max_lines, bool)
            or not 1 <= max_lines <= max_line_cap
        ):
            raise ValueError("line window is outside the configured bounds")
        document = self.read_document(raw_path, max_bytes=max_bytes)
        lines = document.content.splitlines(keepends=True)
        start_index = start_line - 1
        selected = lines[start_index : start_index + max_lines]
        content = "".join(selected)
        end_line = start_line + len(selected) - 1 if selected else start_line - 1
        truncated = start_line > 1 or end_line < len(lines)
        return FileChunk(
            path=document.path,
            start_line=start_line,
            end_line=end_line,
            content=content,
            encoding=document.encoding,
            truncated=truncated,
            content_digest=_sha256(content.encode("utf-8")),
            original_content_digest=document.content_digest,
            snapshot_digest=document.snapshot_digest,
            observed_at=document.observed_at,
        )

    def _scan_directory(
        self,
        parts: tuple[str, ...],
        directory_fd: int,
        budget: _TraversalBudget,
    ) -> list[tuple[str, os.stat_result, str]]:
        visible: list[tuple[str, os.stat_result, str]] = []
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                if time.monotonic() > budget.deadline:
                    budget.stop("deadline")
                    break
                if budget.scanned_entries >= budget.limits.max_scan_entries:
                    budget.stop("scan_entries")
                    break
                budget.scanned_entries += 1
                projected = self._visible_entry(parts, entry)
                if projected is None:
                    continue
                _display_name, info, kind = projected
                visible.append((entry.name, info, kind))
        visible.sort(key=lambda item: item[0])
        return visible

    def _visible_entry(
        self,
        parts: tuple[str, ...],
        entry: os.DirEntry,
    ) -> tuple[str, os.stat_result, str] | None:
        name = entry.name
        child_parts = (*parts, name)
        # 只有获准子路径的祖先目录可以作为遍历通道；同名普通文件仍不可见。
        if self._is_sensitive(child_parts, allow_project_ancestor=True):
            return None
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return None
        if stat.S_ISREG(info.st_mode):
            if self._is_sensitive(child_parts):
                return None
            if info.st_nlink != 1:
                return None
            kind = "file"
        elif stat.S_ISDIR(info.st_mode):
            kind = "directory"
        else:
            return None
        if (info.st_dev, info.st_ino) in self._protected_identities:
            return None
        return name + ("/" if kind == "directory" else ""), info, kind

    @staticmethod
    def _open_directory_entry(
        parent_fd: int,
        name: str,
        expected: os.stat_result,
    ) -> int:
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(),
                dir_fd=parent_fd,
            )
        except OSError as error:
            raise WorkspaceSecurityError("directory traversal was denied") from error
        actual = os.fstat(fd)
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            os.close(fd)
            raise WorkspaceSecurityError("directory identity changed during traversal")
        return fd

    @staticmethod
    def _read_search_bytes(
        fd: int,
        budget: _TraversalBudget,
    ) -> tuple[bytes, str | None]:
        remaining_total = budget.limits.max_total_bytes - budget.total_bytes
        if remaining_total <= 0:
            return b"", "total_bytes"
        read_limit = min(budget.limits.max_single_file_bytes, remaining_total)
        chunks: list[bytes] = []
        total = 0
        reason: str | None = None
        while total <= read_limit:
            chunk = os.read(fd, min(65_536, read_limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > read_limit:
                reason = (
                    "total_bytes"
                    if read_limit == remaining_total
                    else "single_file_bytes"
                )
                break
        data = b"".join(chunks)[:read_limit]
        budget.total_bytes += len(data)
        return data, reason

    def inspect_mutation(
        self,
        raw_path: str,
        *,
        max_bytes: int,
        create_parents: bool = False,
    ) -> tuple[dict, bytes | None]:
        parts = self.validate_relative(raw_path)
        target_digest = _sha256("/".join(parts).encode())
        extra = {"create_parents": True} if create_parents else {}
        if create_parents:
            ancestor_fd, depth = self._open_existing_ancestor_parts(parts[:-1])
            if depth < len(parts) - 1:
                try:
                    anc_info = os.fstat(ancestor_fd)
                    missing_first = parts[depth]
                    try:
                        st = os.stat(
                            missing_first,
                            dir_fd=ancestor_fd,
                            follow_symlinks=False,
                        )
                    except FileNotFoundError:
                        st = None
                    if st is not None:
                        raise WorkspaceSecurityError(
                            "parent path component is not a regular directory"
                        )
                finally:
                    os.close(ancestor_fd)
                return (
                    {
                        "target_digest": target_digest,
                        "precondition_digest": _digest_values(
                            {
                                "ancestor_depth": depth,
                                "ancestor_identity": f"{anc_info.st_dev}:{anc_info.st_ino}",
                                "target": "missing_with_parents",
                            }
                        ),
                        **extra,
                    },
                    None,
                )
            os.close(ancestor_fd)
        with self._open_parent(parts) as (parent_fd, name):
            try:
                fd = self._open_regular(parent_fd, name, mutation=True)
            except FileNotFoundError:
                return (
                    {
                        "target_digest": target_digest,
                        "precondition_digest": _sha256(b"missing"),
                        **extra,
                    },
                    None,
                )
            try:
                info = os.fstat(fd)
                data = self._read_bounded(fd, max_bytes)
            finally:
                os.close(fd)
        precondition = {
            "device": info.st_dev,
            "inode": info.st_ino,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "sha256": _sha256(data),
        }
        encoded = repr(sorted(precondition.items())).encode()
        return (
            {
                "target_digest": target_digest,
                "precondition_digest": _sha256(encoded),
                **extra,
            },
            data,
        )

    def inspect_directory_creation(self, raw_path: str) -> dict[str, object]:
        parts = self.validate_relative(raw_path)
        target_digest = _sha256("/".join(parts).encode())
        with self._open_parent(parts) as (parent_fd, name):
            parent = os.fstat(parent_fd)
            parent_identity = f"{parent.st_dev}:{parent.st_ino}"
            try:
                target_fd = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(),
                    dir_fd=parent_fd,
                )
            except FileNotFoundError:
                target_fd = None
            except OSError as error:
                raise WorkspaceSecurityError("directory target was denied") from error
            if target_fd is None:
                target_identity = "missing"
                already_exists = False
            else:
                try:
                    target = os.fstat(target_fd)
                finally:
                    os.close(target_fd)
                if (target.st_dev, target.st_ino) in self._protected_identities:
                    raise WorkspaceSecurityError("protected directory identity is denied")
                target_identity = f"{target.st_dev}:{target.st_ino}"
                already_exists = True
        return {
            "target_digest": target_digest,
            "precondition_digest": _digest_values(
                {
                    "parent_identity": parent_identity,
                    "target_identity": target_identity,
                }
            ),
            "already_exists": already_exists,
        }

    def create_directory(self, raw_path: str) -> None:
        parts = self.validate_relative(raw_path)
        with self._open_parent(parts) as (parent_fd, name):
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            directory_fd = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(),
                dir_fd=parent_fd,
            )
            try:
                os.fchmod(directory_fd, 0o700)
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            os.fsync(parent_fd)

    def atomic_replace(
        self,
        raw_path: str,
        data: bytes,
        *,
        create_parents: bool = False,
    ) -> None:
        parts = self.validate_relative(raw_path)
        parent_ctx = (
            self._ensure_parent(parts)
            if create_parents
            else self._open_parent(parts)
        )
        with parent_ctx as (parent_fd, name):
            try:
                existing_fd = self._open_regular(parent_fd, name, mutation=True)
            except FileNotFoundError:
                existing_fd = None
            if existing_fd is not None:
                os.close(existing_fd)
            temp_name = f".{name}.tmp-{os.getpid()}-{hashlib.sha256(data).hexdigest()[:12]}"
            temp_fd: int | None = None
            try:
                temp_fd = os.open(
                    temp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _o_nofollow(),
                    0o600,
                    dir_fd=parent_fd,
                )
                os.fchmod(temp_fd, 0o600)
                _write_all(temp_fd, data)
                os.fsync(temp_fd)
                os.close(temp_fd)
                temp_fd = None
                os.replace(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                os.fsync(parent_fd)
            except Exception:
                if temp_fd is not None:
                    os.close(temp_fd)
                with suppress(FileNotFoundError):
                    os.unlink(temp_name, dir_fd=parent_fd)
                raise

    @contextmanager
    def _open_parent(self, parts: tuple[str, ...]) -> Iterator[tuple[int, str]]:
        parent_fd = self._open_directory_parts(parts[:-1])
        try:
            yield parent_fd, parts[-1]
        finally:
            os.close(parent_fd)

    @contextmanager
    def _ensure_parent(self, parts: tuple[str, ...]) -> Iterator[tuple[int, str]]:
        fd = self._open_root_directory()
        try:
            for part in parts[:-1]:
                try:
                    child = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(),
                        dir_fd=fd,
                    )
                except FileNotFoundError:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    child = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(),
                        dir_fd=fd,
                    )
                    os.fchmod(child, 0o700)
                    os.fsync(child)
                    os.fsync(fd)
                except OSError as error:
                    raise WorkspaceSecurityError("directory traversal was denied") from error
                info = os.fstat(child)
                if (info.st_dev, info.st_ino) in self._protected_identities:
                    os.close(child)
                    raise WorkspaceSecurityError("protected directory identity is denied")
                os.close(fd)
                fd = child
            yield fd, parts[-1]
        finally:
            os.close(fd)

    def _open_root_directory(self) -> int:
        fd = os.open(
            self.root,
            os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(),
        )
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != self._root_identity:
            os.close(fd)
            raise WorkspaceSecurityError("workspace root identity changed")
        return fd

    def _open_existing_ancestor_parts(self, parts: tuple[str, ...]) -> tuple[int, int]:
        fd = self._open_root_directory()
        depth = 0
        for part in parts:
            try:
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(),
                    dir_fd=fd,
                )
            except FileNotFoundError:
                return fd, depth
            except OSError as error:
                os.close(fd)
                raise WorkspaceSecurityError("directory traversal was denied") from error
            info = os.fstat(child)
            if (info.st_dev, info.st_ino) in self._protected_identities:
                os.close(child)
                os.close(fd)
                raise WorkspaceSecurityError("protected directory identity is denied")
            os.close(fd)
            fd = child
            depth += 1
        return fd, depth

    def _open_directory_parts(self, parts: tuple[str, ...]) -> int:
        fd = self._open_root_directory()
        for part in parts:
            try:
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(),
                    dir_fd=fd,
                )
            except FileNotFoundError as error:
                os.close(fd)
                raise MissingParentDirectoryError(
                    "parent directory does not exist"
                ) from error
            except OSError as error:
                os.close(fd)
                raise WorkspaceSecurityError("directory traversal was denied") from error
            os.close(fd)
            fd = child
        return fd

    def _open_regular(
        self,
        parent_fd: int,
        name: str,
        *,
        expected: os.stat_result | None = None,
        mutation: bool = False,
    ) -> int:
        try:
            fd = os.open(name, os.O_RDONLY | _o_nofollow(), dir_fd=parent_fd)
        except FileNotFoundError:
            raise
        except OSError as error:
            raise WorkspaceSecurityError("file traversal was denied") from error
        info = os.fstat(fd)
        if expected is not None and (info.st_dev, info.st_ino) != (
            expected.st_dev,
            expected.st_ino,
        ):
            os.close(fd)
            raise WorkspaceSecurityError("file identity changed during traversal")
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise WorkspaceSecurityError("only regular files are allowed")
        if (info.st_dev, info.st_ino) in self._protected_identities:
            os.close(fd)
            raise WorkspaceSecurityError("protected file identity is denied")
        if info.st_nlink != 1:
            os.close(fd)
            raise WorkspaceSecurityError("multi-link file is denied")
        return fd

    @staticmethod
    def _read_bounded(fd: int, max_bytes: int) -> bytes:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65_536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise WorkspaceSecurityError("file exceeds the configured read bound")
        return b"".join(chunks)

    def _is_sensitive(
        self,
        parts: tuple[str, ...],
        *,
        allow_project_ancestor: bool = False,
    ) -> bool:
        for index, part in enumerate(parts):
            folded = part.casefold()
            if _is_intrinsically_sensitive_component(folded):
                return True
            if folded.startswith("agent_log.archived-") or folded.startswith(".tui_audit_log"):
                return True
            if (
                index == 0
                and folded in self._private_roots_folded
                and not self._is_project_path_visible(
                    parts,
                    allow_ancestor=allow_project_ancestor,
                )
            ):
                return True
        return False

    def _is_project_path_visible(
        self,
        parts: tuple[str, ...],
        *,
        allow_ancestor: bool,
    ) -> bool:
        admitted = (
            self._project_path_admissions.snapshot()
            if self._project_path_admissions is not None
            else self._project_paths
        )
        folded = tuple(part.casefold() for part in parts)
        return any(
            folded[: len(path)] == path
            or (allow_ancestor and path[: len(folded)] == folded)
            for path in admitted
        )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest_values(value: object) -> str:
    return _sha256(repr(value).encode("utf-8"))


def _entry_snapshot_digest(path: str, info: os.stat_result) -> str:
    return _digest_values(
        {
            "path": path,
            "device": info.st_dev,
            "inode": info.st_ino,
            "mode": stat.S_IFMT(info.st_mode),
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
        }
    )


def _file_snapshot_digest(path: str, info: os.stat_result, content_digest: str) -> str:
    return _digest_values(
        {
            "entry": _entry_snapshot_digest(path, info),
            "content_digest": content_digest,
        }
    )


def _validate_search_query(query: str) -> str:
    if (
        not isinstance(query, str)
        or not query.strip()
        or len(query) > 256
        or any(not character.isprintable() for character in query)
    ):
        raise ValueError("workspace search query must be non-empty and bounded")
    return query.casefold()


def _decode_text(data: bytes) -> tuple[str, str]:
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace"), "utf-8-replacement"


def _is_binary(data: bytes) -> bool:
    if b"\x00" in data:
        return True
    if not data:
        return False
    controls = sum(byte < 9 or 13 < byte < 32 for byte in data)
    return controls * 20 > len(data)


def _search_result(
    matches: list[PathMatch] | list[TextMatch],
    budget: _TraversalBudget,
) -> WorkspaceSearchResult:
    values = {
        "matches": [
            {
                "path": match.path,
                "snapshot_digest": match.snapshot_digest,
                "line": match.line if isinstance(match, TextMatch) else None,
            }
            for match in matches
        ],
        "truncated": budget.reason is not None,
        "truncation_reason": budget.reason,
        "scanned_entries": budget.scanned_entries,
        "opened_files": budget.opened_files,
        "total_bytes": budget.total_bytes,
    }
    return WorkspaceSearchResult(
        matches=tuple(matches),
        truncated=budget.reason is not None,
        truncation_reason=budget.reason,
        scanned_entries=budget.scanned_entries,
        opened_files=budget.opened_files,
        total_bytes=budget.total_bytes,
        snapshot_digest=_digest_values(values),
    )


def _o_nofollow() -> int:
    return os.O_NOFOLLOW


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("file write made no progress")
        view = view[written:]
