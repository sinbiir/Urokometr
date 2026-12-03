"""Отдельный запуск демо-дневника: python -m diary_site [порт]."""

import os
import sys

import uvicorn

from diary_site import create_app

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8001
    app = create_app(
        os.environ.get("DIARY_DB_PATH", "./data/diary.db"),
        os.environ.get("DIARY_TEACHER_PASSWORD", ""),
    )
    uvicorn.run(app, host="127.0.0.1", port=port)
