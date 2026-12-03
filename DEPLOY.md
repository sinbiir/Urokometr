# Деплой «Урокометра» на VPS

Целевой сервер: **89.22.228.222**, домен: **urokometr.fun**.
Схема: Caddy (HTTPS, порты 80/443) → приложение на `127.0.0.1:8080`.
Telegram работает через long polling. Бот, планировщик и веб-сервер запускаются
одной службой systemd; распознавание Whisper `small` выполняется локально.

## Текущее состояние VPS — 4 декабря 2026

Первичная подготовка из шагов 2–4 уже выполнена: код и секреты загружены, Python 3.12,
зависимости, Caddy и Whisper установлены. Базы созданы от пользователя `urokometr`.
Все 80 тестов прошли локально и на VPS. Telegram `getMe`, каталог моделей конкурсного API
и проверочный tool call GigaChat прошли. БД, веб-маршруты и STT проверены в ограничениях systemd.

На момент проверки `urokometr.fun` ещё не разрешался в IP. Службы `urokometr` и `caddy`
оставлены остановленными и выключенными из автозапуска. После обновления DNS завершите
настройку redirect URI в Google и перейдите сразу к **шагу 5**; повторная установка не нужна.
Это зафиксированное состояние подготовки, а не автоматически обновляемый статус.

## 1. DNS и Google OAuth

В панели DNS домена добавьте запись:

| Тип | Имя | Значение |
|---|---|---|
| A | `@` | `89.22.228.222` |

Не добавляйте AAAA-запись, если IPv6 сервера не настроен. Если такая запись уже есть,
она должна указывать на действительный IPv6 этого VPS. `www` приложению не нужен.
Если меняли NS-серверы, дождитесь их обновления и настройте запись A именно у нового DNS-провайдера.
Проверка с компьютера и VPS:

```bash
getent ahostsv4 urokometr.fun
```

Ожидаемый IPv4 — `89.22.228.222`. Порты TCP 80 и 443 должны быть открыты
и в панели VPS, и в firewall ОС. Caddy автоматически получает и продлевает сертификат.
Порт 8080 наружу не открывайте.

В Google Cloud включите Google Calendar API. OAuth-клиент — **Web application**:

```text
Authorized redirect URI: https://urokometr.fun/oauth/google/callback
Authorized JavaScript origins: пусто
```

В Google Auth Platform / Data Access укажите ровно три scope:

```text
https://www.googleapis.com/auth/calendar.app.created
https://www.googleapis.com/auth/calendar.calendarlist.readonly
https://www.googleapis.com/auth/calendar.events
```

Они уже прописаны в коде. Полный `.../auth/calendar` не нужен.
В режиме External / Testing добавьте Gmail участников в Test users;
для Calendar refresh token в этом режиме обычно истекает через 7 дней.
Если старому приложению уже выдавали полный доступ, отзовите старый grant в Google-аккаунте
и подключитесь заново через `/google`, чтобы старое разрешение не сохранялось.

## 2. Локальный файл настроек

Рабочие ключи храните только в `.env`, а не в `.env.example`.
Если `.env` уже подготовлен, **не перезаписывайте его** шаблоном.
Для новой установки скопируйте `.env.example` в `.env`, выставьте `chmod 600 .env` и заполните:

```dotenv
BOT_TOKEN=токен_BotFather
LLM_API_KEY=ключ_организаторов
LLM_BASE_URL=https://contest.ctai.dev/v1
LLM_MODEL=GigaChat/GigaChat-4-708B-A41
LLM_AUX_MODEL=
PUBLIC_BASE_URL=https://urokometr.fun
GOOGLE_CLIENT_ID=OAuth_Client_ID
GOOGLE_CLIENT_SECRET=только_строка_client_secret
SECRET_KEY=длинная_случайная_строка
DIARY_TEACHER_PASSWORD=отдельный_пароль
DEFAULT_TIMEZONE=Asia/Yakutsk
WHISPER_CPU_THREADS=1
```

