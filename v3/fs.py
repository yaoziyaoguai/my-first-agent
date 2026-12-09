"""基于 dir_fd + O_NOFOLLOW 的高带宽工作区文件原语与秘密防护盾。

保留 v1 最硬核的内核级防软链逃逸与原子替换，去除冗余审批样板，直接提供 5 把高密度原语：
read_file / write_file / edit_file / glob_files / grep_text（优先原生 ripgrep 加速）。
"""

from __future__ import annotations

import asyncio
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath


class WorkspaceAccessError(RuntimeError):
    """路径越界、遇到符号链接或命中秘密保护规则。"""


class EditConflictError(WorkspaceAccessError):
    """目标文本在当前文件中不存在或出现多次，原子编辑拒绝落盘。"""


_SECRET_EXACT_NAMES = frozenset(
    {
        ".env",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks")
_SKIP_WALK_DIRS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}
)
_LIVE_SECRET_CONTENT_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"\bAKIA[0-9A-Z]{16}\b|"
    r"\bghp_[A-Za-z0-9]{36}\b"
)


def _o_nofollow() -> int:
    flag = getattr(os, "O_NOFOLLOW", 0)
    if flag == 0:
        raise RuntimeError("platform lacks O_NOFOLLOW")
    return flag


def is_secret_path_component(part: str) -> bool:
    folded = part.casefold()
    if folded in _SECRET_EXACT_NAMES or folded.startswith(".env."):
        return True
    if folded.endswith(_SECRET_SUFFIXES):
        return True
    return folded.startswith(("id_rsa.", "id_ed25519."))


