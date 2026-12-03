"""Создаёт закрытый файл окружения для VPS из локального .env без вывода секретов."""

import argparse
import os
from pathlib import Path

from dotenv import dotenv_values


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default=".env")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    source = Path(args.source)
    if not source.is_file():
        raise SystemExit("Файл настроек не найден; создайте .env из .env.example.")
    values = {k: v or "" for k, v in dotenv_values(source, interpolate=False).items()}
    values.update(
        PUBLIC_BASE_URL="https://urokometr.fun",
        WEB_HOST="127.0.0.1",
        WEB_PORT="8080",
        DATABASE_URL="sqlite+aiosqlite:////var/lib/urokometr/assistant.db",
        DIARY_DB_PATH="/var/lib/urokometr/diary.db",
        DIARY_BASE_URL="http://127.0.0.1:8080/diary",
        WHISPER_MODEL="small",
        WHISPER_DEVICE="cpu",
        WHISPER_COMPUTE_TYPE="int8",
        WHISPER_CPU_THREADS="1",
    )
    # Двойные кавычки совместимы с systemd EnvironmentFile, $ не интерполируется.
    lines = []
    for key, value in values.items():
        if not key.isidentifier() or "\n" in value or "\r" in value:
            raise SystemExit("Имя параметра или многострочное значение недопустимо.")
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{key}="{escaped}"')
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as output:
        output.write("\n".join(lines) + "\n")
    print("Конфигурация VPS сохранена с правами 0600; секреты не выводятся.")


if __name__ == "__main__":
    main()
