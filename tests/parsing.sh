#!/bin/bash
# Filesystem-only regression checks. Never enumerate, mount or write block devices.
set -euo pipefail
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export CYC_CONFIG="$work/empty.conf"
: > "$CYC_CONFIG"
# shellcheck source=../cyc-cloner.sh
source "$repo/cyc-cloner.sh"
log_error() { printf '%s\n' "$*" >&2; }
expect_equal() {
    [ "$1" = "$2" ] || { printf 'Expected [%s], got [%s]\n' "$2" "$1" >&2; exit 1; }
}
expect_invalid() {
    if validate_backup "${fixture_dir}" >/dev/null 2>&1; then
        echo "Accepted invalid backup: $1" >&2
        exit 1
    fi
}
fixture_dir="$work/image with spaces"
mkdir "${fixture_dir}"
cat > "${fixture_dir}/partition-table.sfdisk" <<'TABLE'
label: gpt
sector-size: 512
/dev/nvme0n1p1 : start=        2048, size=      4096, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B
/dev/nvme0n1p2 : start=        6144, size=      1024, type=E3C9E316-0B5C-4DB8-817D-F92DF00215AE
/dev/nvme0n1p4 : start=        7168, size=     10240, type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7
TABLE
cat > "${fixture_dir}/metadata.txt" <<'META'
PARTITION_COUNT=3
FAILED_PARTITIONS=0
BACKUP_FORMAT_VERSION=2
BOOT_MODE=BIOS
VALUE=contains=equals and spaces
META
for i in 1 2 3; do printf fixture > "${fixture_dir}/partition_$i.img.gz"; done
expect_equal "$(get_metadata_value VALUE "${fixture_dir}/metadata.txt")" 'contains=equals and spaces'
expect_equal "$(table_partition_numbers "${fixture_dir}/partition-table.sfdisk")" $'1\n2\n4'
expect_equal "$(partition_table_end_sector "${fixture_dir}/partition-table.sfdisk")" 17408
expect_equal "$(backup_partition_number "${fixture_dir}" 3)" 4
# Version 2's boot mode was the host mode: infer the image mode from the ESP.
expect_equal "$(get_backup_boot_mode "${fixture_dir}")" UEFI
validate_backup "${fixture_dir}"
printf '/dev/nvme0n1p4: UUID="test" TYPE="ntfs"\n' > "${fixture_dir}/partition_1.info"
expect_equal "$(backup_partition_number "${fixture_dir}" 1)" 4
expect_invalid 'duplicate legacy mapping'
rm "${fixture_dir}/partition_1.info"
printf 2 > "${fixture_dir}/partition_1.img.gz.partnum"
printf 1 > "${fixture_dir}/partition_2.img.gz.partnum"
printf 4 > "${fixture_dir}/partition_3.img.gz.partnum"
validate_backup "${fixture_dir}"
expect_equal "$(backup_partition_number "${fixture_dir}" 1)" 2
printf 4 > "${fixture_dir}/partition_2.img.gz.partnum"
expect_invalid 'duplicate sidecar mapping'
printf 1 > "${fixture_dir}/partition_2.img.gz.partnum"
: > "${fixture_dir}/backup.incomplete"
expect_invalid 'interrupted clone'
rm "${fixture_dir}/backup.incomplete"
sed -i 's/BACKUP_FORMAT_VERSION=2/BACKUP_FORMAT_VERSION=3/' "${fixture_dir}/metadata.txt"
expect_invalid 'missing new completion marker'
: > "${fixture_dir}/backup.complete"
validate_backup "${fixture_dir}"
sed -i 's/FAILED_PARTITIONS=0/FAILED_PARTITIONS=1/' "${fixture_dir}/metadata.txt"
expect_invalid 'failed clone'
sed -i 's/FAILED_PARTITIONS=1/FAILED_PARTITIONS=0/' "${fixture_dir}/metadata.txt"
rm "${fixture_dir}/partition_2.img.gz"
expect_invalid 'missing raw MSR image'
printf swap > "${fixture_dir}/partition_2.img.gz.type"
validate_backup "${fixture_dir}"
printf extended > "${fixture_dir}/partition_2.img.gz.type"
expect_invalid 'MSR is not an extended container'
printf unknown > "${fixture_dir}/partition_2.img.gz.type"
expect_invalid 'unknown sidecar type'
printf fixture > "${fixture_dir}/partition_2.img.gz"
rm "${fixture_dir}/partition_2.img.gz.type"
sed -i 's/PARTITION_COUNT=3/PARTITION_COUNT=0/' "${fixture_dir}/metadata.txt"
expect_invalid 'zero partitions'
sed -i 's/PARTITION_COUNT=0/PARTITION_COUNT=999999999999999999999/' "${fixture_dir}/metadata.txt"
expect_invalid 'overflowing partition count'
cat > "$work/mbr" <<'TABLE'
label: dos
/dev/sda1 : start=2048, size=4096, type=83
/dev/sda4 : start=6144, size=8192, type=f
/dev/sda5 : start=8192, size=2048, type=82
/dev/sda7 : start=10240, size=4096, type=83
TABLE
expect_equal "$(table_partition_numbers "$work/mbr")" $'1\n4\n5\n7'
expect_equal "$(partition_table_end_sector "$work/mbr")" 14336
sed 's/size=8192/size=bad/' "$work/mbr" > "$work/bad"
if partition_table_end_sector "$work/bad" >/dev/null; then
    echo 'Accepted malformed geometry' >&2; exit 1
