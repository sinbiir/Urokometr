"""Проверяет API без polling и отправки сообщений пользователям Telegram.

--llm дополнительно расходует небольшую квоту на проверочный вызов инструмента.
Не выводит токены, HTTP-заголовки или содержимое ответов сервисов.
"""

import argparse
import asyncio

import httpx

from assistant.config import Settings
from assistant.llm.client import OpenAICompatClient


async def check(probe_llm: bool) -> bool:
    settings = Settings()
    ok = True
    async with httpx.AsyncClient(timeout=30) as http:
        try:
            response = await http.get(f"https://api.telegram.org/bot{settings.bot_token}/getMe")
            telegram_ok = response.status_code == 200 and response.json().get("ok") is True
            print("Telegram getMe:", "OK" if telegram_ok else f"FAIL HTTP {response.status_code}")
            ok &= telegram_ok
        except Exception as exc:
            print("Telegram getMe: FAIL", type(exc).__name__)
            ok = False
        try:
            response = await http.get(
                settings.llm_base_url.rstrip("/") + "/models",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            )
            model_ok = response.status_code == 200
            if model_ok:
                ids = {item.get("id") for item in response.json().get("data", [])}
                model_ok = settings.llm_model in ids
            print("LLM /models and configured model:", "OK" if model_ok else f"FAIL HTTP {response.status_code}")
            ok &= model_ok
        except Exception as exc:
            print("LLM /models: FAIL", type(exc).__name__)
            ok = False
    if probe_llm:
        client = OpenAICompatClient(
            settings.llm_api_key, settings.llm_base_url, settings.llm_model, timeout=settings.llm_timeout
        )
        try:
            reply = await client.chat(
                [{"role": "user", "content": "Проверка подключения. Вызови deployment_probe с аргументом value=ok."}],
                tools=[{
                    "type": "function",
                    "function": {
                        "name": "deployment_probe", "description": "Тест соединения, не выполняет действий.",
                        "parameters": {
                            "type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"],
                        },
                    },
                }],
            )
            import json

            called = any(
                call.name == "deployment_probe" and json.loads(call.arguments).get("value") == "ok"
                for call in reply.tool_calls
            )
            print("LLM tool calling:", "OK" if called else "FAIL: tool call not returned")
            ok &= called
        except Exception as exc:
            print("LLM tool calling: FAIL", type(exc).__name__)
            ok = False
        finally:
            await client._client.close()
    return ok


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--llm", action="store_true")
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(check(args.llm)) else 1)
