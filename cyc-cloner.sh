#!/bin/bash
set -o pipefail

################################################################################
# CycCloner2000 - Advanced Disk Cloning Tool
#
# Features:
# - Clone disk partitions to files (not full disk DD)
# - Restore to single or multiple disks simultaneously
# - Automatic GRUB installation (BIOS + UEFI)
# - Supports Windows, Linux, and mixed configurations
# - Works with filesystem-level backup (saves space)
# - Enhanced error handling and progress monitoring
################################################################################

# Explicit environment settings take precedence over defaults/config files.
declare -A CONFIG_ENV=()
for config_key in BACKUP_DIR LOG_FILE PARALLEL_JOBS COMPRESSION TIMEOUT_SECONDS AUTO_REFRESH_DISKS DEVICE_SETTLE_SECONDS PARTITION_TABLE_SETTLE_SECONDS RANDOMIZE_GPT_GUIDS CREATE_EFI_NVRAM_ENTRY GRUB_BOOTLOADER_ID; do
    if [[ -v "$config_key" ]]; then
        CONFIG_ENV[$config_key]=${!config_key}
    fi
done

# CONFIGURATION VARIABLES
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKUP_DIR="${BACKUP_DIR:-/root/images}"
LOG_FILE="${LOG_FILE:-/var/log/cyc-cloner.log}"
PARALLEL_JOBS="${PARALLEL_JOBS:-8}"
COMPRESSION="${COMPRESSION:-pigz}"  # pigz only for now
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-30}"
AUTO_REFRESH_DISKS="${AUTO_REFRESH_DISKS:-true}"
DEVICE_SETTLE_SECONDS="${DEVICE_SETTLE_SECONDS:-2}"
PARTITION_TABLE_SETTLE_SECONDS="${PARTITION_TABLE_SETTLE_SECONDS:-5}"
RANDOMIZE_GPT_GUIDS="${RANDOMIZE_GPT_GUIDS:-false}"
CREATE_EFI_NVRAM_ENTRY="${CREATE_EFI_NVRAM_ENTRY:-false}"
GRUB_BOOTLOADER_ID="${GRUB_BOOTLOADER_ID:-GRUB}"

load_config() {
    local config_files=()
    local config_file

    if [ -n "${CYC_CONFIG:-}" ]; then
        # The web supervisor explicitly opts out of host/CLI configuration.
        [ "$CYC_CONFIG" != /dev/null ] || return 0
        if [ ! -f "$CYC_CONFIG" ]; then
            printf 'Config file not found: %s\n' "$CYC_CONFIG" >&2
            return 1
        fi
        config_files+=("$CYC_CONFIG")
    else
        config_files+=("$SCRIPT_DIR/cyccloner.conf")
        config_files+=("/etc/cyccloner2000.conf")
    fi

    for config_file in "${config_files[@]}"; do
        if [ -f "$config_file" ]; then
            # shellcheck source=/dev/null
            source "$config_file" || return 1
        fi
    done
}

load_config || exit 1
for config_key in "${!CONFIG_ENV[@]}"; do
    printf -v "$config_key" '%s' "${CONFIG_ENV[$config_key]}"
done
unset CONFIG_ENV config_key

################################################################################
# COLOR CODES
################################################################################
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

################################################################################
# LOGGING FUNCTIONS
################################################################################
log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"
}

log_error() {
    echo -e "${RED}[ERROR] $*${NC}" | tee -a "$LOG_FILE"
}

log_success() {
    echo -e "${GREEN}[SUCCESS] $*${NC}" | tee -a "$LOG_FILE"
}

log_info() {
    echo -e "${BLUE}[INFO] $*${NC}" | tee -a "$LOG_FILE"
}

log_warning() {
    echo -e "${YELLOW}[WARNING] $*${NC}" | tee -a "$LOG_FILE"
}

log_debug() {
    echo -e "${CYAN}[DEBUG] $*${NC}" | tee -a "$LOG_FILE"
}

################################################################################
# UTILITY FUNCTIONS
################################################################################
refresh_disk_list() {
    # The web supervisor owns global hot-swap scans; retain per-target refresh_disk.
    if [ "${CYC_SKIP_GLOBAL_REFRESH:-false}" = "true" ]; then
        return 0
    fi
    if [ "$AUTO_REFRESH_DISKS" != "true" ]; then
        log_debug "Disk auto-refresh disabled by config"
        return 0
    fi

    log_debug "Refreshing disk list (hot-swap support)..."

    # Force kernel to rescan all SCSI/SATA buses
    if [ -d /sys/class/scsi_host ]; then
        for host in /sys/class/scsi_host/host*; do
            if [ -f "$host/scan" ]; then
                echo "- - -" > "$host/scan" 2>/dev/null || true
            fi
        done
    fi

    # Give kernel time to detect new devices
    sleep "$DEVICE_SETTLE_SECONDS"

    # Trigger udev
    if command -v udevadm &> /dev/null; then
        udevadm settle 2>/dev/null || true
    fi

    log_debug "Disk refresh completed"
}

refresh_disk() {
    local disk=$1
    local disk_path
    disk_path=$(disk_dev "$disk")

    if [ "$AUTO_REFRESH_DISKS" != "true" ]; then
        log_debug "Disk auto-refresh disabled by config"
        return 0
    fi

    log_debug "Refreshing $disk_path..."

    if [ -b "$disk_path" ]; then
        partprobe "$disk_path" 2>/dev/null || true
        blockdev --rereadpt "$disk_path" 2>/dev/null || true
    fi

    if command -v udevadm &> /dev/null; then
        udevadm trigger --action=change "/sys/class/block/$(disk_name "$disk")" 2>/dev/null || true
        udevadm settle 2>/dev/null || true
    fi

    sleep "$DEVICE_SETTLE_SECONDS"
}

wait_for_partitions() {
    local disk=$1
    local expected_count=${2:-1}
    local attempts=${3:-10}
    local count=0
    local attempt

    for ((attempt=1; attempt<=attempts; attempt++)); do
        refresh_disk "$disk"
        count=$(list_disk_partitions "$disk" | wc -l | tr -d ' ')

        if [ "$count" -ge "$expected_count" ]; then
            log_debug "Detected $count partition(s) on $(disk_dev "$disk")"
            return 0
        fi

        log_debug "Waiting for partitions on $(disk_dev "$disk") ($count/$expected_count)..."
        sleep 1
    done

    log_warning "Expected $expected_count partition(s) on $(disk_dev "$disk"), detected $count"
    return 1
}

check_root() {
    if [ "$EUID" -ne 0 ]; then
        log_error "This script must be run as root (sudo)"
        exit 1
    fi
}

check_dependencies() {
    local deps="awk basename blkid blockdev cat chmod chroot cp cut date dd dirname du findmnt flock grep head ls lsblk mkdir mktemp mount mountpoint mkswap mv ntfs-3g partclone.restore partprobe parted pigz readlink rm rmdir sed seq sfdisk sgdisk sort stat swapon sync tee timeout touch tr umount wc grub-install"
    local missing="" dep

    for dep in $deps; do
        if ! command -v "$dep" &> /dev/null; then
            missing="$missing $dep"
        fi
    done

    local partclone_deps="partclone.ext4 partclone.ntfs partclone.vfat"
    for dep in $partclone_deps; do
        if ! command -v "$dep" &> /dev/null; then
            missing="$missing $dep"
        fi
    done

    if [ "$CREATE_EFI_NVRAM_ENTRY" = true ] && ! command -v efibootmgr >/dev/null 2>&1; then
        missing="$missing efibootmgr"
    fi
    if [ -n "$missing" ]; then
        log_error "Missing dependencies:$missing"
        log_info "Install with: sudo apt-get install parted partclone pigz gdisk util-linux ntfs-3g"
        exit 1
    fi
}

