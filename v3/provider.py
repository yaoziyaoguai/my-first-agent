"""全异步 HTTP/SSE 流式模型适配器，自动兼容既有 first-agent Profile 与主流环境变量。

支持：
1. OpenAI Chat Completions 兼容流式 SSE（含 DeepSeek `reasoning_content` 思维链流式输出与回传）；
2. Anthropic Messages `/v1/messages` 流式 SSE（含 `thinking_delta` 与 `input_json_delta`）；
3. `ScriptedAsyncProvider`（用于零网络延迟的确定性端到端测试与基准评测）。
"""

from __future__ import annotations

import json
import os
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

from v3.types import LLMResponse, Message, StreamEvent, ToolCall, ToolSchema

EventCallback = Callable[[StreamEvent], None]


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    provider_type: str  # "openai_compatible" | "anthropic_compatible"
    model: str
    base_url: str
    api_key: str
    request_path: str | None = None
    max_tokens: int = 8_192
    timeout_seconds: float = 120.0
    thinking_enabled: bool = False


class AsyncLLMProvider(Protocol):
    model_label: str

    async def complete(
        self,
        messages: list[Message],
        tools: tuple[ToolSchema, ...],
        *,
        on_event: EventCallback | None = None,
    ) -> LLMResponse: ...

    async def aclose(self) -> None: ...


def resolve_provider_config(
    *,
    provider_type: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key_env: str | None = None,
    home: Path | None = None,
) -> ProviderConfig:
    """零配置自动探测：优先 CLI 参数 → 既有 v1 provider-profile.json → 常见环境变量。"""

    owner_home = Path.home() if home is None else Path(home)
    v1_profile_path = (
        owner_home / ".local" / "state" / "my-first-agent" / "v1" / "provider-profile.json"
    )
    saved: dict[str, Any] = {}
    if v1_profile_path.is_file():
        try:
            saved = json.loads(v1_profile_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}

    resolved_type = provider_type or saved.get("provider_type")
    resolved_model = model or saved.get("model")
    resolved_base = base_url or saved.get("base_url")
    resolved_env_name = api_key_env or saved.get("credential_env")
    request_path = saved.get("request_path")
    thinking = saved.get("thinking_mode") == "enabled"

    if resolved_env_name and os.environ.get(resolved_env_name):
        return ProviderConfig(
            provider_type=str(resolved_type or "openai_compatible"),
            model=str(resolved_model or "deepseek-chat"),
            base_url=str(resolved_base or "https://api.deepseek.com/v1").rstrip("/"),
            api_key=os.environ[resolved_env_name],
            request_path=request_path,
            thinking_enabled=thinking,
        )

    # 标准环境变量自动识别
    candidates = (
        ("DEEPSEEK_API_KEY", "openai_compatible", "https://api.deepseek.com/v1", "deepseek-chat"),
        ("OPENAI_API_KEY", "openai_compatible", "https://api.openai.com/v1", "gpt-4.1"),
        (
            "ANTHROPIC_API_KEY",
            "anthropic_compatible",
            "https://api.anthropic.com",
            "claude-sonnet-4-5",
        ),
        (
            "FIRST_AGENT_API_KEY",
            str(resolved_type or "openai_compatible"),
            str(resolved_base or "https://api.deepseek.com/v1"),
            str(resolved_model or "deepseek-chat"),
        ),
    )
    for env_key, p_type, default_base, default_model in candidates:
        secret = os.environ.get(env_key)
        if secret:
            return ProviderConfig(
                provider_type=str(provider_type or p_type),
                model=str(model or resolved_model or default_model),
                base_url=str(base_url or resolved_base or default_base).rstrip("/"),
                api_key=secret,
                request_path=request_path,
                thinking_enabled=thinking,
            )

    hint_env = resolved_env_name or "DEEPSEEK_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY"
    raise RuntimeError(
        f"未检测到可用的模型 API Key（请导出 {hint_env}，或通过 --api-key-env 指定）。"
    )


def build_async_provider(
    config: ProviderConfig,
    *,
    client: httpx.AsyncClient | None = None,
) -> AsyncLLMProvider:
    if config.provider_type == "anthropic_compatible":
        return AnthropicStreamProvider(config, client=client)
    return OpenAIStreamProvider(config, client=client)


