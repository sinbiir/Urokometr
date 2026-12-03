"""Проверка окружения перед запуском службы. Никогда не печатает значения секретов."""

from urllib.parse import urlsplit

from assistant.config import Settings


def main() -> None:
    try:
        settings = Settings()
    except Exception:
        raise SystemExit("Некорректные настройки: проверьте типы значений в файле окружения.") from None
    errors = []
    for name in ("bot_token", "llm_api_key"):
        if not getattr(settings, name):
            errors.append(f"Не задан {name.upper()}")
    if settings.web_host != "127.0.0.1" or settings.web_port != 8080:
        errors.append("Конфигурация Caddy ожидает WEB_HOST=127.0.0.1 и WEB_PORT=8080")
    google = (settings.google_client_id, settings.google_client_secret)
    if any(google):
        if not all(google) or not settings.secret_key:
            errors.append("Для Google нужны GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET и SECRET_KEY")
        url = urlsplit(settings.public_base_url)
        if url.scheme != "https" or not url.hostname or url.path not in ("", "/"):
            errors.append("PUBLIC_BASE_URL должен быть HTTPS-адресом без пути callback")
        if settings.google_client_secret.lstrip().startswith("{"):
            errors.append("GOOGLE_CLIENT_SECRET должен содержать строку client_secret, а не JSON")
    if errors:
        raise SystemExit("\n".join(errors))
    print("Конфигурация корректна. Значения секретов скрыты.")


if __name__ == "__main__":
    main()