disk_dev() {
    local disk=$1
    if [[ "$disk" == /dev/* ]]; then
        echo "$disk"
    else
        echo "/dev/$disk"
    fi
}

# Whole disk check. Loop devices are accepted only for automated tests (CYC_ALLOW_LOOP=true).
is_whole_disk_type() {
    local type
    type=$(lsblk -dnro TYPE "$1" 2>/dev/null) || return 1
    [ "$type" = disk ] || { [ "${CYC_ALLOW_LOOP:-false}" = true ] && [ "$type" = loop ]; }
}

disk_name() {
    local path
    path=$(readlink -f "$(disk_dev "$1")") || return 1
    basename "$path"
}

partition_number() {
    local partition=$1
    local part_num
    part_num=$(lsblk -dnro PARTN "$partition" 2>/dev/null | tr -d ' ') || part_num=""

    if [ -n "$part_num" ]; then
        echo "$part_num"
        return 0
    fi

    basename "$partition" | sed -E 's/.*[^0-9]([0-9]+)$/\1/'
}

list_disk_partitions() {
    local disk=$1
    local disk_path
    disk_path=$(disk_dev "$disk")

    lsblk -lnpo NAME,TYPE "$disk_path" 2>/dev/null | awk '$2 == "part" {print $1}'
}

get_metadata_value() {
    local key=$1
    local metadata_file=$2

    [ -f "$metadata_file" ] || return 1
    awk -F= -v key="$key" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "$metadata_file"
}

get_backup_boot_mode() {
    local backup_path=$1 boot_mode version
    version=$(get_metadata_value BACKUP_FORMAT_VERSION "$backup_path/metadata.txt")
    # Old versions recorded the cloning host's firmware mode, not the disk's.
    if [ "$version" != 3 ] && [ -s "$backup_path/partition-table.sfdisk" ]; then
        if grep -Eiq 'type=[[:space:]]*(c12a7328-f81f-11d2-ba4b-00a0c93ec93b|ef)(,|[[:space:]]|$)' "$backup_path/partition-table.sfdisk"; then
            echo UEFI
        else
            echo BIOS
        fi
        return 0
    fi
    boot_mode=$(get_metadata_value BOOT_MODE "$backup_path/metadata.txt")
    case "$boot_mode" in
        UEFI|BIOS) echo "$boot_mode" ;;
        *) log_error "Missing/invalid image boot mode" >&2; return 1 ;;
    esac
}

get_backup_os_type() {
    local backup_path=$1
    local os_type
    os_type=$(get_metadata_value "OS_TYPE" "$backup_path/metadata.txt")

    if [ -n "$os_type" ]; then
        echo "$os_type"
    else
        echo "UNKNOWN"
    fi
}

list_disks() {
    refresh_disk_list
    log_info "Available disks:"
    lsblk -d -o NAME,SIZE,MODEL,SERIAL,TYPE | awk 'NR == 1 || $NF == "disk"'
    echo ""
}

get_disk_info() {
    local disk
    disk=$(disk_name "$1")
    log_info "Disk information for $disk:"
    parted -s "/dev/$disk" print
    lsblk "/dev/$disk" -o NAME,SIZE,FSTYPE,PARTTYPE,PARTUUID,UUID,MOUNTPOINT,LABEL
}

# Include the disk itself, mapper children and active swap, not only partitions.
is_disk_mounted() {
    local disk=$1 device swap_device
    local devices swaps
    devices=$(lsblk -nrpo NAME "$(disk_dev "$disk")") || return 0
    local types
    types=$(lsblk -nrpo TYPE "$(disk_dev "$disk")") || return 0
    # An assembled RAID/LVM/crypt child is in use even without a mount.
    local allowed='(disk|part)'
    [ "${CYC_ALLOW_LOOP:-false}" = true ] && allowed='(disk|part|loop)'
    if printf '%s\n' "$types" | grep -qvxE "$allowed"; then
        return 0
    fi
    swaps=$(swapon --show=NAME --noheadings --raw) || return 0
    while IFS= read -r device; do
        if findmnt -rn -S "$device" >/dev/null 2>&1; then
            return 0
        fi
        while IFS= read -r swap_device; do
            [ -n "$swap_device" ] || continue
            if [ "$(readlink -f "$device")" = "$(readlink -f "$swap_device")" ]; then
                return 0
            fi
        done <<< "$swaps"
    done <<< "$devices"
    return 1
}

# Mount owners run in subshells, so EXIT/signal traps cannot escape to the menu.
setup_mount_cleanup() {
    JOB_MOUNTS=()
    JOB_MOUNT_ROOTS=()
    trap cleanup_mounts EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
}

cleanup_mounts() {
    local status=$? path i
    trap - EXIT
    for ((i=${#JOB_MOUNTS[@]}-1; i>=0; i--)); do
        path=${JOB_MOUNTS[$i]}
        if mountpoint -q "$path"; then
            if ! umount "$path"; then
                log_error "Could not unmount $path; leaving its directory in place" >&2
                status=1
            fi
        fi
    done
    for path in "${JOB_MOUNT_ROOTS[@]}"; do
        rmdir "$path" 2>/dev/null || true
    done
    exit "$status"
}

job_mount() {
    local path=$1 mount_source=${!#} options=()
    shift
    if [ -b "$mount_source" ]; then
        case "$(get_filesystem_type "$mount_source")" in
            xfs) options=(-o nouuid) ;;
            btrfs)
                local uuid copies
                uuid=$(blkid -o value -s UUID "$mount_source") || return 1
                copies=$(blkid -c /dev/null -t "UUID=$uuid" -o device | wc -l) || return 1
                if [ "$copies" -gt 1 ]; then
                    log_error "Btrfs UUID $uuid is duplicated; detach other copies before mounting" >&2
                    return 1
                fi
                ;;
        esac
    fi
    mkdir -p "$path" || return 1
    # Register before mount, including a mount interrupted after the kernel call.
    JOB_MOUNTS+=("$path")
    timeout --foreground 10 mount "${options[@]}" "$@" "$path" || return 1
}

detect_boot_mode() {
    if [ -d /sys/firmware/efi ]; then
        echo "UEFI"
    else
        echo "BIOS"
    fi
}

verify_file_integrity() {
    local file=$1
    
    if [ ! -f "$file" ]; then
        log_error "File does not exist: $file"
        return 1
    fi
    
    local file_size
    file_size=$(stat -c%s "$file") || return 1

    if ! [[ "$file_size" =~ ^[0-9]+$ ]] || [ "$file_size" -eq 0 ]; then
        log_error "File is empty: $file"
        return 1
    fi
    
    log_debug "File size: $(du -h "$file" | cut -f1)"
    
    # Check if it's a compressed file
    if [[ "$file" =~ \.gz$ ]]; then
        log_debug "Testing gzip archive integrity..."
        if ! pigz -t "$file" 2>&1 | tee -a "$LOG_FILE"; then
            log_error "Archive is corrupted: $file"
            return 1
        fi
        log_success "Archive integrity OK"
    fi
    
    return 0
}

################################################################################
# WINDOWS DETECTION FUNCTIONS
################################################################################
has_windows_partition() (
    local -a JOB_MOUNTS=() JOB_MOUNT_ROOTS=()
    setup_mount_cleanup
    local disk=$1
    local partition

    while read -r partition; do
        local fs_type
        fs_type=$(get_filesystem_type "$partition") || fs_type=""

        # Check if NTFS partition
        if [ "$fs_type" = "ntfs" ]; then
            # Mount temporarily to check for Windows
            local temp_mount
            temp_mount=$(mktemp -d "/tmp/cyc-check.XXXXXX") || return 1
            JOB_MOUNT_ROOTS+=("$temp_mount")

            if job_mount "$temp_mount" -o ro "$partition" 2>/dev/null; then
                # Check for Windows directories
                if [ -d "$temp_mount/Windows" ] || [ -d "$temp_mount/WINDOWS" ] || \
                   [ -f "$temp_mount/bootmgr" ] || [ -f "$temp_mount/BOOTMGR" ]; then
                    umount "$temp_mount" || return 1
                    rmdir "$temp_mount"
                    return 0
                fi
                umount "$temp_mount" || return 1
            fi
            rmdir "$temp_mount" 2>/dev/null
        fi
    done < <(list_disk_partitions "$disk")

    return 1
)

has_linux_partition() {
    local disk=$1
    local partition

    while read -r partition; do
        local fs_type
        fs_type=$(get_filesystem_type "$partition") || fs_type=""

        if [[ "$fs_type" =~ ^ext[2-4]$ ]] || [ "$fs_type" = "xfs" ] || [ "$fs_type" = "btrfs" ]; then
            return 0
        fi
    done < <(list_disk_partitions "$disk")

    return 1
}

detect_os_type() {
    local disk=$1
    local has_windows=false
    local has_linux=false

    if has_windows_partition "$disk"; then
        has_windows=true
    fi

    if has_linux_partition "$disk"; then
        has_linux=true
    fi

    if $has_windows && $has_linux; then
        echo "MIXED"
    elif $has_windows; then
        echo "WINDOWS"
    elif $has_linux; then
        echo "LINUX"
    else
        echo "UNKNOWN"
    fi
}

find_efi_partition() {
    local disk=$1 partition part_type
    while IFS= read -r partition; do
        part_type=$(lsblk -dnro PARTTYPE "$partition") || return 1
        case "${part_type,,}" in
            c12a7328-f81f-11d2-ba4b-00a0c93ec93b|0xef)
                printf '%s\n' "$partition"
                return 0
                ;;
        esac
    done < <(list_disk_partitions "$disk")
    return 1
}

find_windows_partition() (
    local -a JOB_MOUNTS=() JOB_MOUNT_ROOTS=()
    setup_mount_cleanup
    local disk=$1
    local partition

    while read -r partition; do
        local fs_type
        fs_type=$(get_filesystem_type "$partition") || fs_type=""

        if [ "$fs_type" = "ntfs" ]; then
            local temp_mount
            temp_mount=$(mktemp -d "/tmp/cyc-check.XXXXXX") || return 1
            JOB_MOUNT_ROOTS+=("$temp_mount")

            if job_mount "$temp_mount" -o ro "$partition" 2>/dev/null; then
                if { [ "${2:-root}" = root ] && { [ -d "$temp_mount/Windows" ] || [ -d "$temp_mount/WINDOWS" ]; }; } ||
                   { [ "${2:-root}" = boot ] && { [ -f "$temp_mount/bootmgr" ] || [ -f "$temp_mount/BOOTMGR" ]; }; }; then
                    umount "$temp_mount" || return 1
                    rmdir "$temp_mount"
                    echo "$partition"
                    return 0
                fi
                umount "$temp_mount" || return 1
            fi
            rmdir "$temp_mount" 2>/dev/null
        fi
    done < <(list_disk_partitions "$disk")
)

find_linux_root_partition() (
    local -a JOB_MOUNTS=() JOB_MOUNT_ROOTS=()
    setup_mount_cleanup
    local disk=$1
    local partition
    local fallback=""

    while read -r partition; do
        local fs_type
        fs_type=$(get_filesystem_type "$partition") || fs_type=""

        if [[ "$fs_type" =~ ^(ext2|ext3|ext4|xfs|btrfs)$ ]]; then
            local temp_mount
            temp_mount=$(mktemp -d "/tmp/cyc-linux-check.XXXXXX") || return 1
            JOB_MOUNT_ROOTS+=("$temp_mount")

            if job_mount "$temp_mount" -o ro "$partition" 2>/dev/null; then
                if [ -d "$temp_mount/etc" ] && { [ -d "$temp_mount/boot" ] || [ -d "$temp_mount/usr" ]; }; then
                    umount "$temp_mount" || return 1
                    rmdir "$temp_mount"
                    echo "$partition"
                    return 0
                fi
                umount "$temp_mount" || return 1
            fi

            rmdir "$temp_mount" 2>/dev/null
        fi
    done < <(list_disk_partitions "$disk")

    # Fallback: choose the largest Linux filesystem partition.
    fallback=$(lsblk -lnbo NAME,FSTYPE,SIZE "$(disk_dev "$disk")" | \
        awk '$2 ~ /^(ext2|ext3|ext4|xfs|btrfs)$/ {print $3 " /dev/" $1}' | \
        sort -nr | head -1 | awk '{print $2}')

    [ -n "$fallback" ] && echo "$fallback"
)

################################################################################
# PARTITION BACKUP FUNCTIONS
################################################################################
backup_partition_table() {
    local source_disk=$1 backup_path=$2 source_path label
    source_path=$(disk_dev "$source_disk")
    log_info "Backing up partition table for $source_disk..."
    sfdisk -d "$source_path" > "$backup_path/partition-table.sfdisk" || return 1
    label=$(awk '$1 == "label:" {print $2}' "$backup_path/partition-table.sfdisk")
    case "$label" in
        gpt) sgdisk --backup="$backup_path/partition-table.sgdisk" "$source_path" || return 1 ;;
        dos) ;;
        *) log_error "Unsupported partition table: $label"; return 1 ;;
    esac
    dd if="$source_path" of="$backup_path/mbr-backup.bin" bs=446 count=1 status=none || return 1
    parted -s "$source_path" print > "$backup_path/disk-geometry.txt" || return 1
    log_success "Partition table backed up"
}

get_filesystem_type() {
    local partition=$1
    blkid -o value -s TYPE "$partition" 2>/dev/null
}

partclone_command_for_fs() {
    local fs_type=$1

    case "$fs_type" in
        ext2|ext3|ext4)
            echo "partclone.ext4"
            ;;
        ntfs)
            echo "partclone.ntfs"
            ;;
        vfat|fat32|fat16)
            echo "partclone.vfat"
            ;;
        xfs)
            command -v partclone.xfs >/dev/null 2>&1 && echo "partclone.xfs"
            ;;
        btrfs)
            command -v partclone.btrfs >/dev/null 2>&1 && echo "partclone.btrfs"
            ;;
    esac
}

backup_partition() {
    local partition=$1
    local output_file=$2
    local fs_type partclone_cmd
    fs_type=$(get_filesystem_type "$partition") || fs_type=""
    local part_type
    part_type=$(lsblk -dnro PARTTYPE "$partition") || return 1
    log_info "Backing up $partition (filesystem: $fs_type)..."
    case "${part_type,,}" in
        0x5|0x05|0xf|0x0f|0x85)
            # An MBR extended partition is a container, not a byte image.
            printf 'extended\n' > "${output_file}.type" || return 1
            return 0
            ;;
    esac
    printf 'dd\n' > "${output_file}.type" || return 1

    # Verify partition exists and is not mounted
    if [ ! -b "$partition" ]; then
        log_error "Partition $partition does not exist"
        return 1
    fi

    case "$fs_type" in
        ext2|ext3|ext4|ntfs|vfat|fat32|fat16|xfs|btrfs)
            partclone_cmd=$(partclone_command_for_fs "$fs_type")
            if [ -n "$partclone_cmd" ]; then
                printf 'partclone\n' > "${output_file}.type" || return 1
                log_debug "Using $partclone_cmd"
                if ! "$partclone_cmd" -L "${output_file}.partclone.log" -c -s "$partition" 2>> "$LOG_FILE" | pigz -c > "$output_file"; then
                    log_error "Failed to backup $partition"
                    return 1
                fi
            else
                log_warning "No partclone command for $fs_type, using dd backup..."
                if ! dd if="$partition" bs=4M status=progress 2>> "$LOG_FILE" | pigz -c > "$output_file"; then
                    log_error "Failed to backup $partition with dd"
                    return 1
                fi
            fi
            ;;
        swap)
            log_info "Skipping swap partition $partition"
            echo "swap" > "${output_file}.type" || return 1
            echo "swap" > "${output_file}.fstype" || return 1
            local swap_uuid swap_label
            swap_uuid=$(blkid -o value -s UUID "$partition") || swap_uuid=""
            swap_label=$(blkid -o value -s LABEL "$partition") || swap_label=""
            printf '%s\n' "$swap_uuid" > "${output_file}.uuid" || return 1
            printf '%s\n' "$swap_label" > "${output_file}.label" || return 1
            return 0
            ;;
        "")
            log_warning "No filesystem detected on $partition, using dd backup..."
            if ! dd if="$partition" bs=4M status=progress 2>> "$LOG_FILE" | pigz -c > "$output_file"; then
                log_error "Failed to backup $partition"
                return 1
            fi
            ;;
        *)
            log_warning "Unknown filesystem $fs_type, using dd backup..."
            if ! dd if="$partition" bs=4M status=progress 2>> "$LOG_FILE" | pigz -c > "$output_file"; then
                log_error "Failed to backup $partition with dd"
                return 1
            fi
            ;;
    esac

    echo "$fs_type" > "${output_file}.fstype" || return 1
    
    # Verify backup file was created and is not empty
    if ! verify_file_integrity "$output_file"; then
        log_error "Backup file verification failed: $output_file"
        return 1
    fi
    
    log_success "Partition $partition backed up successfully"
    return 0
}

clone_disk_to_files() {
    local source_disk
    source_disk=$(disk_name "$1")
    local source_path
    source_path=$(disk_dev "$source_disk")

    check_root
    check_dependencies

    log_info "=== STARTING DISK CLONE ==="
    log_info "Source disk: $source_disk"

    refresh_disk_list
    refresh_disk "$source_disk"

    # Verify the source is a whole disk, not a partition or an active mapper.
    if [ ! -b "$source_path" ] || ! is_whole_disk_type "$source_path"; then
        log_error "Disk $source_path does not exist"
        return 1
    fi

    if is_disk_mounted "$source_disk"; then
        log_error "Source disk is mounted or has active swap. Take it offline first."
        return 1
    fi
    local source_size source_sector_size boot_mode
    source_size=$(blockdev --getsize64 "$source_path") || return 1
    source_sector_size=$(blockdev --getss "$source_path") || return 1
    if ! [[ "$source_size" =~ ^[1-9][0-9]*$ ]] || ! [[ "$source_sector_size" =~ ^(512|4096)$ ]]; then
        log_error "Invalid source capacity or unsupported logical sector size"
        return 1
    fi
    boot_mode=BIOS
    if [ -n "$(find_efi_partition "$source_disk")" ]; then
        boot_mode=UEFI
    fi

    # Create backup directory
    local backup_name
    backup_name="${2:-${source_disk}_$(date +%Y%m%d_%H%M%S)}"
    if [[ ! "$backup_name" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || [[ "$backup_name" == *..* ]]; then
        log_error "Invalid backup name (use letters, digits, underscore, dot or dash)"
        return 1
    fi
    local backup_path="$BACKUP_DIR/$backup_name"
    mkdir -p "$BACKUP_DIR" || return 1
    # Never overwrite an existing image, including a default-name collision.
    mkdir "$backup_path" || return 1
    : > "$backup_path/backup.incomplete" || return 1

    log_info "Backup directory: $backup_path"

    # Backup partition table
    backup_partition_table "$source_disk" "$backup_path" || return 1

    # Get list of partitions
    local partitions
    partitions=$(list_disk_partitions "$source_disk") || return 1

    if [ -z "$partitions" ]; then
        log_error "No partitions found on $source_disk"
        return 1
    fi

    local partition_num=1 partition failed=0
    for partition in $partitions; do
        partition_number "$partition" > "$backup_path/partition_${partition_num}.img.gz.partnum" || return 1
        if ! backup_partition "$partition" "$backup_path/partition_${partition_num}.img.gz"; then
            log_error "Failed to backup partition $partition"
            ((failed+=1))
        fi
        # blkid legitimately returns nonzero for MSR/BIOS boot/container partitions.
        blkid "$partition" > "$backup_path/partition_${partition_num}.info" 2>&1 || true
        ((partition_num+=1))
    done

    # Save metadata
    cat > "$backup_path/metadata.txt.tmp" << EOF || return 1
SOURCE_DISK=$source_disk
SOURCE_SIZE_BYTES=$source_size
SOURCE_SECTOR_SIZE=$source_sector_size
OS_TYPE=$(detect_os_type "$source_disk")
BACKUP_DATE=$(date)
BOOT_MODE=$boot_mode
PARTITION_COUNT=$((partition_num - 1))
FAILED_PARTITIONS=$failed
BACKUP_FORMAT_VERSION=3
EOF
    mv "$backup_path/metadata.txt.tmp" "$backup_path/metadata.txt" || return 1

    if [ $failed -eq 0 ]; then
        sync -f "$backup_path" || return 1
        : > "$backup_path/backup.complete" || return 1
        rm "$backup_path/backup.incomplete" || return 1
        sync -f "$backup_path" || return 1
        log_success "=== DISK CLONE COMPLETED ==="
        log_success "Backup saved to: $backup_path"
    else
        log_error "=== DISK CLONE COMPLETED WITH $failed ERRORS ==="
        log_error "Check log file: $LOG_FILE"
    fi

    # Refresh disk list for hot-swap
    refresh_disk_list

    echo "$backup_path"
    [ "$failed" -eq 0 ]
}

################################################################################
# PARTITION RESTORE FUNCTIONS
################################################################################
# sfdisk dumps contain actual partition numbers, including gaps and NVMe's pN.
table_partition_numbers() {
    awk -F: '/^\/dev\// {gsub(/[[:space:]]/, "", $1); print $1}' "$1" |
        sed -E 's/.*[^0-9]([0-9]+)$/\1/'
}

table_partition_type() {
    awk -v number="$2" '/^\/dev\// {
        part=$1; sub(/.*[^0-9]/, "", part)
        if (part != number) next
        for (i=1; i<=NF; i++) if ($i ~ /^type=/) {
            value=$i; sub(/^type=/, "", value)
            if (value == "") value=$(i+1)
            gsub(/,/, "", value); print tolower(value); exit
        }
    }' "$1"
}

backup_partition_number() {
    local backup_path=$1 index=$2 number
    if [ -f "$backup_path/partition_${index}.img.gz.partnum" ]; then
        cat "$backup_path/partition_${index}.img.gz.partnum"
    else
        # Version 2 used sequential file names. Recover the number from its
        # saved blkid path (when available), otherwise from the table's rows.
        number=$(sed -nE '1s@^/dev/[^:]*[^0-9]([0-9]+):.*@\1@p' "$backup_path/partition_${index}.info" 2>/dev/null) || number=""
        if [ -n "$number" ]; then
            printf '%s\n' "$number"
        else
            table_partition_numbers "$backup_path/partition-table.sfdisk" | sed -n "${index}p"
        fi
    fi
}

validate_backup() {
    local backup_path=$1 count failed version i image type number numbers seen=" "
    [ -s "$backup_path/metadata.txt" ] || { log_error "Missing metadata"; return 1; }
    [ ! -e "$backup_path/backup.incomplete" ] || { log_error "Clone was not completed"; return 1; }
    version=$(get_metadata_value BACKUP_FORMAT_VERSION "$backup_path/metadata.txt")
    case "$version" in
        ''|1|2|3) ;;
        *) log_error "Unsupported image version: $version"; return 1 ;;
    esac
    if [ "$version" = 3 ] && [ ! -f "$backup_path/backup.complete" ]; then
        log_error "Missing clone completion marker"
        return 1
    fi
    failed=$(get_metadata_value FAILED_PARTITIONS "$backup_path/metadata.txt")
    if [ -n "$failed" ] && [ "$failed" != 0 ]; then
        log_error "Image contains failed partitions: $failed"
        return 1
    fi
    get_backup_boot_mode "$backup_path" >/dev/null || return 1
    count=$(get_metadata_value PARTITION_COUNT "$backup_path/metadata.txt")
    if ! [[ "$count" =~ ^[1-9][0-9]{0,3}$ ]] || [ "$count" -gt 4096 ]; then
        log_error "Invalid partition count: $count"
        return 1
    fi
    # Every old clone also wrote an sfdisk dump; it is needed for safe preflight
    # and to distinguish MBR backups from sgdisk's in-memory GPT conversion.
    [ -s "$backup_path/partition-table.sfdisk" ] || { log_error "Missing sfdisk table"; return 1; }
    if grep -qx 'label: dos' "$backup_path/partition-table.sfdisk"; then
        if [ ! -f "$backup_path/mbr-backup.bin" ] ||
           [ "$(stat -c%s "$backup_path/mbr-backup.bin")" != 446 ]; then
            log_error "Missing/truncated MBR boot code"
            return 1
        fi
    fi
    numbers=$(table_partition_numbers "$backup_path/partition-table.sfdisk") || return 1
    [ "$(printf '%s\n' "$numbers" | wc -l)" -eq "$count" ] || {
        log_error "Partition table and metadata count disagree"; return 1;
    }
    for ((i=1; i<=count; i++)); do
        image="$backup_path/partition_${i}.img.gz"
        number=$(backup_partition_number "$backup_path" "$i") || return 1
        if ! [[ "$number" =~ ^[1-9][0-9]*$ ]] ||
           [[ "$seen" == *" $number "* ]] ||
           ! printf '%s\n' "$numbers" | grep -qx "$number"; then
            log_error "Invalid/duplicate partition mapping for image $i: $number"
            return 1
        fi
        seen+="$number "
        type=""
        [ ! -f "$image.type" ] || type=$(cat "$image.type")
        case "$type" in
            swap) ;;
            extended)
                local table_type
                table_type=$(table_partition_type "$backup_path/partition-table.sfdisk" "$number") || return 1
                case "$table_type" in
                    5|05|f|0f|85|0x5|0x05|0xf|0x0f|0x85) ;;
                    *) log_error "Partition $number is not an extended container"; return 1 ;;
                esac
                ;;
            ''|dd|partclone)
                [ -s "$image" ] || { log_error "Missing/empty partition image: $image"; return 1; }
                ;;
            *) log_error "Unknown image type: $type"; return 1 ;;
        esac
    done
}

partition_table_end_sector() {
    awk '
        /^\/dev\// {
            start=""; size=""
            for (i=1; i<=NF; i++) {
                if ($i ~ /^start=/) {v=$i; sub(/^start=/,"",v); if (v == "") v=$(i+1); gsub(/,/,"",v); start=v}
                if ($i ~ /^size=/) {v=$i; sub(/^size=/,"",v); if (v == "") v=$(i+1); gsub(/,/,"",v); size=v}
            }
            if (start !~ /^[0-9]+$/ || size !~ /^[0-9]+$/ || size == 0) bad=1
            if (start+size > max) max=start+size
        }
        END {if (bad || !max) exit 1; printf "%.0f\n",max}' "$1"
}

validate_target_capacity() {
    local backup_path=$1 target_disk=$2 source_size target_size source_sector target_sector last_end label
    local table="$backup_path/partition-table.sfdisk"
    source_size=$(get_metadata_value SOURCE_SIZE_BYTES "$backup_path/metadata.txt")
    source_sector=$(get_metadata_value SOURCE_SECTOR_SIZE "$backup_path/metadata.txt")
    [ -n "$source_sector" ] || source_sector=$(awk '$1 == "sector-size:" {print $2}' "$table")
    source_sector=${source_sector:-512}
    target_size=$(blockdev --getsize64 "$(disk_dev "$target_disk")") || return 1
    target_sector=$(blockdev --getss "$(disk_dev "$target_disk")") || return 1
    if ! [[ "$source_sector" =~ ^(512|4096)$ ]] || [ "$target_sector" != "$source_sector" ]; then
        log_error "Logical sector sizes differ or are unsupported: source=$source_sector target=$target_sector"
        return 1
    fi
    last_end=$(partition_table_end_sector "$table") || {
        log_error "Invalid partition geometry"; return 1;
    }
    label=$(awk '$1 == "label:" {print $2}' "$table")
    case "$label" in
        gpt) last_end=$((last_end + (16384 + source_sector - 1) / source_sector + 1)) ;;
        dos) ;;
        *) log_error "Unsupported partition table: $label"; return 1 ;;
    esac
    if ! [[ "$target_size" =~ ^[1-9][0-9]*$ ]] ||
       [ "$target_size" -lt "$((last_end * source_sector))" ]; then
        log_error "Target disk cannot contain the image's last partition"
        return 1
    fi
    if [ -n "$source_size" ] && [ "$source_size" != 0 ]; then
        if ! [[ "$source_size" =~ ^[1-9][0-9]*$ ]] || [ "$target_size" -lt "$source_size" ]; then
            log_error "Target disk is smaller than source image, or source size is invalid"
            return 1
        fi
    fi
}

restore_partition_table() {
    local target_disk=$1 backup_path=$2 target_path label
    target_path=$(disk_dev "$target_disk")
    label=$(awk '$1 == "label:" {print $2}' "$backup_path/partition-table.sfdisk")
    log_info "Restoring partition table to $target_disk..."
    # No ignored writes and no 10 MiB wipes that can cross partition boundaries.
    sgdisk --zap-all "$target_path" 2>&1 | tee -a "$LOG_FILE" || return 1
    if [ "$label" = gpt ] && [ -s "$backup_path/partition-table.sgdisk" ]; then
        sgdisk --load-backup="$backup_path/partition-table.sgdisk" "$target_path" 2>&1 | tee -a "$LOG_FILE" || return 1
    else
        sfdisk "$target_path" < "$backup_path/partition-table.sfdisk" 2>&1 | tee -a "$LOG_FILE" || return 1
    fi
    if [ "$label" = gpt ]; then
        # Move the backup GPT header to the end of a larger destination disk.
        sgdisk -e "$target_path" 2>&1 | tee -a "$LOG_FILE" || return 1
        if [ "$RANDOMIZE_GPT_GUIDS" = true ]; then
            log_warning "Randomizing GPT GUIDs because RANDOMIZE_GPT_GUIDS=true"
            sgdisk -G "$target_path" 2>&1 | tee -a "$LOG_FILE" || return 1
        fi
    elif [ "$label" = dos ]; then
        [ -s "$backup_path/mbr-backup.bin" ] || { log_error "Missing MBR boot code"; return 1; }
        dd if="$backup_path/mbr-backup.bin" of="$target_path" bs=446 count=1 conv=notrunc,fsync 2>&1 | tee -a "$LOG_FILE" || return 1
    else
        return 1
    fi
    partprobe "$target_path" 2>&1 | tee -a "$LOG_FILE" || return 1
    blockdev --rereadpt "$target_path" 2>&1 | tee -a "$LOG_FILE" || return 1
    if command -v udevadm >/dev/null 2>&1; then
        udevadm settle || return 1
    fi
    sleep "$PARTITION_TABLE_SETTLE_SECONDS"
    log_success "Partition table restored"
}

restore_partition() {
    local partition=$1
    local input_file=$2
    local fs_type=""
    local image_type=""
    [ ! -f "${input_file}.type" ] || image_type=$(cat "${input_file}.type")
    [ "$image_type" != extended ] || return 0

    # Load filesystem type
    if [ -f "${input_file}.fstype" ]; then
        fs_type=$(cat "${input_file}.fstype")
    fi

    log_info "Restoring to $partition (filesystem: $fs_type)..."

    # Verify partition exists
    if [ ! -b "$partition" ]; then
        log_error "Target partition $partition does not exist"
        return 1
    fi

    # Verify input file
    if [ ! -f "$input_file" ] && [ "$fs_type" != "swap" ] && [ "$image_type" != swap ]; then
        log_error "Input file $input_file does not exist"
        return 1
    fi

    # For swap partitions
    if [ "$fs_type" = "swap" ] || [ "$image_type" = swap ]; then
        local uuid="" label="" options=()
        [ ! -f "${input_file}.uuid" ] || uuid=$(cat "${input_file}.uuid")
        [ ! -f "${input_file}.label" ] || label=$(cat "${input_file}.label")
        if [ -z "$uuid" ]; then
            uuid=$(sed -n 's/.* UUID="\([^"]*\)".*/\1/p' "${input_file%.img.gz}.info" 2>/dev/null) || uuid=""
        fi
        if [ -z "$label" ]; then
            label=$(sed -n 's/.* LABEL="\([^"]*\)".*/\1/p' "${input_file%.img.gz}.info" 2>/dev/null) || label=""
        fi
        [ -z "$uuid" ] || options+=(-U "$uuid")
        [ -z "$label" ] || options+=(-L "$label")
        log_info "Recreating swap partition on $partition"
        mkswap "${options[@]}" "$partition" 2>&1 | tee -a "$LOG_FILE"
        return $?
    fi

    # Verify file integrity before restore
    if [ "${BACKUP_INTEGRITY_VERIFIED:-false}" != true ] && ! verify_file_integrity "$input_file"; then
        log_error "Cannot restore from corrupted file: $input_file"
        return 1
    fi

    if [ -z "$image_type" ]; then
        local magic
        # head intentionally closes early; pigz may report SIGPIPE here.
        magic=$(pigz -dc "$input_file" 2>> "$LOG_FILE" | head -c 15 | tr -d '\000') || true
        if [[ "$magic" == partclone-image* ]]; then
            image_type=partclone
        else
            image_type="dd"
        fi
    fi
    case "$image_type" in
        partclone)
            # The generic decoder handles every partclone filesystem, even if
            # its filesystem-specific clone executable is absent on this host.
            pigz -dc "$input_file" | partclone.restore -L "${LOG_FILE}.partclone-${partition##*/}" -s - -o "$partition" 2>&1 | tee -a "$LOG_FILE" || return 1
            ;;
        dd)
            pigz -dc "$input_file" | dd of="$partition" bs=4M conv=fsync status=progress 2>&1 | tee -a "$LOG_FILE" || return 1
            ;;
        *) log_error "Unsupported partition image encoding: $image_type"; return 1 ;;
    esac

    # Verify partition after restore
    sync || return 1
    sleep 1
    
    log_success "Partition $partition restored successfully"
    return 0
}