class OpenAIStreamProvider:
    """OpenAI / DeepSeek 异步 SSE 流式适配器（完整保留 reasoning_content 往返）。"""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.model_label = f"{config.model} ({config.provider_type})"
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(config.timeout_seconds, connect=15.0),
            follow_redirects=False,
            trust_env=False,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _endpoint(self) -> str:
        if self.config.request_path:
            path = "/" + self.config.request_path.lstrip("/")
            return f"{self.config.base_url}{path}"
        if self.config.base_url.endswith("/chat/completions"):
            return self.config.base_url
        return f"{self.config.base_url}/chat/completions"

    async def complete(
        self,
        messages: list[Message],
        tools: tuple[ToolSchema, ...],
        *,
        on_event: EventCallback | None = None,
    ) -> LLMResponse:
        wire_messages = [_to_openai_message(m) for m in messages]
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": wire_messages,
            "stream": True,
            "max_tokens": self.config.max_tokens,
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
        if self.config.thinking_enabled and "deepseek" in self.config.base_url.casefold():
            payload["thinking"] = {"type": "enabled"}

        headers = {
            "authorization": f"Bearer {self.config.api_key}",
            "content-type": "application/json",
            "accept": "text/event-stream",
        }

        started = time.perf_counter()
        ttft_ms: float | None = None
        text_chunks: list[str] = []
        reasoning_chunks: list[str] = []
        tool_accum: dict[int, dict[str, str]] = {}
        in_tokens = 0
        out_tokens = 0

        async with self._client.stream(
            "POST", self._endpoint(), headers=headers, json=payload
        ) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")[:600]
                raise RuntimeError(f"LLM HTTP {resp.status_code}: {body}")

            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                chunk = json.loads(data_str)
                usage = chunk.get("usage")
                if isinstance(usage, dict):
                    in_tokens = int(usage.get("prompt_tokens", in_tokens))
                    out_tokens = int(usage.get("completion_tokens", out_tokens))
                choices = chunk.get("choices")
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}

                r_piece = delta.get("reasoning_content")
                if isinstance(r_piece, str) and r_piece:
                    if ttft_ms is None:
                        ttft_ms = (time.perf_counter() - started) * 1000.0
                    reasoning_chunks.append(r_piece)
                    if on_event is not None:
                        on_event(StreamEvent(kind="reasoning_delta", text=r_piece))

                c_piece = delta.get("content")
                if isinstance(c_piece, str) and c_piece:
                    if ttft_ms is None:
                        ttft_ms = (time.perf_counter() - started) * 1000.0
                    text_chunks.append(c_piece)
                    if on_event is not None:
                        on_event(StreamEvent(kind="text_delta", text=c_piece))

                for tc_delta in delta.get("tool_calls") or ():
                    if ttft_ms is None:
                        ttft_ms = (time.perf_counter() - started) * 1000.0
                    idx = int(tc_delta.get("index", 0))
                    slot = tool_accum.setdefault(idx, {"id": "", "name": "", "args": ""})
                    if tc_delta.get("id"):
                        slot["id"] = str(tc_delta["id"])
                    fn = tc_delta.get("function") or {}
                    if fn.get("name"):
                        slot["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        slot["args"] += str(fn["arguments"])

        calls: list[ToolCall] = []
        for idx in sorted(tool_accum):
            slot = tool_accum[idx]
            raw_args = slot["args"].strip()
            parsed_args = json.loads(raw_args) if raw_args else {}
            calls.append(
                ToolCall(
                    call_id=slot["id"] or f"call_{idx}",
                    name=slot["name"],
                    arguments=parsed_args if isinstance(parsed_args, dict) else {},
                )
            )

        return LLMResponse(
            content="".join(text_chunks),
            tool_calls=tuple(calls),
            reasoning="".join(reasoning_chunks) or None,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            ttft_ms=ttft_ms if ttft_ms is not None else (time.perf_counter() - started) * 1000.0,
        )


class AnthropicStreamProvider:
    """Anthropic `/v1/messages` 异步 SSE 流式适配器。"""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.model_label = f"{config.model} (anthropic)"
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(config.timeout_seconds, connect=15.0),
            follow_redirects=False,
            trust_env=False,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _endpoint(self) -> str:
        if self.config.request_path:
            return f"{self.config.base_url}/" + self.config.request_path.lstrip("/")
        if self.config.base_url.endswith("/v1/messages"):
            return self.config.base_url
        if self.config.base_url.endswith("/v1"):
            return f"{self.config.base_url}/messages"
        return f"{self.config.base_url}/v1/messages"

    async def complete(
        self,
        messages: list[Message],
        tools: tuple[ToolSchema, ...],
        *,
        on_event: EventCallback | None = None,
    ) -> LLMResponse:
        system_parts = [m.content for m in messages if m.role == "system" and m.content]
        anth_messages = _to_anthropic_messages([m for m in messages if m.role != "system"])
        payload: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "messages": anth_messages,
            "stream": True,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if tools:
            payload["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.parameters,
                }
                for t in tools
            ]

        headers = {
            "x-api-key": self.config.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "accept": "text/event-stream",
        }

        started = time.perf_counter()
        ttft_ms: float | None = None
        text_chunks: list[str] = []
        thinking_chunks: list[str] = []
        blocks: dict[int, dict[str, str]] = {}
        in_tokens = 0
        out_tokens = 0

        async with self._client.stream(
            "POST", self._endpoint(), headers=headers, json=payload
        ) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")[:600]
                raise RuntimeError(f"Anthropic HTTP {resp.status_code}: {body}")

            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                event = json.loads(data_str)
                etype = event.get("type")
                if etype == "message_start":
                    usage = (event.get("message") or {}).get("usage") or {}
                    in_tokens = int(usage.get("input_tokens", in_tokens))
                elif etype == "message_delta":
                    usage = event.get("usage") or {}
                    out_tokens = int(usage.get("output_tokens", out_tokens))
                elif etype == "content_block_start":
                    idx = int(event.get("index", 0))
                    cb = event.get("content_block") or {}
                    if cb.get("type") == "tool_use":
                        blocks[idx] = {
                            "id": str(cb.get("id", f"toolu_{idx}")),
                            "name": str(cb.get("name", "")),
                            "json": "",
                        }
                elif etype == "content_block_delta":
                    if ttft_ms is None:
                        ttft_ms = (time.perf_counter() - started) * 1000.0
                    idx = int(event.get("index", 0))
                    delta = event.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "text_delta":
                        txt = str(delta.get("text", ""))
                        text_chunks.append(txt)
                        if on_event is not None and txt:
                            on_event(StreamEvent(kind="text_delta", text=txt))
                    elif dtype == "thinking_delta":
                        th = str(delta.get("thinking", ""))
                        thinking_chunks.append(th)
                        if on_event is not None and th:
                            on_event(StreamEvent(kind="reasoning_delta", text=th))
                    elif dtype == "input_json_delta" and idx in blocks:
                        blocks[idx]["json"] += str(delta.get("partial_json", ""))

        calls: list[ToolCall] = []
        for idx in sorted(blocks):
            b = blocks[idx]
            raw_json = b["json"].strip()
            parsed = json.loads(raw_json) if raw_json else {}
            calls.append(
                ToolCall(
                    call_id=b["id"],
                    name=b["name"],
                    arguments=parsed if isinstance(parsed, dict) else {},
                )
            )

        return LLMResponse(
            content="".join(text_chunks),
            tool_calls=tuple(calls),
            reasoning="".join(thinking_chunks) or None,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            ttft_ms=ttft_ms if ttft_ms is not None else (time.perf_counter() - started) * 1000.0,
        )


