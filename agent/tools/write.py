"""Approval-bound atomic write implementation."""

from __future__ import annotations

import hashlib

from agent.tools.path_safety import WorkspaceBoundary


def prepare_write_binding(
    boundary: WorkspaceBoundary,
    *,
    path: str,
    content: str,
    max_bytes: int,
    create_parents: bool = False,
) -> dict:
    binding, _ = boundary.inspect_mutation(
        path,
        max_bytes=max_bytes,
        create_parents=create_parents,
    )
    encoded = content.encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError("new content exceeds the configured write bound")
    parent_note = " (create missing parent directories)" if create_parents else ""
    return {
        **binding,
        "new_content_digest": hashlib.sha256(encoded).hexdigest(),
        "effect_preview": (
            f"write {path} ({len(encoded)} bytes){parent_note}:\n"
            "--- begin proposed content ---\n"
            f"{content}\n"
            "--- end proposed content ---"
        ),
    }


def write_file(
    boundary: WorkspaceBoundary,
    *,
    path: str,
    content: str,
    create_parents: bool = False,
) -> str:
    encoded = content.encode("utf-8")
    boundary.atomic_replace(path, encoded, create_parents=create_parents)
    return f"wrote {path} ({len(encoded)} bytes)"