################################################################################
# WINDOWS BOOTLOADER INSTALLATION
################################################################################
install_windows_bootloader_uefi() (
    local -a JOB_MOUNTS=() JOB_MOUNT_ROOTS=()
    setup_mount_cleanup
    local target_disk efi_part win_part efi_mount win_mount efi_part_num
    target_disk=$(disk_name "$1") || return 1
    efi_part=$(find_efi_partition "$target_disk")
    win_part=$(find_windows_partition "$target_disk")
    if [ -z "$efi_part" ] || [ -z "$win_part" ]; then
        log_error "Could not find EFI or Windows partition"
        return 1
    fi
    efi_mount=$(mktemp -d /mnt/cyc-efi.XXXXXX) || return 1
    JOB_MOUNT_ROOTS+=("$efi_mount")
    job_mount "$efi_mount" "$efi_part" >> "$LOG_FILE" 2>&1 || return 1
    if [ ! -f "$efi_mount/EFI/Microsoft/Boot/bootmgfw.efi" ]; then
        win_mount=$(mktemp -d /mnt/cyc-win.XXXXXX) || return 1
        JOB_MOUNT_ROOTS+=("$win_mount")
        job_mount "$win_mount" -t ntfs-3g -o ro "$win_part" >> "$LOG_FILE" 2>&1 || return 1
        mkdir -p "$efi_mount/EFI/Microsoft/Boot" || return 1
        [ -d "$win_mount/Windows/Boot/EFI" ] || return 1
        cp -r "$win_mount/Windows/Boot/EFI/." "$efi_mount/EFI/Microsoft/Boot/" || return 1
        if [ ! -f "$efi_mount/EFI/Microsoft/Boot/BCD" ] && [ -f "$win_mount/Boot/BCD" ]; then
            cp "$win_mount/Boot/BCD" "$efi_mount/EFI/Microsoft/Boot/BCD" || return 1
        fi
    fi
    # An EFI executable alone is not a working Windows boot environment.
    if [ ! -s "$efi_mount/EFI/Microsoft/Boot/bootmgfw.efi" ] ||
       [ ! -s "$efi_mount/EFI/Microsoft/Boot/BCD" ]; then
        log_error "Windows EFI loader/BCD missing; repair the source using Windows bcdboot"
        return 1
    fi
    mkdir -p "$efi_mount/EFI/BOOT" || return 1
    cp "$efi_mount/EFI/Microsoft/Boot/bootmgfw.efi" "$efi_mount/EFI/BOOT/BOOTX64.EFI" || return 1
    if [ "$CREATE_EFI_NVRAM_ENTRY" = true ]; then
        efi_part_num=$(partition_number "$efi_part") || return 1
        efibootmgr -c -d "$(disk_dev "$target_disk")" -p "$efi_part_num" \
            -L "Windows Boot Manager" -l '\EFI\Microsoft\Boot\bootmgfw.efi' 2>&1 | tee -a "$LOG_FILE" || return 1
    fi
    sync || return 1
    log_success "Windows UEFI fallback installed"
)