`GOOGLE_CLIENT_SECRET` — не весь скачанный JSON. `SECRET_KEY` шифрует токены Google;
его нельзя менять при обновлении приложения. Для новой установки сгенерируйте его:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

`ADMIN_IDS` можно заполнить своим числовым Telegram ID; после запуска его сообщает `/id`.
Пароль кабинета учителя находится в `DIARY_TEACHER_PASSWORD`; логин может быть любым.

## 3. Первичная загрузка на VPS

Команды выполняются **на локальном компьютере из корня проекта**.
Нужен SSH-доступ root (для другого sudo-пользователя адаптируйте команды).

```bash
ssh root@89.22.228.222 'mkdir -p /opt/urokometr/app'
rsync -az --exclude-from=deploy/rsync.exclude ./ root@89.22.228.222:/opt/urokometr/app/

# Выходной файл создаётся с правами 0600, существующий файл не перезаписывается.
.venv/bin/python deploy/make_vps_env.py --output /tmp/urokometr-vps.env
scp /tmp/urokometr-vps.env root@89.22.228.222:/root/urokometr.env
rm /tmp/urokometr-vps.env

ssh root@89.22.228.222 'bash /opt/urokometr/app/deploy/prepare-vps.sh'
```

Если временный файл уже существует после предыдущей подготовки, используйте его
или задайте новое имя; генератор специально не перезаписывает файлы с секретами.

Скрипт устанавливает Caddy и Python 3.12 отдельно от системного Python, создаёт
пользователя `urokometr`, устанавливает закреплённые зависимости и скачивает Whisper.
Действующий `/etc/urokometr/urokometr.env` он не перезаписывает.
Службу бота скрипт **не запускает**: сначала завершите DNS/OAuth-настройку.
Пакет Caddy при первой установке может запустить свою стандартную страницу;
рабочая конфигурация применяется командой перезапуска на следующем шаге.

## 4. Пути на сервере

| Что | Путь |
|---|---|
| Исходники | `/opt/urokometr/app` |
| Python-окружение | `/opt/urokometr/venv` |
| Секреты, доступ только root | `/etc/urokometr/urokometr.env` |
| Основная SQLite-база | `/var/lib/urokometr/assistant.db` |
| База демо-дневника | `/var/lib/urokometr/diary.db` |
| Кеш Whisper | `/var/cache/urokometr/huggingface` |
| Служба приложения | `/etc/systemd/system/urokometr.service` |
| HTTPS-прокси | `/etc/caddy/Caddyfile` |

Абсолютные пути баз автоматически выставляет `make_vps_env.py`. systemd передаёт
настройки через EnvironmentFile; файл `.env` в каталоге приложения на VPS не нужен.
Служба работает без root, код доступен только для чтения, запись разрешена в каталоги
данных и кеша. Модель заранее скачана; служба загружает её с `HF_HUB_OFFLINE=1`.

## 5. Запуск после обновления DNS

Подключитесь к VPS:

```bash
ssh root@89.22.228.222
```

Если UFW уже включён, разрешите веб-трафик, сохранив существующие правила SSH:

```bash
ufw allow 80/tcp
ufw allow 443/tcp
ufw status
```

Не включайте и не сбрасывайте firewall вслепую: текущий SSH-порт должен оставаться доступным.
Затем:

```bash
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl daemon-reload
systemctl enable --now urokometr
systemctl enable caddy
systemctl restart caddy
systemctl status urokometr caddy --no-pager
curl --fail http://127.0.0.1:8080/health
curl --fail https://urokometr.fun/health
```

Ожидаемый ответ `/health`: `{"status":"ok"}`. Он подтверждает работу веб-сервера,
но не проверяет доступность GigaChat, Telegram или Google.
Открытие callback без параметров возвращает HTTP 400 — это нормальная проверка недостающего OAuth-кода.

Остановите другие экземпляры бота с тем же токеном, иначе Telegram выдаст конфликт polling.
Не запускайте несколько workers или несколько служб: планировщик и получение обновлений
должны работать в одном экземпляре.

