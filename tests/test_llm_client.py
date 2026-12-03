"""Клиент LLM проверяется на настоящем HTTP-сервере, который отвечает в формате OpenAI chat completions."""

import asyncio
import socket

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from assistant.llm.client import LLMError, OpenAICompatClient, chat_json, parse_json
from assistant.llm.tools import schemas_for


def _completion(message: dict) -> dict:
    return {
        "id": "cmpl-1", "object": "chat.completion", "created": 1, "model": "GigaChat/GigaChat-4-708B-A41",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", **message}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@pytest.fixture
async def server():
    app = FastAPI()
    app.state.requests = []

    @app.post("/api/v1/chat/completions")
    async def completions(request: Request):
        body = await request.json()
        app.state.requests.append({"auth": request.headers.get("authorization"), **body})
        if body["model"] == "broken":
            return JSONResponse({"error": {"message": "model not found"}}, status_code=404)
        if body.get("tools"):
            call = {"id": "call_1", "type": "function", "function": {"name": "get_tasks", "arguments": '{"child": "Петя"}'}}
            return _completion({"content": None, "tool_calls": [call]})
        return _completion({"content": '```json\n{"questions": []}\n```'})

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    web = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    task = asyncio.create_task(web.serve(sockets=[sock]))
    while not web.started:
        await asyncio.sleep(0.01)
    yield app, f"http://127.0.0.1:{sock.getsockname()[1]}/api/v1"
    web.should_exit = True
    await task


async def test_client_speaks_openai_protocol(server):
    app, base_url = server
    client = OpenAICompatClient("sk-test", base_url, "GigaChat/GigaChat-4-708B-A41", aux_model="GigaChat/GigaChat-4-37B-A3")

    reply = await client.chat([{"role": "user", "content": "Какие задания у Пети?"}], tools=schemas_for("parent"))
    assert reply.content is None
    assert [(c.id, c.name, c.arguments) for c in reply.tool_calls] == [("call_1", "get_tasks", '{"child": "Петя"}')]
    assert reply.to_message()["tool_calls"][0]["function"]["name"] == "get_tasks"

    sent = app.state.requests[0]
    assert sent["auth"] == "Bearer sk-test" and sent["model"] == "GigaChat/GigaChat-4-708B-A41"
    assert {t["function"]["name"] for t in sent["tools"]} >= {"create_task", "get_calendar_events", "get_weather"}
    # параметры, которые рассуждающие модели не принимают, не отправляются
    assert "temperature" not in sent and "max_tokens" not in sent

    assert await chat_json(client, "Верни JSON", "вопросы") == {"questions": []}
    assert app.state.requests[-1]["model"] == "GigaChat/GigaChat-4-37B-A3"  # вспомогательный запрос ушёл в быструю модель

    with pytest.raises(LLMError):
        await OpenAICompatClient("sk-test", base_url, "broken").chat([{"role": "user", "content": "?"}])


def test_parse_json_variants():
    assert parse_json('{"a": 1}') == {"a": 1}
    assert parse_json('Вот ответ:\n{"a": {"b": 2}}\nГотово.') == {"a": {"b": 2}}
    for bad in ("", "нет json", "[1, 2]"):
        with pytest.raises(LLMError):
            parse_json(bad)