install_windows_bootloader_bios() {
    local target_disk
    target_disk=$(disk_name "$1")
    local backup_path=$2

    log_info "Installing Windows BIOS bootloader on $target_disk..."

    local win_part
    win_part=$(find_windows_partition "$target_disk") || return 1

    if [ -z "$win_part" ]; then
        log_error "Could not find Windows partition"
        return 1
    fi

    # For BIOS, the bootloader should already be in the partition
    # We just need to write the MBR boot code
    log_info "Writing Windows MBR boot code..."

    # Check if we have a backup of MBR
    if [ -f "$backup_path/mbr-backup.bin" ]; then
        if dd if="$backup_path/mbr-backup.bin" of="/dev/$target_disk" bs=446 count=1 2>&1 | tee -a "$LOG_FILE"; then
            log_success "MBR restored from backup"
        else
            log_error "Could not restore MBR from backup"
            return 1
        fi
    else
        log_warning "No MBR backup found - Windows may not boot"
        log_info "You may need to run 'bootrec /fixmbr' and 'bootrec /fixboot' from Windows Recovery"
        return 1
    fi

    log_success "Windows BIOS bootloader installation attempted"
    return 0
}

################################################################################
# GRUB INSTALLATION
################################################################################
# Resolve a separate /boot only among this job's partitions. Global findfs/by-UUID
# lookup is ambiguous when several restored disks have the same UUIDs.
find_fstab_partition() {
    local disk=$1 fstab=$2 mount_path=$3 spec partition value number
    spec=$(awk -v path="$mount_path" '$1 !~ /^#/ && $2 == path {print $1; exit}' "$fstab") || return 1
    [ -n "$spec" ] || return 0
    spec=$(printf '%b' "$spec")
    while IFS= read -r partition; do
        case "$spec" in
            UUID=*) value=$(blkid -o value -s UUID "$partition"); [ "$value" = "${spec#UUID=}" ] || continue ;;
            PARTUUID=*) value=$(blkid -o value -s PARTUUID "$partition"); [ "$value" = "${spec#PARTUUID=}" ] || continue ;;
            LABEL=*) value=$(blkid -o value -s LABEL "$partition"); [ "$value" = "${spec#LABEL=}" ] || continue ;;
            /dev/sd*|/dev/hd*|/dev/vd*|/dev/nvme*|/dev/mmcblk*)
                number=$(basename "$spec" | sed -E 's/.*[^0-9]([0-9]+)$/\1/')
                [ "$(partition_number "$partition")" = "$number" ] || continue ;;
            *) log_error "Unsupported $mount_path source in fstab: $spec" >&2; return 1 ;;
        esac
        printf '%s\n' "$partition"
        return 0
    done < <(list_disk_partitions "$disk")
    log_error "Cannot resolve $mount_path on $(disk_dev "$disk")" >&2
    return 1
}