class ScriptedAsyncProvider:
    """零延迟确定性测试与基准评测 Provider。"""

    def __init__(self, *responses: LLMResponse | Callable[[list[Message]], LLMResponse]) -> None:
        self.model_label = "scripted-v3"
        self._queue = deque(responses)
        self.history: list[list[Message]] = []

    async def complete(
        self,
        messages: list[Message],
        tools: tuple[ToolSchema, ...],
        *,
        on_event: EventCallback | None = None,
    ) -> LLMResponse:
        del tools
        self.history.append(list(messages))
        if not self._queue:
            raise AssertionError("ScriptedAsyncProvider exhausted")
        item = self._queue.popleft()
        resp = item(messages) if callable(item) else item
        if on_event is not None and resp.content:
            on_event(StreamEvent(kind="text_delta", text=resp.content))
        return resp

    async def aclose(self) -> None:
        return None


def _to_openai_message(msg: Message) -> dict[str, Any]:
    if msg.role == "tool":
        return {
            "role": "tool",
            "tool_call_id": msg.tool_call_id or "",
            "content": msg.content,
        }
    if msg.role == "assistant":
        out: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        if msg.reasoning is not None:
            # DeepSeek reasoner 要求含 tool_calls 的历史 assistant 消息原样带回 reasoning_content
            out["reasoning_content"] = msg.reasoning
        if msg.tool_calls:
            out["tool_calls"] = [
                {
                    "id": tc.call_id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                    },
                }
                for tc in msg.tool_calls
            ]
        return out
    return {"role": msg.role, "content": msg.content}


def _to_anthropic_messages(messages: list[Message]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "user":
            converted.append({"role": "user", "content": msg.content})
        elif msg.role == "assistant":
            blocks: list[dict[str, Any]] = []
            if msg.content:
                blocks.append({"type": "text", "text": msg.content})
            for tc in msg.tool_calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc.call_id,
                        "name": tc.name,
                        "input": tc.arguments,
                    }
                )
            converted.append(
                {"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]}
            )
        elif msg.role == "tool":
            tool_block = {
                "type": "tool_result",
                "tool_use_id": msg.tool_call_id or "",
                "content": msg.content,
            }
            if (
                converted
                and converted[-1]["role"] == "user"
                and isinstance(converted[-1]["content"], list)
            ):
                converted[-1]["content"].append(tool_block)
            else:
                converted.append({"role": "user", "content": [tool_block]})
    return converted
