"""Provider data models — request/response/info types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Message:
    role: str  # "system" | "user" | "assistant" | "tool"
    content: str
    #: On an assistant message: the tool calls the model made in that turn.
    tool_calls: list[ToolCall] = field(default_factory=list)
    #: On a tool message: the id of the call it answers. Without one (e.g. RAG
    #: context) providers receive the message as plain context.
    tool_call_id: str | None = None


@dataclass
class ToolCall:
    """A tool call requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class CompletionRequest:
    """A request to a ModelProvider's complete() or stream() method."""

    messages: list[Message]
    model: str
    temperature: float = 0.7
    max_tokens: int | None = None
    stream: bool = False
    tools: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, object] = field(default_factory=dict)


@dataclass
class UsageInfo:
    """Token and cost accounting for a completion."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost: float = 0.0


@dataclass
class CompletionResult:
    """Result returned from ModelProvider.complete()."""

    text: str
    model: str
    usage: UsageInfo
    finish_reason: str = "stop"
    tool_calls: list[ToolCall] = field(default_factory=list)


@dataclass
class Chunk:
    """A single token/delta from a streaming completion."""

    text: str
    finish_reason: str | None = None


@dataclass
class ResidencyInfo:
    """Declared geographic residency for a provider endpoint."""

    region: str = ""
    jurisdiction: str = ""
    source_url: str = ""


@dataclass
class ProviderInfo:
    """Static metadata about a ModelProvider instance."""

    name: str
    provider_type: str  # e.g. "anthropic", "openai_compatible"
    models: list[str]
    residency: ResidencyInfo
    supports_streaming: bool = True
    supports_embeddings: bool = False