В Telegram проверьте `/start`, `/today`, `/tasks`, обычный текст, голосовое и `/google`.
Проверьте создание задания родителем, выполнение ребёнком и уведомление родителю.
Поддержка tools, JSON и изображений должна быть проверена на выбранном конкурсном API;
успешные локальные тесты используют подмену внешних сервисов.
Одиночный реальный tool call при подготовке уже проверен; полный диалог и фото требуют
проверки после запуска.

Дневник: `https://urokometr.fun/diary/`; кабинет учителя: `/diary/teacher`.
Публичный доступ к `/diary/api/*` заблокирован Caddy, потому что JSON API демо-дневника
не имеет пользовательской авторизации. Бот получает эти данные через localhost.

## 6. Логи и управление

```bash
journalctl -u urokometr -n 100 --no-pager
journalctl -u urokometr -f
journalctl -u caddy -n 100 --no-pager
systemctl restart urokometr
systemctl stop urokometr
systemctl show urokometr -p MemoryCurrent -p MemoryPeak
```

Редактировать настройки: `sudoedit /etc/urokometr/urokometr.env`, затем
`systemctl restart urokometr`. Не вставляйте значения ключей в публичные логи или сообщения.

Проверка ключей Telegram и списка LLM без запуска бота:

```bash
systemd-run --unit=urokometr-api-check --wait --pipe --collect \
  -p User=urokometr -p WorkingDirectory=/opt/urokometr/app \
  -p EnvironmentFile=/etc/urokometr/urokometr.env \
  /opt/urokometr/venv/bin/python deploy/check_services.py
```

Добавление `--llm` в конец команды выполняет один тестовый вызов инструмента и расходует
квоту конкурсного API. Скрипт не отправляет сообщения пользователям Telegram.

## 7. Резервная копия и обновление

На VPS перед обновлением остановите приложение и сохраните код, базы и ключ шифрования:

```bash
systemctl stop urokometr
install -d -m 0700 /root/urokometr-backups
umask 077
tar -czf "/root/urokometr-backups/urokometr-$(date +%Y%m%d-%H%M%S).tar.gz" \
  -C / opt/urokometr/app etc/urokometr var/lib/urokometr
```

Архив содержит секреты; храните его закрытым. Модель в резервную копию не включается:
её можно скачать повторно. Копирование остановленной SQLite-базы вместе с каталогом
данных сохраняет также WAL-файлы, если они остались.

На локальном компьютере загрузите обновлённые исходники той же командой `rsync` из шага 3.
Затем на сервере:

```bash
cd /opt/urokometr/app
/opt/urokometr/venv/bin/pip install --no-cache-dir -r deploy/requirements.lock
/opt/urokometr/venv/bin/pip install --no-deps --no-build-isolation -e .
/opt/urokometr/venv/bin/python -m pytest -q
install -m 0644 deploy/urokometr.service /etc/systemd/system/urokometr.service
systemctl daemon-reload
systemctl start urokometr
curl --fail http://127.0.0.1:8080/health
```

При изменении Caddyfile отдельно сохраните старую версию, установите новый файл,
выполните `caddy validate`, затем `systemctl reload caddy`.
При откате сначала остановите приложение, восстановите код, базы и настройки из одного
архива, восстановите зависимости из его lock-файла и только затем запускайте службу.
Не восстанавливайте старую базу поверх работающего процесса.

## 8. Ресурсы и ограничения

У проверенного VPS один vCPU и около 4 ГиБ RAM. Поэтому `WHISPER_CPU_THREADS=1`,
голосовые распознаются по очереди. Локально на i5-11400H пик STT составлял около 1,3 ГиБ,
но это не прогноз скорости одноядерного VPS. Модель на сервере занимает около 486 МБ на диске.
Следите за свободным диском: у VPS около 10 ГиБ, резервные копии и системные журналы растут.

Документация: [Caddy HTTPS](https://caddyserver.com/docs/automatic-https),
[Google Calendar scopes](https://developers.google.com/workspace/calendar/api/auth).
