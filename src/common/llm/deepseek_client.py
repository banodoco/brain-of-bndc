"""OpenAI-compatible client for DeepSeek chat/tool calls.

Defaults to the Modal-hosted DeepSeek V4.1 Flash endpoint. Override the
endpoint with ``DEEPSEEK_BASE_URL`` and supply the workspace proxy token via
``DEEPSEEK_API_KEY``.
"""

from __future__ import annotations

import json
import logging
import os
from types import SimpleNamespace
from typing import Any, Dict, List, Sequence, Union

from openai import AsyncOpenAI

from .base_client import BaseLLMClient

logger = logging.getLogger(__name__)

MODAL_DEEPSEEK_BASE_URL = (
    "https://peteromallet--ep-deepseek-v4-1-flash-server.us-west.modal.direct/v1"
)
DEFAULT_REASONING_EFFORT = "high"


class DeepSeekClient(BaseLLMClient):
    """DeepSeek client using the OpenAI-compatible API surface."""

    def __init__(self) -> None:
        api_key = os.getenv("DEEPSEEK_API_KEY")
        if not api_key:
            raise ValueError("DEEPSEEK_API_KEY not found in environment")
        base_url = os.getenv("DEEPSEEK_BASE_URL", MODAL_DEEPSEEK_BASE_URL)
        self.client = AsyncOpenAI(api_key=api_key, base_url=base_url)

    async def generate_chat_completion(
        self,
        model: str,
        system_prompt: str,
        messages: List[Dict[str, Union[str, List[Dict[str, Any]]]]],
        **kwargs: Any,
    ) -> Any:
        """Generate a DeepSeek response.

        When tools are supplied, returns an Anthropic-like response object with
        ``content`` blocks so TopicEditor can reuse its existing tool loop.
        Without tools, returns the assistant text for BaseLLMClient compatibility.
        """
        tools = kwargs.get("tools")
        openai_messages = self._to_openai_messages(system_prompt, messages)
        params: Dict[str, Any] = {
            "model": model,
            "messages": openai_messages,
            "stream": False,
        }
        if tools:
            params["tools"] = self._to_openai_tools(tools)
        tool_choice = self._to_openai_tool_choice(kwargs.get("tool_choice"))
        if tool_choice is not None:
            params["tool_choice"] = tool_choice

        response_format = kwargs.get("response_format")
        if response_format is not None and not tools:
            # JSON mode for structured outputs; not combined with tool calls.
            params["response_format"] = response_format

        max_tokens = kwargs.get("max_tokens") or kwargs.get("max_completion_tokens")
        if max_tokens is not None:
            params["max_tokens"] = max_tokens
        for name in ("temperature", "top_p", "frequency_penalty", "presence_penalty", "seed"):
            if kwargs.get(name) is not None:
                params[name] = kwargs[name]

        reasoning_effort = (
            kwargs.get("reasoning_effort")
            or getattr(self, "default_reasoning_effort", None)
            or os.getenv("LLM_REASONING_EFFORT")
            or DEFAULT_REASONING_EFFORT
        )
        thinking_enabled = kwargs.get("thinking_enabled")
        if thinking_enabled is None:
            thinking_enabled = getattr(
                self, "default_thinking_enabled", _env_flag("LLM_THINKING_ENABLED", True)
            )

        response = await self.client.chat.completions.create(**params)
        if tools:
            return self._to_anthropic_like_response(response)
        message = response.choices[0].message if response.choices else None
        return (getattr(message, "content", None) or "").strip()

    def _apply_reasoning(
        self,
        params: Dict[str, Any],
        reasoning_effort: Any,
        thinking_enabled: bool,
    ) -> None:
        """Route reasoning controls into the request params.

        The Modal DeepSeek V4.1 server gates reasoning on ``reasoning_effort``
        (``none``/``low``/``high``/``xhigh``/``max``) and ignores DeepSeek's
        native ``extra_body.thinking`` field, so ``thinking_enabled`` is
        translated to an explicit effort: ``none`` when disabled, otherwise
        the configured effort or ``high``. Subclasses pointed at other
        gateways (e.g. OpenRouter) override this to translate the same
        controls into that gateway's native params.
        """
        if not thinking_enabled:
            params["reasoning_effort"] = "none"
        else:
            params["reasoning_effort"] = reasoning_effort or DEFAULT_REASONING_EFFORT


    def _to_openai_messages(
        self,
        system_prompt: str,
        messages: Sequence[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = [{"role": "system", "content": str(system_prompt or "")}]
        for message in messages or []:
            role = message.get("role")
            content = message.get("content")
            if role == "assistant" and isinstance(content, list):
                raw_assistant = self._raw_openai_assistant_message(content)
                if raw_assistant is not None:
                    out.append(raw_assistant)
                    continue

                text_parts: List[str] = []
                tool_calls: List[Dict[str, Any]] = []
                reasoning_content: str | None = None
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and block.get("text"):
                        text_parts.append(str(block.get("text")))
                    elif block.get("type") == "reasoning_content" and block.get("reasoning_content"):
                        reasoning_content = str(block.get("reasoning_content"))
                    elif block.get("type") == "tool_use":
                        tool_calls.append({
                            "id": str(block.get("id") or ""),
                            "type": "function",
                            "function": {
                                "name": str(block.get("name") or ""),
                                "arguments": json.dumps(block.get("input") or {}),
                            },
                        })
                row: Dict[str, Any] = {
                    "role": "assistant",
                    "content": "\n\n".join(text_parts) if text_parts else None,
                }
                if tool_calls:
                    row["tool_calls"] = tool_calls
                if reasoning_content:
                    row["reasoning_content"] = reasoning_content
                out.append(row)
            elif role == "user" and isinstance(content, list):
                text_parts = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text":
                        text_parts.append(str(block.get("text") or ""))
                    elif block.get("type") == "tool_result":
                        out.append({
                            "role": "tool",
                            "tool_call_id": str(block.get("tool_use_id") or ""),
                            "content": str(block.get("content") or ""),
                        })
                if text_parts:
                    out.append({"role": "user", "content": "\n\n".join(text_parts)})
            else:
                out.append({"role": role or "user", "content": _content_to_text(content)})
        return out

    def _to_openai_tools(self, tools: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        converted: List[Dict[str, Any]] = []
        for tool in tools or []:
            converted.append({
                "type": "function",
                "function": {
                    "name": tool.get("name"),
                    "description": tool.get("description") or "",
                    "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
                },
            })
        return converted

    def _to_openai_tool_choice(self, tool_choice: Any) -> Any:
        if not isinstance(tool_choice, dict):
            return tool_choice
        if tool_choice.get("type") == "tool" and tool_choice.get("name"):
            return {
                "type": "function",
                "function": {"name": str(tool_choice["name"])},
            }
        return tool_choice

    def _to_anthropic_like_response(self, response: Any) -> Any:
        choice = response.choices[0] if response.choices else None
        message = choice.message if choice else None
        content_blocks: List[Any] = []
        raw_message = _message_to_dict(message)
        if raw_message:
            content_blocks.append(SimpleNamespace(
                type="openai_assistant_message",
                message=raw_message,
            ))
        reasoning_content = _get_message_extra(message, "reasoning_content") if message is not None else None
        if reasoning_content:
            content_blocks.append(SimpleNamespace(
                type="reasoning_content",
                reasoning_content=str(reasoning_content),
            ))
        text = getattr(message, "content", None) if message is not None else None
        if text:
            content_blocks.append(SimpleNamespace(type="text", text=text))
        for tool_call in getattr(message, "tool_calls", None) or []:
            function = getattr(tool_call, "function", None)
            raw_args = getattr(function, "arguments", "") or "{}"
            try:
                parsed_args = json.loads(raw_args)
            except json.JSONDecodeError:
                parsed_args = {}
            content_blocks.append(SimpleNamespace(
                type="tool_use",
                id=getattr(tool_call, "id", None),
                name=getattr(function, "name", None),
                input=parsed_args,
            ))

        usage = getattr(response, "usage", None)

        def _usage_attr(name: str, default=0):
            if usage is None:
                return default
            if isinstance(usage, dict):
                return usage.get(name, default)
            return getattr(usage, name, default)

        def _usage_int(name: str, default: int = 0) -> int:
            value = _usage_attr(name, default)
            try:
                return int(value)
            except (TypeError, ValueError, OverflowError):
                return default

        prompt_tokens = _usage_int("prompt_tokens")
        completion_tokens = _usage_int("completion_tokens")
        # DeepSeek's OpenAI-compatible API reports context-cache splits as
        # prompt_cache_hit_tokens / prompt_cache_miss_tokens. Some gateways only
        # expose the nested OpenAI-schema form, so fall back to that. Neutral
        # normalized names (cache_hit/miss_input_tokens) avoid Anthropic's
        # cache-*creation*-specific pricing semantics.
        cache_hit = _usage_int("prompt_cache_hit_tokens")
        cache_miss = _usage_int("prompt_cache_miss_tokens")
        if not cache_hit and not cache_miss:
            details = _usage_attr("prompt_tokens_details", None)
            if details is not None:
                nested = details.get("cached_tokens") if isinstance(details, dict) else getattr(details, "cached_tokens", None)
                try:
                    cache_hit = int(nested)
                except (TypeError, ValueError, OverflowError):
                    cache_hit = 0
                cache_miss = max(0, prompt_tokens - cache_hit)
        normalized_usage = SimpleNamespace(
            input_tokens=prompt_tokens,
            output_tokens=completion_tokens,
            cache_hit_input_tokens=cache_hit,
            cache_miss_input_tokens=cache_miss,
        )
        return SimpleNamespace(
            content=content_blocks,
            stop_reason=getattr(choice, "finish_reason", None) if choice else None,
            usage=normalized_usage,
            raw_response=response,
        )

    @staticmethod
    def _raw_openai_assistant_message(content: Sequence[Dict[str, Any]]) -> Dict[str, Any] | None:
        for block in content:
            if isinstance(block, dict) and block.get("type") == "openai_assistant_message":
                raw = block.get("message")
                if isinstance(raw, dict):
                    row = dict(raw)
                    row["role"] = "assistant"
                    return row
        return None


def _get_message_extra(message: Any, name: str) -> Any:
    value = getattr(message, name, None)
    if value is not None:
        return value
    extra = getattr(message, "model_extra", None)
    if isinstance(extra, dict):
        return extra.get(name)
    if isinstance(message, dict):
        return message.get(name)
    return None


def _message_to_dict(message: Any) -> Dict[str, Any]:
    if message is None:
        return {}
    if hasattr(message, "model_dump"):
        data = message.model_dump(exclude_none=True)
    elif isinstance(message, dict):
        data = {key: value for key, value in message.items() if value is not None}
    else:
        data = {
            "role": getattr(message, "role", "assistant"),
            "content": getattr(message, "content", None),
            "tool_calls": getattr(message, "tool_calls", None),
        }
        data = {key: value for key, value in data.items() if value is not None}
    data["role"] = "assistant"
    return data


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text") or block.get("content") or block))
            else:
                parts.append(str(block))
        return "\n\n".join(parts)
    return str(content or "")


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