fi
# Legacy BIOS mode must also be inferred from its table, regardless of host metadata.
cp "$work/mbr" "${fixture_dir}/partition-table.sfdisk"
sed -i 's/BACKUP_FORMAT_VERSION=3/BACKUP_FORMAT_VERSION=2/' "${fixture_dir}/metadata.txt"
sed -i 's/BOOT_MODE=BIOS/BOOT_MODE=UEFI/' "${fixture_dir}/metadata.txt"
expect_equal "$(get_backup_boot_mode "$fixture_dir")" BIOS
# Extended containers and swap are the only partitions allowed without data files.
fixture_dir="$work/legacy mbr"
mkdir "$fixture_dir"
cp "$work/mbr" "$fixture_dir/partition-table.sfdisk"
printf 'PARTITION_COUNT=4\nFAILED_PARTITIONS=0\nBACKUP_FORMAT_VERSION=2\n' > "$fixture_dir/metadata.txt"
printf fixture > "$fixture_dir/partition_1.img.gz"
printf extended > "$fixture_dir/partition_2.img.gz.type"
printf swap > "$fixture_dir/partition_3.img.gz.type"
printf fixture > "$fixture_dir/partition_4.img.gz"
expect_invalid 'missing MBR boot code'
printf '%0446d' 0 > "$fixture_dir/mbr-backup.bin"
validate_backup "$fixture_dir"
expect_equal "$(backup_partition_number "$fixture_dir" 4)" 7
expect_equal "$(table_partition_type "$work/mbr" 4)" f
# Configuration parsing only: do not invoke main or any disk function.
printf 'BACKUP_DIR="config default"\nRANDOMIZE_GPT_GUIDS=false\nPARALLEL_JOBS=2\n' > "$work/settings.conf"
configured=$(CYC_CONFIG="$work/settings.conf" BACKUP_DIR='env with spaces' RANDOMIZE_GPT_GUIDS=true bash -c 'source "$1"; printf "%s|%s|%s" "$BACKUP_DIR" "$RANDOMIZE_GPT_GUIDS" "$PARALLEL_JOBS"' bash "$repo/cyc-cloner.sh")
expect_equal "$configured" 'env with spaces|true|2'
if CYC_CONFIG="$work/absent.conf" bash -c 'source "$1"' bash "$repo/cyc-cloner.sh" 2>/dev/null; then
    echo 'Accepted a missing explicit configuration' >&2; exit 1
fi
# Load only the pure block editor: never source or execute the installer.
# shellcheck source=/dev/null
source <(sed -n '/^replace_block() {$/,/^}$/p' "$repo/install.sh")
printf 'Existing configuration\n' > "$work/limits"
replace_block "$work/limits" '# BEGIN CycCloner2000 limits' '# END CycCloner2000 limits' 'root hard nofile 16384'
cp "$work/limits" "$work/expected"
replace_block "$work/limits" '# BEGIN CycCloner2000 limits' '# END CycCloner2000 limits' 'root hard nofile 16384'
cmp "$work/limits" "$work/expected"
echo 'Parsing and block idempotency checks passed'
