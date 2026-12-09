"""Approval-bound exact text edit implementation (single-hunk and atomic multi-hunk)."""

from __future__ import annotations

import difflib
import hashlib

from agent.tools.path_safety import WorkspaceBoundary, WorkspaceSecurityError


class EditContentConflictError(WorkspaceSecurityError):
    """old_text 与当前文件内容不精确匹配（文件在模型上次读取后已变化）。

    与路径/权限类拒绝不同：目标路径本身合法，恢复方式是重读文件后基于
    当前内容重新构造编辑，而不是换路径。
    """


def _normalize_hunks(
    *,
    old_text: str | None,
    new_text: str | None,
    edits: list[dict[str, str]] | None,
) -> tuple[tuple[tuple[str, str], ...], bool]:
    has_single = old_text is not None or new_text is not None
    has_multi = edits is not None
    if has_single and has_multi:
        raise ValueError("provide either old_text/new_text or edits, not both")
    if not has_single and not has_multi:
        raise ValueError("edit_file requires either old_text/new_text or non-empty edits")
    if has_single:
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            raise ValueError("old_text and new_text must both be strings")
        if not old_text:
            raise ValueError("old_text must be non-empty")
        return ((old_text, new_text),), False
    assert edits is not None
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty list of {old_text, new_text} objects")
    normalized: list[tuple[str, str]] = []
    for index, item in enumerate(edits):
        if not isinstance(item, dict) or set(item) != {"old_text", "new_text"}:
            raise ValueError(f"edits[{index}] must contain exact keys old_text and new_text")
        hunk_old = item["old_text"]
        hunk_new = item["new_text"]
        if not isinstance(hunk_old, str) or not isinstance(hunk_new, str):
            raise ValueError(f"edits[{index}] old_text and new_text must be strings")
        if not hunk_old:
            raise ValueError(f"edits[{index}].old_text must be non-empty")
        normalized.append((hunk_old, hunk_new))
    return tuple(normalized), True


def _updated_content_hunks(
    current: bytes,
    hunks: tuple[tuple[str, str], ...],
) -> tuple[str, bytes]:
    text = current.decode("utf-8", errors="strict")
    spans: list[tuple[int, int, str]] = []
    for index, (hunk_old, hunk_new) in enumerate(hunks):
        count = text.count(hunk_old)
        if count != 1:
            if len(hunks) == 1:
                raise EditContentConflictError(
                    "old_text must occur exactly once in the current file content"
                )
            raise EditContentConflictError(
                f"edits[{index}].old_text must occur exactly once in the current file content "
                f"(found {count})"
            )
        start = text.index(hunk_old)
        end = start + len(hunk_old)
        spans.append((start, end, hunk_new))
    ordered = sorted(spans, key=lambda item: item[0])
    for prev, curr in zip(ordered, ordered[1:], strict=False):
        if prev[1] > curr[0]:
            raise EditContentConflictError(
                "multi-hunk edits overlap in the current file content"
            )
    updated_text = text
    for start, end, hunk_new in reversed(ordered):
        updated_text = updated_text[:start] + hunk_new + updated_text[end:]
    return text, updated_text.encode("utf-8")


def prepare_edit_binding(
    boundary: WorkspaceBoundary,
    *,
    path: str,
    old_text: str | None = None,
    new_text: str | None = None,
    edits: list[dict[str, str]] | None = None,
    max_bytes: int,
) -> dict:
    hunks, is_multi = _normalize_hunks(
        old_text=old_text,
        new_text=new_text,
        edits=edits,
    )
    binding, current = boundary.inspect_mutation(path, max_bytes=max_bytes)
    if current is None:
        raise WorkspaceSecurityError("edit target does not exist")
    original_text, updated = _updated_content_hunks(current, hunks)
    if len(updated) > max_bytes:
        raise WorkspaceSecurityError("edited content exceeds the configured write bound")
    updated_text = updated.decode("utf-8")
    if not is_multi:
        single_old, single_new = hunks[0]
        preview = (
            f"edit {path} ({len(updated)} resulting bytes):\n"
            "--- replace this exact text ---\n"
            f"{single_old}\n"
            "--- with this text ---\n"
            f"{single_new}\n"
            "--- resulting content ---\n"
            f"{updated_text}\n"
            "--- end resulting content ---"
        )
    else:
        diff_lines = difflib.unified_diff(
            original_text.splitlines(),
            updated_text.splitlines(),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            lineterm="",
        )
        diff_text = "\n".join(diff_lines)
        preview = (
            f"edit {path} ({len(hunks)} hunks, {len(updated)} resulting bytes):\n"
            f"{diff_text}"
        )
    return {
        **binding,
        "new_content_digest": hashlib.sha256(updated).hexdigest(),
        "effect_preview": preview,
    }


def edit_file(
    boundary: WorkspaceBoundary,
    *,
    path: str,
    old_text: str | None = None,
    new_text: str | None = None,
    edits: list[dict[str, str]] | None = None,
    max_bytes: int,
) -> str:
    hunks, is_multi = _normalize_hunks(
        old_text=old_text,
        new_text=new_text,
        edits=edits,
    )
    _, current = boundary.inspect_mutation(path, max_bytes=max_bytes)
    if current is None:
        raise WorkspaceSecurityError("edit target does not exist")
    _, updated = _updated_content_hunks(current, hunks)
    boundary.atomic_replace(path, updated)
    if is_multi:
        return f"edited {path} ({len(hunks)} hunks, {len(updated)} bytes)"
    return f"edited {path} ({len(updated)} bytes)"
