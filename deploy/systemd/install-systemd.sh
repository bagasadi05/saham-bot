#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/saham-bot}"
BOT_USER="${BOT_USER:-botuser}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Jalankan skrip ini dengan sudo: sudo bash $0" >&2
  exit 1
fi

echo "==> 1. Memastikan user non-root '${BOT_USER}' tersedia..."
if ! id -u "${BOT_USER}" >/dev/null 2>&1; then
  useradd --system --home "${APP_DIR}" --shell /usr/sbin/nologin "${BOT_USER}"
fi

echo "==> 2. Menyiapkan direktori aplikasi di ${APP_DIR}..."
if [[ "${REPO_ROOT}" != "${APP_DIR}" ]]; then
  mkdir -p "${APP_DIR}"
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --exclude '.venv' --exclude '.env' --exclude '.swarm' --exclude '__pycache__' "${REPO_ROOT}/" "${APP_DIR}/"
  else
    cp -a "${REPO_ROOT}/." "${APP_DIR}/"
  fi
fi
chown -R "${BOT_USER}:${BOT_USER}" "${APP_DIR}"

echo "==> 3. Membuat virtualenv & memasang dependensi Python..."
if [[ ! -x "${APP_DIR}/.venv/bin/python" ]]; then
  sudo -u "${BOT_USER}" python3 -m venv "${APP_DIR}/.venv"
fi
sudo -u "${BOT_USER}" "${APP_DIR}/.venv/bin/pip" install --upgrade pip
sudo -u "${BOT_USER}" "${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt"

echo "==> 4. Menyiapkan file .env..."
if [[ ! -f "${APP_DIR}/.env" ]]; then
  cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  chown "${BOT_USER}:${BOT_USER}" "${APP_DIR}/.env"
  chmod 600 "${APP_DIR}/.env"
  echo "    File ${APP_DIR}/.env dibuat dari .env.example. WAJIB isi BOT_TOKEN & ALLOWED_USER_IDS terlebih dahulu!"
else
  chown "${BOT_USER}:${BOT_USER}" "${APP_DIR}/.env"
  chmod 600 "${APP_DIR}/.env"
fi

echo "==> 5. Memasang unit file systemd..."
install -m 644 "${APP_DIR}/deploy/systemd/saham-bot.service" /etc/systemd/system/saham-bot.service
install -m 644 "${APP_DIR}/deploy/systemd/saham-bot-alert.service" /etc/systemd/system/saham-bot-alert.service
systemctl daemon-reload
systemctl enable saham-bot.service

if grep -qE '^BOT_TOKEN=tempel-token-dari-botfather' "${APP_DIR}/.env" || ! grep -qE '^BOT_TOKEN=.+' "${APP_DIR}/.env"; then
  echo ""
  echo "Instalasi selesai, namun service belum dijalankan karena BOT_TOKEN di ${APP_DIR}/.env masih default."
  echo "Langkah berikutnya:"
  echo "  sudo nano ${APP_DIR}/.env"
  echo "  sudo systemctl start saham-bot"
  echo "  sudo journalctl -u saham-bot -f"
else
  echo "==> 6. Menjalankan service saham-bot..."
  systemctl restart saham-bot.service
  systemctl --no-pager status saham-bot.service
fi