class SafeWorkspace:
    """绑定单一 canonical 工作区根目录的描述符级安全文件引擎。"""

    def __init__(self, root: Path, *, max_file_bytes: int = 512_000) -> None:
        resolved = Path(root).resolve(strict=True)
        info = resolved.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise WorkspaceAccessError("workspace root must be a directory")
        self.root = resolved
        self.max_file_bytes = max_file_bytes
        self._root_id = (info.st_dev, info.st_ino)
        self._rg_bin = shutil.which("rg")

    def normalize_relative(self, raw_path: str, *, allow_root: bool = False) -> tuple[str, ...]:
        if not isinstance(raw_path, str) or "\x00" in raw_path:
            raise WorkspaceAccessError("path must be a NUL-free relative string")
        stripped = raw_path.strip()
        if not stripped or stripped == ".":
            if allow_root:
                return ()
            raise WorkspaceAccessError("path must name a file inside the workspace")
        pure = PurePosixPath(stripped)
        if pure.is_absolute():
            try:
                rel = Path(stripped).relative_to(self.root)
                parts = tuple(p for p in rel.parts if p and p != ".")
            except ValueError as err:
                raise WorkspaceAccessError(
                    f"path {raw_path!r} escapes workspace {self.root}"
                ) from err
        else:
            parts = tuple(p for p in pure.parts if p)
        if not parts:
            if allow_root:
                return ()
            raise WorkspaceAccessError("path must name a file inside the workspace")
        if any(p in {".", ".."} for p in parts):
            raise WorkspaceAccessError(f"path traversal '..' denied: {raw_path!r}")
        if parts[0] == ".git":
            raise WorkspaceAccessError(".git metadata directory is write/read guarded")
        for part in parts:
            if is_secret_path_component(part):
                raise WorkspaceAccessError(f"secret file access denied by policy: {raw_path!r}")
        return parts

    def read_file(self, path: str, *, offset: int = 1, limit: int = 400) -> str:
        if offset < 1 or limit < 1:
            raise ValueError("offset and limit must be >= 1")
        parts = self.normalize_relative(path)
        data = self._read_bytes(parts)
        if b"\x00" in data[:8192]:
            raise WorkspaceAccessError(f"binary file cannot be read as text: {path}")
        text = data.decode("utf-8", errors="replace")
        if _LIVE_SECRET_CONTENT_RE.search(text):
            raise WorkspaceAccessError(
                f"refusing to expose live private key / credential material in {path}"
            )
        lines = text.splitlines()
        total = len(lines)
        if total == 0:
            return f"[{ '/'.join(parts) }: empty file]"
        start = min(offset - 1, total)
        end = min(start + limit, total)
        width = len(str(end))
        numbered = [f"{idx:>{width}} | {lines[idx - 1]}" for idx in range(start + 1, end + 1)]
        header = f"[{ '/'.join(parts) } · lines {start + 1}..{end} of {total}]"
        footer = (
            f"\n... ({total - end} more lines; call read_file with offset={end + 1})"
            if end < total
            else ""
        )
        return header + "\n" + "\n".join(numbered) + footer

    def write_file(self, path: str, content: str) -> tuple[str, str]:
        parts = self.normalize_relative(path)
        rel = "/".join(parts)
        encoded = content.encode("utf-8")
        if len(encoded) > self.max_file_bytes:
            raise WorkspaceAccessError(
                f"content size {len(encoded)} exceeds max_file_bytes={self.max_file_bytes}"
            )
        previous: str | None = None
        with suppress(FileNotFoundError, WorkspaceAccessError):
            previous = self._read_bytes(parts).decode("utf-8", errors="replace")
        self._atomic_write(parts, encoded)
        if previous is None:
            line_count = len(content.splitlines()) or (1 if content else 0)
            diff = _unified_diff("", content, rel, is_new=True)
            return f"created {rel} ({len(encoded)} bytes, {line_count} lines)", diff
        diff = _unified_diff(previous, content, rel)
        return f"updated {rel} ({len(encoded)} bytes)", diff

    def edit_file(
        self,
        path: str,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        edits: list[dict[str, str]] | None = None,
    ) -> tuple[str, str]:
        parts = self.normalize_relative(path)
        rel = "/".join(parts)
        hunks = _parse_edit_hunks(old_text=old_text, new_text=new_text, edits=edits)
        try:
            raw = self._read_bytes(parts)
        except FileNotFoundError as err:
            raise WorkspaceAccessError(f"edit target does not exist: {rel}") from err
        original = raw.decode("utf-8", errors="strict")
        spans: list[tuple[int, int, str]] = []
        for idx, (h_old, h_new) in enumerate(hunks):
            occurrences = original.count(h_old)
            if occurrences == 0:
                hint = _closest_line_hint(original, h_old)
                raise EditConflictError(
                    f"hunk #{idx + 1} old_text not found in {rel}.{hint} "
                    "Read the target lines with read_file and match exact indentation."
                )
            if occurrences > 1:
                raise EditConflictError(
                    f"hunk #{idx + 1} old_text matched {occurrences} locations in {rel}; "
                    "include 2-3 surrounding lines to make it unique."
                )
            pos = original.index(h_old)
            spans.append((pos, pos + len(h_old), h_new))
        ordered = sorted(spans, key=lambda item: item[0])
        for left, right in zip(ordered, ordered[1:], strict=False):
            if left[1] > right[0]:
                raise EditConflictError(f"multi-hunk edits overlap in {rel}")
        updated = original
        for start, end, replacement in reversed(ordered):
            updated = updated[:start] + replacement + updated[end:]
        encoded = updated.encode("utf-8")
        if len(encoded) > self.max_file_bytes:
            raise WorkspaceAccessError("edited file exceeds max_file_bytes")
        self._atomic_write(parts, encoded)
        diff = _unified_diff(original, updated, rel)
        return f"edited {rel} ({len(hunks)} hunk(s), {len(encoded)} bytes)", diff

    async def glob_files(
        self,
        pattern: str = "**/*",
        *,
        root: str = ".",
        max_results: int = 200,
    ) -> str:
        root_parts = self.normalize_relative(root, allow_root=True)
        base_rel = "/".join(root_parts)
        matches = self._walk_glob(root_parts, pattern, max_results=max_results)
        if not matches:
            return f"No files matched {pattern!r} under {base_rel or '.'}"
        body = "\n".join(matches[:max_results])
        more = f"\n... (capped at {max_results} files)" if len(matches) >= max_results else ""
        return f"[{len(matches)} file(s) matching {pattern!r}]\n{body}{more}"

    async def grep_text(
        self,
        query: str,
        *,
        root: str = ".",
        glob: str | None = None,
        max_results: int = 80,
    ) -> str:
        if not query or not query.strip():
            raise ValueError("query must be non-empty")
        root_parts = self.normalize_relative(root, allow_root=True)
        # 检查目标目录安全可达
        dir_fd = self._open_existing_dir(root_parts)
        os.close(dir_fd)
        target_dir = self.root.joinpath(*root_parts)
        if self._rg_bin is not None:
            rg_out = await self._grep_with_rg(
                query, target_dir=target_dir, glob=glob, max_results=max_results
            )
            if rg_out is not None:
                return rg_out
        return self._grep_python_fallback(
            query, root_parts=root_parts, glob=glob, max_results=max_results
        )

    async def _grep_with_rg(
        self,
        query: str,
        *,
        target_dir: Path,
        glob: str | None,
        max_results: int,
    ) -> str | None:
        assert self._rg_bin is not None
        cmd = [
            self._rg_bin,
            "--json",
            "--line-number",
            "--smart-case",
            "--max-filesize",
            "500K",
            "--glob",
            "!.git/**",
            "--glob",
            "!.env",
            "--glob",
            "!.env.*",
            "--glob",
            "!*.pem",
            "--glob",
            "!*.key",
        ]
        if glob:
            cmd.extend(["--glob", glob])
        cmd.extend(["--", query, str(target_dir)])
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode not in (0, 1):
            return None
        hits: list[str] = []
        for raw_line in stdout.splitlines():
            if len(hits) >= max_results:
                break
            try:
                event = json.loads(raw_line)
            except ValueError:
                continue
            if event.get("type") != "match":
                continue
            data = event["data"]
            raw_file = data.get("path", {}).get("text", "")
            try:
                rel_path = Path(raw_file).resolve(strict=False).relative_to(self.root).as_posix()
                self.normalize_relative(rel_path)
            except (ValueError, WorkspaceAccessError):
                continue
            line_no = data.get("line_number", 0)
            snippet = data.get("lines", {}).get("text", "").rstrip("\r\n")
            if len(snippet) > 240:
                snippet = snippet[:240] + "..."
            hits.append(f"{rel_path}:{line_no}: {snippet}")
        if not hits:
            return f"No matches for {query!r}"
        suffix = f"\n... (capped at {max_results} matches)" if len(hits) >= max_results else ""
        return f"[{len(hits)} match(es) for {query!r}]\n" + "\n".join(hits) + suffix

    def _grep_python_fallback(
        self,
        query: str,
        *,
        root_parts: tuple[str, ...],
        glob: str | None,
        max_results: int,
    ) -> str:
        rx = re.compile(query, re.IGNORECASE) if any(c in query for c in ".*+?[]()|^$") else None
        needle = query.casefold()
        hits: list[str] = []
        for rel_file in self._walk_glob(root_parts, glob or "**/*", max_results=2_000):
            parts = tuple(rel_file.split("/"))
            try:
                raw = self._read_bytes(parts)
            except (OSError, WorkspaceAccessError):
                continue
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="replace")
            if _LIVE_SECRET_CONTENT_RE.search(text):
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                matched = bool(rx.search(line)) if rx is not None else (needle in line.casefold())
                if matched:
                    snippet = line[:240] + ("..." if len(line) > 240 else "")
                    hits.append(f"{rel_file}:{line_no}: {snippet}")
                    if len(hits) >= max_results:
                        return (
                            f"[{len(hits)} match(es) for {query!r}]\n"
                            + "\n".join(hits)
                            + f"\n... (capped at {max_results} matches)"
                        )
        if not hits:
            return f"No matches for {query!r}"
        return f"[{len(hits)} match(es) for {query!r}]\n" + "\n".join(hits)

    def _walk_glob(
        self,
        root_parts: tuple[str, ...],
        pattern: str,
        *,
        max_results: int,
    ) -> list[str]:
        found: list[tuple[int, str]] = []

        def visit(parts: tuple[str, ...], dir_fd: int, depth: int) -> None:
            if depth > 14 or len(found) >= max_results * 4:
                return
            with os.scandir(dir_fd) as it:
                entries = sorted(it, key=lambda e: e.name)
            for entry in entries:
                name = entry.name
                if name in _SKIP_WALK_DIRS or is_secret_path_component(name):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                child_parts = (*parts, name)
                rel = "/".join(child_parts)
                if stat.S_ISDIR(st.st_mode):
                    try:
                        child_fd = os.open(
                            name,
                            os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(),
                            dir_fd=dir_fd,
                        )
                    except OSError:
                        continue
                    try:
                        visit(child_parts, child_fd, depth + 1)
                    finally:
                        os.close(child_fd)
                elif stat.S_ISREG(st.st_mode) and _glob_matches(rel, name, pattern):
                    found.append((st.st_mtime_ns, rel))

        top_fd = self._open_existing_dir(root_parts)
        try:
            visit(root_parts, top_fd, 0)
        finally:
            os.close(top_fd)
        found.sort(key=lambda item: (-item[0], item[1]))
        return [rel for _, rel in found[:max_results]]

    def _open_root_fd(self) -> int:
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | _o_nofollow())
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != self._root_id:
            os.close(fd)
            raise WorkspaceAccessError("workspace root inode changed unexpectedly")
        return fd

    def _open_existing_dir(self, parts: tuple[str, ...]) -> int:
        fd = self._open_root_fd()
        for part in parts:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(), dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                raise
            except OSError as err:
                os.close(fd)
                raise WorkspaceAccessError(f"directory traversal denied at {part!r}") from err
            os.close(fd)
            fd = nxt
        return fd

    @contextmanager
    def _ensure_parent_fd(self, parts: tuple[str, ...]) -> Iterator[tuple[int, str]]:
        fd = self._open_root_fd()
        try:
            for part in parts[:-1]:
                try:
                    nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(), dir_fd=fd)
                except FileNotFoundError:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | _o_nofollow(), dir_fd=fd)
                    os.fchmod(nxt, 0o700)
                except OSError as err:
                    raise WorkspaceAccessError(
                        f"parent path traversal denied at {part!r} (symlink or non-directory)"
                    ) from err
                os.close(fd)
                fd = nxt
            yield fd, parts[-1]
        finally:
            os.close(fd)

    def _read_bytes(self, parts: tuple[str, ...]) -> bytes:
        parent_fd = self._open_existing_dir(parts[:-1])
        try:
            try:
                file_fd = os.open(parts[-1], os.O_RDONLY | _o_nofollow(), dir_fd=parent_fd)
            except FileNotFoundError:
                raise
            except OSError as err:
                raise WorkspaceAccessError(f"cannot open { '/'.join(parts) }") from err
            try:
                st = os.fstat(file_fd)
                if not stat.S_ISREG(st.st_mode):
                    raise WorkspaceAccessError("only regular files are supported")
                if st.st_size > self.max_file_bytes:
                    raise WorkspaceAccessError(
                        f"file { '/'.join(parts) } exceeds max_file_bytes={self.max_file_bytes}"
                    )
                chunks: list[bytes] = []
                total = 0
                while True:
                    buf = os.read(file_fd, 65_536)
                    if not buf:
                        break
                    chunks.append(buf)
                    total += len(buf)
                    if total > self.max_file_bytes:
                        raise WorkspaceAccessError("file grew beyond max_file_bytes while reading")
                return b"".join(chunks)
            finally:
                os.close(file_fd)
        finally:
            os.close(parent_fd)

    def _atomic_write(self, parts: tuple[str, ...], data: bytes) -> None:
        with self._ensure_parent_fd(parts) as (parent_fd, name):
            mode = 0o644
            with suppress(FileNotFoundError):
                existing_st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if stat.S_ISLNK(existing_st.st_mode) or not stat.S_ISREG(existing_st.st_mode):
                    raise WorkspaceAccessError(f"refusing to overwrite non-regular target: {name}")
                mode = stat.S_IMODE(existing_st.st_mode) or 0o644
            digest = hashlib.sha256(data).hexdigest()[:10]
            tmp_name = f".{name}.v3tmp-{os.getpid()}-{digest}"
            tmp_fd: int | None = None
            try:
                tmp_fd = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _o_nofollow(),
                    mode,
                    dir_fd=parent_fd,
                )
                os.fchmod(tmp_fd, mode)
                view = memoryview(data)
                written = 0
                while written < len(data):
                    written += os.write(tmp_fd, view[written:])
                os.fsync(tmp_fd)
                os.close(tmp_fd)
                tmp_fd = None
                os.replace(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                os.fsync(parent_fd)
            except Exception:
                if tmp_fd is not None:
                    os.close(tmp_fd)
                with suppress(FileNotFoundError):
                    os.unlink(tmp_name, dir_fd=parent_fd)
                raise


def _glob_matches(rel_path: str, filename: str, pattern: str) -> bool:
    if pattern in {"*", "**/*", "**"}:
        return True
    if "/" not in pattern:
        return fnmatch.fnmatch(filename, pattern)
    cleaned = pattern.removeprefix("**/")
    return fnmatch.fnmatch(rel_path, pattern) or fnmatch.fnmatch(rel_path, cleaned)


def _parse_edit_hunks(
    *,
    old_text: str | None,
    new_text: str | None,
    edits: list[dict[str, str]] | None,
) -> tuple[tuple[str, str], ...]:
    single = old_text is not None or new_text is not None
    multi = edits is not None
    if single and multi:
        raise ValueError("pass either old_text/new_text or edits, not both")
    if single:
        if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
            raise ValueError("old_text must be a non-empty string and new_text a string")
        return ((old_text, new_text),)
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty list of {old_text, new_text}")
    out: list[tuple[str, str]] = []
    for idx, item in enumerate(edits):
        if not isinstance(item, dict) or "old_text" not in item or "new_text" not in item:
            raise ValueError(f"edits[{idx}] requires old_text and new_text")
        h_old, h_new = item["old_text"], item["new_text"]
        if not isinstance(h_old, str) or not h_old or not isinstance(h_new, str):
            raise ValueError(f"edits[{idx}] old_text must be non-empty string")
        out.append((h_old, h_new))
    return tuple(out)


def _closest_line_hint(text: str, needle: str) -> str:
    first_line = needle.strip().splitlines()[0].strip() if needle.strip() else ""
    if len(first_line) < 4:
        return ""
    for line_no, line in enumerate(text.splitlines(), start=1):
        if first_line in line:
            return f" Closest match is near line {line_no}: {line.strip()[:80]!r}."
    return ""


def _unified_diff(before: str, after: str, rel_path: str, *, is_new: bool = False) -> str:
    lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile="/dev/null" if is_new else f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            lineterm="",
            n=2,
        )
    )
    if len(lines) > 60:
        return "\n".join([*lines[:57], f"... (+{len(lines) - 57} more diff lines)"])
    return "\n".join(lines)