install_grub() (
    local -a JOB_MOUNTS=() JOB_MOUNT_ROOTS=()
    setup_mount_cleanup
    local target_disk backup_path=$2 boot_mode mount_point root_part boot_part efi_part dir
    target_disk=$(disk_name "$1") || return 1
    boot_mode=$(get_backup_boot_mode "$backup_path") || return 1
    root_part=$(find_linux_root_partition "$target_disk")
    [ -n "$root_part" ] || { log_error "Could not find Linux root"; return 1; }
    mount_point=$(mktemp -d /mnt/cyc-cloner.XXXXXX) || return 1
    JOB_MOUNT_ROOTS+=("$mount_point")
    job_mount "$mount_point" "$root_part" >> "$LOG_FILE" 2>&1 || return 1
    [ -f "$mount_point/etc/fstab" ] || { log_error "Linux fstab missing"; return 1; }
    boot_part=$(find_fstab_partition "$target_disk" "$mount_point/etc/fstab" /boot) || return 1
    if [ -n "$boot_part" ]; then
        job_mount "$mount_point/boot" "$boot_part" >> "$LOG_FILE" 2>&1 || return 1
    fi
    if [ "$boot_mode" = UEFI ]; then
        efi_part=$(find_efi_partition "$target_disk")
        [ -n "$efi_part" ] || { log_error "EFI partition missing"; return 1; }
        job_mount "$mount_point/boot/efi" "$efi_part" >> "$LOG_FILE" 2>&1 || return 1
    fi
    for dir in dev dev/pts proc sys; do
        job_mount "$mount_point/$dir" --bind "/$dir" >> "$LOG_FILE" 2>&1 || return 1
        mount --make-private "$mount_point/$dir" || return 1
    done
    # os-prober scans all host disks, including other active restores. Generate
    # the Windows entry only from this job's ESP or BIOS system partition.
    mkdir -p "$mount_point/etc/default" || return 1
    if [ -f "$mount_point/etc/default/grub" ]; then
        sed -i '/^[[:space:]]*#*[[:space:]]*GRUB_DISABLE_OS_PROBER=/d' "$mount_point/etc/default/grub" || return 1
    fi
    printf '\nGRUB_DISABLE_OS_PROBER=true\n' >> "$mount_point/etc/default/grub" || return 1
    # A distro's grub.d defaults can override the variable above.
    if [ -f "$mount_point/etc/grub.d/30_os-prober" ]; then
        chmod -x "$mount_point/etc/grub.d/30_os-prober" || return 1
    fi
    local windows_part="" chain_target="" fs_module="" part_module=part_msdos
    if [ "$boot_mode" = UEFI ] && [ -f "$mount_point/boot/efi/EFI/Microsoft/Boot/bootmgfw.efi" ]; then
        windows_part=$efi_part
        chain_target=/EFI/Microsoft/Boot/bootmgfw.efi
        fs_module=fat
    elif [ "$boot_mode" = BIOS ] && [ "$(get_backup_os_type "$backup_path")" = MIXED ]; then
        windows_part=$(find_windows_partition "$target_disk" boot) || return 1
        [ -n "$windows_part" ] || { log_error "Windows BIOS system partition missing"; return 1; }
        chain_target=+1
        fs_module=ntfs
    fi
    if grep -qx 'label: gpt' "$backup_path/partition-table.sfdisk"; then
        part_module=part_gpt
    fi
    if [ -n "$windows_part" ]; then
        local windows_uuid custom="$mount_point/etc/grub.d/40_custom"
        windows_uuid=$(blkid -o value -s UUID "$windows_part") || return 1
        # Only embed UUID characters, never shell/GRUB source from a label.
        [[ "$windows_uuid" =~ ^[[:xdigit:]-]+$ ]] || return 1
        [ -f "$custom" ] || { log_error "GRUB 40_custom missing"; return 1; }
        sed -i '/^# BEGIN CycCloner2000 Windows$/,/^# END CycCloner2000 Windows$/d' "$custom" || return 1
        cat >> "$custom" <<EOF || return 1
# BEGIN CycCloner2000 Windows
menuentry 'Windows Boot Manager' {
    insmod $part_module
    insmod $fs_module
    insmod chain
    search --no-floppy --fs-uuid --set=root $windows_uuid
    chainloader $chain_target
}
# END CycCloner2000 Windows
EOF
    fi
    if [ "$boot_mode" = UEFI ]; then
        chroot "$mount_point" grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id="$GRUB_BOOTLOADER_ID" --no-nvram --removable --recheck "$(disk_dev "$target_disk")" 2>&1 | tee -a "$LOG_FILE" || {
            grub-install --target=x86_64-efi --boot-directory="$mount_point/boot" --efi-directory="$mount_point/boot/efi" --bootloader-id="$GRUB_BOOTLOADER_ID" --no-nvram --removable --recheck "$(disk_dev "$target_disk")" 2>&1 | tee -a "$LOG_FILE" || return 1
        }
    else
        chroot "$mount_point" grub-install --target=i386-pc "$(disk_dev "$target_disk")" 2>&1 | tee -a "$LOG_FILE" || {
            grub-install --target=i386-pc --boot-directory="$mount_point/boot" "$(disk_dev "$target_disk")" 2>&1 | tee -a "$LOG_FILE" || return 1
        }
    fi
    chroot "$mount_point" update-grub 2>&1 | tee -a "$LOG_FILE" || {
        chroot "$mount_point" grub-mkconfig -o /boot/grub/grub.cfg 2>&1 | tee -a "$LOG_FILE" || return 1
    }
    sync || return 1
    log_success "GRUB installed on $target_disk"
)

