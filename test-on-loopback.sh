#!/bin/sh
# Safe end-to-end test: encrypts a throwaway 512 MiB btrfs image, never a real disk.
# Run as root:  sudo ./test-on-loopback.sh
set -eu
[ "$(id -u)" = 0 ] || { echo "run as root (sudo)"; exit 1; }
DIR="$(dirname "$(readlink -f "$0")")"
IMG="$(mktemp /var/tmp/hannya-test.XXXXXX.img)"
truncate -s 512M "$IMG"
mkfs.btrfs -q -L hannya-test "$IMG"
LOOP="$(losetup --show -f "$IMG")"
MNT="$(mktemp -d)"
mount "$LOOP" "$MNT"
head -c 50M /dev/urandom > "$MNT/payload"; sha256sum "$MNT/payload" | cut -d' ' -f1 > /tmp/hannya-sum
echo "loop device: $LOOP (mounted at $MNT)"
printf '{"action":"encrypt","device":"%s","password":"correct horse battery","settings":{"fsck":false,"remount":true}}\n' "$LOOP" \
  | python3 -I "$DIR/hannya_helper.py" | python3 -c 'import sys,json
for l in sys.stdin:
    e=json.loads(l); print(e.get("s",""))'
echo "--- verifying"
cryptsetup isLuks "$LOOP" && echo "LUKS header: OK"
cryptsetup luksDump "$LOOP" | grep -E "cipher|Key:" | head -3
NAME="hannya_$(basename "$LOOP")"
if [ "$(sha256sum "$MNT/payload" | cut -d' ' -f1)" = "$(cat /tmp/hannya-sum)" ]; then
  echo "data intact after encryption: OK"; else echo "DATA MISMATCH"; fi
umount "$MNT"; cryptsetup close "$NAME"; losetup -d "$LOOP"; rm -f "$IMG" /tmp/hannya-sum; rmdir "$MNT"
