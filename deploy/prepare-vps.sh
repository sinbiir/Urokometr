#!/usr/bin/env bash
# Запуск от root после копирования проекта в /opt/urokometr/app.
# Устанавливает зависимости и службы, но не запускает бота и не включает HTTPS.
set -euo pipefail
if [[ $EUID -ne 0 ]]; then
    echo "Запустите от root или через sudo." >&2
    exit 1
fi
cd /opt/urokometr/app
test -f deploy/requirements.lock
if systemctl is-active --quiet urokometr; then
    echo "Перед обновлением остановите urokometr.service и сделайте резервную копию." >&2
    exit 1
fi
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv ca-certificates curl rsync caddy
if ! id urokometr >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/urokometr --shell /usr/sbin/nologin urokometr
fi
install -d -o root -g root -m 0700 /etc/urokometr
install -d -o urokometr -g urokometr -m 0700 /var/lib/urokometr /var/cache/urokometr
if [[ ! -f /etc/urokometr/urokometr.env ]]; then
    if [[ ! -f /root/urokometr.env ]]; then
        echo "Сначала скопируйте конфигурацию в /root/urokometr.env." >&2
        exit 1
    fi
    install -o root -g root -m 0600 /root/urokometr.env /etc/urokometr/urokometr.env
    rm /root/urokometr.env
fi
# Python 3.12 как в проверенном локальном окружении; системный Python не меняется.
# Ubuntu 26.04 поставляется с Python 3.14, поэтому используем отдельный интерпретатор.
python3 -m venv /opt/urokometr/tools
/opt/urokometr/tools/bin/pip install 'uv==0.13.12'
export UV_PYTHON_INSTALL_DIR=/opt/urokometr/python
/opt/urokometr/tools/bin/uv python install 3.12
if [[ ! -x /opt/urokometr/venv/bin/python ]]; then
    /opt/urokometr/tools/bin/uv venv --python 3.12 --seed /opt/urokometr/venv
fi
/opt/urokometr/venv/bin/pip install --no-cache-dir -r deploy/requirements.lock
/opt/urokometr/venv/bin/pip install --no-deps --no-build-isolation -e .
/opt/urokometr/venv/bin/pip check
runuser -u urokometr -- env HF_HOME=/var/cache/urokometr/huggingface \
    /opt/urokometr/venv/bin/python -c \
    'from faster_whisper import WhisperModel; WhisperModel("small", device="cpu", compute_type="int8", cpu_threads=1); print("Whisper small готова")'

install -m 0644 deploy/urokometr.service /etc/systemd/system/urokometr.service
if ! cmp -s deploy/Caddyfile /etc/caddy/Caddyfile; then
    cp -a /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.before-urokometr.$(date +%Y%m%d%H%M%S)"
    install -m 0644 deploy/Caddyfile /etc/caddy/Caddyfile
fi
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl daemon-reload
echo "Подготовка завершена. Настройте DNS и выполните шаг запуска из DEPLOY.md."