################################################################################
# SMART BOOTLOADER INSTALLATION
################################################################################
install_bootloader() {
    local target_disk
    target_disk=$(disk_name "$1")
    local backup_path=$2
    local failed=0

    log_info "Detecting OS type on $target_disk..."
    local os_type
    os_type=$(get_backup_os_type "$backup_path")
    if [ "$os_type" = "UNKNOWN" ]; then
        os_type=$(detect_os_type "$target_disk")
    fi
    local boot_mode
    boot_mode=$(get_backup_boot_mode "$backup_path")

    log_info "Detected OS type: $os_type"
    log_info "Boot mode: $boot_mode"

    case "$os_type" in
        WINDOWS)
            log_info "Installing Windows-only bootloader..."
            if [ "$boot_mode" = "UEFI" ]; then
                install_windows_bootloader_uefi "$target_disk" "$backup_path" || failed=1
            else
                install_windows_bootloader_bios "$target_disk" "$backup_path" || failed=1
            fi
            ;;
        LINUX)
            log_info "Installing Linux-only bootloader (GRUB)..."
            install_grub "$target_disk" "$backup_path" || failed=1
            ;;
        MIXED)
            log_info "Installing bootloader for dual-boot system..."
            # Repair Windows first: GRUB must own the final removable fallback.
            if [ "$boot_mode" = "UEFI" ]; then
                install_windows_bootloader_uefi "$target_disk" "$backup_path" || return 1
            fi
            install_grub "$target_disk" "$backup_path" || failed=1
            ;;
        *)
            log_warning "Could not detect OS type, attempting GRUB installation..."
            install_grub "$target_disk" "$backup_path" || failed=1
            ;;
    esac

    return $failed
}

