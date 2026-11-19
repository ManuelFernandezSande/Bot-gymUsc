#!/usr/bin/env bash
# Prepara una VM Ubuntu 24.04 (Azure, Oracle u otra) para gymbot.
# Uso, en la VM:  sudo bash deploy/vm-setup.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Ejecútalo con sudo." >&2
    exit 1
fi
if [ -z "${SUDO_USER:-}" ] || [ "$SUDO_USER" = root ]; then
    echo "Ejecútalo con sudo desde tu usuario normal (no como root)." >&2
    exit 1
fi

apt-get update
# docker-buildx: «docker compose build» lo necesita y docker.io no lo trae.
apt-get install -y docker.io docker-compose-v2 docker-buildx unattended-upgrades
systemctl enable --now docker            # Docker arranca con la VM (y con él, el bot)
usermod -aG docker "$SUDO_USER"

# Swap de 2 GB si la VM tiene menos de 2 GB de RAM: Chromium tiene picos de memoria
# y, sin swap, el kernel mataría el proceso. Idempotente: no se duplica al repetir.
mem_kb=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
if [ "$mem_kb" -lt 2000000 ] && ! swapon --show=NAME --noheadings | grep -qx /swapfile; then
    if [ ! -f /swapfile ]; then
        fallocate -l 2G /swapfile
        chmod 600 /swapfile
        mkswap /swapfile
    fi
    swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# Carpeta y fichero de secretos: fuera del repo, solo root puede listar la carpeta.
install -d -m 700 /etc/gymbot
if [ ! -f /etc/gymbot/env ]; then
    install -m 600 /dev/null /etc/gymbot/env
fi

echo
echo "Listo. Sal de la sesión SSH y vuelve a entrar para usar docker sin sudo."
swapon --show
echo "Siguiente paso: deploy/DESPLIEGUE.md, apartado «Secretos»."
