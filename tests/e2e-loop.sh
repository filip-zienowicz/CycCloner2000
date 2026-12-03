#!/bin/bash
# Test E2E w kontenerze (privileged), tylko na urządzeniach loop. Uruchamiać na boobs-nab.
set -uo pipefail
W=/work; mkdir -p $W/mnt; export CYC_ALLOW_LOOP=true
S=/opt/cyccloner/cyc-cloner.sh
export BACKUP_DIR=/images CYC_CONFIG=/dev/null LOG_FILE=$W/cyc.log
fail(){ echo "E2E FAIL: $*"; exit 1; }
cleanup(){ umount $W/mnt/* 2>/dev/null; for l in ${LOOPS:-}; do losetup -d $l 2>/dev/null; done; }
trap cleanup EXIT
mk(){ truncate -s $2 $W/$1.img; losetup -fP --show $W/$1.img; }
SRC=$(mk src 2G); T1=$(mk t1 2G); T2=$(mk t2 3G); T3=$(mk t3 466G); LOOPS="$SRC $T1 $T2 $T3"
echo "loops: $LOOPS"
# GPT: p1 EFI, p2 ext4, p4 ext4 (luka na p3)
sgdisk -n1:2048:+100M -t1:ef00 -n2:0:+700M -t2:8300 -n4:0:+500M -t4:8300 $SRC >/dev/null || fail sgdisk
partprobe $SRC; udevadm settle; sleep 1
mkfs.vfat -F32 ${SRC}p1 >/dev/null; mkfs.ext4 -qF ${SRC}p2; mkfs.ext4 -qF ${SRC}p4
for p in 1 2 4; do mkdir -p $W/mnt/s$p; mount ${SRC}p$p $W/mnt/s$p; head -c 20M /dev/urandom > $W/mnt/s$p/data.bin; echo "part$p" > $W/mnt/s$p/marker.txt; done
mkdir -p $W/mnt/s1/EFI/BOOT; echo x > $W/mnt/s1/EFI/BOOT/BOOTX64.EFI
(cd "$W/mnt" || exit 1; for p in 1 2 4; do sha256sum s$p/data.bin s$p/marker.txt | sed "s#s$p/#P$p/#"; done) > $W/src.sum
umount $W/mnt/s1 $W/mnt/s2 $W/mnt/s4
echo "== clone"; $S clone $SRC e2e_gpt > $W/clone.out 2>&1 || { tail -40 $W/clone.out; fail clone; }
ls -la /images/e2e_gpt
echo "== restore-many t1 t2 (Linux bez /boot => bootloader moze zglosic blad; liczymy dane)"
$S restore-many e2e_gpt $T1 $T2 > $W/restore.out 2>&1; RC=$?; echo "restore-many rc=$RC"; grep -E '\[ERROR\]' $W/restore.out | head -20
for T in $T1 $T2; do
  partprobe $T; udevadm settle
  (cd "$W/mnt" || exit 1; for p in 1 2 4; do mkdir -p t$p; mount -o ro ${T}p$p t$p || fail "mount ${T}p$p"; sha256sum t$p/data.bin t$p/marker.txt | sed "s#t$p/#P$p/#"; umount t$p; done) > $W/t.sum
  diff $W/src.sum $W/t.sum && echo "DANE OK na $T" || fail "dane rozne na $T"
  sgdisk -p $T | grep -E '^ +[0-9]' 
done
echo "== za maly cel (1G) ma byc odrzucony"
SM=$(mk small 1G); LOOPS="$LOOPS $SM"
$S restore e2e_gpt $SM > $W/small.out 2>&1 && fail "maly dysk przyjety" || echo "OK odrzucony: $(grep ERROR $W/small.out | head -1)"
echo "== niekompletny obraz ma byc odrzucony"
cp -a /images/e2e_gpt /images/e2e_broken; rm -f /images/e2e_broken/partition_2.img.gz
$S restore e2e_broken $T3 > $W/broken.out 2>&1 && fail "niekompletny przyjety" || echo "OK odrzucony: $(grep ERROR $W/broken.out | head -1)"
if [ -d /images/ubuntu_server_inf02 ]; then
  echo "== stary obraz z maja (MBR, Linux) -> t3"
  $S restore ubuntu_server_inf02 $T3 > $W/old.out 2>&1; echo "rc=$?"; grep -E 'ERROR|SUCCESS|WARN' $W/old.out | tail -15
  partprobe $T3; udevadm settle; sfdisk -l $T3 | tail -5
  for p in $(lsblk -nlo NAME $T3 | tail -n +2); do echo "-- /dev/$p: $(blkid -o value -s TYPE /dev/$p)"; done
  R=$(lsblk -nlpo NAME,FSTYPE $T3 | awk '$2=="ext4"{print $1}' | tail -1)
  if [ -n "$R" ]; then mkdir -p $W/mnt/old; mount -o ro $R $W/mnt/old && { ls $W/mnt/old | head; ls $W/mnt/old/boot/grub 2>/dev/null | head -3; umount $W/mnt/old; }; fi
fi
echo "E2E DONE"