restore_to_disk() (
    # Keep subprocesses in this worker's group for parent cancellation.
    set +m
    local backup_path=$1 target_disk target_path partition_count target_partitions i number partition target_part image
    local disk_lock BACKUP_INTEGRITY_VERIFIED=false
    target_disk=$(disk_name "$2") || return 1
    target_path=$(disk_dev "$target_disk")
    # Canonical disk names also make by-id aliases share the same lock.
    exec {disk_lock}>"/run/lock/cyc-cloner-${target_disk}.lock" || return 1
    flock -n "$disk_lock" || { log_error "$target_disk is already being restored"; return 1; }
    log_info "=== STARTING DISK RESTORE to $target_disk ==="
    validate_backup "$backup_path" || return 1
    if [ ! -b "$target_path" ] || ! is_whole_disk_type "$target_path"; then
        log_error "Target $target_path is not a whole disk"
        return 1
    fi
    validate_target_capacity "$backup_path" "$target_disk" || return 1
    if is_disk_mounted "$target_disk"; then
        log_error "Target $target_disk is mounted or has active swap. Take it offline first."
        return 1
    fi
    partition_count=$(get_metadata_value PARTITION_COUNT "$backup_path/metadata.txt") || return 1
    # Detect a truncated/corrupt last image before destroying any target data.
    for ((i=1; i<=partition_count; i++)); do
        image="$backup_path/partition_${i}.img.gz"
        if [ -f "$image" ]; then
            verify_file_integrity "$image" || return 1
        fi
    done
    BACKUP_INTEGRITY_VERIFIED=true
    restore_partition_table "$target_disk" "$backup_path" || return 1
    wait_for_partitions "$target_disk" "$partition_count" 12 || return 1
    target_partitions=$(list_disk_partitions "$target_disk") || return 1
    # Resolve every mapping before the first filesystem write.
    local targets=()
    for ((i=1; i<=partition_count; i++)); do
        number=$(backup_partition_number "$backup_path" "$i") || return 1
        target_part=""
        while IFS= read -r partition; do
            if [ "$(partition_number "$partition")" = "$number" ]; then
                target_part=$partition
                break
            fi
        done <<< "$target_partitions"
        [ -n "$target_part" ] || { log_error "Missing target partition number $number"; return 1; }
        targets+=("$target_part")
    done
    for ((i=1; i<=partition_count; i++)); do
        log_info "Restoring partition $i/$partition_count to ${targets[$((i-1))]}..."
        restore_partition "${targets[$((i-1))]}" "$backup_path/partition_${i}.img.gz" || return 1
    done
    install_bootloader "$target_disk" "$backup_path" || return 1
    sync || return 1
    log_success "=== DISK RESTORE COMPLETED for $target_disk ==="
)

################################################################################
# PARALLEL MULTI-DISK RESTORE
################################################################################
stop_restore_workers() {
    local status=$1 pid
    trap - INT TERM
    # jobs lists only this restore-many invocation's still-running workers.
    for pid in $(jobs -pr); do
        kill -TERM -- "-$pid" 2>/dev/null || true
    done
    for pid in "${pids[@]}"; do
        wait "$pid" 2>/dev/null || true
    done
    exit "$status"
}

