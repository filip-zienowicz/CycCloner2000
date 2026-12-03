#!/bin/bash
# bootstrap-ssh.sh - pierwszy krok na kopiarce dyskow CycCloner2000:
# zdalny dostep SSH (konto fzienowicz, tylko klucz, port 6969).
# Uzycie (jako root): curl -fsSL <link> | sudo bash
set -euo pipefail

SSH_PORT="${SSH_PORT:-6969}"
ADMIN_USER="${ADMIN_USER:-fzienowicz}"
ADMIN_KEYS='ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBKBpwKO9Umig8PJzYEgFJvlKsTBLHgo6pdPcTe9agjYoZ5cthfIsKgspTMNPU+d0RV/7ODWBG9BWlkCvCmkhemc= MBP - Filip
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILkQgxApIwrnRk6v9dXPVhbqGxrSA3RMprqZN2j99Ok9 filipzienowicz@MacBook-Pro-3 id_key2 (2026-11-21)'

if [ "$EUID" -ne 0 ]; then
    echo "[BLAD] Uruchom jako root: curl -fsSL <link> | sudo bash" >&2
    exit 1
fi
if ! command -v apt-get >/dev/null 2>&1; then
    echo "[BLAD] Skrypt obsluguje tylko Debian/Ubuntu (apt-get)." >&2
    exit 1
fi

echo "[1/5] Instalacja openssh-server i sudo..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq openssh-server sudo >/dev/null

echo "[2/5] Konto $ADMIN_USER..."
if ! id "$ADMIN_USER" >/dev/null 2>&1; then
    useradd -m -s /bin/bash "$ADMIN_USER"
fi
passwd -l "$ADMIN_USER" >/dev/null 2>&1 || true
usermod -aG sudo "$ADMIN_USER"
echo "$ADMIN_USER ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-$ADMIN_USER
chmod 0440 /etc/sudoers.d/90-$ADMIN_USER
visudo -cf /etc/sudoers.d/90-$ADMIN_USER >/dev/null

echo "[3/5] Klucze SSH..."
HOME_DIR=$(getent passwd "$ADMIN_USER" | cut -d: -f6)
install -d -m 0700 -o "$ADMIN_USER" -g "$ADMIN_USER" "$HOME_DIR/.ssh"
AK="$HOME_DIR/.ssh/authorized_keys"
touch "$AK"
while IFS= read -r key; do
    [ -n "$key" ] || continue
    grep -qxF "$key" "$AK" || echo "$key" >> "$AK"
done <<< "$ADMIN_KEYS"
chown "$ADMIN_USER:$ADMIN_USER" "$AK"
chmod 0600 "$AK"

echo "[4/5] Konfiguracja sshd (port $SSH_PORT, tylko klucze, bez roota)..."
install -d /etc/ssh/sshd_config.d
if ! grep -qiE '^\s*Include\s+/etc/ssh/sshd_config.d' /etc/ssh/sshd_config; then
    sed -i '1i Include /etc/ssh/sshd_config.d/*.conf' /etc/ssh/sshd_config
fi
cat > /etc/ssh/sshd_config.d/00-cyccloner.conf <<CONF
Port $SSH_PORT
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AllowUsers $ADMIN_USER
CONF
ssh-keygen -A >/dev/null
install -d -m 0755 /run/sshd
sshd -t

echo "[5/5] Start uslugi..."
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    ufw allow "$SSH_PORT/tcp" >/dev/null
fi
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    # Ubuntu 22.10+: ssh.socket ignoruje Port z sshd_config - przechodzimy na ssh.service
    systemctl disable --now ssh.socket >/dev/null 2>&1 || true
    systemctl daemon-reload
    systemctl enable ssh >/dev/null 2>&1 || systemctl enable sshd >/dev/null 2>&1 || true
    systemctl restart ssh 2>/dev/null || systemctl restart sshd
else
    service ssh restart
fi

echo
echo "Gotowe. Host: $(hostname)"
echo "Adresy IP:"
ip -4 -o addr show scope global 2>/dev/null | awk '{print "  " $2 ": " $4}'
echo "Polaczenie: ssh -p $SSH_PORT $ADMIN_USER@<IP>"
