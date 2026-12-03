#!/bin/bash
# Real engine functions with every device/codec command replaced by a fixture.
set -euo pipefail
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export CYC_CONFIG=/dev/null LOG_FILE="$work/engine.log"
source "$repo/cyc-cloner.sh"
# Pretend that this single fixture is a block device. No actual device is touched.
function [() {
    if [[ $# == 3 && $1 == -b && $2 == /dev/fixture1 ]]; then return 0; fi
    if [[ $# == 4 && $1 == '!' && $2 == -b && $3 == /dev/fixture1 ]]; then return 1; fi
    builtin [ "$@"
}
get_filesystem_type() { echo ext4; }
lsblk() { echo 83; }
partclone_command_for_fs() { echo fake_partclone; }
pigz() { cat; }
sync() { :; }
sleep() { :; }
fake_partclone() {
    [[ $1 == -L ]] || return 1
    printf 'private partclone log\n' > "$2"
    printf 'Completed: 42.50%%\r' >&2
    printf 'fixture image'
}
# GUI uses stderr for LOG_FILE; -L must not swallow progress into a private file.
LOG_FILE=/dev/stderr backup_partition /dev/fixture1 "$work/partition_1.img.gz" \
    > "$work/stdout" 2> "$work/stderr" || { cat "$work/stdout" "$work/stderr"; exit 1; }
grep -q 'Backing up /dev/fixture1 (filesystem: ext4)' "$work/stdout"
grep -q 'Completed: 42.50%' "$work/stderr"
grep -q 'private partclone log' "$work/partition_1.img.gz.partclone.log"
grep -q 'fixture image' "$work/partition_1.img.gz"
printf ext4 > "$work/partition_1.img.gz.fstype"
partclone.restore() {
    [[ $1 == -L ]] || return 1
    printf 'restore private log\n' > "$2"
    cat >/dev/null
    printf 'Completed: 78.25%%\r' >&2
}
BACKUP_INTEGRITY_VERIFIED=true
restore_partition /dev/fixture1 "$work/partition_1.img.gz" > "$work/restore" 2>&1
grep -q 'Completed: 78.25%' "$work/restore"
grep -q 'restore private log' "$LOG_FILE.partclone-fixture1"
# Empty config is safe; no refresh may escape the web supervisor.
partprobe() { echo 'unexpected global refresh' >&2; return 1; }
CYC_SKIP_GLOBAL_REFRESH=true refresh_disk_list
printf 'Engine/GUI progress contract checks passed\n'