restore_to_multiple_disks() (
    # Isolate each background worker in its own process group.
    set -m
    local backup_path=$1
    shift
    local target_disks=()
    local disk i
    if ! [[ "$PARALLEL_JOBS" =~ ^[1-9][0-9]{0,2}$ ]]; then
        log_error "PARALLEL_JOBS must be an integer from 1 to 999"
        return 1
    fi

    for disk in "$@"; do
        disk=$(disk_name "$disk") || return 1
        target_disks+=("$disk")
    done

    log_info "=== STARTING PARALLEL MULTI-DISK RESTORE ==="
    log_info "Source: $backup_path"
    log_info "Targets: ${target_disks[*]}"
    log_info "Maximum parallel jobs: $PARALLEL_JOBS"

    refresh_disk_list

    if [ ${#target_disks[@]} -eq 0 ]; then
        log_error "No target disks specified"
        return 1
    fi

    # Create array to store PIDs
    local pids=()
    trap 'stop_restore_workers 130' INT
    trap 'stop_restore_workers 143' TERM
    local seen=" "

    for disk in "${target_disks[@]}"; do
        if [[ "$seen" == *" $disk "* ]]; then
            log_error "Duplicate target disk specified: $disk"
            return 1
        fi
        seen="$seen$disk "
    done

    # Keep every worker's diagnostics in a separate log; only the parent writes
    # summaries to the main log. No global disk refresh occurs inside a worker.
    local job_logs=()
    local next_wait=0 failed=0 completed=0
    for disk in "${target_disks[@]}"; do
        local disk_log
        disk_log=$(mktemp "${LOG_FILE}.${disk}.XXXXXX") || return 1
        job_logs+=("$disk_log")
    done
    for i in "${!target_disks[@]}"; do
        disk=${target_disks[$i]}
        LOG_FILE="${job_logs[$i]}" restore_to_disk "$backup_path" "$disk" &
        pids+=("$!")
        log_info "Started restore to $disk (PID: ${pids[-1]}, log: ${job_logs[$i]})"
        if [ "$((${#pids[@]} - next_wait))" -ge "$PARALLEL_JOBS" ]; then
            if wait "${pids[$next_wait]}"; then
                log_success "Restore to ${target_disks[$next_wait]} completed successfully"
                ((completed+=1))
            else
                log_error "Restore to ${target_disks[$next_wait]} failed (log: ${job_logs[$next_wait]})"
                ((failed+=1))
            fi
            ((next_wait+=1))
        fi
    done

    # Wait for all restores to complete
    log_info "Waiting for all restore operations to complete..."
    for ((i=next_wait; i<${#pids[@]}; i++)); do
        local pid=${pids[$i]}
        local disk=${target_disks[$i]}
        
        if wait "$pid"; then
            log_success "Restore to $disk (PID: $pid) completed successfully"
            ((completed+=1))
        else
            log_error "Restore to $disk (PID: $pid) failed"
            ((failed+=1))
        fi
    done

    log_info "Restore summary: $completed succeeded, $failed failed"

    # Refresh disk list for hot-swap
    refresh_disk_list

    if [ $failed -eq 0 ]; then
        log_success "=== ALL DISK RESTORES COMPLETED SUCCESSFULLY ==="
        return 0
    else
        log_error "=== $failed DISK RESTORE(S) FAILED ==="
        return 1
    fi
)

################################################################################
# INTERACTIVE MENU
################################################################################
show_menu() {
    # Refresh disk list before showing menu (hot-swap support)
    refresh_disk_list

    echo ""
    echo "=========================================="
    echo "    CycCloner2000 - Disk Cloning Tool"
    echo "=========================================="
    echo -e "${CYAN}[Hot-Swap Ready]${NC} Disks refreshed automatically"
    echo ""
    echo "1) Clone disk to files"
    echo "2) Restore to single disk"
    echo "3) Restore to multiple disks (parallel)"
    echo "4) List available disks"
    echo "5) List available backups"
    echo "6) Verify backup integrity"
    echo "7) Exit"
    echo ""
}

list_backups() {
    local backup found=false
    log_info "Available backups in $BACKUP_DIR:"
    if [ ! -d "$BACKUP_DIR" ]; then
        log_warning "Backup directory does not exist yet"
        return 0
    fi
    for backup in "$BACKUP_DIR"/* "$BACKUP_DIR"/.[!.]* "$BACKUP_DIR"/..?*; do
        [ -d "$backup" ] || continue
        printf '%s\n' "${backup##*/}"
        found=true
    done
    [ "$found" = true ] || log_warning "No backups found"
}

verify_backup() {
    list_backups
    echo ""
    echo -n "Enter backup name to verify: "
    read -r backup_name

    local backup_path="$BACKUP_DIR/$backup_name"

    if [ ! -d "$backup_path" ]; then
        log_error "Backup $backup_path not found"
        return 1
    fi

    log_info "Verifying backup: $backup_name"

    validate_backup "$backup_path" || return 1
    local partition_count
    partition_count=$(get_metadata_value PARTITION_COUNT "$backup_path/metadata.txt") || return 1
    log_info "Expected partitions: $partition_count"

    # Verify each partition file
    local failed=0
    for i in $(seq 1 "$partition_count"); do
        local partition_img="$backup_path/partition_${i}.img.gz"
        
        echo ""
        log_info "Checking partition $i/$partition_count..."
        
        local image_type=""
        [ ! -f "${partition_img}.type" ] || image_type=$(cat "${partition_img}.type")
        if [ "$image_type" = swap ] || [ "$image_type" = extended ]; then
            log_info "Partition $i is marked as $image_type"
            continue
        fi
        
        if ! verify_file_integrity "$partition_img"; then
            ((failed+=1))
        fi
    done

    echo ""
    if [ $failed -eq 0 ]; then
        log_success "Backup verification PASSED - all files OK"
    else
        log_error "Backup verification FAILED - $failed corrupted file(s)"
    fi
    [ "$failed" -eq 0 ]
}

interactive_clone() {
    list_disks
    echo -n "Enter source disk name (e.g., sda): "
    read -r source_disk

    if [ -z "$source_disk" ]; then
        log_error "No disk specified"
        return 1
    fi

    get_disk_info "$source_disk"

    echo ""
    echo -n "Proceed with cloning $source_disk? (yes/no): "
    read -r confirm

    if [ "$confirm" != "yes" ]; then
        log_info "Clone cancelled"
        return 0
    fi

    clone_disk_to_files "$source_disk"
}

interactive_restore_single() {
    list_backups
    echo ""
    echo -n "Enter backup name (directory name): "
    read -r backup_name

    local backup_path="$BACKUP_DIR/$backup_name"

    if [ ! -d "$backup_path" ]; then
        log_error "Backup $backup_path not found"
        return 1
    fi

    echo ""
    list_disks
    echo -n "Enter target disk name (e.g., sdb): "
    read -r target_disk

    if [ -z "$target_disk" ]; then
        log_error "No disk specified"
        return 1
    fi

    echo ""
    log_warning "ALL DATA ON /dev/$target_disk WILL BE DESTROYED!"
    echo -n "Type 'YES' to confirm: "
    read -r confirm

    if [ "$confirm" != "YES" ]; then
        log_info "Restore cancelled"
        return 0
    fi

    restore_to_disk "$backup_path" "$target_disk"
}

interactive_restore_multiple() {
    list_backups
    echo ""
    echo -n "Enter backup name (directory name): "
    read -r backup_name

    local backup_path="$BACKUP_DIR/$backup_name"

    if [ ! -d "$backup_path" ]; then
        log_error "Backup $backup_path not found"
        return 1
    fi

    echo ""
    list_disks
    echo ""
    echo "Enter target disks separated by spaces (e.g., sdb sdc sdd):"
    read -r -a target_disks

    if [ ${#target_disks[@]} -eq 0 ]; then
        log_error "No disks specified"
        return 1
    fi

    echo ""
    log_warning "ALL DATA ON THE FOLLOWING DISKS WILL BE DESTROYED:"
    for disk in "${target_disks[@]}"; do
        echo "  - /dev/$disk"
    done

    echo ""
    echo -n "Type 'YES' to confirm: "
    read -r confirm

    if [ "$confirm" != "YES" ]; then
        log_info "Restore cancelled"
        return 0
    fi

    restore_to_multiple_disks "$backup_path" "${target_disks[@]}"
}

resolve_backup_path() {
    local backup=$1

    if [ -d "$backup" ]; then
        echo "$backup"
    else
        echo "$BACKUP_DIR/$backup"
    fi
}

usage() {
    cat << EOF
CycCloner2000

Usage:
  $0 menu
  $0 clone <source-disk> [backup-name]
  $0 restore <backup-name-or-path> <target-disk>
  $0 restore-many <backup-name-or-path> <target-disk> [target-disk...]
  $0 list-disks
  $0 list-backups

Examples:
  $0 clone sda
  $0 restore sda_20260513_120000 sdb
  $0 restore-many sda_20260513_120000 sdb sdc sdd sde sdf

Environment:
  CYC_CONFIG=/path/to/conf         load an explicit config file
  CYC_SKIP_GLOBAL_REFRESH=true    skip global scans (web supervisor)
  RANDOMIZE_GPT_GUIDS=true        randomize GPT disk/partition GUIDs after restore
  CREATE_EFI_NVRAM_ENTRY=true     create EFI NVRAM entry on this host
  GRUB_BOOTLOADER_ID=GRUB         UEFI GRUB bootloader id

Config files:
  /etc/cyccloner2000.conf
  $SCRIPT_DIR/cyccloner.conf
EOF
}

################################################################################
# MAIN
################################################################################
main() {
    if [ "${1:-}" = "help" ] || [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
        usage
        return 0
    fi

    check_root
    check_dependencies

    # Create backup directory if it doesn't exist
    mkdir -p "$BACKUP_DIR"

    # Create log file if it doesn't exist
    mkdir -p "$(dirname "$LOG_FILE")"
    touch "$LOG_FILE"

    log_info "CycCloner2000 started"
    log_info "Log file: $LOG_FILE"

    if [ $# -gt 0 ]; then
        local command=$1
        shift

        case "$command" in
            menu)
                ;;
            clone)
                if [ $# -lt 1 ] || [ $# -gt 2 ]; then
                    usage
                    return 1
                fi
                clone_disk_to_files "$1" "${2:-}"
                return $?
                ;;
            restore)
                if [ $# -ne 2 ]; then
                    usage
                    return 1
                fi
                restore_to_disk "$(resolve_backup_path "$1")" "$2"
                return $?
                ;;
            restore-many|restore-multiple)
                if [ $# -lt 2 ]; then
                    usage
                    return 1
                fi
                local backup_path
                backup_path=$(resolve_backup_path "$1")
                shift
                restore_to_multiple_disks "$backup_path" "$@"
                return $?
                ;;
            list-disks)
                list_disks
                return $?
                ;;
            list-backups)
                list_backups
                return $?
                ;;
            *)
                usage
                return 1
                ;;
        esac
    fi

    while true; do
        show_menu
        echo -n "Select option: "
        read -r option

        case $option in
            1)
                interactive_clone
                ;;
            2)
                interactive_restore_single
                ;;
            3)
                interactive_restore_multiple
                ;;
            4)
                list_disks
                ;;
            5)
                list_backups
                ;;
            6)
                verify_backup
                ;;
            7)
                log_info "Exiting CycCloner2000"
                exit 0
                ;;
            *)
                log_error "Invalid option"
                ;;
        esac

        echo ""
        echo "Press Enter to continue..."
        read -r
    done
}

# Run main if script is executed directly
if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
    main "$@"
fi
