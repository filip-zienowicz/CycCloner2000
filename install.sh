#!/bin/bash
set -e
set -o pipefail

# install.sh - prepares a Linux cloning host for CycCloner2000.

if [ "$EUID" -ne 0 ]; then
    echo "[ERROR] Run as root: sudo $0"
    exit 1
fi

INSTALL_PACKAGES=true
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_TARGET="${CONFIG_TARGET:-/etc/cyccloner2000.conf}"
if [ "${1:-}" = "--no-packages" ] || [ "${1:-}" = "--host-only" ]; then
    INSTALL_PACKAGES=false
fi

STAMP=$(date +%Y%m%d)
LIMITS_BEGIN="# BEGIN CycCloner2000 limits"
LIMITS_END="# END CycCloner2000 limits"
SYSCTL_BEGIN="# BEGIN CycCloner2000 sysctl"
SYSCTL_END="# END CycCloner2000 sysctl"

replace_block() {
    local file=$1
    local begin=$2
    local end=$3
    local content=$4

    touch "$file"

    if grep -Fq "$begin" "$file"; then
        if ! grep -Fq "$end" "$file"; then
            echo "[ERROR] Unterminated CycCloner2000 block in $file"
            return 1
        fi
        sed -i "/$begin/,/$end/d" "$file"
    fi

    {
        echo "$begin"
        printf '%s\n' "$content"
        echo "$end"
    } >> "$file"
}

install_packages() {
    if ! command -v apt-get >/dev/null 2>&1; then
        echo "[ERROR] apt-get not found; install dependencies manually and use --no-packages"
        return 1
    fi

    echo "[1/6] Installing required packages..."
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y \
        parted \
        partclone \
        pigz \
        gdisk \
        util-linux \
        fdisk \
        mount \
        procps \
        coreutils \
        grep \
        sed \
        gawk \
        efibootmgr \
        ntfs-3g \
        grub2-common \
        grub-efi-amd64-bin \
        grub-pc-bin \
        os-prober
}

echo "=== CycCloner2000 installer ==="

if [ "$INSTALL_PACKAGES" = "true" ]; then
    install_packages
else
    echo "[1/6] Skipping package installation"
fi

echo "[2/6] Creating config backups..."
cp -n /etc/security/limits.conf "/etc/security/limits.conf.backup.$STAMP" 2>/dev/null || true
cp -n /etc/systemd/logind.conf "/etc/systemd/logind.conf.backup.$STAMP" 2>/dev/null || true
cp -n /etc/sysctl.conf "/etc/sysctl.conf.backup.$STAMP" 2>/dev/null || true

if [ "${1:-}" != "--host-only" ] && [ -f "$SCRIPT_DIR/cyccloner.conf" ]; then
    if [ -f "$CONFIG_TARGET" ]; then
        cp -n "$CONFIG_TARGET" "$CONFIG_TARGET.backup.$STAMP" 2>/dev/null || true
        echo "[INFO] Existing $CONFIG_TARGET kept in place"
    else
        cp "$SCRIPT_DIR/cyccloner.conf" "$CONFIG_TARGET"
        echo "[INFO] Installed default config to $CONFIG_TARGET"
    fi
fi

echo "[3/6] Configuring /etc/security/limits.conf..."
replace_block /etc/security/limits.conf "$LIMITS_BEGIN" "$LIMITS_END" "*    soft    nproc     8192
*    hard    nproc     16384
*    soft    nofile    8192
*    hard    nofile    16384
root soft    nproc     unlimited
root hard    nproc     unlimited
root soft    nofile    16384
root hard    nofile    16384"

echo "[4/6] Configuring systemd user task limits..."
# UserTasksMax was removed from logind.conf; user slices own this limit.
mkdir -p /etc/systemd/system/user-.slice.d
cat > /etc/systemd/system/user-.slice.d/50-cyccloner2000.conf <<'EOF'
[Slice]
TasksMax=16384
EOF
# Remove only the obsolete value written by previous versions of this installer.
if [ -f /etc/systemd/logind.conf ]; then
    sed -i '/^UserTasksMax=16384$/d' /etc/systemd/logind.conf
fi

echo "[5/6] Configuring kernel limits..."
# Never reduce existing host limits (pid_max is commonly already much higher).
pid_limit=$(sysctl -n kernel.pid_max)
thread_limit=$(sysctl -n kernel.threads-max)
map_limit=$(sysctl -n vm.max_map_count)
[ "$pid_limit" -ge 65536 ] || pid_limit=65536
[ "$thread_limit" -ge 65536 ] || thread_limit=65536
[ "$map_limit" -ge 262144 ] || map_limit=262144
# Migrate our old block without re-applying unrelated entries in sysctl.conf.
if [ -f /etc/sysctl.conf ] && grep -Fq "$SYSCTL_BEGIN" /etc/sysctl.conf; then
    grep -Fq "$SYSCTL_END" /etc/sysctl.conf || { echo "[ERROR] Unterminated sysctl block"; exit 1; }
    sed -i "/$SYSCTL_BEGIN/,/$SYSCTL_END/d" /etc/sysctl.conf
fi
mkdir -p /etc/sysctl.d
cat > /etc/sysctl.d/90-cyccloner2000.conf <<EOF
kernel.pid_max = $pid_limit
kernel.threads-max = $thread_limit
vm.max_map_count = $map_limit
EOF

echo "[6/6] Applying runtime settings..."
sysctl -p /etc/sysctl.d/90-cyccloner2000.conf
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload
fi

echo ""
echo "=== DONE ==="
echo "Packages installed: $INSTALL_PACKAGES"
echo "Backups: *.backup.$STAMP"
echo "Log out and log in again, or reboot, so session limits take effect."
