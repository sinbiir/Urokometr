"""OpenAI-совместимый клиент конкурсного API GigaChat.

Адрес сервера, ключ и модели задаются через LLM_BASE_URL, LLM_API_KEY и LLM_MODEL.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Protocol

log = logging.getLogger(__name__)


class LLMError(Exception):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class LLMReply:
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)

    def to_message(self) -> dict:
        message: dict = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            message["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                for c in self.tool_calls
            ]
        return message


class LLMClient(Protocol):
    async def chat(self, messages: list[dict], tools: list[dict] | None = None, aux: bool = False) -> LLMReply:
        """aux=True — вспомогательный запрос (генерация и проверка вопросов), для него можно задать модель быстрее."""
        ...


class OpenAICompatClient:
    def __init__(self, api_key: str, base_url: str, model: str, aux_model: str = "", timeout: float = 120.0) -> None:
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=2)
        self._model = model
        self._aux_model = aux_model or model

    async def chat(self, messages: list[dict], tools: list[dict] | None = None, aux: bool = False) -> LLMReply:
        from openai import OpenAIError

        kwargs: dict = {"model": self._aux_model if aux else self._model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
        try:
            response = await self._client.chat.completions.create(**kwargs)
        except OpenAIError as exc:
            raise LLMError(str(exc)) from exc
        if not response.choices:
            raise LLMError("Модель вернула пустой ответ.")
        message = response.choices[0].message
        calls = [
            ToolCall(id=c.id, name=c.function.name, arguments=c.function.arguments or "{}")
            for c in (message.tool_calls or [])
            if getattr(c, "function", None) is not None
        ]
        return LLMReply(content=message.content, tool_calls=calls)


class MonitoredLLM:
    """Сообщает монитору о каждом удачном и неудачном обращении к модели."""

    def __init__(self, inner: LLMClient, monitor) -> None:  # noqa: ANN001
        self._inner = inner
        self._monitor = monitor

    async def chat(self, messages: list[dict], tools: list[dict] | None = None, aux: bool = False) -> LLMReply:
        try:
            reply = await self._inner.chat(messages, tools=tools, aux=aux)
        except LLMError as exc:
            await self._monitor.failure("Языковая модель", str(exc))
            raise
        await self._monitor.success("Языковая модель")
        return reply


def parse_json(text: str) -> dict:
    """Достаёт JSON-объект из ответа модели, даже если он обёрнут в ```json ... ``` или текст."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    try:
        data = json.loads(cleaned)
    except ValueError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise LLMError("Модель вернула ответ не в формате JSON.") from None
        try:
            data = json.loads(cleaned[start : end + 1])
        except ValueError as exc:
            raise LLMError("Модель вернула ответ не в формате JSON.") from exc
    if not isinstance(data, dict):
        raise LLMError("Модель вернула JSON, но не объект.")
    return data


async def chat_json(llm: LLMClient, system: str, user: str, attempts: int = 2) -> dict:
    """Вспомогательный запрос с ответом строго в JSON; при неудачном разборе повторяется."""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    last_error: LLMError | None = None
    for _ in range(attempts):
        reply = await llm.chat(messages, aux=True)
        try:
            return parse_json(reply.content or "")
        except LLMError as exc:
            last_error = exc
            log.warning("Ответ модели не разобран как JSON, повторяю запрос")
    raise last_error or LLMError("Модель не ответила.")
