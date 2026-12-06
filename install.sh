#!/usr/bin/env bash
# Installs p1s-guard on a Raspberry Pi (64-bit Pi OS): venv, Obico model, config, systemd service.
# Re-run safely at any time; it never overwrites an existing config.toml.
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$PWD"

OBICO_URL="https://github.com/TheSpaghettiDetective/obico-server/releases/download/ml-models-2026-11-23/model-weights-5a6b1be1fa.onnx"
OBICO_SHA="0a6ebd8e30dbf6a450c50f9c0a5406f04ba7eb1c99fd5996e888c78bb383b9aa"

if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
  sudo apt-get update && sudo apt-get install -y python3-venv
fi

echo "==> Python environment"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r requirements.txt

echo "==> Obico model"
if ! echo "$OBICO_SHA  models/obico/model.onnx" | sha256sum -c --quiet 2>/dev/null; then
  curl -fL --retry 3 -o models/obico/model.onnx.part "$OBICO_URL"
  echo "$OBICO_SHA  models/obico/model.onnx.part" | sha256sum -c --quiet
  mv models/obico/model.onnx.part models/obico/model.onnx
fi

echo "==> Config"
if [ ! -f config.toml ]; then
  topic="p1s-$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(18))')"
  sed "s|^topic = \"\"|topic = \"$topic\"|" config.example.toml > config.toml
  chmod 600 config.toml
  echo "Created config.toml with ntfy topic: $topic"
  echo "Fill in printer.access_code (and ip if different), then re-run this script."
fi

echo "==> systemd service"
sudo tee /etc/systemd/system/p1s-guard.service >/dev/null <<EOF
[Unit]
Description=P1S print failure detector
After=network-online.target
Wants=network-online.target

[Service]
User=$(id -un)
WorkingDirectory=$ROOT
ExecStart=$ROOT/.venv/bin/python -m p1sguard run
Restart=always
RestartSec=15
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload

if grep -q '^access_code = ""' config.toml; then
  echo "Service installed but NOT started: set printer.access_code in config.toml first."
  exit 0
fi
.venv/bin/python -m p1sguard check || echo "(check reported problems; see above)"
sudo systemctl enable --now p1s-guard
sudo systemctl restart p1s-guard
echo "Running. Logs: journalctl -u p1s-guard -f"
