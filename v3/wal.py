"""O(1) Append-Only JSONL 会话日志、Crash-Safe 副作用账本与滑动窗口上下文压缩器。

相比 v1 每次工具调用都深拷贝并重写整份 JSON 状态树（3,012 行 checkpoint.py），本模块：
1. 每次追加仅一次单行 `os.write + os.fsync`（微秒级 `O(1)`，文件权限严格 `0600`）；
2. 在外部副作用工具执行前记录 `intent_started`、完成后记录 `intent_finished`——若进程崩溃或被强杀，
   重启加载时立即识别出未闭合的 `UnfinishedIntent`（附带任务前快照 ID），杜绝盲目重放；
3. 提供纯函数 `compact_messages_for_budget`，在长对话中自动折叠陈旧的大段工具输出，保持前缀稳定。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from v3.snapshots import SnapshotRecord
from v3.types import JSONDict, Message


@dataclass(frozen=True, slots=True)
class UnfinishedIntent:
    call_id: str
    tool_name: str
    arguments: JSONDict
    snapshot_id: str | None
    started_at: str


@dataclass(slots=True)
class LoadedSession:
    session_id: str
    messages: list[Message]
    snapshots: list[SnapshotRecord]
    unfinished_intents: list[UnfinishedIntent]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class SessionWAL:
    """单文件 `0600` Append-only JSONL 持久化账本。"""

    def __init__(self, path: Path, *, session_id: str) -> None:
        self.path = Path(path)
        self.session_id = session_id
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        is_new = not self.path.exists() or self.path.stat().st_size == 0
        self._fd = os.open(
            self.path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        os.fchmod(self._fd, 0o600)
        if is_new:
            self._append({"kind": "header", "session_id": session_id, "ts": _utc_now()})

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def append_message(self, message: Message) -> None:
        self._append({"kind": "message", "ts": _utc_now(), "message": message.to_record()})

    def append_snapshot(self, record: SnapshotRecord) -> None:
        self._append(
            {
                "kind": "snapshot",
                "ts": record.created_at,
                "snapshot_id": record.snapshot_id,
                "tree_oid": record.tree_oid,
                "label": record.label,
                "elapsed_ms": record.elapsed_ms,
            }
        )

    def log_intent_started(
        self,
        *,
        call_id: str,
        tool_name: str,
        arguments: JSONDict,
        snapshot_id: str | None,
    ) -> None:
        self._append(
            {
                "kind": "intent_started",
                "ts": _utc_now(),
                "call_id": call_id,
                "tool_name": tool_name,
                "arguments": arguments,
                "snapshot_id": snapshot_id,
            }
        )

    def log_intent_finished(
        self,
        *,
        call_id: str,
        is_error: bool,
        duration_ms: float,
    ) -> None:
        self._append(
            {
                "kind": "intent_finished",
                "ts": _utc_now(),
                "call_id": call_id,
                "is_error": is_error,
                "duration_ms": round(duration_ms, 2),
            }
        )

    def _append(self, payload: dict[str, Any]) -> None:
        line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        view = memoryview(line)
        written = 0
        while written < len(line):
            written += os.write(self._fd, view[written:])
        os.fsync(self._fd)

    @classmethod
    def load(cls, path: Path) -> LoadedSession:
        raw_path = Path(path)
        if not raw_path.is_file():
            raise FileNotFoundError(raw_path)
        session_id = raw_path.stem
        messages: list[Message] = []
        snapshots: list[SnapshotRecord] = []
        in_flight: dict[str, UnfinishedIntent] = {}

        for raw_line in raw_path.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            event = json.loads(stripped)
            kind = event.get("kind")
            if kind == "header":
                session_id = str(event.get("session_id", session_id))
            elif kind == "message":
                messages.append(Message.from_record(event["message"]))
            elif kind == "snapshot":
                snapshots.append(
                    SnapshotRecord(
                        snapshot_id=str(event["snapshot_id"]),
                        tree_oid=str(event["tree_oid"]),
                        label=str(event.get("label", "")),
                        created_at=str(event.get("ts", "")),
                        elapsed_ms=float(event.get("elapsed_ms", 0.0)),
                    )
                )
            elif kind == "intent_started":
                cid = str(event["call_id"])
                in_flight[cid] = UnfinishedIntent(
                    call_id=cid,
                    tool_name=str(event["tool_name"]),
                    arguments=dict(event.get("arguments", {})),
                    snapshot_id=event.get("snapshot_id"),
                    started_at=str(event.get("ts", "")),
                )
            elif kind == "intent_finished":
                in_flight.pop(str(event.get("call_id", "")), None)

        return LoadedSession(
            session_id=session_id,
            messages=messages,
            snapshots=snapshots,
            unfinished_intents=list(in_flight.values()),
        )


def compact_messages_for_budget(
    messages: list[Message],
    *,
    max_context_chars: int = 280_000,
    keep_recent: int = 14,
) -> list[Message]:
    """在超过字符预算时折叠早期大段工具输出，不破坏 tool_call ↔ tool_result 配对完整性。"""

    total_chars = sum(len(m.content) + len(m.reasoning or "") for m in messages)
    if total_chars <= max_context_chars or len(messages) <= keep_recent + 1:
        return messages

    cutoff = max(1, len(messages) - keep_recent)
    compacted: list[Message] = []
    for idx, msg in enumerate(messages):
        if idx < cutoff and msg.role == "tool" and len(msg.content) > 1_200:
            head = msg.content[:500]
            tail = msg.content[-300:]
            trimmed = (
                f"{head}\n... [compacted {len(msg.content) - 800} chars from earlier turn] ...\n"
                f"{tail}"
            )
            compacted.append(
                Message(
                    role="tool",
                    content=trimmed,
                    tool_call_id=msg.tool_call_id,
                    name=msg.name,
                )
            )
        else:
            compacted.append(msg)
    return compacted
