"""v3 核心不可变数据类型（~110 行替代 v1 7,410 行 contracts.py）。

不做自定义双通道控制协议，100% 对齐现代大模型原生 messages + tool_calls 语义。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

JSONDict = dict[str, Any]


class RiskTier(StrEnum):
    """物理能力分级：常规沙箱内读写与禁网测试免批，越界/联网/破坏性动作精确审批，秘密硬拒绝。"""

    SAFE_AUTO = "safe_auto"
    NEEDS_APPROVAL = "needs_approval"
    DENIED = "denied"


@dataclass(frozen=True, slots=True)
class ToolSchema:
    name: str
    description: str
    parameters: JSONDict
    read_only: bool = False


@dataclass(frozen=True, slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments: JSONDict


@dataclass(frozen=True, slots=True)
class ToolOutput:
    call_id: str
    name: str
    content: str
    is_error: bool = False
    duration_ms: float = 0.0
    diff_preview: str | None = None


@dataclass(frozen=True, slots=True)
class Message:
    role: str  # "system" | "user" | "assistant" | "tool"
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None
    reasoning: str | None = None

    def to_record(self) -> JSONDict:
        record: JSONDict = {"role": self.role, "content": self.content}
        if self.tool_calls:
            record["tool_calls"] = [
                {"call_id": tc.call_id, "name": tc.name, "arguments": tc.arguments}
                for tc in self.tool_calls
            ]
        if self.tool_call_id is not None:
            record["tool_call_id"] = self.tool_call_id
        if self.name is not None:
            record["name"] = self.name
        if self.reasoning is not None:
            record["reasoning"] = self.reasoning
        return record

    @classmethod
    def from_record(cls, raw: JSONDict) -> Message:
        calls = tuple(
            ToolCall(
                call_id=str(item["call_id"]),
                name=str(item["name"]),
                arguments=dict(item["arguments"]),
            )
            for item in raw.get("tool_calls", ())
        )
        return cls(
            role=str(raw["role"]),
            content=str(raw.get("content", "")),
            tool_calls=calls,
            tool_call_id=raw.get("tool_call_id"),
            name=raw.get("name"),
            reasoning=raw.get("reasoning"),
        )


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    tool_name: str
    summary: str
    reason: str
    preview: str = ""


@dataclass(frozen=True, slots=True)
class StreamEvent:
    kind: str  # "reasoning_delta" | "text_delta" | "tool_start" | "tool_end" | "snapshot"
    text: str = ""
    tool_call: ToolCall | None = None
    tool_output: ToolOutput | None = None
    metadata: JSONDict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LLMResponse:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    reasoning: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    ttft_ms: float = 0.0


@dataclass(frozen=True, slots=True)
class TurnResult:
    answer: str
    steps: int
    tool_calls_count: int
    parallel_batches: int
    elapsed_ms: float
    ttft_ms: float
    input_tokens: int
    output_tokens: int
    snapshot_id: str | None = None
