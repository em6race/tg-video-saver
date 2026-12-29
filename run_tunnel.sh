#!/usr/bin/env bash
set -euo pipefail

BOT_DIR="/home/ubuntu/tg-alerts-bot"
URL_FILE="${BOT_DIR}/.webapp_url"
PORT_NUM="8086"

# Clean .env parsing (no eval/source side effects)
BOT_TOKEN=""
if [[ -f "${BOT_DIR}/.env" ]]; then
    ENV_PORT=$(grep -E '^WEBAPP_PORT=' "${BOT_DIR}/.env" | tail -n1 | cut -d'=' -f2- | tr -d '"\r ' || true)
    if [[ "${ENV_PORT}" =~ ^[0-9]+$ ]]; then
        PORT_NUM="${ENV_PORT}"
    fi
    BOT_TOKEN=$(grep -E '^BOT_TOKEN=' "${BOT_DIR}/.env" | tail -n1 | cut -d'=' -f2- | tr -d '"\r ' || true)
fi

LOCAL_TARGET="http://127.0.0.1:${PORT_NUM}"
echo "[alerts-tunnel] Starting Cloudflare HTTPS tunnel -> ${LOCAL_TARGET} (metrics disabled/ephemeral)"

cloudflared tunnel --no-autoupdate --metrics localhost:0 --url "${LOCAL_TARGET}" 2>&1 | while IFS= read -r line; do
    echo "${line}"
    if [[ "${line}" =~ (https://[a-zA-Z0-9-]+\.trycloudflare\.com) ]]; then
        TUNNEL_URL="${BASH_REMATCH[1]}"
        echo -n "${TUNNEL_URL}" > "${URL_FILE}.tmp"
        mv "${URL_FILE}.tmp" "${URL_FILE}"
        echo "[alerts-tunnel] Active HTTPS Mini App URL saved: ${TUNNEL_URL}"

        if [[ -n "${BOT_TOKEN}" ]]; then
            curl -sS --max-time 10 -X POST "https://api.telegram.org/bot${BOT_TOKEN}/setChatMenuButton" \
                -H "Content-Type: application/json" \
                -d "{\"menu_button\":{\"type\":\"web_app\",\"text\":\"🚨 Радар\",\"web_app\":{\"url\":\"${TUNNEL_URL}\"}}}" \
                >/dev/null 2>&1 || true
            echo "[alerts-tunnel] Synced Telegram MenuButtonWebApp -> ${TUNNEL_URL}"
        fi
    fi
done
